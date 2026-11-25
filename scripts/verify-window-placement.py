#!/usr/bin/env python3
"""Move, resize and reopen a managed Wayland window across a Core failure."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from control_client import ControlClient
from qt_runtime import prepare
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_validation', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
APP = 'org.luma.Files'


def inputs():
    paths = list((ROOT/'crates/luma-compositor/src').rglob('*.rs'))
    paths += [Path(__file__).resolve(), ROOT/'Cargo.lock', ROOT/'files/Files.qml']
    paths += [ROOT/'scripts'/name for name in ('run-session.py', 'session_profile.py',
              'application_service.py', 'verify-session-profile.py', 'verify-workspace-profile.py',
              'validation.py', 'validation_dock.py', 'validation_remote.py', 'qt_runtime.py')]
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def rect(window):
    return [window[k] for k in ('x', 'y', 'width', 'height')]


def diagnostic(desk):
    return helpers.read(desk.run/'files-state.json').get('ui', {})


def current(desk, pid=None):
    return next((w for w in desk.state()['windows'] if w['app_id'] == APP and w['mapped']
                 and w['buffer'] and (pid is None or w['pid'] == pid)), None)


def drag(desk, frame, dx, dy, *, window=None):
    w = window if window is not None else current(desk)
    scale = desk.state()['outputs'][0]['scale']
    x = round((w['x'] - w['geometry_offset']['x'] + frame['x'] + frame['width']/2)*scale)
    y = round((w['y'] - w['geometry_offset']['y'] + frame['y'] + frame['height']/2)*scale)
    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        for i in range(1, 5):
            desk.send('sleep', .06, 'mousemove', x+round(dx*scale*i/4), y+round(dy*scale*i/4))
    finally:
        desk.send('mouseup', 1)


def saved(desk, path, predicate):
    def committed():
        status = desk.state()['window_placement_storage']
        value = helpers.read(path).get('windows', {}).get('files')
        return value if status['status'] == 'saved' and value and predicate(value) else None
    return wait(committed, 'confirmed Files placement')


def unmanaged_files(desk, home):
    state = desk.run/'unmanaged-state'
    state.mkdir(mode=0o700)
    env, _ = prepare(dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=desk.session['runtime'],
                          WAYLAND_DISPLAY=desk.session['wayland_display'], QT_QPA_PLATFORM='wayland',
                          DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'],
                          XDG_CONFIG_HOME=str(desk.run/'unmanaged-config'),
                          XDG_DATA_HOME=str(desk.run/'unmanaged-data'),
                          XDG_STATE_HOME=str(state), LUMA_MANAGED_FILES_TABS='save',
                          XDG_CACHE_HOME=str(desk.run/'unmanaged-cache'),
                          QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1'),
                     desk.session['qt_wayland'])
    for name in ('DISPLAY', 'LUMA_CONTROL_TOKEN', 'LUMA_APPLICATION_INSTANCE', 'LUMA_FILES_STATE_LOG'):
        env.pop(name, None)
    return subprocess.Popen([str(ROOT/'.local/venv/bin/python'), str(ROOT/'files/main.py')],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    flags = ('--profile', parser.parse_args().profile)
    base = ROOT/'.local/verification'/f'window-placement-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    (home/'document.txt').write_text('a saved local document\n')
    profile = base/'profile'
    path = profile/'state/window-placements.json'
    result = dict(passed=False, checks=[], source_sha256=inputs(), builds=[])
    reference = [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]

    def record(name, **fields):
        result['checks'].append(dict(name=name, passed=True, **fields))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, extra_args=flags) as (process, session):
            result['builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                original_output = desk.state()['outputs'][0]
                original = desk.open_app('Files', APP)
                activate_window_menu(control, run, original['id'], desk.send)
                title = wait(lambda: diagnostic(desk).get('chrome', {}).get('drag'), 'real Files titlebar')
                drag(desk, title, 73, 21)
                moved = wait(lambda: w if (w := current(desk)) and w['x'] == original['x']+73
                             and w['y'] == original['y']+21 else None, 'Files moved')
                position = saved(desk, path, lambda p: p['workspace'] == 1)
                assert moved['width'] == original['width']
                record('actual titlebar drag saves committed position', placement=position)

                def corner():
                    item = next((h for h in diagnostic(desk).get('resizeFrame', {}).get('handles', [])
                                 if h['name'] == 'bottomRight'), None)
                    return dict(x=item['x'], y=item['y'], width=item['w'], height=item['h']) if item else None
                drag(desk, wait(corner, 'real Files resize handle'), -112, -58)
                resized = wait(lambda: w if (w := current(desk)) and w['width'] == moved['width']-112
                               and w['height'] == moved['height']-58 else None,
                               'Files commits the final released size')
                placement = saved(desk, path, lambda p: p['width'] == resized['width'] and p['height'] == resized['height'])
                record('final resize configure commit saves size', placement=placement)

                workspace.choose(desk, 'New Desktop')
                workspace.choose(desk, 'Switch to Desktop 1')
                activate_window_menu(control, run, original['id'], desk.send)
                workspace.choose(desk, 'Send current window to Desktop 2')
                placement = saved(desk, path, lambda p: p['workspace'] == 2)
                old = current(desk)
                assert old['workspace'] == '2'
                assert workspace.model(desk)['active'] == '1'
                record('real workspace move saves the destination without changing current desktop', placement=placement)
                fd = os.pidfd_open(session['compositor_pid'])
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    assert process.wait(timeout=15) == 1
                finally:
                    os.close(fd)
            assert helpers.read(path)['windows']['files'] == placement

        run = base/'reopened'
        with helpers.launch(run, home, profile, remote=True, extra_args=flags) as (_, session):
            result['builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    workspace.expected(desk, [1, 2], 1, 'ready')
                    assert current(desk) is None
                    other = unmanaged_files(desk, home)
                    try:
                        unmanaged = wait(lambda: current(desk, other.pid), 'same application ID from unmanaged process')
                        assert unmanaged['workspace'] == '1' and rect(unmanaged) != rect(old)
                        assert helpers.read(path)['windows']['files'] == placement
                        record('an unmanaged Files window sending the standard slot hint does not claim the stored placement')
                    finally:
                        if other.poll() is None:
                            other.terminate()
                        other.wait(timeout=5)
                    wait(lambda: current(desk, other.pid) is None, 'unmanaged test window gone')
                    new = desk.open_app('Files', APP)
                    assert new['pid'] != old['pid'] and new['workspace'] == '2'
                    assert workspace.model(desk)['active'] == '2'
                    assert rect(new) == rect(old), (rect(new), rect(old))
                    assert (new['buffer']['width'], new['buffer']['height']) == (old['buffer']['width'], old['buffer']['height'])
                    assert wait(lambda: helpers.read(run/'files-state.json').get('rows'), 'new Files lists actual saved documents')
                    record('explicit reopen restores matching geometry, committed buffer and Desktop 2', rect=rect(new))
                    workspace.choose(desk, 'Close current Desktop')
                    workspace.saved(desk, profile/'state/workspaces.json', [1], 1, 3)
                finally:
                    client.close(control)

        run = base/'smaller'
        with helpers.launch(run, home, profile, remote=True, extra_args=flags) as (_, session):
            result['builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control)
                try:
                    client.configure_output(960, 640, 1.25)
                    desk = helpers.Desktop(run, session, control, client)
                    def output():
                        value = desk.state()['outputs'][0]
                        return value if (value['width'], value['height'], value['scale']) == (960, 640, 1.25) else None
                    area = wait(output, 'actual narrow fractional output')['work_area']
                    new = desk.open_app('Files', APP)
                    assert new['workspace'] == '1'
                    width = min(placement['width'], area['width'])
                    height = min(placement['height'], area['height'])
                    x = min(max(placement['x'], area['x']), area['x']+area['width']-width)
                    y = min(max(placement['y'], area['y']), area['y']+area['height']-height)
                    assert rect(new) == [x, y, width, height], (rect(new), area)
                    assert helpers.read(path)['windows']['files'] == placement
                    record('smaller fractional output clamps the rectangle and a closed workspace uses the current one',
                           rect=rect(new), scale=1.25)
                    assert (x, y) != (placement['x'], placement['y'])
                    dimensions = {name: original_output[name] for name in ('width', 'height', 'scale')}
                    changed = client.configure_output(**dimensions)
                    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == changed['configuration_id'],
                         'the original full-size output is presented')
                    restored = wait(lambda: w if (w := current(desk, new['pid'])) and rect(w) == rect(old)
                                    and not w['layout_pending'] else None, 'the same Files window recovers the full saved rectangle')
                    assert restored['id'] == new['id'] and helpers.read(path)['windows']['files'] == placement
                    record('the same Files window returns to the saved rectangle after the display grows', rect=rect(restored))
                finally:
                    client.close(control)

        assert len(set(result['builds'])) == 1
        assert reference == [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
        assert inputs() == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
