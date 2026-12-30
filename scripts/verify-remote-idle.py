#!/usr/bin/env python3
"""Verify inactivity, lease retirement and manual recovery on an isolated desktop."""
import json
import os
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import Error, expect, sync_playwright

from control_client import ControlClient
from validation import wait


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
APP = 'org.luma.Probe'


def open_viewer(page, run):
    try:
        page.goto((run/'remote-url').read_text().strip())
    except Error:
        raise RuntimeError('Unable to load the private viewer') from None


def check_landscape(desk):
    page = desk.page
    page.set_viewport_size(dict(width=390, height=320))
    page.locator('#reconnect').click()
    desk.ready()

    def open_tool(selector):
        if page.locator('#more-tools ' + selector).count():
            page.locator('#more-options').click()
        page.locator(selector).click(timeout=3000)
        expect(page.locator('dialog[open] #idle-continue')).to_be_visible(timeout=7000)

    def reachable(button):
        button.scroll_into_view_if_needed(timeout=1500)
        assert button.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
        }"""), 'modal control obscured by idle warning'

    open_tool('#shortcut-open')
    last = page.locator('#shortcut-panel [data-shortcut]').last
    reachable(last)
    reachable(page.locator('#idle-continue'))
    last.click(timeout=1500)
    expect(page.locator('#shortcut-panel')).to_be_hidden()
    expect(page.locator('#idle-continue')).to_be_hidden(timeout=2000)

    open_tool('#shortcut-open')
    page.locator('#shortcut-keys').check(timeout=1500)
    page.locator('#shortcut-letters summary').click(timeout=1500)
    digit = page.locator('#shortcut-letters [data-key="9"]')
    reachable(digit)
    reachable(page.locator('#idle-continue'))
    digit.click(timeout=1500)
    wait(lambda: (desk.run/'input.txt').read_text() == 'beforeafter9', 'last keypad digit received once')
    expect(page.locator('#idle-continue')).to_be_hidden(timeout=2000)

    open_tool('#logout')
    reachable(page.locator('#logout-confirm'))
    reachable(page.locator('#logout-cancel'))
    page.locator('#logout-cancel').click(timeout=1500)
    expect(page.locator('#logout-panel')).to_be_hidden()
    open_tool('#logout')
    reachable(page.locator('#idle-continue'))
    page.locator('#logout-confirm').click(timeout=1500)
    expect(page.locator('body')).to_have_attribute('data-state', 'signed-out')
    assert page.request.get(desk.base+'/session').status == 401
    assert not desk.errors
    print('390x320 shortcut, logout cancellation and confirmation passed', flush=True)


def check(desk, browser, scale):
    page = desk.page
    body = page.locator('body')
    button = page.locator('#idle-continue')
    reconnect = page.locator('#reconnect')
    open_viewer(page, desk.run)
    desk.ready()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before')
    note = desk.run/'input.txt'
    wait(lambda: note.is_file() and note.read_text() == 'before', 'typed once in the original editor')
    expect(button).to_be_visible(timeout=8000)
    expect(button).to_have_text('继续使用' if scale == 1 else 'Stay connected')
    expect(button).to_be_in_viewport(ratio=1)
    button.focus()
    page.keyboard.press('Enter')
    expect(button).to_be_hidden(timeout=2000)
    expect(page.locator('#desktop canvas')).to_be_focused()
    assert note.read_text() == 'before'
    print(f'{scale}x warning and keyboard continuation passed', flush=True)

    peer = browser.new_page()
    open_viewer(peer, desk.run)
    peer.locator('#request-watch').click(timeout=5000)
    page.locator('#allow-request').click(timeout=5000)
    expect(peer.locator('#shared-frame')).to_be_visible(timeout=5000)
    desk.click_window(APP, 100, 180)
    page.keyboard.down('Control')
    page.mouse.down()
    def seat():
        metrics = desk.control.request('metrics')
        return metrics['keyboard_modifiers']['ctrl'], metrics['pointer_buttons_pressed']
    wait(lambda: seat() == (True, 1), 'remote modifier and mouse button held')
    active = desk.owner()
    expect(button).to_be_visible(timeout=8000)
    expect(body).to_have_attribute('data-health-reason', 'idle_timeout', timeout=6000)
    expect(body).to_have_attribute('data-state', 'disconnected')
    expect(page.locator('#connection-detail')).to_contain_text(
        '桌面应用仍在运行' if scale == 1 else 'Your desktop apps are still running')
    expect(peer.locator('#shared-frame')).to_be_hidden()
    expect(peer.locator('body')).to_have_attribute('data-state', 'available')
    page.keyboard.up('Control')
    page.mouse.up()
    page.wait_for_timeout(1200)
    fenced = desk.owner()
    assert fenced['phase'] == 'fenced' and fenced['terminal_count'] == active['expected_terminal']
    assert not fenced['allows_input'] and seat() == (False, 0) and len(desk.leases) == 1
    assert json.loads((desk.run/'remote-transport.json').read_text())['reason'] == 'idle_timeout'
    peer.close()
    expect(reconnect).to_be_visible()
    reconnect.click()
    desk.ready()
    current = desk.window(APP)
    assert len(desk.leases) == 2 and desk.leases[0] != desk.leases[1]
    assert (current['id'], current['pid']) == (original['id'], original['pid'])
    desk.click_window(APP, 100, 180)
    page.keyboard.press('End')
    page.keyboard.type('after')
    wait(lambda: note.read_text() == 'beforeafter', 'original editor receives new input once')
    print(f'{scale}x sharing, input retirement and manual reconnect passed', flush=True)

    # A short loss preserves the previous deadline through a real upgrade.
    def drop():
        response = page.request.post(desk.base+'/disconnect', data=dict(lease=desk.leases[-1]),
                                     headers={'Origin': desk.base})
        assert response.status == 202

    def remaining():
        response = page.request.post(desk.base+'/idle', data=dict(lease=desk.leases[-1]),
                                     headers={'Origin': desk.base})
        assert response.ok
        return response.json()['remaining_ms']

    page.wait_for_timeout(1500)
    before = remaining()
    drop()
    wait(lambda: desk.owner()['lease_generation'] > active['lease_generation'] + 1, 'new lease after interruption')
    desk.ready()
    assert len(desk.leases) == 3 and remaining() < before
    print(f'{scale}x short recovery kept original deadline', flush=True)

    # Drop the live socket while the browser cannot contact the gateway.
    # The deadline must survive the gap even if the server retired early.
    page.context.set_offline(True)
    drop()
    expect(body).to_have_attribute('data-state', 'retrying')
    page.wait_for_timeout(8200)
    page.context.set_offline(False)
    expect(body).to_have_attribute('data-health-reason', 'idle_timeout', timeout=10000)
    expect(reconnect).to_be_enabled()
    assert len(desk.leases) == 3 and desk.owner()['phase'] == 'fenced'
    assert not desk.errors
    print(f'{scale}x expired offline recovery stopped', flush=True)
    check_landscape(desk)


def main():
    root = ROOT/'.local/verification'
    root.mkdir(exist_ok=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ.get('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                         chromium_sandbox=True, args=['--disable-gpu', '--disable-background-networking'])
        print('Chromium', browser.version, flush=True)
        try:
            for width, scale in ((1100, 1), (390, 2)):
                base = Path(tempfile.mkdtemp(prefix='remote-idle-', dir=root))
                home, run = base/'home', base/'session'
                home.mkdir(mode=0o700)
                flags = ['--profile', 'debug', '--direct-desktop', '--remote-idle-timeout', '8',
                         '--remote-idle-warning', '4']
                with FIXTURE['LAUNCH'](run, home, None, extra_args=flags) as (_, session), \
                        ControlClient(session['runtime']) as control:
                    assert session['remote']['idle'] == dict(timeout=8, warning=4)
                    page = browser.new_page(locale='zh-CN' if scale == 1 else 'en-US',
                                            viewport=dict(width=width, height=840), device_scale_factor=scale)
                    try:
                        check(FIXTURE['Viewer'](page, run, session, control), browser, scale)
                    finally:
                        page.close()
        finally:
            browser.close()


if __name__ == '__main__':
    main()
