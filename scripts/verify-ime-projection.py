#!/usr/bin/env python3
"""Place and click a real Fcitx candidate in a projected Wayland window."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import runpy
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
NOTES = 'org.luma.Probe'


def exercise(desk, result):
    def output():
        return desk.state()['outputs'][1]

    def note():
        return desk.window(NOTES)

    def editor():
        return SESSION['read'](desk.run/'qt-ime.json')

    if desk.remote:
        desk.remote.configure_output(1280, 600, 1)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 1280, 600)
    wait(lambda: output()['physical_height'] == 600, 'dual physical output is ready')
    reply = (desk.remote.set_secondary_rotation(90) if desk.remote else
             desk.control.request('configure_virtual_output', output=output()['name'], scale=2.0, rotation=90))
    assert reply['status'] == 'accepted', reply
    right = wait(lambda: mode if (mode := output())['presented_configuration_id'] >= reply['configuration_id']
                 and mode['rotation'] == 90 else None, 'rotated 2x secondary is presented')
    app = wait(note, 'original Notes window')
    activate_window_menu(desk.control, desk.run, app['id'], desk.send, operation='move_to_other_display')

    def moved():
        window = note()
        if window:
            result['last_window'] = {key: window[key] for key in ('x', 'y', 'width', 'height', 'layout_pending')}
            if window['x'] >= right['x'] and not window['layout_pending']:
                return window

    window = wait(moved, 'original Notes moves to the rotated secondary')
    assert window['id'] == app['id'] and window['pid'] == app['pid']
    area = right['work_area']
    scale = min(area[axis]/window[axis] for axis in ('width', 'height'))
    assert 0 < scale < 1, (area, window)
    visual = {axis: max(area[axis], min(window[axis], area[axis] + area[extent] - window[extent]*scale))
              for axis, extent in (('x', 'width'), ('y', 'height'))}

    def physical(x, y):
        px = (visual['x'] + (x-window['x'])*scale - right['x']) * right['scale']
        py = (visual['y'] + (y-window['y'])*scale - right['y']) * right['scale']
        return round(640 + right['physical_width'] - py), round(px)

    origin_x = window['x'] - window['geometry_offset']['x']
    origin_y = window['y'] - window['geometry_offset']['y']
    desk.send('mousemove', *physical(origin_x+100, origin_y+140), 'click', 1)
    wait(lambda: editor().get('focused'), 'click gives the original Notes editor focus')
    prefix = '12345678901234567890123456'
    desk.send('key', 'ctrl+a', 'BackSpace')
    desk.send('type', '--clearmodifiers', '--', prefix)
    wait(lambda: editor().get('text') == prefix, 'original editor positions the caret near the right edge')
    desk.send('key', 'ctrl+space')
    desk.send('type', '--clearmodifiers', '--', 'nihao')
    wait(lambda: editor().get('preedit', '').replace(' ', '') == 'nihao', 'real Fcitx Pinyin preedit')
    popup = wait(lambda: next(iter(note()['input_popups']), None), 'actual candidate popup buffer')
    cursor = popup['cursor']
    source_left = math.ceil(window['x'] + (area['x']-visual['x'])/scale)
    source_right = math.floor(window['x'] + (area['x']+area['width']-visual['x'])/scale)
    expected_x = max(source_left, min(cursor['x'], source_right - popup['width']))
    old_x = max(right['x'], min(cursor['x'], right['x']+right['width']-popup['width']))
    result.update(output=right, window={key:window[key] for key in ('x','y','width','height','id','pid')},
                  projection=scale, popup=popup, expected_x=expected_x, unprojected_output_x=old_x)
    assert abs(expected_x - old_x) > 8, result
    assert abs(popup['x'] - expected_x) <= 1, result
    result['checks'].append('candidate is constrained in the projected window’s source coordinates')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'projected-candidate.png',
            desk.session['host_window'])
    desk.send('mousemove', *physical(popup['x']+18, popup['y']+15), 'click', 1)
    wait(lambda: editor().get('text') == prefix+'你好' and not editor().get('preedit'),
         'real click on the rotated projected candidate commits Chinese')
    assert note()['id'] == app['id'] and note()['pid'] == app['pid']
    result['checks'].append('clicking the projected candidate commits into the original Notes window')


def exercise_seam(desk, result):
    def note():
        return desk.window(NOTES)

    def editor():
        return SESSION['read'](desk.run/'qt-ime.json')

    def popup():
        return next(iter(note()['input_popups']), None)

    if desk.remote:
        desk.remote.configure_output(1600, 800, 1)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 1600, 800)
    left, right = wait(lambda: outputs if (outputs := desk.state()['outputs'])[0]['width'] == 800 else None,
                       'both virtual displays reach the mixed-scale geometry')
    seam = right['x']
    assert left['scale'] == 1 and right['scale'] == 1.25 and right['rotation'] == 0
    original = wait(note, 'Notes is visible on the primary')
    assert original['width'] <= right['width'] and original['height'] <= right['height']
    desk.send('mousemove', original['x'] + 100, original['y'] + 150, 'click', 1,
              'key', 'ctrl+a', 'BackSpace')
    wait(lambda: editor().get('focused'), 'the original Notes editor is focused')
    prefix = '1234567890' * 4
    desk.send('type', '--clearmodifiers', '--', prefix)
    wait(lambda: editor().get('text') == prefix, 'the editor positions the caret to the right of its center')
    desk.send('key', 'ctrl+space')
    desk.send('type', '--clearmodifiers', '--', 'nihao')
    wait(lambda: editor().get('preedit', '').replace(' ', '') == 'nihao', 'Fcitx starts composing in the original window')
    before = wait(popup, 'candidate is ready on the primary')
    assert before['cursor']['x'] < seam and before['x'] + before['width'] <= seam, before
    caret_offset = before['cursor']['x'] - original['x']
    assert original['width']/2 + 20 < caret_offset < original['width'], (original, before)
    distance_to_seam = int((caret_offset + original['width']/2) / 2)
    sx, sy = original['x'] + 150, original['y'] + 24

    def move_on_primary(destination):
        desk.send('mousemove', destination + 150, sy)
        return wait(lambda: p if (p := popup()) and note()['x'] == destination
                    and p['cursor']['x'] == destination + caret_offset else None,
                    'the active candidate follows the moving Notes window')

    desk.send('mousemove', sx, sy, 'mousedown', 1)
    try:
        midpoint = seam - distance_to_seam
        for step in (0.25, 0.5, 0.75):
            desk.send('sleep', .06, 'mousemove', sx + round((midpoint-original['x'])*step), sy)
        across = move_on_primary(midpoint)
        window = note()
        result.update(seam=seam, popup_before=before, popup_across=across,
                      spanning_window={key:window[key] for key in ('x','y','width','height','id')})
        assert window['x'] + window['width']/2 < seam < across['cursor']['x'], result
        assert across['x'] >= seam and across['x'] + across['width'] <= seam + right['width'], result
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'cross-seam-candidate.png',
                desk.session['host_window'])
        returned = move_on_primary(midpoint-100)
        assert returned['cursor']['x'] < seam and returned['x'] + returned['width'] <= seam, returned
        result['popup_returned'] = returned
        result['checks'].append('a held title drag moves the candidate between outputs with the caret')
        desk.send('mousemove', left['physical_width'] + round(200*right['scale']), round(sy*right['scale']))
        wait(lambda: note()['x'] >= seam, 'the whole window moves to the secondary')
    finally:
        desk.send('mouseup', 1)
    right_popup = wait(lambda: p if (p := popup()) and p['x'] >= seam and not note()['layout_pending']
                       else None, 'the original candidate is visible after the window is dropped')
    x = left['physical_width'] + round((right_popup['x'] - seam + 18)*right['scale'])
    y = round((right_popup['y'] - right['y'] + 15)*right['scale'])
    desk.send('mousemove', x, y, 'click', 1)
    wait(lambda: editor().get('text') == prefix+'你好' and not editor().get('preedit'),
         'the real pointer selects the candidate on the secondary')
    assert note()['id'] == original['id'] and note()['pid'] == original['pid']
    result['checks'].append('the same composition accepts a candidate click after crossing the seam')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--across-seam', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='ime-projection-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir()
    paths = ('crates/luma-compositor/src/handlers/text_input.rs', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
             'crates/luma-compositor/src/window_layout.rs', 'shell/Probe.qml', 'scripts/verify-ime-projection.py')
    result = dict(passed=False, remote=args.remote_input, across_seam=args.across_seam, checks=[],
                  sources={path:hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    try:
        scale = '1.25' if args.across_seam else '2'
        flags = ('--profile','release','--with-ime','--with-virtual-dual-output','--virtual-secondary-scale',scale)
        if args.across_seam and not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        with SESSION['launch'](run, home, None, remote=args.remote_input, extra_args=flags) as (process, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    verify = exercise_seam if args.across_seam else exercise
                    verify(SESSION['Desktop'](run, session, control, remote), result)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
