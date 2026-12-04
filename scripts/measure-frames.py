#!/usr/bin/env python3
"""CPU wall-time frame observations in the isolated software reference session."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def summary(values):
    values = sorted(values)
    return {'count': len(values), 'min': values[0], 'p50': values[math.ceil(len(values) * .5) - 1],
            'p95': values[math.ceil(len(values) * .95) - 1], 'p99': values[math.ceil(len(values) * .99) - 1],
            'max': values[-1]}


def cpu_seconds(pid):
    fields = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')


def wait_for_idle(control):
    last_count = None
    stable_since = time.monotonic()

    def settled():
        nonlocal last_count, stable_since
        count = control.request('metrics')['rendered_frames']
        now = time.monotonic()
        if count != last_count:
            last_count, stable_since = count, now
        return now - stable_since >= .5

    wait(settled, 'visible desktop finishes repainting before the idle sample')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--seconds', type=float, default=5)
    parser.add_argument('--expect-retained-host', action='store_true')
    args = parser.parse_args()
    if not 5 <= args.seconds <= 30:
        parser.error('seconds must be in 5..30')
    run = ROOT / '.local/verification' / f"frames-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'software winit CPU wall times; one animated native Qt window and Dock',
              'gpu_validation': False, 'presentation_deadline_validation': False, 'cases': [],
              'requested_profile': args.profile, 'sample_seconds': args.seconds,
              'load_average_before': list(os.getloadavg())}
    process = fixture = session = None
    try:
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--max-output-size', '3200x2400', '--profile', args.profile,
                                    '--output-dir', str(run)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        session_path = run / 'session.json'

        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            if session_path.exists():
                snapshot = json.loads(session_path.read_text())
                if snapshot.get('shell_ready_ns') and snapshot['shell_status'] == 'running':
                    return snapshot

        session = wait(ready, 'frame session with both Shell panels mapped', 40)
        result['compositor_build'] = session['compositor_build']
        assert result['compositor_build']['profile'] == args.profile
        environment, qt_build = prepare(dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache'),
            LUMA_FRAME_FIXTURE_LOG=str(run / 'fixture.json')), 'luma')
        result['qt_build'] = qt_build
        with (run / 'frame-probe.log').open('wb') as log:
            fixture = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), str(ROOT / 'tests/clients/frame_probe.py')],
                env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        def animation(command):
            fixture.stdin.write((command + '\n').encode())
            fixture.stdin.flush()
        with ControlClient(session['runtime']) as control:
            result['render_backend'] = control.request('metrics')['render_backend']
            wait(lambda: any(w['pid'] == fixture.pid for w in control.state()['state']['windows']), 'native frame fixture')
            assert control.request('metrics')['frame_trace']['enabled'] is False
            assert control.request('trace_frames', enabled='yes')['reason'] == 'invalid_enabled'
            for scale in [1, 2]:
                configuration = control.request('configure_output', width=1280, height=800, scale=scale)
                assert configuration['status'] == 'accepted', configuration
                wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == configuration['configuration_id'], 'output')
                wait_for_idle(control)
                assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
                before = control.request('metrics')['rendered_frames']
                idle_cpu_started = cpu_seconds(session['compositor_pid'])
                idle_started = time.monotonic()
                time.sleep(1.2)
                idle_cpu = cpu_seconds(session['compositor_pid']) - idle_cpu_started
                idle_elapsed = time.monotonic() - idle_started
                idle = control.request('metrics')
                assert idle['rendered_frames'] - before <= 1, idle
                animation('start')
                time.sleep(.8)
                assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
                samples = {}
                generation = control.request('metrics')['frame_trace']['generation']
                before_cpu = cpu_seconds(session['compositor_pid'])
                started = time.monotonic()
                polls = []
                while time.monotonic() - started < args.seconds:
                    trace = control.request('metrics')['frame_trace']
                    assert trace['enabled'] and trace['generation'] == generation
                    assert len(trace['samples']) <= trace['capacity'] == 128
                    for sample in trace['samples']:
                        samples[sample['index']] = sample
                    polls.append({'total': trace['total'], 'kept': len(trace['samples']), 'overwritten': trace['overwritten']})
                    time.sleep(.15)
                elapsed = time.monotonic() - started
                cpu = cpu_seconds(session['compositor_pid']) - before_cpu
                animation('stop')
                time.sleep(.25)
                trace = control.request('metrics')['frame_trace']
                for sample in trace['samples']:
                    samples[sample['index']] = sample
                assert trace['total'] > 128 and len(trace['samples']) == 128, trace['total']
                assert sorted(samples) == list(range(1, trace['total'] + 1)), 'measurement reader lost samples'
                records = [samples[key] for key in sorted(samples)]
                for item in records:
                    assert item['physical_size'] == [1280 * scale, 800 * scale]
                    assert sum(item['surface_commits'].values()) == item['pending_commits'], item
                    parts = item['bind_render_us'] + item['submit_us'] + item['post_submit_us']
                    assert 0 <= item['total_us'] - parts <= 2
                assert any(item['surface_commits'].get('application') for item in records)
                timing = {name: summary([item[name] for item in records if item[name] is not None]) for name in
                    ('interval_us', 'oldest_commit_wait_us', 'redraw_request_wait_us', 'bind_render_us', 'submit_us',
                     'post_submit_us', 'total_us')}
                case = {'scale': scale, 'idle_frames_in_1_2s': idle['rendered_frames'] - before,
                        'idle_cpu_seconds': idle_cpu, 'idle_wall_seconds': idle_elapsed,
                        'cpu_seconds_during_polling': cpu, 'polling_wall_seconds': elapsed, 'timing_us': timing,
                        'samples': records, 'polls': polls, 'trace_total': trace['total'], 'trace_capacity': 128,
                        'overwritten': trace['overwritten']}
                retained = [item['retained_host_damage'] for item in records if 'retained_host_damage' in item]
                if retained:
                    case['retained_host'] = {'frames': len(retained),
                        'damage_pixels': summary([row['damaged_pixels'] for row in retained])}
                if args.expect_retained_host:
                    assert len(retained) == len(records)
                    assert all(row['target_pixels'] == 1280 * 800 * scale**2 for row in retained)
                    assert any(0 < row['damaged_pixels'] < row['target_pixels'] for row in retained)
                result['cases'].append(case)
                image = capture(session['display'], session['xauthority'], run / f'frame-{scale}x.png', session['host_window'])
                geometry = next(w for w in control.state()['state']['windows'] if w['pid'] == fixture.pid)
                visible_sequence = sum((1 << bit) if sum(image.getpixel(((geometry['x'] + 30 + bit * 12) * scale,
                    (geometry['y'] + 28) * scale))[:3]) > 384 else 0 for bit in range(16))
                assert visible_sequence > 0
                case.update(visible_sequence=visible_sequence, geometry=geometry)
                assert control.request('trace_frames', enabled=False)['status'] == 'accepted'
                disabled = control.request('metrics')['frame_trace']
                assert not disabled['enabled'] and disabled['samples'] == [] and disabled['total'] == 0
                print(scale, timing, flush=True)
            animation('quit')
            fixture.wait(timeout=5)
            result['fixture'] = json.loads((run / 'fixture.json').read_text())
            assert result['fixture']['ticks'] > 256
            assert result['cases'][-1]['visible_sequence'] == result['fixture']['ticks']
            assert result['cases'][-1]['visible_sequence'] > result['cases'][0]['visible_sequence']
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        if fixture and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            owned = [session['session_pid'], session['compositor_pid'], session['shell_pid'],
                     session['host_keyboard']['xvfb_pid'], *([fixture.pid] if fixture else [])]
            display = session['display'][1:].split('.')[0]
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                'display_removed': not Path(f'/tmp/.X11-unix/X{display}').exists()
                    and not Path(f'/tmp/.X{display}-lock').exists(),
                'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned)}
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        result['source_sha256'] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in
            [*sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')), Path(__file__), ROOT / 'tests/clients/frame_probe.py',
             ROOT / 'tests/clients/RenderProbe.qml', ROOT / 'scripts/run-session.py']}
        result['load_average_after'] = list(os.getloadavg())
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'frame measurement failed'))


if __name__ == '__main__':
    main()
