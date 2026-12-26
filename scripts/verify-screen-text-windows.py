#!/usr/bin/env python3
"""Check window-only capture, real occlusion and revoked authorization."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SHARED = runpy.run_path(str(ROOT/'scripts/verify-screen-text.py'))
HELPERS, LOCK = SHARED['HELPERS'], SHARED['LOCK']
APP, PORTAL = SHARED['APP'], SHARED['PORTAL']
CHOOSER = 'Choose a Window'
PREVIEW = 'Preview Window Text'
NOTE = 'org.luma.Probe'
FILES = 'org.luma.Files'
MARKER = 'ISOLATED WINDOW TEXT'
COVER = 'COVERING FILES'


def exercise(desk, a11y, commands, result, record):
    runtime = Path(desk.session['runtime'])
    images = runtime/'screenshots'
    control = desk.control

    note = wait(lambda: desk.window(NOTE), 'real Notes window is mapped')
    desk.click(note, dict(x=110, y=205, width=0, height=0))
    desk.send('type', '--clearmodifiers', '--', MARKER)
    wait(lambda: HELPERS['read'](desk.run/'qt-ime.json').get('text') == MARKER, 'actual Notes content')

    files = desk.open_app('Files', FILES)
    activate_window_menu(control, desk.run, files['id'], desk.send, operation='maximize')
    cover = wait(lambda: w if (w := desk.window(FILES)) and w['maximized'] and not w['layout_pending'] else None,
                 'covering Files window')
    assert cover['x'] <= note['x'] and cover['y'] <= note['y']
    assert cover['x']+cover['width'] >= note['x']+note['width']
    assert cover['y']+cover['height'] >= note['y']+note['height']
    app_pid = desk.open_app('Screen Text', APP)['pid']

    def retarget(pid):
        wait(lambda: a11y.request('retarget', pid=pid), 'real accessible application')

    def portal(title):
        return wait(lambda: w if (w := SHARED['window'](desk, PORTAL, title)) and w['active'] else None, title)

    def restored():
        wait(lambda: desk.window(APP) and not desk.window(PORTAL), 'native result window is restored')
        retarget(app_pid)
        assert not list(images.iterdir())

    def chooser():
        app = wait(lambda: desk.window(APP), 'native Screen Text entry')
        if not app['active']:
            activate_window_menu(control, desk.run, app['id'], desk.send)
            app = wait(lambda: w if (w := desk.window(APP)) and w['active'] else None,
                       'original Screen Text window receives focus')
        retarget(app_pid)
        if result['compact_chooser']:
            # A second Qt decoration shifts the content below the click target.
            def single_frame():
                current = desk.window(APP)
                bounds = SHARED['frame_rect'](a11y, 'Screen Text')
                return current and list(bounds[2:]) == [current['width'], current['height']]
            wait(single_frame, 'Screen Text has one client-drawn frame')
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'screen-text.png',
                    desk.session['host_window'])
            record('Screen Text window and accessible frame have the same dimensions')
        SHARED['click'](desk, a11y, app, 'Screen Text', 'Read Window…')
        window = portal(CHOOSER)
        pid = wait(lambda: SHARED['review_pid'](desk.run), 'trusted window list process')
        retarget(pid)
        rows = a11y.snapshot()
        assert not any(node.get('name', '').endswith(' · '+APP) for node in rows)
        return window, pid

    def select_note(window):
        SHARED['click'](desk, a11y, window, CHOOSER, 'Luma Notes · '+NOTE)

    def next_preview(window, pid, source):
        SHARED['click'](desk, a11y, window, CHOOSER, 'Preview Window')
        picker = portal(PREVIEW)
        retarget(wait(lambda: child if (child := SHARED['review_pid'](desk.run)) and child != pid else None,
                      'separate window preview process'))
        assert a11y.node(f'0, 0 · {source["width"]} × {source["height"]}')
        assert not a11y.find('Capture area')
        return picker

    if result['compact_chooser']:
        def resize(width, height):
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                           env=desk.env, check=True, timeout=5)

            def presented():
                state = desk.state()
                canvas = state['output_canvas']
                output = state['outputs'][0]
                if ((output['physical_width'], output['physical_height']) == (width, height)
                        and (canvas is None or canvas['configuration_id'] == canvas['presented_configuration_id'])):
                    return output['work_area']

            return wait(presented, f'actual private output {width}×{height}')

        window, pid = chooser()
        original_id = window['id']
        file_row = 'home — Files · '+FILES
        note_row = 'Luma Notes · '+NOTE
        key = 'Down' if a11y.node(file_row)['rect'][1] < a11y.node(note_row)['rect'][1] else 'Up'
        SHARED['click'](desk, a11y, window, CHOOSER, file_row)
        a11y.node(file_row, selected=True)
        if result['hold_window']:
            from validation_portal_order import held_button
            evidence = result['held_window'] = {}
            with held_button(desk, a11y, window, 'Preview Window', evidence):
                desk.send('key', key)
                a11y.node(note_row, selected=True)
                evidence['changed'] = True
            # Only the new, explicit click later in this check may open the preview.
            desk.send('key', 'Tab')
            wait(lambda: SHARED['review_pid'](desk.run) != pid or a11y.find('Cancel', focused=True),
                 'review process or current chooser focus')
            current = wait(lambda: SHARED['window'](desk, PORTAL), 'chooser or premature preview is mapped')
            evidence.update(original=original_id, current=current['id'] if current else None,
                            title=current['title'] if current else None)
            assert current['id'] == original_id and current['title'] == CHOOSER, evidence
            assert SHARED['review_pid'](desk.run) == pid
            SHARED['click'](desk, a11y, window, CHOOSER, file_row)
            a11y.node(file_row, selected=True)
            record('changing the window during a held Preview press keeps the original chooser open')
        geometry = result['compact_geometry'] = {}

        def fitted(label, area):
            SHARED['shot'](desk, 'chooser-'+label)
            names = ('Available windows', 'Cancel', 'Preview Window')

            def ready():
                current = SHARED['window'](desk, PORTAL, CHOOSER)
                if not current or not current['active'] or current['layout_pending']:
                    return None
                evidence = geometry[label] = {
                    'work_area': area,
                    'window': {key: current[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')},
                }
                assert current['id'] == original_id
                if any(not area[axis] <= current[axis] < current[axis]+current[size] <= area[axis]+area[size]
                       for axis, size in (('x', 'width'), ('y', 'height'))):
                    return None
                nodes = {node['name']: node['rect'] for node in a11y.snapshot()
                         if not node.get('error') and 'showing' in node['states'] and 'rect' in node}
                frame = nodes.get(CHOOSER)
                if not frame or frame[2:] != [current['width'], current['height']] or any(name not in nodes for name in names):
                    return None
                controls = evidence['controls'] = {}
                for name in names:
                    x, y, width, height = nodes[name]
                    x, y = x-frame[0], y-frame[1]
                    controls[name] = dict(x=x, y=y, width=width, height=height)
                    if not (0 <= x < x+width <= current['width'] and 0 <= y < y+height <= current['height']):
                        return None
                return current

            current = wait(ready, f'the same chooser and all its controls fit at {label} size')
            SHARED['shot'](desk, 'chooser-'+label)
            return current

        window = fitted('shortest', resize(320, 280))
        a11y.node(file_row, selected=True)
        desk.send('key', key)
        a11y.node(note_row, selected=True)
        snapshot = SHARED['frame_rect'](a11y, CHOOSER)
        row = a11y.node(note_row, selected=True)['rect']
        viewport = geometry['shortest']['controls']['Available windows']
        top = row[1]-snapshot[1]
        assert viewport['y'] <= top < top+row[3] <= viewport['y']+viewport['height'], row
        geometry['shortest']['keyboard_selected_row'] = dict(x=row[0]-snapshot[0], y=top, width=row[2], height=row[3])
        SHARED['shot'](desk, 'chooser-shortest-selected')
        record('the 320×280 output keeps the list and actions visible and scrolls the keyboard selection into view')

        expanded = fitted('expanded', resize(640, 490))
        assert expanded['width'] > window['width'] and expanded['height'] > window['height']
        a11y.node(note_row, selected=True)
        window = fitted('restored', resize(320, 360))
        a11y.node(note_row, selected=True)
        record('the same chooser keeps the selected window when expanding and shrinking again')

        source = wait(lambda: w if (w := desk.window(NOTE)) and not w['layout_pending'] else None,
                      'the original Notes window has committed its compact buffer')
        picker = next_preview(window, pid, source)
        SHARED['click'](desk, a11y, picker, PREVIEW, 'Read Text')
        restored()
        text = wait(lambda: node.get('text') if (node := a11y.find('Recognized text')) else None,
                    'the original Notes content is recognized')
        assert MARKER in text and COVER not in text and 'Filesystem' not in text, text
        record('confirming in the compact chooser recognizes only the selected Notes window')
        return

    chooser()
    desk.send('key', 'Escape')
    restored()
    a11y.node('Screen selection canceled.')
    record('the real window chooser can be canceled and excludes the requesting application')

    window, pid = chooser()
    a11y.node('home — Files · '+FILES)
    select_note(window)
    picker = next_preview(window, pid, note)
    SHARED['shot'](desk, 'occluded-notes-preview')
    SHARED['click'](desk, a11y, picker, PREVIEW, 'Read Text')
    restored()
    text = wait(lambda: result.get('text') if (result := a11y.find('Recognized text')) else None,
                'OCR returns the selected window text')
    assert MARKER in text and COVER not in text and 'Filesystem' not in text, text
    assert desk.window(FILES) and desk.window(FILES)['id'] == files['id']
    record('the captured content of completely covered Notes contains no pixels from the covering Files window')

    os.kill(note['pid'], signal.SIGTERM)
    wait(lambda: not desk.window(NOTE), 'original selected window closes')
    a11y.node('The screen capture permission ended.')
    assert not a11y.node('Recognized text').get('text')
    record('closing the selected window revokes the delivered text')

    note = desk.open_app('Luma Notes', NOTE, desktop_id='org.luma.Notes.desktop')
    window, pid = chooser()
    select_note(window)
    next_preview(window, pid, note)
    os.kill(note['pid'], signal.SIGTERM)
    wait(lambda: not desk.window(NOTE), 'window closes while its preview is open')
    restored()
    assert not a11y.node('Recognized text').get('text')
    record('a window that closes during preview automatically loses its trusted review surface')

    note = desk.open_app('Luma Notes', NOTE, desktop_id='org.luma.Notes.desktop')
    window, _ = chooser()
    select_note(window)
    os.kill(note['pid'], signal.SIGTERM)
    wait(lambda: not desk.window(NOTE), 'window closes while its original choice is listed')
    SHARED['click'](desk, a11y, window, CHOOSER, 'Preview Window')
    restored()
    a11y.node('Screen text recognition is unavailable.')
    record('a closed window choice cannot be redirected to another window')

    note = desk.open_app('Luma Notes', NOTE, desktop_id='org.luma.Notes.desktop')
    window, pid = chooser()
    select_note(window)
    next_preview(window, pid, note)
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    lock_state = lambda: control.request('metrics')['session_lock']
    wait(lambda: lock_state() == 'locked', 'independent locker protects the desktop')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'secure locker keyboard focus')
    desk.send('key', 'a', 'Return')
    wait(lambda: lock_state() == 'unlocked', 'secure locker unlocks')
    restored()
    assert not a11y.node('Recognized text').get('text')
    record('locking retires the isolated window preview and unlock publishes no stale result')

    if desk.session.get('x11_pid'):
        x11 = wait(lambda: next((item for item in desk.state()['windows']
                                 if item['backend'] == 'x11' and item['title'] == 'Luma X11 Probe'
                                 and item['visible'] and item['buffer']), None), 'actual XWayland GTK window')
        activate_window_menu(control, desk.run, x11['id'], desk.send)
        x, y, width, height = HELPERS['read'](desk.run/'x11-geometry.json')['entry']
        desk.click(x11, dict(x=x, y=y, width=width, height=height))
        desk.send('type', '--clearmodifiers', '--', 'WINDOW SAMPLE')
        wait(lambda: HELPERS['read'](desk.run/'x11-state.json').get('text') == 'WINDOW SAMPLE',
             'actual input reaches the private XWayland GTK entry')
        window, pid = chooser()
        SHARED['click'](desk, a11y, window, CHOOSER, x11['title']+' · '+x11['app_id'])
        picker = next_preview(window, pid, x11)
        frame = SHARED['frame_rect'](a11y, PREVIEW)
        display = a11y.node('Screenshot preview')['rect']
        ratio = min(display[2]/x11['width'], display[3]/x11['height'])
        ox = picker['x']-picker['geometry_offset']['x']+display[0]-frame[0]+(display[2]-x11['width']*ratio)/2
        oy = picker['y']-picker['geometry_offset']['y']+display[1]-frame[1]+(display[3]-x11['height']*ratio)/2
        first = round(ox+(x+5)*ratio), round(oy+(y+5)*ratio)
        last = round(ox+(x+230)*ratio), round(oy+(y+height-5)*ratio)
        desk.send('mousemove', *first, 'mousedown', 1, 'mousemove', *last, 'mouseup', 1)
        SHARED['shot'](desk, 'xwayland-window-preview')
        SHARED['click'](desk, a11y, picker, PREVIEW, 'Read Text')
        restored()
        text = wait(lambda: row.get('text') if (row := a11y.find('Recognized text')) else None,
                    'OCR returns text from the private XWayland window')
        assert 'WINDOW SAMPLE' in text and 'Open dialog' not in text and 'Filesystem' not in text, text
        record('a subregion of a real GTK XWayland window yields only the selected input field')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--with-xwayland', action='store_true')
    mode.add_argument('--compact-chooser', action='store_true')
    parser.add_argument('--hold-window', action='store_true')
    args = parser.parse_args()
    if args.hold_window and not args.compact_chooser:
        parser.error('--hold-window requires --compact-chooser')
    base = Path(tempfile.mkdtemp(prefix='screen-text-windows-', dir=ROOT/'.local/verification'))
    commands = base/'commands'
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    wrapper = base/'locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    wrapper.chmod(0o700)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    (home/(COVER+'.txt')).write_text('This file should not be recognized from Notes.')
    extra = ['--with-screen-text', '--session-locker', wrapper, '--profile', args.profile]
    if args.with_xwayland:
        extra += ['--with-x11']
    paths = [Path(__file__), *(ROOT/path for path in (
        'scripts/verify-screen-text.py', 'scripts/portal_screen_text.py', 'scripts/portal_screenshot.py',
        'scripts/validation_portal_order.py', 'portal/ConsentButton.qml',
        'scripts/portal_screenshot_ui.py', 'scripts/output_observer.py', 'scripts/portal_backend.py', 'portal/ChooseTextWindow.qml',
        'portal/SelectRegion.qml', 'crates/luma-compositor/src/screenshot.rs',
        'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/render.rs',
        'crates/luma-compositor/src/focus.rs',
        'screen_text/main.py', 'screen_text/ScreenText.qml', 'tests/clients/gtk_probe.py'))]
    result = dict(passed=False, remote=args.remote_input, xwayland=args.with_xwayland, profile=args.profile,
                  compact_chooser=args.compact_chooser, hold_window=args.hold_window, checks=[], source_sha256={
        str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in references]
    try:
        with HELPERS['launch'](run, home, base/'profile', remote=args.remote_input, extra_args=extra,
                               extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                a11y = SHARED['ACCESSIBILITY'](session, run)
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), a11y, commands, result, record)
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert identity == [path_identity(path) for path in references]
        record('the private desktop retires without touching the reference display')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
