#!/usr/bin/env python3
"""Move, resize and reopen a managed Wayland window across a Core failure."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import time

from control_client import ControlClient
from qt_runtime import PREFIX_ENV, prepare
from validation import path_identity, record_bundle_seal, verification_root, wait
from validation_dock import activate_window_menu, bottom_dock_width
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_validation', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
APP = 'org.luma.Files'


def inputs(product):
    paths = [path.relative_to(product) for path in (product/'crates/luma-compositor/src').rglob('*.rs')]
    paths += [Path(name) for name in ('Cargo.lock', 'files/main.py', 'files/Files.qml', 'shell/WorkspaceMenu.qml',
              'scripts/run-session.py', 'scripts/session_profile.py', 'scripts/application_service.py')]
    harness = [Path(__file__).resolve(), *[ROOT/'scripts'/name for name in (
        'verify-session-profile.py', 'verify-workspace-profile.py', 'validation.py',
        'validation_dock.py', 'validation_remote.py', 'qt_runtime.py')]]
    return {
        **{str(path): hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sorted(paths)},
        **{str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in harness},
    }


def rect(window):
    return [window[k] for k in ('x', 'y', 'width', 'height')]


def diagnostic(desk):
    return helpers.read(desk.run/'files-state.json').get('ui', {})


def current(desk, pid=None):
    return next((w for w in desk.state()['windows'] if w['app_id'] == APP and w['mapped']
                 and w['buffer'] and (pid is None or w['pid'] == pid)), None)


def folder_heading(desk):
    view = diagnostic(desk)
    window = current(desk)
    if (window and view.get('folderTitleIcon') and view['resizeFrame']['width'] == window['width']
            and len(view['tabTargets']) == 1):
        return view['tabTargets'][0]['geometry']


def drag(desk, frame, dx, dy, *, window=None, resize=False, step_delay=.06):
    w = window if window is not None else current(desk)
    scale = desk.state()['outputs'][0]['scale']
    x = round((w['x'] - w['geometry_offset']['x'] + frame['x'] + frame['width']/2)*scale)
    y = round((w['y'] - w['geometry_offset']['y'] + frame['y'] + frame['height']/2)*scale)
    pressed_at = time.monotonic()
    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        if resize:
            wait(lambda: desk.control.request('metrics')['pointer_resize_window'] == w['id'],
                 'Files accepts the resize before the first motion')
        for i in range(1, 5):
            desk.send('sleep', step_delay, 'mousemove', x+round(dx*scale*i/4), y+round(dy*scale*i/4))
    finally:
        desk.send('mouseup', 1)
    return pressed_at


def saved(desk, path, predicate):
    def committed():
        status = desk.state()['window_placement_storage']
        value = helpers.read(path).get('windows', {}).get('files')
        return value if status['status'] == 'saved' and value and predicate(value) else None
    return wait(committed, 'confirmed Files placement')


def unmanaged_files(desk, home, product):
    state = desk.run/'unmanaged-state'
    state.mkdir(mode=0o700)
    env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=desk.session['runtime'],
               WAYLAND_DISPLAY=desk.session['wayland_display'], QT_QPA_PLATFORM='wayland',
               DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'],
               XDG_CONFIG_HOME=str(desk.run/'unmanaged-config'), XDG_DATA_HOME=str(desk.run/'unmanaged-data'),
               XDG_STATE_HOME=str(state), LUMA_MANAGED_FILES_TABS='save',
               XDG_CACHE_HOME=str(desk.run/'unmanaged-cache'),
               QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1')
    prepare_qt = prepare
    if product != ROOT:
        env[PREFIX_ENV] = str(product/'.local/qt-wayland')
        prepare_qt = runpy.run_path(str(product/'scripts/qt_runtime.py'))['prepare']
    env, qt = prepare_qt(env, desk.session['qt_wayland'])
    if qt['mode'] == 'luma':
        assert qt['build_manifest_sha256'] == desk.session['qt_build']['build_manifest_sha256']
    for name in ('DISPLAY', 'LUMA_CONTROL_TOKEN', 'LUMA_APPLICATION_INSTANCE', 'LUMA_FILES_STATE_LOG'):
        env.pop(name, None)
    with (desk.run/'unmanaged-files.log').open('xb') as log:
        return subprocess.Popen([str(product/'.local/venv/bin/python'), str(product/'files/main.py')],
                                cwd=product, env=env, stdout=log, stderr=log)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--resize-reflow', action='store_true')
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
    selected_profile = bundle['profile'] if bundle else args.profile
    flags = ('--profile', selected_profile)
    base = verification_root(ROOT)/f'window-placement-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True)
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    (home/'document.txt').write_text('a saved local document\n')
    profile = base/'profile'
    path = profile/'state/window-placements.json'
    result = dict(passed=False, checks=[], source_sha256=inputs(product), builds=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    reference = [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]

    def record(name, **fields):
        result['checks'].append(dict(name=name, passed=True, **fields))
        print(name, flush=True)

    def open_files(desk):
        if not bundle:
            # Wait for the three pins and demo Notes, without the transient
            # unmanaged entry. A click
            # using the preceding layout can activate the adjacent switcher.
            def ready():
                snapshot = helpers.read(desk.run/'shell-state.json')
                ui = snapshot.get('switcher_ui', {})
                rows = ui.get('dock_buttons', [])
                if len(rows) != 4 or not any(b['desktop_id'] == 'org.luma.Notes.desktop' and b['window_count'] for b in rows):
                    return False
                state = desk.state()
                output = state['outputs'][0]
                width = bottom_dock_width(state, output['width'])
                dock = next((w for w in state['windows'] if w.get('shell_panel') == 'dock'), None)
                trash = next((c['geometry'] for c in ui['dock_controls'] if c['key'] == 'trash'), None)
                return (not ui['active'] and state['dock_items'] == len(rows) and dock and dock['visible']
                        and dock['width'] == width and dock['buffer']
                        and dock['buffer']['width'] == int(width * output['scale'] + 0.5)
                        and abs(2*dock['x'] + width - output['width']) <= 1
                        and trash and abs(trash['x'] + trash['width'] - (width - 8)) <= 1
                        and not any(b['desktop_id'] == 'org.luma.Files.desktop' and b['window_count'] for b in rows))
            wait(ready, 'Launcher follows the settled demo and pinned application entries')
        return desk.open_app('Files', APP)

    def record_core(session):
        result['builds'].append(session['compositor_build']['sha256'])
        if bundle:
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert executable == product/'target'/selected_profile/'luma-compositor'

    try:
        run = base/'original'
        with launch(run, home, profile, extra_args=flags) as (process, session):
            record_core(session)
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                original_output = desk.state()['outputs'][0]
                if args.resize_reflow:
                    # A demo Notes window can align its bottom edge at y=620,
                    # one pixel from the desired free resize. Keep the exact
                    # size assertions independent of the window snapping test.
                    notes = wait(lambda: desk.window('org.luma.Probe'), 'demo Notes before the resize')
                    activate_window_menu(control, run, notes['id'], desk.send, operation='minimize')
                    wait(lambda: any(w['id'] == notes['id'] and w['minimized'] for w in desk.state()['windows']),
                         'demo Notes is no longer a snap target')
                original = open_files(desk)
                activate_window_menu(control, run, original['id'], desk.send)
                title = wait(lambda: diagnostic(desk).get('chrome', {}).get('drag'), 'real Files titlebar')
                drag(desk, title, 73, 21)
                moved = wait(lambda: w if (w := current(desk)) and w['x'] == original['x']+73
                             and w['y'] == original['y']+21 else None, 'Files moved')
                position = saved(desk, path, lambda p: p['workspace'] == 1)
                assert moved['width'] == original['width']
                record('actual titlebar drag saves committed position', placement=position)

                def corner(expected_size=None):
                    frame = diagnostic(desk).get('resizeFrame', {})
                    if expected_size is not None and (frame.get('width'), frame.get('height')) != expected_size:
                        return None
                    item = next((h for h in frame.get('handles', [])
                                 if h['name'] == 'bottomRight'), None)
                    return dict(x=item['x'], y=item['y'], width=item['w'], height=item['h']) if item else None
                drag(desk, wait(corner, 'real Files resize handle'), -112, -58, resize=True)
                resized = wait(lambda: w if (w := current(desk)) and w['width'] == moved['width']-112
                               and w['height'] == moved['height']-58 else None,
                               'Files commits the final released size')
                placement = saved(desk, path, lambda p: p['width'] == resized['width'] and p['height'] == resized['height'])
                record('final resize configure commit saves size', placement=placement)

                if args.resize_reflow:
                    x, y, width, height = rect(resized)
                    frame = wait(lambda: corner((width, height)), 'Files publishes the committed resize handle')
                    result['resize_reflow_input'] = {'handle': frame, 'committed_window': rect(resized)}
                    px = x - resized['geometry_offset']['x'] + frame['x'] + frame['width']//2
                    py = y - resized['geometry_offset']['y'] + frame['y'] + frame['height']//2
                    pid = resized['pid']
                    preferred = [x,y,width-44,height-32]
                    stopped = False
                    desk.send('mousemove', px, py, 'mousedown', 1)
                    try:
                        wait(lambda: control.request('metrics')['pointer_resize_window'] == resized['id'],
                             'the compositor accepts the Files resize request')
                        desk.send('mousemove', px-16, py-12)
                        wait(lambda: (w := current(desk,pid)) and rect(w) == [x,y,width-16,height-12],
                             'Files first paints a held resize')
                        os.kill(pid, signal.SIGSTOP)
                        stopped = True
                        wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),
                             'the isolated Files client pauses')
                        desk.send('mousemove', px-44, py-32)
                        desk.send('mouseup', 1)
                        wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the resize releases before shrinking')
                        changed = control.request('configure_output', width=640, height=480, scale=1)
                        assert changed['status'] == 'accepted', changed
                        area = wait(lambda: (o := desk.state()['outputs'][0])
                                     and o['configuration_id'] == changed['configuration_id'] and o['work_area'],
                                    'the smaller work area is applied')
                        assert helpers.read(path)['windows']['files'] == placement
                    finally:
                        if stopped:
                            os.kill(pid,signal.SIGCONT)
                        if control.request('metrics')['pointer_buttons_pressed']:
                            desk.send('mouseup', 1)
                    observation = result['release_output_change'] = {'work_area':area,'preferred':preferred}
                    def fitted():
                        w = current(desk,pid)
                        observation['final'] = w
                        return (w and not w['layout_pending']
                                and w['width'] == min(preferred[2],area['width'])
                                and w['height'] == min(preferred[3],area['height'])
                                and w['x']+w['width'] <= area['x']+area['width']
                                and w['y']+w['height'] <= area['y']+area['height'])
                    wait(fitted, 'the released Files window fits the new output')
                    placement = saved(desk,path,lambda p: rect(p) == preferred)
                    dimensions = {k:original_output[k] for k in ('width','height','scale')}
                    grown = control.request('configure_output', **dimensions)
                    assert grown['status'] == 'accepted', grown
                    wait(lambda: (w := current(desk,pid)) and not w['layout_pending'] and rect(w) == preferred,
                         'Files recovers the released preferred rectangle')
                    record('output shrink during release preserves the preferred Files placement', placement=placement)

                if not bundle:
                    resized = current(desk)
                    x, y, width, height = rect(resized)
                    heading = wait(lambda: folder_heading(desk), 'single folder heading after resize')
                    drag(desk, heading, -64, 24)
                    wait(lambda: rect(current(desk)) == [x-64, y+24, width, height],
                         'dragging the folder name moves the same window')
                    drag(desk, diagnostic(desk)['chrome']['drag'], 64, -24)
                    wait(lambda: rect(current(desk)) == rect(resized), 'title bar gap returns Files to its origin')
                    record('folder heading and blank title bar both move the resized window', size=[width, height])

                    def double_click_heading():
                        box = wait(lambda: folder_heading(desk), 'folder heading in the current title bar')
                        w = current(desk)
                        px, py = [round(w[k]-w['geometry_offset'][k]+box[k]+box[length]/2)
                                  for k, length in [('x', 'width'), ('y', 'height')]]
                        desk.send('mousemove', px, py, 'click', 1, 'sleep', .08, 'click', 1)

                    double_click_heading()
                    wait(lambda: (w := current(desk))['maximized'] and not w['layout_pending'],
                         'double clicking the folder title fills the work area')
                    double_click_heading()
                    wait(lambda: (w := current(desk))['id'] == original['id'] and not w['maximized']
                         and not w['layout_pending'] and rect(w) == rect(resized),
                         'double clicking the filled heading restores the exact frame')
                    record('folder title double click fills and restores the original frame', rectangle=rect(resized))

                workspace.choose(desk, 'New Desktop')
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
        with launch(run, home, profile, remote=True, extra_args=flags) as (_, session):
            record_core(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    workspace.expected(desk, [1, 2, 3], 1, 'ready')
                    assert current(desk) is None
                    other = unmanaged_files(desk, home, product)
                    try:
                        def unmanaged_window():
                            if other.poll() is not None:
                                raise AssertionError('unmanaged Files exited early, see unmanaged-files.log')
                            return current(desk, other.pid)
                        unmanaged = wait(unmanaged_window, 'same application ID from unmanaged process')
                        assert unmanaged['workspace'] == '1' and rect(unmanaged) != rect(old)
                        assert helpers.read(path)['windows']['files'] == placement
                        record('an unmanaged Files window sending the standard slot hint does not claim the stored placement')
                    finally:
                        if other.poll() is None:
                            other.terminate()
                        other.wait(timeout=5)
                    wait(lambda: current(desk, other.pid) is None, 'unmanaged test window gone')
                    new = open_files(desk)
                    assert new['pid'] != old['pid'] and new['workspace'] == '2'
                    assert workspace.model(desk)['active'] == '2'
                    assert rect(new) == rect(old), (rect(new), rect(old))
                    assert (new['buffer']['width'], new['buffer']['height']) == (old['buffer']['width'], old['buffer']['height'])
                    assert wait(lambda: helpers.read(run/'files-state.json').get('rows'), 'new Files lists actual saved documents')
                    record('explicit reopen restores matching geometry, committed buffer and Desktop 2', rect=rect(new))
                    workspace.choose(desk, 'Close current Desktop')
                    workspace.saved(desk, profile/'state/workspaces.json', [1, 3], 1, 4)
                    migrated = dict(placement, workspace=1)
                    assert saved(desk, path, lambda value: value == migrated) == migrated
                    survivor = current(desk, new['pid'])
                    assert survivor['id'] == new['id'] and survivor['workspace'] == '1' and rect(survivor) == rect(new)
                    record('desktop closure persists the exact destination while preserving the original live window',
                           placement=migrated)
                    workspace.choose(desk, 'Switch to Desktop 3')
                    workspace.saved(desk, profile/'state/workspaces.json', [1, 3], 3, 4)
                finally:
                    client.close(control)

        run = base/'smaller'
        with launch(run, home, profile, remote=True, extra_args=flags) as (_, session):
            record_core(session)
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control)
                try:
                    client.configure_output(960, 640, 1.25)
                    desk = helpers.Desktop(run, session, control, client)
                    def output():
                        value = desk.state()['outputs'][0]
                        return value if (value['width'], value['height'], value['scale']) == (960, 640, 1.25) else None
                    area = wait(output, 'actual narrow fractional output')['work_area']
                    workspace.expected(desk, [1, 3], 3, 'ready')
                    new = open_files(desk)
                    assert new['workspace'] == '1'
                    width = min(placement['width'], area['width'])
                    height = min(placement['height'], area['height'])
                    x = min(max(placement['x'], area['x']), area['x']+area['width']-width)
                    y = min(max(placement['y'], area['y']), area['y']+area['height']-height)
                    assert rect(new) == [x, y, width, height], (rect(new), area)
                    assert helpers.read(path)['windows']['files'] == migrated
                    record('reopening from Desktop 3 uses the migration destination and clamps the rectangle',
                           rect=rect(new), scale=1.25)
                    assert (x, y) != (placement['x'], placement['y'])
                    dimensions = {name: original_output[name] for name in ('width', 'height', 'scale')}
                    changed = client.configure_output(**dimensions)
                    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == changed['configuration_id'],
                         'the original full-size output is presented')
                    restored = wait(lambda: w if (w := current(desk, new['pid'])) and rect(w) == rect(old)
                                    and not w['layout_pending'] else None, 'the same Files window recovers the full saved rectangle')
                    assert restored['id'] == new['id'] and helpers.read(path)['windows']['files'] == migrated
                    record('the same Files window returns to the saved rectangle after the display grows', rect=rect(restored))
                    if not bundle:
                        tab = wait(lambda: folder_heading(desk), 'restored folder heading on the remote output')
                        icon = dict(tab, x=tab['x']+6, width=16)
                        drag(desk, icon, -48, 20)
                        wait(lambda: (w := current(desk))['id'] == restored['id']
                             and rect(w) == [restored['x']-48, restored['y']+20, restored['width'], restored['height']],
                             'remote folder icon drag moves the restored window')
                        record('remote input moves Files by its single folder icon')
                finally:
                    client.close(control)

        assert len(set(result['builds'])) == 1
        assert reference == [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
        assert inputs(product) == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('Window placement acceptance failed. See result.json.')


if __name__ == '__main__':
    main()
