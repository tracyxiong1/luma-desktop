"""Compare like-for-like runs, enforce release budgets and score paired trials."""
from collections import Counter
import json
import math
from statistics import median

from .evaluate import PEERS, status, validate_scroll_clock, validate_short_release
from .metrics import (INPUT_MIN_MS, PHASES, PRECISION_SCOPES, PRECISION_TIMES, STALL_MS, UNITS,
                      number, summarize, valid_precision_time)


DIRTY = 'checkout changed or dirty; build provenance unverified'
CI = ('keyboard', 'pointer', 'grid', 'reliability')
CI_SUITES = {'ci': CI, 'ci-full': CI + ('sharpness', 'resources', 'recovery', 'apps', 'agent')}
PEER_PROBES = {'pair': 'tiger', 'x11vnc': 'x11vnc', 'kasm': 'kasm', 'wayvnc': 'wayvnc'}
SUITES = {'latency': ('keyboard', 'pointer'), 'scroll': ('grid', 'pair'),
          'peers': ('pair', 'x11vnc'), **CI_SUITES,
          'all': ('keyboard', 'pointer', 'grid', 'pair', 'sharpness', 'resources',
                  'recovery', 'reliability', 'apps', 'agent', 'x11vnc', 'precision')}
# Initial release budgets, independent of the other VNC products. These are
# upper bounds except for success rates, which must be 100%.
CI_INPUT = 'chromium · headless · hd · 2× · rtt20-50mbps'
CI_GRID = ('HD #1 · 30 Mbps', 'HD #2 · 1.5 Mbps', 'HD #3 · 4 Mbps')
# probe, key, scope, statistic, limit, minimum samples per run
CI_RULES = [
    *((kind, kind, CI_INPUT, 'p95', 85, 100) for kind in ('keyboard', 'pointer')),
    *(('grid', 'motion', scope, 'p95', 100, 20) for scope in CI_GRID),
    *(('grid', 'motion', scope, 'maximum', STALL_MS, 20) for scope in CI_GRID),
    *(('grid', 'first_change', scope, 'maximum', 350, 1) for scope in CI_GRID),
    ('reliability', 'startup', 'reliability', 'maximum', 15000, 1),
    ('reliability', 'workflow', 'reliability', 'value', 100, 1),
    ('reliability', 'crash_free', 'reliability', 'value', 100, 1),
    ('reliability', 'input_accuracy', 'Notes', 'value', 100, 7),
]
# Additional short probes for machines with the full local desktop
# dependencies. The release gate never requires another vendor's binaries.
FULL_RULES = [
    *(('sharpness', 'sharpness', f'{app} · 2 Mbps · 90 ms', 'maximum', 2500, 1)
      for app in ('grid', 'settings')),
    *(('resources', key, f'headless · {phase}', 'maximum', limit, 1)
      for phase in PHASES for key, limit in (('cpu', 12), ('pss', 768), ('redraw', .5), ('downlink', 256))),
    *(('resources', 'connect', scope, 'maximum', 2500, 1) for scope in ('connected', 'reconnected')),
    ('recovery', 'reconnect_rate', 'hd · 4 Mbps · 90 ms', 'value', 100, 1),
    ('recovery', 'reconnect_input', 'hd · 4 Mbps · 90 ms', 'maximum', 8000, 1),
    *((app, key, app, 'value', 100, 1) for app in ('apps', 'agent') for key in ('workflow', 'crash_free')),
    *((app, 'startup', app, 'maximum', 15000, 1) for app in ('apps', 'agent')),
    ('agent', 'agent_tasks', 'Notes · CLI', 'value', 100, 2),
    ('agent', 'handoff', 'CLI', 'maximum', 5000, 1),
    ('agent', 'reclaim', 'Core', 'maximum', 100, 1),
]
# For relative comparisons a candidate must exceed BOTH the noise floor
# and the percentage margin. A zero baseline still has a meaningful limit.
FLOOR = {'cpu': .5, 'component_cpu': .25, 'component_pss': 16, 'pss': 16, 'traffic': 64, 'downlink': 100,
         'tail_traffic': 16, 'drain': 250,
         'redraw': .1, 'startup': 500, 'connect': 100, 'handoff': 100, 'reclaim': 10,
         'first_change': 25, 'notch': 25, 'sharpness': 100, 'lossless': 100,
         'precision_mark': 25, 'precision_gap': 25, 'precision_restore': 120,
         'detection_s': 150, 'recovery_s': 250, 'after_detection_s': 150, 'reconnect_input': 250}


def identity(row):
    return tuple(row[k] for k in ('scenario', 'key', 'scope', 'unit'))


def complete_idle_windows(report):
    # Allow less than one sampling interval of skew in each 15 s window.
    seconds = report.get('resource_seconds')
    return isinstance(seconds, dict) and all(
        type(seconds.get(phase)) in (int, float) and seconds[phase] >= 14 for phase in PHASES)


def has_samples(report, key, scope, minimum):
    unit = UNITS.get(key, 'ms')
    rows = [m for m in report['metrics'] if m['key'] == key and m['scope'] == scope]
    if len(rows) != 1 or rows[0]['unit'] != unit:
        return False
    row = rows[0]
    count = row.get('total', 0) if unit in ('%', '/min') else len(row.get('values', []))
    # Each key / pointer batch has a fixed schedule. Extra observations
    # would change the weight of a repetition in the pooled percentile.
    if key in ('keyboard', 'pointer'):
        return count == minimum and min(row['values']) >= INPUT_MIN_MS
    if key == 'motion' and any(value <= 0 for value in row.get('values', [])):
        return False
    return count >= minimum


def complete_probe(report):
    # A standalone probe uses the same protocol as its CI invocation.
    # Enforce the evidence requirements without applying absolute budgets.
    name = report.get('probe')
    if name == 'precision':
        expected = {(key, scope) for scope in PRECISION_SCOPES.values()
                    for key in (*PRECISION_TIMES, 'precision_valid')}
        if (not report.get('guest_browser') or len(report['metrics']) != len(expected) or
                {(row['key'], row['scope']) for row in report['metrics']} != expected):
            return False
        for row in report['metrics']:
            key = row['key']
            if key == 'precision_valid':
                if row.get('count') != 8 or row.get('total') != 8 or row.get('unit') != '%':
                    return False
                continue
            values = row.get('values', [])
            if row['unit'] != 'ms' or len(values) != (4 if key == 'precision_restore' else 8):
                return False
            if not all(valid_precision_time(key, value) for value in values):
                return False
        return True
    if report['scenario'] == 'pair':
        # A one-off pair need not cover both orders, but every endpoint
        # still has to supply its full input sequence in each repetition.
        peer = report.get('peer')
        # Keep one-off comparisons on the same distance as the leaderboard.
        # Peer image fidelity and cold delivery remain descriptive.
        for item in report['metrics']:
            if (item['key'] == 'travel' or (item['scope'] == f'{peer} · Luma'
                    and item['key'] in ('exact', 'settled_exact', 'cold_wheel'))):
                if item.get('count') != 1:
                    return False
        return peer in PEERS.values() and all(
            complete_pair_samples(report, f'{peer} · {side}') for side in ('Luma', peer))
    if name == 'resources' and not complete_idle_windows(report):
        return False
    return all(has_samples(report, key, scope, minimum)
               for probe, key, scope, _, _, minimum in CI_RULES + FULL_RULES if probe == name)


def repeated_result(reports):
    # Offline bundles replace the local path. The raw result digest survives.
    digests = [r['sha256'] for r in reports if isinstance(r.get('sha256'), str) and r['sha256']]
    return len(digests) != len(set(digests))


def comparable(reports, row, exploratory):
    matching = [r for r in reports if r['scenario'] == row['scenario'] and any(
        all(item[k] == row[k] for k in ('key', 'scope', 'unit')) for item in r['metrics'])]
    # A failed repetition may have no metrics. Do not compare only the
    # successful subset, or pool two builds as if they were one treatment.
    probes = {r.get('probe') for r in matching}
    if len(probes) != 1 or repeated_result(matching) or len(matching) != sum(r['scenario'] == row['scenario'] and
                                               r.get('probe') in probes for r in reports):
        return None
    for key in ('core', 'runtime_sha256', 'checkout_before', 'shell_qml_seeded'):
        if len({json.dumps(r.get(key), sort_keys=True) for r in matching}) != 1:
            return None
    fingerprints = set()
    for r in matching:
        if (r['execution'] != 'passed' or not complete_probe(r)
                or not all(r.get(k) for k in ('command', 'browser', 'core', 'verifier_sha256'))
                or (r['issues'] and (not exploratory or r['issues'] != r.get('timing_issues')))
                or r.get('checkout_before') != r.get('checkout_after')
                or any(not exploratory or note != DIRTY for note in r['missing'])):
            return None
        command = [arg for arg in r['command'] if arg != '--luma-first']
        fingerprints.add(json.dumps([command, r['verifier_sha256'], r.get('fixtures_sha256'),
                                     r['browser'], r.get('guest_browser'), r.get('guest_background'),
                                     r.get('packages'), r.get('network'), r.get('scroll_pane'),
                                     r.get('wheel_unit'), r.get('wheel_delta'), r.get('motion_detection'),
                                     r.get('fixed_travel'), r.get('sway_scroll_factor'), r.get('novnc_quality'),
                                     r.get('scroll_cycles', 1), r.get('scroll_clock', 'raf'),
                                     r.get('peer_desktop'), r.get('peer_resources')],
                                    sort_keys=True))
    # Both the number of repetitions and the split between measurement
    # orders matter, even when two distributions use the same statistic.
    if len(fingerprints) == 1:
        return fingerprints.pop(), Counter(r.get('luma_order') for r in matching)
    return None


def comparison_gaps(document, baseline):
    missing = []
    if not document.get('selection') or baseline.get('selection') != document['selection']:
        missing.append('benchmark selection missing or different')
    if Counter(r.get('probe') for r in document['reports']) != Counter(r.get('probe') for r in baseline['reports']):
        missing.append('probe selection or repeat count differs')
    if {identity(r) for r in document['summary']} != {identity(r) for r in baseline['summary']}:
        missing.append('metric coverage differs')
    return missing


def compare(document, baseline, *, exploratory=False):
    """Attach deltas only for the same probe, viewer, workload and machine class."""
    # Keep usable row deltas while reporting omissions in either direction.
    if exploratory and document.get('complete') and (gaps := comparison_gaps(document, baseline)):
        document['comparison_missing'] = gaps
    if not baseline.get('environment') or document['environment'] != baseline['environment']:
        return
    reference = {identity(old): old for old in baseline['summary']}
    for row in document['summary']:
        old = reference.get(identity(row))
        if not old or old['stat'] != row['stat']:
            continue
        config = comparable(document['reports'], row, exploratory)
        if not config or config != comparable(baseline['reports'], old, exploratory):
            continue
        value = old['value']
        delta = row['value'] - value
        row.update(baseline=value, delta=delta, delta_pct=100 * delta / value if value else None)
        # Keep both sides in the comparison. An independently measured peer
        # can get slower without the Luma build regressing. The leaderboard
        # still uses this run's peer results, including any faster timings.
        if row['scenario'] == 'pair' and any(
                row['scope'].split(' · ')[:2] == [peer, peer] for peer in PEERS.values()):
            row['reference_only'] = True
            continue
        if row['unit'] == '%':
            row.update(limit=value, regression=delta < 0)
        elif row['unit'] == '/min':
            row.update(limit=value, regression=delta > 0)
        else:
            limit = value + max(.10 * value, FLOOR.get(row['key'], 5))
            row.update(limit=limit, regression=row['value'] > limit)


def selection_evidence(document):
    # A pair of equally incomplete reports can otherwise look comparable.
    name = document.get('selection')
    expected = set(SUITES.get(name, (name,)))
    counts = Counter(r.get('probe') for r in document['reports'])
    if name in ('peers', 'all') and 'kasm' in counts:
        expected.add('kasm')
    if set(counts) != expected or len(set(counts.values())) != 1:
        return ['missing or extra probes for selected benchmark']
    for report in document['reports']:
        probe = report.get('probe')
        if probe in PEER_PROBES:
            if report['scenario'] != 'pair' or report.get('peer') != PEERS[PEER_PROBES[probe]]:
                return ['unexpected comparison endpoint']
        elif probe not in (*CI_SUITES['ci-full'], 'precision') or report['scenario'] != (
                'latency' if probe in SUITES['latency'] else probe):
            return ['unexpected benchmark probe']
    return []


def release_evidence(document):
    problems = selection_evidence(document)
    if not document['reports'] or not document.get('complete') or document.get('planned') != len(document['reports']):
        problems.append('incomplete run')
    if repeated_result(document['reports']):
        problems.append('duplicate raw measurement')
    # Pre-seeding may be an optimization between builds. Never pool
    # different startup paths within the same release measurement.
    if len({r.get('shell_qml_seeded') for r in document['reports'] if r.get('execution') == 'passed'}) > 1:
        problems.append('mixed shell_qml_seeded in one run')
    if not document.get('environment'):
        problems.append('missing environment')
    for r in document['reports']:
        if (not r.get('probe') or r.get('exit_code') != 0 or status(r) or not r.get('metrics')
                or not all(r.get(k) for k in ('core', 'browser', 'command', 'verifier_sha256', 'sha256',
                                              'runtime_sha256', 'fixtures_sha256'))
                or not r.get('checkout_before', {}).get('head')
                or r['checkout_before'].get('dirty') is not False
                or r['checkout_before'] != r.get('checkout_after')):
            problems.append(f"{r.get('probe', '?')} lacks clean, complete measurement evidence")
    for key in ('core', 'checkout_before', 'runtime_sha256', 'browser'):
        # An aborted probe may never report its build or browser. Its missing
        # evidence already blocks release. Only diagnose an actual mismatch here.
        if len({json.dumps(r[key], sort_keys=True) for r in document['reports'] if r.get(key)}) > 1:
            problems.append(f'mixed {key} in one run')
    return problems


def ci_checks(document):
    """Only literal metric names and numeric results enter the public CI artifact."""
    checks, missing = [], []
    counts = Counter(r.get('probe') for r in document['reports'])
    full = document.get('selection') == 'ci-full'
    if set(counts) != set(CI_SUITES['ci-full'] if full else CI) or len(set(counts.values())) != 1:
        missing.append('expected complete CI suite')
    if full:
        for report in document['reports']:
            if report.get('probe') == 'resources' and not complete_idle_windows(report):
                missing.append('expected four complete idle windows')
    for probe, key, scope, stat, limit, minimum in CI_RULES + (FULL_RULES if full else []):
        reports = [r for r in document['reports'] if r.get('probe') == probe]
        unit = UNITS.get(key, 'ms')
        def sample(row):
            return row['key'] == key and row['scope'] == scope and row['unit'] == unit
        if not reports or any(not has_samples(r, key, scope, minimum) for r in reports):
            missing.append(f'{probe} {key} {scope}: insufficient samples')
            continue
        rows = [row for row in summarize(reports) if sample(row)]
        if len(rows) != 1:
            missing.append(f'{probe} {key} {scope}: ambiguous measurement')
            continue
        row, = rows
        value = row[stat]
        checks.append(dict(probe=probe, key=key, scope=scope, stat=stat, value=value, limit=limit,
                           n=row.get('n', row.get('total')), unit=unit,
                           passed=value == 100 if stat == 'value' else value <= limit))
    return checks, missing


def hosted_budget_errors(report):
    """Name failed checks on Actions without publishing raw logs or arbitrary labels."""
    if (not isinstance(report, dict) or report.get('schema') != 1
            or not isinstance(report.get('checks'), list)):
        return ['Invalid performance summary']
    checks = report['checks']
    fields = ('probe', 'key', 'scope', 'stat', 'limit')
    actual = [tuple(row.get(k) for k in fields) for row in checks if isinstance(row, dict)]
    errors = []
    if len(actual) != len(checks) or actual != [rule[:5] for rule in CI_RULES]:
        errors.append('Incomplete or unexpected desktop performance checks')
    for probe, key, scope, stat, limit, minimum in CI_RULES:
        label = f'{probe} / {scope} / {key} {stat}'
        matches = [row for row in checks if isinstance(row, dict) and
                   tuple(row.get(k) for k in fields) == (probe, key, scope, stat, limit)]
        if len(matches) != 1:
            errors.append(f'{label} missing or duplicated')
            continue
        row, = matches
        n, value = row.get('n'), row.get('value')
        unit = UNITS.get(key, 'ms')
        if (type(n) is not int or n < minimum or row.get('unit') != unit
                or type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            errors.append(f'{label} invalid sample')
        elif row.get('passed') is not True or (value != limit if stat == 'value' else value > limit):
            errors.append(f'{label} measured {value:.3f} {unit}, limit {limit} {unit}')
    if type(report.get('code')) is not int or report['code'] != 0:
        errors.append('Desktop benchmarks rejected the run')
    return errors


def gate(document, baseline=None, *, ci=False):
    missing = release_evidence(document)
    failed = any(status(r) == 1 for r in document['reports'])
    checks = []
    if ci:
        checks, gaps = ci_checks(document)
        missing.extend(gaps)
        failed |= any(not check['passed'] for check in checks)
    if baseline is not None:
        missing.extend('baseline ' + issue for issue in release_evidence(baseline))
        # A complete run can still lack observations in individual probes.
        # Recheck coverage on both sides, without imposing today's budgets
        # on the old build or trusting its previously saved verdict.
        missing.extend(comparison_gaps(document, baseline))
        if document.get('selection') and baseline.get('selection') == document['selection']:
            if ci:
                _, gaps = ci_checks(baseline)
                missing.extend('baseline ' + issue for issue in gaps)
            elif document['selection'] in ('peers', 'wayvnc'):
                missing.extend(leaderboard(document)['missing'])
                missing.extend('baseline ' + issue for issue in leaderboard(baseline)['missing'])
        for row in document['summary']:
            if 'delta' not in row:
                missing.append(f"{row['key']} {row['scope']}: incomparable")
            elif row.get('regression'):
                failed = True
    return dict(code=1 if failed else 2 if missing else 0, missing=missing, checks=checks)


# Compare the slowest of Luma's matched groups against the best peer per
# metric. Require the same input, both orders and verified end states.
PEER_RULES = (
    ('web_key', 'p95', 1, 165), ('web_pointer', 'p95', 1, 165),
    ('first_change', 'median', .9, 200), ('motion', 'p95', .9, 80),
    ('motion', 'maximum', 1, STALL_MS), ('notch', 'p95', .9, 270),
    ('traffic', 'mean', 1, None),
)
PAIR_SAMPLES = {'web_key': 24, 'web_pointer': 24, 'notch': 16, 'first_change': 1,
                'traffic': 1, 'tail_traffic': 1, 'drain': 1}


def validate_clock_evidence(report):
    validate_scroll_clock(report)
    if not report.get('metrics'):
        return  # A failed probe can lack the entire timing record.
    clock = report.get('scroll_clock', 'raf')
    # Standalone raw results do not record a harness command.
    if 'command' in report:
        requested = 'raf'
        for i, arg in enumerate(report['command']):
            if arg == '--scroll-clock':
                requested = report['command'][i + 1]
            elif arg.startswith('--scroll-clock='):
                requested = arg.split('=', 1)[1]
        if requested != clock:
            raise ValueError('scroll clock differs from the recorded command')
    if clock in ('timer', 'paced'):
        # Both durations come from the same first and last wheel dispatch.
        for name, timing in report['wheel_timing'].items():
            scope = f"{report['peer']} · {name}"
            stalls, = (m for m in report['metrics'] if m['key'] == 'stalls' and m['scope'] == scope)
            active = number(stalls, 'total') * 60000
            if abs(active - timing['active_ms']) > .001:
                raise ValueError(f'{name} timer and motion durations differ')
            validate_short_release(report, name, active)


def complete_pair_samples(report, scope):
    try:
        validate_clock_evidence(report)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return False
    expected = dict(PAIR_SAMPLES, travel=1, exact=1)
    if report.get('wheel_unit') == 'pixel':
        expected.update(cold_wheel=1, settled_exact=1)
    if report.get('peer_resources'):
        expected.update(cpu=1, pss=1, downlink=1)
    rows = [m for m in report['metrics'] if m['scope'] == scope and m['key'] in expected]
    # Apply the same physical lower bound as pair() when replaying a
    # normalized report. Inter-frame gaps can be shorter than the RTT.
    if report.get('scroll_pane') is not None:
        link = report.get('network')
        if not isinstance(link, dict) or type(link.get('rtt_ms')) not in (int, float):
            return False
        if any(value < link['rtt_ms'] - 1 for row in rows
               if row['key'] in ('web_key', 'web_pointer', 'first_change', 'notch')
               for value in row.get('values', [])):
            return False
    counts = {m['key']: m.get('total') if m['unit'] == '%' else len(m.get('values', ()))
              for m in rows if m['unit'] == UNITS.get(m['key'], 'ms')}
    return len(rows) == len(expected) and counts == expected and has_samples(report, 'motion', scope, 1)


def leaderboard(document):
    missing, failed, groups = [], [], {}
    if repeated_result(document['reports']):
        missing.append('duplicate raw measurement')
    incomplete = [str(i) for i, r in enumerate(document['reports'], 1) if not r.get('peer')]
    if incomplete:
        missing.append('incomplete pair at position ' + ', '.join(incomplete))
        # Only a known endpoint can fail a peer target. A failed probe still
        # fails the command even when the pair itself cannot be scored.
        failed = list(dict.fromkeys(f"{r['peer']} pair failed" for r in document['reports']
                                    if r.get('peer') in PEERS.values() and status(r) == 1))
        return dict(code=1 if failed else 2, missing=missing, failures=failed, checks=[], resources=[])
    rounds = Counter(r.get('peer') for r in document['reports'])
    with_resources = any(r.get('peer_resources') for r in document['reports'])
    resource_keys = ('cpu', 'pss', 'downlink') if with_resources else ()
    kasm = any(r.get('probe') == 'kasm' or r.get('peer') == PEERS['kasm'] for r in document['reports'])
    sway = document.get('selection') == 'wayvnc'
    clock = document['reports'][0].get('scroll_clock', 'raf') if document['reports'] else 'raf'
    if (clock not in (('raf', 'timer', 'paced') if sway else ('raf', 'paced'))
            or any(r.get('scroll_clock', 'raf') != clock for r in document['reports'])):
        missing.append('inconsistent scroll clock')
    # The Sway comparison calibrates scrolling at the compositor and
    # stays separate from the default X11 product set.
    names = [PEERS['wayvnc']] if sway else [PEERS['tiger'], PEERS['x11vnc']]
    if kasm and not sway:
        names.append(PEERS['kasm'])
    if sway and any(r.get('peer_desktop') != 'Sway' or r.get('sway_scroll_factor') != '2/3'
                    or r.get('scroll_cycles') != 4 or not r.get('fixed_travel')
                    or type(r.get('novnc_quality')) is not int for r in document['reports']):
        missing.append('expected calibrated Sway trials with 480 inputs per endpoint')
    notch = ('pixel', 50) if kasm or sway else ('line', 3)
    if any((r.get('wheel_unit'), r.get('wheel_delta')) != notch for r in document['reports']):
        missing.append(f'all pairs require the same notch ({notch[1]} {notch[0]})')
    if len({r.get('novnc_quality') for r in document['reports'] if r.get('peer') != PEERS['kasm']}) > 1:
        missing.append('inconsistent noVNC quality')
    if set(rounds) != set(names) or len(set(rounds.values())) != 1:
        missing.append('need the same number of rounds for all peers')
    for peer in names:
        reports = [r for r in document['reports'] if r.get('peer') == peer]
        order = Counter(r.get('luma_order') for r in reports)
        if len(reports) < 4 or order[1] != order[2] or order[1] + order[2] != len(reports):
            missing.append(f'{peer} requires at least four rounds, evenly split across both orders')
        if any(status(r) == 1 for r in reports):
            failed.append(f'{peer} pair failed')
        if any(r['execution'] != 'passed' or any(note != DIRTY for note in r['missing'])
               or r.get('network') != {'mbps': 4, 'rtt_ms': 90} or r.get('motion_detection') != 'thumbnail-rows'
               or not all(r.get(k) for k in ('browser', 'guest_browser', 'packages', 'core', 'verifier_sha256', 'scroll_pane'))
               for r in reports):
            missing.append(f'{peer} incomplete evidence')
            if sway or clock == 'paced':
                missing.extend(f'round {i} · {note}' for i, r in enumerate(reports, 1)
                               for note in r['missing'] if note.startswith('unmatched wheel travel for '))
        if len({json.dumps(r.get('packages'), sort_keys=True) for r in reports}) != 1:
            missing.append(f'{peer} inconsistent packages')
        for name in ('Luma', peer):
            rows = [row for row in summarize(reports) if row['scope'] == f'{peer} · {name}']
            index = {row['key']: row for row in rows}
            if any(k not in index or index[k]['runs'] != len(reports)
                   for k in ('motion', 'first_change', 'traffic', 'tail_traffic', 'drain',
                             'notch', 'travel', 'exact', 'web_key', 'web_pointer')):
                missing.append(f'{peer} / {name} lacks paired samples')
                continue
            if any(k not in index or index[k].get('n') != len(reports) for k in resource_keys):
                missing.append(f'{peer} / {name} missing idle samples')
            if notch[0] == 'pixel':
                for metric in ('cold_wheel', 'settled_exact'):
                    if metric not in index or index[metric]['total'] != len(reports):
                        missing.append(f'{name} missing {metric} evidence')
                    elif name == 'Luma' and index[metric]['value'] != 100:
                        failed.append(f'Luma failed {metric}')
            if index['travel']['value'] != 100:
                (failed if name == 'Luma' else missing).append(f'{name} incomplete wheel travel')
            if name == 'Luma' and index['exact']['value'] != 100:
                failed.append('Luma did not return to identical pixels')
            # Extra samples in one trial cannot replace lost input in another.
            if index['motion']['n'] < 20 or any(
                    not complete_pair_samples(r, f'{peer} · {name}') for r in reports):
                missing.append(f'{name} insufficient observations')
            first = [m['values'][0] for r in reports for m in r['metrics']
                     if m['scope'] == f'{peer} · {name}' and m['key'] == 'first_change']
            index['first_change']['median'] = median(first)
            index['traffic']['mean'] = index['traffic']['value']
            groups[peer, name] = index
    for field in ('core', 'browser', 'guest_browser', 'verifier_sha256', 'fixtures_sha256', 'runtime_sha256',
                  'checkout_before', 'fixed_travel', 'peer_desktop', 'peer_resources', 'scroll_pane',
                  'wheel_unit', 'wheel_delta', 'guest_background', 'shell_qml_seeded'):
        if len({json.dumps(r.get(field), sort_keys=True) for r in document['reports']}) != 1:
            missing.append(f'inconsistent {field}')
    scores, resources = [], []
    if not missing:
        # A whole Xfce stack can have different background services.
        # Show the lowest measured footprint and gap apart from input budgets.
        for key in resource_keys:
            peers = {name: groups[name, name][key]['value'] for name in names}
            luma = {name: groups[name, 'Luma'][key]['value'] for name in names}
            lowest, worst = min(peers.values()), max(luma.values())
            resources.append(dict(key=key, peers=peers, luma=luma, value=worst, lowest=lowest,
                                  gap=worst-lowest, unit=groups[names[0], 'Luma'][key]['unit']))
        for key, stat, factor, ceiling in PEER_RULES:
            peers = {name: groups[name, name][key][stat] for name in names}
            luma = {name: groups[name, 'Luma'][key][stat] for name in names}
            best = min(peers.values())
            goal = min(best * factor, ceiling) if ceiling else best * factor
            worst = max(luma.values())
            scores.append(dict(key=key, stat=stat, peers=peers, luma=luma, value=worst, limit=goal,
                               passed=worst <= goal, unit='KiB' if key == 'traffic' else 'ms'))
            if worst > goal:
                failed.append(f'{key} {stat} above goal')
    # Keep the table useful during development, but reserve a passing
    # verdict for complete runs on one clean, identifiable build.
    if not failed and not missing:
        missing.extend(dict.fromkeys(release_evidence(document)))
    return dict(code=1 if failed else 2 if missing else 0, missing=missing, failures=failed, checks=scores, resources=resources)
