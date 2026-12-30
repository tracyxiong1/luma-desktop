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


def probe(run, root):
    # Load the packaged verifier and bindings, with no checkout or build venv.
    subprocess.run([root/'.local/venv/bin/python', '-EBs', '-c', """
import json
from pathlib import Path
import runpy
import sys
from control_client import ControlClient
from validation_remote import RemoteInput

run = Path(sys.argv[1])
session = json.loads((run/'session.json').read_text())
strip = runpy.run_path('verify-menu-bar-material.py')['remote_strip']
with ControlClient(session['runtime']) as control:
    remote = RemoteInput(session, run, control)
    try:
        image = strip(remote, 0, remote.handshake['width'], 64)
        if not any(high - low > 20 for low, high in image.getextrema()):
            sys.exit('No desktop content in the RFB frame')
    finally:
        remote.close(control)
""", run], cwd=root/'scripts', check=True, timeout=45)


def exercise(root, installer):
    process = subprocess.Popen([COMMAND, 'start', '--clipboard', '--files'], start_new_session=True)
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
        executable = root/'target/release/luma-compositor'
        check(Path(f"/proc/{session['compositor_pid']}/exe").samefile(executable), 'Wrong binary running')
        with executable.open('rb') as stream:
            check(hashlib.file_digest(stream, 'sha256').hexdigest() == session['compositor_build']['sha256'],
                  'Unexpected desktop build')
        check((run/'remote-url').stat().st_mode & 0o777 == 0o600, 'Session link must be private')
        probe(run, root)
        # Re-install while this desktop is live, then reconnect. Never
        # surface a private session link, browser profile or raw log in CI.
        selection = (STORE/'selection.json').read_bytes()
        identity = root.stat().st_ino
        subprocess.run(installer, check=True, timeout=180)
        check((STORE/'selection.json').read_bytes() == selection and root.stat().st_ino == identity,
              'Reinstall changed the selection or replaced the active bundle')
        probe(run, root)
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
    # Use exactly the terminal command from the installed desktop. Even
    # system images without Python GTK bindings must load the VTE widget.
    subprocess.run(['/usr/bin/python3', '-EBs', '-c', """
import os
import subprocess
from terminal_session import vte_command
subprocess.run([*vte_command(os.environ), '--help'], check=True, stdout=subprocess.DEVNULL)
"""], cwd=root/'scripts', check=True, timeout=15)
    exercise(root, installer)
    print(f'Passed unprivileged install, live frame, reinstall, reconnect and shutdown for {tag} ({commit})')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('directory', type=Path)
    parser.add_argument('tag')
    parser.add_argument('commit')
    parser.add_argument('--host', action='store_true', help='allow build tools on a maintainer workstation')
    main(**vars(parser.parse_args()))
