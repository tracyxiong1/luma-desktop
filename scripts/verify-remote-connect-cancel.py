#!/usr/bin/env python3
"""Cancel a pending browser connection without changing the running desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from network_fault import FaultProxy
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
APP = 'org.luma.Probe'


def exercise(desk, browser, proxy, link, result, *, paused_exporter=False):
    page = desk.page
    body = page.locator('body')
    cancel, reconnect = page.locator('#disconnect'), page.locator('#reconnect')

    def report(name, **details):
        result['checks'].append(dict(case=name, **details))

    def cancel_with_keyboard(stage):
        result['stage'] = stage
        result['before_cancel'] = dict(state=body.get_attribute('data-state'), enabled=cancel.is_enabled())
        assert cancel.is_enabled(), result['before_cancel']
        assert cancel.inner_text() == '取消连接'
        for _ in range(14):
            if cancel.evaluate('element => element === document.activeElement'):
                break
            page.keyboard.press('Tab')
        expect(cancel).to_be_focused()
        page.keyboard.press('Enter')
        expect(body).to_have_attribute('data-state', 'disconnected')
        expect(reconnect).to_be_focused()
        assert cancel.is_disabled() and page.locator('#desktop').evaluate('element => element.inert')

    # Delay the browser's handling after the actual server response has set
    # the cookie. This delivers a successful result even after cancellation.
    page.add_init_script("""(() => {
        const request = window.fetch.bind(window);
        window.fetch = async (path, options) => {
            const response = await request(path, options);
            if (path === '/session' && options?.method === 'POST' && !window.heldValidation) {
                window.heldValidation = response.status;
                await new Promise(resolve => { window.releaseValidation = resolve; });
            }
            return response;
        };
    })();""")
    page.goto(link, wait_until='commit')
    browser.focus()
    page.wait_for_function('() => window.heldValidation === 200 && window.releaseValidation')
    cancel_with_keyboard('link_validation')
    page.evaluate('window.releaseValidation()')
    page.wait_for_timeout(350)
    assert not desk.leases and body.get_attribute('data-state') == 'disconnected'
    report('cancel_link_validation_discards_late_success', status=200, leases=len(desk.leases))

    page.keyboard.press('Enter')
    desk.ready()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before')
    note = desk.run/'input.txt'
    wait(lambda: note.exists() and note.read_text() == 'before', 'first input in the original Notes')
    exporter = desk.session['remote_exporter']['pid']
    old_lease = desk.leases[-1]
    try:
        os.kill(exporter, signal.SIGSTOP)
        reconnect.click()
        expect(body).to_have_attribute('data-state', 'draining')
        assert desk.owner()['phase'] == 'draining'
        cancel_with_keyboard('old_connection_draining')
    finally:
        os.kill(exporter, signal.SIGCONT)
    wait(lambda: desk.owner()['phase'] == 'fenced', 'the resumed exporter terminal is observed')
    page.wait_for_timeout(350)
    assert body.get_attribute('data-state') == 'disconnected' and desk.leases[-1] == old_lease
    report('cancel_drain_stops_polling_and_never_claims_a_new_lease')

    observed = len(proxy.connections)
    if paused_exporter:
        os.kill(exporter, signal.SIGSTOP)
    try:
        proxy.delay = 1.2
        page.keyboard.press('Enter')
        pending = wait(lambda: next((item for item in proxy.connections[observed:] if item['websocket']), None),
                       'a real new WebSocket handshake reaches the relay')
        pending['downstream_limit'] = 0
        proxy.delay = 0
        assert pending['sent_down'] == 0
        owner = wait(lambda: status if (status := desk.owner())['phase'] == 'active' else None,
                     'the gateway owns the pending handshake lease')
        expect(body).to_have_attribute('data-state', 'connecting')
        cancel_with_keyboard('pending_websocket_handshake')
        if paused_exporter:
            quarantined = wait(lambda: state if (state := desk.owner())['phase'] == 'draining' else None,
                               'the Core quarantines input while the exporter remains paused', 2)
            assert quarantined['allows_input'] is False
            # Exceed the previous exporter's first-byte timeout before resuming it.
            page.wait_for_timeout(3800)
            current = desk.owner()
            assert current['phase'] == 'draining' and current['allows_input'] is False, current
            assert current['terminal_count'] == owner['previous_terminal']
            assert current['lease_generation'] == owner['lease_generation']
            assert body.get_attribute('data-state') == 'disconnected'
            result['cancelled_while_paused'] = {key:current[key] for key in
                ('phase', 'allows_input', 'terminal_count', 'expected_terminal', 'lease_generation')}
    finally:
        if paused_exporter:
            os.kill(exporter, signal.SIGCONT)
    fenced = wait(lambda: status if (status := desk.owner())['phase'] == 'fenced' else None,
                  'the exporter terminal fences the cancelled handshake lease')
    assert fenced['lease_generation'] == owner['lease_generation']
    assert fenced['terminal_count'] == owner['expected_terminal']
    assert pending['sent_down'] == 0
    pending['downstream_limit'] = None
    wait(lambda: pending['closed'], 'the relay closes the cancelled browser socket')
    page.wait_for_timeout(350)
    assert body.get_attribute('data-state') == 'disconnected'
    report('cancel_pending_handshake_retires_its_real_lease', lease_generation=owner['lease_generation'],
           terminal_count=fenced['terminal_count'])

    page.keyboard.press('Enter')
    desk.ready()
    current = desk.window(APP)
    assert (current['id'], current['pid']) == (original['id'], original['pid'])
    assert note.read_text() == 'before'
    desk.click_window(APP, 100, 180)
    page.keyboard.press('End')
    page.keyboard.type(' after')
    wait(lambda: note.read_text() == 'before after', 'keyboard retry resumes editing the original Notes')
    assert desk.owner()['lease_generation'] > owner['lease_generation'] and not desk.errors, desk.errors
    report('keyboard_retry_resumes_the_original_window_with_a_new_lease')

    if paused_exporter:
        result['stage'] = 'automatic_timeout'
        cancel.click()
        wait(lambda: desk.owner()['phase'] == 'fenced', 'the working lease is retired before the timeout case')
        try:
            os.kill(exporter, signal.SIGSTOP)
            page.keyboard.press('Enter')
            active = wait(lambda: value if (value := desk.owner())['phase'] == 'active' else None,
                          'the browser waits for the paused exporter')
            expect(body).to_have_attribute('data-state', 'lost', timeout=12000)
            assert body.get_attribute('data-health-reason') == 'connect_timeout'
            timed_out = wait(lambda: value if (value := desk.owner())['phase'] == 'draining' else None,
                             'the timed-out attempt releases its input authority')
            assert timed_out['terminal_count'] == active['previous_terminal']
            assert timed_out['lease_generation'] == active['lease_generation'] and not timed_out['allows_input']
        finally:
            os.kill(exporter, signal.SIGCONT)
        fenced = wait(lambda: value if (value := desk.owner())['phase'] == 'fenced' else None,
                      'the exporter completes the timed-out attempt after resuming')
        assert fenced['terminal_count'] == active['expected_terminal']
        expect(reconnect).to_be_focused()
        page.keyboard.press('Enter')
        desk.ready()
        current = desk.window(APP)
        assert (current['id'], current['pid']) == (original['id'], original['pid'])
        desk.click_window(APP, 100, 180)
        page.keyboard.press('End')
        page.keyboard.type(' again')
        wait(lambda: note.read_text() == 'before after again', 'original Notes accepts input after browser timeout')
        assert not desk.errors, desk.errors
        report('browser_timeout_retires_input_and_reconnect_recovers_after_exporter_resume',
               lease_generation=active['lease_generation'], terminal_count=fenced['terminal_count'])


def crash_during_handshake(desk, browser, playwright, proxy, link, result):
    page = desk.page
    page.goto(link)
    desk.ready()
    browser.focus()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before browser crash')
    note = desk.run/'input.txt'
    wait(lambda: note.exists() and note.read_text() == 'before browser crash', 'the original Notes receives input')
    page.locator('#disconnect').click()
    wait(lambda: desk.owner()['phase'] == 'fenced', 'the working lease is retired')

    exporter = desk.session['remote_exporter']['pid']
    observed = len(proxy.connections)
    result['stage'] = 'browser_crash_before_exporter_banner'
    try:
        os.kill(exporter, signal.SIGSTOP)
        wait(lambda: Path(f'/proc/{exporter}/stat').read_text().rsplit(') ', 1)[1].startswith('T'),
             'the owned exporter is stopped')
        page.keyboard.press('Enter')
        pending = wait(lambda: next((item for item in proxy.connections[observed:] if item['websocket']), None),
                       'the new browser socket reaches the proxy')
        lease = wait(lambda: state if (state := desk.owner())['phase'] == 'active' else None,
                     'the Core acknowledges the handshake lease')
        expect(page.locator('body')).to_have_attribute('data-state', 'connecting')
        browser_process = browser.children[-1]
        command = Path(f'/proc/{browser_process.pid}/cmdline').read_bytes()
        assert b'--remote-debugging-port=0' in command and b'--no-sandbox' not in command
        control_calls = sum(item['channel'] == '/disconnect' for item in proxy.connections)
        browser_process.kill()
        browser_process.wait(timeout=5)
        assert browser_process.returncode == -signal.SIGKILL
        wait(lambda: pending['closed'], 'the relay observes the real browser TCP close')
        try:
            closed = wait(lambda: state if (state := desk.owner())['phase'] == 'draining' else None,
                          'the Core fences input before the exporter resumes', 2)
        finally:
            latest = desk.owner()
            result['after_socket_close'] = {key:latest[key] for key in
                ('phase', 'allows_input', 'terminal_count', 'expected_terminal', 'lease_generation')}
        assert not closed['allows_input'] and closed['terminal_count'] == lease['previous_terminal']
        assert closed['lease_generation'] == lease['lease_generation']
        assert sum(item['channel'] == '/disconnect' for item in proxy.connections) == control_calls
        result['checks'].append(dict(case='browser_crash_quarantines_pending_input_without_http_disconnect'))
    finally:
        os.kill(exporter, signal.SIGCONT)

    fenced = wait(lambda: state if (state := desk.owner())['phase'] == 'fenced' else None,
                  'the resumed exporter publishes the same lease terminal')
    assert fenced['lease_generation'] == lease['lease_generation']
    assert fenced['terminal_count'] == lease['expected_terminal']
    def current_transport():
        path = desk.run/'remote-transport.json'
        if path.exists():
            state = json.loads(path.read_text())
            if state['input']['remote_input']['lease_generation'] == lease['lease_generation']:
                return state

    transport = wait(current_transport, 'the transport report is written for the cancelled handshake')
    assert transport['reason'] == 'peer_closed' and transport['retire_acknowledged']
    result['transport_reason'] = transport['reason']
    result['checks'].append(dict(case='exporter_resume_retires_the_crashed_browser_lease', terminal=fenced['terminal_count']))

    fresh = desk.run/'reconnect-browser'
    fresh.mkdir(mode=0o700)
    new_browser = BrowserFixture(fresh, playwright, size=(520, 520))
    try:
        viewer = CLIPBOARD['Viewer'](new_browser.page, desk.run, desk.session, desk.control)
        viewer.page.goto(link)
        viewer.ready()
        new_browser.focus()
        current = viewer.window(APP)
        assert (current['id'], current['pid']) == (original['id'], original['pid'])
        viewer.click_window(APP, 100, 180)
        viewer.page.keyboard.press('End')
        viewer.page.keyboard.type(' and after')
        wait(lambda: note.read_text() == 'before browser crash and after', 'the new browser edits the original Notes')
        assert viewer.owner()['lease_generation'] > lease['lease_generation'] and not viewer.errors
    finally:
        new_browser.close()
    result['checks'].append(dict(case='new_browser_reconnects_to_the_original_notes_after_the_crash'))


def lose_active_connection(desk, browser, proxy, link, result):
    page = desk.page
    page.goto(link)
    desk.ready()
    browser.focus()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    note = desk.run/'input.txt'
    page.keyboard.type('before')
    wait(lambda: note.exists() and note.read_text() == 'before', 'the original editor receives input')

    def seat():
        metrics = desk.control.request('metrics')
        state = dict(modifiers=metrics['keyboard_modifiers'], keys=metrics['keyboard_pressed_count'],
                     buttons=metrics['pointer_buttons_pressed'], grab=metrics['pointer_grabbed'])
        result['last_seat'] = state
        return state

    def neutral():
        observed = seat()
        modifiers = observed['modifiers']
        return observed if (not any(observed[k] for k in ('keys', 'buttons', 'grab'))
                            and not any(modifiers[k] for k in ('caps_lock', 'num_lock', 'ctrl', 'alt', 'shift', 'logo'))
                            and not any(modifiers['serialized'].values())) else None

    page.keyboard.press('CapsLock')
    wait(lambda: seat()['modifiers']['caps_lock'], 'Caps Lock is active on the remote seat')
    page.keyboard.down('Control')
    page.mouse.down()
    held = wait(lambda: current if (current := seat())['keys'] == 1 and current['buttons'] == 1
                and current['modifiers']['ctrl'] and current['modifiers']['caps_lock'] else None,
                'the remote seat holds Control and the left button while Caps Lock is active')
    result['held_seat'] = held
    active = desk.owner()
    relay = proxy.latest()
    relay['blocked'] = {'up', 'down'}
    try:
        expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=10000)
        fenced = wait(lambda: current if (current := desk.owner())['phase'] == 'fenced' else None,
                      'the interrupted connection reaches its terminal')
        assert fenced['terminal_count'] == active['expected_terminal']
        cleaned = wait(neutral, 'the retired seat has no held input or lock state')
        assert note.read_text() == 'before'
        result['checks'].append(dict(case='transport_loss_clears_held_input_and_caps_lock',
                                     terminal_count=fenced['terminal_count'], seat=cleaned))
    finally:
        relay['blocked'] = set()

    page.keyboard.up('Control')
    page.mouse.up()
    expect(page.locator('#reconnect')).to_be_focused()
    page.keyboard.press('Enter')
    desk.ready()
    assert desk.owner()['lease_generation'] > active['lease_generation']
    restored = wait(lambda: window if (window := desk.window(APP))['active'] else None,
                    'the new lease restores the original window before clicking')
    assert (restored['id'], restored['pid']) == (original['id'], original['pid'])
    page.keyboard.press('Control+End')
    page.keyboard.type(' fresh')
    wait(lambda: note.read_text() == 'before fresh', 'the new lease types lowercase into the original editor')
    wait(neutral, 'the new lease releases its input normally')
    result['checks'].append(dict(case='keyboard_reconnect_restores_the_original_editor_with_lowercase_input'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument('--paused-exporter', action='store_true',
                       help='hold the exporter through cancellation before releasing its RFB banner')
    cases.add_argument('--browser-crash', action='store_true',
                       help='kill the owned Chromium before the exporter can send its banner')
    cases.add_argument('--active-loss', action='store_true',
                       help='interrupt an active browser with Caps Lock, Control and a pointer button held')
    args = parser.parse_args()
    if args.browser_crash and args.firefox:
        parser.error('--browser-crash requires the owned Chromium process')
    base = Path(tempfile.mkdtemp(prefix='remote-connect-cancel-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    product, manifest, launch = ROOT, None, CLIPBOARD['LAUNCH']
    if args.installed_bundle:
        product, manifest, launch = CLIPBOARD['LOCK']['HELPERS']['installed_launch'](*args.installed_bundle)
    sources = ('remote/index.html', 'remote/viewer.js', 'remote/gateway.py', 'scripts/verify-remote-connect-cancel.py')
    result = dict(passed=False, checks=[], sources={name: hashlib.sha256(
                      ((product if name.startswith('remote/') else ROOT)/name).read_bytes()).hexdigest()
                                                  for name in sources})
    if manifest:
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}
    try:
        with launch(run, home, None, remote=True, extra_args=('--profile', manifest['profile'] if manifest else 'release')) as (_, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as playwright:
            result['core'] = session['compositor_build']
            proxy = FaultProxy(session['remote']['port'], path='/websocket')
            browser = None
            try:
                browser = BrowserFixture(run, playwright, size=(520, 520), firefox=args.firefox)
                result['browser'] = browser.browser.version
                desk = CLIPBOARD['Viewer'](browser.page, run, session, control)
                link = proxy.url((run/'remote-url').read_text().strip())
                if args.browser_crash:
                    crash_during_handshake(desk, browser, playwright, proxy, link, result)
                elif args.active_loss:
                    lose_active_connection(desk, browser, proxy, link, result)
                else:
                    exercise(desk, browser, proxy, link, result, paused_exporter=args.paused_exporter)
            finally:
                if browser:
                    browser.close()
                proxy.close()
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
