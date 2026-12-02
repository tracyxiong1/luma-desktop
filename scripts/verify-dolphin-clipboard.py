#!/usr/bin/env python3
"""Paste local files both ways between Files and a real Thunar or Dolphin window."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sysconfig
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS = APPLICATION['helpers']


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def item_content(path):
    if path.is_symlink():
        return 'link', hashlib.sha256(os.fsencode(path.readlink())).hexdigest()
    if path.is_dir():
        return 'directory', digest(path/'nested.txt')
    return 'file', digest(path)


@contextmanager
def launch_peer(peer, backend, runtime, session, home, folder, report):
    prefix = runtime/'usr'
    binary = prefix/'bin'/peer
    libraries = prefix/'lib'/sysconfig.get_config_var('MULTIARCH')
    private = {key: report/name for key, name in (
        ('XDG_CONFIG_HOME', 'config'), ('XDG_CACHE_HOME', 'cache'), ('XDG_DATA_HOME', 'data'))}
    for directory in private.values():
        directory.mkdir(mode=0o700)
    env = {key: str(path) for key, path in private.items()}
    env.update(
        HOME=str(home), LANG='C.UTF-8',
        XDG_RUNTIME_DIR=session['runtime'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
        DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={session['runtime']}/unused-system-bus",
    )
    if backend == 'wayland':
        env['WAYLAND_DISPLAY'] = session['wayland_display']
    else:
        env.update(DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    if peer == 'dolphin':
        (private['XDG_CONFIG_HOME']/'baloofilerc').write_text('[Basic Settings]\nIndexing-Enabled=false\n')
        env.update(QT_QPA_PLATFORM='xcb', XDG_CONFIG_DIRS=str(runtime/'etc/xdg'),
                   XDG_DATA_DIRS=f'{prefix}/share:/usr/share', LD_LIBRARY_PATH=str(libraries),
                   QT_PLUGIN_PATH=str(libraries/'qt5/plugins'), PATH=f'{prefix}/bin:{libraries}/libexec/kf5:/usr/bin:/bin')
        arguments = ('--new-window', folder)
    else:
        env.update(GDK_BACKEND=backend, GSETTINGS_BACKEND='memory', PATH='/usr/bin:/bin')
        arguments = (folder,)
    version = subprocess.run([binary, '--version'], env=env, capture_output=True, text=True, check=True, timeout=8)
    with (report/f'{peer}.log').open('wb') as log:
        process = subprocess.Popen([binary, *arguments], cwd=home, env=env,
                                   stdout=log, stderr=log, start_new_session=True)
        try:
            yield process, version.stdout.strip()
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)


def exercise(desk, home, report, peer, backend, runtime, record, *, reconnect_after_copy=False):
    peer_name = peer.title()
    platform = 'Wayland' if backend == 'wayland' else 'XWayland'
    scenarios = (
        (f'{peer}-cut', 'files-target', 'move'), (f'{peer}-copy', 'files-target', 'copy'),
        ('files-cut', f'{peer}-target', 'move'), ('files-copy', f'{peer}-target', 'copy'),
    )
    for name in {folder for source, target, _ in scenarios for folder in (source, target)}:
        (home/name).mkdir()
    for source, _, _ in scenarios:
        folder = home/source
        first = folder/f'{source} #%.txt'
        first.write_bytes(b'clipboard bytes\0' + source.encode())
        if peer == 'thunar':
            (folder/f'{source} ＃é 中文.txt').write_bytes(b'Unicode fixture\0' + source.encode())
            nested = folder/f'{source} directory'
            nested.mkdir()
            (nested/'nested.txt').write_bytes(b'nested content\0' + source.encode())
            (folder/f'{source} relative link').symlink_to(first.name)
    files = desk.open_app('Files', APPLICATION['FILES'])
    APPLICATION['expect_tabs'](desk.run, [home], 0)

    def activate(window):
        activate_window_menu(desk.control, desk.run, window, desk.send)

    def files_state():
        return APPLICATION['files_state'](desk.run, 1)

    def files_folder(folder):
        activate(files['id'])
        APPLICATION['navigate'](desk, folder)
        APPLICATION['expect_tabs'](desk.run, [folder], 0)
        wait(lambda: (state := files_state())['ui']['listingFocused'] and not state['busy'],
             'Files has finished loading the requested list and the list has focus')

    def clipboard_generation():
        return desk.control.request('metrics')['clipboard_generation']

    def reconnect(generation):
        previous = desk.remote
        retired = previous.close(desk.control)
        assert retired['phase'] == 'fenced'
        assert clipboard_generation() == generation
        desk.remote = RemoteInput(desk.session, desk.run, desk.control, cookie=previous.cookie)
        assert desk.remote.lease != previous.lease
        assert clipboard_generation() == generation
        return dict(generation=generation, terminal=retired['terminal_count'], old_lease_retired=True)

    with launch_peer(peer, backend, runtime, desk.session, home, home/f'{peer}-cut', report) as (process, version):
        def mapped():
            assert process.poll() is None, process.returncode
            return next((w for w in desk.state()['windows'] if w['pid'] == process.pid and w['mapped']
                         and w['backend'] == backend and w['buffer'] and w['role'] == 'application'), None)

        window = wait(mapped, f'the actual {peer_name} process maps a rendered {platform} window', 18)
        peer_id = window['id']
        executable = (runtime/'usr/bin'/peer).resolve()
        assert Path('/proc', str(process.pid), 'exe').resolve() == executable
        record(f'{peer_name} presents a real {platform} window', version=version.splitlines()[0], backend=window['backend'],
               window=peer_id, executable_sha256=digest(executable))

        def peer_folder(folder):
            title = f'{folder.name} — Dolphin' if peer == 'dolphin' else f'{folder.name} - Thunar'

            def folder_active():
                return next((w for w in desk.state()['windows']
                             if w['id'] == peer_id and w['active'] and w['title'] == title), None)

            activate(peer_id)
            if not folder_active():
                desk.send('key', 'ctrl+l', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', str(folder))
                desk.send('key', 'Return')
            window = wait(folder_active, f'{peer_name} presents the requested folder in the same window')
            # Click the empty lower corner of the file pane to leave location editing.
            desk.click(window, dict(x=window['width']*.82, y=window['height']*.73, width=1, height=1))

        for source, target, operation in scenarios:
            incoming, output = home/source, home/target
            originals = {path: (item_content(path), path.lstat().st_ino) for path in sorted(incoming.iterdir())}
            from_peer = source.startswith(f'{peer}-')
            source_folder, target_folder = (peer_folder, files_folder) if from_peer else (files_folder, peer_folder)
            source_folder(incoming)
            before = clipboard_generation()
            desk.send('key', 'ctrl+a', 'ctrl+x' if operation == 'move' else 'ctrl+c')
            generation = wait(lambda: current if (current := clipboard_generation()) > before else None,
                              'the real Cut or Copy shortcut publishes a selection')
            connection = reconnect(generation) if reconnect_after_copy else None
            target_folder(output)
            assert clipboard_generation() == generation, 'navigation changed the clipboard selection'
            previous = {item['id'] for item in files_state()['batches']} if from_peer else set()
            desk.send('key', 'ctrl+v')
            details = {'operation': operation}
            if connection:
                details['reconnect'] = connection
            if from_peer:
                batch = wait(lambda: next((b for b in files_state()['batches'] if b['id'] not in previous
                                          and b['state'] in ('completed', 'failed')), None),
                             f'Files finishes a batch from the {peer_name} clipboard')
                assert batch['operation'] == operation and batch['counts'] == {'completed': len(originals)}, batch
                details['batch'] = batch['id']
            artifacts = {}
            for path, (content, inode) in originals.items():
                destination = output/path.name

                def placed():
                    try:
                        return item_content(destination) == content and (operation == 'copy' or not os.path.lexists(path))
                    except (FileNotFoundError, NotADirectoryError):
                        return False

                wait(placed, f'{path.name} is pasted into {target} by the original window', 14)
                source_remains = os.path.lexists(path)
                preserves_inode = destination.lstat().st_ino == inode
                assert source_remains == (operation == 'copy') and preserves_inode == (operation == 'move')
                artifacts[path.name] = dict(kind=content[0], source_remains=source_remains,
                                            preserves_inode=preserves_inode, destination_sha256=content[1])
            record(f'{source} to {target}', artifacts=artifacts, **details)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dolphin-root', type=Path, default=Path('/'), help='system or unpacked package root for Dolphin')
    parser.add_argument('--peer', choices=('dolphin', 'thunar'), default='dolphin')
    parser.add_argument('--thunar-wayland', action='store_true', help='run the installed Thunar directly on Wayland')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--reconnect-after-copy', action='store_true',
                        help='retire and replace the authenticated input connection between copy or cut and paste')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.thunar_wayland and args.peer != 'thunar':
        parser.error('--thunar-wayland requires --peer thunar')
    if args.reconnect_after_copy and not args.remote_input:
        parser.error('--reconnect-after-copy requires --remote-input')
    backend = 'wayland' if args.thunar_wayland else 'x11'
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    runtime = args.dolphin_root.resolve() if args.peer == 'dolphin' else Path('/')
    if not (runtime/'usr/bin'/args.peer).is_file():
        parser.error(f'{args.peer.title()} was not found under {runtime}')
    report = Path(tempfile.mkdtemp(prefix=f'{args.peer}-clipboard-', dir=ROOT/'.local/verification'))
    home, run = report/'home', report/'session'
    home.mkdir(mode=0o700)
    print(report, flush=True)
    result = dict(passed=False, checks=[], remote_input=args.remote_input, backend=backend,
                  reconnect_after_copy=args.reconnect_after_copy,
                  verifier_sha256=digest(Path(__file__)))
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    profile = bundle['profile'] if bundle else 'release'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = list(map(path_identity, references))

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, details, flush=True)

    try:
        flags = ('--profile', profile) if args.thunar_wayland else ('--with-x11', '--profile', profile)
        with launch(run, home, report/'profile', demo=False, remote=args.remote_input,
                    extra_args=flags) as (_, session):
            pid = session['compositor_pid']
            assert Path('/proc', str(pid), 'exe').resolve() == product/'target'/profile/'luma-compositor'
            result['core'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = HELPERS.Desktop(run, session, control, remote)
                try:
                    exercise(desk, home, report, args.peer, backend, runtime, record,
                             reconnect_after_copy=args.reconnect_after_copy)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert list(map(path_identity, references)) == identities
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        result['reference_display_unchanged'] = list(map(path_identity, references)) == identities
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
