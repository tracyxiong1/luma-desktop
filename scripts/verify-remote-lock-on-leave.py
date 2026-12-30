#!/usr/bin/env python3
"""Verify controller departure with real Chromium viewers, Notes and a test-only Wayland locker."""
import argparse
import json
import os
from pathlib import Path
import runpy
import shlex
import tempfile

from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright

from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput


ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
PAST_GRACE_MS = 6000  # Longer than ordinary retirement, shorter than an approved handoff.


def state(page, name):
    expect(page.locator('body')).to_have_attribute('data-state', name, timeout=15000)


def viewer(browser, run, width, scale, locale):
    page = browser.new_page(viewport=dict(width=width, height=844), device_scale_factor=scale, locale=locale)
    page.set_default_timeout(15000)
    try:
        page.goto((run/'remote-url').read_text().strip())
    except PlaywrightError:
        raise RuntimeError('Could not open the private test viewer') from None
    expect(page.locator('html')).to_have_attribute('lang', locale)
    return page


def reject_old_lease(page, lease):
    assert page.evaluate("""async lease => {
        const response = await fetch('/output', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({lease, sequence: 100, width: 1024, height: 768, scale: 1})});
        return response.status === 409 && (await response.json()).error === 'stale_connection';
    }""", lease), 'the retired writer must have lost control'


def exercise(browser, run, live, control, commands, enabled, check):
    def seat():
        return control.request('remote_input_status')['remote_input']

    def fenced():
        wait(lambda: seat()['phase'] == 'fenced', 'retired controller')

    def unlocked():
        metrics = control.request('metrics')
        assert metrics['session_lock'] == 'unlocked' and metrics['session_lock_generation'] == generation
        assert not (commands/'locked').exists()

    first = viewer(browser, run, 1280, 1, 'en')
    state(first, 'connected')
    generation = control.request('metrics')['session_lock_generation']
    assert seat()['phase'] == 'active'
    if not enabled:
        first.locator('#disconnect').click()
        state(first, 'disconnected')
        fenced()
        first.wait_for_timeout(PAST_GRACE_MS)
        unlocked()
        check('A configured locker alone does not enable locking on departure')
        return

    desk = SESSION.Desktop(run, live, control, ViewerInput(first))
    note = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    wait(lambda: NOTES['diagnostic'](run, note)[1].get('focused'), 'Notes editor focus')

    def type_in_note(page, suffix, expected):
        page.locator('#desktop canvas').focus()
        page.keyboard.type(suffix, delay=35)
        NOTES['note_state'](run, note, expected, dirty=True)
        assert desk.window(NOTES['APP'])['id'] == note['id']

    type_in_note(first, 'a', 'a')
    before = seat()
    # Retire from the gateway while the page is offline. Closing a browser
    # WebSocket locally can leave its close handshake pending during the outage.
    base = live['remote']['url'].rstrip('/')
    first.context.set_offline(True)
    first.wait_for_function('!navigator.onLine')
    response = first.request.post(base + '/disconnect', data={'lease': before['browser_lease']},
                                  headers={'Origin': base})
    assert response.status == 202
    fenced()
    assert seat().get('lock_pending')
    state(first, 'retrying')
    first.wait_for_timeout(1000)
    unlocked()
    first.context.set_offline(False)
    state(first, 'connected')
    assert seat()['lease_generation'] > before['lease_generation']
    reject_old_lease(first, before['browser_lease'])
    first.wait_for_timeout(PAST_GRACE_MS)
    unlocked()
    type_in_note(first, 'b', 'ab')
    check('A short interruption recovers with a fresh lease and cancels the pending lock')

    guest = viewer(browser, run, 804, 2, 'zh-CN')
    state(guest, 'busy')
    guest.locator('#request-watch').click()
    first.locator('#allow-request').click()
    state(guest, 'watching')
    expect(guest.locator('#shared-frame')).to_be_visible()
    guest.keyboard.type('ignored')
    guest.locator('#stop-watching').click()
    state(guest, 'busy')
    assert guest.locator('#shared-frame').get_attribute('src') is None
    before = seat()
    first.set_viewport_size(dict(width=390, height=844))
    wait(lambda: control.state()['state']['outputs'][0]['width'] == 640, 'narrow viewer resize')
    state(first, 'connected')
    first.wait_for_timeout(PAST_GRACE_MS)
    unlocked()
    assert seat()['lease_generation'] == before['lease_generation']
    type_in_note(first, 'c', 'abc')
    check('Leaving a read-only preview and resizing to 390 px keep the controller active')

    guest.locator('#request-control').click()
    first.locator('#allow-request').click()
    state(guest, 'available')
    fenced()
    guest.wait_for_timeout(PAST_GRACE_MS)
    unlocked()
    guest.locator('#reconnect').click()
    state(guest, 'connected')
    state(first, 'watching')
    expect(first.locator('#shared-frame')).to_be_visible()
    assert control.state()['state']['outputs'][0]['scale'] == 2
    reject_old_lease(first, before['browser_lease'])
    first.keyboard.type('ignored')
    type_in_note(guest, 'd', 'abcd')
    guest.locator('#return-control').click()
    state(first, 'available')
    first.locator('#reconnect').click()
    state(first, 'connected')
    state(guest, 'busy')
    unlocked()
    type_in_note(first, 'e', 'abcde')
    check('An approved 1× to 2× handoff outlasts ordinary grace and returns without locking')

    old = seat()['browser_lease']
    first.locator('#disconnect').click()
    state(first, 'disconnected')
    fenced()
    assert seat().get('lock_pending')
    # Wait out the pump's final cleanup so busy cannot mean the old socket.
    guest.wait_for_function("""async old => {
        const path = '/session?' + new URLSearchParams({previous_lease: old});
        const headers = {'X-Luma-Viewer': crypto.randomUUID().replaceAll('-', '')};
        const session = await (await fetch(path, {headers})).json();
        return session.previous_connection === false && session.remote_input.lock_pending && session.busy;
    }""", arg=old, timeout=4000)
    guest.close()
    wait(lambda: (commands/'locked').exists() and control.request('metrics')['session_lock'] == 'locked',
         'automatic lock after the controller disconnects', timeout=10)
    assert not control.request('metrics')['presented_windows']
    (commands/'draw').touch()
    first.locator('#reconnect').click()
    state(first, 'connected')
    reject_old_lease(first, old)
    wait(lambda: (commands/'keyboard').exists(), 'locker receives keyboard focus')
    first.wait_for_function("""color => {
        const canvas = document.querySelector('#desktop canvas');
        const pixel = canvas.getContext('2d').getImageData(100, 100, 1, 1).data;
        return color.every((channel, i) => Math.abs(pixel[i] - channel) <= 3);
    }""", arg=LOCK['LOCK_COLOR'])
    first.locator('#desktop canvas').focus()
    first.keyboard.press('z')
    first.keyboard.press('Enter')
    wait(lambda: (commands/'rejected').exists(), 'fixture rejects unrelated keys')
    assert control.request('metrics')['session_lock'] == 'locked'
    first.keyboard.press('a')
    first.keyboard.press('Enter')
    wait(lambda: (commands/'unlocked').exists() and control.request('metrics')['session_lock'] == 'unlocked',
         'test locker unlock')
    type_in_note(first, 'f', 'abcdef')
    check('Reconnect shows the locker and only a fixture unlock resumes the original unsaved note')

    def held():
        metrics = control.request('metrics')
        return metrics['keyboard_modifiers']['ctrl'], metrics['pointer_buttons_pressed']

    (commands/'locked').unlink()
    first.mouse.move(200, 350)
    first.keyboard.down('Control')
    first.mouse.down()
    wait(lambda: held() == (True, 1), 'control key and pointer button held')
    first.close()
    fenced()
    assert held() == (False, 0)
    wait(lambda: (commands/'locked').exists() and control.request('metrics')['session_lock'] == 'locked',
         'lock again after closing the tab', timeout=10)
    assert control.request('metrics')['session_lock_generation'] == generation + 2
    check('Closing the controller tab releases held input and locks the session again')


def main():
    if not __debug__:
        raise RuntimeError('Verification requires Python assertions')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    root = ROOT/'.local/verification'
    root.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='leave-', dir=root))
    print(base, flush=True)
    binary, _ = LOCK['build_fixture'](base)
    report = dict(passed=False, checks=[], builds=[])

    def check(label):
        print(label, flush=True)
        report['checks'].append(label)

    try:
        with sync_playwright() as driver:
            for enabled in (False, True):
                case = base/('on' if enabled else 'off')
                home, run, commands = case/'home', case/'run', case/'events'
                home.mkdir(mode=0o700, parents=True)
                commands.mkdir(mode=0o700)
                locker = case/'locker'
                locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
                locker.chmod(0o700)
                flags = ['--direct-desktop', '--profile', args.profile, '--session-locker', str(locker)]
                if enabled:
                    flags.append('--remote-lock-on-leave')
                with (SESSION.launch(run, home, None, demo=False, extra_args=flags,
                                     extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1', 'LUMA_REMOTE_LOCK_ON_LEAVE': '1'}) as (process, live),
                      ControlClient(live['runtime']) as control,
                      driver.chromium.launch(executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium')) as browser):
                    assert live['host_backend'] == 'headless' and live['remote_lock_on_leave'] is enabled
                    report['builds'].append(live['compositor_build'])
                    report['chromium'] = browser.version
                    exercise(browser, run, live, control, commands, enabled, check)
                assert process.returncode == 0
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
