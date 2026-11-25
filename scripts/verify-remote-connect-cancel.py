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


def exercise(desk, browser, proxy, link, result):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='remote-connect-cancel-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    sources = ('remote/index.html', 'remote/viewer.js', 'remote/gateway.py', 'scripts/verify-remote-connect-cancel.py')
    result = dict(passed=False, checks=[], sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
                                                  for name in sources})
    try:
        with CLIPBOARD['LAUNCH'](run, home, None, remote=True, extra_args=('--profile', 'release')) as (_, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as playwright:
            result['core'] = session['compositor_build']
            proxy = FaultProxy(session['remote']['port'], path='/websocket')
            browser = None
            try:
                browser = BrowserFixture(run, playwright, size=(520, 520), firefox=args.firefox)
                result['browser'] = browser.browser.version
                desk = CLIPBOARD['Viewer'](browser.page, run, session, control)
                exercise(desk, browser, proxy, proxy.url((run/'remote-url').read_text().strip()), result)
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
