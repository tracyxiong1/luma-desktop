#!/usr/bin/env python3
"""Move fitted native and XWayland windows between real virtual outputs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
RECT = ('x', 'y', 'width', 'height')


def exercise(desk, remote, result):
    def output(height):
        if remote:
            reply = remote.configure_output(1920, height, 1)
            assert reply['status'] == 'accepted', reply
            wait(lambda: desk.state()['output_canvas']['presented_configuration_id'] == reply['configuration_id'],
                 'the remote canvas presents the requested size')
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 1920, height)
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2
                    and outputs[0]['physical_height'] == height and outputs[0]['physical_width'] == 960 else None,
                    'both outputs are ready')

    def window(app):
        return next((w for w in desk.state()['windows'] if w['app_id'] == app and w['visible'] and w['mapped']), None)

    def state_of(original):
        return next((w for w in desk.state()['windows'] if w['id'] == original['id'] and w['visible']), None)

    def capture(label, original, target, size):
        area = target['work_area']
        def ready():
            w = state_of(original)
            if (w and not w['layout_pending'] and (w['width'], w['height']) == size
                    and area['x'] <= w['x'] <= area['x'] + area['width'] - size[0]
                    and area['y'] <= w['y'] <= area['y'] + area['height'] - size[1]):
                return w
            if w:
                result.setdefault('last_observed', {})[label] = {k: w[k] for k in RECT}
            return None
        w = wait(ready, label)
        assert (w['id'], w['pid'], w['x11_id']) == (original['id'], original['pid'], original['x11_id'])
        expected = size if w['backend'] == 'x11' else tuple(round(axis*target['scale']) for axis in size)
        wait(lambda: (current := state_of(original)) and
             (current['buffer']['width'], current['buffer']['height']) == expected, label+' physical buffer')
        if w['backend'] == 'x11':
            info = subprocess.check_output(['xwininfo', '-id', str(w['x11_id'])], text=True,
                                           env=dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                                                    XAUTHORITY=desk.session['xwayland_authority']), timeout=5)
            fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
            assert [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', info, re.M)[1]) for field in fields] == [
                w[key] for key in RECT]
        result.setdefault('windows', {})[label] = dict(rect=[w[k] for k in RECT], buffer=list(expected))
        return w

    def drag(original, source, destination, dy):
        def point(output, x, y):
            # Both nested input paths take host pixels. The primary scale is 1.
            return (output['x']+round((x-output['x'])*output['scale']), round(y*output['scale']))

        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        w = state_of(original)
        x, y = w['x']+150, w['y']+(24 if w['backend']=='x11' else 15)
        desk.send('mousemove', *point(source, x-12, y), 'mousemove', *point(source, x, y), 'mousedown', 1)
        try:
            for dx in (16, 32, 52):
                desk.send('sleep', .08, 'mousemove', *point(source, x+dx, y))
            desk.send('mousemove', *point(destination, destination['x']+190, dy))
        finally:
            desk.send('mouseup', 1)
        moved = wait(lambda: w if (w := state_of(original))
                     and destination['x'] <= w['x'] < destination['x']+destination['width'] else None,
                     'the real title drag reaches the target output')
        result.setdefault('after_title_drag', {})[original['backend']] = [moved[key] for key in RECT]

    def hotplug(connected):
        reply = (remote.set_secondary_connected(connected) if remote else
                 desk.control.request('set_virtual_secondary_connected', connected=connected))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == (2 if connected else 1)
                    and outputs[0]['presented_configuration_id'] == reply['configuration_id'] else None,
                    'the connector topology is presented')

    output(800)
    notes = wait(lambda: window('org.luma.Probe'), 'real Notes is visible')
    gtk = wait(lambda: window('Gtk_probe.py'), 'real GTK XWayland window is visible')
    sizes = {w['backend']: (w['width'], w['height']) for w in (notes, gtk)}
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='maximize')
    wait(lambda: state_of(notes)['maximized'] and not state_of(notes)['layout_pending'], 'Notes is maximized')
    left, right = output(520)
    assert right['scale'] == 1.25
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='unmaximize')
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        width, height = sizes[original['backend']]
        assert left['work_area']['height'] < height <= right['work_area']['height']
        capture(label+'_primary', original, left, (width, left['work_area']['height']))
        drag(original, left, right, y)
        capture(label+'_secondary', original, right, (width, height))
    result['checks'].append('moving_to_the_larger_work_area_restores_the_original_sizes')

    primary, = hotplug(False)
    for label, original in (('notes', notes), ('gtk', gtk)):
        capture(label+'_unplugged', original, primary, (sizes[original['backend']][0], primary['work_area']['height']))
    result['checks'].append('unplug_migrates_and_refits_both_original_windows')
    left, right = hotplug(True)
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        capture(label+'_reconnected_primary', original, left, (sizes[original['backend']][0], left['work_area']['height']))
        drag(original, left, right, y)
        capture(label+'_reconnected_secondary', original, right, sizes[original['backend']])
    result['checks'].append('moving_to_the_recreated_output_restores_size_again')
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        drag(original, right, left, y)
        capture(label+'_moved_back', original, left, (sizes[original['backend']][0], left['work_area']['height']))
    result['checks'].append('moving_back_to_the_shorter_work_area_refits_both_windows')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    report = Path(tempfile.mkdtemp(prefix='floating-cross-output-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    paths = ('scripts/verify-floating-cross-output.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py',
             'crates/luma-compositor/src/grabs/move_grab.rs', 'crates/luma-compositor/src/window_layout.rs',
             'crates/luma-compositor/src/winit/virtual_secondary.rs')
    result = dict(passed=False, remote=args.remote_input, checks=[], sources={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    flags = ('--profile', 'release', '--with-x11', '--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        with tempfile.TemporaryDirectory(prefix='luma-cross-output-home-') as directory:
            run = report/'session'
            with SESSION['launch'](run, Path(directory), None, remote=args.remote_input, extra_args=flags) as (process, session):
                result['core'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, result)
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
