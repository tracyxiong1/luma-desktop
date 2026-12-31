"""Exercise isolated browser, application and delegated workflows with end-state checks."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from control_client import ControlClient
from remote_measurement import wait_connected
from validation import wait
from validation_remote import ViewerInput


ROOT = Path(__file__).resolve().parents[1]
COLLAB = runpy.run_path(str(ROOT/'scripts/verify-codex-collaboration.py'))
SESSION, NOTES = COLLAB['SESSION'], COLLAB['NOTES']


@contextmanager
def attempt(rows, name):
    """Record the denominator before dispatch. Never retry an input on a timeout."""
    row = dict(name=name, passed=False)
    rows.append(row)
    started = time.monotonic()
    try:
        yield row
        row['passed'] = True
    finally:
        row['elapsed_ms'] = round(1000 * (time.monotonic() - started), 2)


def connect(page, run):
    page.goto((run/'remote-url').read_text().strip())
    wait_connected(page).focus()


def open_note(desk, run):
    window = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    wait(lambda: NOTES['diagnostic'](run, window)[1].get('focused'), 'Notes input focus')
    return window


def applications(page, run, desk, data):
    with attempt(data['tasks'], 'web'):
        fixture = runpy.run_path(str(ROOT/'scripts/verify-viewer-selection.py'))
        fixture['exercise_chrome'](desk, Path('/opt/google/chrome/chrome').resolve(strict=True))
    with attempt(data['tasks'], 'files'):
        name, payload = '桌面验证.txt', 'Luma 测试文件\n'.encode()
        folder = run/'remote-files'
        (folder/'Outbox'/name).write_bytes(payload)
        page.locator('#files-open').click()
        with page.expect_download() as saved:
            page.locator('#files-outbox').get_by_role('button', name=name, exact=True).click()
        assert saved.value.suggested_filename == name and saved.value.path().read_bytes() == payload
        page.locator('#files-input').set_input_files(dict(name=name, mimeType='text/plain', buffer=payload))
        page.locator('#files-upload').click()
        page.locator('#files-results button').click()
        expect(page.locator('#desktop canvas')).to_be_focused()
        assert (folder/'Inbox'/name).read_bytes() == payload

        def selected():
            model = SESSION.read(run/'files-state.json')
            return (model.get('path', '').endswith('/Inbox') and len(model.get('selected_rows', [])) == 1
                    and model['ui'].get('nativeFocused')
                    and model['rows'][model['selected_rows'][0]]['name'] == name)
        wait(selected, 'Files selects the uploaded file')
    with attempt(data['tasks'], 'switch'):
        window = open_note(desk, run)
        page.keyboard.press('a')
        NOTES['note_state'](run, window, 'a', dirty=True)
        page.keyboard.press('Meta+Tab')
        wait(selected, 'switch to the same selection in Files')
        page.keyboard.press('Meta+Tab')
        wait(lambda: NOTES['diagnostic'](run, window)[1].get('focused'), 'return to Notes')
        page.keyboard.press('b')
        NOTES['note_state'](run, window, 'ab', dirty=True)


def editing(browser, page, run, control, desk, data, mark):
    with attempt(data['tasks'], 'edit'):
        window = open_note(desk, run)
        for name, key, text in (('letter', 'a', 'a'), ('shift', 'Shift+KeyB', 'aB'),
                                ('newline', 'Enter', 'aB\n'), ('digit', '1', 'aB\n1'),
                                ('delete', 'Backspace', 'aB\n'), ('letter', 'x', 'aB\nx')):
            with attempt(data['inputs'], name):
                page.keyboard.press(key)
                NOTES['note_state'](run, window, text, dirty=True)
    with attempt(data['tasks'], 'clipboard'):
        page.keyboard.press('Control+a')
        page.keyboard.press('Control+c')
        page.keyboard.press('Control+End')
        page.keyboard.press('Control+v')
        NOTES['note_state'](run, window, text * 2, dirty=True)
    with attempt(data['tasks'], 'resume'):
        seat = control.request('remote_input_status')['remote_input']
        page.close()
        mark('viewer_closed')
        wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
             'old viewer has released the desktop')
        page = new_view(browser)
        connect(page, run)
        mark('viewer_reconnected')
        current = control.request('remote_input_status')['remote_input']
        assert current['lease_generation'] > seat['lease_generation'] and current['allows_input']
        assert desk.window(NOTES['APP'])['id'] == window['id']
        NOTES['note_state'](run, window, text * 2, dirty=True)
        with attempt(data['inputs'], 'resume'):
            page.keyboard.press('z')
            NOTES['note_state'](run, window, text * 2 + 'z', dirty=True)
        mark('resume_confirmed')


def reclaim(page, control, data):
    """Upper bound from trusted DOM click to observation of a newly fenced Core seat."""
    seat = control.request('remote_input_status')['remote_input']
    assert seat['phase'] == 'active' and seat['allows_input']
    button = page.locator('#reclaim-control')
    expect(button).to_be_visible()
    button.evaluate("""b => b.addEventListener('click', event => {
        if (event.isTrusted) window.reclaimClick = performance.now();
    }, {capture:true, once:true})""")
    button.click()
    deadline = time.monotonic() + 15
    while True:
        current = control.request('remote_input_status')['remote_input']
        if current['phase'] == 'fenced' and not current['allows_input']:
            assert current['terminal_count'] > seat['terminal_count']
            break
        if time.monotonic() >= deadline:
            raise AssertionError('Core did not revoke delegated input')
        time.sleep(.005)
    data['reclaim_ms'] = page.evaluate('performance.now() - window.reclaimClick')
    expect(page.locator('body')).to_have_attribute('data-state', 'available', timeout=18000)


def delegated(page, run, control, desk, data, mark):
    window = open_note(desk, run)
    page.keyboard.type('owner', delay=25)
    NOTES['note_state'](run, window, 'owner', dirty=True)
    with COLLAB['client'](run, run.parent) as send:
        with attempt(data['tasks'], 'handoff'):
            wait(lambda: 'request' in send('status').get('actions', []), 'client ready')
            request = send('request')
            expect(page.locator('#owner-message')).to_contain_text(request['number'])
            page.locator('#allow-request').click()
            mark('handoff_approved')
            wait(lambda: 'connect' in send('status').get('actions', []), 'client can join')
            assert send('connect')['state'] == 'connected'
            assert send('status')['input']
            mark('delegated')
            expect(page.locator('#shared-frame')).to_be_visible(timeout=15000)
        with attempt(data['tasks'], 'agent_edit'):
            view = send('inspect')
            assert view['window']['id'] == window['id']
            target = view['target']
            assert send('click', target=target, control='notes:noteEditor').get('sent')
            assert send('key', target=target, key='Control+End').get('sent')
            assert send('type', target=target, text=' 中文协作').get('sent')
            NOTES['note_state'](run, window, 'owner 中文协作', dirty=True)
        with attempt(data['tasks'], 'agent_replace'):
            target = send('inspect')['target']
            assert send('key', target=target, key='Control+a').get('sent')
            assert send('type', target=target, text='reviewed').get('sent')
            NOTES['note_state'](run, window, 'reviewed', dirty=True)
        with attempt(data['tasks'], 'reclaim'):
            reclaim(page, control, data)
            mark('reclaim_available')
            assert send('key', target=target, key='x').get('error') == 'no_control'
            page.locator('#reconnect').click()
            wait_connected(page, timeout=18000).focus()
            page.keyboard.press('Control+End')
            page.keyboard.press('z')
            NOTES['note_state'](run, window, 'reviewedz', dirty=True)
            mark('owner_input_confirmed')
        assert send('exit')['state'] == 'closed'


def new_view(browser):
    return browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', required=True, choices=('reliability', 'apps', 'agent'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('verification requires assertions')
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=parent, prefix='workflows-'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    data = dict(workflow=args.scenario, passed=False, events={}, tasks=[], inputs=[])
    try:
        with sync_playwright() as driver, driver.chromium.launch(
                executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                chromium_sandbox=True, args=['--disable-gpu', '--force-device-scale-factor=2']) as browser:
            data['browser_version'] = browser.version
            page = new_view(browser)
            start = time.monotonic_ns()

            def mark(event):
                data['events'][event] = round((time.monotonic_ns() - start) / 1e6, 2)

            mark('session_start')
            flags = ['--direct-desktop', '--profile', 'release']
            if args.scenario == 'apps':
                flags.append('--with-remote-files')
            elif args.scenario == 'agent':
                flags.append('--with-ime')
            with SESSION.launch(run, home, None, demo=False,
                                extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'},
                                extra_args=flags) as (proc, live):
                mark('shell_ready')
                data['core'] = live['compositor_build']['sha256']
                with ControlClient(live['runtime']) as control:
                    with attempt(data['tasks'], 'first_use'):
                        connect(page, run)
                        mark('viewer_connected')
                        page.keyboard.press('Meta+F6')
                        wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock',
                             'first keyboard input reaches the desktop')
                        mark('first_interaction_confirmed')
                        page.keyboard.press('Escape')
                    desk = SESSION.Desktop(run, live, control, ViewerInput(page))
                    if args.scenario == 'agent':
                        delegated(page, run, control, desk, data, mark)
                    elif args.scenario == 'apps':
                        applications(page, run, desk, data)
                    else:
                        editing(browser, page, run, control, desk, data, mark)
            assert proc.returncode == 0
        data['passed'] = True
    finally:
        if (run/'session.json').is_file():
            final = SESSION.read(run/'session.json')
            # Unknown termination is not evidence of a crash-free run.
            if final.get('session_status') in ('failed', 'stopped') and final.get('session_finished_ns'):
                data['events']['session_end'] = round((final['session_finished_ns'] - start) / 1e6, 2)
                data['crash_free'] = (final['session_status'] == 'stopped' and final['session_failure'] is None
                                      and final['shell_restarts'] == final['remote_restarts'] == 0)
        (base/'result.json').write_text(json.dumps(data, indent=2, allow_nan=False)+'\n')


if __name__ == '__main__':
    main()
