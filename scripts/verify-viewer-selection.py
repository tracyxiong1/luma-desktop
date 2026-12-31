#!/usr/bin/env python3
"""Exercise selection, scrolling and typing in Notes or stock Chrome via the HD browser viewer."""
import argparse
from contextlib import contextmanager
import math
from pathlib import Path
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput, headless_viewer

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
HOME_KEY = 0xff50
WHEEL_DELTAS = (4, 8, 16, 12, -6, -34, 120, -120)


def wheel_status(samples, step):
    if len(samples) != step:
        return 'missing' if len(samples) < step else 'extra'
    return 'match' if tuple(samples) == WHEEL_DELTAS[:step] else 'changed'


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
        elif control and down and (symbol in SHORTCUT_KEYS or symbol == HOME_KEY):
            sent.add(symbol)

    socket.on('framesent', frame)


def notes_view_matches(snapshot, expected):
    # Qt publishes the live range on selection changes and the directional
    # view on frame swaps. A previous frame can outlive a collapsed selection.
    return (snapshot['chrome']['editorView'] == expected
            and snapshot['selection'] == sorted((expected['anchor'], expected['cursor'])))


def exercise(desk, home, sent, wheel):
    line = 'Alpha Bravo 项目 📝'
    end = len(line.encode('utf-16-le')) // 2
    body = '\n'.join([line] * 80)
    path = home/'00.txt'
    path.write_text(body)
    window = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    page = desk.remote.page
    rejected_encoding = False

    def observe_error(message):
        nonlocal rejected_encoding
        if message.type == 'error' and message.text.startswith('Failed while connected: Unsupported encoding'):
            rejected_encoding = True

    page.on('console', observe_error)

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
            wait(lambda: notes_view_matches(state(), expected), 'selection and scroll', 3)
        except AssertionError:
            # Only report positions relative to the synthetic first line.
            current = state()
            actual = current['chrome']['editorView']
            positions = {0: 'start', end: 'end'}
            extra = ''
            if stage == 'wheel':
                # A reconnect can leave the page "connected" with a new canvas.
                try:
                    events = trace.json_value()
                    dom = wheel_status(events['deltas'], step)
                    if events['detached']:
                        dom = 'replaced'
                    elif events['miss']:
                        dom = 'offtarget'
                except Exception:
                    dom = 'unavailable'
                extra = f' step={step} dom={dom} wire={wheel_status(wheel, step)}'
            elif stage in ('home', 'rewind', 'refocus'):
                events = trace.json_value()
                extra = (f" same={int(not events['detached'])} focus={int(events['focused'])}"
                         f" sent={int(HOME_KEY in sent)} encoding={int(rejected_encoding)}")
            print(f"CI_NOTES {stage} editor={int(bool(current.get('focused')))} "
                  f"anchor={positions.get(actual['anchor'], 'other')} "
                  f"cursor={positions.get(actual['cursor'], 'other')} "
                  f"scroll_ok={int(actual['scroll_y'] == scroll)} "
                  f"live_ok={int(current['selection'] == sorted((anchor, cursor)))}{extra}", flush=True)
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
    trace = desk.remote.canvas.evaluate_handle("""canvas => {
        const sample = {miss: false, covered: false, deltas: []};
        Object.defineProperty(sample, 'detached', {enumerable: true, get: () => !canvas.isConnected});
        Object.defineProperty(sample, 'focused', {enumerable: true, get: () => document.activeElement === canvas});
        canvas.addEventListener('pointermove', e => {
            if (e.buttons === 1 && canvas.hasPointerCapture(e.pointerId) &&
                document.elementFromPoint(e.clientX, e.clientY)?.id === 'noVNC_mouse_capture_elem')
                sample.covered = true;
        }, {passive: true});
        window.addEventListener('wheel', e => {
            if (!e.isTrusted || e.target !== canvas) sample.miss = true;
            sample.deltas.push(e.deltaMode || e.deltaX || e.ctrlKey ? null : e.deltaY);
        }, {capture: true, passive: true});
        return sample;
    }""")
    drag(12, 300)
    expect('drag', 0, end, 0)
    scroll = 0
    for step, dy in enumerate(WHEEL_DELTAS, 1):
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
    assert not events['detached'], 'viewer reconnected during selection'
    assert not events['covered'], 'emulated mouse capture intercepted native drag'
    assert not events['miss'] and tuple(events['deltas']) == WHEEL_DELTAS, 'unexpected browser wheel input'
    assert tuple(wheel) == WHEEL_DELTAS, 'viewer changed the wheel sequence'
    print('Pixel deltas, reversals and discrete steps preserve the selected line')

    def home_observed():
        if HOME_KEY not in sent:
            page.wait_for_timeout(10)
        return HOME_KEY in sent

    def rewind(stage):
        sent.discard(HOME_KEY)
        desk.send('key', 'ctrl+Home')
        expect(stage, 0, 0, 0)
        wait(home_observed, 'Ctrl+Home on the viewer socket', 2)
        assert not trace.json_value()['detached'], 'viewer reconnected during keyboard navigation'

    rewind('home')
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
        rewind('rewind')

    # A deliberate move to the local toolbar must never be undone.
    drag(300, 12)
    expect('toolbar', end, 0, 0)
    toolbar = page.locator('#fit')
    toolbar.focus()
    assert toolbar.evaluate('el => document.activeElement === el')
    toolbar.evaluate('el => el.blur()')
    assert not canvas.evaluate('el => document.activeElement === el')
    canvas.focus()
    rewind('refocus')
    move(40, 31)
    desk.send('click', 1, 'click', 1)
    wait(lambda: state()['selection'] == [0, 5], 'double-click selects only Alpha', 3)
    print('Rapid and staged Unicode paste, canvas focus recovery, toolbar focus and double-click passed')

    rewind('home')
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


# Never acknowledge a new edit with a title left by the preceding tab visit.
# A repeated search could also succeed by reusing the previous Find result.
FIND_ROUNDS = (('b', 'LumaSearch'), ('g', 'NovaSearch'), ('j', 'IrisSearch'), ('p', 'MintSearch'))


def find_field_ready(title, tab, value, visit, *, selected=False):
    # Focus can precede mouseup, while the previous Find link is still selected.
    # Wait for this visit's click and the actual selection, even on an autofocus field.
    selection = value if selected else ''
    return title.startswith(f'{tab}|{value}|INPUT|1|{selection}|{visit}|')


def exercise_find_copy(desk, binary):
    """Copy the result of a rapid native Find over a previously seeded clipboard."""
    tabs = []
    links = ' '.join(f'<a href="#match">{word}</a>' for _, word in FIND_ROUNDS)
    for name in ('Alpha', 'Beta'):
        target = desk.run / (name + '.html')
        target.write_text("""<!doctype html><meta charset="utf-8">
            <input autofocus style="display:block;width:95%;height:180px">
            LINKS
            <script>
            const field = document.querySelector('input');
            let clicks = 0;
            field.addEventListener('click', () => { ++clicks; report(); });
            field.addEventListener('select', report);
            function report() {
                document.title = ['TAB', field.value, document.activeElement.tagName,
                                  +document.hasFocus(), getSelection().toString(), clicks, 'end'].join('|');
            }
            for (const e of ['focus','blur','input','selectionchange','pageshow'])
                addEventListener(e, report, true);
            report();
            </script>""".replace('TAB', name).replace('LINKS', links))
        tabs.append(target.as_uri())
    app = 'org.example.FindCopy.desktop'
    install_fixture_entry(desk.run / 'data', app, 'Find and Copy', [
        str(binary), '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
        '--ozone-platform=wayland', '--password-store=basic',
        '--user-data-dir=' + str(desk.run / 'find-profile'), *tabs,
    ], visible=True)
    desk.request_app(app)

    def window():
        return next((w for w in desk.state()['windows'] if w['role'] == 'application'
                     and w['backend'] == 'wayland' and w['visible'] and w['active'] and w['buffer']
                     and w['title'].startswith(('Alpha|', 'Beta|'))), None)

    def expect(step, predicate, timeout=5):
        try:
            return wait(predicate, 'Chrome Find ' + step, timeout)
        except AssertionError:
            # No window titles, selection text or clipboard data in the report.
            print(f'CI_CHROME find round={attempt} step={step}', flush=True)
            raise

    def check(step, prefix):
        return expect(step, lambda: (w := window()) and w['title'].startswith(prefix) and w)

    def select_all(name, value):
        desk.send('key', 'ctrl+a')
        expect('select', lambda: (w := window()) and
               find_field_ready(w['title'], name, value, attempt, selected=True))

    def focus(tab, name, previous):
        desk.send('key', 'ctrl+' + tab)
        target = check('tab', name + '|')
        point = desk.hit_point(target, dict(x=150, y=190, width=0, height=0))
        desk.send('mousemove', *point, 'click', 1)
        expect('focus', lambda: (w := window()) and
               find_field_ready(w['title'], name, previous, attempt), 15)
        if previous:
            select_all(name, previous)

    def copy(step):
        old = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+c')
        expect(step, lambda: desk.control.request('metrics')['clipboard_generation'] > old, 3)

    wait(window, 'Chrome opens the local tabs', 20)
    completed = []
    previous_probe = ''
    for attempt, (probe, word) in enumerate(FIND_ROUNDS, 1):
        marker = 'old' + str(attempt)
        focus('1', 'Alpha', 'a' if completed else '')
        desk.send('type', '--clearmodifiers', '--', marker)
        check('seed', 'Alpha|' + marker + '|INPUT|1|')
        select_all('Alpha', marker)
        copy('seed-copy')
        desk.send('key', 'a')
        check('replace', 'Alpha|a|INPUT|1|')
        focus('2', 'Beta', previous_probe)
        desk.send('key', probe)
        check('edit', f'Beta|{probe}|INPUT|1|')
        desk.send('key', 'ctrl+f')
        check('open', f'Beta|{probe}|INPUT|0|')
        desk.send('type', '--clearmodifiers', '--', word.lower(), 'key', 'Escape')
        check('match', f'Beta|{probe}|A|1|{word}|')
        copy('copy')
        desk.send('key', 'ctrl+1')
        check('return', 'Alpha|a|INPUT|1|')
        desk.send('key', 'End', 'key', 'ctrl+v')
        check('paste', f'Alpha|a{word}|INPUT|1|')
        desk.send('key', 'ctrl+z')
        check('undo', 'Alpha|a|INPUT|1|')
        previous_probe = probe
        completed.append(attempt)
    print('CI_FIND', *completed)


def chrome_selection_sample(title):
    # Mouse and scroll positions are CSS pixels. An intermediate subpixel
    # offset must not abort polling or be rounded to a passing endpoint.
    x, y, sx, sy, anchor, focus, length = title.split('|')[1:8]
    coordinates = list(map(float, (x, y, sx, sy)))
    if not all(map(math.isfinite, coordinates)):
        raise ValueError('Non-finite Chrome coordinates')
    return [*coordinates, int(anchor), int(focus), int(length)]


def chrome_wheel_result(step, previous, target, observed):
    position = observed[:2]
    if position == target:
        scroll = 'match'
    elif position == previous:
        scroll = 'stale'
    elif any(not value.is_integer() for value in position):
        scroll = 'fractional'
    else:
        scroll = 'other'
    selection = 'match' if observed[2:] == [0, 17, 17] else 'lost' if observed[-1] == 0 else 'changed'
    return f'CI_CHROME wheel step={step} scroll={scroll} selection={selection}'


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
        return chrome_selection_sample(window()['title'])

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
    position = [0, 0]
    steps = ((0, 6), (0, 14), (0, -5), (12, 0), (-12, 0), (0, 120), (0, -120))
    for step, (dx, dy) in enumerate(steps, 1):
        target = [position[0] + dx, position[1] + dy]
        page.mouse.wheel(dx, dy)
        try:
            wait(lambda: sample()[2:] == [*target, 0, 17, 17],
                 f'Chrome retains the exact selection at scroll position {target}', 3)
        except AssertionError:
            print(chrome_wheel_result(step, position, target, sample()[2:]), flush=True)
            raise
        position = target
    print('Chrome preserves the selection during vertical and horizontal scrolling')
    page.keyboard.press('Tab')
    suffix = type_periods(desk.remote)
    wait(lambda: f'|{suffix}|end' in window()['title'], 'Chrome receives each physical period once', 4)
    print('Chrome receives each physical period once and preserves Shift+Period')


@contextmanager
def viewer(driver, directory, home, args):
    size = (940, 1084)
    if args.headless_viewer:
        with headless_viewer(driver, args.headless_viewer, size, args.scale) as active:
            yield active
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
    parser.add_argument('--find-copy', action='store_true', help='use two regular Chrome tabs and native Find')
    parser.add_argument('--with-ime', action='store_true', help='exercise Chrome with the session input method')
    parser.add_argument('--headless-viewer', choices=['chromium', 'firefox'])
    parser.add_argument('--failure-image', type=Path, help='save only the synthetic desktop canvas on failure')
    args = parser.parse_args()
    if (args.find_copy or args.with_ime) and not args.chrome:
        parser.error('--find-copy and --with-ime require --chrome')
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='viewer-selection-', dir=parent))
    print(directory, flush=True)
    run = directory/'live'
    with tempfile.TemporaryDirectory(prefix='luma-selection-') as temporary:
        home = Path(temporary)
        flags = ['--direct-desktop', '--profile', args.profile]
        if args.with_ime:
            flags.append('--with-ime')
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
                    verify = exercise_find_copy if args.find_copy else exercise_chrome
                    verify(desk, args.chrome.resolve(strict=True))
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
