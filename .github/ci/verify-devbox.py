"""Exercise the tested or published installer in an empty, unprivileged HOME."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

HOME = Path.home()
COMMAND = HOME/'.local/bin/luma'
STORE = HOME/'.local/share/luma-desktop/devbox'


def check(condition, message):
    if not condition:
        sys.exit(message)


def probe(run, root, terminal_pid=None):
    # Load the packaged verifier and bindings, with no checkout or build venv.
    result = subprocess.run([root/'.local/venv/bin/python', '-EBs', '-c', """
import json
from pathlib import Path
import runpy
import sys
from control_client import ControlClient
from terminal_session import APP_ID, VTE_LIBRARY
from validation import wait
from validation_remote import RemoteInput

run = Path(sys.argv[1])
previous = int(sys.argv[2])
session = json.loads((run/'session.json').read_text())
strip = runpy.run_path('verify-menu-bar-material.py')['remote_strip']
Desktop = runpy.run_path('verify-session-profile.py')['Desktop']
with ControlClient(session['runtime']) as control:
    remote = RemoteInput(session, run, control)
    try:
        image = strip(remote, 0, remote.handshake['width'], 64)
        if not any(high - low > 20 for low, high in image.getextrema()):
            sys.exit(2)
        desk = Desktop(run, session, control, remote)
        desktop_id = 'org.luma.Terminal.desktop'
        if not previous:
            # Exercise the installed desktop entry, including GTK window construction.
            desk.request_app(desktop_id)

        def terminal():
            state = desk.state()
            owners = {app['id'] for app in state['applications']
                      if app['identity_source'] == 'session_launch' and app['desktop_id'] == desktop_id}
            return next((w['pid'] for w in state['windows'] if w['app_id'] == APP_ID and w['application'] in owners
                         and w['backend'] == 'wayland' and w['mapped'] and w['visible'] and w['buffer']
                         and (w['pid'] == previous if previous else w['active'])), None)

        try:
            pid = wait(terminal, 'the launched terminal window')
        except AssertionError:
            sys.exit(3)
        root = Path.cwd().parent
        maps = Path(f'/proc/{pid}/maps').read_text().splitlines()
        gi, = (root/'.local/compat/usr/lib/python3/dist-packages/gi').glob('_gi.*.so')
        for library in (root/VTE_LIBRARY, gi):
            path = library.resolve(strict=True)
            if not any('r-xp' in line and line.endswith(' ' + str(path)) for line in maps):
                sys.exit(4)
        print(pid)
    finally:
        remote.close(control)
""", run, str(terminal_pid or 0)], cwd=root/'scripts', capture_output=True, timeout=90)
    # Keep private session data and application diagnostics out of CI output.
    check(result.returncode != 2, 'No desktop content in the RFB frame')
    check(result.returncode != 3, 'The installed terminal did not survive reconnect' if terminal_pid
          else 'The installed terminal did not map')
    check(result.returncode != 4, 'The terminal did not load the bundled VTE and PyGObject libraries')
    check(result.returncode == 0 and result.stdout.strip().isdigit(), 'Installed desktop probe failed')
    return int(result.stdout)


def exercise(root, installer):
    # Starting outside a login shell must work on both the host and the minimal image.
    environment = os.environ.copy()
    environment.pop('SHELL', None)
    process = subprocess.Popen([COMMAND, 'start', '--clipboard', '--files'], env=environment, start_new_session=True)
    try:
        deadline = time.monotonic() + 90
        while True:
            check(process.poll() is None, 'The installed launcher exited before startup')
            check(time.monotonic() < deadline, 'Timed out waiting for the installed desktop')
            sessions = list((STORE/'runs').glob('*/session.json'))
            if len(sessions) == 1:
                session = json.loads(sessions[0].read_text())
                if session['shell_status'] == session['remote_status'] == 'running':
                    break
            time.sleep(.2)
        run = sessions[0].parent
        check(session['session_pid'] == process.pid and not session['shell_restarts'], 'Unexpected session')
        check(session['terminal_backend'] == 'vte', 'The installed session did not select VTE')
        executable = root/'target/release/luma-compositor'
        check(Path(f"/proc/{session['compositor_pid']}/exe").samefile(executable), 'Wrong binary running')
        with executable.open('rb') as stream:
            check(hashlib.file_digest(stream, 'sha256').hexdigest() == session['compositor_build']['sha256'],
                  'Unexpected desktop build')
        check((run/'remote-url').stat().st_mode & 0o777 == 0o600, 'Session link must be private')
        terminal_pid = probe(run, root)
        # Re-install while this desktop is live, then reconnect. Never
        # surface a private session link, browser profile or raw log in CI.
        selection = (STORE/'selection.json').read_bytes()
        identity = root.stat().st_ino
        subprocess.run(installer, check=True, timeout=180)
        check((STORE/'selection.json').read_bytes() == selection and root.stat().st_ino == identity,
              'Reinstall changed the selection or replaced the active bundle')
        probe(run, root, terminal_pid)
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
    check(json.loads(sessions[0].read_text())['session_status'] == 'stopped', 'Desktop did not stop')
    check(not Path(f'/proc/{terminal_pid}').exists(), 'The installed terminal outlived its desktop')
    check(not (run/'remote-url').exists(), 'Session link outlived the desktop')


def main(directory, tag, commit, host=False):
    check(os.getuid() and not STORE.exists(), 'Use an empty non-root HOME')
    if not host:
        for program in ('cargo', 'rustc', 'cc', 'c++', 'git', 'pip3'):
            check(not shutil.which(program), f'Unexpected build tool: {program}')
    installer = ['sh', directory/'install.sh', '--offline', directory]
    subprocess.run(installer, check=True, timeout=180)
    check(subprocess.check_output([COMMAND, '--version'], text=True).strip() == tag, 'Wrong version')
    root = STORE/'versions'/tag
    manifest = json.loads((root/'bundle.json').read_text())
    check(manifest['commit'] == commit and manifest['profile'] == 'release', 'Wrong source revision')
    check(manifest.get('terminal', {}).get('backend') == 'vte', 'Expected the VTE terminal runtime')
    exercise(root, installer)
    print(f'Passed unprivileged install, live frame, VTE terminal, reinstall, reconnect and shutdown for {tag} ({commit})')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('directory', type=Path)
    parser.add_argument('tag')
    parser.add_argument('commit')
    parser.add_argument('--host', action='store_true', help='allow build tools on a maintainer workstation')
    main(**vars(parser.parse_args()))
