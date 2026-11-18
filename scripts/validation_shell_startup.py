"""Pause exact owned generations and verify real Shell timeout recovery."""
import os
from pathlib import Path
import signal
import subprocess
import time

from validation import wait
from validation_dock import activate_window_menu

STARTUP_NS = 10_000_000_000
ROOT = Path(__file__).resolve().parents[1]


def send_owned(pid, sig):
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, sig)
    finally:
        os.close(descriptor)


def exercise(run, session, manifest, control, send, ready, remember, result):
    def note():
        return next(w for w in control.state()['state']['windows']
                    if w['pid'] == session['demo_pid'] and w['mapped'] and w['buffer'])

    original = note()
    fields = ('id', 'pid', 'window_generation', 'x', 'y', 'width', 'height', 'minimized')
    expected_window = {field: original[field] for field in fields}
    epoch = control.epoch
    text_path = run/'input.txt'
    text = ''
    attempts = []
    result['startup_attempts'] = attempts

    def write(suffix):
        nonlocal text
        assert {field: note()[field] for field in fields} == expected_window
        assert control.epoch == epoch
        send('type', '--clearmodifiers', '--', suffix)
        text += suffix
        wait(lambda: text_path.is_file() and text_path.read_text() == text,
             'actual input reaches the same original Notes window')

    def replaced(previous):
        new = manifest()
        return new if new['shell_pid'] != previous and new['shell_status'] == 'restarting' else None

    def crash_ready():
        previous = manifest()
        assert previous['shell_status'] == 'running'
        send_owned(previous['shell_pid'], signal.SIGKILL)
        return wait(lambda: replaced(previous['shell_pid']), 'new Shell before startup confirmation', 4)

    def pause(new):
        pid = new['shell_pid']
        remember(session['session_pid'])
        send_owned(pid, signal.SIGSTOP)
        path = Path('/proc', str(pid), 'stat')
        wait(lambda: path.read_text().rsplit(') ', 1)[1].startswith('T '), 'owned Shell is actually stopped')
        now = manifest()
        assert now['shell_pid'] == pid and now['shell_status'] == 'restarting' and now['shell_ready_ns'] is None

    def timeout(new, expect_limit=False):
        pid = new['shell_pid']
        def observed():
            current = manifest()
            prior = current['shell_last_exit']
            if (prior and prior['pid'] == pid and
                    (current['shell_status'] == 'restart_limited' if expect_limit else current['shell_pid'] != pid)):
                return current
        current = wait(observed, 'supervisor terminates and reaps the stopped Shell', 14)
        exit_record = current['shell_last_exit']
        assert exit_record['reason'] == 'startup_timeout' and exit_record['exit_code'] == -signal.SIGKILL
        assert exit_record['generation'] == new['shell_restarts']
        elapsed = exit_record['detected_ns'] - new['shell_started_ns']
        assert STARTUP_NS <= elapsed < STARTUP_NS + 3_000_000_000, elapsed
        assert not Path('/proc', str(pid)).exists()
        attempts.append(dict(exit_record, started_ns=new['shell_started_ns'], elapsed_ns=elapsed,
                             replacement_pid=current['shell_pid'], status=current['shell_status']))
        return current

    activate_window_menu(control, run, original['id'], send)
    write('before-timeout')
    stopped = crash_ready()
    pause(stopped)
    write('-while-stopped')
    timeout(stopped)
    wait(ready, 'automatic replacement completes normal startup', 5)
    activate_window_menu(control, run, original['id'], send)
    write('-after-timeout')
    result['checks'].append(dict(name='startup timeout recovers Shell while original Notes remains editable', passed=True))

    stopped = crash_ready()
    pause(stopped)
    requested_ns = time.monotonic_ns()
    subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/sessionctl.py'), str(run), 'restart-shell'], check=True)
    wait(ready, 'explicit restart releases a stopped startup', 5)
    exit_record = manifest()['shell_last_exit']
    assert exit_record['pid'] == stopped['shell_pid'] and exit_record['reason'] == 'restart_requested'
    assert requested_ns <= exit_record['detected_ns'] < stopped['shell_started_ns'] + STARTUP_NS
    result['manual_during_startup'] = dict(exit_record, requested_ns=requested_ns)
    result['checks'].append(dict(name='explicit restart replaces a stalled startup before the watchdog deadline', passed=True))

    pending = crash_ready()
    first = pending['shell_restarts']
    for index in range(5):
        assert pending['shell_restarts'] == first + index
        pause(pending)
        pending = timeout(pending, expect_limit=index == 4)
        print(f'Consecutive startup timeouts {index + 1}/5', flush=True)
    assert pending['shell_status'] == 'restart_limited' and pending['shell_restarts'] == first + 4
    assert attempts[-1]['detected_ns'] - attempts[-5]['detected_ns'] > 40_000_000_000
    write('-while-limited')
    result['checks'].append(dict(name='five consecutive unready retries stop although the rolling crash window expires', passed=True))
    result['retained_note_input'] = text
    return original['id']
