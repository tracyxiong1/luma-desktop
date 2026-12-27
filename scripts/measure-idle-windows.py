#!/usr/bin/env python3
"""Compare one window and a streamed control snapshot on the same idle Headless desktop."""
import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import runpy
import statistics
import tempfile
import time

from control_client import ControlClient
from releasectl import Releases
from remote_measurement import check_capture
from validation import wait
from validation_launch import launch_fifo_fixture
from validation_remote import RemoteInput


SCRIPTS = Path(__file__).resolve().parent
IDLE = runpy.run_path(str(SCRIPTS/'measure-idle-resources.py'))
FIXTURE_WINDOWS = 22


def window_ids(state, notes_pid, fixture_pid):
    apps = [w for w in state['windows'] if w['role'] == 'application' and w['mapped'] and w['buffer']]
    notes = [w for w in apps if w['pid'] == notes_pid]
    extra = [w for w in apps if fixture_pid is not None and w['pid'] == fixture_pid]
    count = FIXTURE_WINDOWS if fixture_pid is not None else 0
    if len(notes) != 1 or len(extra) != count or len(apps) != count+1:
        return None
    if any(w['title'] != '😀'*512 for w in extra):
        return None
    ids = {w['id'] for w in apps}
    return sorted(ids) if len(ids) == len(apps) else None


def counters(metrics):
    remote = metrics['remote_input']
    if remote['phase'] != 'fenced' or remote['allows_input']:
        raise ValueError('The viewer still owns the input lease')
    trace = metrics['frame_trace']
    frames, pixels = IDLE['trace_exports'](trace)
    return dict(lease=remote['lease_generation'], terminal=remote['terminal_count'],
                trace=trace['generation'], exports=frames, pixels=pixels)


def control_latency(records):
    """Summarize complete client round trips, including reply decoding."""
    if not records:
        raise ValueError('Missing control samples')
    summary = dict(count=len(records), percentile_method='nearest rank')
    for name in ('snapshot', 'metrics'):
        durations = [row[name+'_ns'] for row in records]
        if any(type(ns) is not int or ns < 0 for ns in durations):
            raise ValueError('Invalid control duration')
        durations.sort()
        summary[name] = dict(median_ms=statistics.median(durations)/1e6,
                             p95_ms=durations[math.ceil(.95*len(durations))-1]/1e6,
                             max_ms=durations[-1]/1e6)
    return summary


def control_round_trips(control, demo_pid, fixture_pid, result, count):
    """Time complete decoded replies, separately from the idle accounting interval."""
    result.pop('control_latency', None)
    records = result['control_round_trips'] = []
    for _ in range(count):
        previous = control.snapshot
        start = time.monotonic_ns()
        view = control.state()
        decoded = time.monotonic_ns()
        metrics = control.request('metrics')
        finished = time.monotonic_ns()
        if view is previous or window_ids(view['state'], demo_pid, fixture_pid) != result['windows']:
            raise ValueError('Missing fresh snapshot of the original windows')
        size = len(json.dumps(view, ensure_ascii=False, separators=(',', ':')).encode()) + 1
        if (size > 65536) != (fixture_pid is not None):
            raise ValueError('Snapshot crossed the single-write budget during sampling')
        if counters(metrics) != result['after']:
            raise ValueError('Input ownership or frame delivery changed during control sampling')
        records.append(dict(start_ns=start, snapshot_ns=decoded-start, metrics_ns=finished-decoded,
                            snapshot_bytes=size))
    result['control_latency'] = control_latency(records)


def measure(control, roots, seconds, result, fixture_pid=None, *, control_samples=0):
    def inspect():
        view = control.state()
        ids = window_ids(view['state'], roots['demo'], fixture_pid)
        if ids:
            size = len(json.dumps(view, ensure_ascii=False, separators=(',', ':')).encode()) + 1
            return ids, size

    def reading():
        sample = IDLE['sample'](control, roots, with_wakeups=True)
        if all(sample['coherent'].values()):
            return sample

    expected, _ = wait(inspect, 'the original editor and all expected windows have real buffers')
    time.sleep(2)
    before = inspect()
    if not before or before[0] != expected:
        raise ValueError('Window set changed before the measurement')
    ids, size = before
    result.update(windows=ids, snapshot_bytes=size)
    if fixture_pid is not None and size <= 65536:
        raise ValueError('The fixture did not require a streamed snapshot')
    start = result['before'] = counters(control.request('metrics'))
    samples = result['samples'] = []
    samples.append(wait(reading, 'coherent CPU counters at the beginning of the interval'))
    time.sleep(seconds)
    samples.append(wait(reading, 'coherent CPU counters at the end of the interval'))
    end = result['after'] = counters(control.request('metrics'))
    result['summary'] = summary = IDLE['summarize'](samples)
    if start != end:
        raise ValueError('Input ownership, frame tracing or exported pixels changed while idle')
    after = inspect()
    def root_ids(sample):
        return {k: sample['components'][k][pid]['start_ticks'] for k, pid in roots.items()}

    if not after or after[0] != ids or root_ids(samples[0]) != root_ids(samples[1]):
        raise ValueError('A measured window or desktop process was replaced')
    if fixture_pid is not None:
        if after[1] <= 65536:
            raise ValueError('The final snapshot no longer required streaming')
        for sample in samples:
            if not any(fixture_pid in group for group in sample['components'].values()):
                raise ValueError('Missing fixture CPU accounting')
    if summary['desktop_totals']['cpu_percent_of_one_core'] is None:
        raise ValueError('Incomplete CPU accounting')
    if not 0 <= summary['idle_rendered_frames'] < seconds:
        raise ValueError('Idle drawing did not settle')
    if control_samples:
        control_round_trips(control, roots['demo'], fixture_pid, result, control_samples)


@contextmanager
def long_titles(product, control, session, run):
    gateway = RemoteInput(session, run, control)
    fixture = None
    try:
        try:
            fixture = launch_fifo_fixture(
                control, session, run, gateway.input,
                desktop_id='org.luma.SwitcherBudget.desktop', name='Budget Probe',
                argv=[product/'.local/venv/bin/python', product/'tests/clients/switcher_budget.py'],
                app_ids=['org.luma.SwitcherBudget'],
                environment={'LUMA_SWITCHER_BUDGET_LOG': run/'long-title-windows.json',
                             'LUMA_SWITCHER_BUDGET_WINDOWS': FIXTURE_WINDOWS})
            wait(lambda: window_ids(control.state()['state'], session['demo_pid'], fixture.pid),
                 'long-title fixture commits every window')
        finally:
            gateway.close(control)
        yield fixture.pid
    finally:
        if fixture is not None:
            try:
                fixture.terminate()
                fixture.wait()
            finally:
                fixture.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--seconds', type=int, default=30, help='duration of each idle period')
    parser.add_argument('--control-samples', type=int, default=0,
                        help='time this many state and metrics round trips after each idle period')
    args = parser.parse_args()
    if args.seconds < 10:
        parser.error('Use a measurement of at least 10 seconds per phase')
    if not 0 <= args.control_samples <= 1000:
        parser.error('Use 0 to 1000 control samples per phase')
    store, name = args.installed_bundle
    proof = runpy.run_path(str(SCRIPTS/'verify-headless.py'))
    product, manifest, launch = proof['SESSION']['installed_launch'](store, name)
    parent = SCRIPTS.parent/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='idle-windows-', dir=parent))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir(mode=0o700)
    report = dict(passed=False, seconds=args.seconds, control_samples=args.control_samples,
                  clock_ticks=IDLE['CLOCK_TICKS'],
                  load_average_before=os.getloadavg(), cpu_affinity=sorted(os.sched_getaffinity(0)),
                  commit=manifest['commit'], payload_sha256=manifest['payload']['sha256'],
                  sources={f.name: IDLE['digest'](f) for f in (
                      Path(__file__), SCRIPTS/'measure-idle-resources.py', SCRIPTS/'verify-headless.py',
                      SCRIPTS/'verify-session-profile.py', SCRIPTS/'validation_launch.py',
                      SCRIPTS/'validation_remote.py', SCRIPTS/'remote_measurement.py',
                      SCRIPTS/'control_client.py', SCRIPTS/'control_frames.py')})
    try:
        with launch(run, home, None, remote=True, extra_args=['--headless']) as (process, session):
            roots = {k: session[k+'_pid'] for k in ('session', 'compositor', 'shell', 'demo', 'dbus')}
            roots.update(gateway=session['remote']['pid'], exporter=session['remote_exporter']['pid'])
            report['roots'] = roots
            assert set(session['remote_pids']) == {roots['gateway'], roots['exporter']}
            exe = Path('/proc', str(roots['compositor']), 'exe')
            assert exe.resolve(strict=True) == (product/'target'/manifest['profile']/'luma-compositor').resolve()
            assert IDLE['digest'](exe) == session['compositor_build']['sha256']
            report['capture'] = check_capture(session, 'headless', product, manifest)
            with ControlClient(session['runtime']) as control:
                report['backend'] = proof['check_backend'](run, session, control)
                assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
                measure(control, roots, args.seconds, report.setdefault('before_connection', {}),
                        control_samples=args.control_samples)
                with long_titles(product, control, session, run) as pid:
                    measure(control, roots, args.seconds, report.setdefault('after_disconnect', {}), pid,
                            control_samples=args.control_samples)
                small, large = report['before_connection'], report['after_disconnect']
                assert large['before']['terminal'] > small['after']['terminal']
                assert small['windows'][0] in large['windows']
        assert process.returncode == 0 and not (run/'remote-url').exists()
        report['passed'] = True
    except BaseException as error:
        report['error'] = type(error).__name__
        raise
    finally:
        try:
            report['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
        finally:
            report['passed'] &= report.get('sealed_after_run', False)
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    if not report['passed']:
        raise AssertionError('Bundle changed during the measurement')


if __name__ == '__main__':
    main()
