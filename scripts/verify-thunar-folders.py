#!/usr/bin/env python3
"""Create, rename and browse a folder in the system Thunar on native Wayland."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

PEER = runpy.run_path(str(Path(__file__).with_name('verify-dolphin-clipboard.py')))
SESSION = PEER['HELPERS']


def exercise(desk, home, base, report):
    folder = home/'Projects'
    folder.mkdir()
    with ExitStack() as stack:
        binary = Path('/usr/bin/thunar').resolve()
        if report['launcher']:
            entry = Path('/usr/share/applications/thunar.desktop')
            report['entry_sha256'] = PEER['digest'](entry)
            version = subprocess.check_output(['dpkg-query', '-W', 'thunar'], text=True)
            desk.request_app(entry.name, query='thunar')
            launch = wait(lambda: next((row for row in SESSION.read(desk.run/'application-launches.json')
                                        if row['desktop_id'] == entry.name), None), 'Launcher starts Thunar')
            report['launch'] = launch
            pid = launch['pid']
        else:
            process, version = stack.enter_context(
                PEER['launch_peer']('thunar', 'wayland', Path('/'), desk.session, home, folder, base))
            pid = process.pid
        report.update(version=version.splitlines()[0], sha256=PEER['digest'](binary))

        def windows():
            current = [w for w in desk.state()['windows'] if w['pid'] == pid
                       and w['mapped'] and w['visible'] and w['backend'] == 'wayland' and w['buffer']]
            report['windows'] = [{key: w[key] for key in ('id', 'active', 'title', 'app_id')} for w in current]
            return current

        main = wait(lambda: next((w for w in windows() if w['role'] == 'application'), None),
                    'System Thunar maps a Wayland window', 20)
        assert Path(f'/proc/{pid}/exe').resolve(strict=True) == binary
        if report['launcher']:
            wait(lambda: any(row['desktop_id'] == entry.name and main['id'] in row['mapped_window_ids']
                             for row in desk.state()['applications']), 'The system desktop entry owns the window')
            wait(lambda: any(w['id'] == main['id'] and w['active'] for w in windows()), 'Thunar starts focused')
            report['steps'].append('Launcher opened ' + main['title'])
            desk.send('key', 'ctrl+l')
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', str(folder))
            desk.send('key', 'Return')
        elif not main['active']:
            activate_window_menu(desk.control, desk.run, main['id'], desk.send)

        def focused(path):
            wait(lambda: any(w['id'] == main['id'] and w['active'] and w['title'] == path.name + ' - Thunar'
                             for w in windows()), 'Thunar returns focus to ' + path.name)
            report['steps'].append(path.name)

        def edit(key, text, *, cancel=False):
            desk.send('key', key)
            dialog = wait(lambda: next((w for w in windows() if w['id'] != main['id'] and w['active']), None),
                          'Thunar opens a focused dialog for ' + key)
            report['steps'].append(dialog['title'])
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', text)
            desk.send('key', 'Escape' if cancel else 'Return')
            focused(folder)

        focused(folder)
        create = 'ctrl+shift+N' if desk.remote else 'ctrl+shift+n'
        edit(create, 'cancelled', cancel=True)
        assert not list(folder.iterdir())
        original, renamed = folder/'first draft', folder/'final draft'
        edit(create, original.name)
        wait(original.is_dir, 'Thunar creates the requested folder')
        inode = original.stat().st_ino
        desk.send('key', 'ctrl+a')
        edit('F2', renamed.name)
        wait(renamed.is_dir, 'Thunar renames the selected folder')
        assert list(folder.iterdir()) == [renamed] and renamed.stat().st_ino == inode
        report['renamed_inode'] = inode
        desk.send('key', 'ctrl+a', 'key', 'Return')
        focused(renamed)
        desk.send('key', 'alt+Up')
        focused(folder)
        desk.send('key', 'ctrl+w')
        wait(lambda: not any(w['id'] == main['id'] and w['mapped'] for w in desk.state()['windows']),
             'Thunar closes its main window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--launcher', action='store_true', help='search for the installed Thunar in Luma Launcher')
    args = parser.parse_args()
    root = PEER['ROOT']/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='thunar-folders-', dir=root))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir()
    report = dict(passed=False, steps=[], remote_input=args.remote_input, launcher=args.launcher)
    try:
        with SESSION.launch(run, home, base/'profile', demo=False, remote=args.remote_input,
                            extra_args=('--profile', 'release')) as (_, session), \
                ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION.Desktop(run, session, control, remote), home, base, report)
            finally:
                if remote:
                    remote.close(control)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
