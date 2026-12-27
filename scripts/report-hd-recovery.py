#!/usr/bin/env python3
"""Replay a sealed 26-window HD recovery run using its supervisor and Shell clocks."""
import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import runpy
from statistics import median


STARTUP = runpy.run_path(str(Path(__file__).with_name('verify-recovery.py')))['startup_timings']
STAMPS = ('fault_sent', 'detected', 'started', 'ready', 'panels_checked', 'pixels')
INTERVALS = (*zip(STAMPS, STAMPS[1:]), ('ready', 'pixels'), ('detected', 'pixels'), ('fault_sent', 'pixels'))
DEFERRED = ('application_menu_instantiated', 'switcher_instantiated', 'dock_hint_instantiated')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def stats(values):
    ordered = sorted(values)
    n = len(ordered)
    return [median(ordered), ordered[math.ceil(n * .95) - 1], ordered[math.ceil(n * .99) - 1], ordered[-1]]


def deferred(record, prefix=''):
    menus = record[prefix + 'workspace_menus']
    return (all(menus[key] is False for key in ('menu_bar', 'dock_desktops', 'dock_menus'))
            and all(record[prefix + key] is False for key in DEFERRED))


def verify_marks(marks, index):
    # The viewer stores a representative pixel for each color band, not the entire scan.
    for name in ('Dock', 'Dock top', 'Dock bottom', 'menu bar'):
        require(len(marks[name]) == 3 and all(type(c) is int and 0 <= c <= 255 for c in marks[name]),
                f'Invalid {name} pixels at {index}')
    warm, cool, violet = marks['Dock top'], marks['Dock'], marks['Dock bottom']
    require(warm[0] > max(warm[1:]) + 60 and cool[2] > cool[0] + 80 and min(violet[0], violet[2]) > violet[1] + 25,
            f'Unexpected Dock samples at {index}')


def check_idle(samples):
    require(samples, 'Missing idle scene')
    for sample in samples:
        frames = sample['frames']
        rollover = sample['clock_before'] != sample['clock_after']
        tick = any(set(frame['surface_commits'] or {}) == {'menu_bar'} for frame in frames)
        credit = int(rollover and tick)
        require(sample['trace_complete'] is True and sample['clock_credit'] == credit
                and sample['frames_in_800ms'] == len(frames) <= 1 + credit, 'Invalid idle interval')
    require(not rollover, 'Missing stable interval after rollover')


def replay_cycles(report, count, read_trace):
    cycles = report['cycles']
    require(count > 0 and len(cycles) == count, 'Incomplete recovery run')
    previous = report['initial_shell']
    end = report['initial_ready_ns']
    groups = defaultdict(list)
    for index, row in enumerate(cycles, 1):
        require((row['cycle'], row['shell_generation'], row['old_pid']) == (index, index + 1, previous)
                and row['pid'] != previous, f'Broken Shell succession at {index}')
        require(end <= row['fault_sent_ns'] <= row['viewer_removed_ns'] <= row['panels_checked_ns'],
                f'Missing old panel removal at {index}')
        require(deferred(row), f'Unexpected early UI creation at {index}')
        verify_marks(row['pixels'], index)
        for a, b in INTERVALS:
            duration = row[b + '_ns'] - row[a + '_ns']
            require(type(duration) is int and duration >= 0, f'Invalid {a} to {b} interval at {index}')
            groups[a + '_to_' + b].append(duration)
        require(groups['detected_to_pixels'][-1] / 1e9 == row['detected_to_pixels_seconds'],
                f'Inconsistent recovery duration at {index}')
        trace = read_trace(index, row['started_ns'])
        recorded = {k: v for k, v in row.items() if k.startswith('startup_') and k.endswith('_phases_seconds')}
        require('startup_phases_seconds' in trace and trace == recorded, f'Inconsistent startup log at {index}')
        for key, phases in trace.items():
            for phase, seconds in phases.items():
                groups[key.removesuffix('_phases_seconds') + '_' + phase].append(round(seconds * 1e9))
        previous, end = row['pid'], row['pixels_ns']
    require(all(len(series) == count for series in groups.values()), 'Missing startup phases')
    detected = groups['detected_to_pixels']
    require([report[k + '_seconds'] for k in ('median', 'p95', 'p99', 'maximum')] ==
            stats([ns / 1e9 for ns in detected]), 'Recorded percentiles differ from the event timestamps')
    missed = [i for i, ns in enumerate(detected, 1) if ns >= 2_000_000_000]
    require(report['over_budget_cycles'] == missed and report['passed'] is (not missed),
            'Two-second budget contradicts the recorded result')
    return dict(passed=not missed, over_budget_cycles=missed, peak_cycle=detected.index(max(detected)) + 1,
                from_signal_at_least_2s=[i for i, ns in enumerate(groups['fault_sent_to_pixels'], 1)
                                        if ns >= 2_000_000_000],
                summary_order=['median', 'p95', 'p99', 'max'],
                summary_ms={key: [round(v / 1e6, 3) for v in stats(series)] for key, series in groups.items()},
                detected_to_pixels_ns=detected, fault_sent_to_pixels_ns=groups['fault_sent_to_pixels'])


def summarize(directory, count, manifest=None):
    data = (directory/'result.json').read_bytes()
    result = json.loads(data)
    bundle = result['installed_bundle'].copy()
    if manifest is not None:
        saved = json.loads(manifest.read_bytes())
        require(all(saved[k] == v for k, v in bundle.items()), 'Wrong archived manifest')
        bundle['payload'] = saved['payload']
    require('payload' in bundle, 'This older result needs --manifest pointing to its bundle.json')
    require(bundle['name'] and re.fullmatch('[0-9a-f]{40}', bundle['commit'])
            and bundle['payload']['entries'] > 0 and re.fullmatch('[0-9a-f]{64}', bundle['payload']['sha256']),
            'Missing bundle identity')
    require(bundle['profile'] == result['core']['profile'] == 'release'
            and all(result[k] is True for k in ('cleanup', 'reference_display_unchanged', 'sealed_after_run',
                                               'sources_unchanged', 'toolkits', 'large_snapshot')),
            'Incomplete release, isolation or cleanup checks')
    viewer = result['hd_connection']['viewer']
    require(result['host_backend'] == result['capture']['backend'] == 'headless' and result['gpu_validation'] is False
            and result['input'] == 'HD Chromium' and viewer['mode'] == 'hd' and viewer['dpr'] == 1
            and viewer['connected'] and viewer['interactive'] and viewer['bandwidth_mode'] == 'automatic'
            and result['remote_terminal'] == dict(phase='fenced', allows_input=False, terminal_count=1),
            'Inconsistent HD session or retirement')
    checks = result['checks']
    require(len(checks) >= 13 and all(c['passed'] is True for c in checks)
            and len(result['original_windows']) == 26 and result['large_snapshot_bytes'] > 65536
            and any(c.get('windows') == 22 and c.get('payload_bytes') == result['large_snapshot_bytes'] for c in checks)
            and deferred(result, 'initial_'), 'Incomplete window fixture or functional checks')
    sources = result['source_sha256']
    require(sources['shell/Shell.qml'] == result['bundle_shell_sha256'], 'Unexpected Shell source')
    check_idle(result['idle_scene_samples'])
    replay = replay_cycles(result, count, lambda i, start: STARTUP(directory/f'shell-{i}.log', start))
    return dict(run=directory.name, result_sha256=hashlib.sha256(data).hexdigest(), bundle=bundle,
                browser=result['browser'], viewer=viewer, capture=result['capture'], core=result['core'],
                sources={k: sources[k] for k in ('scripts/verify-recovery.py', 'scripts/validation_recovery_viewer.py',
                                                 'tests/clients/switcher_budget.py', 'shell/Shell.qml')},
                checks=len(checks), windows=len(result['original_windows']), snapshot_bytes=result['large_snapshot_bytes'],
                cycles=count, **replay)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path, help='directory with result.json and shell-N.log')
    parser.add_argument('--cycles', type=int, default=100, help='expected complete cycle count')
    parser.add_argument('--manifest', type=Path, help='bundle.json for results that predate payload recording')
    args = parser.parse_args()
    try:
        summary = summarize(args.run, args.cycles, args.manifest)
        print(json.dumps(summary, indent=2, allow_nan=False))
    except (AssertionError, KeyError, OSError, TypeError, ValueError) as error:
        parser.error(str(error) or 'Invalid startup trace')
    raise SystemExit(0 if summary['passed'] else 1)
