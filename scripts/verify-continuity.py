#!/usr/bin/env python3
"""Pair two real Luma desktops and transfer clipboard text and a file."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, upstream_qt_mappings, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ACCESS = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
APP = 'org.luma.Continuity'
TITLE = 'Luma Transfer'
TEXT = 'Project Atlas is ready to continue on the other desktop.'
ORIGINAL = 'Previously copied on the receiving desktop.'


def worker(state, action, passed=True, **fields):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = subprocess.run(['/usr/bin/python3', '-IB', ROOT/'continuity/worker.py'],
                            input=json.dumps(dict(fields, action=action)), text=True, capture_output=True,
                            check=True, timeout=25, env={'XDG_STATE_HOME': str(state)})
    reply = json.loads(result.stdout)
    assert reply['ok'] is passed, (action, reply)
    return reply


def protocol(base, record):
    base.mkdir(mode=0o700)
    a, b, other = (base/name for name in ('a', 'b', 'other'))
    sender = worker(a, 'create')['identity']
    receiver = worker(b, 'create')['identity']
    stranger = worker(other, 'create')['identity']
    assert len({sender, receiver, stranger}) == 3
    akey, bkey = (str(base/name) for name in ('a.asc', 'b.asc'))
    worker(a, 'export', output=akey)
    worker(b, 'export', output=bkey)
    worker(a, 'pair', passed=False, path=bkey, fingerprint=stranger, name='B')
    assert not worker(a, 'status')['peers']
    worker(a, 'pair', path=bkey, fingerprint=receiver, name='B')
    first = base/'first.luma-transfer'
    message = '中文 UTF-8 transfer\n' * 20
    worker(a, 'send_text', peer=receiver, text=message, output=str(first))
    assert message.encode() not in first.read_bytes()
    worker(b, 'review', passed=False, path=str(first))
    worker(other, 'pair', path=akey, fingerprint=sender, name='A')
    worker(other, 'review', passed=False, path=str(first))
    worker(b, 'pair', path=akey, fingerprint=sender, name='A')
    record('actual GnuPG pairing rejects a mismatched fingerprint, unknown sender and wrong recipient')

    digest = worker(b, 'review', path=str(first))['offer']['digest']
    assert worker(b, 'read_text', path=str(first), digest=digest)['text'] == message
    second = base/'second.luma-transfer'
    worker(a, 'send_text', peer=receiver, text='Replacement with a valid signature.', output=str(second))
    worker(b, 'read_text', passed=False, path=str(second), digest=digest)
    damaged = base/'damaged.luma-transfer'
    packet = bytearray(first.read_bytes())
    packet[-20] ^= 1
    damaged.write_bytes(packet)
    worker(b, 'review', passed=False, path=str(damaged))
    record('review pins ciphertext; replacements and corrupted OpenPGP packets cannot be opened')

    selected = base/'binary.dat'
    selected.write_bytes(bytes(range(256)) * 131072)
    large = base/'large.luma-transfer'
    worker(a, 'send_file', peer=receiver, path=str(selected), output=str(large))
    offer = worker(b, 'review', path=str(large))['offer']
    folder = base/'received'
    folder.mkdir(mode=0o700)
    result = folder/selected.name
    worker(b, 'save_file', path=str(large), digest=offer['digest'], output=str(result))
    assert result.stat().st_mode & 0o777 == 0o600 and sha256(result.read_bytes()).digest() == sha256(selected.read_bytes()).digest()
    worker(b, 'save_file', passed=False, path=str(large), digest=offer['digest'], output=str(result))
    assert list(folder.iterdir()) == [result]
    record('a real 32 MiB packet preserves exact bytes and a duplicate save leaves the original file intact')

    worker(b, 'forget', peer=sender)
    worker(b, 'read_text', passed=False, path=str(first), digest=digest)
    worker(a, 'forget', peer=receiver)
    worker(a, 'send_text', passed=False, peer=receiver, text='No receiver', output=str(second))
    assert worker(a, 'status')['identity'] == sender and not worker(b, 'status')['peers']
    record('unpairing survives reopening a profile and rejects previously reviewed content')


@contextmanager
def desktop(base, role, remote, launch, profile_mode, qt_libraries):
    home, run, profile = (base/f'{role}-{name}' for name in ('home', 'run', 'profile'))
    home.mkdir(mode=0o700)
    flags = ['--with-continuity', '--profile', profile_mode]
    environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
    with launch(run, home, profile, remote=remote, extra_args=flags,
                extra_env=environment) as (process, session):
        with ControlClient(session['runtime']) as control:
            device = RemoteInput(session, run, control) if remote else None
            a11y = ACCESS(session, run)
            try:
                yield Interface(HELPERS['Desktop'](run, session, control, device), a11y, home, qt_libraries)
            finally:
                a11y.close()
                if device:
                    device.close(control)
    assert process.returncode == 0


class Interface:
    def __init__(self, desktop, accessibility, home, qt_libraries):
        self.desk, self.a11y, self.home = desktop, accessibility, home
        self.window = desktop.open_app(TITLE, APP)
        self.note = wait(lambda: desktop.window('org.luma.Probe'), 'test Notes')
        pid = self.window['pid']
        wait(lambda: self.a11y.request('retarget', pid=pid), 'Transfer AT-SPI registration')
        self.qt_mappings = upstream_qt_mappings(pid, qt_libraries)
        environment = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
        assert not any(row.startswith(b'LUMA_CONTROL_TOKEN=') for row in environment)

    def click(self, name, role=None, *, window=None, title=TITLE):
        frame = self.a11y.node(title, 'frame')['rect']
        item = self.a11y.node(name, role)['rect']
        self.desk.click(window or self.window,
                        dict(x=item[0]-frame[0], y=item[1]-frame[1], width=item[2], height=item[3]))

    def type(self, text):
        self.desk.send('type', '--clearmodifiers', '--', text)

    def enter(self, control, text):
        self.click(control)
        self.desk.send('key', 'ctrl+a')
        self.type(text)

    def dialog(self, title):
        return wait(lambda: next((window for window in self.desk.state()['windows']
                                 if window['visible'] and window['buffer'] and window['pid'] == self.window['pid']
                                 and window['title'].split(' — ')[0] == title), None), f'actual {title} dialog')

    def save(self, title, path):
        window = self.dialog(title)
        # The locked Qt Quick dialog draws File name one row above the
        # buttons when the name filter is visible.
        self.desk.click(window, dict(x=window['width']*.43, y=window['height']*.865, width=0, height=0))
        self.a11y.node('', 'text', focused=True)
        self.desk.send('key', 'ctrl+a')
        self.type(path.name)
        wait(lambda: (entry := self.a11y.find('', 'text', focused=True)) and entry.get('text') == path.name,
             'complete real save name')
        self.desk.click(window, dict(x=window['width']*.77, y=window['height']*.94, width=0, height=0))
        wait(path.is_file, f'{path.name} is published')

    def select(self, title, filename):
        window = self.dialog(title)
        self.click(filename, 'list item', window=window, title=title)
        wait(lambda: (button := self.a11y.find('Open', 'push button')) and 'enabled' in button['states'],
             'the selected entry enables Open')
        self.click('Open', 'push button', window=window, title=title)

    def create(self):
        self.click('Create device identity')
        identity = self.a11y.node('Device fingerprint')['text']
        assert len(identity) == 40
        self.click('Export public key…')
        self.save('Save public device key', self.home/'Z-local.asc')
        return identity

    def pair(self, neighbor, fingerprint, name):
        shutil.copyfile(neighbor.home/'Z-local.asc', self.home/'A-peer.asc')
        self.enter('Device name', name)
        self.enter('Verified fingerprint', fingerprint)
        self.click('Choose public key…')
        self.select('Choose public device key', 'A-peer.asc')
        self.a11y.node('Forget '+name)

    def notes(self):
        activate_window_menu(self.desk.control, self.desk.run, self.note['id'], self.desk.send)
        wait(lambda: (window := self.desk.window('org.luma.Probe')) and window['active'],
             'original Notes gets real focus')

    def focus(self):
        activate_window_menu(self.desk.control, self.desk.run, self.window['id'], self.desk.send)
        wait(lambda: (window := self.desk.window(APP)) and window['active'], 'Transfer gets real focus')

    def copy_note(self, text):
        self.notes()
        self.desk.send('key', 'ctrl+a')
        self.type(text)
        wait(lambda: (self.desk.run/'input.txt').read_text() == text, 'Notes contains demonstrator text')
        counter = lambda: self.desk.control.request('metrics')['clipboard_generation']
        original = counter()
        self.desk.send('key', 'ctrl+a', 'ctrl+c')
        wait(lambda: counter() > original, 'desktop received the native clipboard selection')
        self.focus()

    def paste_note(self, expected):
        self.notes()
        self.desk.send('key', 'ctrl+a')
        self.type('Before paste.')
        wait(lambda: (self.desk.run/'input.txt').read_text() == 'Before paste.', 'Notes has different text before paste')
        self.desk.send('key', 'ctrl+a', 'ctrl+v')
        wait(lambda: (self.desk.run/'input.txt').read_text() == expected, 'actual pasted text in Notes')
        self.focus()

    def shot(self, name):
        time.sleep(.25)
        session = self.desk.session
        capture(session['display'], session['xauthority'], self.desk.run/(name+'.png'), session['host_window'])


def exchange(a, b, record, confirm_forget):
    first, second = a.create(), b.create()
    assert first != second and a.desk.session['display'] != b.desk.session['display']
    a.pair(b, second, 'Tablet')
    b.pair(a, first, 'Laptop')
    record('independent Launcher apps create, export and mutually pair two distinct device identities')

    a.copy_note(TEXT)
    b.copy_note(ORIGINAL)
    a.click('Send', 'page tab')
    a.click('Text to transfer')
    a.desk.send('key', 'ctrl+v')
    wait(lambda: a.a11y.node('Text to transfer')['text'] == TEXT, 'explicit paste into transfer composer')
    a.click('Save text transfer…')
    text_packet = a.home/'text.luma-transfer'
    a.save('Save encrypted text transfer', text_packet)
    shutil.copyfile(text_packet, b.home/text_packet.name)
    b.click('Receive', 'page tab')
    b.click('Open transfer…')
    b.select('Open encrypted transfer', text_packet.name)
    b.a11y.node('From Laptop')
    b.paste_note(ORIGINAL)
    b.click('Show verified text')
    assert b.a11y.node('Verified transfer text')['text'] == TEXT
    b.shot('received-text')
    counter = lambda: b.desk.control.request('metrics')['clipboard_generation']
    before = counter()
    b.click('Copy to clipboard')
    wait(lambda: counter() > before, 'recipient registered the explicit clipboard selection')
    b.paste_note(TEXT)
    record('opening a verified packet preserves the original clipboard until explicit Copy and Notes consumes the received text')

    raw = bytes(range(256)) * 512
    source = a.home/'project.dat'
    source.write_bytes(raw)
    a.click('Choose a file…')
    a.select('Choose a file to send', source.name)
    a.click('Save file transfer…')
    packet = a.home/'file.luma-transfer'
    a.save('Save encrypted file transfer', packet)
    shutil.copyfile(packet, b.home/packet.name)
    b.click('Open transfer…')
    b.select('Open encrypted transfer', packet.name)
    b.a11y.node('Save verified file…')
    assert not (b.home/source.name).exists()
    if confirm_forget:
        b.click('Devices', 'page tab')
        b.click('Forget Laptop')
        b.a11y.node('Cancel', 'push button', focused=True)
        b.a11y.node(first, 'label')
        b.desk.send('key', 'Escape')
        wait(lambda: not b.a11y.find('Forget Device', 'push button'), 'cancel unpairing')
        b.a11y.node('Forget Laptop')
        b.click('Receive', 'page tab')
    b.click('Save verified file…')
    b.save('Save received file', b.home/source.name)
    assert (b.home/source.name).read_bytes() == raw
    record('the desktop file pickers publish exactly the verified file only after destination confirmation')

    if confirm_forget:
        record('Escape keeps the paired sender and the verified file available for saving')
    b.click('Devices', 'page tab')
    b.click('Forget Laptop')
    if confirm_forget:
        b.a11y.node('Cancel', 'push button', focused=True)
        b.click('Forget Device', 'push button')
    wait(lambda: not b.a11y.find('Forget Laptop'), 'pair removed')
    b.click('Receive', 'page tab')
    b.click('Open transfer…')
    b.select('Open encrypted transfer', text_packet.name)
    b.a11y.node('The transfer could not be decrypted and verified for this device.')
    assert not b.a11y.find('Copy to clipboard')
    record('forgetting the sender in the real device UI removes its subsequent access')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--legacy-unpair', action='store_true', help='replay a pre-confirmation installed bundle')
    args = parser.parse_args()
    if args.legacy_unpair and not args.installed_bundle:
        parser.error('--legacy-unpair requires an older installed bundle')
    base = Path(tempfile.mkdtemp(prefix='continuity-', dir=ROOT/'.local/verification'))
    source = [Path(__file__).resolve(), *(ROOT/name for name in (
        'continuity/worker.py', 'continuity/main.py', 'continuity/Continuity.qml',
        'scripts/run-session.py', 'scripts/profile_record.py', 'scripts/session_profile.py',
        'scripts/remote_files.py', 'scripts/validation.py'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in source})
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]

    def record(message):
        result['checks'].append(message)
        print(message, flush=True)

    try:
        launch, profile_mode, qt_libraries = HELPERS['launch'], 'debug', None
        if args.installed_bundle:
            store, name = args.installed_bundle
            product, manifest, launch = HELPERS['installed_launch'](store, name)
            profile_mode = manifest['profile']
            qt_libraries, = product.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
            result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}
        protocol(base/'protocol', record)
        options = (args.remote_input, launch, profile_mode, qt_libraries)
        with desktop(base, 'source', *options) as a, desktop(base, 'target', *options) as b:
            result['compositor_sha256'] = a.desk.session['compositor_build']['sha256']
            assert b.desk.session['compositor_build']['sha256'] == result['compositor_sha256']
            result['qt_mappings'] = {'source': a.qt_mappings, 'target': b.qt_mappings}
            record('both Transfer applications map the wheel Qt Gui, Wayland client and xdg-shell plugin')
            try:
                exchange(a, b, record, not args.legacy_unpair)
            except Exception:
                for ui in (a, b):
                    ui.shot('failure')
                    status = [item['name'] for item in ui.a11y.snapshot()
                              if item.get('role') == 'status bar' and 'name' in item]
                    print(ui.desk.run.name, status, flush=True)
                raise
        assert [path_identity(path) for path in refs] == original
        record('two isolated desktops retire with the existing display untouched')
        if args.installed_bundle:
            result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
            assert result['sealed_after_run']
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
