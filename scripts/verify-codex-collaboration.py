#!/usr/bin/env python3
"""Drive the local JSON-lines client and a human viewer on an isolated locked desktop."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput


ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))


@contextmanager
def client(run, base):
    with (base/'client.log').open('w') as log:
        process = subprocess.Popen([ROOT/'luma', 'collaborate', run, '--stdio'], text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        try:
            def send(action, **values):
                process.stdin.write(json.dumps(dict(action=action, **values))+'\n')
                process.stdin.flush()
                assert select.select([process.stdout], [], [], 25)[0], action
                line = process.stdout.readline()
                assert line and all(k not in line for k in ('#token=', 'http://', 'browser_lease', 'control.token'))
                value = json.loads(line)
                return value
            yield send
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=5)
                raise
            finally:
                process.stdout.close()
        assert process.returncode == 0


def exercise(base, run, session, control, driver, send, commands, check, *, ime):
    with driver.chromium.launch(executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium')) as browser:
        human = browser.new_page(viewport=dict(width=804, height=944), device_scale_factor=2)
        human.goto((run/'remote-url').read_text().strip())
        body = human.locator('body')
        canvas = human.locator('#desktop canvas')
        expect(body).to_have_attribute('data-state', 'connected', timeout=16000)
        desk = SESSION.Desktop(run, session, control, ViewerInput(human))
        note = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
        expected = 'temporary'
        wait(lambda: NOTES['diagnostic'](run, note)[1].get('focused'), 'editor focus')
        human.keyboard.type(expected, delay=25)
        NOTES['note_state'](run, note, expected, dirty=True)
        one = subprocess.run([ROOT/'luma', 'collaborate', run], text=True, capture_output=True, timeout=5)
        assert one.returncode == 0 and json.loads(one.stdout) == dict(state='busy', locked=False, input=False)

        def available(action):
            return wait(lambda: s if action in (s := send('status')).get('actions', []) else None,
                        action+' available in the client', timeout=18)

        def ask(action):
            available(action)
            result = send(action)
            assert result.get('number'), result
            expect(human.locator('#owner-message')).to_contain_text(result['number'])
            human.locator('#allow-request').click()

        def connect():
            available('connect')
            reply = send('connect')
            assert reply.get('state') == 'connected', reply

        def human_returns():
            expect(body).to_have_attribute('data-state', 'available', timeout=18000)
            human.locator('#reconnect').click()
            expect(body).to_have_attribute('data-state', 'connected', timeout=18000)
            canvas.focus()

        def confirm_lock():
            wait(lambda: (commands/'locked').exists() and control.request('metrics')['session_lock'] == 'locked',
                 'compositor and test locker confirm')
            assert not control.request('metrics')['presented_windows']

        def unlock():
            (commands/'draw').touch()
            wait(lambda: (commands/'keyboard').exists(), 'the test locker takes keyboard focus')
            canvas.focus()
            human.keyboard.press('a')
            human.keyboard.press('Enter')
            wait(lambda: (commands/'unlocked').exists() and control.request('metrics')['session_lock'] == 'unlocked',
                 'fixture unlock')
            for flag in commands.iterdir():
                flag.unlink()

        def capture():
            result = send('capture')
            assert 'path' in result, result
            path = Path(result['path'])
            assert path.parent == run and path.stat().st_mode & 0o777 == 0o600
            assert path.read_bytes().startswith(b'\x89PNG')
            path.unlink()

        assert send('status')['state'] == 'busy'
        assert send('inspect')['error'] == 'no_control'
        assert send('capture')['error'] == 'no_frame'
        ask('watch')
        wait(lambda: send('status').get('frame'), 'approved read-only frame')
        capture()
        assert send('type', text='ignored')['error'] == 'no_control'
        check('Local status is passive, only a consenting host shares a private frame')
        canvas.focus()
        human.keyboard.press('Meta+l')
        confirm_lock()
        wait(lambda: send('status').get('state') == 'busy', 'locking stops the image stream')
        assert send('capture')['error'] == 'no_frame'
        unlock()
        available('watch')
        assert send('capture')['error'] == 'no_frame'
        check('Lock drops the frame and unlock requires fresh consent')
        ask('request')
        connect()
        available('return')
        expect(human.locator('#shared-frame')).to_be_visible(timeout=15000)
        focused = send('wait', until={'app': 'notes', 'focus': 'editor', 'control': 'notes:noteEditor'})
        assert focused['outcome'] == 'observed' and not focused['sent']
        assert focused['workspace'] in [w['id'] for w in focused['workspaces']]
        assert any(w['id'] == note['id'] and w['active'] for w in focused['windows'])
        assert focused.get('window', {}).get('id') == note['id'], focused
        assert 'notes:noteEditor' in focused['controls'] and 'dock:org.luma.Files.desktop' in focused['controls']
        target = focused['target']
        assert send('click', target=target, control='notes:noteEditor').get('sent')
        assert send('key', target=target, key='Control+End').get('sent')
        response = send('type', target=target, text=' 中文协作')
        if ime:
            assert response.get('sent'), response
            expected += ' 中文协作'
        else:
            assert response.get('error') == 'text_unavailable', response
            assert send('key', target=target, key='x').get('sent')
            expected += 'x'
        NOTES['note_state'](run, note, expected, dirty=True)
        capture()
        human.screenshot(path=base/'codex-watching.png', scale='css')
        if session['remote'].get('assistance'):
            request = send('needs_human', target=send('inspect')['target'], reason='decision', task='Review the test note')
            event = request['event']
            expect(human.locator('#assist-request')).to_be_visible(timeout=12000)
            expect(human.locator('#join-context')).to_contain_text('Review the test note')
            human.locator('#assist-request').click()
            human_returns()
            expect(human.locator('#finish-help')).to_be_visible(timeout=10000)
            human.keyboard.press('Control+f')
            assert send('capture')['error'] == 'human_in_control'
            assert send('inspect')['error'] == 'human_in_control'
            assert send('resume', event=event)['input'] is False
            human.locator('#finish-help').click()
            resumed = wait(lambda: r if (r := send('resume', event=event)).get('resumed') else None,
                           'return explicitly to the same task', timeout=18)
            assert resumed['input'] and resumed['target'] != target
            assert send('key', target=target, key='Enter')['error'] == 'inspect_again'
            found = send('wait', until={'app': 'notes', 'focus': 'find'})
            assert found['outcome'] == 'observed'
            assert send('key', target=found['target'], key='Escape', wait={'focus': 'editor'})['outcome'] == 'observed'
            available('return')
            expect(human.locator('#shared-frame')).to_be_visible(timeout=15000)
            check('The original host assists privately and explicitly returns a changed focus to the same task')
        assert send('return')['state'] in ('busy', 'available')
        human_returns()
        NOTES['note_state'](run, note, expected, dirty=True)
        check('Named controls, text input and voluntary return preserve the original window' if ime else
              'Unavailable text input is explicit and keyboard input survives voluntary return')
        human.keyboard.press('Control+f')
        ask('request')
        connect()
        available('return')
        assert send('key', target=target, key='x')['error'] == 'inspect_again'
        search = send('wait', until={'app': 'notes', 'focus': 'find'})
        assert search['outcome'] == 'observed'
        assert send('type', target=search['target'], text='wrong field')['error'] == 'focus_changed'
        edit = send('key', target=search['target'], key='Escape', wait={'focus': 'editor'})
        assert edit['outcome'] == 'observed' and edit['target'] != search['target']
        assert send('type', target=search['target'], text='stale')['error'] == 'inspect_again'
        check('A delegated search field cannot receive an implicit document edit')
        overview = send('key', target=edit['target'], key='Meta+F9', wait={'mode': 'overview'})
        assert overview['outcome'] == 'observed' and not overview['controls']
        assert overview['overview']['selected'] == note['id']
        assert send('click', target=edit['target'], control='notes:newNoteWindow')['error'] == 'inspect_again'
        assert send('click', target=overview['target'], control='notes:newNoteWindow')['error'] == 'unknown_control'
        restored = send('key', target=overview['target'], key='Enter',
                        wait={'mode': 'normal', 'window': overview['overview']['selected'], 'focus': 'editor'})
        assert restored['outcome'] == 'observed'
        assert send('wait', until={'mode': 'overview'}, timeout_ms=0)['outcome'] == 'timeout'
        NOTES['note_state'](run, note, expected, dirty=True)
        check('Overview hides underlying controls and invalidates their targets')
        if ime:
            button = SESSION.read(run/'shell-state.json')['top_panel']['search_button']
            panel = dict(x=button['x'] + button['width']/2, y=button['y'] + button['height']/2)
            for source, query in [(dict(control='launcher'), '中文 Luma test'), (panel, '顶栏 Search')]:
                launcher = send('click', target=send('inspect')['target'], **source,
                                wait={'app': 'launcher', 'focus': 'search'})
                assert launcher['outcome'] == 'observed' and launcher['mode'] == 'popup' and not launcher['controls']
                assert send('type', target=launcher['target'], text=query).get('sent')
                wait(lambda: SESSION.read(run/'shell-state.json').get('catalog_query') == query, 'launcher query')
                closed = send('key', target=send('inspect')['target'], key='Escape', wait={'control': 'launcher'})
                assert closed['outcome'] == 'observed'
                assert send('type', target=launcher['target'], text='stale')['error'] == 'inspect_again'
                NOTES['note_state'](run, note, expected, dirty=True)
            check('Dock and panel search accept direct text and Escape restores Dock controls')
        response = send('key', target=send('inspect')['target'], key='Meta+l')
        assert response.get('sent'), response
        confirm_lock()
        human_returns()
        assert send('key', target=target, key='x')['error'] == 'no_control'
        unlock()
        NOTES['note_state'](run, note, expected, dirty=True)
        check('Lock revokes a delegation and a previous target cannot write through a new lease')
        human.locator('#disconnect').click()
        connect()
        previous = send('inspect')
        assert previous['window']['id'] == note['id']
        assert SESSION.command(run, 'restart-remote').returncode == 0
        wait(lambda: (SESSION.read(run/'session.json').get('remote') or {}).get('pid') not in (None, session['remote']['pid']),
             'replacement gateway')
        result = send('type', target=previous['target'], text='never replay this input')
        assert result.get('error') == 'entry_changed' and not result['input'], result
        wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced', 'clean seat')
        connect()
        current = send('inspect')
        assert current['window']['id'] == note['id']
        assert current['target'] != previous['target']
        NOTES['note_state'](run, note, expected, dirty=True)
        check('The selected directory follows gateway rotation without replay or automatic takeover')
        human.goto((run/'remote-url').read_text().strip())
        expect(body).to_have_attribute('data-state', 'busy', timeout=18000)
        human.locator('#request-watch').click()
        expect(human.locator('#withdraw-request')).to_be_visible()
        incoming = available('allow')['request']
        assert incoming['mode'] == 'watch'
        expect(human.locator('#join-context')).to_contain_text(incoming['number'])
        assert send('allow', number='wrong')['error'] == 'request_changed'
        assert send('allow', number=incoming['number'])['input']
        expect(human.locator('#shared-frame')).to_be_visible(timeout=15000)
        assert send('stop-sharing')['input']
        expect(body).to_have_attribute('data-state', 'busy', timeout=18000)
        assert send('disconnect')['state'] == 'disconnected'
        human_returns()
        check('A human can request a preview from a CLI owner and only the matching request is approved')
        ask('request')
        connect()
        available('return')
        expect(human.locator('#shared-frame')).to_be_visible(timeout=15000)
        target = send('inspect')['target']
        human.close()
        wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
             'host departure ends delegated control', timeout=20)
        wait(lambda: send('status').get('input') is False, 'guest stops accepting commands')
        assert send('type', target=target, text='ignored')['error'] == 'no_control'
        NOTES['note_state'](run, note, expected, dirty=True)
        check('Closing the supervising browser stops a delegated client and blocks further input')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--hosted', action='store_true', help='exercise keyboard input without the Debian IME')
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    launch = SESSION.installed_launch(*args.installed_bundle)[2] if args.installed_bundle else SESSION.launch
    root = ROOT/'.local/verification'
    root.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='codex-collaboration-', dir=root))
    print(base, flush=True)
    home, run, commands = base/'home', base/'session', base/'locker-events'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    options = ['--direct-desktop', '--session-locker', str(locker)]
    if not args.hosted:
        options.append('--with-ime')
    if not args.installed_bundle:
        options += ['--profile', 'release']
    report = dict(checks=[])

    def check(label):
        print(label, flush=True)
        report['checks'].append(label)

    try:
        with client(run, base) as send:
            with (launch(run, home, None, demo=False, extra_args=options,
                         extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, live),
                  ControlClient(live['runtime']) as control, sync_playwright() as driver):
                exercise(base, run, live, control, driver, send, commands, check, ime=not args.hosted)
            result = send('status')
            assert result.get('error') == 'ended', result
            assert send('exit')['state'] == 'closed'
            check('A stopped session reports ended')
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
