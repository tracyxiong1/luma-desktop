"""Normalize only measured values. Pool observations, never percentiles or per-run rates."""
from collections import defaultdict
import math
from statistics import mean, median

STALL_MS = 150
# The fixed CI relay delays both directions. Allow 1 ms for browser clock rounding.
INPUT_MIN_MS = 20 - 1
PHASES = ('never_connected', 'connected', 'disconnected', 'reconnected')
PRECISION_SCOPES = {n: f'2× · 4 Mbps · 90 ms · {n} 层渐变' for n in (0, 2, 6)}
PRECISION_DURATION_MS = (64 - 1) * 40
PRECISION_TOLERANCE_MS = 250
PRECISION_TIMES = {
    'precision_wheel': 'first_wheel_ms', 'precision_guest': 'first_guest_ms',
    'precision_mark': 'first_mark_ms', 'precision_gap': 'max_gap_ms', 'precision_restore': 'restored_ms',
}
TASKS = {
    'reliability': ('first_use', 'edit', 'clipboard', 'resume'),
    'apps': ('first_use', 'web', 'files', 'switch'),
    'agent': ('first_use', 'handoff', 'agent_edit', 'agent_replace', 'reclaim'),
}
UNITS = {
    'stalls': '/min', 'pss': 'MiB', 'traffic': 'KiB', 'tail_traffic': 'KiB', 'downlink': 'B/s', 'redraw': 'fps',
    'cpu': '% core', 'component_cpu': '% core', 'component_pss': 'MiB',
    **dict.fromkeys(('reconnect_rate', 'workflow', 'input_accuracy', 'agent_tasks', 'crash_free',
                     'travel', 'exact', 'cold_wheel', 'settled_exact', 'precision_valid'), '%'),
}


def number(row, key):
    value = row[key] if isinstance(row, list) else row.get(key)
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError(f'invalid or missing {key}')
    return value


def observe(report, key, scope, values, unit='ms'):
    values = list(values)
    if not values:
        raise ValueError(f'no samples for {key}')
    for i in range(len(values)):
        number(values, i)
    report['metrics'].append(dict(key=key, scope=scope, unit=unit, values=values))


def ratio(report, key, scope, count, total, unit='%'):
    if total <= 0 or count < 0 or (unit == '%' and count > total):
        raise ValueError(f'invalid denominator or count for {key}')
    report['metrics'].append(dict(key=key, scope=scope, unit=unit, count=count, total=total))


def valid_precision_time(key, value, duration=None):
    """Apply the same flight-time and gesture bounds on capture and replay."""
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    # The relay adds 45 ms in each direction. Allow 1 ms clock rounding.
    if key in ('precision_wheel', 'precision_guest'):
        return value >= 44
    if key == 'precision_restore':
        return 120 <= value <= 6000
    # A saved summary retains individual samples but not gesture durations.
    within = value <= duration if duration is not None else value < PRECISION_DURATION_MS + PRECISION_TOLERANCE_MS
    return within and ((key == 'precision_mark' and value >= 89) or (key == 'precision_gap' and value > 0))


def precision(data, report):
    """Keep page events, confirmed viewer motion and the paired restoration distinct."""
    rounds = data['rounds']
    settings = ('scale', 'mbps', 'rtt_ms', 'steps', 'step_px', 'period_ms')
    if (type(rounds) is not int or rounds < 1 or len(data['gestures']) != rounds * 6 or
            tuple(number(data, k) for k in settings) != (2, 4, 90, 64, 24, 40)):
        raise ValueError('unexpected precision scroll protocol or gesture count')
    report['core'] = data['compositor_sha256']
    report['guest_browser'] = data.get('guest_browser')
    groups = {n: [] for n in PRECISION_SCOPES}
    for i, row in enumerate(data['gestures']):
        seq = i + 1
        layers = (0, 2, 6)[seq % 3]
        phase = (i // 3 * 5 + seq % 3 * 3 + i // 24) % 8 * 150
        if (row['seq'], row['layers'], row['phase_ms']) != (seq, layers, phase):
            raise ValueError('unexpected precision scroll load, order or start phase')
        groups[layers].append(row)
        if row['failures']:
            report['issues'].append(f"gesture {seq} · " + ', '.join(row['failures']))
            continue
        duration = number(row, 'duration_ms')
        distance = (1 if seq % 2 else -1) * 1536
        if (row['failures'] != [] or abs(duration - PRECISION_DURATION_MS) >= PRECISION_TOLERANCE_MS or
                row['travel'] != dict(wayland=distance, dom=distance, offset=distance) or
                not number(row['viewer32'], 'count')):
            raise ValueError('inconsistent precision scroll evidence')
        for key, field in PRECISION_TIMES.items():
            if key == 'precision_restore' and seq % 2:
                continue
            value = number(row['viewer32'] if key == 'precision_gap' else row, field)
            if not valid_precision_time(key, value, duration):
                raise ValueError('inconsistent precision scroll evidence')
    for layers, rows in groups.items():
        scope = PRECISION_SCOPES[layers]
        ratio(report, 'precision_valid', scope, sum(not row['failures'] for row in rows), len(rows))
        # Never rank the faster subset of a partially failed run.
        if report['issues'] or report['execution'] != 'passed':
            continue
        for key, field in PRECISION_TIMES.items():
            values = (number(row['viewer32'] if key == 'precision_gap' else row, field)
                      for row in rows if key != 'precision_restore' or row['seq'] % 2 == 0)
            observe(report, key, scope, values)


def motion(row, report, scope):
    """Only adjacent visible changes between the first and last input count."""
    if 'active_gaps_ms' not in row:
        return  # Older results support the existing scroll table only.
    gaps = row['active_gaps_ms']
    duration = number(row, 'active_ms')
    if not isinstance(gaps, list) or not gaps or not duration:
        raise ValueError('missing active motion intervals')
    observe(report, 'motion', scope, gaps)
    if min(gaps) <= 0 or sum(gaps) > duration + .001:
        raise ValueError('scroll intervals exceed input duration')
    ratio(report, 'stalls', scope, sum(g > STALL_MS for g in gaps), duration / 60000, '/min')


def latency(data, report):
    kind = data['input_kind']
    if kind not in ('keyboard', 'pointer', 'pointer-release') or data.get('window_pixels_only'):
        raise ValueError('expected key or pointer to canvas samples')
    if not data['cases'] or len(data['cases']) != len(data['links']) * len(data['scales']):
        raise ValueError('incomplete latency cases')
    for case in data['cases']:
        scope = (f"{data['browser_family']} · {data['backend']} · {data['viewer_mode']} · "
                 f"{number(case, 'scale'):g}× · {case['name']}" + (' · load' if data['background_load'] else ''))
        samples = case['samples']
        if (len(samples) != number(data, 'samples_per_case') or len(samples) < 20
                or any(s.get('trusted') is not True for s in samples)
                or any(type(s['sequence']) is not int or s['sequence'] < 0 or s['sequence'] != samples[0]['sequence'] + i
                       for i, s in enumerate(samples))):
            raise ValueError('missing, repeated or untrusted input samples')
        values = [number(s, 'latency_ms') for s in samples]
        if case['name'] == 'rtt20-50mbps':
            # A profile label alone does not establish a relayed round trip.
            traffic = case['relay_bytes_during_samples']
            if (number(case, 'propagation_rtt_ms') != 20 or number(case, 'bits_per_second_each_direction') != 50_000_000
                    or not number(traffic, 'up') or not number(traffic, 'down')):
                raise ValueError('unexpected latency relay settings or missing bidirectional traffic')
            previous = 0
            for sample, value in zip(samples, values):
                start, end = number(sample, 'start_ms'), number(sample, 'observed_ms')
                if start < previous or value < INPUT_MIN_MS or not math.isclose(end - start, value):
                    raise ValueError('impossible input-to-canvas timing')
                previous = end
        if number(case['summary'], 'count') != len(values) or not math.isclose(
                number(case['summary'], 'p95_ms'), percentile(sorted(values), 95)):
            raise ValueError('latency summary does not match samples')
        observe(report, kind, scope, values)


def peer_resources(sample, report, scope):
    seconds = number(sample, 'seconds')
    if seconds < 15:
        raise ValueError('incomplete idle window')
    parts = sample['components']
    if 'guest' not in parts or len(parts) < 2:
        raise ValueError('missing guest or desktop process tree')
    for key, field, unit, scale in (('cpu', 'cpu_percent_of_one_core', '% core', 1),
                                   ('pss', 'pss_final_kib', 'MiB', 1024)):
        total = number(sample['desktop_totals'], field)
        guest = number(parts['guest'], field)
        if not math.isclose(total, sum(number(row, field) for row in parts.values())):
            raise ValueError('inconsistent resource totals')
        observe(report, key, scope, [total / scale], unit)
        for name, value in (('desktop', total - guest), ('Chrome', guest)):
            observe(report, 'component_' + key, scope + ' · ' + name, [value / scale], unit)
    observe(report, 'downlink', scope, [number(sample, 'sent_down') / seconds], 'B/s')


def resources(data, report):
    if 'connection_phases' in data:
        phases = [(name, data['connection_phases'][name]) for name in PHASES]
    else:
        phases = [('connected' if data['connected_browser'] else 'local', data)]
    for name, phase in phases:
        sample = phase['measurement']
        scope = f"{data['host_backend']} · {name}"
        total = sample['desktop_totals']
        observe(report, 'cpu', scope, [number(total, 'cpu_percent_of_one_core')], '% core')
        observe(report, 'pss', scope, [number(total, 'pss_final_kib') / 1024], 'MiB')
        seconds = number(sample, 'seconds')
        if not seconds:
            raise ValueError('empty resource window')
        report.setdefault('resource_seconds', {})[name] = seconds
        observe(report, 'redraw', scope, [number(sample, 'idle_rendered_frames') / seconds], 'fps')
        for role in ('compositor', 'session', 'shell', 'gateway', 'exporter'):
            if role in sample.get('components', {}):
                item = sample['components'][role]
                observe(report, 'component_cpu', scope + ' · ' + role,
                        [number(item, 'cpu_percent_of_one_core')], '% core')
                if item.get('pss_final_kib') is not None:
                    observe(report, 'component_pss', scope + ' · ' + role,
                            [number(item, 'pss_final_kib') / 1024], 'MiB')
        if 'remote' in sample:
            observe(report, 'downlink', scope, [number(sample['remote'], 'sent_down') / seconds], 'B/s')
    for i, item in enumerate(data.get('connections', [])):
        scope = 'reconnected' if i else 'connected'
        observe(report, 'connect', scope, [number(item, 'click_confirmed_ms')])


def sharpness(data, report):
    network = data['network']
    if network.get('resume_scroll') or network.get('standard') or network.get('motion_jpeg'):
        raise ValueError('expected uninterrupted HD refinement')
    # Sidebar probes start after a resize, not at the last wheel input.
    for key in ('grid_refinement', 'settings_refinement'):
        row = data[key]
        scope = f"{key.split('_')[0]} · {number(network, 'mbps'):g} Mbps · {number(network, 'rtt_ms'):g} ms"
        if number(row, 'different_pixels') or (key == 'settings_refinement' and number(row, 'coverage_difference')):
            report['issues'].append(f'{scope} differs from the lossless reference')
            continue
        if row.get('settled_ms') is None:
            report['missing'].append(f'{scope} has no observed pixel change')
            continue
        settled = number(row, 'settled_ms')
        if not row['changes'] or settled != row['changes'][-1] or settled < number(row, 'baseline_ms'):
            raise ValueError('invalid screen settling time')
        observe(report, 'sharpness', scope, [settled])
        if row.get('lossless_ms') is not None:
            observe(report, 'lossless', scope, [number(row, 'lossless_ms')])


def outcomes(rows, field='passed'):
    if not rows or any(type(row.get(field)) is not bool for row in rows):
        raise ValueError('missing attempt outcome')
    return sum(row[field] for row in rows), len(rows)


def recovery(data, report):
    if data.get('idle_recovery') or 'fault_phase' in data:
        phase = data.get('fault_phase')
        if data.get('idle_recovery') is not True or not isinstance(phase, dict):
            raise ValueError('missing idle recovery timing')
        for sent, reply in (('probe', 'echo'), ('pixel', 'frame')):
            if not number(phase, reply + '_age_ms') <= number(phase, sent + '_age_ms') <= 250:
                raise ValueError('idle recovery cut outside probe cycle')
    scope = f"{data['fault_resolution']} · {number(data, 'bits_per_second')/1e6:g} Mbps · {number(data, 'rtt_ms'):g} ms"
    if 'reconnect_attempts' in data:
        attempts = data['reconnect_attempts']
        passed, total = outcomes(attempts, 'confirmed')
        ratio(report, 'reconnect_rate', scope, passed, total)
        if passed != total:
            report['issues'].append('reconnect did not restore interaction')
        if passed:
            observe(report, 'reconnect_input', scope,
                    (number(row, 'interactive_ms') for row in attempts if row['confirmed']))
    else:
        report['missing'].append('no confirmed reconnect attempts')
    for key in ('detection_s', 'recovery_s', 'after_detection_s'):
        if data.get('passed') or data.get(key) is not None:
            observe(report, key, scope, [number(data, key) * 1000])


def workflow(data, report):
    name = data['workflow']
    tasks = data['tasks']
    if data.get('passed') is True and tuple(row['name'] for row in tasks) != TASKS[name]:
        raise ValueError('incomplete workflow')
    if 'crash_free' in data and type(data['crash_free']) is bool:
        ratio(report, 'crash_free', name, int(data['crash_free']), 1)
        if not data['crash_free']:
            report['issues'].append('session failed or a component restarted')
    else:
        report['missing'].append('session termination unknown')
    if tasks or 'session_start' in data['events']:
        passed, total = outcomes(tasks) if tasks else (0, 0)
        ratio(report, 'workflow', name, int(data.get('passed') is True and passed == total == len(TASKS[name])), 1)
        if passed != total:
            report['issues'].append('workflow task failed')
    events = data['events']
    if 'first_interaction_confirmed' in events:
        observe(report, 'startup', name, [number(events, 'first_interaction_confirmed') - number(events, 'session_start')])
    elif data['passed']:
        raise ValueError('missing first interaction')
    if name == 'reliability':
        if data['inputs'] or data['passed']:
            passed, total = outcomes(data['inputs'])
            if data.get('passed') and total != 7:
                raise ValueError('incomplete Notes inputs')
            ratio(report, 'input_accuracy', 'Notes', passed, total)
            if passed != total:
                report['issues'].append('incorrect Notes input')
    elif name == 'agent':
        actions = [row for row in tasks if row['name'] in ('agent_edit', 'agent_replace')]
        if actions:
            ratio(report, 'agent_tasks', 'Notes · CLI', *outcomes(actions))
        if 'delegated' in events:
            observe(report, 'handoff', 'CLI', [number(events, 'delegated') - number(events, 'handoff_approved')])
        if data.get('passed'):
            observe(report, 'reclaim', 'Core', [number(data, 'reclaim_ms')])


def percentile(ordered, p):
    return ordered[(len(ordered) * p - 1) // 100]


def summarize(reports):
    groups = defaultdict(list)
    for report in reports:
        for item in report.get('metrics', []):
            # Failures count against success rates. Never use a partial timing run as a baseline.
            if 'values' in item and report['execution'] != 'passed':
                continue
            groups[report['scenario'], item['key'], item['scope'], item['unit']].append(item)
    rows = []
    for (scenario, key, scope, unit), items in groups.items():
        row = dict(scenario=scenario, key=key, scope=scope, unit=unit, runs=len(items))
        if 'values' in items[0]:
            values = sorted(v for item in items for v in item['values'])
            row.update(n=len(values), p50=percentile(values, 50), p95=percentile(values, 95),
                       p99=percentile(values, 99), maximum=values[-1])
            row['stat'] = ('p95' if len(values) >= 20 else 'median') if unit == 'ms' else 'mean'
            row['value'] = (row['p95'] if row['stat'] == 'p95' else median(values)) if unit == 'ms' else mean(values)
        else:
            count, total = (sum(item[field] for item in items) for field in ('count', 'total'))
            row.update(count=count, total=total, stat='ratio', value=count / total * (100 if unit == '%' else 1))
        rows.append(row)
    return rows
