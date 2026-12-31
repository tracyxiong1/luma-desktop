#!/usr/bin/env python3
"""Copy mixed-script text between stock Chrome and Notes through the real app switcher."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
from pathlib import Path
import runpy
import signal
import tempfile

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CHROME = runpy.run_path(str(ROOT/'scripts/verify-browser-file-drop.py'))
TEXT = 'Luma 中文 Notes — Chrome\n第二行\tCafé e\u0301 🧭'
HTML = '''<!doctype html><meta charset=utf-8><title>Luma clipboard check</title>
<textarea style="position:fixed;inset:0;width:100%;height:100%"></textarea>
<script>
const field = document.querySelector('textarea');
const events = [];
for (const type of ['paste', 'copy', 'input']) field.addEventListener(type, event => {
    if (event.isTrusted) events.push(type);
});
</script>'''
SWITCH = ('keydown', 'Super_L', 'key', 'Tab', 'keyup', 'Super_L')


@contextmanager
def paused(pid, name):
    """Only private processes started by this session may be stopped."""
    with os.fdopen(os.pidfd_open(pid), 'rb', buffering=0) as process:
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        try:
            wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(), f'the private {name} pauses')
            yield
        finally:
            signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)


def exercise(desk, page, result):
    chrome = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'].startswith('Luma clipboard check') and w['active']), None),
                  'Chrome page active')
    assert chrome['backend'] == 'wayland'
    notes = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    NOTES['click_fraction'](desk, notes, .5, .5)
    NOTES['note_state'](desk.run, notes, '')

    def active(window):
        return any(w['id'] == window['id'] and w['active'] for w in desk.state()['windows'])

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def gate():
        return desk.control.request('metrics')['ime_gate']

    def ime_ready(previous=0):
        status = gate()
        return (status['pending_keys'] == 0 and status['grab_generation'] > previous
                and status['grab_generation'] >= status['required_grab_generation']
                and desk.state()['input_method_keyboard_grabbed'])

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    log = desk.run/'compositor.log'
    offset = log.stat().st_size
    desk.send(*SWITCH)
    wait(lambda: active(chrome), 'Super+Tab returns to Chrome')
    NOTES['click_fraction'](desk, chrome, .5, .6)
    wait(lambda: page.evaluate('document.activeElement === field && document.hasFocus()'), 'Chrome field active')
    start = generation()
    if result['with_ime']:
        # Hold the private IME's reply, so switching before Ctrl+C reaches
        # Chrome is reproducible even on a lightly loaded host.
        desk.send('key', 'ctrl+a')
        wait(lambda: page.evaluate('field.selectionStart === 0 && field.selectionEnd === field.value.length'),
             'Chrome selects the page text')
        wait(ime_ready, 'Chrome IME is ready')
        with paused(desk.session['ime_pid'], 'IME'):
            desk.send('key', 'ctrl+c', *SWITCH, 'key', 'ctrl+v')
            wait(lambda: desk.state()['switcher']['active']
                 and desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
                 'Super was released while the IME still owns the copy key', .8)
            assert active(chrome) and page.evaluate('events') == []
        record('switching waits for the input method to deliver Ctrl+C')
    else:
        desk.send('key', 'ctrl+a', 'key', 'ctrl+c', *SWITCH, 'key', 'ctrl+v')
    wait(lambda: active(notes), 'Super+Tab returns to Notes')
    NOTES['note_state'](desk.run, notes, TEXT, dirty=True)
    assert generation() > start and page.evaluate('events') == ['copy']
    record('Chrome copy, Super+Tab and immediate paste preserve the mixed-script text in Notes')

    desk.send('key', 'ctrl+End', 'type', '--clearmodifiers', '--', ' updated')
    expected = TEXT + ' updated'
    NOTES['note_state'](desk.run, notes, expected, dirty=True)
    start = generation()
    desk.send('key', 'ctrl+a', 'key', 'ctrl+c', *SWITCH, 'key', 'ctrl+a', 'key', 'ctrl+v')
    wait(lambda: active(chrome), 'Super+Tab restores the original Chrome window')
    wait(lambda: page.evaluate('field.value') == expected, 'Chrome receives the edited Notes text')
    assert generation() > start and page.evaluate('events') == ['copy', 'paste', 'input']
    NOTES['note_state'](desk.run, notes, expected, dirty=True)
    record('Notes copy and immediate return replace the Chrome selection exactly once')

    # Switch to the receiver first. With or without an IME, its paste must
    # wait for the new selection even though an older one is ready.
    page.evaluate('field.setSelectionRange(0, 4)')
    start = generation()
    previous = gate()['grab_generation']
    with paused(chrome['pid'], 'Chrome client'):
        desk.send('key', 'ctrl+c', *SWITCH)
        wait(lambda: active(notes) and (not result['with_ime'] or ime_ready(previous)),
             'Notes owns the keyboard before Chrome publishes')
        before = gate()['counters']['deferred_pastes']
        desk.send('key', 'ctrl+End', 'key', 'ctrl+v')
        wait(lambda: gate()['counters']['deferred_pastes'] > before,
             'Notes paste is waiting for Chrome publication')
        assert generation() == start
    NOTES['note_state'](desk.run, notes, expected + 'Luma', dirty=True)
    assert generation() > start
    desk.send('key', 'ctrl+z')
    NOTES['note_state'](desk.run, notes, expected, dirty=True)
    desk.send(*SWITCH)
    wait(lambda: active(chrome), 'Chrome regains focus after delayed publication')
    record('the delayed copy reaches Notes exactly once after Chrome resumes')

    end = len(expected.encode('utf-16-le')) // 2

    def notes_selection(start):
        state = NOTES['diagnostic'](desk.run, notes)[1]
        return state.get('focused') and state.get('selection') == [start, end]

    def chrome_focused():
        return active(chrome) and page.evaluate('document.activeElement === field && document.hasFocus()')

    # Hold the source after selection so its set_selection cannot overtake
    # the paste. Each interruption must cancel an actual pending gesture.
    def interrupted_copy(reason):
        desk.send('key', 'ctrl+End', *SWITCH)
        wait(lambda: active(notes), 'Notes ready to copy')
        # Notes retains its selection across switches. Observe a new selection
        # transition before stopping the client for another copy.
        desk.send('key', 'ctrl+End')
        wait(lambda: notes_selection(end), 'Notes collapses the previous selection')
        desk.send('key', 'ctrl+a')
        wait(lambda: notes_selection(0), 'the private Notes client selects the complete text')
        old = generation()
        events = page.evaluate('events')
        with paused(notes['pid'], 'Notes client'):
            before = gate()['counters']['deferred_pastes']
            desk.send('key', 'ctrl+c', *SWITCH, 'key', 'ctrl+v')
            wait(chrome_focused, 'Chrome has focus while Notes is paused')
            wait(lambda: gate()['counters']['deferred_pastes'] > before,
                 'Chrome paste is waiting for Notes publication')
            assert generation() == old
            if reason in ('replacement', 'refocus'):
                # A second client publishes while the first one is still
                # paused. Do not issue another key that cancels the paste.
                assert page.evaluate("""() => {
                    field.setSelectionRange(0, 4);
                    return document.execCommand('copy');
                }""")
                wait(lambda: generation() > old, 'Chrome replaces the pending Notes selection')
                wait(lambda: desk.control.request('metrics')['clipboard_snapshot_formats'] > 0,
                     'the replacement snapshot is ready while Notes is still stopped')
                replacement = generation()
                events.append('copy')
                if reason == 'refocus':
                    desk.send(*SWITCH)
                    wait(lambda: active(notes), 'Notes regains focus before processing its old copy')
                    resume_offset = log.stat().st_size
            elif reason == 'RFB retirement':
                desk.remote.close(desk.control)
                desk.remote = None
            else:
                desk.send(*SWITCH)
                wait(lambda: active(notes), 'switching back cancels pending paste')
            if reason not in ('replacement', 'refocus'):
                assert generation() == old
        if reason == 'refocus':
            # Don't let a second focus change turn this into the unfocused case.
            def late_publication():
                with log.open('rb') as stream:
                    stream.seek(resume_offset)
                    return re.search(rb'wl_data_device@\d+\.set_selection, \((\d+), \d+\)', stream.read())

            late = wait(late_publication, 'the pending copy reaches the compositor while Notes is focused')
            assert active(notes)
            # The old Ctrl+C precedes this key in Notes' own event queue.
            desk.send('key', 'ctrl+End')
            wait(lambda: notes_selection(end), 'resumed Notes processes Ctrl+End after the delayed copy')
            NOTES['note_state'](desk.run, notes, expected, dirty=True)
            desk.send(*SWITCH)
            wait(chrome_focused, 'Chrome receives focus after Notes resumes')
            assert page.evaluate('field.value') == expected and page.evaluate('events') == events
            desk.send('key', 'ctrl+End', 'key', 'ctrl+v')
            wait(lambda: page.evaluate('field.value') != expected, 'a fresh Chrome paste after refocus')
            assert page.evaluate('field.value') == expected + 'Luma', 'the delayed Notes copy displaced Chrome text'
            assert page.evaluate('events') == events + ['paste', 'input']
            assert generation() == replacement
            with log.open('rb') as stream:
                stream.seek(resume_offset + late.end())
                assert stream.read().count(b'wl_data_source@' + late[1] + b'.cancelled()') == 1
            record('refocusing Notes before its delayed copy preserves the newer Chrome clipboard')
            return
        if reason == 'RFB retirement':
            desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        elif reason == 'changing focus':
            wait(lambda: generation() > old, 'Notes offers the delayed selection after the focus change')
            desk.send(*SWITCH)
            wait(lambda: active(chrome), 'Chrome accepts a fresh gesture after focus changes')
        else:
            wait(lambda: NOTES['diagnostic'](desk.run, notes)[1].get('focused') is False,
                 'Notes processes the focus loss after its delayed copy')
            assert generation() == replacement
        desk.send('key', 'ctrl+End', 'type', '--clearmodifiers', '--', 'x')
        wait(lambda: page.evaluate('field.value') == expected + 'x', 'a fresh key reaches Chrome without a stray paste')
        desk.send('key', 'BackSpace')
        wait(lambda: page.evaluate('field.value') == expected, 'original text restored')
        assert page.evaluate('events') == events + ['input', 'input']
        record(reason + ' cancels a paste awaiting Notes copy')

    interrupted_copy('changing focus')
    interrupted_copy('replacement')
    if desk.remote:
        interrupted_copy('RFB retirement')
    interrupted_copy('refocus')

    with log.open('rb') as stream:
        stream.seek(offset)
        edges = re.findall(rb'wl_keyboard@\d+\.key\(\d+, \d+, 47, ([01])\)', stream.read())
    assert edges == [b'1', b'0'] * 4, edges
    record('each accepted V key pair reached the Wayland client exactly once')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--with-ime', action='store_true', help='include a delayed Fcitx reply before switching')
    args = parser.parse_args()
    if args.headless and not args.remote_input:
        parser.error('--headless requires --remote-input')
    os.environ['WAYLAND_DEBUG'] = 'server'
    output = ROOT/'.local/verification'
    output.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='chrome-text-roundtrip-', dir=output))
    print(base, flush=True)
    result = dict(passed=False, remote_input=args.remote_input, with_ime=args.with_ime, checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-text-') as tmp:
            profile, home, browser = (Path(tmp)/name for name in ('profile', 'home', 'browser'))
            home.mkdir()
            SessionProfile(profile).close()
            install_fixture_entry(profile/'data', CHROME['DESKTOP_ID'], 'Chrome clipboard check',
                                  ['/usr/bin/google-chrome-stable', '--ozone-platform=wayland', '--disable-gpu',
                                   '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                                   '--password-store=basic',  # Synthetic profile, no desktop keyring prompt.
                                   '--disable-component-update', f'--user-data-dir={browser}',
                                   '--remote-debugging-port=0', 'about:blank'], visible=True, app_ids=('google-chrome',))
            run = base/'live'
            options = ['--profile', 'release']
            if args.headless:
                options.append('--headless')
            if args.with_ime:
                options.append('--with-ime')
            with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                   extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}, extra_args=options) as (process, session):
                result['compositor'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    desk = SESSION['Desktop'](run, session, control, remote)
                    try:
                        with sync_playwright() as pw, CHROME['browser_page'](
                                desk, pw, browser, firefox=False, firefox_executable=None,
                                backend='wayland', html=HTML.replace('</textarea>', TEXT + '</textarea>')) as (page, version):
                            result['version'] = version
                            try:
                                exercise(desk, page, result)
                            finally:
                                result['events'] = page.evaluate('typeof events === "undefined" ? [] : events')
                                result['windows'] = [(w['app_id'], w['active']) for w in desk.state()['windows']
                                                     if w['role'] == 'application']
                    finally:
                        if desk.remote:
                            desk.remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception as exc:
        result['error'] = str(exc)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
