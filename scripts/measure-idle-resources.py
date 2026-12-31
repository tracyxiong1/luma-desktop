#!/usr/bin/env python3
"""Measure idle redraw, CPU and PSS for the isolated software desktop."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import time
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
CLOCK_TICKS = os.sysconf('SC_CLK_TCK')
# Include the supervisor, its worker threads and unlisted support processes
# in every mode. process_groups partitions separately named child trees.
COMPONENTS = ('compositor', 'shell', 'demo', 'gtk', 'chromium', 'x11', 'xwayland', 'session')


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def process_stat(pid):
    try:
        fields = (Path('/proc') / str(pid) / 'stat').read_bytes().rsplit(b') ', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return dict(parent_pid=int(fields[1]), start_ticks=int(fields[19]),
                cpu_ticks=int(fields[11]) + int(fields[12]),
                waited_child_ticks=int(fields[13]) + int(fields[14]))


def process_groups(roots):
    table = {}
    children = {}
    # Reading a live task's children file can omit surviving siblings when
    # another child exits. Use each process's own parent PID instead.
    with os.scandir('/proc') as entries:
        for entry in entries:
            if entry.name.isascii() and entry.name.isdecimal():
                pid = int(entry.name)
                stat = process_stat(pid)
                if stat is not None:
                    table[pid] = stat
                    children.setdefault(stat['parent_pid'], []).append(pid)

    groups = {}
    seen = set(roots.values())
    for name, root in roots.items():
        group = groups[name] = {}
        if root not in table:
            continue
        pending = [root]
        while pending:
            pid = pending.pop()
            group[pid] = table[pid]
            for child in children.get(pid, ()):
                if child not in seen:
                    pending.append(child)
                    seen.add(child)
    return groups


def process_memory(pid):
    try:
        values = (Path('/proc') / str(pid) / 'smaps_rollup').read_text().splitlines()
        return {fields[0]: int(fields[1]) for line in values
                if (fields := line.split()) and fields[0] in ('Pss:', 'Pss_Anon:')}
    except (PermissionError, FileNotFoundError, ProcessLookupError):
        return {}


def accounting_identity(group):
    return {pid: (stat['start_ticks'], stat['parent_pid'], stat['waited_child_ticks'])
            for pid, stat in group.items()}


def thread_wakeups(pid):
    """Return per-thread counts. A short-lived thread makes the interval unverifiable."""
    counts = {}
    try:
        for task in Path('/proc', str(pid), 'task').iterdir():
            start = task.joinpath('stat').read_bytes().rsplit(b') ', 1)[1].split()[19]
            fields = task.joinpath('sched').read_text(errors='replace').splitlines()
            value = next((row.split(':', 1)[1] for row in fields if row.split(':', 1)[0].strip() == 'nr_wakeups'), None)
            if value is None:
                return None
            counts[task.name + ':' + start.decode()] = int(value)
    except (OSError, ValueError, IndexError):
        return None
    return counts or None


def wakeup_delta(groups):
    if len(groups) < 2:
        return None

    def counters(group):
        values = [stat.get('wakeups') for stat in group.values()]
        if not all(values):
            return None
        return {key: n for per_thread in values for key, n in per_thread.items()}

    initial = counters(groups[0])
    if not initial:
        return None
    previous = initial
    for group in groups[1:]:
        current = counters(group)
        if not current or current.keys() != previous.keys() or any(current[k] < previous[k] for k in previous):
            return None
        previous = current
    return sum(previous.values()) - sum(initial.values())


def snapshot_process_groups(roots, with_wakeups=False):
    # Bound both sides of the slower PSS reads. A reap between process reads
    # could otherwise count the same CPU time in both the child and parent.
    for _ in range(3):
        before = process_groups(roots)
        memory = {pid: process_memory(pid) for group in before.values() for pid in group}
        if with_wakeups:
            for pid, fields in memory.items():
                fields['wakeups'] = thread_wakeups(pid)
        groups = process_groups(roots)
        coherent = {name: accounting_identity(group) == accounting_identity(before[name])
                    for name, group in groups.items()}
        if all(coherent.values()):
            break
    for name, group in groups.items():
        for pid, stat in group.items():
            values = memory[pid] if coherent[name] else {}
            stat.update(pss_kib=values.get('Pss:'), pss_anon_kib=values.get('Pss_Anon:'))
            if with_wakeups:
                stat['wakeups'] = values.get('wakeups')
    return groups, coherent


def sample(control, roots, *, with_wakeups=False, observe=None):
    groups, coherent = snapshot_process_groups(roots, with_wakeups)
    assert all(pid in groups[name] for name, pid in roots.items()), 'A measured root disappeared'
    metrics = control.request('metrics')
    record = dict(monotonic=time.monotonic(), rendered_frames=metrics['rendered_frames'],
                  components=groups, coherent=coherent)
    if observe:
        record['remote'] = observe(metrics)
    return record


def cpu_accounting(groups):
    # Child ticks move from a live process to its parent's waited counters.
    # Subtract whole-tree totals to count that transfer once, including
    # short-lived children spawned and waited for between snapshots.
    def total(group):
        return sum(proc['cpu_ticks'] + proc['waited_child_ticks'] for proc in group.values())

    def identities(group):
        return {(pid, proc['start_ticks']): proc for pid, proc in group.items()}

    retired = 0
    for before, after in zip(groups, groups[1:]):
        original, final = identities(before), identities(after)
        gone = original.keys() - final.keys()
        retired += len(gone)
        retained = original.keys() & final.keys()
        waited = sum(final[key]['waited_child_ticks'] - original[key]['waited_child_ticks']
                     for key in retained)
        if waited < sum(original[key]['cpu_ticks'] + original[key]['waited_child_ticks'] for key in gone):
            return None, retired, 'unaccounted_child_exit'
        if total(after) < total(before):
            return None, retired, 'counter_decreased'
    return total(groups[-1]) - total(groups[0]), retired, 'observed_with_waited_children'


def summarize(samples):
    before, after = samples[0], samples[-1]
    seconds = after['monotonic'] - before['monotonic']
    result = {}
    for name, original in before['components'].items():
        final = after['components'][name]
        groups = [reading['components'][name] for reading in samples]

        def pss(processes, field='pss_kib'):
            values = [entry.get(field) for entry in processes.values()]
            return sum(values) if all(value is not None for value in values) else None

        original_identities = {(pid, entry['start_ticks']) for pid, entry in original.items()}
        same = all({(pid, entry['start_ticks']) for pid, entry in group.items()} == original_identities
                   for group in groups[1:])
        if all(reading['coherent'][name] for reading in samples):
            cpu_ticks, retired, accounting = cpu_accounting(groups)
        else:
            cpu_ticks, retired, accounting = None, None, 'inconsistent_snapshot'
        cpu_percent = round(cpu_ticks / CLOCK_TICKS / seconds * 100, 3) if cpu_ticks is not None else None
        result[name] = dict(pss_initial_kib=pss(original), pss_final_kib=pss(final),
                            pss_anon_initial_kib=pss(original, 'pss_anon_kib'),
                            pss_anon_final_kib=pss(final, 'pss_anon_kib'),
                            stable_process_set=same, retired_processes=retired,
                            cpu_accounting=accounting, cpu_ticks=cpu_ticks, cpu_percent_of_one_core=cpu_percent)
        if any('wakeups' in proc for proc in original.values()):
            result[name]['wakeups'] = wakeup_delta(groups)

    def total(field):
        counts = [values.get(field) for name, values in result.items() if not name.startswith('viewer_')]
        return sum(counts) if all(value is not None for value in counts) else None

    summary = dict(seconds=round(seconds, 3),
                   components=result, desktop_totals={key: total(key) for key in (
                       'cpu_percent_of_one_core', 'pss_initial_kib', 'pss_final_kib',
                       'pss_anon_initial_kib', 'pss_anon_final_kib', 'wakeups')})
    if 'rendered_frames' in before:
        summary['idle_rendered_frames'] = after['rendered_frames'] - before['rendered_frames']
    if any('wakeups' in values for values in result.values()):
        summary['wakeups_unavailable'] = [name for name, values in result.items() if values.get('wakeups') is None]
    if 'remote' in before:
        summary['remote'] = remote_delta([row['remote'] for row in samples])
    return summary


def measure_period(control, roots, args, settle, records, *, observe=None, with_wakeups=False):
    settle(5)
    start = time.monotonic()
    for offset in [*range(0, args.seconds, args.interval), args.seconds]:
        settle(max(0, start + offset - time.monotonic()))
        reading = sample(control, roots, with_wakeups=with_wakeups, observe=observe)
        if records:
            assert all(reading['components'][name][pid]['start_ticks']
                       == records[0]['components'][name][pid]['start_ticks']
                       for name, pid in roots.items()), 'A measured root was replaced'
        records.append(reading)
    return summarize(records)


def start_browser(stack, run, resources, chromium_executable, *, environment=None):
    from playwright.sync_api import sync_playwright

    from browser_fixture import BrowserFixture

    browser = BrowserFixture(run, stack.enter_context(sync_playwright()),
                             chromium_executable=chromium_executable or os.getenv('LUMA_TEST_CHROMIUM'),
                             environment=environment)
    stack.callback(browser.close)
    resources.update(display=browser.display_lease.number, pids=[child.pid for child in browser.children])
    resources['port'] = int((run / 'browser-profile/DevToolsActivePort').read_text().splitlines()[0])
    return browser


def browser_dock_focus(stack, run, control, resources, chromium_executable=None):
    from validation_remote import wait_for_frame_encoding

    browser = start_browser(stack, run, resources, chromium_executable)
    page = browser.page
    page.goto((run / 'remote-url').read_text().strip())
    connected = page.locator('body[data-state="connected"]')
    connected.wait_for()
    browser.focus()
    wait_for_frame_encoding(run / 'remote-exporter-1.log', 'hextile')
    canvas = page.locator('#desktop canvas').bounding_box()
    page.mouse.click(canvas['x'] + canvas['width'] * .38, canvas['y'] + canvas['height'] * .44)
    wait(lambda: any(w['active'] and w['role'] == 'application' for w in control.state()['state']['windows']),
         'application focus through the real browser')
    page.keyboard.press('Meta+F6')
    wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock', 'Dock focus through the real browser')
    original_lease = control.request('remote_input_status')['remote_input']['browser_lease']
    assert original_lease

    def settle(seconds):
        page.wait_for_timeout(seconds * 1000)
        current = control.request('remote_input_status')['remote_input']
        assert connected.count() == 1 and current['phase'] == 'active' and current['browser_lease'] == original_lease

    return settle, browser.browser.version


def trace_exports(trace):
    """Prefer generation totals. Old bundles need a complete sample window."""
    dropped = trace['overwritten']
    if (not trace['enabled'] or type(dropped) is not int or dropped < 0
            or trace['total'] != dropped + len(trace['samples'])):
        raise ValueError('Incomplete compositor frame trace')
    tail = [item['headless_export']['pixels'] for item in trace['samples'] if 'headless_export' in item]
    if 'headless_totals' not in trace:
        if dropped:
            raise ValueError('Missing export totals for overwritten samples')
        return len(tail), sum(tail)
    totals = trace['headless_totals']
    frames, pixels = totals['frames'], totals['pixels']
    if type(frames) is not int or type(pixels) is not int:
        raise ValueError('Invalid compositor export totals')
    evicted = frames - len(tail)
    extra_pixels = pixels - sum(tail)
    if not 0 <= evicted <= dropped or extra_pixels < evicted or (not evicted and extra_pixels):
        raise ValueError('Export totals disagree with retained frame samples')
    return frames, pixels


def remote_delta(counters):
    fields = ('sent_up', 'sent_down', 'exported_frames', 'readback_bytes')
    for first, last in zip(counters, counters[1:]):
        if (first['trace_generation'] != last['trace_generation']
                or first['lease_generation'] != last['lease_generation']
                or first['terminal_count'] != last['terminal_count']
                or any(last[key] < first[key] for key in (*fields, 'trace_total'))):
            raise ValueError('Connection or frame trace reset during measurement')
    return {key: counters[-1][key] - counters[0][key] for key in fields}


def remote_counters(metrics, proxy, expected_lease):
    remote = metrics['remote_input']
    with proxy.lock:
        streams = [stream for stream in proxy.connections if stream['websocket'] and not stream['closed']]
    if expected_lease is None:
        # Fencing retains the last lease for idempotent retirement, but rejects its input.
        if streams or remote['phase'] != 'fenced' or remote['allows_input']:
            raise ValueError('Unexpected active viewer in the disconnected interval')
    elif (len(streams) != 1 or remote['phase'] != 'active' or not remote['allows_input']
          or remote['browser_lease'] != expected_lease):
        raise ValueError('Viewer socket or lease changed during measurement')
    trace = metrics['frame_trace']
    frames, pixels = trace_exports(trace)
    # The Luma exporter reads packed ABGR8888 pixels before RFB encoding.
    return dict(connections=len(streams), phase=remote['phase'], lease_generation=remote['lease_generation'],
                terminal_count=remote['terminal_count'], exported_frames=frames, readback_bytes=4 * pixels,
                trace_generation=trace['generation'], trace_total=trace['total'],
                trace_overwritten=trace['overwritten'],
                sent_down=sum(s['sent_down'] for s in streams), sent_up=sum(s['sent_up'] for s in streams))


def connection_phases(control, roots, args, stack, run, result, resources, chromium_executable):
    from network_fault import FaultProxy
    from remote_measurement import ViewerMeasurement, link_mode, wait_connected
    from validation_remote import wait_for_frame_encoding

    session = json.loads((run/'session.json').read_text())
    proxy = FaultProxy(session['remote']['port'], path='/websocket')
    stack.callback(proxy.close)
    link = proxy.url((run/'remote-url').read_text().strip())
    if link_mode(link) != 'hd':
        raise ValueError('Expected the default direct HD desktop')
    browser = start_browser(stack, run, resources, chromium_executable)
    result['browser_version'] = browser.browser.version
    roots.update(viewer_display=browser.children[0].pid, viewer_browser=browser.children[-1].pid)
    identities = {pid: process_stat(pid)['start_ticks'] for pid in roots.values()}
    result['scheduler_wakeups'] = (Path('/proc/sys/kernel/sched_schedstats').is_file() and
                                   Path('/proc/sys/kernel/sched_schedstats').read_text().strip() == '1')
    result['connection_phases'] = {}
    result['viewer_mode'] = 'hd'
    result['connections'] = []

    def scene():
        state = control.state()['state']
        output, = state['outputs']
        return dict(output={k: output[k] for k in ('width', 'height', 'scale', 'physical_width', 'physical_height')},
                    windows=sorted((w['id'], w['pid'], w['window_generation']) for w in state['windows']
                                   if w['role'] == 'application' and w['mapped'] and w['buffer']))

    result['scene'] = scene()

    def phase(name, page, lease):
        print('sampling', name, flush=True)
        phase_result = result['connection_phases'][name] = dict(samples=[])
        def settle(seconds):
            if page is None:
                time.sleep(seconds)
            else:
                page.wait_for_timeout(seconds * 1000)
                if page.locator('body[data-state=connected]').count() != 1:
                    raise ValueError('Viewer disconnected')
        def observe(metrics):
            if scene() != result['scene']:
                raise ValueError('Desktop windows or output changed across connection phases')
            return remote_counters(metrics, proxy, lease)
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
        try:
            summary = measure_period(control, roots, args, settle, phase_result['samples'],
                                     observe=observe, with_wakeups=result['scheduler_wakeups'])
        finally:
            control.request('trace_frames', enabled=False)
        phase_result['measurement'] = summary
        assert all(phase_result['samples'][0]['components'][name][pid]['start_ticks'] == identities[pid]
                   for name, pid in roots.items()), 'Measured root changed between phases'
        assert summary['idle_rendered_frames'] < args.seconds, 'Idle output redraws continuously'
        if lease is None:
            assert summary['remote']['exported_frames'] == 0, 'Frames exported without a consumer'

    def connect(page):
        observation = ViewerMeasurement(page)
        stack.callback(observation.close)
        log = run/'remote-exporter-1.log'
        offset = log.stat().st_size
        started = time.monotonic()
        page.goto(link)
        wait_connected(page)
        first_frame = time.monotonic()
        viewer = observation.read('hd')
        output = result['scene']['output']
        assert (viewer['width'], viewer['height']) == (output['physical_width'], output['physical_height'])
        remote = control.request('remote_input_status')['remote_input']
        assert remote['phase'] == 'active' and remote['browser_lease']
        canvas = page.locator('#desktop canvas').bounding_box()
        page.mouse.move(canvas['x'] + canvas['width'] * .38, canvas['y'] + canvas['height'] * .44)
        page.mouse.down()
        try:
            wait(lambda: control.request('metrics')['pointer_buttons_pressed'] == 1, 'the desktop receives the click')
        finally:
            page.mouse.up()
        wait(lambda: control.request('metrics')['pointer_buttons_pressed'] == 0, 'the desktop releases the click')
        clicked = time.monotonic()
        wait_for_frame_encoding(log, 'tight', offset)
        page.keyboard.press('Meta+F6')
        wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock', 'browser focuses Dock')
        result['connections'].append(dict(viewer=viewer, encoding='tight', lease_generation=remote['lease_generation'],
                                          first_frame_ms=round((first_frame-started)*1000, 2),
                                          click_confirmed_ms=round((clicked-started)*1000, 2)))
        return remote

    phase('never_connected', None, None)
    page = browser.page
    first = connect(page)
    phase('connected', page, first['browser_lease'])
    # Leave an empty tab so closing the actual viewer does not terminate the browser.
    second = page.context.new_page()
    page.close()
    def retired():
        remote = control.request('remote_input_status')['remote_input']
        return remote['phase'] == 'fenced' and remote['terminal_count'] > first['terminal_count']
    wait(retired, 'the original lease was retired')
    phase('disconnected', None, None)
    fresh = connect(second)
    assert fresh['browser_lease'] != first['browser_lease'] and fresh['lease_generation'] > first['lease_generation']
    phase('reconnected', second, fresh['browser_lease'])


def port_closed(port):
    with socket.socket() as probe:
        return probe.connect_ex(('127.0.0.1', port)) != 0


def measured_sources(workspace, product, remote):
    """Hash the running desktop's sources, and the tools driving the measurement."""
    scripts = ['measure-idle-resources.py', 'control_client.py', 'validation.py']
    if product != workspace:
        scripts.extend(['releasectl.py', 'verify-release-bundle.py'])
    runtime = [product/'scripts/run-session.py', product/'scripts/run-session.sh', product/'shell/Shell.qml',
               *sorted((product/'scripts').glob('session_*.py')),
               *sorted((product/'crates/luma-compositor/src').rglob('*.rs'))]
    if remote:
        scripts.extend(['browser_fixture.py', 'validation_remote.py', 'verify-remote-input-integration.py',
                        'remote_measurement.py', 'network_fault.py'])
        runtime.extend([product/'scripts/remote_exporter.py', product/'dependencies/remote-exporter/source.json',
                        *sorted((product/'remote').glob('*.py')), *sorted((product/'remote').glob('*.js')),
                        *sorted((product/'remote').glob('*.c'))])
    sources = {str(path.relative_to(product)): path for path in runtime}
    sources.update({f'scripts/{name}': workspace/'scripts'/name for name in scripts})
    return sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--interval', type=int, default=5)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote', action='store_true', help='measure with a real authenticated Chromium viewer connected')
    parser.add_argument('--headless', action='store_true',
                        help='measure the remote desktop with direct headless capture')
    parser.add_argument('--connection-phases', action='store_true',
                        help='measure the same headless HD desktop before, during and after a connection, then reconnect')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.connection_phases:
        args.headless = args.remote = True
    if args.seconds < 10 or not 1 <= args.interval <= args.seconds:
        parser.error('Use a measurement of at least 10 seconds and an interval within that measurement')
    run = ROOT / '.local/verification' / f'idle-resources-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources, hashes = {}, {}
    result = dict(scope='software-rendered single output, original Qt, GTK, Chromium and XWayland clients',
                  passed=False, remote_service=args.remote, source_sha256=hashes,
                  clock_ticks=CLOCK_TICKS, cpu_affinity=sorted(os.sched_getaffinity(0)), load_average_before=os.getloadavg())
    if not args.connection_phases:
        result.update(connected_browser=args.remote, samples=[])
    session = None
    process = None
    product, bundle = ROOT, None
    roots = {}
    browser_resources = {}
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = tuple(map(path_identity, references))
    try:
        launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        chromium_executable = None
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(bundle_name)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
            if 'chromium' in bundle:
                chromium_executable = product/'.local/chromium/chrome'
            launch = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'),
                      '--store', str(releases.store), 'launch', '--bundle', bundle_name, '--']
        sources = measured_sources(ROOT, product, args.remote)
        hashes.update({name: digest(path) for name, path in sources.items()})
        flags = ['--with-remote'] if args.remote else []
        if args.connection_phases:
            flags = ['--direct-desktop', '--remote-fixed-size']
        elif args.headless:
            flags.append('--headless')
        process = subprocess.Popen([*launch, '--with-demo', '--with-gtk', '--with-chromium',
                                    '--with-x11', *flags, '--output-dir', str(run)], cwd=product,
                                   start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        manifest = run / 'session.json'
        wait(lambda: manifest.exists() or process.poll() is not None, 'isolated desktop starts', 40)
        if process.poll() is not None:
            raise RuntimeError('Isolated desktop exited before measurement')
        session = json.loads(manifest.read_text())
        roots = {name: session[f'{name}_pid'] for name in COMPONENTS}
        result['host_backend'] = session['host_backend']
        if args.headless:
            assert session['host_backend'] == 'headless' and session['display'] is None
            assert not (run/'backend-display.json').exists()
        else:
            roots['xvfb'] = json.loads((run/'backend-display.json').read_text())['server_pid']
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'], roots=roots)
        if bundle:
            proof['verify_compositor'](session, product, bundle)
        else:
            assert session['compositor_build']['profile'] == args.profile
            assert digest(f'/proc/{roots["compositor"]}/exe') == session['compositor_build']['sha256']
        if args.remote:
            from remote_measurement import check_capture
            result['capture'] = check_capture(session, 'headless' if args.headless else 'x11', product, bundle)
            exporter = session['remote_exporter']
            gateway, = set(session['remote_pids']) - {exporter['pid']}
            roots.update(exporter=exporter['pid'], gateway=gateway)
            capture_args = exporter['argv']
            capture_timing = {option: int(capture_args[capture_args.index(option) + 1])
                              for option in ('-wait', '-defer', '-extra_fbur', '-setdefer')
                              if option in capture_args}
            result['remote_exporter'] = {'sha256': exporter['binary_sha256'], 'xdamage': '-xdamage' in capture_args,
                                         'capture_timing_options': capture_timing}
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            def ready():
                state = control.state()['state']
                windows = {w['pid'] for w in state['windows'] if w['mapped'] and w['visible'] and w['buffer']}
                report = json.loads(manifest.read_text())
                return (report.get('shell_ready_ns') and report['shell_pid'] == roots['shell']
                        and {roots[name] for name in ('shell', 'demo', 'gtk', 'chromium', 'x11')} <= windows)

            wait(ready, 'four clients and original Shell present actual buffers')
            if bundle:
                proof['verify_qt'](roots['shell'], product, 'shell/main.py')
                proof['verify_qt'](roots['demo'], product, 'shell/main.py')
                if chromium_executable is not None:
                    assert Path(f'/proc/{roots["chromium"]}/exe').resolve() == chromium_executable
            if args.connection_phases:
                connection_phases(control, roots, args, stack, run, result, browser_resources, chromium_executable)
            elif args.remote:
                settle, result['browser_version'] = browser_dock_focus(
                    stack, run, control, browser_resources, chromium_executable)
            elif args.headless:
                settle = time.sleep
            else:
                settle = time.sleep
                env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

                def send(*keys):
                    subprocess.run(['xdotool', *map(str, keys)], check=True, timeout=5, env=env)

                send('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'private native input focus')
                send('mousemove', 460, 350, 'click', 1)
                wait(lambda: any(w['active'] and w['role'] == 'application' for w in control.state()['state']['windows']),
                     'original application is active before Dock entry')
                send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock', 'idle Dock keyboard focus')
            if not args.connection_phases:
                result['measurement'] = measure_period(control, roots, args, settle, result['samples'])
                print(json.dumps(result['measurement'], ensure_ascii=False), flush=True)
                # The visible clock can change during the sample.
                assert result['measurement']['idle_rendered_frames'] < args.seconds, 'Idle output redraws continuously'
        result['passed'] = True
    except BaseException as error:
        private = (run/'remote-url').read_text().strip().partition('#token=')[2] if (run/'remote-url').exists() else ''
        message, detail = str(error), traceback.format_exc()
        result.update(error=message.replace(private, '<redacted>') if private else message,
                      traceback=detail.replace(private, '<redacted>') if private else detail)
    finally:
        if process and process.poll() is None:
            if session:
                os.kill(session['session_pid'], signal.SIGTERM)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        run.mkdir(parents=True, exist_ok=True)
        if process:
            try:
                out, err = process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                out, err = process.communicate(timeout=5)
            (run / 'launcher.log').write_bytes(out + err)
        cleanup = False
        if session:
            displays = [session[key].lstrip(':') for key in ('display', 'xwayland_display') if session[key]]
            ports = [session['remote']['port']] if args.remote and session['remote'] else []
            owned = list(roots.values())
            if 'display' in browser_resources:
                displays.append(str(browser_resources['display']))
                owned.extend(browser_resources['pids'])
            if 'port' in browser_resources:
                ports.append(browser_resources['port'])
            cleanup = (process.returncode == 0 and not Path(session['runtime']).exists()
                       and all(not Path(f'/tmp/.X11-unix/X{display}').exists() for display in displays)
                       and all(not Path(f'/tmp/.X{display}-lock').exists() for display in displays)
                       and all(process_stat(pid) is None for pid in owned) and all(port_closed(port) for port in ports))
        unchanged = bool(hashes) and all(sources[name].is_file() and digest(sources[name]) == value
                                         for name, value in hashes.items())
        reference_unchanged = tuple(map(path_identity, references)) == reference_before
        result.update(cleanup=cleanup, sources_unchanged=unchanged, reference_display_unchanged=reference_unchanged,
                      passed=result['passed'] and cleanup and unchanged and reference_unchanged)
        if bundle:
            try:
                result['sealed_after_run'] = releases.validate(bundle_name) == (product, bundle)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
            result['passed'] &= result['sealed_after_run']
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
