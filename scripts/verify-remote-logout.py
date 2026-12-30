#!/usr/bin/env python3
"""Verify browser-scoped sign out with independent profiles on disposable desktops."""

import os
from pathlib import Path
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import Error, expect, sync_playwright

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
TOOLS = runpy.run_path(str(ROOT/'scripts/verify-viewer-tools.py'))
VIEWER = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))['Viewer']
APP = 'org.luma.Probe'


def open_link(page, run):
    try:
        page.goto((run/'remote-url').read_text().strip())
    except Error:
        raise RuntimeError('Could not open the private test link') from None
    page.wait_for_function('() => !location.hash')


def state(page, name):
    expect(page.locator('body')).to_have_attribute('data-state', name, timeout=15000)


def logout(page, *, fail_once=False):
    if page.locator('#more-tools #logout').count():
        page.locator('#more-options').click()
    TOOLS['fits'](page, '#logout')
    page.locator('#logout').click()
    expect(page.locator('#logout-cancel')).to_be_focused()
    confirm = page.locator('#logout-confirm')
    TOOLS['fits'](page, '#logout-confirm')
    if fail_once:
        page.route('**/logout', lambda route: route.fulfill(status=503), times=1)
        confirm.click()
        error = page.locator('#logout-error')
        expect(error).to_be_visible()
        assert error.inner_text().strip()
        assert page.request.get(page.evaluate('location.origin') + '/session').ok
        expect(confirm).to_be_focused()
        TOOLS['fits'](page, '#logout-confirm')
    else:
        page.keyboard.press('Tab')
        expect(confirm).to_be_focused()
    page.keyboard.press('Enter')
    expected = '已退出' if page.locator('html').get_attribute('lang') == 'zh-CN' else 'Signed out'
    expect(page.locator('#connection-detail')).to_contain_text(expected)


def signed_out(page, url, expected='password'):
    state(page, expected)
    assert page.request.get(url + '/session').status == 401
    expect(page.locator('#logout')).to_be_hidden()
    expect(page.locator('#desktop canvas, #desktop video, #shared-frame[src]')).to_have_count(0)
    assert page.locator('#desktop').evaluate('el => el.inert')


def exercise(browser, run, session, control, password):
    with (browser.new_context(locale='en-US', viewport=dict(width=1050, height=770)) as first,
          browser.new_context(locale='zh-CN', viewport=dict(width=1024, height=768), device_scale_factor=2) as second):
        owner = VIEWER(first.new_page(), run, session, control)
        peer = VIEWER(second.new_page(), run, session, control)
        page = owner.page
        url = owner.base
        login_url = session['remote']['password_url']
        page.goto(login_url)
        TOOLS['login'](page, password)
        owner.ready()
        original = owner.window(APP)
        notes = run/'input.txt'
        expected = ''

        def append(viewer, text):
            nonlocal expected
            viewer.ready()
            window = viewer.window(APP)
            assert (window['id'], window['pid']) == (original['id'], original['pid'])
            viewer.click_window(APP, 100, 180)
            viewer.page.keyboard.press('End')
            viewer.page.keyboard.type(text)
            expected += text
            wait(lambda: notes.exists() and notes.read_text() == expected, 'exact input to the same Notes window')

        append(owner, 'one')
        page.locator('#disconnect').click()
        state(page, 'disconnected')
        expect(page.locator('#reconnect')).to_be_focused()
        page.keyboard.press('Enter')
        append(owner, 'two')

        # Leave an authenticated page in history before a sibling signs out.
        history = first.new_page()
        history.goto(login_url)
        state(history, 'busy')
        history.goto('about:blank')
        open_link(peer.page, run)
        state(peer.page, 'busy')
        sibling = first.new_page()
        sibling.set_viewport_size(dict(width=390, height=844))
        sibling.goto(login_url)
        state(sibling, 'busy')
        sibling.locator('#logout').click()
        sibling.keyboard.press('Escape')
        expect(sibling.locator('#logout')).to_be_focused()
        owner.ready()
        count = len(owner.leases)
        retries = []

        def observe(request):
            if request.method == 'GET' and urlsplit(request.url).path == '/session':
                retries.append(request.method)

        page.on('request', observe)
        logout(sibling, fail_once=True)
        signed_out(sibling, url)
        signed_out(page, url)
        wait(lambda: owner.owner()['phase'] == 'fenced', 'retirement of signed-out owner')
        page.bring_to_front()
        page.keyboard.type('stale')
        # Let the first 500 ms reconnect deadline elapse in a visible tab.
        page.wait_for_timeout(850)
        page.remove_listener('request', observe)
        assert not retries
        signed_out(page, url)
        history.go_back(wait_until='commit')
        signed_out(history, url)
        page.reload()
        signed_out(page, url)
        assert len(owner.leases) == count
        state(peer.page, 'available')
        peer.page.locator('#reconnect').click()
        append(peer, 'three')
        print('Disconnect, password logout, retry, sibling retirement, history and reload passed', flush=True)

        # Explicitly opening the original private link is still a valid login.
        document = page.evaluate('performance.timeOrigin')
        open_link(page, run)
        assert page.evaluate('performance.timeOrigin') == document
        page.locator('#request-watch').click()
        peer.page.locator('#allow-request').click()
        state(page, 'watching')
        page.wait_for_function("""() => {
            const frame = document.querySelector('#shared-frame');
            return !frame.hidden && frame.complete && frame.naturalWidth > 200;
        }""")
        sibling.reload()
        state(sibling, 'busy')
        page.set_viewport_size(dict(width=390, height=844))
        TOOLS['fits'](page, '#logout', '#request-control', '#stop-watching')
        active = peer.owner()['lease_generation']
        logout(sibling)
        signed_out(page, url)
        append(peer, 'four')
        assert peer.owner()['lease_generation'] == active
        assert not owner.errors and not peer.errors

        peer.page.set_viewport_size(dict(width=390, height=844))
        peer.page.wait_for_function("() => innerWidth === 390 && devicePixelRatio === 2")
        state(peer.page, 'connected')
        logout(peer.page)
        signed_out(peer.page, url)
        TOOLS['fits'](peer.page, '#access-password')
        peer.page.set_viewport_size(dict(width=1024, height=768))
        TOOLS['login'](peer.page, password)
        append(peer, 'five')
        assert notes.read_text() == expected and not peer.errors
        print('Private link, preview retirement, independent owner and new password login passed', flush=True)


def main():
    with (tempfile.TemporaryDirectory(dir=ROOT/'.local', prefix='logout-') as tmp,
          sync_playwright() as driver, driver.chromium.launch(
              executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'), chromium_sandbox=True,
              ignore_default_args=['--disable-back-forward-cache']) as browser):
        print('Chromium', browser.version, flush=True)
        base = Path(tmp)
        home, run, path = base/'home', base/'session', base/'verifier.json'
        home.mkdir(mode=0o700)
        password = TOOLS['rotate'](path)
        options = ['--profile', 'debug', '--direct-desktop', '--remote-password-file', str(path)]
        with (TOOLS['SESSION']['launch'](run, home, None, extra_args=options) as (_, session),
              ControlClient(session['runtime']) as control):
            exercise(browser, run, session, control, password)

        run, home = base/'link-only', base/'link-home'
        home.mkdir(mode=0o700)
        with TOOLS['SESSION']['launch'](run, home, None, remote=True, demo=False,
                                       extra_args=['--profile', 'debug', '--headless']) as (_, session):
            context = browser.new_context(locale='zh-CN')
            page = context.new_page()
            open_link(page, run)
            state(page, 'connected')
            page.locator('#disconnect').click()
            state(page, 'disconnected')
            TOOLS['fits'](page, '#logout', '#reconnect')
            logout(page)
            url = session['remote']['url'].rstrip('/')
            signed_out(page, url, 'signed-out')
            page.reload()
            signed_out(page, url, 'unauthorized')
            fresh = context.new_page()
            open_link(fresh, run)
            state(fresh, 'connected')
            context.close()
            print('Link-only viewer logout, refresh and user-initiated login passed', flush=True)


if __name__ == '__main__':
    main()
