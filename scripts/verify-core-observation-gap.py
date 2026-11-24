#!/usr/bin/env python3
"""Test Core liveness when the launcher's own observations stop for several seconds."""
import argparse
from contextlib import ExitStack
import hashlib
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


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PROBE_TIMEOUT_NS = 5_000_000_000


def pause(pid, fd):
    signal.pidfd_send_signal(fd, signal.SIGSTOP)
    path = Path('/proc', str(pid), 'stat')
    wait(lambda: path.read_text().rsplit(') ', 1)[1].startswith('T '), f'owned process {pid} is paused', 2)


def exercise(launcher, desktop, *, exhaust_grace, record):
    initial, run = desktop.session, desktop.run

    def state():
        return SESSION['read'](run/'session.json')

    notes = wait(lambda: desktop.window('org.luma.Probe'), 'the original Notes window')
    desktop.click(notes, dict(x=120, y=180, width=30, height=20))
    text = 'before-observation-gap'
    desktop.send('type', '--clearmodifiers', '--', text)
    input_log = run/'input.txt'
    wait(lambda: input_log.exists() and input_log.read_text() == text, 'the original Notes receives input')

    with ExitStack() as handles:
        core = os.pidfd_open(initial['compositor_pid'])
        supervisor = os.pidfd_open(initial['session_pid'])
        handles.callback(os.close, core)
        handles.callback(os.close, supervisor)
        pause(initial['compositor_pid'], core)
        try:
            # Give the watchdog time to send its next probe while the compositor
            # is stopped, then prevent the watchdog itself from observing it.
            time.sleep(1.3)
            pause(initial['session_pid'], supervisor)
            try:
                time.sleep(5.2)
            finally:
                signal.pidfd_send_signal(supervisor, signal.SIGCONT)

            def observed():
                current = state()
                return current if current.get('core_watchdog_observation_gap') or current.get('session_failure') else None

            current = wait(observed, 'the supervisor resumes and evaluates the pending probe', 4)
            assert current['session_status'] == 'running' and not current.get('session_failure'), current.get('session_failure')
            observation = current['core_watchdog_observation_gap']
            assert observation['gap_ns'] >= PROBE_TIMEOUT_NS
            assert observation['observed_ns'] - observation['probe_sent_ns'] >= PROBE_TIMEOUT_NS
            assert observation['deadline_ns'] - observation['observed_ns'] == PROBE_TIMEOUT_NS
            record('resuming the supervisor gives the unanswered probe one fresh observation window')

            if exhaust_grace:
                pause(initial['session_pid'], supervisor)
                try:
                    time.sleep(5.2)
                finally:
                    signal.pidfd_send_signal(supervisor, signal.SIGCONT)
                wait(lambda: state().get('session_failure'), 'the same probe reaches its final deadline', 4)
                failure = state()['session_failure']
                assert failure['reason'] == 'health_timeout' and failure['observation_gap'] == observation
                assert failure['detected_ns'] >= observation['deadline_ns']
                record('another supervisor pause cannot renew an unanswered probe a second time')
        finally:
            try:
                signal.pidfd_send_signal(core, signal.SIGCONT)
            except ProcessLookupError:
                pass

        if not exhaust_grace:
            assert desktop.window('org.luma.Probe')['id'] == notes['id']
            desktop.send('type', '--clearmodifiers', '--', '-recovered')
            wait(lambda: input_log.read_text() == text+'-recovered', 'input resumes in the same Notes')
            current = state()
            for field in ('compositor_pid', 'shell_pid', 'session_pid'):
                assert current[field] == initial[field]
            assert current['session_status'] == 'running' and not current.get('session_failure')
            if desktop.remote:
                active = desktop.control.request('remote_input_status')['remote_input']
                assert active['phase'] == 'active' and active['browser_lease'] == desktop.remote.lease
            record('the original compositor, window and active input recover before the new deadline')

            pause(initial['compositor_pid'], core)
            try:
                failure = wait(lambda: state().get('session_failure'), 'the regularly observed Core stall still expires', 9)
                assert failure['reason'] == 'health_timeout' and failure['observation_gap'] is None
                assert PROBE_TIMEOUT_NS <= failure['detected_ns'] - failure['probe_sent_ns'] < 7_000_000_000
                record('a regularly observed Core stall keeps the original timeout')
            finally:
                try:
                    signal.pidfd_send_signal(core, signal.SIGCONT)
                except ProcessLookupError:
                    pass

        wait(lambda: launcher.poll() is not None, 'the failed session retires', 20)
        terminal = state()
        assert terminal['session_status'] == 'failed'
        failure = terminal['session_failure']
        assert failure['exit_code'] == -signal.SIGKILL
        early, final = failure['early_process_sample'], failure['process_sample']
        assert early['state'] == final['state'] == 'T' and early['start_ticks'] == final['start_ticks']
        assert early['host_machine'] == final['host_machine'] == os.uname().machine
        assert (failure['probe_sent_ns'] < early['monotonic_ns'] <= early['collection_finished_ns']
                < final['monotonic_ns'] <= final['collection_finished_ns'])
        assert not Path(initial['runtime']).exists()
        record('the confirmed failure terminates the original Core and removes the private session')
        record('the two samples belong to the stopped Core and the probe that failed')
    return terminal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--exhaust-grace', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, launcher, package = ROOT, [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile], None
    if args.installed_bundle:
        from releasectl import Releases
        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, package = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        verify_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    base = Path(tempfile.mkdtemp(prefix='core-observation-gap-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]
    sources = ('scripts/run-session.py', 'scripts/verify-core-observation-gap.py',
               'crates/luma-compositor/src/session_watchdog.rs')
    result = dict(passed=False, remote=args.remote_input, exhaust_grace=args.exhaust_grace, checks=[],
                  sources={path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        with SESSION['launch'](run, home, None, demo=True, remote=args.remote_input,
                               session_root=product, launcher=launcher) as (process, session):
            result['compositor'] = session['compositor_build']
            if package:
                verify_core(session, product, package)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = SESSION['Desktop'](run, session, control, remote)
                    result['terminal'] = exercise(process, desktop, exhaust_grace=args.exhaust_grace, record=record)
                finally:
                    if remote:
                        remote.socket.close()
        assert before == [path_identity(path) for path in reference]
        record('the reference display remains intact')
        if package:
            assert releases.validate(name)[1] == package
            result['installed_bundle'] = dict(commit=package['commit'], sealed_after_run=True)
            record('the installed package seal remains valid')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
