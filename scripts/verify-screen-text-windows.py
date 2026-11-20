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
import tempfile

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


def exercise(desk, a11y, commands, record):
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
    parser.add_argument('--with-xwayland', action='store_true')
    args = parser.parse_args()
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
    extra = ['--with-screen-text', '--session-locker', wrapper]
    if args.with_xwayland:
        extra += ['--with-x11']
    paths = [Path(__file__), *(ROOT/path for path in (
        'scripts/verify-screen-text.py', 'scripts/portal_screen_text.py', 'scripts/portal_screenshot.py',
        'scripts/portal_screenshot_ui.py', 'scripts/portal_backend.py', 'portal/ChooseTextWindow.qml',
        'portal/SelectRegion.qml', 'crates/luma-compositor/src/screenshot.rs',
        'crates/luma-compositor/src/winit.rs', 'crates/luma-compositor/src/winit/render.rs',
        'crates/luma-compositor/src/focus.rs',
        'screen_text/main.py', 'screen_text/ScreenText.qml', 'tests/clients/gtk_probe.py'))]
    result = dict(passed=False, remote=args.remote_input, xwayland=args.with_xwayland, checks=[], source_sha256={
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
                    exercise(HELPERS['Desktop'](run, session, control, remote), a11y, commands, record)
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
