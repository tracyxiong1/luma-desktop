#!/usr/bin/env python3
"""Exercise the native screen text entry point and revocation against real input."""
import argparse
import json
from pathlib import Path
import runpy
import shlex
import socket
import subprocess
import tempfile
import time

from PIL import Image, ImageDraw, ImageFont

from capture import capture
from control_client import ControlClient
from ocr_runtime import destination, verify
from portal_screen_text import LEASE_SECONDS, SOCKET_NAME
from session_profile import SessionProfile
from validation import DesktopTarget, path_identity, upstream_qt_mappings, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
HELPERS = LOCK['HELPERS']
ACCESSIBILITY = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
APP = 'org.luma.ScreenText'
PORTAL = 'org.luma.ScreenshotConsent'
INCLUDED = 'INCLUDED ALPHA'
EXCLUDED = 'EXCLUDED SECRET'
SIZE = (1280, 800)


def paint(path):
    image = Image.new('RGB', SIZE, 'white')
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 36)
    draw.text((65, 195), INCLUDED, fill='black', font=font)
    draw.text((65, 260), 'A private local reading', fill='black', font=font)
    draw.text((700, 195), EXCLUDED, fill='black', font=font)
    draw.text((700, 260), 'An unrelated document', fill='black', font=font)
    image.save(path)
    path.chmod(0o600)


def window(desk, app, title=None):
    value = desk.window(app)
    return value if value and (title is None or value['title'] == title) else None


def shot(desk, name):
    session = desk.session
    return capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])


def frame_rect(a11y, title):
    # A title label can share its accessible name with the window. Tree
    # traversal order changes after a resize. Only use the actual window.
    def bounds():
        return next((node['rect'] for node in a11y.snapshot()
                     if node.get('role') in ('frame', 'dialog', 'window')
                     and node.get('name') == title and node.get('rect')), None)

    return wait(bounds, 'frame bounds '+title)


def click(desk, a11y, target, title, name):
    frame = frame_rect(a11y, title)
    item = a11y.node(name)['rect']
    desk.click(target, dict(x=item[0]-frame[0], y=item[1]-frame[1], width=item[2], height=item[3]))


def review_pid(run):
    state = HELPERS['read'](run/'portal-state.json')
    return next((row['pid'] for row in state.get('requests', []) if row['handle'] == 'screen-text'
                 and row['pid']), None)


def select_area(desk, a11y, picker):
    frame = frame_rect(a11y, 'Select Screen Text Area')
    preview = a11y.node('Screenshot preview')['rect']
    w, h = SIZE
    scale = min(preview[2]/w, preview[3]/h)
    ox = preview[0]-frame[0]+(preview[2]-w*scale)/2
    oy = preview[1]-frame[1]+(preview[3]-h*scale)/2

    def point(x, y):
        return (round(picker['x']-picker['geometry_offset']['x']+ox+x*scale),
                round(picker['y']-picker['geometry_offset']['y']+oy+y*scale))

    desk.send('mousemove', *point(610, 375), 'mousedown', 1, 'mousemove', *point(25, 141), 'mouseup', 1)
    click(desk, a11y, picker, 'Select Screen Text Area', 'Read Text')


def exercise(desk, a11y, commands, report, record):
    runtime = Path(desk.session['runtime'])
    images = runtime/'screenshots'
    app = desk.open_app('Screen Text', APP)
    app_pid = app['pid']
    report['qt_mappings'] = upstream_qt_mappings(app_pid, desk.session.get('verification_qt_libraries'))
    record('Screen Text maps the official PySide Qt Gui, Wayland client and xdg-shell plugin')

    def dock_rows():
        diagnostic = HELPERS['read'](desk.run/'shell-state.json')
        return [row for row in diagnostic.get('dock_applications', []) if row['name'] == 'Screen Text']

    dock_id = wait(lambda: rows[0]['id'] if len(rows := dock_rows()) == 1 and rows[0]['desktop_id'] == APP+'.desktop'
                   else None, 'original Screen Text Dock entry')

    def retarget(pid):
        wait(lambda: a11y.request('retarget', pid=pid), 'actual accessible application is registered')

    def target(title):
        return wait(lambda: value if (value := window(desk, PORTAL, title)) and value['active'] else None, title)

    def start():
        current = wait(lambda: window(desk, APP), 'native Screen Text window')
        retarget(app_pid)
        click(desk, a11y, current, 'Screen Text', 'Read Screen…')
        prompt = target('Screen Text Request')
        assert window(desk, APP)['id'] == app['id'] and not list(images.iterdir())
        return prompt

    def choose():
        start()
        first = wait(lambda: review_pid(desk.run), 'real consent process')
        desk.send('key', 'Tab', 'space')
        picker = target('Select Screen Text Area')
        pid = wait(lambda: value if (value := review_pid(desk.run)) and value != first else None,
                   'separate region picker process')
        retarget(pid)
        return picker

    def result(picker=None):
        if picker is None:
            picker = choose()
        select_area(desk, a11y, picker)
        wait(lambda: (current := window(desk, APP)) and current['id'] == app['id'] and current['active'],
             'the original window is active after capture', 18)
        retarget(app_pid)
        value = wait(lambda: node.get('text') if (node := a11y.find('Recognized text')) else None,
                     'OCR result reaches the actual accessible field', 12)
        assert INCLUDED in value and EXCLUDED not in value, value
        assert not window(desk, PORTAL) and not list(images.iterdir())
        rows = dock_rows()
        assert len(rows) == 1 and rows[0]['id'] == dock_id, rows
        return value

    if report['fullscreen_requester']:
        def top_panel():
            return HELPERS['read'](desk.run/'shell-state.json').get('top_panel', {})

        def click_box(box):
            desk.send('mousemove', round(box['x']+box['width']/2), round(box['y']+box['height']/2), 'click', 1)

        click_box(wait(lambda: top_panel().get('window_button'), 'the actual top-panel Window button'))

        def fullscreen_action():
            menu = top_panel().get('menu', {})
            if menu.get('visible') and menu.get('native_focused') and menu.get('window') == str(app['id']):
                return next((row['geometry'] for row in menu['actions']
                             if row['name'] == 'Full Screen' and row['enabled'] and row['visible']), None)

        click_box(wait(fullscreen_action, 'the real fullscreen action for the requesting window'))
        original = wait(lambda: current if (current := window(desk, APP)) and current['fullscreen']
                        and current['active'] and not current['layout_pending'] else None,
                        'the original requester is fullscreen on the only output')
        report['fullscreen_window'] = {key: original[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')}
        assert (original['width'], original['height']) == SIZE, original
        shot(desk, 'fullscreen-requester')
        picker = choose()
        a11y.node('Screenshot preview')
        wait(lambda: picker['id'] in desk.control.request('metrics')['presented_windows'], 'the picker was presented')
        shot(desk, 'fullscreen-request-preview')
        result(picker)
        assert window(desk, APP)['fullscreen'] and window(desk, APP)['id'] == original['id']
        record('the original fullscreen requester remains active while OCR reads the desktop covered by it')
        return

    if report['compact']:
        def covers_marker():
            current = window(desk, APP)
            return (current and current['x'] <= 65 and current['y'] <= 195
                    and current['x']+current['width'] >= 485 and current['y']+current['height'] >= 250)

        if not covers_marker():
            x, y = app['x']+160, app['y']+20
            desk.send('mousemove', x, y, 'mousedown', 1, 'mousemove', x+16, y+16, 'sleep', '.12',
                      'mousemove', 184, 80, 'sleep', '.12', 'mouseup', 1)
        wait(covers_marker, 'the requester covers the source wallpaper before starting')
        shot(desk, 'requester-visible')
        value = result()
        record('the approved snapshot reveals the covered text without withdrawing the requesting window')
        result_window_id = window(desk, APP)['id']

        def resize(width, height):
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                           env=desk.env, check=True, timeout=5)

            def presented():
                state = desk.state()
                output = state['outputs'][0]
                canvas = state['output_canvas']
                if ((output['physical_width'], output['physical_height']) == (width, height)
                        and (canvas is None or canvas['configuration_id'] == canvas['presented_configuration_id'])):
                    return output['work_area']

            return wait(presented, f'actual private output {width}×{height}')

        def fitted(label, area):
            shot(desk, label)

            def ready():
                current = window(desk, APP)
                if not current or current['layout_pending']:
                    return None
                evidence = report.setdefault('geometry', {})[label] = {
                    'area': area,
                    'window': {key: current[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')},
                }
                assert current['id'] == result_window_id and current['pid'] == app_pid
                if any(not area[axis] <= current[axis] < current[axis]+current[size] <= area[axis]+area[size]
                       for axis, size in (('x', 'width'), ('y', 'height'))):
                    return None
                shown = [node for node in a11y.snapshot()
                         if not node.get('error') and 'showing' in node['states'] and 'rect' in node]
                frame = next((node['rect'] for node in shown if node['name'] == 'Screen Text'
                              and node['rect'][2:] == [current['width'], current['height']]), None)
                if frame is None:
                    return None
                nodes = {node['name']: node for node in shown}
                controls = evidence['controls'] = {}
                for name in ('Read Screen…', 'Read Window…', 'Clear', 'Recognized text'):
                    if name not in nodes:
                        return None
                    x, y, width, height = nodes[name]['rect']
                    x, y = x-frame[0], y-frame[1]
                    controls[name] = dict(x=x, y=y, width=width, height=height)
                    if not (0 <= x < x+width <= current['width'] and 0 <= y < y+height <= current['height']):
                        return None
                return current

            current = wait(ready, f'the controls and result fit at {label} size')
            shot(desk, label)
            return current

        fitted('wide-result', desk.state()['outputs'][0]['work_area'])
        current = fitted('compact-result', resize(320, 280))
        for label, compact in [('wide-result', False), ('compact-result', True)]:
            controls = report['geometry'][label]['controls']
            screen, source, clear = (controls[name] for name in ('Read Screen…', 'Read Window…', 'Clear'))
            assert screen['x'] + screen['width'] <= source['x'], controls
            assert source['x'] + source['width'] < clear['x'], controls
            for button in (screen, source, clear):
                assert button['height'] == 32 and button['y'] == screen['y'] <= 10, controls
                assert button['width'] == 32 if compact or button is clear else button['width'] > 80, controls
            assert controls['Recognized text']['y'] > screen['y'] + screen['height'], controls
        record('the title bar keeps three distinct targets and collapses capture labels on narrow windows')
        assert a11y.node('Recognized text')['text'] == value
        record('the 320×280 output keeps all actions visible and preserves the original recognized text')
        click(desk, a11y, current, 'Screen Text', 'Clear')
        a11y.node('Choose a screen area to read its text on this device.')
        assert not a11y.node('Recognized text').get('text') and not list(images.iterdir())
        record('a pointer click on Clear removes the original result in the short window')

        prompt = start()
        assert prompt['height'] <= desk.state()['outputs'][0]['work_area']['height']
        retarget(wait(lambda: review_pid(desk.run), 'the real compact consent process'))
        click(desk, a11y, prompt, 'Screen Text Request', 'Cancel')
        wait(lambda: window(desk, APP) and not window(desk, PORTAL), 'compact screen request is canceled')
        retarget(app_pid)
        a11y.node('Screen selection canceled.')
        assert not a11y.node('Recognized text').get('text') and not list(images.iterdir())
        record('the compact Read Screen action opens the trusted prompt and restores the same app after cancellation')
        return

    start()
    desk.send('key', 'Escape')
    wait(lambda: window(desk, APP) and not window(desk, PORTAL), 'denied request retires')
    retarget(app_pid)
    a11y.node('Screen selection canceled.')
    assert not a11y.node('Recognized text').get('text', '') and not list(images.iterdir())
    record('denying the trusted prompt yields no recognized text or file')

    choose()
    desk.send('key', 'Escape')
    wait(lambda: window(desk, APP) and not window(desk, PORTAL), 'selector cancels without output')
    retarget(app_pid)
    a11y.node('Screen selection canceled.')
    assert not list(images.iterdir())
    record('canceling the region picker yields no recognized text or file')

    result()
    shot(desk, '01-approved-text')
    record('the OCR result contains selected text and excludes the neighboring document without writing a screenshot')
    record('the result window resumes with the original single Dock entry')
    current = window(desk, APP)
    click(desk, a11y, current, 'Screen Text', 'Clear')
    a11y.node('Choose a screen area to read its text on this device.')
    assert not a11y.node('Recognized text').get('text', '')
    record('Clear discards the displayed result and releases the local request')

    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect(str(runtime/SOCKET_NAME))
        peer.sendall(b'T')
        target('Screen Text Request')
    wait(lambda: not window(desk, PORTAL) and not review_pid(desk.run), 'disconnect retires approval')
    assert not list(images.iterdir())
    record('disconnecting a local requester closes its pending permission window')

    result()
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    lock_state = lambda: desk.control.request('metrics')['session_lock']
    wait(lambda: lock_state() == 'locked', 'real session lock is confirmed')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locked keyboard is protected')
    time.sleep(.4)
    desk.send('key', 'a', 'Return')
    wait(lambda: lock_state() == 'unlocked', 'fixture unlocks the original session')
    a11y.node('The screen capture permission ended.')
    assert not a11y.node('Recognized text').get('text', '')
    record('locking revokes already displayed recognition and unlocking leaves the result empty')

    if desk.remote:
        result()
        then = time.monotonic()
        wait(lambda: a11y.find('The result expired.'), 'real unmodified recognition lease expires', LEASE_SECONDS+8)
        assert time.monotonic()-then > LEASE_SECONDS-4
        assert not a11y.node('Recognized text').get('text', '') and not list(images.iterdir())
        record('the result clears itself at the real 60-second lease deadline')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--compact', action='store_true')
    mode.add_argument('--fullscreen-requester', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = DesktopTarget(HELPERS, args.installed_bundle)
    if target.manifest:
        args.profile = target.manifest['profile']
    base = Path(tempfile.mkdtemp(prefix='screen-text-', dir=ROOT/'.local/verification'))
    commands = base/'commands'
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    wrapper = base/'locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    wrapper.chmod(0o700)
    home = base/'home'
    home.mkdir(mode=0o700)
    profile = base/'profile'
    SessionProfile(profile).close()
    paint(profile/'config/wallpaper.png')
    run = base/'live'
    source_files = [Path(__file__), *(ROOT/name for name in (
        'scripts/run-session.py', 'scripts/portal_backend.py', 'scripts/portal_screenshot.py',
        'scripts/portal_screenshot_ui.py', 'scripts/portal_screen_text.py', 'scripts/screen_text_worker.py',
        'screen_text/main.py', 'screen_text/ScreenText.qml', 'portal/ScreenshotConsent.qml',
        'portal/SelectRegion.qml', 'crates/luma-compositor/src/screenshot.rs',
        'shell/main.py', 'scripts/application_service.py'))]
    result = dict(passed=False, remote=args.remote_input, compact=args.compact, profile=args.profile,
                  fullscreen_requester=args.fullscreen_requester,
                  checks=[], ocr_runtime_lock=verify(target.root/destination().relative_to(ROOT) if target.manifest else None)[1],
                  source_sha256=target.sources(source_files))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in references]
    try:
        flags = ['--with-screen-text', '--session-locker', wrapper, '--profile', args.profile]
        env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
        with target.launch(run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=flags, extra_env=env) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                a11y = ACCESSIBILITY(session, run)
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), a11y, commands, result, record)
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert identity == [path_identity(path) for path in references]
        record('the private service and runtime retire while the reference display stays unchanged')
        target.check_seal(result)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
