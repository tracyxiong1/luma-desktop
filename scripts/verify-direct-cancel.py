#!/usr/bin/env python3
"""Verify mouse chords and browser blur on one live HD lease without a host desktop."""
import argparse
from contextlib import closing, ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from measurement_window import browser_window_pid
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from validation import DesktopTarget, owned_process, verification_root, wait
from validation_remote import _transport, wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
DIRECT = runpy.run_path(str(ROOT/'scripts/verify-direct-recovery.py'))
SESSION = DIRECT['SESSION']
FOCUS_TARGET = 'Luma HD Focus Target'


def input_event(packet):
    # Observe only the relevant standard RFB messages. Never log the WebSocket URL or raw traffic.
    if isinstance(packet, bytes):
        if len(packet) == 6 and packet[0] == 5:
            return {0: 'up', 1: 'left', 4: 'right', 5: 'left+right'}.get(packet[1], 'other-buttons')
        if len(packet) == 8 and packet[0] == 4:
            key = {0xffd3: 'F22', 0xffd5: 'F24', 0xffeb: 'Super', 0xffec: 'Super'}.get(
                int.from_bytes(packet[4:], 'big'))
            if key:
                return key + ('+' if packet[1] else '-')


def check_chord(events):
    # Moves may repeat a mask, but no intermediate release, cancellation or
    # spurious click may be hidden by the next button transition.
    transitions = []
    for event in events:
        if not transitions or transitions[-1] != event:
            transitions.append(event)
    if transitions[:1] == ['up']:
        transitions.pop(0)
    assert transitions == ['left', 'left+right', 'left', 'up']


def check_release(events, drag):
    # Both canvas and window blur may request cleanup. The first release must already be safe.
    brackets = [e for e in events if e.startswith('F24')]
    assert brackets and brackets == ['F24+', 'F24-'] * (len(brackets)//2)
    begin = events.index('F24+')
    end = events.index('F24-')
    if drag:
        held = events.index('left')
        release = events.index('up', held + 1)
        assert [e for e in events if e.startswith('F22')] == ['F22+', 'F22-']
        assert held < events.index('F22+') < events.index('F22-') < begin < release < end
        assert 'left' not in events[release:]
    else:
        assert not any(e.startswith('F22') for e in events)
        assert [e for e in events if e.startswith('Super')] == ['Super+', 'Super-']
        assert events.index('Super+') < begin < events.index('Super-') < end


def process_identities(session, browser_pid):
    pids = [session[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'gtk_pid')]
    pids += [session['remote']['pid'], session['remote_exporter']['pid'], browser_pid]
    identities = {}
    for pid in pids:
        current = _transport.identity(pid)
        assert current and current['state'] != 'Z'
        identities[pid] = current['start_ticks']
    return identities


def focus_away(browser, canvas, toolbar):
    page = browser.page
    if toolbar:
        # The Playwright Firefox fixture can retain document focus after X11
        # FocusOut. Check an actual element change separately from window blur.
        fit = page.locator('#fit')
        assert canvas.evaluate('e => document.activeElement === e') and fit.is_visible() and fit.is_enabled()
        fit.focus()
        return lambda: fit.evaluate('e => document.activeElement === e && document.hasFocus() && !document.hidden')
    browser.focus(FOCUS_TARGET)
    return lambda: page.evaluate('!document.hasFocus() && !document.hidden')


def release_outside(browser, presented, connection, check):
    # XTEST only on BrowserFixture's private display. The key goes up in a
    # different application, so returning to the viewer cannot deliver keyup.
    assert browser.env['DISPLAY'] == f':{browser.display_lease.number}'

    def x(*args):
        return subprocess.check_output(['xdotool', *args], env=browser.env, timeout=5, text=True).strip()

    viewer = x('getwindowfocus')
    assert int(x('getwindowpid', viewer)) == check['browser_pid']
    try:
        x('keydown', 'Super_L', 'key', 'Tab')
        wait(presented, 'presented switcher before external key release')
        browser.focus(FOCUS_TARGET)
        outside = x('getwindowfocus')
        assert viewer != outside and x('getwindowname', outside) == FOCUS_TARGET
    finally:
        x('keyup', 'Super_L')
    # Give the browser the same two-second observation interval as the X11
    # missed-blur control. A delivered blur cannot satisfy this distinct case.
    browser.page.wait_for_timeout(2000)
    assert x('getwindowfocus') == outside and browser.page.evaluate('document.hasFocus() && !document.hidden')
    assert presented()
    check['outside'] = connection()
    browser.focus()
    assert x('getwindowfocus') == viewer and presented()
    x('key', 'b')


def exercise(run, session, browser, control, measurement, result, *, toolbar):
    page = browser.page
    events, leases, errors = [], [], []

    def observe(socket):
        address = urlsplit(socket.url)
        if address.path != '/websocket':
            return
        leases.append(parse_qs(address.query)['lease'][0])

        def sent(packet):
            if event := input_event(packet):
                events.append(event)

        socket.on('framesent', sent)

    page.on('websocket', observe)
    page.on('pageerror', lambda error: errors.append(type(error).__name__))
    page.on('request', lambda req: errors.append('release') if urlsplit(req.url).path == '/release' else None)
    link = (run/'remote-url').read_text().strip()
    assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
    page.goto(link, wait_until='commit')
    canvas = page.locator('body[data-state=connected] #desktop canvas')
    canvas.wait_for(timeout=20000)
    wait_for_frame_encoding(run/'remote-exporter-1.log', 'tight')

    def state():
        return control.state()['state']

    def metrics():
        return control.request('metrics')

    def connection():
        owner = control.request('remote_input_status')['remote_input']
        lease, = leases
        report = measurement.hd_connection(session, control, owner, lease, scale=2)
        assert not errors
        return dict(report, terminal_count=owner['terminal_count'], expected_terminal=owner['expected_terminal'])

    def neutral():
        m = metrics()
        return (DIRECT['clean_seat'](m) and not any(m['ime_gate'][k] for k in ('pending_keys', 'suppressed_keys'))
                and not any(m['system_keys'][k] for k in ('physical_keys', 'consumed_keys', 'pending_prefix',
                                                           'gesture', 'passthrough')))

    def window(pid):
        return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped'] and w['visible']
                     and w['buffer'] and not w['layout_pending']), None)

    def focus():
        page.bring_to_front()
        browser.focus()
        if toolbar:
            canvas.focus()
            assert canvas.evaluate('e => document.activeElement === e')
        wait(lambda: page.evaluate('document.hasFocus() && !document.hidden'), 'visible browser focus')

    def blur(start, drag):
        check = result['drag' if drag else 'switcher'] = {}
        m = metrics()
        check['held'] = dict(keys=m['system_keys']['physical_keys'], buttons=m['pointer_buttons_pressed'],
                             moving=m['pointer_move_window'], gesture=m['system_keys']['gesture'])
        away = focus_away(browser, canvas, toolbar)
        try:
            wait(away, 'visible toolbar focus' if toolbar else 'native external blur')
            wait(lambda: away() and 'F24-' in events[start:], 'cleanup on the live socket')
            wait(neutral, 'held input drained before local release')
            assert away()
            check['connection'] = connection()
            assert check['connection'] == result['connection']
        finally:
            check['events'] = events[start:]
        check_release(check['events'], drag)

    def point(x, y):
        box = canvas.bounding_box()
        output, = state()['outputs']
        return [box[k] + coord*box[size]/output[size] for k, coord, size in (
            ('x', x, 'width'), ('y', y, 'height'))]

    def notes():
        return window(session['demo_pid'])

    def qt():
        return SESSION['read'](run/'qt-ime.json')

    def rect():
        current = notes()
        return [current[k] for k in ('x', 'y', 'width', 'height')]

    def drag(fraction):
        area = wait(lambda: qt().get('chrome', {}).get('chrome', {}).get('drag'), 'Notes title geometry')
        x, y, _, _ = rect()
        x += area['x'] + fraction*area['width']
        y += area['y'] + area['height']/2
        page.mouse.move(*point(x, y))
        page.mouse.down()
        page.mouse.move(*point(x+20, y+10))
        wait(lambda: metrics()['pointer_move_window'] == note['id'], 'actual Notes move grab')
        page.mouse.move(*point(x+68, y+36))
        moved = wait(lambda: value if (value := rect())[0] >= initial[0]+40 else None, 'held move displacement')
        m = metrics()
        assert m['pointer_grabbed'] and m['pointer_buttons_pressed'] == 1 and m['pointer_move_window'] == note['id']
        return moved

    def retired():
        s = state()
        if not s['switcher']['active'] and not any(w.get('shell_panel') == 'switcher_preview' for w in s['windows']):
            return s

    page.bring_to_front()
    browser.focus()
    result['connection'] = connection()
    note = wait(notes, 'mapped Notes')
    gtk = wait(lambda: window(session['gtk_pid']), 'mapped GTK')
    # Chromium can initially focus its address bar. Click a presented target
    # before requiring DOM focus, as in the X11 switcher verifier.
    if not notes()['active']:
        def dock_button():
            ui = SESSION['read'](run/'shell-state.json').get('switcher_ui', {})
            return next((row['geometry'] for row in ui.get('dock_buttons', [])
                         if row['application'] == note['application']
                         and row['geometry']['visible'] and row['geometry']['enabled']), None)
        button = wait(dock_button, 'Notes Dock button')
        dock = next(w for w in state()['windows'] if w.get('shell_panel') == 'dock')
        page.mouse.click(*point(dock['x']+button['x']+button['width']/2, dock['y']+button['y']+button['height']/2))
        wait(lambda: notes()['active'], 'activate Notes from Dock')
    page.mouse.click(*point(notes()['x']+140, notes()['y']+180))
    wait(lambda: page.evaluate('document.hasFocus() && !document.hidden') and qt().get('focused'),
         'browser and Notes editor focus')
    page.keyboard.press('a')
    wait(lambda: qt().get('focused') and qt()['text'] == 'a' and neutral(), 'exact initial Notes input')
    # A second physical press may hit a capture overlay and blur the canvas
    # even when the browser window stays focused. Check both ends of the link.
    start = len(events)
    chord = result['chord'] = dict(buttons=[])
    try:
        for action, button, held in [(page.mouse.down, 'left', 1), (page.mouse.down, 'right', 2),
                                     (page.mouse.up, 'right', 1), (page.mouse.up, 'left', 0)]:
            action(button=button)
            assert canvas.evaluate('e => document.hasFocus() && document.activeElement === e')
            wait(lambda: metrics()['pointer_buttons_pressed'] == held, f'{held} held buttons in the mouse chord')
            chord['buttons'].append(held)
        wait(neutral, 'seat after mouse chord')
        assert connection() == result['connection'] and notes()['active'] and qt()['text'] == 'a'
    finally:
        chord['events'] = events[start:]
    check_chord(chord['events'])
    # The Notes text area can open a context menu on the secondary press.
    # Return to the editor before exercising unrelated focus transitions.
    page.keyboard.press('Escape')
    wait(lambda: qt()['focused'] and notes()['active'] and neutral(), 'original Notes editor after chord')
    assert qt()['text'] == 'a' and not qt()['preedit']
    before = wait(retired, 'initial switcher idle')
    start = len(events)
    page.keyboard.down('Meta')
    page.keyboard.press('Tab')

    def presented():
        s, m = state(), metrics()
        if not s['switcher']['active'] or not m['system_keys']['gesture'] or m['system_keys']['physical_keys'] != 1:
            return None
        if any(w.get('shell_panel') == 'switcher_preview' and w['id'] in m['presented_windows'] for w in s['windows']):
            return s['switcher']

    preview = wait(presented, 'held Super and presented keyboard preview')
    assert preview['keyboard'] and notes()['active']
    assert next(e for e in preview['entries'] if e['id'] == preview['selected'])['window'] == gtk['id']
    blur(start, False)
    after = wait(retired, 'switcher surface retires without confirmation')
    order = lambda s: [(w['id'], w['active'], w['minimized']) for w in s['windows']]
    assert order(before) == order(after) and qt()['focused'] and qt()['text'] == 'a' and not qt()['preedit']
    assert [(a['id'], a['active']) for a in after['applications']] == [(a['id'], a['active']) for a in before['applications']]
    focus()
    page.keyboard.up('Meta')
    if result['test_missed_blur']:
        check = result['external_reentry'] = dict(browser_pid=result['browser']['pid'])
        start = len(events)
        try:
            release_outside(browser, presented, connection, check)
            wait(lambda: page.evaluate('document.hasFocus()') and 'F24-' in events[start:],
                 'cleanup on first input after returning to Firefox')
        finally:
            check['events'] = events[start:]
        check_release(check['events'], False)
        assert check['outside'] == connection() == result['connection']
        assert order(wait(retired, 'external switcher retires without confirmation')) == order(before)
    else:
        page.keyboard.press('b')
    wait(lambda: notes()['active'] and qt()['text'] == 'ab' and neutral(), 'fresh input in original Notes')

    initial = result['original'] = rect()
    start = len(events)
    result['held'] = drag(.33)
    blur(start, True)
    result['restored'] = rect()
    assert result['restored'] == initial and notes()['active'] and qt()['text'] == 'ab'
    focus()
    page.mouse.up()
    wait(neutral, 'late local mouse release')
    assert rect() == initial
    start = len(events)
    result['committed'] = drag(.67)
    page.mouse.up()
    wait(lambda: neutral() and rect() == result['committed'], 'fresh drag commits')
    page.keyboard.press('Meta+Tab')
    wait(lambda: window(session['gtk_pid'])['active'], 'fresh Super release confirms GTK')
    page.keyboard.press('c')
    wait(lambda: SESSION['read'](run/'gtk-state.json').get('text') == 'c' and neutral(), 'fresh GTK input')
    result['final_connection'] = connection()
    assert result['final_connection'] == result['connection'] and qt()['text'] == 'ab'
    assert not any(e.startswith(('F22', 'F24')) for e in events[start:])
    for original in (note, gtk):
        current = window(original['pid'])
        assert all(original[key] == current[key] for key in ('pid', 'id', 'window_generation'))


def identify_browser(browser, firefox):
    pid = browser_window_pid(browser)
    exe = Path('/proc', str(pid), 'exe')
    binary = exe.resolve(strict=True)
    kind = browser.browser.browser_type.name
    assert kind == ('firefox' if firefox else 'chromium')
    with exe.open('rb') as stream:
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    if firefox:
        assert binary in (firefox, firefox.with_name('firefox-bin'))
        with firefox.open('rb') as expected:
            assert sha == hashlib.file_digest(expected, 'sha256').hexdigest()
    else:
        assert pid == browser.children[-1].pid and binary.name == 'chromium'
    return dict(name=kind, version=browser.browser.version, pid=pid, sha256=sha)


def verify(target, base, result, firefox, toolbar):
    run = base/'session'
    home = base/'home'
    home.mkdir()
    browser_home = base/'browser-home'
    browser_home.mkdir(mode=0o700)
    with target.launch(run, home, base/'profile', extra_args=['--direct-desktop', '--with-gtk']) as (process, session):
        assert process.pid == session['session_pid']
        with ExitStack() as stack:
            control = stack.enter_context(ControlClient(session['runtime']))
            result['backend'] = DIRECT['HEADLESS']['check_backend'](run, session, control)
            env = Path('/proc', str(session['compositor_pid']), 'environ').read_bytes().split(b'\0')
            assert not any(item.startswith(b'LUMA_REMOTE_CANCEL_KEY=') for item in env)
            result['capture'] = check_capture(session, 'headless', target.root, target.manifest)
            result['core_sha256'] = session['compositor_build']['sha256']
            driver = stack.enter_context(sync_playwright())
            environment = dict(HOME=str(browser_home), XDG_CONFIG_HOME=str(browser_home/'config'),
                               XDG_CACHE_HOME=str(browser_home/'cache'), XDG_RUNTIME_DIR=str(browser_home))
            browser = stack.enter_context(closing(BrowserFixture(
                base, driver, size=(1280, 900), environment=environment, firefox=bool(firefox),
                firefox_executable=firefox, device_scale_factor=2 if firefox else 1)))
            result['browser'] = identify_browser(browser, firefox)
            pid = result['browser']['pid']
            if not firefox:
                # Keep Chromium's original headed tab for native focus events.
                cdp = browser.page.context.new_cdp_session(browser.page)
                cdp.send('Emulation.setDeviceMetricsOverride',
                         dict(width=1280, height=900, deviceScaleFactor=2, mobile=False))
            if not toolbar or result['test_missed_blur']:
                stack.enter_context(owned_process(['/usr/bin/xmessage', '-title', FOCUS_TARGET, 'Independent focus target'],
                                                   env=browser.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            identities = result['start_ticks'] = process_identities(session, pid)
            exporter = session['remote_exporter']
            assert identities[exporter['pid']] == exporter['start_ticks']
            assert exporter['source_epoch'] == session['remote_input_source']
            measurement = stack.enter_context(closing(ViewerMeasurement(browser.page)))
            exercise(run, session, browser, control, measurement, result, toolbar=toolbar)
            current = SESSION['read'](run/'session.json')
            assert current['remote_exporter'] == exporter and identities == process_identities(current, pid)
            assert control.request('metrics')['system_keys']['remote_cancel_key'] == 202
    assert process.returncode == 0 and not (run/'remote-url').exists()
    assert all(not (item := _transport.identity(pid)) or item['start_ticks'] != start for pid, start in identities.items())
    result['cleanup'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--firefox-executable', type=Path, help='Playwright Firefox fixture')
    parser.add_argument('--firefox-canvas-blur', action='store_true',
                        help='test Firefox canvas-to-toolbar focus only, excluding external window blur')
    parser.add_argument('--firefox-missed-blur', action='store_true',
                        help='also require missed external blur and recovery on first input after X11 focus returns')
    args = parser.parse_args()
    if args.firefox_missed_blur and not args.firefox_canvas_blur:
        parser.error('--firefox-missed-blur requires --firefox-canvas-blur')
    if args.firefox_canvas_blur and not args.firefox_executable:
        parser.error('--firefox-canvas-blur requires --firefox-executable')
    firefox = args.firefox_executable.resolve(strict=True) if args.firefox_executable else None
    if not __debug__:
        parser.error('assertions required')
    root = verification_root(ROOT)
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='direct-cancel-', dir=root))
    print(base, flush=True)
    target = DesktopTarget(SESSION, args.installed_bundle)
    result = dict(passed=False, focus_scope='canvas-to-toolbar' if args.firefox_canvas_blur else 'external-window',
                  test_missed_blur=args.firefox_missed_blur, verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    try:
        try:
            verify(target, base, result, firefox, args.firefox_canvas_blur)
        finally:
            target.check_seal(result)
        result['passed'] = True
    except Exception as error:
        # Playwright errors may contain the private link or authentication fields.
        result['failure'] = dict(kind=type(error).__name__, frames=[
            f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)])
        if isinstance(error, AssertionError) and str(error).startswith('Timed out: ') and len(str(error)) < 120:
            result['failure']['timeout'] = str(error)
    (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
