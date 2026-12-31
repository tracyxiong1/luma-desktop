"""Run one private, headless preview per checkout and address only its own supervisor."""
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import time

from dev_runtime import environment
from dev_workspace import private, remove_tree
from session_owner import matches_owner


def session_dir(preview):
    # Never recycle an old collaboration path after a stop/start.
    if preview.is_symlink():
        raise ValueError('Expected a private preview directory.')
    runs = list(preview.glob('session-*'))
    if len(runs) > 1 or runs and (runs[0].is_symlink() or not runs[0].is_dir()):
        raise RuntimeError('Cannot identify the preview session safely.')
    return runs[0] if runs else None


def read_session(preview):
    run = session_dir(preview)
    if run is None:
        return None
    try:
        session = json.loads((run/'session.json').read_text())
    except FileNotFoundError:
        return None
    if (not isinstance(session, dict) or type(session.get('session_pid')) is not int
            or session['session_pid'] <= 0 or not isinstance(session.get('session_status'), str)):
        raise ValueError('Invalid preview session metadata.')
    return session


def owns(preview, session):
    process = Path('/proc')/str(session['session_pid'])
    if not matches_owner(process, session):
        return False
    try:
        argv = (process/'cmdline').read_bytes().split(b'\0')
        run = session_dir(preview)
        return (run is not None and (process/'cwd').readlink() == preview/'source'
                and (argv[1:2] == [b'scripts/run-session.py']
                     or argv[1:3] == [b'scripts/session_entry.py', b'scripts/run-session.py'])
                and argv[argv.index(b'--output-dir')+1] == os.fsencode(run))
    except (OSError, ValueError, IndexError):
        return False


def describe(preview):
    session = read_session(preview)
    if not session:
        print('No ready preview in this worktree.')
        return
    if not owns(preview, session):
        print('Preview stopped.' if session['session_status'] == 'stopped' else 'Preview owner unavailable.')
        return
    print(f"Preview {session['session_status']} · viewer {session.get('remote_status', 'unknown')}")
    run = session_dir(preview)
    print(f"Session: {run}")
    if session.get('remote_status') == 'running':
        print(f"Private link file (do not share): {run/'remote-url'}")


def collaborate(preview, stdio, leases):
    session = read_session(preview)
    if not session or not owns(preview, session):
        raise RuntimeError('Start a preview in this worktree first.')
    command = [preview/'source/luma', 'collaborate', session_dir(preview)]
    if stdio:
        command.append('--stdio')
    return subprocess.run(command, env=environment(), pass_fds=leases).returncode


def stop(preview):
    session = read_session(preview)
    if not session or session['session_status'] in ('failed', 'stopped'):
        print('No running preview in this worktree.')
        return
    owner = os.pidfd_open(session['session_pid'])
    try:
        if not owns(preview, session):
            raise RuntimeError('The preview owner has changed. No signal sent.')
        signal.pidfd_send_signal(owner, signal.SIGTERM)
        exited = select.poll()
        exited.register(owner, select.POLLIN)
        if not exited.poll(30000):
            raise RuntimeError('Preview has not exited yet. Check ./luma dev status.')
    finally:
        os.close(owner)
    print('Preview stopped.')


def discard_preview(preview):
    # Called only while holding this worktree's exclusive preview lease.
    session = read_session(preview)
    if session and owns(preview, session):
        raise RuntimeError('Stop the preview first with ./luma dev stop.')
    run = session_dir(preview)
    transfers = run/'remote-files' if run else None
    if transfers and (transfers.is_symlink() or transfers.exists() and any(
            item.is_symlink() or not item.is_dir() or any(item.iterdir()) for item in transfers.iterdir())):
        raise RuntimeError(f'Move your transfer files out of {transfers} before cleaning or restarting.')
    remove_tree(preview)


def start(workspace, preview, leases, options):
    root = preview/'source'
    run = preview/('session-' + secrets.token_hex(8))
    state = private(workspace.state)
    env = dict(environment(), HOME=str(private(state/'home')))
    command = [root/'scripts/run-session.sh', '--direct-desktop', '--session-profile', state/'profile',
               '--output-dir', run, *options]
    log = preview/'launcher.log'
    with log.open('xb') as stream:
        child = subprocess.Popen(command, cwd=root, env=env, pass_fds=leases, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while child.poll() is None and time.monotonic() < deadline:
            session = read_session(preview)
            if (session and session.get('session_pid') == child.pid and session.get('shell_status') == 'running'
                    and session.get('remote_status') == 'running' and (run/'remote-url').is_file()
                    and owns(preview, session)):
                describe(preview)
                return
            time.sleep(.1)
        raise RuntimeError(f'Preview failed to start. Inspect the private log at {log}')
    except BaseException:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=30)
        raise
