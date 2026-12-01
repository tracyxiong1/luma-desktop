#!/usr/bin/env python3
"""Resume a real watchdog peer while the supervisor collects its final sample."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput
from validation_shell_supervision import note_input, presented_shell


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))

# Hold the real sampler after it captures the stalled peer. Peek without
# consuming the real pending watchdog reply when the test resumes the peer.
SUPERVISOR = """
import json
from pathlib import Path
import runpy
import select
import socket
import sys
import time

source, role, directory = sys.argv[1:4]
del sys.argv[1:4]
source, directory = Path(source), Path(directory)
sys.path.insert(0, str(source.parent))
main = runpy.run_path(str(source))['main']
scope = main.__globals__
supervisor_code = scope['launch_generation'].__code__
original = scope['stalled_process_sample']
samples = 0

def capture(pid):
    global samples
    sample = original(pid)
    if sample.get('state') != 'T':
        return sample
    current = json.loads((directory/'session'/'session.json').read_text())
    key = 'shell_pid' if role == 'shell' else 'compositor_pid'
    if pid != current[key]:
        return sample
    samples += 1
    if samples != 2:
        return sample
    frame = sys._getframe(1)
    while frame.f_code != supervisor_code:
        frame = frame.f_back
    channel = frame.f_locals[role + '_health']
    pending = directory/'sampler-ready'
    pending.touch()
    if not select.select([channel], [], [], 6)[0]:
        raise RuntimeError('The resumed watchdog peer did not answer during the held sample')
    response = channel.recv(2, socket.MSG_PEEK)
    payload = dict(pid=pid, sample=sample, reply=response.decode(), observed_ns=time.monotonic_ns())
    temporary = directory/'reply.tmp'
    temporary.write_text(json.dumps(payload))
    temporary.replace(directory/'reply.json')
    return sample

scope['stalled_process_sample'] = capture
sys.exit(main())
"""


def exercise(desk, base, result):
    run, initial = desk.run, desk.session
    control = desk.control
    wait(lambda: presented_shell(control, run), 'original Shell panels')
    original = wait(lambda: desk.window('org.luma.Probe'), 'original Notes')
    desk.click(original, dict(x=120, y=180, width=30, height=20))
    _, write = note_input(run, initial, control, desk.send)
    write('before-sampling')

    key = 'shell_pid' if result['role'] == 'shell' else 'compositor_pid'
    pid = initial[key]
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        wait(lambda: (base/'sampler-ready').is_file(), 'final sample of the stopped probe', 13)
        signal.pidfd_send_signal(descriptor, signal.SIGCONT)
        evidence = wait(lambda: SESSION['read'](base/'reply.json'), 'real reply queued during the sample')
        result['queued_reply'] = evidence
        assert evidence['pid'] == pid and evidence['reply'] == 'A', evidence
        result['checks'].append('the resumed peer replies before the final sampler returns')

        # Leave the original peers running through another full probe interval.
        time.sleep(1.5)
        state = result['after_sample'] = SESSION['read'](run/'session.json')
        assert state['session_status'] == 'running' and state['session_failure'] is None, state.get('session_failure')
        assert state['shell_last_exit'] is None and state['shell_restarts'] == 0, state['shell_last_exit']
        assert (state['shell_pid'], state['compositor_pid']) == (initial['shell_pid'], initial['compositor_pid'])
        assert presented_shell(control, run)
        write('-recovered')
        if desk.remote:
            lease = control.request('remote_input_status')['remote_input']
            assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
        result['checks'].append('the original compositor, Shell panels and Notes input survive the deadline')
    finally:
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGCONT)
        except ProcessLookupError:
            pass
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=('shell', 'core'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='watchdog-sample-reply-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    source = ROOT/'scripts/run-session.py'
    launcher = ['/usr/bin/python3', '-B', '-c', SUPERVISOR, str(source), args.role, str(base)]
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = list(map(path_identity, reference))
    result = dict(passed=False, role=args.role, remote_input=args.remote_input, checks=[],
                  source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    try:
        with SESSION['launch'](run, home, None, remote=args.remote_input, launcher=launcher,
                               extra_args=('--profile', 'release')) as (process, current):
            with ControlClient(current['runtime']) as control:
                remote = RemoteInput(current, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, current, control, remote)
                    exercise(desk, base, result)
                finally:
                    if remote:
                        remote.socket.close()
        assert process.returncode == 0
        assert reference_before == list(map(path_identity, reference))
        result['checks'].append('the isolated session cleans up and the reference display stays intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
