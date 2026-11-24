#!/usr/bin/env python3
"""Verify Shell watchdog behavior when the supervisor misses observations."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput
from validation_shell_supervision import PROBE_TIMEOUT_NS, note_input, presented_shell


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def hold(pid, descriptor, seconds):
    signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
    try:
        state = Path('/proc', str(pid), 'stat')
        wait(lambda: state.read_text().rsplit(') ', 1)[1].startswith('T '), 'supervisor paused')
        time.sleep(seconds)
    finally:
        signal.pidfd_send_signal(descriptor, signal.SIGCONT)


def exercise(ready, manifest, desktop, run, initial, args, result):
    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    notes = wait(lambda: desktop.window('org.luma.Probe'), 'the original Notes window')
    desktop.click(notes, dict(x=120, y=180, width=30, height=20))
    _, write = note_input(run, initial, desktop.control, desktop.send)
    write('before-observation-gap')
    with ExitStack() as stack:
        shell = os.pidfd_open(initial['shell_pid'])
        supervisor = os.pidfd_open(initial['session_pid'])
        stack.callback(os.close, shell)
        stack.callback(os.close, supervisor)
        signal.pidfd_send_signal(shell, signal.SIGSTOP)
        try:
            path = Path('/proc', str(initial['shell_pid']), 'stat')
            wait(lambda: path.read_text().rsplit(') ', 1)[1].startswith('T '), 'original Shell paused')
            # Wait out one probe interval before suspending its observer.
            time.sleep(1.5)
            hold(initial['session_pid'], supervisor, 5.2)

            def transitioned():
                state = manifest()
                return state if state.get('shell_watchdog_observation_gap') or state['shell_last_exit'] else None

            def transitioned_after_exit():
                state = manifest()
                return state if state['shell_last_exit'] else None

            current = wait(transitioned, 'supervisor evaluates the pending Shell probe', 5)
            gap = current.get('shell_watchdog_observation_gap')
            result['after_supervisor_resumes'] = {key: current.get(key) for key in (
                'shell_pid', 'shell_ready_ns', 'shell_status', 'shell_last_exit', 'shell_watchdog_observation_gap')}
            if args.expect_baseline_timeout:
                exit_record = current['shell_last_exit']
                assert gap is None and exit_record['pid'] == initial['shell_pid']
                assert exit_record['reason'] == 'health_timeout' and exit_record['exit_code'] == -signal.SIGKILL
                record('the original Shell is killed at the first check after the observation gap')
                return
            assert current['shell_pid'] == initial['shell_pid'] and current['shell_last_exit'] is None
            assert gap['gap_ns'] >= PROBE_TIMEOUT_NS
            assert gap['observed_ns'] - gap['probe_sent_ns'] >= PROBE_TIMEOUT_NS
            assert gap['deadline_ns'] - gap['observed_ns'] == PROBE_TIMEOUT_NS
            record('the same outstanding probe gets one new observation window')

            if args.exhaust_grace:
                hold(initial['session_pid'], supervisor, 5.2)
                current = wait(transitioned_after_exit,
                               'stalled Shell is reaped after the one deferred deadline', 5)
                failure = current['shell_last_exit']
                assert failure['pid'] == initial['shell_pid'] and failure['reason'] == 'health_timeout'
                assert failure['detected_ns'] >= gap['deadline_ns']
                assert failure['observation_gap'] == gap and failure['probe_written']
                early, final = failure['early_process_sample'], failure['process_sample']
                assert early['state'] == final['state'] == 'T' and early['start_ticks'] == final['start_ticks']
                assert early['host_machine'] == final['host_machine'] == os.uname().machine
                assert (failure['probe_sent_ns'] < early['monotonic_ns'] <= early['collection_finished_ns']
                        < final['monotonic_ns'] <= final['collection_finished_ns'])
                result['exit_record'] = failure
                record('a second observer pause cannot renew the same probe again')
                record('the two samples belong to the stopped Shell and the probe that failed')
        finally:
            try:
                signal.pidfd_send_signal(shell, signal.SIGCONT)
            except ProcessLookupError:
                pass

    session, *_ = wait(lambda: ready(previous=initial['shell_pid'] if args.exhaust_grace else None),
                       'Shell control connection, Dock and menu bar are presented', 9)
    if not args.exhaust_grace:
        assert session['shell_pid'] == initial['shell_pid']
        assert session['shell_ready_ns'] == initial['shell_ready_ns'] and session['shell_restarts'] == 0
        # A subsequent probe must run after the original deadline while this Shell stays alive.
        time.sleep(5.2)
        assert ready()[0]['shell_pid'] == initial['shell_pid'] and manifest()['shell_last_exit'] is None
        record('a responding Shell keeps its original PID and presented panels')
    else:
        assert session['shell_restarts'] == 1
        record('a confirmed stall launches a replacement with both panels presented')

    assert session['compositor_pid'] == initial['compositor_pid']
    write('-recovered')
    if desktop.remote:
        active = desktop.control.request('remote_input_status')['remote_input']
        assert active['phase'] == 'active' and active['browser_lease'] == desktop.remote.lease
    record('the original Notes accepts input through the same session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--exhaust-grace', action='store_true')
    mode.add_argument('--expect-baseline-timeout', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()

    options = {'extra_args': ('--profile', 'release')}
    package = None
    if args.installed_bundle:
        from releasectl import Releases
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'),
                                                       '--store', store, 'launch', '--bundle', name, '--'])
    base = Path(tempfile.mkdtemp(prefix='shell-observation-gap-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = tuple(map(path_identity, reference))
    result = dict(passed=False, remote=args.remote_input, exhaust_grace=args.exhaust_grace,
                  baseline=args.expect_baseline_timeout, bundle_commit=package and package['commit'], checks=[])
    try:
        with SESSION['launch'](run, home, None, remote=args.remote_input, **options) as (_, initial):
            result['compositor_build'] = initial['compositor_build']
            with ControlClient(initial['runtime']) as control:
                remote = RemoteInput(initial, run, control) if args.remote_input else None
                try:
                    desktop = SESSION['Desktop'](run, initial, control, remote)
                    def ready(**kwargs):
                        return presented_shell(control, run, **kwargs)
                    initial, *_ = wait(ready, 'original Shell panels are presented', 8)
                    exercise(ready, lambda: SESSION['read'](run/'session.json'), desktop, run, initial, args, result)
                finally:
                    if remote:
                        remote.socket.close()
        assert before == tuple(map(path_identity, reference))
        if package:
            assert releases.validate(name)[1] == package
        result['checks'].append('the private session is removed and the reference display is intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
