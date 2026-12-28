#!/usr/bin/env python3
"""Run repeatable mixed desktop input while sampling the owned session's resources."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import select
import signal
import statistics
import subprocess
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
RESOURCE = runpy.run_path(str(ROOT / 'scripts/measure-idle-resources.py'))
TITLES = {'gtk': 'Luma GTK Probe', 'qt': 'Luma Notes',
          'chrome': 'Luma Chromium Probe', 'x11': 'Luma X11 Probe'}
CLIENTS = {'gtk': 'gtk_pid', 'qt': 'demo_pid', 'chrome': 'chromium_pid', 'x11': 'x11_pid'}
SERVICE_PIDS = ('session_pid', 'compositor_pid', 'shell_pid', 'dbus_pid', 'xwayland_pid')
TRANSFER_ORDER = ('x11', 'gtk', 'chrome', 'qt', 'x11')
TRANSFERS = [f'{source} clipboard to {target}'
             for source, target in zip(TRANSFER_ORDER, TRANSFER_ORDER[1:])]
REFERENCE = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
REPLACEMENT_TIMEOUT = 15
ENDURANCE_SECONDS = 72 * 3600
NATIVE_INPUT_TIMEOUT = 5
NATIVE_TOKEN = re.compile(r'[a-zA-Z0-9_+.-]+')
NATIVE_RECEIPT = re.compile(rb'x:-?\d+ y:-?\d+ screen:\d+ window:\d+\n')


def log_sample(path, value):
    with path.open('a') as stream:
        stream.write(json.dumps(value, separators=(',', ':')) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def chromium_input_tail(path):
    with path.open('rb') as stream:
        stream.seek(max(0, path.stat().st_size - 512 * 1024))
        lines = stream.read().decode(errors='replace').splitlines()
    keyboard = ('.key(', '.enter(', '.leave(', '.modifiers(')
    return {
        'wayland': [line for line in lines if ('wl_keyboard@' in line or 'wl_keyboard#' in line)
                    and any(event in line for event in keyboard)][-96:],
        'dom': [line for line in lines if 'LUMA_PROBE_INPUT ' in line][-96:],
        'titles': [line for line in lines if 'xdg_toplevel' in line and '.set_title(' in line][-24:],
    }


def trace_time():
    return dict(monotonic_ns=time.monotonic_ns(), wall_ns=time.time_ns())


@contextmanager
def native_input(session, log, *, timeout=NATIVE_INPUT_TIMEOUT):
    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
    with log.open('wb') as stderr:
        worker = subprocess.Popen(['xdotool', '-'], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=stderr, bufsize=0)

    def send(*args):
        tokens = list(map(str, args))
        if not all(NATIVE_TOKEN.fullmatch(token) for token in tokens):
            raise ValueError('Invalid token for the native endurance workload')
        if tokens and tokens[0] == 'type':
            if tokens[1:3] != ['--clearmodifiers', '--'] or len(tokens) != 4:
                raise ValueError('Native endurance expects a single text argument')
            tokens[1:1] = ['--args', '1']
        # Keep the X11 query on the same line. The xdotool script interpreter
        # skips the remaining commands on that line when an action fails.
        request = (' '.join([*tokens, 'getmouselocation']) + '\n').encode('ascii')
        if len(request) >= 4096:
            raise ValueError('Native endurance input exceeds the xdotool script line limit')
        try:
            if worker.stdin.write(request) != len(request):
                raise RuntimeError('Incomplete write to the native input driver')
            deadline = time.monotonic() + timeout
            receipt = bytearray()
            while b'\n' not in receipt:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([worker.stdout], [], [], remaining)[0]:
                    raise TimeoutError(f'Native input acknowledgement timed out: {args!r}')
                chunk = os.read(worker.stdout.fileno(), 128)
                if not chunk:
                    raise RuntimeError(f'Native input driver exited before acknowledging {args!r}')
                receipt.extend(chunk)
                if len(receipt) > 128:
                    break
            if not NATIVE_RECEIPT.fullmatch(receipt):
                raise RuntimeError(f'Invalid native input acknowledgement: {receipt!r}')
        except Exception:
            worker.kill()
            raise

    try:
        send()
        yield worker.pid, send
        worker.stdin.close()
        if worker.wait(timeout=timeout) != 0:
            raise RuntimeError('Native input driver did not exit cleanly')
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=timeout)
        worker.stdin.close()
        worker.stdout.close()


def scheduler_targets(roots):
    targets = [(name, roots[name]) for name in ('compositor', 'xvfb', 'exporter', 'gateway', 'chromium', 'native_input')
               if name in roots]
    browser = RESOURCE['process_groups']({'chromium': roots['chromium']})['chromium']
    for pid in browser:
        try:
            # Chromium can rewrite the entire command line as one argv entry.
            command = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ')
        except OSError:
            continue
        if b'--type=renderer' in command.split():
            targets.append(('chromium_renderer', pid))
    targets.append(('validation_driver', os.getpid()))
    identities = []
    for role, pid in targets:
        process = RESOURCE['process_stat'](pid)
        if process is not None:
            identities.append((role, pid, process['start_ticks']))
    return identities


def scheduler_snapshot(targets):
    rows = []
    for role, pid, start_ticks in targets:
        process = Path('/proc') / str(pid)
        try:
            fields = (process/'stat').read_text().rsplit(') ', 1)[1].split()
            if int(fields[19]) != start_ticks:
                continue
            running, ready_wait, slices = map(int, (process/'schedstat').read_text().split())
            if (current := RESOURCE['process_stat'](pid)) and current['start_ticks'] == start_ticks:
                rows.append(dict(role=role, pid=pid, start_ticks=start_ticks, state=fields[0],
                                 running_ns=running, runnable_wait_ns=ready_wait, slices=slices))
        except (OSError, ValueError, IndexError):
            continue
    try:
        pressure = Path('/proc/pressure/cpu').read_text().splitlines()
    except OSError:
        pressure = None
    return dict(**trace_time(), processes=rows, host_cpu_pressure=pressure)


class Workload:
    def __init__(self, desktop):
        self.desktop = desktop
        self.run = desktop.run
        self.control = desktop.control
        self.trace_targets = None
        windows = wait(self.find_clients, 'Qt, GTK3, Chromium and XWayland are mapped', 30)
        self.originals = {key: (row['id'], row['pid'], row['window_generation'])
                          for key, row in windows.items()}

    def find_clients(self):
        windows = self.desktop.state()['windows']
        ready = {key: row for key, pid_key in CLIENTS.items() for row in windows
                 if row['pid'] == self.desktop.session[pid_key] and row['mapped'] and row['visible']
                 and row['buffer'] and row['title'] == TITLES[key]}
        return ready if ready.keys() == TITLES.keys() else None

    def window(self, kind):
        identity, pid, generation = self.originals[kind]
        row = next((w for w in self.desktop.state()['windows'] if w['id'] == identity), None)
        assert row and (row['pid'], row['window_generation']) == (pid, generation), kind
        return row

    def input_editor(self, kind, send):
        window = self.window(kind)
        activate_window(self.control, self.run, window['id'], send)
        window = self.window(kind)
        dx, dy = {'qt': (100, 180), 'chrome': (120, 150)}.get(kind, (0, 0))
        if kind in ('gtk', 'x11'):
            left, top, width, height = SESSION['read'](self.run / f'{kind}-geometry.json')['entry']
            dx = left + width // 2 - window['geometry_offset']['x']
            dy = top + height // 2 - window['geometry_offset']['y']
        send('mousemove', window['x'] + dx, window['y'] + dy, 'click', 1)

    def text(self, kind):
        if kind in ('gtk', 'x11'):
            return SESSION['read'](self.run / f'{kind}-state.json').get('text')
        if kind == 'chrome':
            title = self.window(kind)['title']
            return '' if title == 'Luma Chromium |' else title.removeprefix('Luma Chromium | ')
        path = self.run / 'input.txt'
        return path.read_text() if path.is_file() else None

    def copy(self, send):
        previous = self.control.request('metrics')['clipboard_generation']
        send('key', 'ctrl+a', 'ctrl+c')
        wait(lambda: self.control.request('metrics')['clipboard_generation'] > previous,
             'the focused client published a new clipboard selection')

    def exercise(self, cycle, send, result):
        token = f'endurance-{cycle}'
        result.update(step='XWayland keyboard', target='x11', action='focus_editor')
        self.input_editor('x11', send)
        result['action'] = 'type_token'
        send('key', 'ctrl+a')
        send('type', '--clearmodifiers', '--', token)
        wait(lambda: self.text('x11') == token, 'XWayland receives the fresh token')
        previous = 'x11'
        completed = []
        for kind in TRANSFER_ORDER[1:]:
            result.update(step=f'{previous} clipboard to {kind}', target=kind, action='copy')
            self.copy(send)
            timing = None
            if kind == 'chrome' and self.trace_targets is not None:
                timing = result['chromium_replacement'] = {'before_focus': scheduler_snapshot(self.trace_targets)}
            result['action'] = 'focus_editor'
            self.input_editor(kind, send)
            # Remove earlier text first. The round trip into X11 must be able
            # to fail even when that client's original token is still present.
            result['action'] = 'type_replacement'
            if timing is not None:
                timing['dispatch_start'] = trace_time()
            send('key', 'ctrl+a')
            send('type', '--clearmodifiers', '--', 'clear-me')
            if timing is not None:
                timing['dispatch_end'] = trace_time()
                timing['verification_timeout_seconds'] = REPLACEMENT_TIMEOUT
            wait(lambda: self.text(kind) == 'clear-me', f'{kind} received the replacement text',
                 REPLACEMENT_TIMEOUT)
            if timing is not None:
                timing['title_observed'] = trace_time()
            result['action'] = 'clear_editor'
            send('key', 'ctrl+a', 'BackSpace')
            wait(lambda: self.text(kind) == '', f'{kind} editor was cleared')
            result['action'] = 'paste'
            send('key', 'ctrl+v')
            wait(lambda: self.text(kind) == token, f'{kind} received the exact clipboard text')
            completed.append(result['step'])
            previous = kind
        return completed


def component_memory(tree, roots):
    """Charge each process once to its nearest monitored ancestor."""
    owners = {pid: role for role, pid in roots.items()}
    groups = {role: [] for role in roots}
    for pid, row in tree.items():
        current = pid
        visited = set()
        while current not in owners:
            if current in visited or current not in tree:
                raise ValueError('Process does not lead to a monitored session root')
            visited.add(current)
            current = tree[current]['parent_pid']
        groups[owners[current]].append(row)

    def total(rows, field):
        values = [row.get(field) for row in rows]
        return sum(values) if None not in values else None

    return {role: dict(processes=len(rows), pss_kib=total(rows, 'pss_kib'),
                       pss_anon_kib=total(rows, 'pss_anon_kib'))
            for role, rows in groups.items()}


def component_growth(samples):
    """Use the same median windows as the budget. Older logs have only root PIDs."""
    if len(samples) < 2 or not all('components' in sample for sample in samples):
        return None
    width = min(5, len(samples) // 2)
    growth = {}
    for role in samples[0]['roots']:
        growth[role] = {}
        for field in ('pss_kib', 'pss_anon_kib'):
            values = [sample['components'][role][field] for sample in samples]
            growth[role][field] = (None if None in values else
                                   statistics.median(values[-width:]) - statistics.median(values[:width]))
    return growth


def sample_resources(start, session, roots):
    groups, _ = RESOURCE['snapshot_process_groups']({'session': session['session_pid']})
    tree = groups['session']
    assert set(roots.values()) <= tree.keys(), 'a session root disappeared or left its process tree'
    values = [row['pss_kib'] for row in tree.values()]
    return dict(elapsed_seconds=round(time.monotonic() - start, 3), process_count=len(tree),
                pss_kib=sum(values) if all(value is not None for value in values) else None,
                pss_unreadable_pids=[pid for pid, row in tree.items() if row['pss_kib'] is None],
                components=component_memory(tree, roots),
                roots={name: dict(tree[pid], fds=len(os.listdir(f'/proc/{pid}/fd')),
                                  threads=len(os.listdir(f'/proc/{pid}/task'))) for name, pid in roots.items()})


def memory_summary(samples, *, field='pss_kib'):
    comparable = [(r['elapsed_seconds'], r[field]) for r in samples if r[field] is not None]
    counts = dict(samples_with_total_pss=len(comparable), samples=len(samples))
    if len(comparable) != len(samples) or len(comparable) < 2:
        return dict(counts, budget_status='insufficient_samples')
    width = min(5, len(samples) // 2)
    times, values = zip(*comparable)
    initial = statistics.median(values[:width])
    final = statistics.median(values[-width:])
    budget = max(initial * .1, 128 * 1024)
    slope = statistics.linear_regression(times, values).slope
    growth = final - initial
    return dict(counts, median_window_samples=width, initial_kib=initial, final_kib=final,
                growth_kib=growth, growth_budget_kib=budget, within_growth_budget=growth <= budget,
                budget_status='within_budget' if growth <= budget else 'over_budget',
                slope_kib_per_hour=round(slope*3600, 2))


def require_memory_budget(memory):
    if memory['budget_status'] == 'insufficient_samples':
        raise AssertionError('Steady-state samples do not establish complete session PSS')
    if memory['budget_status'] == 'over_budget':
        raise AssertionError(f"Steady-state PSS grew by {memory['growth_kib']:g} KiB "
                             f"against a budget of {memory['growth_budget_kib']:g} KiB")


def phase_growth(samples):
    """Split consecutive root readings at the input boundary, without attributing cause."""
    totals = {}
    for previous, current in zip(samples, samples[1:]):
        for role, row in current['roots'].items():
            start = previous['roots'][role].get('pss_anon_kib')
            before = row.get('before_input_anon_kib')
            end = row.get('pss_anon_kib')
            if any(type(value) is not int or value < 0 for value in (start, before, end)):
                continue
            total = totals.setdefault(role, dict(intervals=0, idle_kib=0, workload_kib=0))
            total['intervals'] += 1
            total['idle_kib'] += before - start
            total['workload_kib'] += end - before
    return totals


def memory_trends(samples):
    window_seconds = 6 * 3600
    windows = []
    rising_total_anon = None
    rising_roles = []
    rising_anon_roles = []
    if samples:
        full_windows = int(samples[-1]['elapsed_seconds'] // window_seconds)
        buckets = {}
        for row in samples:
            index = int(row['elapsed_seconds'] // window_seconds)
            if index < full_windows:
                buckets.setdefault(index, []).append(row)

        def complete_median(values, minimum=1):
            if all(type(value) is int and value >= minimum for value in values):
                return statistics.median(values)
            return None

        roles = sorted(samples[0]['roots'])
        for index, rows in buckets.items():
            windows.append(dict(
                start_seconds=index * window_seconds, samples=len(rows),
                total_median_kib=complete_median([row['pss_kib'] for row in rows]),
                total_anon_median_kib=complete_median([row.get('pss_anon_kib') for row in rows], minimum=0),
                root_medians_kib={role: complete_median([row['roots'][role].get('pss_kib') for row in rows])
                                  for role in roles},
                root_anon_medians_kib={
                    role: complete_median([row['roots'][role].get('pss_anon_kib') for row in rows], minimum=0)
                    for role in roles}))
        if len(windows) == full_windows and full_windows >= 3:
            anonymous = [window['total_anon_median_kib'] for window in windows]
            if None not in anonymous:
                rising_total_anon = all(a < b for a, b in zip(anonymous, anonymous[1:]))
            for key, rising in (('root_medians_kib', rising_roles), ('root_anon_medians_kib', rising_anon_roles)):
                for role in roles:
                    values = [window[key][role] for window in windows]
                    if None not in values and all(a < b for a, b in zip(values, values[1:])):
                        rising.append(role)
    return dict(window_seconds=window_seconds, windows=windows, rising_roles=rising_roles,
                rising_anon_roles=rising_anon_roles, rising_total_anon=rising_total_anon)


def audit_samples(data, *, input_mode, warmup_cycles, running):
    partial = bool(data) and not data.endswith(b'\n')
    if partial and not running:
        raise ValueError('The terminal sample log ends with an incomplete record')
    if partial:
        data = data[:data.rfind(b'\n') + 1]
    expected_roots = {key.removesuffix('_pid') for key in (*SERVICE_PIDS, *CLIENTS.values())} | {'xvfb'}
    if input_mode == 'rfb':
        expected_roots.update(('exporter', 'gateway'))
    steady = []
    identities = None
    for cycle, line in enumerate(data.splitlines(), 1):
        sample = json.loads(line)
        phase = 'warmup' if cycle <= warmup_cycles else 'steady'
        if (sample['cycle'] != cycle or sample['phase'] != phase or sample['input'] != input_mode
                or sample['transfers'] != TRANSFERS):
            raise ValueError(f'Sample {cycle} disagrees with the expected workload or sequence')
        if phase == 'warmup':
            continue
        elapsed = sample['elapsed_seconds']
        if (type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0
                or (steady and elapsed <= steady[-1]['elapsed_seconds'])):
            raise ValueError(f'Sample {cycle} has an invalid steady-state time')
        roots = sample['roots']
        if roots.keys() != expected_roots:
            raise ValueError(f'Sample {cycle} has a different set of session roots')
        current = {role: row['start_ticks'] for role, row in roots.items()}
        if (any(type(value) is not int or value <= 0 for value in current.values())
                or (identities is not None and current != identities)):
            raise ValueError(f'Sample {cycle} changed a session root identity')
        identities = current
        total = sample['pss_kib']
        unreadable = sample['pss_unreadable_pids']
        if (not isinstance(unreadable, list) or (total is None) != bool(unreadable)
                or (total is not None and (type(total) is not int or total <= 0))):
            raise ValueError(f'Sample {cycle} has inconsistent total PSS')
        # Only disjoint component groups include every descendant exactly once.
        # A sum of the root processes alone understates browser memory.
        sample['pss_anon_kib'] = None
        if 'components' in sample:
            components = sample['components']
            if not isinstance(components, dict) or components.keys() != expected_roots:
                raise ValueError(f'Sample {cycle} has inconsistent component roles')
            for component in components.values():
                count = component['processes']
                if type(count) is not int or count < 1:
                    raise ValueError(f'Sample {cycle} has an invalid component size')
                for field in ('pss_kib', 'pss_anon_kib'):
                    value = component[field]
                    if value is not None and (type(value) is not int or value < 0):
                        raise ValueError(f'Sample {cycle} has invalid component memory')
                size, anon = component['pss_kib'], component['pss_anon_kib']
                if size is not None and anon is not None and anon > size:
                    raise ValueError(f'Sample {cycle} anonymous PSS exceeds component PSS')
            anonymous = [component['pss_anon_kib'] for component in components.values()]
            if None not in anonymous:
                sample['pss_anon_kib'] = sum(anonymous)
            sizes = [component['pss_kib'] for component in components.values()]
            if (sum(component['processes'] for component in components.values()) != sample['process_count']
                    or (None if None in sizes else sum(sizes)) != total):
                raise ValueError(f'Sample {cycle} has inconsistent component totals')
        steady.append(sample)
    return steady, partial


def observe_driver(result):
    observation = trace_time()
    pid = result.get('driver_pid')
    expected_start = result.get('driver_start_ticks')
    expected_boot = result.get('host_boot_id')
    if (type(pid) is not int or pid < 1 or type(expected_start) is not int or expected_start < 1
            or not isinstance(expected_boot, str) or not expected_boot):
        return dict(observation, status='unverified', reason='missing_driver_identity')
    observation.update(pid=pid, start_ticks=expected_start)
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return dict(observation, status='unverified', reason='boot_identity_unavailable')
    if boot != expected_boot:
        return dict(observation, status='unverified', reason='host_boot_id_mismatch')
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        state, start = stat[0], int(stat[19])
    except FileNotFoundError:
        return dict(observation, status='driver_exited', reason='pid_missing')
    except (OSError, IndexError, ValueError):
        return dict(observation, status='unverified', reason='process_identity_unavailable')
    if start != expected_start:
        return dict(observation, status='driver_exited', reason='pid_start_mismatch', observed_start_ticks=start)
    if state in ('Z', 'X', 'x'):
        return dict(observation, status='driver_exited', reason='terminal_process_state', process_state=state)
    return dict(observation, status='running', process_state=state)


def audit_report(directory):
    """Recompute workload and memory checks without interacting with the session."""
    report_path = directory / 'result.json'
    result_data = report_path.read_bytes()
    result = json.loads(result_data)
    driver = None
    if result['status'] == 'running':
        driver = observe_driver(result)
        # The writer replaces this file atomically when the run finishes.
        current = report_path.read_bytes()
        if current != result_data:
            result_data = current
            result = json.loads(result_data)
            driver = observe_driver(result) if result['status'] == 'running' else None
    driver_status = result['status']
    input_mode, warmup = result['input'], result['warmup_cycles']
    requested = result['requested_seconds']
    if (driver_status not in ('running', 'finished', 'failed', 'interrupted')
            or input_mode not in ('native', 'rfb', 'hd') or type(warmup) is not int or warmup < 1
            or type(requested) is not int or requested < 1):
        raise ValueError('Invalid driver status, input mode, warmup count or requested duration')
    try:
        sample_data = (directory / 'samples.jsonl').read_bytes()
    except FileNotFoundError:
        if driver_status == 'finished':
            raise
        sample_data = b''
    audit = dict(status=driver_status, driver_status=driver_status, input=input_mode,
                 requested_seconds=requested, result_sha256=hashlib.sha256(result_data).hexdigest(),
                 samples_sha256=hashlib.sha256(sample_data).hexdigest())
    if input_mode == 'hd':
        from endurance_hd import audit_direct, direct_checks
        audit.update(audit_direct(sample_data, result, memory_summary, memory_trends))
    else:
        steady, partial = audit_samples(sample_data, input_mode=input_mode, warmup_cycles=warmup,
                                        running=driver_status == 'running')
        times = [row['elapsed_seconds'] for row in steady]
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        audit.update(steady_cycles=len(steady), first_sampled_seconds=times[0] if times else None,
                     sampled_seconds=times[-1] if times else None, memory=memory_summary(steady),
                     anonymous_memory=memory_summary(steady, field='pss_anon_kib'),
                     memory_trends=memory_trends(steady), component_growth=component_growth(steady),
                     phase_growth=phase_growth(steady), max_sample_interval_seconds=round(max(gaps), 3) if gaps else None,
                     trailing_partial_record=partial)
    if driver_status != 'finished':
        if driver is not None:
            audit.update(status=driver['status'], driver_observation=driver)
        if 'error' in result:
            audit['driver_error'] = result['error']
        return audit

    elapsed = result['elapsed_seconds']
    if type(elapsed) not in (int, float) or not math.isfinite(elapsed):
        raise ValueError('Invalid reported duration')
    bundle = result.get('installed_bundle')
    sampled = audit['sampled_seconds']
    checks = dict(
        completed_workload=result.get('workload_finished', True) is True and elapsed >= requested,
        sample_sequence=sampled is not None and result.get('steady_cycles') == audit['steady_cycles'] and elapsed >= sampled,
        sampled_duration=sampled is not None and sampled >= requested,
        clean_shutdown=result.get('session_status') == 'stopped' and result.get('session_failure', True) is None
        and not result.get('first_process_exit_observation'),
    )
    if input_mode == 'hd':
        checks.update(direct_checks(result, audit, ENDURANCE_SECONDS))
    else:
        checks['growth_budget'] = audit['memory']['budget_status'] == 'within_budget'
    if bundle is not None:
        checks['sealed_installation'] = bundle.get('sealed_after_run') is True
    if not all(checks.values()):
        status = 'failed'
    elif requested < ENDURANCE_SECONDS:
        status = 'short_run'
    else:
        status = 'duration_met'
    audit.update(checks=checks, elapsed_seconds=elapsed, status=status)
    return audit


def exercise(args, run, home, result, product, launch_options):
    flags = ('--with-gtk', '--with-chromium', '--with-x11')
    if not args.installed_bundle:
        flags += ('--profile', args.profile)
    rfb = args.input == 'rfb'
    environment = {'LUMA_CHROMIUM_INPUT_TRACE': '1'} if args.chromium_trace else None
    with SESSION['launch'](run, home, None, remote=rfb, extra_args=flags,
                           extra_env=environment, **launch_options) as (process, session):
        ids = (*SERVICE_PIDS, *CLIENTS.values())
        roots = {key.removesuffix('_pid'): session[key] for key in ids}
        if rfb:
            roots.update(zip(('exporter', 'gateway'), session['remote_pids'], strict=True))
        roots['xvfb'] = SESSION['read'](run / 'backend-display.json')['server_pid']
        assert len(set(roots.values())) == len(roots)
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'], roots=roots)
        binary = Path(f"/proc/{roots['compositor']}/exe")
        assert session['compositor_build']['profile'] == args.profile
        assert binary.resolve() == product/'target'/args.profile/'luma-compositor'
        assert RESOURCE['digest'](binary) == session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            desk = SESSION['Desktop'](run, session, control)
            workload = Workload(desk)
            monitored = roots.copy()
            native_send = None
            if not rfb:
                native_pid, native_send = stack.enter_context(native_input(session, run/'native-input.log'))
                monitored['native_input'] = native_pid
                result['native_input_pid'] = native_pid
            if args.chromium_trace:
                workload.trace_targets = scheduler_targets(monitored)
            result['original_windows'] = workload.originals
            poll = select.poll()
            pidfds = {}
            for role, pid in monitored.items():
                initial = RESOURCE['process_stat'](pid)
                fd = os.pidfd_open(pid)
                stack.callback(os.close, fd)
                pidfds[fd] = dict(role=role, pid=pid, start_ticks=initial['start_ticks'] if initial else None)
                poll.register(fd, select.POLLIN)

            def note_process_exits(events):
                exited = [dict(pidfds[fd], poll_flags=flags) for fd, flags in events]
                if exited:
                    result.setdefault('first_process_exit_observation', dict(**trace_time(), processes=exited))
                return exited

            def alive(events=None):
                exited = note_process_exits(poll.poll(0) if events is None else events)
                if exited:
                    processes = ', '.join(f"{item['role']}={item['pid']}" for item in exited)
                    raise AssertionError(f'an original session process exited ({processes})')
                live = SESSION['read'](run / 'session.json')
                assert live['session_status'] == 'running'
                assert live['shell_restarts'] == live['remote_restarts'] == 0, 'a supervised process restarted'
                if rfb:
                    assert live['remote_status'] == 'running', live['remote_status']

            def one_cycle(cycle, phase):
                alive()
                result['last_attempt'] = dict(cycle=cycle, phase=phase, input=args.input)
                with ExitStack() as inputs:
                    send = native_send
                    if rfb:
                        remote = RemoteInput(session, run, control)

                        def retire_input(_exc_type, primary_error, _traceback):
                            try:
                                remote.close(control)
                            except Exception as error:
                                if primary_error is None:
                                    raise
                                result['input_retirement_error'] = repr(error)

                        inputs.push(retire_input)
                        send = remote.input
                    try:
                        completed = workload.exercise(cycle, send, result['last_attempt'])
                    except Exception:
                        # The RemoteInput context retires the lease and clears input focus.
                        note_process_exits(poll.poll(0))
                        before_retirement = trace_time()
                        result['failure_before_input_retirement'] = before_retirement
                        try:
                            target = result['last_attempt']['target']
                            before_retirement['observed_editor_text'] = workload.text(target)
                            before_retirement['state'] = desk.state()
                            before_retirement['metrics'] = control.request('metrics')
                            if args.chromium_trace:
                                before_retirement['chromium_input_trace'] = chromium_input_tail(run/'chromium.log')
                                before_retirement['scheduler'] = scheduler_snapshot(workload.trace_targets)
                        except Exception as error:
                            before_retirement['capture_error'] = repr(error)
                        attempt = result['last_attempt']
                        timing = attempt.get('chromium_replacement', {})
                        if ((attempt['target'], attempt['action']) == ('chrome', 'type_replacement')
                                and 'dispatch_end' in timing):
                            try:
                                wait(lambda: workload.text('chrome') == 'clear-me', 'late Chromium title', 5)
                                before_retirement['late_chromium_title'] = dict(
                                    **trace_time(), title='Luma Chromium | clear-me',
                                    input_trace=chromium_input_tail(run/'chromium.log'))
                            except Exception as error:
                                before_retirement['late_chromium_observation'] = repr(error)
                        raise
                alive()
                sample = dict(cycle=cycle, phase=phase, input=args.input, transfers=completed)
                if args.chromium_trace:
                    sample['chromium_replacement'] = result['last_attempt']['chromium_replacement']
                return sample

            samples = []
            try:
                for cycle in range(1, args.warmup + 1):
                    log_sample(run.parent / 'samples.jsonl', one_cycle(cycle, 'warmup'))
                start = time.monotonic()
                deadline = start + args.seconds
                while True:
                    cycle = args.warmup + len(samples) + 1
                    before = {name: RESOURCE['process_memory'](pid).get('Pss_Anon:')
                              for name, pid in roots.items()}
                    event = one_cycle(cycle, 'steady')
                    reading = sample_resources(start, session, roots)
                    for name, row in reading['roots'].items():
                        row['before_input_anon_kib'] = before[name]
                    log_sample(run.parent / 'samples.jsonl', {**event, **reading})
                    samples.append(reading)
                    result['steady_cycles'] = len(samples)
                    if reading['elapsed_seconds'] >= args.seconds:
                        break
                    # Writing the sample can cross the deadline. In that case,
                    # run the final cycle without waiting for the next period.
                    remaining = max(0, deadline - time.monotonic())
                    if events := poll.poll(round(min(remaining, args.period) * 1000)):
                        alive(events)
                result['elapsed_seconds'] = round(time.monotonic() - start, 3)
            except Exception:
                note_process_exits(poll.poll(0))
                try:
                    result['failure_state'] = desk.state()
                    capture(session['display'], session['xauthority'], run.parent / 'failure.png',
                            session['host_window'])
                except Exception as error:
                    result['failure_capture_error'] = repr(error)
                raise
            finally:
                result['memory'] = memory_summary(samples)
                result['component_growth'] = component_growth(samples)
                result['phase_growth'] = phase_growth(samples)
    assert process.returncode == 0, process.returncode


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-report', type=Path, help='read an existing report and replay its sample checks')
    parser.add_argument('--seconds', type=int, default=ENDURANCE_SECONDS)
    parser.add_argument('--require-memory-budget', action='store_true',
                        help='require complete PSS samples and the growth budget even in short runs')
    parser.add_argument('--period', type=int, default=60,
                        help='idle seconds per cycle, split between connected and disconnected in HD')
    parser.add_argument('--warmup', type=int, default=5, help='number of cycles before steady measurement')
    parser.add_argument('--input', choices=('native', 'rfb', 'hd'), default='native',
                        help='hd uses the direct Headless viewer with a private Chromium display')
    parser.add_argument('--chromium-executable', default='/usr/bin/chromium', help='browser for --input hd')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='launch an explicitly named and verified installation')
    parser.add_argument('--chromium-trace', action='store_true',
                        help='record Wayland keyboard and DOM input in the private Chromium fixture')
    parser.add_argument('--report-dir', type=Path, help='new directory for the isolated run and measurements')
    args = parser.parse_args()
    if args.audit_report is not None:
        try:
            audit = audit_report(args.audit_report)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
            audit = dict(status='invalid', error=str(error))
        print(json.dumps(audit, indent=2))
        return 0 if audit['status'] == 'duration_met' else 1
    if min(args.seconds, args.period, args.warmup) < 1:
        parser.error('seconds, period and warmup must be positive')
    if args.input == 'hd' and (args.chromium_trace or not __debug__):
        parser.error('HD requires assertions and uses a browser viewer instead of the Chromium input probe')
    product = ROOT
    bundle = None
    launch_options = {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        args.profile = bundle['profile']
        launch_options = dict(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--'])
    signal.signal(signal.SIGTERM, interrupt)
    if args.report_dir:
        base = args.report_dir.resolve()
        base.mkdir(mode=0o700, parents=True)
    else:
        parent = ROOT / '.local/verification'
        parent.mkdir(exist_ok=True)
        base = Path(tempfile.mkdtemp(prefix='endurance-', dir=parent))
    home, run, report = base / 'home', base / 'live', base / 'result.json'
    home.mkdir(mode=0o700)
    identities = [path_identity(p) for p in REFERENCE]
    memory_required = args.require_memory_budget or args.seconds >= ENDURANCE_SECONDS
    result = dict(status='running', started_ns=time.time_ns(), requested_seconds=args.seconds, input=args.input,
                  host_boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                  workload_finished=False, memory_budget_required=memory_required,
                  warmup_cycles=args.warmup, period_seconds=args.period, driver_pid=os.getpid(),
                  chromium_trace=args.chromium_trace,
                  driver_start_ticks=RESOURCE['process_stat'](os.getpid())['start_ticks'],
                  driver_sha256=RESOURCE['digest'](Path(__file__)))
    if args.input == 'hd':
        result['hd_driver_sha256'] = RESOURCE['digest'](ROOT/'scripts/endurance_hd.py')
        result['resource_driver_sha256'] = RESOURCE['digest'](ROOT/'scripts/measure-idle-resources.py')
    if bundle:
        result['installed_bundle'] = dict(name=name, commit=bundle['commit'], profile=bundle['profile'],
                                          payload_sha256=bundle['payload']['sha256'], store=str(releases.store))
    write_private_json(report, result)
    print(base, flush=True)
    try:
        if args.input == 'hd':
            from endurance_hd import run_direct
            run_direct(args, run, home, result, product, launch_options, bundle, SESSION, RESOURCE, log_sample)
        else:
            exercise(args, run, home, result, product, launch_options)
        assert result['elapsed_seconds'] >= args.seconds
        assert [path_identity(p) for p in REFERENCE] == identities, 'reference display changed'
        result['workload_finished'] = True
        if args.input == 'hd':
            from endurance_hd import audit_direct, direct_checks
            hd = audit_direct((base/'samples.jsonl').read_bytes(), result, memory_summary, memory_trends)
            result['phases'] = hd['phases']
            result['anon_phase_growth'] = hd['anon_phase_growth']
            result['hd_checks'] = direct_checks(result, hd, ENDURANCE_SECONDS)
            if memory_required and not all(result['hd_checks'].values()):
                raise AssertionError('HD endurance checks did not pass')
        elif memory_required:
            require_memory_budget(result['memory'])
        result['status'] = 'finished'
    except KeyboardInterrupt:
        result['status'] = 'interrupted'
    except Exception as error:
        if args.input == 'hd':
            # Browser errors can contain the private launch URL.
            result.update(status='failed', error=type(error).__name__,
                          traceback=[f'{Path(f.filename).name}:{f.lineno}'
                                     for f in traceback.extract_tb(error.__traceback__)])
        else:
            result.update(status='failed', error=str(error), traceback=traceback.format_exc())
    finally:
        # Read after the launcher context has finished cleanup. Client errors
        # alone cannot distinguish a session failure from a workload failure.
        try:
            session = SESSION['read'](run / 'session.json')
            if session:
                result.update(session_status=session['session_status'],
                              session_failure=session['session_failure'],
                              session_finished_ns=session.get('session_finished_ns'))
        except (OSError, ValueError, KeyError) as error:
            result['session_report_error'] = repr(error)
        if bundle:
            try:
                sealed = releases.validate(name) == (product, bundle)
            except (OSError, ValueError, RuntimeError) as error:
                sealed = False
                result['bundle_validation_error'] = repr(error)
            result['installed_bundle']['sealed_after_run'] = sealed
            if not sealed and result['status'] == 'finished':
                result.update(status='failed', error='Installed bundle changed during the run')
        result['completed_ns'] = time.time_ns()
        write_private_json(report, result)
    print(result['status'], result.get('error', ''), flush=True)
    if result['status'] != 'finished':
        raise SystemExit(1)


if __name__ == '__main__':
    raise SystemExit(main())
