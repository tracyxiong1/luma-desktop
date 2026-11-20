#!/usr/bin/env python3
"""Exercise Clipboard History through the real Shell and application clipboard."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile

from capture import capture
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
HELPERS = LOCK['HELPERS']
NOTES = 'org.luma.Probe'
MIME = 'text/plain;charset=utf-8'
ALPHA = 'Alpha notebook'
BETA = 'Beta report'


class HistoryUI:
    def __init__(self, desktop):
        self.desktop = desktop

    def panel(self):
        return HELPERS['read'](self.desktop.run/'shell-state.json').get('top_panel', {})

    def center(self):
        return self.panel().get('control_center', {})

    def view(self):
        return self.center().get('clipboard', {})

    def click(self, name):
        box = wait(lambda: self.view().get(name), 'clipboard '+name)
        scale = self.desktop.state()['outputs'][0]['scale']
        with (self.desktop.run/'history-input.jsonl').open('a') as trace:
            trace.write(json.dumps({'click':name, 'box':box, 'view':self.view()})+'\n')
        self.desktop.send('mousemove', round((box['x']+box['width']/2)*scale),
                          round((box['y']+box['height']/2)*scale), 'click', 1)

    def open(self):
        desk = self.desktop
        if not self.center().get('native_focused'):
            root = wait(lambda: next((w for w in desk.state()['windows']
                                      if w.get('shell_panel') == 'menu_bar' and w['visible']), None),
                        'real top panel')
            control = wait(lambda: self.panel().get('control_button'), 'Controls geometry')
            desk.click(root, dict(control, y=0, height=root['height']))
            wait(lambda: self.center().get('native_focused') and self.center().get('opening'),
                 'real Control Center popup opens')
        if not self.view().get('open'):
            self.click('entry')
        def ready():
            view = self.view()
            if not view.get('open') or not view.get('loaded'):
                return None
            if not view['available'] or (view['enable'] and view['back'] and view['enable']['y'] > view['back']['y']):
                return view
        return wait(ready, 'Clipboard History page laid out')

    def close(self):
        self.desktop.send('key', 'Escape')
        wait(lambda: not self.center().get('visible'), 'Control Center closes')

    def expect(self, **fields):
        return wait(lambda: view if (view := self.view()) and
                    all(view.get(name) == value for name, value in fields.items()) else None,
                    'clipboard history UI '+str(fields))


def exercise(desk, base, commands, selection_binary, record):
    ui = HistoryUI(desk)
    control = desk.control
    run = desk.run
    notes = wait(lambda: desk.window(NOTES), 'real Notes editor')

    def generation():
        return control.request('metrics')['clipboard_generation']

    def input_text():
        return (run/'input.txt').read_text() if (run/'input.txt').exists() else ''

    def focus_notes():
        if not desk.window(NOTES)['active']:
            activate_window_menu(control, run, notes['id'], desk.send)
        window = wait(lambda: w if (w := desk.window(NOTES)) and w['active'] else None,
                      'real Notes window activation')
        desk.click(window, dict(x=110, y=180, width=0, height=0))
        wait(lambda: HELPERS['read'](run/'qt-ime.json').get('focused'), 'Notes editor focus')

    def copy_text(text):
        focus_notes()
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', text)
        wait(lambda: input_text() == text, 'real Notes text '+text)
        before = generation()
        desk.send('key', 'ctrl+a', 'key', 'ctrl+c')
        wait(lambda: generation() > before, 'real Ctrl+C writes ordinary clipboard')

    def paste_text(expected):
        focus_notes()
        desk.send('key', 'ctrl+a', 'key', 'ctrl+v')
        wait(lambda: input_text() == expected, 'real Notes consumes clipboard')

    rejected = control.request('clipboard_history', operation='list')
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'shell_registration_required'
    record('ordinary control client cannot read the history')

    copy_text('Before opting in')
    initial = ui.open()
    assert not initial['enabled'] and initial['count'] == 0
    if desk.remote:
        assert not initial['available'] and initial['enable'] is None
        ui.close()
        focus_notes()
        desk.send('key', 'ctrl+End', 'key', 'ctrl+v')
        wait(lambda: input_text() == 'Before opting inBefore opting in', 'ordinary remote paste after history UI')
        record('authenticated RFB keeps history unavailable while normal session-local paste works')
        return

    assert initial['available']
    s = desk.session
    capture(s['display'], s['xauthority'], run/'history-before-enable.png', s['host_window'])
    ui.click('enable')
    ui.expect(enabled=True, count=0)
    ui.close()
    record('history is off by default and enable does not ingest the earlier clipboard')

    copy_text(ALPHA)
    ui.open()
    ui.expect(count=1, matches=1)
    ui.close()
    copy_text(BETA)
    ui.open()
    ui.expect(count=2, matches=2)
    ui.click('search')
    desk.send('type', '--clearmodifiers', '--', 'ALPHA')
    ui.expect(count=2, matches=1)
    assert 'Alpha notebook' not in json.dumps(control.state())
    assert 'Alpha notebook' not in (run/'shell-state.json').read_text()
    s = desk.session
    capture(s['display'], s['xauthority'], run/'history-search.png', s['host_window'])
    ui.click('first')
    wait(lambda: not ui.center().get('visible'), 'choosing a history entry closes the popup')
    paste_text(ALPHA)
    record('search finds older text without putting contents in generic snapshots; choosing it pastes the original text')

    legacy = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma X11 Probe' and w['visible']), None), 'XWayland GTK')
    activate_window_menu(control, run, legacy['id'], desk.send)
    wait(lambda: any(w['id'] == legacy['id'] and w['active'] for w in desk.state()['windows']),
         'real XWayland focus')
    x11 = X11Selection(s['xwayland_display'], s['xwayland_authority'])
    try:
        requester = x11.create('Clipboard History paste')
        x11.convert(requester, 'UTF8_STRING')
        reply = wait(lambda: x11.take(31, lambda e: e.requestor == requester and
                                                e.target == x11.atom('UTF8_STRING')), 'XWayland paste response')
        assert reply.property and x11.property_value(requester, reply.property)[2] == ALPHA.encode()
    finally:
        x11.close()
    record('replayed text can be pasted through the existing XWayland selection bridge')

    with SelectionFixture(selection_binary, s, run, name='history-source') as fixture:
        native = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'native byte clipboard source')
        activate_window_menu(control, run, native['id'], desk.send)
        fixture.wait(lambda v: MIME in v.get('mimes', []), 'fixture receives restored history offer')
        fixture.command('hold-offer')

        ui.open()
        ui.expect(count=2)
        ui.click('clear')
        ui.expect(count=0, matches=0)
        ui.close()
        activate_window_menu(control, run, native['id'], desk.send)
        fixture.wait(lambda v: v['keyboard_focus'] and not v['mimes'], 'restored selection withdrawn')
        received = base/'expired-offer.txt'
        fixture.command('receive-held', MIME, received, '0')
        fixture.wait(lambda v: v['receive']['eof'], 'retired Wayland offer opened no transfer')
        assert received.read_bytes() == b''
        record('Clear History revokes a replayed clipboard offer even for a client that retained it')

        def offer(payload, *marker):
            file = base/f'selection-{generation()}.txt'
            file.write_bytes(payload)
            activate_window_menu(control, run, native['id'], desk.send)
            desk.send('key', 'Shift_L')
            fixture.wait(lambda v: v.get('keyboard_focus') and v.get('input_serial'), 'real clipboard input serial')
            previous = generation()
            fixture.command('offer', MIME, file, *marker)
            wait(lambda: generation() > previous, 'ordinary fixture clipboard published')
            fixture.command('sync')
            return fixture.state()

        offer(b'Marked confidential', 'x-kde-passwordManagerHint')
        ui.open()
        ui.expect(count=0)
        ui.close()
        paste_text('Marked confidential')
        record('a password-manager marker suppresses recording without suppressing ordinary paste')

        large = offer(b'Z'*(64*1024+1))['source']['generation']
        fixture.wait(lambda v: any(job['source_generation'] == large and job['done']
                                   for job in v.get('send', {}).get('transfers', [])),
                     'bounded handling of the large offer completed')
        ui.open()
        ui.expect(count=0)
        ui.close()
        record('an over-limit plain text offer is dropped from history')

        offer(b'pending final capture')
        ui.open()
        ui.expect(enabled=True, count=1)
        ui.click('enable')
        ui.expect(enabled=False, count=0)
        ui.close()
        copy_text('Off-period copy')
        ui.open()
        ui.expect(enabled=False, count=0)
        ui.click('enable')
        ui.expect(enabled=True, count=0)
        ui.close()
        record('turning history off clears data and later opt-in starts empty')

    copy_text('Clear at lock')
    ui.open()
    ui.expect(count=1)
    ui.close()
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'confirmed lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'painted').exists(), 'interactive locker painted')
    desk.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'legitimate unlock')
    ui.open()
    ui.expect(enabled=True, count=0)
    ui.close()
    record('locking purges history while the original opt-in applies again after unlock')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='clipboard-history-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(0o700)
    commands.mkdir(0o700)
    sources = [Path(__file__).resolve(), ROOT/'shell/clipboard_history.py', ROOT/'shell/ClipboardHistoryPage.qml',
               ROOT/'shell/ControlCenter.qml', ROOT/'shell/TopPanel.qml', ROOT/'shell/main.py',
               ROOT/'tests/clients/selection_protocol.c', ROOT/'scripts/selection_fixture.py',
               ROOT/'crates/luma-compositor/Cargo.toml']
    sources.extend(sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')))
    result = dict(passed=False, remote_input=args.remote_input, gpu_validation=False, checks=[],
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in reference]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        extra, client = [], None
        if not args.remote_input:
            binary, _ = LOCK['build_fixture'](base)
            locker = base/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
            locker.chmod(0o700)
            extra = ['--with-x11', '--session-locker', str(locker)]
            client = build_client(base/'selection')
        with HELPERS['launch'](run, home, None, remote=args.remote_input, extra_args=extra) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote),
                             base, commands, client, record)
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(path) for path in reference]
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
