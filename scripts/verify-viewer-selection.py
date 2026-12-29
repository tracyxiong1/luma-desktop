#!/usr/bin/env python3
"""Exercise selection, scrolling and typing in Notes or stock Chrome via the HD browser viewer."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
ENCODING = runpy.run_path(str(ROOT/'scripts/verify-notes-encoding.py'))
SESSION, NOTES = ENCODING['HELPERS'], ENCODING['NOTES']


def type_periods(remote):
    remote.page.keyboard.press('Period')
    # Host IMEs can report different symbols on the same physical key.
    remote.canvas.evaluate("""canvas => {
        for (const key of ['。', '．', 'Process', 'Unidentified']) {
            for (const type of ['keydown', 'keyup']) {
                canvas.dispatchEvent(new KeyboardEvent(type, {
                    key, code: 'Period', bubbles: true, cancelable: true,
                }));
            }
        }
    }""")
    remote.page.keyboard.press('Shift+Period')
    remote.page.keyboard.press('a')
    return '.....>a'


SHORTCUT_KEYS = (ord('c'), 0xff57, ord('v'))  # C, End, V
WHEEL_DELTAS = (4, 8, 16, 12, -6, -34, 120, -120)


def wheel_status(samples, step):
    if len(samples) != step:
        return 'missing' if len(samples) < step else 'extra'
    return 'match' if tuple(samples) == WHEEL_DELTAS[:step] else 'changed'


def decoder_error(message):
    # Only publish a fixed protocol category. Never retain console arguments.
    if not message.text.startswith('Failed while connected: '):
        return None
    encoding = re.fullmatch(r'Failed while connected: Unsupported encoding \(encoding: (-?[0-9]{1,10})\)',
                            message.text)
    if encoding and -2**31 <= (code := int(encoding[1])) < 2**31:
        return f'encoding_{code}'
    for hint, category in (
        ('Invalid WebP rectangle', 'webp_bounds'), ('Invalid lossless WebP', 'webp'),
        ('Missing dense WebP', 'dense'), ('Dock cache', 'dock'), ('cursor shape', 'cursor'),
        ('Unsupported encoding', 'encoding'), ('Unexpected server message', 'message'),
        ('UnsupportedMessages', 'resize'), ('SupportedMessages', 'resize'),
        ('Gradient filter', 'gradient'), ('Illegal tight filter', 'filter'),
        ('Illegal tight compression', 'tight'), ('PNG received', 'png'),
        ('inflate', 'inflate'), ('Inflate', 'inflate'), ('Incomplete zlib', 'zlib'),
        ('Error decoding rect', 'rect'), ('fence response', 'fence'),
    ):
        if hint in message.text:
            return category
    return 'other'


def transport_status(run, trace):
    """A reconnect creates a new canvas and clears the last health reason."""
    reason = trace.evaluate("s => s.reason")
    if reason not in ('transport_closed', 'graphics_timeout', 'send_timeout', 'probe_timeout', 'none'):
        reason = 'other'
    try:
        last = json.loads((run/'remote-transport.json').read_text()).get('reason')
    except (OSError, ValueError):
        last = 'none'
    if last not in ('input_limit', 'output_limit', 'socket_error', 'peer_closed', 'target_closed',
                    'receipt_protocol', 'health_protocol', 'rfb_client_message', 'input_timeout',
                    'output_timeout', 'client_disconnect', 'frame_protocol', 'health_limit', 'none'):
        last = 'other'
    return f'health={reason} gateway={last}'


def observe_input(socket, sent, wheel):
    """Check synthetic shortcuts and wheel steps, never store raw frames."""
    if urlsplit(socket.url).path != '/websocket':
        return

    control = False

    def frame(payload):
        nonlocal control
        if not isinstance(payload, bytes):
            return
        if len(payload) == 9 and payload[0] == 254:
            dy = int.from_bytes(payload[7:], 'big', signed=True) / 16
            wheel.append(None if any(payload[5:7]) else dy)
            return
        if len(payload) == 6 and payload[0] == 5 and payload[1] & 0x78:
            wheel.append({8: -120, 16: 120}.get(payload[1]))
            return
        if len(payload) == 8 and payload[0] == 4:
            down = bool(payload[1])
            symbol = int.from_bytes(payload[4:], 'big')
        elif len(payload) == 12 and payload[:2] == b'\xff\0':
            down = bool(payload[3])
            symbol = int.from_bytes(payload[4:8], 'big')
        else:
            return
        if symbol in (0xffe3, 0xffe4):
            control = down
        elif control and down and symbol in SHORTCUT_KEYS:
            sent.add(symbol)

    socket.on('framesent', frame)


def exercise(desk, home, sent, wheel):
    line = 'Alpha Bravo 项目 📝'
    end = len(line.encode('utf-16-le')) // 2
    body = '\n'.join([line] * 80)
    path = home/'00.txt'
    path.write_text(body)
    window = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    page = desk.remote.page

    def state():
        return NOTES['diagnostic'](desk.run, window)[1]

    def view():
        return state()['chrome']['editorView']

    wait(lambda: state().get('focused'), 'editor ready')
    ENCODING['open_note'](desk)
    NOTES['note_state'](desk.run, window, body, name=path.name)
    desk.send('key', 'ctrl+Home')
    editor = wait(lambda: state().get('chrome', {}).get('noteEditor'), 'note editor geometry')

    def expect(stage, anchor, cursor, scroll, *, step=None):
        expected = dict(anchor=anchor, cursor=cursor, scroll_y=scroll)
        try:
            wait(lambda: view() == expected, 'selection and scroll', 3)
        except AssertionError:
            # Only report positions relative to the synthetic first line.
            current = state()
            actual = current['chrome']['editorView']
            positions = {0: 'start', end: 'end'}
            extra = ''
            if stage == 'wheel':
                # Compare the trusted browser event and outgoing message separately.
                try:
                    events = trace.json_value()
                    dom = events['miss'] or wheel_status(events['deltas'], step)
                    hit = events['hit']
                    connected = page.evaluate("document.body.dataset.state === 'connected'")
                except Exception:
                    dom = 'unavailable'
                    hit = 'unknown'
                    connected = False
                try:
                    desk.control.request('metrics')
                    live = True
                except Exception:
                    live = False
                offset = actual['scroll_y']
                position = 'before' if offset < scroll else 'after'
                if offset in (0, scroll):
                    position = 'match' if offset == scroll else 'top'
                extra = (f' step={step} position={position} dom={dom} hit={hit} wire={wheel_status(wheel, step)}'
                         f' js_error={int(bool(page_errors))}'
                         f' connected={int(connected)} core={int(live)}')
            print(f"CI_NOTES {stage} editor={int(bool(current.get('focused')))} "
                  f"anchor={positions.get(actual['anchor'], 'other')} "
                  f"cursor={positions.get(actual['cursor'], 'other')} "
                  f"scroll_ok={int(actual['scroll_y'] == scroll)}{extra}", flush=True)
            raise AssertionError((expected, actual)) from None

    def move(x, y):
        point = dict(x=editor['x'] + x, y=editor['y'] + y, width=0, height=0)
        desk.send('mousemove', *desk.hit_point(window, point))

    def drag(start, stop):
        move(start, 31)
        desk.send('mousedown', 1)
        try:
            move(stop, 31)
        finally:
            desk.send('mouseup', 1)

    # Capture before the viewer handles the event. No round trips between
    # the browser dispatch and the original application-level assertion.
    page_errors = []
    page.on('pageerror', lambda _: page_errors.append(True))
    failures = []
    page.on('console', lambda msg: failures.append(error) if (error := decoder_error(msg)) else None)
    trace = desk.remote.canvas.evaluate_handle("""canvas => {
        const sample = {miss: null, hit: 'unknown', covered: false, deltas: [], reason: 'none', cache: false};
        canvas.dataset.lumaRectProbe = '1';
        sample.prev = sample.rect = 'none';
        sample.flags = '000';
        canvas.addEventListener('luma-rect-probe', ({detail}) => {
            sample.prev = sample.rect;
            sample.rect = detail.kind;
            sample.flags = [detail.bounds, detail.last, detail.marker].map(Number).join('');
        });
        new MutationObserver(() => {
            if (JSON.parse(document.body.dataset.healthDetails || '{}').closeCode === 4002) sample.cache = true;
            if (document.body.dataset.healthReason && sample.reason === 'none')
                sample.reason = document.body.dataset.healthReason;
        }).observe(document.body, {attributeFilter: ['data-health-reason']});
        let x, y;
        canvas.addEventListener('pointerup', e => { x = e.clientX; y = e.clientY; }, {once: true});
        const kind = target => {
            if (!target) return 'missing';
            if (target === canvas) return 'canvas';
            if (!canvas.isConnected) return 'replaced';
            if (target.tagName === 'CANVAS') return 'second';
            if (target.id === 'noVNC_mouse_capture_elem') return 'capture';
            if (target.contains?.(canvas)) return 'ancestor';
            if (target === window) return 'window';
            if (target.closest?.('header, footer')) return 'toolbar';
            if (target.closest?.('dialog, [popover]')) return 'dialog';
            if (target.closest?.('[role="status"], #connection-panel, #owner-panel')) return 'notice';
            if (target.closest?.('#desktop')) return 'desktop';
            if (target.id === 'pan-hint') return 'pan';
            if (target.localName?.startsWith('x-pw-')) return 'playwright';
            if (['div','span','video','img','iframe','input','button','textarea','svg'].includes(target.localName))
                return target.localName;
            return target.localName?.includes('-') ? 'custom' : 'offtarget';
        };
        Object.defineProperty(sample, 'target', {get: () =>
            x === undefined ? 'missing' : kind(document.elementFromPoint(x, y))});
        canvas.addEventListener('pointermove', e => {
            if (e.buttons === 1 && canvas.hasPointerCapture(e.pointerId) &&
                document.elementFromPoint(e.clientX, e.clientY)?.id === 'noVNC_mouse_capture_elem')
                sample.covered = true;
        }, {passive: true});
        window.addEventListener('wheel', e => {
            if (!e.isTrusted) sample.miss = 'untrusted';
            else if (e.target !== canvas) {
                const target = e.target;
                const current = document.elementFromPoint(e.clientX, e.clientY);
                sample.hit = (e.clientX !== x || e.clientY !== y) ? 'moved'
                    : current === canvas ? 'canvas' : current === target ? 'blocked' : 'other';
                sample.miss = kind(target);
            }
            sample.deltas.push(e.deltaMode || e.deltaX || e.ctrlKey ? null : e.deltaY);
        }, {capture: true, passive: true});
        return sample;
    }""")
    drag(12, 300)
    expect('drag', 0, end, 0)
    scroll = 0
    for step, dy in enumerate(WHEEL_DELTAS, 1):
        # A wheel is hit-tested independently after a drag. Never deliver a
        # synthetic gesture through a local overlay or replay an input.
        try:
            page.wait_for_function("s => s.target === 'canvas'", arg=trace, timeout=2000)
        except BrowserTimeout:
            target = trace.evaluate('s => s.target')
            category = 'cache' if trace.evaluate('s => s.cache') else next(iter(failures), 'none')
            prev, flags = trace.evaluate('s => [s.prev, s.flags]')
            print(f'CI_NOTES covered step={step} dom={target} {transport_status(desk.run, trace)} '
                  f'decoder={category} prev={prev} flags={flags}', flush=True)
            raise AssertionError('viewer canvas is covered at the drag endpoint') from None
        page.mouse.wheel(0, dy)
        scroll += dy if abs(dy) < 50 else (48 if dy > 0 else -48)
        expect('wheel', 0, end, scroll, step=step)

    # The application can report the correct offset before Playwright
    # dispatches the last framesent callback. Never resend a gesture.
    def wheel_observed():
        if len(wheel) < len(WHEEL_DELTAS):
            page.wait_for_timeout(10)
        return len(wheel) >= len(WHEEL_DELTAS)

    wait(wheel_observed, 'all eight wheel events on the viewer socket', 2)
    events = trace.json_value()
    assert not events['covered'], 'emulated mouse capture intercepted native drag'
    assert not events['miss'] and tuple(events['deltas']) == WHEEL_DELTAS, 'unexpected browser wheel input'
    assert tuple(wheel) == WHEEL_DELTAS, 'viewer changed the wheel sequence'
    print('Pixel deltas, reversals and discrete steps preserve the selected line')

    desk.send('key', 'ctrl+Home')
    expect('home', 0, 0, 0)
    canvas = desk.remote.canvas

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def at_end(length):
        current = view()
        return current['anchor'] == current['cursor'] == length and current['scroll_y'] > 0

    # First keep the real rapid sequence. Then isolate each boundary with
    # a neutral browser blur between the drag and the next shortcut.
    expected = body
    for staged in (False, True):
        before = generation()
        length = len(expected.encode('utf-16-le')) // 2
        drag(300, 12)
        expect('repeat' if staged else 'reverse', end, 0, 0)
        sent.clear()
        stage = 'burst'
        try:
            if staged:
                stage = 'focus'
                assert canvas.evaluate('el => document.activeElement === el')
                canvas.evaluate('el => el.blur()')
                wait(lambda: canvas.evaluate('el => document.activeElement === el && document.hasFocus()'),
                     'canvas recovers focus after a completed drag', 2)
                stage = 'copy'
                desk.send('key', 'ctrl+c')
                wait(lambda: generation() > before, 'clipboard generation advanced', 3)
                stage = 'end'
                desk.send('key', 'ctrl+End')
                wait(lambda: at_end(length), 'cursor at the end of the document', 3)
                stage = 'paste'
                desk.send('key', 'ctrl+v')
            else:
                desk.send('key', 'ctrl+c', 'key', 'ctrl+End', 'key', 'ctrl+v')
            expected += line
            NOTES['note_state'](desk.run, window, expected, dirty=True, name=path.name)
            # Playwright dispatches socket notifications only while pumping its event loop.
            def delivered():
                if len(sent) != len(SHORTCUT_KEYS):
                    page.wait_for_timeout(10)
                return len(sent) == len(SHORTCUT_KEYS)

            wait(delivered, 'all three Ctrl chords on the viewer socket', 2)
        except Exception:
            # Only publish fixed state flags, never text, URLs, or clipboard data.
            try:
                focused = canvas.evaluate('el => document.activeElement === el && document.hasFocus()')
                flags = ''.join(str(int(k in sent)) for k in SHORTCUT_KEYS)
                print(f"CI_NOTES {stage} canvas={int(focused)} editor={int(bool(state().get('focused')))} "
                      f"sent={flags} copied={int(generation() > before)} end={int(at_end(length))}", flush=True)
            except Exception:
                print(f'CI_NOTES {stage}', flush=True)
            raise
        desk.send('key', 'ctrl+Home')
        expect('rewind', 0, 0, 0)

    # A deliberate move to the local toolbar must never be undone.
    drag(300, 12)
    expect('toolbar', end, 0, 0)
    toolbar = page.locator('#fit')
    toolbar.focus()
    assert toolbar.evaluate('el => document.activeElement === el')
    toolbar.evaluate('el => el.blur()')
    assert not canvas.evaluate('el => document.activeElement === el')
    canvas.focus()
    desk.send('key', 'ctrl+Home')
    expect('refocus', 0, 0, 0)
    move(40, 31)
    desk.send('click', 1, 'click', 1)
    wait(lambda: state()['selection'] == [0, 5], 'double-click selects only Alpha', 3)
    print('Rapid and staged Unicode paste, canvas focus recovery, toolbar focus and double-click passed')

    desk.send('key', 'ctrl+Home')
    expect('home', 0, 0, 0)
    page.wait_for_timeout(550)  # Start a new gesture after the double-click.
    move(12, 31)
    desk.send('mousedown', 1)
    try:
        move(300, editor['height'] - 2)
        wait(lambda: view()['scroll_y'] > editor['height'], 'stationary edge drag scrolls a page', 4)
        down = view()
        assert down['anchor'] == 0 and down['cursor'] > 2 * end, down
        move(40, 2)
        wait(lambda: view()['scroll_y'] < down['scroll_y'] - 100, 'top edge reverses the drag', 3)
        up = view()
        assert up['anchor'] == 0 and up['cursor'] < down['cursor'], (down, up)
    finally:
        desk.send('mouseup', 1)
    page.wait_for_timeout(150)
    released = view()
    page.wait_for_timeout(250)
    assert released['scroll_y'] > 0 and released == view(), (released, view())
    print('Holding either edge scrolls the selection and release stops it')
    desk.send('key', 'ctrl+End')
    suffix = type_periods(desk.remote)
    NOTES['note_state'](desk.run, window, expected + suffix, dirty=True, name=path.name)
    print('Notes receives each physical period once and preserves Shift+Period')


def exercise_chrome(desk, binary):
    # Read only the synthetic page's title through the compositor. Input must
    # traverse the normal viewer, including the system browser's window frame.
    fixture = runpy.run_path(str(ROOT/'scripts/verify-chromium-paste-menu.py'))
    target = desk.run/'selection.html'
    target.write_text("""<!doctype html><title>Luma Chromium</title>
        <style>body { margin:0; width:2000px; height:4000px }
        p { margin:0; padding:40px; font:20px/32px monospace }</style>
        <p>Alpha Bravo Delta</p><input>
        <script>
        const field = document.querySelector('input');
        field.oninput = report;
        let x = -1, y = -1;
        function report() {
            const sel = getSelection();
            document.title = ['Luma Chromium',x,y,scrollX,scrollY,sel.anchorOffset,
                              sel.focusOffset,sel.toString().length,field.value,'end'].join('|');
        }
        onmousemove = e => { x = e.clientX; y = e.clientY; report() };
        onscroll = document.onselectionchange = report;
        report();
        </script>""")
    result = {'checks': []}
    fixture['launch_desktop_browser'](desk, 'google-chrome.desktop', binary, target, result)

    def window():
        return next(w for w in desk.state()['windows'] if w['id'] == result['launcher']['window'])

    def sample():
        return list(map(int, window()['title'].split('|')[1:8]))

    def move(x, y):
        point = desk.hit_point(window(), dict(x=x, y=y, width=0, height=0))
        desk.send('mousemove', *point)

    wait(lambda: window()['active'] and '|end' in window()['title'], 'Chrome test page')
    page = desk.remote.page
    move(200, 200)
    wait(lambda: sample()[0] >= 0, 'page pointer')
    x, y = sample()[:2]
    left, top = 200 - x, 200 - y
    move(left + 40, top + 56)
    desk.send('mousedown', 1)
    try:
        move(left + 260, top + 56)
    finally:
        desk.send('mouseup', 1)
    wait(lambda: sample()[2:] == [0, 0, 0, 17, 17], 'Chrome selects the line', 3)
    sx = sy = 0
    for dx, dy in ((0, 6), (0, 14), (0, -5), (12, 0), (-12, 0), (0, 120), (0, -120)):
        page.mouse.wheel(dx, dy)
        sx += dx
        sy += dy
        wait(lambda: sample()[2:] == [sx, sy, 0, 17, 17],
             f'Chrome retains the exact selection at scroll position ({sx}, {sy})', 3)
    print('Chrome preserves the selection during vertical and horizontal scrolling')
    page.keyboard.press('Tab')
    suffix = type_periods(desk.remote)
    wait(lambda: f'|{suffix}|end' in window()['title'], 'Chrome receives each physical period once', 4)
    print('Chrome receives each physical period once and preserves Shift+Period')


@contextmanager
def viewer(driver, directory, home, args):
    size = (940, 1084)
    if args.headless_viewer:
        if args.headless_viewer == 'firefox':
            browser = driver.firefox.launch(executable_path=os.getenv('LUMA_TEST_FIREFOX'))
        else:
            # Keep the native and emulated scale equal. Otherwise Chromium
            # divides Playwright wheel deltas by the emulated DPR.
            browser = driver.chromium.launch(
                executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                chromium_sandbox=True, args=['--disable-gpu', '--disable-background-networking',
                                              f'--force-device-scale-factor={args.scale}'])
        try:
            page = browser.new_page(viewport={'width': size[0], 'height': size[1]},
                                    device_scale_factor=args.scale)
            yield page, page.bring_to_front
        finally:
            browser.close()
    else:
        browser = BrowserFixture(directory, driver, size=size, environment={'HOME': str(home)},
                                 device_scale_factor=args.scale, chromium_native_scale=True)
        try:
            yield browser.page, browser.focus
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=['release', 'debug'], default='release')
    parser.add_argument('--scale', type=int, choices=[1, 2], default=1)
    parser.add_argument('--chrome', type=Path, help='exercise the installed Google Chrome executable')
    parser.add_argument('--headless-viewer', choices=['chromium', 'firefox'])
    parser.add_argument('--failure-image', type=Path, help='save only the synthetic desktop canvas on failure')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='viewer-selection-', dir=parent))
    print(directory, flush=True)
    run = directory/'live'
    with tempfile.TemporaryDirectory(prefix='luma-selection-') as temporary:
        home = Path(temporary)
        flags = ['--direct-desktop', '--profile', args.profile]
        profile = None if args.chrome else directory/'profile'
        with SESSION.launch(run, home, profile, demo=False, extra_args=flags,
                            extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, live), \
                ControlClient(live['runtime']) as control, sync_playwright() as driver, \
                viewer(driver, directory, home, args) as (page, focus):
            sent = set()
            wheel = []
            if not args.chrome:
                page.on('websocket', lambda socket: observe_input(socket, sent, wheel))
            try:
                page.goto((run/'remote-url').read_text().strip())
            except Exception:
                raise RuntimeError('Could not open the isolated HD viewer') from None
            try:
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                desk = SESSION.Desktop(run, live, control, ViewerInput(page))
                wait(lambda: desk.state()['outputs'][0]['scale'] == args.scale, 'viewer output scale')
                focus()
                if args.chrome:
                    exercise_chrome(desk, args.chrome.resolve(strict=True))
                else:
                    exercise(desk, home, sent, wheel)
            except Exception:
                if args.failure_image:
                    try:
                        page.locator('#desktop canvas').first.screenshot(path=args.failure_image, timeout=3000)
                    except Exception:
                        print('No canvas available for failure capture')
                raise


if __name__ == '__main__':
    main()
