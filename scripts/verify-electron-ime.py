#!/usr/bin/env python3
"""Launch an actual Electron window through the desktop on both Linux backends."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from fcitx_gtk4_runtime import GTK3_MODULE
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PROBE = ROOT/'tests/clients/electron_probe.cjs'
UTF8 = 'text/plain;charset=utf-8'
PLAIN = 'text/plain'


class Desktop(SUPPORT['Desktop']):
    def window(self, title):
        return next((w for w in self.state()['windows']
                     if w['title'] == title and w['mapped'] and w['visible'] and w['buffer']), None)


def open_probe(desk, electron, backend, title, *, ime=False, frameless=False):
    desktop_id = title + '.desktop'
    state_path = desk.run / (title + '.json')

    def state():
        return SUPPORT['read'](state_path)

    flags = ['--disable-gpu', '--disable-setuid-sandbox', '--ozone-platform='+backend]
    if ime and backend == 'wayland':
        flags += ['--enable-wayland-ime', '--wayland-text-input-version=3']
    variables = ['LUMA_ELECTRON_PROBE_FRAMELESS=1'] if frameless else []
    entry = install_fixture_entry(desk.run/'data', desktop_id, title,
        ['/usr/bin/env', 'LUMA_ELECTRON_PROBE_TITLE='+title, 'LUMA_ELECTRON_PROBE_STATE='+str(state_path),
         *variables, str(electron), *flags, str(PROBE)], visible=True, app_ids=[title])
    if backend == 'x11':
        with entry.open('a') as stream:
            stream.write('StartupWMClass=' + title + '\n')

    window = desk.open_app(title, title, desktop_id=desktop_id)
    editor = wait(lambda: (s if (s := state()).get('box') else None), 'Electron DOM geometry')
    assert editor['pid'] == window['pid']
    assert Path(f"/proc/{window['pid']}/exe").resolve() == electron
    assert window['backend'] == backend
    return window, state


def focus_editor(desk, title, state):
    editor = state()
    # Electron's DOM rectangles are relative to its WebContents. Core's
    # logical rectangle starts at the visible frame, inside the Wayland shadow.
    window = desk.window(title)
    if not window['active']:
        activate_window(desk.control, desk.run, window['id'], desk.send, overflow='keyboard')
        window = desk.window(title)
    box, frame, content = (editor[key] for key in ('box', 'frame', 'content'))
    scale = desk.state()['outputs'][0]['scale']
    x = window['x'] + content['x'] - frame['x'] + box['x'] + box['width']/2
    y = window['y'] + content['y'] - frame['y'] + box['y'] + box['height']/2
    desk.send('mousemove', round(x*scale), round(y*scale), 'click', 1)
    try:
        wait(lambda: state().get('focused'), 'real Electron editor focus')
    except AssertionError:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/(title+'-focus.png'),
                desk.session['host_window'])
        raise


def clear_editor(desk, state):
    previous = state()['text']
    if previous:
        length = len(previous.encode('utf-16-le')) // 2
        desk.send('key', 'ctrl+a')
        wait(lambda: (editor := state()).get('selectionStart') == 0
             and editor.get('selectionEnd') == length, 'the previous editor text is selected')
        desk.send('key', 'BackSpace')
        wait(lambda: state().get('text') == '', 'the previous editor text has been cleared')


def exercise(desk, electron, backend, record, product, *, ime=True):
    title = 'org.luma.ElectronProbe.' + backend
    desktop_id = title + '.desktop'
    window, state = open_probe(desk, electron, backend, title, ime=ime)
    editor = state()
    (desk.run/(title+'-mapped.json')).write_text(json.dumps(window, indent=2)+'\n')
    application = wait(lambda: next((row for row in desk.state()['applications']
                                     if row.get('desktop_id') == desktop_id and window['id'] in row['window_ids']),
                                    None), 'Electron grouped with the original Launcher entry')
    wait(lambda: any(row.get('application_id') == application['id'] and row.get('name') == title
                     for row in SUPPORT['read'](desk.run/'shell-state.json').get('dock_applications', ())),
         'Electron gets the expected Dock item')
    record('Launcher manages a real Electron window and keeps the desktop entry identity',
           backend=backend, app_id=window['app_id'], desktop_id=application['desktop_id'],
           versions={name: editor['versions'][name] for name in ('electron', 'chrome', 'node')})

    focus_editor(desk, title, state)
    trials = 16
    for trial in range(1, trials+1):
        desk.send('key', 'a', 's', 'c', 'i', 'i')
        wait(lambda: state().get('text') == 'ascii', f'Electron receives ordered Latin input in trial {trial}')
        desk.send('key', 'ctrl+a', 'BackSpace')
        wait(lambda: state().get('text') == '', 'Electron clears the initial text')
    record('the real editor can be focused and receives ordered Latin input', backend=backend, trials=trials)

    if not ime:
        return
    desk.send('key', 'ctrl+space')
    for key in 'nihao':
        if desk.remote:
            desk.send('key', key)
        else:
            desk.send('key', '--delay', '0', key)
    preedit = wait(lambda: (s if (s := state()) and any(event['type'] == 'compositionupdate' and event['trusted']
                                     and (event['data'] or '').replace(' ', '') == 'nihao'
                                     for event in s['events']) else None),
                   backend + ' Electron observes real Fcitx preedit')
    if backend == 'wayland':
        wait(lambda: desk.window(title)['input_popups'] and desk.state()['input_method_keyboard_grabbed'],
             'Wayland Electron has a real Fcitx candidate popup and grab')
    else:
        maps = Path(f"/proc/{window['pid']}/maps").read_text()
        gtk_runtime = runpy.run_path(str(product/'scripts/fcitx_gtk4_runtime.py'))
        assert str(gtk_runtime['load']()/GTK3_MODULE) in maps
        library = product/'.local/compat/usr/lib/x86_64-linux-gnu/libFcitx5GClient.so.2'
        assert str(library.resolve(strict=True)) in maps
    desk.send('key', 'space')
    accepted = wait(lambda: (s if (s := state()).get('text') == '你好'
                            and any(event['type'] == 'input' and event['data'] == '你好' and event['trusted']
                                    for event in s['events'])
                            and any(event['type'] == 'compositionend' and event['data'] == '你好'
                                    for event in s['events']) else None),
                    'Electron receives a confirmed Chinese commit')
    desk.send('key', 'ctrl+space', 'x')
    wait(lambda: state().get('text') == '你好x', 'Electron returns to Latin')
    assert desk.window(title)['id'] == window['id']
    record('Fcitx preedit and confirmed Chinese reach the application before returning to Latin',
           backend=backend, frontend='Fcitx D-Bus' if backend == 'x11' else 'text-input-v3',
           preedit_events=preedit['events'], final_events=accepted['events'])


def exercise_clipboard(desk, electron, client, result, record):
    title = 'org.luma.ElectronProbe.wayland'
    target, state = open_probe(desk, electron, 'wayland', title)
    result['electron'] = {key: state()['versions'][key] for key in ('electron', 'chrome', 'node')}
    result['electron']['app_id'] = target['app_id']
    assert target['app_id'] == title
    producer = wait(lambda: desk.window('Luma Selection Probe'), 'the Wayland source window maps')
    original = 'ascii'
    preferred = desk.run/'preferred-text'
    alternate = desk.run/'alternate-text'
    checks = result['paste_cases'] = []

    for primary, backup in (
        ('Preferred clipboard text', '备用文本'),
        ('', '备用文本'),
        ('', '用于验证 Electron 的长剪贴板文本。' * 3000),
    ):
        preferred.write_text(primary, encoding='utf-8')
        alternate.write_text(backup, encoding='utf-8')
        activate_window(desk.control, desk.run, producer['id'], desk.send)
        before = client.wait(lambda value: value if value['keyboard_focus'] else None, 'source has focus')
        desk.send('key', 'Tab')
        client.wait(lambda value: value['input_serial'] != before['input_serial'], 'source receives a real key')
        client.command('hold-send', UTF8)
        generation = client.command('offer', UTF8, preferred, PLAIN, alternate,
                                    'application/x-luma-sensitive', preferred)['source']['generation']
        client.command('sync')

        def transfers():
            return [row for row in client.state()['send']['transfers']
                    if row['source_generation'] == generation]

        focus_editor(desk, title, state)
        clear_editor(desk, state)
        desk.send('key', *original)
        wait(lambda: state().get('text') == original, 'the Electron editor receives the original text')
        desk.send('key', 'ctrl+a')
        wait(lambda: (editor := state()).get('selectionStart') == 0
             and editor.get('selectionEnd') == len(original), 'the full original text is selected')
        assert not transfers()
        desk.send('key', 'ctrl+v')
        client.wait(lambda _: any(row['mime'] == UTF8 and row['active'] for row in transfers()),
                    'Electron makes a real read of the preferred format', 3)
        assert not any(row['mime'] == PLAIN for row in transfers())
        client.command('resume-send')
        expected = primary or backup
        try:
            observed = wait(lambda: s if (s := state()).get('text') == expected else None,
                            'the original Electron window receives the expected paste', 3)
        except AssertionError:
            observed = state()
        assert desk.window(title)['id'] == target['id']
        delivered = observed.get('text', '')
        def fallback_sizes():
            return [row['bytes'] for row in transfers() if row['mime'] == PLAIN and row['done']]

        if delivered == expected and not primary:
            client.wait(lambda _: len(backup.encode()) in fallback_sizes(),
                        'the alternate producer confirms the complete text')
        sizes = fallback_sizes()
        passed = delivered == expected and (
            len(backup.encode()) in sizes if not primary else not any(row['mime'] == PLAIN for row in transfers()))
        checks.append(dict(preferred_bytes=len(primary.encode()), alternate_bytes=len(backup.encode()),
                           alternate_transfers=sizes, editor_bytes=len(delivered.encode()), passed=passed))
        if passed:
            assert any(event['type'] == 'input' and event['trusted'] for event in observed['events'])
            record('Electron pastes the complete chosen plain text representation',
                   backend='wayland', bytes=len(expected.encode()), alternate=not primary)
    assert all(check['passed'] for check in checks), checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('electron', type=Path, help='path to the Linux Electron executable')
    parser.add_argument('--remote', action='store_true', help='send actions through authenticated RFB')
    parser.add_argument('--backend', choices=('wayland', 'x11', 'both'), default='both')
    parser.add_argument('--clipboard-alternate', action='store_true',
                        help='exercise sensitive clipboard formats in a real Wayland Electron editor')
    parser.add_argument('--latin-only', action='store_true',
                        help='check physical Latin keys in Wayland Electron with the input method disabled')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    args = parser.parse_args()
    if args.clipboard_alternate and args.backend != 'wayland':
        parser.error('--clipboard-alternate requires --backend wayland')
    if args.latin_only and (args.backend != 'wayland' or args.clipboard_alternate):
        parser.error('--latin-only requires --backend wayland without --clipboard-alternate')
    electron = args.electron.resolve(strict=True)
    prefix = 'electron-clipboard-' if args.clipboard_alternate else 'electron-ime-'
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    identities = [path_identity(path) for path in references]
    with electron.open('rb') as stream:
        binary_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
    ime = not (args.clipboard_alternate or args.latin_only)
    result = dict(passed=False, checks=[], remote=args.remote, ime=ime, electron_sha256=binary_sha256,
                  profile=args.profile, source_sha256={
        str(file.relative_to(ROOT)): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in (PROBE, Path(__file__).resolve(), ROOT/'scripts/run-session.py',
                     ROOT/'crates/luma-compositor/src/xwayland.rs',
                     ROOT/'scripts/validation_dock.py', ROOT/'scripts/fcitx_gtk4_runtime.py')
    })
    product, launch = ROOT, SUPPORT['launch']
    if args.installed_bundle:
        product, bundle, launch = SUPPORT['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, details.get('backend', ''), flush=True)

    try:
        args_session = ('--profile', args.profile)
        if ime:
            args_session += ('--with-ime', '--with-x11', '--with-x11-ime')
        with launch(run, home, None, remote=args.remote, demo=not args.clipboard_alternate,
                    extra_args=args_session,
                    extra_env={'LUMA_IME_WAYLAND_DEBUG': 'client'}) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                peer = RemoteInput(session, run, control) if args.remote else None
                try:
                    desktop = Desktop(run, session, control, peer)
                    if args.clipboard_alternate:
                        binary = build_client(base/'build')
                        with SelectionFixture(binary, session, run) as client:
                            exercise_clipboard(desktop, electron, client, result, record)
                    else:
                        for backend in ('wayland', 'x11') if args.backend == 'both' else (args.backend,):
                            exercise(desktop, electron, backend, record, product, ime=ime)
                finally:
                    if peer is not None:
                        assert peer.close(control)['phase'] == 'fenced'
        assert process.returncode == 0 and identities == [path_identity(path) for path in references]
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
