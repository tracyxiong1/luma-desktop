"""Pause exact owned generations and verify Shell supervision with real input."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import time

from validation import wait
from validation_dock import activate_window_menu

STARTUP_NS = 10_000_000_000
PROBE_TIMEOUT_NS = 5_000_000_000
RESTART_GRACE_NS = 2_000_000_000
ROOT = Path(__file__).resolve().parents[1]


def activation_target(original, windows):
    """Startup can resolve an application's catalog identity during activation."""
    current = windows[str(original['id'])]
    for key in ('id', 'pid', 'client_generation', 'window_generation'):
        assert original[key] == current[key], f'The original editor changed {key} during activation'
    return current


def editor_dock_button(diagnostic, editor):
    """Require the exact root and its visible control in a single Shell snapshot."""
    target = next((w for w in diagnostic['state']['windows'] if w['id'] == editor['id']), None)
    if (not target or not target['mapped'] or not target['buffer'] or
            any(target[key] != editor[key] for key in
                ('pid', 'client_generation', 'window_generation', 'application'))):
        return None
    ui = diagnostic['switcher_ui']
    keys = {f"application:{app['id']}" for app in diagnostic['dock_applications']
            if app['application_id'] == editor['application'] and editor['id'] in app['root_window_ids']}
    if len(keys) != 1:
        return None
    if not any(row['key'] in keys and row['application'] == editor['application'] for row in ui['dock_buttons']):
        return None
    return next((item['geometry'] for item in ui['dock_controls'] if item['key'] in keys
                 and item['in_view'] and item['geometry']['visible'] and item['geometry']['enabled']), None)


def presented_shell(control, run, *, previous=None, attempts=None):
    """Observe the acknowledged Shell and its own presented Dock and menu bar."""
    started = time.monotonic_ns() if attempts is not None else None
    try:
        session = json.loads((run/'session.json').read_text())
    except FileNotFoundError:
        return None
    pid = session['shell_pid']
    if pid == previous or session['shell_status'] != 'running' or session['shell_ready_ns'] is None:
        return None

    # Keep only observations after the new supervisor generation reports ready.
    # Record timestamps in memory so a timeout preserves the last completed check.
    attempt = None
    if attempts is not None:
        attempt = {'start': started}
        attempts.append(attempt)

    def mark(name):
        if attempt is not None:
            attempt[name] = time.monotonic_ns()

    def panels(state):
        return {window['shell_panel']: window for window in state['windows']
                if window['pid'] == pid and window['mapped'] and window['visible'] and window['buffer']}

    mark('session')
    state = control.state()['state']
    mark('snapshot')
    roots = panels(state)
    required = {'dock', 'menu_bar'}
    if not state['shell_connected'] or not required <= roots.keys():
        return None
    mark('panels')
    try:
        ui = json.loads((run/'shell-state.json').read_text())
    except FileNotFoundError:
        return None
    mark('diagnostic')
    if not ui.get('application_service_ready') or not required <= panels(ui['state']).keys():
        return None
    mark('directory')
    metrics = control.request('metrics')
    mark('metrics')
    registration = metrics['shell_registration']
    if not registration or registration['pid'] != pid:
        return None
    mark('registration')
    generation = registration['generation']
    if str(ui['dock_actions'].get('shell_generation')) != str(generation):
        return None
    mark('generation')
    if not all(roots[role]['id'] in metrics['presented_windows'] for role in required):
        return None
    mark('presented')
    return session, roots, ui, generation


def send_owned(pid, sig):
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, sig)
    finally:
        os.close(descriptor)


def request_restart(run):
    subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/sessionctl.py'), str(run), 'restart-shell'], check=True)


def pause_shell(pid):
    send_owned(pid, signal.SIGSTOP)
    path = Path('/proc', str(pid), 'stat')
    wait(lambda: path.read_text().rsplit(') ', 1)[1].startswith('T '), 'owned Shell is actually stopped')


def replace_shell(control, run, *, while_starting, product=None):
    """Kill the current Shell, use the session during replacement, and verify presentation."""
    original, _, _, old_generation = wait(lambda: presented_shell(control, run), 'the current Shell is presented')
    old_pid, epoch = original['shell_pid'], control.epoch
    fd = os.pidfd_open(old_pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)

        def pending():
            session = json.loads((run/'session.json').read_text())
            if session['shell_status'] == 'restarting' and session['shell_pid'] != old_pid:
                return session['shell_pid']

        new_pid = wait(pending, 'the new Shell starts while the old one exits', 4)
        pause_shell(new_pid)
        try:
            assert select.select([fd], [], [], 0)[0]
            state = control.state()['state']
            assert not any(w['pid'] == new_pid and w['buffer'] and w.get('shell_panel') in ('dock', 'menu_bar')
                           for w in state['windows'])
            while_starting()
        finally:
            send_owned(new_pid, signal.SIGCONT)
        current, panels, _, generation = wait(lambda: presented_shell(control, run, previous=old_pid),
                                              'replacement Shell registers and presents both panels', 5)
        assert current['shell_pid'] == new_pid and generation > old_generation and control.epoch == epoch
        assert current['shell_last_exit']['pid'] == old_pid and current['shell_last_exit']['exit_code'] == -signal.SIGKILL
        for key in ('compositor_pid', 'ime_pid', 'ime_restarts'):
            assert current[key] == original[key]
        if product is not None:
            assert Path('/proc', str(new_pid), 'cwd').resolve(strict=True) == product
        return dict(old_pid=old_pid, new_pid=new_pid, generation_before=old_generation,
                    generation_after=generation, ime_pid=current['ime_pid'],
                    panels={name: panels[name]['id'] for name in ('dock', 'menu_bar')})
    finally:
        os.close(fd)


def note_input(run, session, control, send):
    def note():
        return next(w for w in control.state()['state']['windows']
                    if w['pid'] == session['demo_pid'] and w['mapped'] and w['buffer'])

    original = note()
    fields = ('id', 'pid', 'window_generation', 'x', 'y', 'width', 'height', 'minimized')
    expected_window = {field: original[field] for field in fields}
    epoch = control.epoch
    text_path = run/'input.txt'
    text = ''

    def write(suffix):
        nonlocal text
        assert {field: note()[field] for field in fields} == expected_window
        assert control.epoch == epoch
        send('type', '--clearmodifiers', '--', suffix)
        text += suffix
        wait(lambda: text_path.is_file() and text_path.read_text() == text,
             'actual input reaches the same original Notes window')
        return text

    return original['id'], write


def exercise_startup(run, session, manifest, control, send, ready, remember, result):
    note_id, write = note_input(run, session, control, send)
    attempts = []
    result['startup_attempts'] = attempts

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
        pause_shell(pid)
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

    activate_window_menu(control, run, note_id, send)
    write('before-timeout')
    stopped = crash_ready()
    pause(stopped)
    write('-while-stopped')
    timeout(stopped)
    wait(ready, 'automatic replacement completes normal startup', 5)
    activate_window_menu(control, run, note_id, send)
    write('-after-timeout')
    result['checks'].append(dict(name='startup timeout recovers Shell while original Notes remains editable', passed=True))

    stopped = crash_ready()
    pause(stopped)
    requested_ns = time.monotonic_ns()
    request_restart(run)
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
    result['retained_note_input'] = write('-while-limited')
    result['checks'].append(dict(name='five consecutive unready retries stop although the rolling crash window expires', passed=True))
    return note_id


def exercise_health(run, session, manifest, control, send, ready, remember, result):
    note_id, write = note_input(run, session, control, send)
    attempts = result['health_attempts'] = []

    def stopped():
        previous = manifest()
        assert previous['shell_status'] == 'running' and previous['shell_ready_ns']
        remember(session['session_pid'])
        pause_shell(previous['shell_pid'])
        return previous

    def outcome(previous, status):
        def observed():
            current = manifest()
            last = current['shell_last_exit']
            return current if last and last['pid'] == previous['shell_pid'] and current['shell_status'] == status else None
        current = wait(observed, 'stalled Shell is reaped and supervisor publishes ' + status, 8)
        assert not Path('/proc', str(previous['shell_pid'])).exists()
        return current

    def health_timeout(previous, limited=False):
        current = outcome(previous, 'restart_limited' if limited else 'restarting')
        record = current['shell_last_exit']
        assert record['reason'] == 'health_timeout' and record['exit_code'] == -signal.SIGKILL
        assert record['generation'] == previous['shell_restarts']
        assert record['probe_sent_ns'] >= previous['shell_ready_ns']
        elapsed = record['detected_ns'] - record['probe_sent_ns']
        assert PROBE_TIMEOUT_NS <= elapsed < PROBE_TIMEOUT_NS + 2_000_000_000, elapsed
        assert current['shell_restarts'] == previous['shell_restarts'] + (0 if limited else 1)
        attempts.append(dict(record, elapsed_ns=elapsed, status=current['shell_status']))
        if not limited:
            wait(ready, 'replacement Shell registers and both panels map', 5)
            attempts[-1]['replacement_ready_ns'] = manifest()['shell_ready_ns']

    activate_window_menu(control, run, note_id, send)
    write('before-stall')
    previous = stopped()
    time.sleep(.8)
    send_owned(previous['shell_pid'], signal.SIGCONT)
    time.sleep(6.2)
    assert manifest()['shell_pid'] == previous['shell_pid']
    assert manifest()['shell_ready_ns'] == previous['shell_ready_ns']
    result['checks'].append(dict(name='a brief pause resumes without changing Shell generation', passed=True))

    previous = stopped()
    requested_ns = time.monotonic_ns()
    request_restart(run)
    current = outcome(previous, 'restarting')
    record = current['shell_last_exit']
    elapsed = record['detected_ns'] - requested_ns
    assert record['reason'] == 'restart_requested' and record['exit_code'] == -signal.SIGKILL
    assert RESTART_GRACE_NS <= elapsed < PROBE_TIMEOUT_NS, elapsed
    result['manual_during_health_stall'] = dict(record, requested_ns=requested_ns, elapsed_ns=elapsed)
    wait(ready, 'explicit restart replaces a stopped ready Shell', 5)
    result['checks'].append(dict(name='manual restart force-terminates stalled ready Shell after the grace period', passed=True))

    previous = stopped()
    write('-while-stopped')
    health_timeout(previous)
    activate_window_menu(control, run, note_id, send)
    write('-after-automatic')
    result['checks'].append(dict(name='automatic recovery preserves original Notes input and restores Dock activation', passed=True))

    healthy = manifest()
    time.sleep(11.2)
    assert manifest()['shell_pid'] == healthy['shell_pid'] and ready()
    for index in range(6):
        health_timeout(stopped(), limited=index == 5)
        print(f'Consecutive health timeouts {index + 1}/6', flush=True)
    assert attempts[-1]['detected_ns'] - attempts[-6]['detected_ns'] > 25_000_000_000
    result['retained_note_input'] = write('-while-limited')
    result['checks'].append(dict(name='sustained response resets the budget and five further replacements bound repeated stalls', passed=True))
    return note_id
