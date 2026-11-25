#!/usr/bin/env python3
"""Pause an actual Wayland client between accepting a size and replacing its buffer."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from control_client import ControlClient
from application_model import install_fixture_entry
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP = 'org.luma.StartupFitProbe'
CLIENT = ROOT/'tests/clients/startup-fit.c'


def build_client(directory):
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    xml = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml'
    binary = directory/'startup-fit'
    for mode, name in (('client-header', 'xdg-shell-client.h'), ('private-code', 'xdg-shell.c')):
        subprocess.run([scanner, mode, xml, directory/name], check=True)
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(ROOT/'.local/sysroot/usr/include'), '-I'+str(directory), CLIENT,
                    directory/'xdg-shell.c', '-l:libwayland-client.so.0', '-o', binary], check=True)
    return binary


def exercise(desk, remote, binary, report, result):
    control = desk.control
    def state():
        return control.state()['state']

    def configure(width, height):
        reply = (remote.configure_output(width, height, 1) if remote else
                 control.request('configure_output', width=width, height=height, scale=1))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: value if (value := state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'requested output is presented')['work_area']

    area = result['work_area'] = configure(640, 480)

    def window():
        return next((w for w in state()['windows'] if w['app_id'] == APP), None)

    def by_id(window_id):
        return next((w for w in state()['windows'] if w['id'] == window_id), None)

    @contextmanager
    def client(label):
        fifo = report/(label+'.commands')
        os.mkfifo(fifo, mode=0o600)
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        desktop = f'{APP}.{label}.desktop'
        try:
            install_fixture_entry(desk.run/'data', desktop, 'Startup Fit '+label,
                                  [binary, fifo], visible=True, app_ids=[APP])
            desk.request_app(desktop)
            yield fd
        finally:
            if window():
                os.write(fd, b'q')
                wait(lambda: window() is None, 'the probe withdraws its window')
            os.close(fd)
            fifo.unlink()

    def presented(item):
        return item['id'] in control.request('metrics')['presented_windows']

    def sample(item):
        return {name: item[name] for name in ('id', 'pid', 'visible', 'mapped', 'active', 'x', 'y',
                                              'width', 'height', 'buffer')}

    def awaiting_buffer():
        item = window()
        if item and (item['width'], item['height']) == (area['width'], area['height']):
            if item['buffer']['width'] == 900 and item['buffer']['height'] == 620:
                return item
        return None

    def hidden(label):
        item = wait(awaiting_buffer, 'client committed the matching geometry on its oversized buffer')
        result[label] = dict(**sample(item), presented=presented(item))
        assert not any(result[label][field] for field in ('visible', 'mapped', 'active', 'presented')), result[label]
        return item

    with client('responsive') as fd:
        pending = hidden('responsive_pending')
        os.write(fd, b'f')
        item = wait(lambda: w if (w := window()) and presented(w) else None,
                    'the original window is presented with its replacement buffer')
        assert item['id'] == pending['id'] and item['visible'] and item['mapped'] and item['active']
        assert all(item['buffer'][axis] == area[axis] for axis in ('width', 'height'))
        result['responsive_presented'] = sample(item)
        result['checks'].append('stale_buffer_never_mapped_before_replacement')

    with client('timeout'):
        pending = hidden('timeout_pending')
        started = time.monotonic()
        item = wait(lambda: w if (w := window()) and presented(w) else None,
                    'the compositor eventually presents a window which kept its old buffer', 2)
        assert item['id'] == pending['id'] and item['buffer']['width'] == 900 and item['mapped']
        result['timeout_presented'] = sample(item)
        result['timeout_after_snapshot_ms'] = round((time.monotonic()-started)*1000)
        result['checks'].append('unresponsive_resize_uses_the_visible_fallback')

    with client('withdrawn') as fd:
        pending = hidden('withdrawn_pending')
        os.write(fd, b'q')
        wait(lambda: window() is None, 'the waiting client destroys its role')
        time.sleep(.3)
        assert window() is None and not presented(pending)
        result['checks'].append('destroyed_window_never_maps_from_the_timer')

    with client('remapped') as fd:
        pending = hidden('remap_pending')
        os.write(fd, b'u')
        wait(lambda: (item := by_id(pending['id'])) and item['buffer']['width'] is None,
             'the waiting role commits a null buffer')
        time.sleep(.3)
        assert not by_id(pending['id'])['mapped'] and not presented(pending)
        os.write(fd, b'r')
        item = wait(lambda: w if (w := by_id(pending['id'])) and presented(w) else None,
                    'an empty commit reconfigures the same role and maps its new buffer')
        assert (item['width'], item['height']) == (500, 300)
        assert (item['buffer']['width'], item['buffer']['height']) == (500, 300)
        result['remap_presented'] = sample(item)
        result['checks'].append('null_buffer_cancels_the_fit_and_the_role_can_remap')

    area = configure(800, 660)
    with client('resized-output') as fd:
        pending = hidden('before_output_change')
        area = configure(640, 480)
        assert not presented(pending), 'the old frame has not been presented'
        os.write(fd, b'f')
        item = wait(lambda: w if (w := window()) and presented(w) else None,
                    'the original window is first presented after an output change')
        result['after_output_change'] = sample(item)
        assert item['id'] == pending['id'] and item['active']
        for axis in ('width', 'height'):
            assert item[axis] == item['buffer'][axis] == area[axis], sample(item)
        result['checks'].append('first_presentation_fits_the_latest_output')

        configure(1280, 900)
        def expanded():
            w = by_id(pending['id'])
            if w and not w['layout_pending'] and (w['buffer']['width'], w['buffer']['height']) == (900, 620):
                return w
            return None
        item = wait(expanded, 'the original window returns to its requested size')
        assert item['active'] and item['pid'] == pending['pid']
        assert (item['width'], item['height']) == (900, 620)
        result['after_output_growth'] = sample(item)
        result['checks'].append('a_window_first_seen_on_a_narrow_output_recovers_its_requested_size')

    area = configure(640, 480)
    with client('expanded-output') as fd:
        pending = hidden('before_early_output_growth')
        configure(1280, 900)
        # The initial buffer is already the right size if the output has grown.
        if not presented(pending):
            os.write(fd, b'f')
        item = wait(lambda: w if (w := window()) and presented(w) else None,
                    'the original window is first presented after the output grows')
        result['after_early_output_growth'] = sample(item)
        assert item['id'] == pending['id'] and item['active']
        assert (item['width'], item['height']) == (900, 620)
        assert (item['buffer']['width'], item['buffer']['height']) == (900, 620)
        result['checks'].append('first_presentation_recovers_the_requested_size_if_the_output_grows')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    report = Path(tempfile.mkdtemp(prefix='startup-window-presentation-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    source_paths = [CLIENT, Path(__file__).resolve(), ROOT/'scripts/verify-session-profile.py', *(ROOT/'crates/luma-compositor/src'/path for path in
                    ('focus.rs', 'handlers/compositor.rs', 'handlers/scaling.rs', 'startup_fit.rs',
                     'state.rs', 'window_layout.rs', 'window_placement.rs'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], sources={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths if path.exists()})
    flags = ('--profile', 'release')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        with tempfile.TemporaryDirectory(prefix='luma-startup-fit-') as temporary:
            directory = Path(temporary)
            binary = build_client(directory)
            result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
            home = directory/'home'
            home.mkdir()
            run = report/'session'
            with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input, extra_args=flags) as (process, session):
                result['core'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, binary, report, result)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
