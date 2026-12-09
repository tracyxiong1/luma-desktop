#!/usr/bin/env python3
"""Drive trusted Chromium touch cancellation through an authenticated desktop."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window_menu


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
WAYLAND = 'Luma GTK Probe'
X11 = 'Luma X11 Probe'


class Touch:
    def __init__(self, page):
        self.page = page
        self.cdp = page.context.new_cdp_session(page)
        self.cdp.send('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5})
        page.evaluate('''() => {
          window.touchTrace = [];
          for (const type of ['touchstart', 'touchmove', 'touchend', 'touchcancel']) {
            window.addEventListener(type, event => {
              window.touchTrace.push([type, event.isTrusted, event.touches.length]);
            }, true);
          }
        }''')

    def send(self, action, *points):
        touches = [dict(id=index, x=x, y=y) for index, (x, y) in enumerate(points, 1)]
        self.cdp.send('Input.dispatchTouchEvent', {'type': action, 'touchPoints': touches})


def exercise_pinches(page, touch, metrics, packets, record):
    canvas = page.locator('canvas').bounding_box()
    x = round(canvas['x'] + canvas['width'] / 2)
    y = round(canvas['y'] + canvas['height'] / 2)

    def contacts(spread):
        return (x - spread, y), (x + spread, y)

    def control_events(frames):
        return [frame['pressed'] for frame in frames if frame.get('key') in (0xffe3, 0xffe4)]

    def key_packet(start, symbol, pressed):
        page.evaluate('document.visibilityState')
        return {'key': symbol, 'pressed': pressed} in packets[start:]

    for control, symbol in (('Control', 0xffe3), ('ControlRight', 0xffe4), (None, None)):
        if control:
            press = len(packets)
            page.keyboard.down(control)
            wait(lambda: key_packet(press, symbol, True), 'the browser forwards the physical Control press')
            wait(lambda: metrics()['keyboard_pressed_count'] == 1, 'the remote seat holds the physical Control')
        start = len(packets)
        touch.send('touchStart', *contacts(32))
        try:
            touch.send('touchMove', *contacts(100))
            page.evaluate('document.visibilityState')
            frames = packets[start:]
            assert any(frame.get('pointer') == 8 for frame in frames), frames
            # A pinch may borrow Control only when the keyboard is not holding it.
            held = metrics()['keyboard_pressed_count']
            assert control_events(frames) == ([] if control else [True, False]), dict(frames=frames, held=held)
            if not control:
                # Browser frame notifications precede delivery on the remote seat.
                # Observing a later Shift press proves the earlier Control release ran.
                page.keyboard.down('Shift')
                try:
                    wait(lambda: metrics()['keyboard_modifiers']['shift'], 'the seat receives the post-pinch Shift press')
                    after = metrics()
                    assert after['keyboard_pressed_count'] == 1 and not after['keyboard_ctrl'], after
                finally:
                    page.keyboard.up('Shift')
                wait(lambda: metrics()['keyboard_pressed_count'] == 0, 'the seat receives the post-pinch Shift release')
            else:
                assert held == 1, frames
            step = len(packets)
            touch.send('touchMove', *contacts(103))
            page.evaluate('document.visibilityState')
            small_move = packets[step:]
            assert not control_events(small_move), small_move
            assert not any(frame.get('pointer', 0) for frame in small_move), small_move
            assert metrics()['keyboard_pressed_count'] == int(bool(control)), small_move
        finally:
            touch.send('touchEnd')
            if control:
                release = len(packets)
                page.keyboard.up(control)
                wait(lambda: key_packet(release, symbol, False), 'the browser forwards the physical Control release')
        wait(lambda: metrics()['keyboard_pressed_count'] == 0, 'the pinch leaves no held Control')
        record('a two-finger pinch preserves keyboard Control and brackets only its own zoom steps',
               held_control=control, zoom_frames=frames, smaller_move=small_move)


def exercise(desk, browser, uri, args, result, record):
    page, control, run = desk.page, desk.control, desk.run
    packets = []

    def track(socket):
        if urlsplit(socket.url).path != '/websocket':
            return

        def sent(packet):
            if not isinstance(packet, bytes):
                return
            if len(packet) == 6 and packet[0] == 5:
                packets.append({'pointer': packet[1], 'position': [int.from_bytes(packet[2:4], 'big'),
                                                                     int.from_bytes(packet[4:6], 'big')]})
            if len(packet) == 8 and packet[0] == 4:
                packets.append({'key': int.from_bytes(packet[4:], 'big'), 'pressed': bool(packet[1])})
        socket.on('framesent', sent)

    def gtk(title):
        return FIXTURES['READ'](run/('x11-state.json' if title == X11 else 'gtk-state.json'))

    def metrics():
        return control.request('metrics')

    def point(title, name):
        filename = 'x11-geometry.json' if title == X11 else 'gtk-geometry.json'
        x, y, width, height = wait(lambda: FIXTURES['READ'](run/filename).get(name), name)
        window = desk.window(title)
        output = control.state()['state']['outputs'][0]
        offset = window['geometry_offset']
        canvas = page.locator('canvas')
        box = canvas.bounding_box()
        pixels = canvas.evaluate('c => [c.width, c.height]')
        return (round(box['x']+(window['x']-offset['x']+x+width/2)*output['scale']*box['width']/pixels[0]),
                round(box['y']+(window['y']-offset['y']+y+height/2)*output['scale']*box['height']/pixels[1]))

    def keys(*events):
        if events == ('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L'):
            page.keyboard.press('Meta+F6')
            return
        action, key = events
        assert action == 'key'
        page.keyboard.press({'Left':'ArrowLeft', 'Right':'ArrowRight', 'Down':'ArrowDown',
                             'Return':'Enter'}.get(key, key))

    def tile(title, side):
        window = desk.window(title)
        activate_window_menu(control, run, window['id'], keys, operation='tile_'+side)
        wait(lambda: (w := desk.window(title))['tile'] == side and not w['layout_pending'], 'GTK tile '+side)

    page.on('websocket', track)
    page.goto((run/'remote-url').read_text().strip())
    desk.ready()
    browser.focus()
    touch = Touch(page)
    page.locator('canvas').focus()
    identities = {title: desk.window(title)['id'] for title in (WAYLAND, X11)}
    lease = desk.owner()['browser_lease']
    result['old_lease'] = lease
    result['browser'] = browser.browser.version
    try:
        if args.case != 'drag':
            desk.focus_window(WAYLAND)
            target = point(WAYLAND, 'dialog_button')
            offset = len(packets)
            touch.send('touchStart', target)
            touch.send('touchCancel')
            # Longer than noVNC's pending long-press timer.
            page.wait_for_timeout(1100)
            canceled = packets[offset:]
            assert not any(p.get('pointer', 0) for p in canceled), canceled
            assert not gtk(WAYLAND)['dialog_open']
            assert ['touchcancel', True, 0] in page.evaluate('window.touchTrace')
            record('trusted canceled tap generates neither a click nor a late long press')

            touch.send('touchStart', target)
            touch.send('touchEnd')
            wait(lambda: gtk(WAYLAND)['dialog_open'], 'fresh trusted touch opens the real GTK dialog')
            page.keyboard.press('Escape')
            wait(lambda: not gtk(WAYLAND)['dialog_open'], 'real dialog closes before drag tests')
            record('the next real touch still opens the target application dialog')

            exercise_pinches(page, touch, metrics, packets, record)

            viewport = page.viewport_size
            resize = page.locator('#resize')
            output_posts = []

            def is_output(request):
                return urlsplit(request.url).path == '/output'

            def observe_output(request):
                if request.method == 'POST' and is_output(request):
                    output_posts.append(request.post_data_json)

            def output_state():
                return control.state()['state']['outputs'][0]

            def settled_output(width):
                wait(lambda: (output := output_state())['width'] == width and
                             output['pending_configuration_id'] is None,
                     'the compositor commits the new browser width')
                desk.ready()

            resize.check()
            settled_output(viewport['width'])
            page.on('request', observe_output)
            for action, width in (('touchEnd', viewport['width'] + 24), ('touchCancel', viewport['width'])):
                before = output_state()
                pointer_start = len(packets)
                output_posts.clear()
                touch.send('touchStart', point(WAYLAND, 'dialog_button'))
                with page.expect_response(lambda reply: reply.request.method == 'GET' and
                                          is_output(reply.request)) as pending:
                    page.set_viewport_size({'width':width, 'height':viewport['height']})
                assert pending.value.ok
                page.wait_for_timeout(100)
                held = dict(action=action, configuration_before=before['configuration_id'],
                            configuration_held=output_state()['configuration_id'],
                            output_posts=len(output_posts),
                            held_pointer_packets=[packet for packet in packets[pointer_start:]
                                                  if packet.get('pointer', 0)])
                result.setdefault('resize_while_touching', []).append(held)
                assert not held['output_posts'] and not held['held_pointer_packets'], held
                assert held['configuration_before'] == held['configuration_held'], held
                touch.send(action)
                if action == 'touchEnd':
                    wait(lambda: gtk(WAYLAND)['dialog_open'], 'the released touch opens the original GTK dialog')
                settled_output(width)
                assert bool(gtk(WAYLAND)['dialog_open']) == (action == 'touchEnd')
                held.update(configuration_after=output_state()['configuration_id'],
                            applied_width=width, output_posts_after_release=len(output_posts))
                assert held['output_posts_after_release'] == 1 and metrics()['pointer_buttons_pressed'] == 0, held
                if action == 'touchEnd':
                    page.keyboard.press('Escape')
                    wait(lambda: not gtk(WAYLAND)['dialog_open'], 'the resized desktop accepts Escape in the original dialog')
            page.remove_listener('request', observe_output)
            resize.uncheck()
            settled_output(1280)
            target = point(WAYLAND, 'dialog_button')
            record('viewport resize waits for the pending touch and resumes after release or cancellation',
                   transitions=result['resize_while_touching'])

            offset = len(packets)
            touch.send('touchStart', target)
            page.wait_for_timeout(1100)
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'real long press holds a pointer button')
            assert any(p.get('pointer') == 4 for p in packets[offset:])
            touch.send('touchCancel')
            wait(lambda: metrics()['pointer_buttons_pressed'] == 0, 'canceled long press releases the held button')
            page.evaluate('document.visibilityState')
            cancellation = packets[offset:]
            assert not any(p.get('key') == 0xffd3 for p in cancellation)
            marker = next(i for i, p in enumerate(cancellation) if p.get('key') == 0xffd5 and p['pressed'])
            end = next(i for i, p in enumerate(cancellation) if p.get('key') == 0xffd5 and not p['pressed'])
            assert any(p.get('pointer') == 0 for p in cancellation[marker+1:end]), cancellation
            assert not gtk(WAYLAND)['dialog_open']
            record('right-button long press releases inside F24 without a left-button drag marker', frames=cancellation)

            offset = len(packets)
            events = len(page.evaluate('window.touchTrace'))
            touch.send('touchStart', target)
            background = page.context.new_page()
            try:
                background.bring_to_front()
                page.wait_for_function('document.hidden')
                page.wait_for_timeout(1100)
            finally:
                page.bring_to_front()
                background.close()
            latest = page.evaluate('start => window.touchTrace.slice(start)', events)
            if not any(event[0] == 'touchcancel' for event in latest):
                touch.send('touchEnd')
            assert not any(p.get('pointer', 0) for p in packets[offset:])
            assert not gtk(WAYLAND)['dialog_open']
            record('a real background tab interrupts a pending long press without generating a click')
            # The foreground canvas stays inert until its fresh frame is ready.
            desk.ready()
            assert desk.owner()['browser_lease'] == lease

        if args.case != 'tap':
            tile(WAYLAND, 'left')
            tile(X11, 'right')

            def start(source, target):
                desk.focus_window(source)
                before = gtk(source)['file_drags_started']
                origin = point(source, 'file_drag_source')
                destination = point(target, 'file_drop_target')
                direction = 1 if source == WAYLAND else -1
                touch.send('touchStart', origin)
                touch.send('touchMove', (origin[0]+direction*58, origin[1]))
                page.wait_for_timeout(50)
                touch.send('touchMove', (origin[0]+direction*88, origin[1]))
                wait(lambda: gtk(source)['file_drags_started'] == before+1, 'the real GTK file drag starts')
                touch.send('touchMove', destination)
                page.wait_for_timeout(75)
                touch.send('touchMove', (destination[0]+2, destination[1]))
                wait(lambda: gtk(target)['file_drop_active'] and gtk(source)['file_drag_accepted'],
                     'the other GTK backend accepts the live offer')
                assert metrics()['pointer_buttons_pressed'] == 1

            def mouse_during_touch(source, target):
                page.evaluate('''() => {
                    window.mouseDuringTouch = [];
                    for (const type of ['mousedown', 'mouseup', 'wheel']) {
                        window.addEventListener(type, event => {
                            if (event.isTrusted) window.mouseDuringTouch.push(type);
                        }, {capture: true, once: true});
                    }
                }''')
                page.evaluate('document.visibilityState')
                offset = len(packets)
                # The mouse points back into the source window while the finger
                # remains in the accepted drop target on the opposite side.
                page.mouse.move(*point(source, 'file_drag_source'))
                page.mouse.wheel(0, 120)
                page.wait_for_function("window.mouseDuringTouch.includes('wheel')")
                page.mouse.down()
                page.mouse.up()
                page.wait_for_function('window.mouseDuringTouch.length === 3')
                events = page.evaluate('window.mouseDuringTouch')
                assert events == ['wheel', 'mousedown', 'mouseup'], events
                sent = [packet for packet in packets[offset:] if 'pointer' in packet]
                assert not sent, sent
                assert gtk(target)['file_drop_active'] and metrics()['pointer_buttons_pressed'] == 1
                record(f'mouse input leaves the accepted {source} touch drag in its original drop target', events=events)

            for source, target in ((WAYLAND, X11), (X11, WAYLAND)):
                initial = gtk(source)
                drops = gtk(target)['file_drops']
                start(source, target)
                offset = len(packets)
                touch.send('touchCancel')
                wait(lambda: gtk(source)['file_drags_finished'] > initial['file_drags_finished']
                     and not gtk(target)['file_drop_active'] and metrics()['pointer_buttons_pressed'] == 0,
                     'canceled drag ends in both clients and the compositor')
                assert gtk(source)['file_drag_reads'] == initial['file_drag_reads']
                assert gtk(target)['file_drops'] == drops
                page.evaluate('document.visibilityState')
                cancellation = packets[offset:]
                marker = next(i for i, p in enumerate(cancellation) if p.get('key') == 0xffd3 and p['pressed'])
                release = next(i for i, p in enumerate(cancellation) if p.get('pointer') == 0)
                assert marker < release
                record(f'{source} touch cancellation withdraws the received offer before release', frames=cancellation)

                start(source, target)
                if source == WAYLAND:
                    offset = len(packets)
                    page.keyboard.down('Control')
                    wait(lambda: metrics()['keyboard_pressed_count'] == 1, 'real Control is pressed while dragging')
                    page.evaluate('''() => window.addEventListener('keyup', event => {
                      if (event.code === 'ControlLeft') event.stopImmediatePropagation();
                    }, {capture: true, once: true})''')
                    page.keyboard.up('Control')
                    assert metrics()['keyboard_pressed_count'] == 1
                    page.keyboard.press('F9')
                    wait(lambda: metrics()['keyboard_pressed_count'] == 0, 'trusted key recovers the missing release')
                    page.evaluate('document.visibilityState')
                    recovered = packets[offset:]
                    assert any(p.get('key') == 0xffd5 for p in recovered)
                    assert not any(p.get('key') == 0xffd3 for p in recovered)
                    assert gtk(target)['file_drop_active'] and metrics()['pointer_buttons_pressed'] == 1
                    record('repairing a missing Control release keeps the accepted touch drag active')
                mouse_during_touch(source, target)
                touch.send('touchEnd')
                wait(lambda: gtk(target)['file_drops'] == drops+1 and metrics()['pointer_buttons_pressed'] == 0,
                     'fresh completed touch drag really drops the file')
                assert gtk(target)['file_drop_data'].strip() == uri
                record(f'{source} can complete a fresh touch drag to the other backend')

            desk.focus_window(WAYLAND)
            page.mouse.click(*point(WAYLAND, 'dialog_button'))
            wait(lambda: gtk(WAYLAND)['dialog_open'], 'a fresh mouse click works after the last touch lifts')
            page.keyboard.press('Escape')
            wait(lambda: not gtk(WAYLAND)['dialog_open'], 'the same dialog closes after mouse recovery')
            record('mouse interaction resumes on the original canvas after the last touch lifts')

        assert desk.owner()['browser_lease'] == lease and desk.owner()['phase'] == 'active'
        assert {title: desk.window(title)['id'] for title in identities} == identities
        assert not desk.errors, desk.errors
        record('the same authenticated lease and original app windows survive the touch sequence')
    finally:
        result['dom_touch'] = page.evaluate('window.touchTrace')
        result['rfb_input'] = packets
        result['page_errors'] = desk.errors
        result['gtk'] = {title: gtk(title) for title in identities}
        result['pointer'] = {key:metrics()[key] for key in ('pointer_buttons_pressed','pointer_grabbed')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=('all', 'tap', 'drag'), default='all')
    builds = parser.add_mutually_exclusive_group()
    builds.add_argument('--profile', choices=('debug', 'release'))
    builds.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='remote-touch-',dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    path = home/'touch-drag.txt'
    path.write_text('original touch drag payload\n')
    uri = path.as_uri()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(ref) for ref in refs]
    result = dict(passed=False, checks=[], case=args.case)

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        launcher = None
        product, bundle = ROOT, None
        flags = ['--with-gtk', '--with-x11']
        if args.profile:
            flags += ['--profile', args.profile]
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', name, '--']
            result['bundle_commit'] = bundle['commit']
        result['viewer_sha256'] = hashlib.sha256((product/'remote/viewer.js').read_bytes()).hexdigest()
        with FIXTURES['LAUNCH'](run, home, None, remote=True, launcher=launcher,
                                extra_env={'LUMA_GTK_FILE_DRAG': uri+'\r\n'},
                                extra_args=flags) as (process, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as playwright, ExitStack() as cleanup:
            result['compositor_build'] = session['compositor_build']
            profile = bundle['profile'] if bundle else args.profile or 'debug'
            executable = Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True)
            assert executable == product/'target'/profile/'luma-compositor'
            browser = BrowserFixture(run, playwright)
            cleanup.callback(browser.close)
            exercise(FIXTURES['Viewer'](browser.page,run,session,control), browser, uri, args, result, record)
        assert process.returncode == 0 and [path_identity(ref) for ref in refs] == before
        record('isolated browser and session close with the reference display intact')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
