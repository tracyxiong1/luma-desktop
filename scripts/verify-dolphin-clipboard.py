#!/usr/bin/env python3
"""Paste local files both ways between Files and an actual XWayland Dolphin."""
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


@contextmanager
def launch_dolphin(runtime, session, home, folder, report):
    prefix = runtime/'usr'
    binary = prefix/'bin/dolphin'
    libraries = prefix/'lib'/sysconfig.get_config_var('MULTIARCH')
    private = {key: report/name for key, name in (
        ('XDG_CONFIG_HOME', 'config'), ('XDG_CACHE_HOME', 'cache'), ('XDG_DATA_HOME', 'data'))}
    for directory in private.values():
        directory.mkdir(mode=0o700)
    (private['XDG_CONFIG_HOME']/'baloofilerc').write_text('[Basic Settings]\nIndexing-Enabled=false\n')
    env = {key: str(path) for key, path in private.items()}
    env.update(
        HOME=str(home), LANG='C.UTF-8', QT_QPA_PLATFORM='xcb',
        DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'],
        XDG_RUNTIME_DIR=session['runtime'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
        DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={session['runtime']}/unused-system-bus",
        XDG_CONFIG_DIRS=str(runtime/'etc/xdg'), XDG_DATA_DIRS=f'{prefix}/share:/usr/share',
        LD_LIBRARY_PATH=str(libraries), QT_PLUGIN_PATH=str(libraries/'qt5/plugins'),
        PATH=f'{prefix}/bin:{libraries}/libexec/kf5:/usr/bin:/bin',
    )
    version = subprocess.run([binary, '--version'], env=env, capture_output=True, text=True, check=True, timeout=8)
    with (report/'dolphin.log').open('wb') as log:
        process = subprocess.Popen([binary, '--new-window', folder], cwd=home, env=env,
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


def exercise(desk, home, report, runtime, record):
    scenarios = (
        ('dolphin-cut', 'files-target', 'move'), ('dolphin-copy', 'files-target', 'copy'),
        ('files-cut', 'dolphin-target', 'move'), ('files-copy', 'dolphin-target', 'copy'),
    )
    for name in {folder for source, target, _ in scenarios for folder in (source, target)}:
        (home/name).mkdir()
    for source, _, _ in scenarios:
        (home/source/f'{source} #%.txt').write_bytes(b'clipboard bytes\0' + source.encode())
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

    with launch_dolphin(runtime, desk.session, home, home/'dolphin-cut', report) as (dolphin, version):
        def mapped():
            assert dolphin.poll() is None, dolphin.returncode
            return next((w for w in desk.state()['windows'] if w['pid'] == dolphin.pid and w['mapped']
                         and w['backend'] == 'x11' and w['buffer'] and w['role'] == 'application'), None)

        peer = wait(mapped, 'the actual Dolphin process maps a rendered XWayland window', 18)
        executable = (runtime/'usr/bin/dolphin').resolve()
        assert Path('/proc', str(dolphin.pid), 'exe').resolve() == executable
        record('Dolphin presents a real XWayland window', version=version, backend=peer['backend'],
               window=peer['id'], executable_sha256=digest(executable))

        def dolphin_folder(folder):
            def folder_active():
                return next((w for w in desk.state()['windows']
                             if w['id'] == peer['id'] and w['active'] and w['title'] == f'{folder.name} — Dolphin'), None)

            activate(peer['id'])
            if not folder_active():
                desk.send('key', 'ctrl+l', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', str(folder))
                desk.send('key', 'Return')
            window = wait(folder_active, 'Dolphin presents the requested folder in the same window')
            # Click the empty lower corner of the file pane to leave location editing.
            desk.click(window, dict(x=window['width']*.82, y=window['height']*.73, width=1, height=1))

        for source, target, operation in scenarios:
            incoming, output = home/source, home/target
            path = incoming/f'{source} #%.txt'
            data, inode = path.read_bytes(), path.stat().st_ino
            from_dolphin = source.startswith('dolphin-')
            source_folder, target_folder = (dolphin_folder, files_folder) if from_dolphin else (files_folder, dolphin_folder)
            source_folder(incoming)
            before = clipboard_generation()
            desk.send('key', 'ctrl+a', 'ctrl+x' if operation == 'move' else 'ctrl+c')
            wait(lambda: clipboard_generation() > before, 'the real Cut or Copy shortcut publishes a selection')
            target_folder(output)
            previous = {item['id'] for item in files_state()['batches']} if from_dolphin else set()
            desk.send('key', 'ctrl+v')
            details = {'operation': operation}
            if from_dolphin:
                batch = wait(lambda: next((b for b in files_state()['batches'] if b['id'] not in previous
                                          and b['state'] in ('completed', 'failed')), None),
                             'Files finishes a batch from the Dolphin clipboard')
                assert batch['operation'] == operation and batch['counts'] == {'completed': 1}, batch
                details['batch'] = batch['id']
            destination = output/path.name
            wait(lambda: destination.is_file() and (operation == 'copy' or not path.exists()),
                 f'{source} is pasted into {target} by the original window', 14)
            assert destination.read_bytes() == data
            assert path.exists() == (operation == 'copy')
            assert (destination.stat().st_ino == inode) == (operation == 'move')
            record(f'{source} to {target}', source_remains=path.exists(), preserves_inode=destination.stat().st_ino == inode,
                   destination_sha256=digest(destination), **details)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dolphin-root', type=Path, default=Path('/'), help='system or unpacked package root for Dolphin')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    runtime = args.dolphin_root.resolve()
    if not (runtime/'usr/bin/dolphin').is_file():
        parser.error('Dolphin was not found under --dolphin-root')
    report = Path(tempfile.mkdtemp(prefix='dolphin-clipboard-', dir=ROOT/'.local/verification'))
    home, run = report/'home', report/'session'
    home.mkdir(mode=0o700)
    print(report, flush=True)
    result = dict(passed=False, checks=[], remote_input=args.remote_input, verifier_sha256=digest(Path(__file__)))
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    profile = bundle['profile'] if bundle else 'release'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = list(map(path_identity, references))

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, details, flush=True)

    try:
        with launch(run, home, report/'profile', demo=False, remote=args.remote_input,
                    extra_args=('--with-x11', '--profile', profile)) as (_, session):
            pid = session['compositor_pid']
            assert Path('/proc', str(pid), 'exe').resolve() == product/'target'/profile/'luma-compositor'
            result['core'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), home, report, runtime, record)
                finally:
                    if remote:
                        remote.close(control)
        assert list(map(path_identity, references)) == identities
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
