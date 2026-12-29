#!/usr/bin/env python3
"""Exercise real browser history for an authenticated remote desktop."""

import argparse
from contextlib import contextmanager, suppress
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import time

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from releasectl import Releases
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
APP = 'org.luma.Probe'
LIFECYCLE = """() => {
    window.historyProbe = { id: crypto.randomUUID(), events: [] };
    for (const name of ['pageshow', 'pagehide']) {
        addEventListener(name, event => historyProbe.events.push([name, event.persisted, event.isTrusted]), true);
    }
}"""


@contextmanager
def away_page():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'<!doctype html><title>History test destination</title>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f'http://localhost:{server.server_port}/'
        finally:
            server.shutdown()
            worker.join()


def fenced(desk):
    def ready():
        if desk.owner()['phase'] != 'fenced':
            return False
        return not desk.page.request.get(desk.base+'/session').json()['busy']

    wait(ready, 'the old connection is fenced and the gateway admits another owner')


def stale_clipboard(desk, old_lease):
    reply = desk.page.request.post(desk.base+'/clipboard', headers={'Origin': desk.base}, data={
        'lease': old_lease, 'sequence': 1, 'operation': 'send', 'text': 'stale history write',
    })
    assert reply.status == 409 and reply.json() == {'error': 'stale_connection'}
    assert reply.headers['cache-control'] == 'no-store'


def observe_retirement_timeout(desk, previous, started, record):
    page = desk.page
    retry = page.locator('#reconnect:enabled')
    retry.wait_for(timeout=10000)
    status = page.request.get(desk.base+'/session', params={'previous_lease': previous['browser_lease']}).json()
    assert status['busy'] and status['previous_connection'] and not status['input_ready'], status['input_state']
    stale_clipboard(desk, previous['browser_lease'])
    owner = desk.owner()
    assert owner['phase'] == 'draining' and owner['lease_generation'] == previous['lease_generation']
    assert owner['terminal_count'] == previous['terminal_count'] and not owner['allows_input']
    assert desk.leases[-1] == previous['browser_lease']
    record.update(elapsed_ms=round((time.monotonic() - started) * 1000),
                  same_connection=status['previous_connection'], phase=owner['phase'],
                  state=page.locator('body').get_attribute('data-state'),
                  status=page.locator('#status').inner_text(),
                  status_writes=page.evaluate('window.reloadStatusWrites'),
                  input_paused=page.locator('#desktop').evaluate('element => element.inert'),
                  retry_focused=retry.evaluate('element => element === document.activeElement'),
                  cancel_disabled=page.locator('#disconnect').is_disabled())
    assert record['input_paused'] and record['retry_focused'] and record['cancel_disabled']
    assert (record['state'], record['status']) == ('draining', '旧连接尚未结束，操作仍已暂停。请稍后重新连接。'), record
    assert record['status_writes'].count('正在结束上一次连接，确认完成后才能继续操作…') == 1, record


def reload_previous_connection(desk, *, timeout_record=None):
    page = desk.page
    exporter = desk.session['remote_exporter']['pid']
    previous = desk.owner()
    assert previous['phase'] == 'active'
    if timeout_record is not None:
        page.add_init_script("""addEventListener('DOMContentLoaded', () => {
            const status = document.querySelector('#status');
            if (!status) return;
            window.reloadStatusWrites = [status.textContent];
            new MutationObserver(() => reloadStatusWrites.push(status.textContent)).observe(status, {childList: true});
        });""")
        page.locator('#disconnect').click()
        fenced(desk)
    os.kill(exporter, signal.SIGSTOP)
    try:
        if timeout_record is not None:
            # Hold the next handshake before the exporter sends its RFB banner.
            # That gateway handler retains the original connection until the banner arrives.
            page.locator('#reconnect').click()
            previous = wait(lambda: value if (value := desk.owner())['phase'] == 'active' else None,
                            'the pending handshake receives a real input lease')
            page.locator('body[data-state=connecting]').wait_for()
        started = time.monotonic()
        page.reload(wait_until='commit')
        page.locator('body[data-state=draining]').wait_for(timeout=8000)
        owner = wait(lambda: value if (value := desk.owner())['phase'] == 'draining' else None,
                     'reload fences input while the previous exporter connection is paused')
        assert owner['lease_generation'] == previous['lease_generation'] and not owner['allows_input']
        assert desk.leases[-1] == previous['browser_lease']
        assert page.locator('#desktop').evaluate('element => element.inert')
        if timeout_record is not None:
            observe_retirement_timeout(desk, previous, started, timeout_record)
    finally:
        os.kill(exporter, signal.SIGCONT)
    if timeout_record is not None:
        fenced(desk)
        page.keyboard.press('Enter')
    desk.ready()
    updated = desk.owner()
    assert updated['lease_generation'] > previous['lease_generation']
    assert desk.leases[-1] != previous['browser_lease']
    stale_clipboard(desk, previous['browser_lease'])
    if timeout_record is not None:
        timeout_record['new_generation'] = updated['lease_generation']
    return dict(previous_generation=previous['lease_generation'], waited_phase=owner['phase'],
                new_generation=updated['lease_generation'])


def reload_during_capture_pause(desk):
    # Stock x11vnc has no say in the input fence. Reload both the connected
    # page and its pending successor while the first banner is still delayed.
    page = desk.page
    exporter = desk.session['remote_exporter']['pid']
    previous = desk.owner()
    generations = [previous['lease_generation']]
    os.kill(exporter, signal.SIGSTOP)
    try:
        for _ in range(2):
            page.reload(wait_until='commit')
            page.locator('body[data-state=connecting]').wait_for(timeout=8000)
            current = wait(lambda: value if (value := desk.owner())['phase'] == 'active'
                           and value['lease_generation'] > generations[-1] else None,
                           'the compositor fences the old connection independently of capture')
            assert page.locator('#desktop').evaluate('element => element.inert')
            assert desk.leases[-1] == current['browser_lease'] != previous['browser_lease']
            stale_clipboard(desk, previous['browser_lease'])
            generations.append(current['lease_generation'])
            previous = current
    finally:
        os.kill(exporter, signal.SIGCONT)
    desk.ready()
    assert desk.owner()['lease_generation'] == generations[-1]
    return dict(generations=generations, input_paused_until_banner=True)


def background_reconnect(desk, browser, destination, *, toolbar_focus):
    page = desk.page
    previous = desk.leases[-1]
    other = page.context.new_page()

    def drive(*keys):
        subprocess.run(['xdotool', *keys], env=browser.env, check=True, timeout=5)

    def select(tab):
        tab.bring_to_front()
        browser.focus('Luma Desktop' if tab is page else 'History test destination')

    def browser_focus():
        return page.evaluate('''() => ({
            element: document.activeElement.id || document.activeElement.tagName,
            focused: document.hasFocus(), hidden: document.hidden,
        })''')

    def held_keys():
        return desk.control.request('metrics')['keyboard_pressed_count']

    try:
        other.goto(destination)
        other.set_content('<title>History test destination</title><input id="local" aria-label="Local input">')
        select(page)
        if toolbar_focus:
            page.locator('#fit').focus()
        else:
            desk.click_window(APP, 100, 180)
            assert browser_focus()['element'] == 'CANVAS'
            drive('keydown', 'Shift_L')
            wait(lambda: held_keys() == 1, 'the original remote canvas forwards the held modifier')
        select(other)
        other.locator('#local').focus()
        def in_background():
            state = browser_focus()
            return state['hidden'] and not state['focused']

        try:
            wait(in_background, 'remote viewer is actually in the background')
        except AssertionError as error:
            raise AssertionError(f'viewer never entered the background: {browser_focus()}') from error
        assert other.evaluate("document.hasFocus() && document.activeElement.id === 'local'")
        reply = page.request.post(desk.base+'/disconnect', data={'lease': previous}, headers={'Origin': desk.base})
        assert reply.status == 202
        page.locator('body[data-state=lost], body[data-state=disconnected]').wait_for(timeout=12000)
        fenced(desk)
        wait(lambda: held_keys() == 0, 'the old modifier is released before another lease')
        if not toolbar_focus:
            drive('keyup', 'Shift_L')
        drive('type', 'local')
        assert other.locator('#local').input_value() == 'local'
        background = browser_focus()
        assert in_background() and background['element'] == ('fit' if toolbar_focus else 'BODY'), background
        assert desk.leases[-1] == previous
        stale_clipboard(desk, previous)
        select(page)
        expected = 'fit' if toolbar_focus else 'reconnect'
        try:
            returned = wait(lambda: state if (state := browser_focus()) == dict(element=expected, focused=True, hidden=False)
                            else None, f'foreground viewer retains keyboard focus on {expected}', 4)
        except AssertionError as error:
            raise AssertionError(f'expected {expected} on return, found {browser_focus()}') from error
        assert desk.leases[-1] == previous
        if toolbar_focus:
            page.locator('#reconnect').click()
        else:
            drive('key', 'Return')
        desk.ready()
        assert desk.leases[-1] != previous and held_keys() == 0
        stale_clipboard(desk, previous)
        return dict(background=background, foreground=returned, local_input=other.locator('#local').input_value())
    finally:
        if not toolbar_focus:
            drive('keyup', 'Shift_L')
        other.close()


def resume_visible_viewer(desk):
    # A newly foregrounded tab refreshes the presentation before accepting
    # input. Do not start typing into an inert canvas mid-refresh.
    desk.page.bring_to_front()
    desk.page.wait_for_function("""() => !document.hidden && document.hasFocus() &&
        document.body.dataset.state === 'connected' && !document.querySelector('#desktop').inert""")
    desk.ready()


def retry_with_active_peer(desk, result):
    page = desk.page
    previous = desk.leases[-1]
    page.locator('#disconnect').click()
    fenced(desk)
    peer_page = page.context.new_page()
    try:
        peer = CLIPBOARD['Viewer'](peer_page, desk.run, desk.session, desk.control)
        peer_page.goto(desk.base)
        peer.ready()
        peer_owner = peer.owner()
        assert peer_owner['phase'] == 'active' and peer_owner['browser_lease'] != previous
        page.bring_to_front()
        retry = page.locator('#reconnect')
        retry.focus()
        page.evaluate("""() => {
            const states = [document.body.dataset.state];
            const observer = new MutationObserver(() => states.push(document.body.dataset.state));
            observer.observe(document.body, {attributeFilter: ['data-state']});
            window.peerRetry = {states, observer};
        }""")
        started = time.monotonic()
        page.keyboard.press('Enter')
        page.locator('body[data-state=busy]').wait_for(timeout=12000)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        states = page.evaluate("""() => {
            peerRetry.observer.disconnect();
            return peerRetry.states;
        }""")
        owner = desk.owner()
        result.update(states=states, elapsed_ms=elapsed_ms,
                      peer_generation=peer_owner['lease_generation'], current_generation=owner['lease_generation'],
                      input_paused=page.locator('#desktop').evaluate('element => element.inert'))
        assert desk.leases[-1] == previous and owner['browser_lease'] == peer_owner['browser_lease']
        assert owner['phase'] == 'active' and result['input_paused']
        stale_clipboard(desk, previous)
        notes = desk.run/'input.txt'
        before = notes.read_text()
        resume_visible_viewer(peer)
        peer.click_window(APP, 100, 180)
        peer_page.keyboard.press('End')
        peer_page.keyboard.type(' active-peer')
        wait(lambda: notes.read_text() == before + ' active-peer',
             'the other tab can still edit the original Notes after the busy response')
        result['peer_input_verified'] = True
        assert 'draining' not in states, result

        page.bring_to_front()
        page.add_init_script("""addEventListener('DOMContentLoaded', () => {
            window.reloadStates = [document.body.dataset.state];
            new MutationObserver(() => reloadStates.push(document.body.dataset.state)).observe(document.body,
                {attributeFilter: ['data-state']});
        });""")
        started = time.monotonic()
        page.reload(wait_until='commit')
        page.locator('body[data-state=busy]').wait_for(timeout=12000)
        page.wait_for_function('() => window.reloadStates?.includes("busy")')
        reloaded = dict(states=page.evaluate('window.reloadStates'),
                        elapsed_ms=round((time.monotonic() - started) * 1000),
                        input_paused=page.locator('#desktop').evaluate('element => element.inert'))
        result['reload'] = reloaded
        assert desk.leases[-1] == previous and reloaded['input_paused']
        assert peer.owner()['browser_lease'] == peer_owner['browser_lease']
        stale_clipboard(desk, previous)
        resume_visible_viewer(peer)
        peer.click_window(APP, 100, 180)
        peer_page.keyboard.press('End')
        peer_page.keyboard.type(' after-reload')
        wait(lambda: notes.read_text() == before + ' active-peer after-reload',
             'the active peer still edits the original window after the other tab reloads')
        reloaded['peer_input_verified'] = True
        assert 'draining' not in reloaded['states'], reloaded

        peer_page.locator('#disconnect').click()
        fenced(peer)
        page.bring_to_front()
        assert retry.evaluate('element => element === document.activeElement')
        page.keyboard.press('Enter')
        desk.ready()
        assert desk.leases[-1] != previous and desk.owner()['lease_generation'] > peer_owner['lease_generation']
        result['new_generation'] = desk.owner()['lease_generation']
    finally:
        peer_page.close()


def history_case(desk, destination, label, expected_cache, reasons):
    page = desk.page
    old_lease = desk.leases[-1]
    if label == 'detached':
        page.locator('#disconnect').click()
        fenced(desk)
    if label == 'draft':
        desk.button.click()
        desk.field.fill('unsent history draft')
        assert desk.field.input_value() == 'unsent history draft'
    if label == 'peer':
        desk.click_window(APP, 100, 180)
        page.keyboard.down('Shift')
        page.mouse.down()

        def held_input():
            metrics = desk.control.request('metrics')
            return metrics['keyboard_pressed_count'], metrics['pointer_buttons_pressed']

        wait(lambda: held_input() == (1, 1), 'the actual compositor sees the held modifier and button')

    before = page.evaluate('historyProbe')
    reasons.clear()
    page.goto(destination)
    fenced(desk)
    peer = None
    if label == 'peer':
        assert held_input() == (0, 0)
        page.keyboard.up('Shift')
        page.mouse.up()
        peer_page = page.context.new_page()
        peer = CLIPBOARD['Viewer'](peer_page, desk.run, desk.session, desk.control)
        peer_page.goto(desk.base)
        peer.ready()
        page.bring_to_front()

    page.go_back(wait_until='commit', timeout=10000)
    page.wait_for_function("""() => window.historyProbe?.events.some(row => row[0] === 'pageshow')
        && ['connected', 'disconnected', 'busy'].includes(document.body.dataset.state)""", timeout=20000)
    after = page.evaluate('historyProbe')
    restored = before['id'] == after['id']
    state = page.locator('body').get_attribute('data-state')
    assert restored == expected_cache, (after['events'], reasons)
    assert after['events'][-1] == ['pageshow', restored, True]
    assert not desk.panel.is_visible() and not desk.field.input_value()
    focus_on_return = page.evaluate('''() => ({
        element: document.activeElement.id || document.activeElement.tagName,
        has_focus: document.hasFocus(),
    })''')
    if restored:
        assert after['events'][-2] == ['pagehide', True, True]
        assert state == 'disconnected' and desk.leases[-1] == old_lease
        assert page.locator('#desktop').evaluate('node => node.inert')
        assert page.locator('#desktop canvas, #desktop video').count() == 0
        assert page.locator('#reconnect').is_enabled()
        assert focus_on_return == {'element': 'reconnect', 'has_focus': True}, (label, focus_on_return)

    if peer:
        assert state == ('disconnected' if restored else 'busy')
        stale_clipboard(desk, old_lease)
        if restored:
            page.keyboard.press('Enter')
            page.locator('body[data-state=busy]').wait_for(timeout=15000)
            assert desk.leases[-1] == old_lease
        assert peer.owner()['browser_lease'] == peer.leases[-1]
        assert peer.owner()['phase'] == 'active'
        peer.page.bring_to_front()
        peer.page.locator('#disconnect').click()
        fenced(peer)
        peer.page.close()
        page.bring_to_front()
        if restored:
            assert page.evaluate("document.activeElement.id === 'reconnect'")
            page.keyboard.press('Enter')
        else:
            page.locator('#reconnect').click()
    elif restored:
        assert desk.owner()['phase'] == 'fenced'
        page.keyboard.press('Enter')
    else:
        assert state == 'connected'

    desk.ready()
    assert desk.leases[-1] != old_lease
    stale_clipboard(desk, old_lease)
    return dict(restored=restored, events=after['events'], state_on_return=state,
                focus_on_return=focus_on_return, cache_miss_reasons=reasons.copy(),
                peer_lease_checked=peer is not None)


def exercise(base, args, result):
    product = ROOT
    launcher = None
    profile = args.profile
    if args.bundle_store:
        releases = Releases(args.bundle_store.resolve(strict=True))
        product, manifest = releases.validate(args.bundle)
        result['commit'] = manifest['commit']
        profile = manifest['profile']
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', args.bundle, '--']
    result['product_sha256'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest()
                                for name in ('remote/gateway.py', 'remote/index.html', 'remote/viewer.js')}
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    build = ['--remote-exporter-build', str(args.remote_exporter_build)] if args.remote_exporter_build else []
    with away_page() as destination, CLIPBOARD['LAUNCH'](
            run, home, None, remote=True, extra_args=['--with-remote-clipboard', '--profile', profile, *build],
            session_root=product, launcher=launcher) as (_, session), \
            ControlClient(session['runtime']) as control, sync_playwright() as playwright:
        browser = BrowserFixture(run, playwright, firefox=args.firefox_executable is not None,
                                 firefox_executable=args.firefox_executable)
        try:
            page = browser.page
            result['browser_version'] = browser.browser.version
            page.add_init_script('(' + LIFECYCLE + ')()')
            reasons = []
            if not args.firefox_executable:
                cdp = page.context.new_cdp_session(page)
                cdp.send('Page.enable')
                cdp.on('Page.backForwardCacheNotUsed', lambda event: reasons.extend(
                    row['reason'] for row in event['notRestoredExplanations']))
            desk = CLIPBOARD['Viewer'](page, run, session, control)
            root_response = page.goto((run/'remote-url').read_text().strip())
            assert root_response.headers['cache-control'] == ('no-store' if args.legacy_no_store else 'private, no-cache')
            desk.ready()
            result['cache_control'] = {'entry': root_response.headers['cache-control']}
            for route in ('/session', '/viewer.js'):
                reply = page.request.get(desk.base + route)
                assert reply.ok and reply.headers['cache-control'] == 'no-store'
                result['cache_control'][route] = reply.headers['cache-control']
            browser.focus()
            window = desk.window(APP)
            expected = ''

            def type_at_end(suffix):
                active = desk.window(APP)
                assert (active['id'], active['pid']) == (window['id'], window['pid'])
                desk.click_window(APP, 100, 180)
                page.keyboard.press('End')
                page.keyboard.type(suffix)
                notes = run/'input.txt'
                wait(lambda: notes.exists() and notes.read_text() == expected + suffix,
                     'plain keys update the original Wayland Notes window')

            type_at_end('history')
            expected = 'history'
            stock_capture = '-viewonly' in session['remote_exporter']['argv']
            if stock_capture:
                result['cases']['reload-paused-capture'] = reload_during_capture_pause(desk)
            else:
                result['cases']['reload-previous-connection'] = reload_previous_connection(desk)
            type_at_end(' reload-owner')
            expected += ' reload-owner'
            if not stock_capture:
                result['cases']['reload-retirement-timeout'] = {}
                reload_previous_connection(desk, timeout_record=result['cases']['reload-retirement-timeout'])
                type_at_end(' reload-timeout')
                expected += ' reload-timeout'
            result['cases']['active-peer-retry'] = {}
            retry_with_active_peer(desk, result['cases']['active-peer-retry'])
            expected += ' active-peer after-reload'
            type_at_end(' peer-retry')
            expected += ' peer-retry'
            for label in ('draft', 'detached', 'peer'):
                evidence = history_case(desk, destination, label, args.expect == 'restored', reasons)
                suffix = ' ' + label
                type_at_end(suffix)
                expected += suffix
                result['cases'][label] = evidence
            if args.firefox_executable is None:
                for toolbar_focus in (False, True):
                    label = 'background-toolbar' if toolbar_focus else 'background-canvas'
                    result['cases'][label] = background_reconnect(desk, browser, destination, toolbar_focus=toolbar_focus)
                    suffix = ' ' + label
                    type_at_end(suffix)
                    expected += suffix
            assert not desk.errors, desk.errors
            core = Path('/proc', str(session['compositor_pid']), 'exe')
            result['running_core_sha256'] = hashlib.sha256(core.read_bytes()).hexdigest()
            assert result['running_core_sha256'] == session['compositor_build']['sha256']
            if args.bundle_store:
                assert core.resolve().is_relative_to(product)
        finally:
            browser.close()
    if args.bundle_store:
        assert releases.validate(args.bundle) == (product, manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle-store', type=Path)
    parser.add_argument('--bundle')
    parser.add_argument('--firefox-executable', type=Path)
    parser.add_argument('--remote-exporter-build', type=Path,
                        help='exercise the historical X11 input barrier and retirement timeout')
    parser.add_argument('--profile', choices=['debug', 'release'], default='debug')
    parser.add_argument('--expect', choices=['restored', 'reloaded'], required=True)
    parser.add_argument('--legacy-no-store', action='store_true', help='expect the previous root cache policy')
    args = parser.parse_args()
    if bool(args.bundle_store) != bool(args.bundle):
        parser.error('--bundle-store and --bundle are required together')
    base = Path(tempfile.mkdtemp(prefix='remote-history-', dir=ROOT/'.local'))
    print(base, flush=True)
    result = dict(cases={}, passed=False, verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    try:
        exercise(base, args, result)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
