"""Keep process completion, sample quality and observed problems independent."""
import hashlib
import json
from pathlib import Path
import math
from statistics import median

from .metrics import (STALL_MS, latency, motion, number, observe, peer_resources, precision,
                      ratio, recovery, resources, sharpness, workflow)

METRICS = ('first_ms', 'motion_p95_ms', 'longest_during_scroll_ms')
PEERS = {'tiger': 'TigerVNC', 'x11vnc': 'x11vnc', 'kasm': 'KasmVNC', 'wayvnc': 'WayVNC'}


def timing_issue(report, message):
    # Slow but valid timings can still serve as an optimization baseline.
    # They continue to fail the probe and any release or peer verdict.
    report['issues'].append(message)
    report.setdefault('timing_issues', []).append(message)


def grid_tail(report, label, first, duration, intervals):
    # An unfinished freeze can span the last input, even if all completed
    # intervals were short. First response and release share a clock.
    tail = duration - first - sum(intervals)
    if tail < -.001:
        raise ValueError('active grid timeline exceeds input duration')
    if tail > STALL_MS:
        message = f'{label} no visible change for {tail:g} ms before release'
        if message not in report['issues']:
            timing_issue(report, message)


def grid(data, report):
    rows = data.get('hd_grid')
    if not isinstance(rows, list) or not rows:
        raise ValueError('missing HD scroll samples')
    if data.get('vary_link') is not True:
        raise ValueError('expected vary-link recovery run')
    if number(data, 'sockets') != 1:
        report['issues'].append('expected one continuous connection')
    rates = set()
    for i, row in enumerate(rows, 1):
        rate = number(row, 'bps')
        rates.add(rate)
        label = f'HD #{i} · {rate / 1e6:g} Mbps'
        animation = row.get('animation')
        if not animation:
            report['missing'].append(f'{label} lacks independent sampling')
            continue
        if number(animation, 'changes') < 2:
            report['missing'].append(f'{label} has too few changes')
            continue
        if data.get('settle_grid'):
            first = number(animation, 'first_ms')
            if number(row, 'initial_queue_bytes') or first < number(data, 'rtt_ms') - 1:
                raise ValueError('unsettled or sub-RTT grid response')
        else:
            first = number(row['rgb'], 'first_ms')
        p95 = number(animation, 'p95_ms')
        gap = number(animation, 'max_gap_ms')
        if not 0 < p95 <= gap:
            raise ValueError('invalid animation timing')
        typical = number(animation, 'median_ms') if 'median_ms' in animation else None
        if typical is not None and typical > p95:
            raise ValueError("invalid animation median")
        report['samples'].append([label, first, p95, gap, typical, animation['changes']])
        observe(report, 'first_change', label, [first])
        motion(animation, report, label)
        # The legacy maximum includes the final 40 ms sampling window
        # after release. Use the same intervals as the CI and HTML tables.
        if 'active_gaps_ms' in animation:
            gap = max(animation['active_gaps_ms'])
            if data.get('settle_grid'):
                grid_tail(report, label, first, animation['active_ms'], animation['active_gaps_ms'])
        if gap > STALL_MS:
            message = f'{label} canvas gap {gap} ms > {STALL_MS} ms'
            if 'longest_gap' in animation:
                detail = animation['longest_gap']
                callback = number(detail, 'callback_pause_ms')
                dispatch = number(detail, 'input_pause_ms')
                if max(callback, dispatch) > gap:
                    raise ValueError('sampling pause exceeds canvas gap')
                message += (f" at +{number(detail, 'start_ms')} ms "
                            f"(within gap: longest animation callback pause {callback} ms, input pause {dispatch} ms)")
            timing_issue(report, message)
    if not {30_000_000, 1_500_000, 4_000_000} <= rates:
        report['missing'].append('incomplete 30/1.5/4 Mbps cycle')


def paired_metrics(row, report, name):
    """Use the actual dispatch timestamp. Old table rows use the start of the animation loop."""
    if 'active_gaps_ms' not in row.get('while_scrolling', {}):
        return
    scope = f"{report['peer']} · {name}"
    motion(row['while_scrolling'], report, scope)
    observe(report, 'first_change', scope, [number(row['scroll_start'], 'first_change_ms')])
    observe(report, 'traffic', scope, [number(row, 'bytes') / 1024], 'KiB')
    if 'idle_resources' in row:
        peer_resources(row['idle_resources'], report, scope)
    if 'bytes_at_deadline' in row:
        remaining = number(row, 'bytes') - number(row, 'bytes_at_deadline')
        if remaining < 0:
            raise ValueError(f'{name} inconsistent stream byte count')
        observe(report, 'tail_traffic', scope, [remaining / 1024], 'KiB')
        observe(report, 'drain', scope, [number(row, 'drain_ms')])
    if 'after_drain' in row:
        exact = not number(row['after_drain'], 'rgbDiff')
        ratio(report, 'settled_exact', scope, int(exact), 1)
        if name == 'Luma' and not exact:
            report['issues'].append('Luma pixels changed after the deadline')
    if 'first_wheel_delivered' in row:
        if type(row['first_wheel_delivered']) is not bool:
            raise ValueError(f'{name} invalid first wheel check')
        ratio(report, 'cold_wheel', scope, int(row['first_wheel_delivered']), 1)
        if name == 'Luma' and not row['first_wheel_delivered']:
            report['issues'].append('Luma guest missed its first wheel')
    if 'web_input' in row:
        events = row['web_input']
        if len(events) != 48 or any(event['sequence'] != i + 1 or event['kind'] != ('pointer' if i % 2 else 'key')
                                   for i, event in enumerate(events)):
            raise ValueError(f'{name} missing or reordered guest event')
        delays = [event.get('dispatch_delay_ms') for event in events]
        if any(delay is not None for delay in delays) and delays != [(i // 2 * 7) % 17 for i in range(48)]:
            raise ValueError(f'{name} unexpected input schedule')
        for kind in ('key', 'pointer'):
            observe(report, 'web_' + kind, scope,
                    [number(item, 'ms') for item in events if item['kind'] == kind])
    if 'idle' in row:
        if len(row['idle']) != 16 or any(type(item['offset']) not in (int, float)
                                         or not math.isfinite(item['offset'])
                                         or abs(item['offset'] - (0 if i % 2 else 120)) > 1
                                         for i, item in enumerate(row['idle'])):
            raise ValueError(f'{name} incomplete isolated wheel responses')
        observe(report, 'notch', scope, [number(item, 'first_ms') for item in row['idle']])
    if 'wheel_segments' in row and 'feed_repaint_diff' not in row:
        segments = row['wheel_segments']
        distance = number(row['page_wheel'], 'distance')
        if sum(map(abs, segments)) != distance or sum(segments) != row['page_wheel']['total']:
            raise ValueError(f'{name} inconsistent wheel distances')
        expected = [2400, -2400] * (3 * report.get('scroll_cycles', 1))
        ratio(report, 'travel', scope, int(segments == expected), 1)
        if name == 'Luma' and segments != expected:
            report['issues'].append('Luma page did not receive the requested wheel distances')
    if type(row.get('exact')) is bool:
        ratio(report, 'exact', scope, int(row['exact']), 1)


def validate_short_release(report, name, active):
    if report.get('scroll_clock') != 'paced' or report['peer'] == PEERS['wayvnc']:
        return
    timing = report['wheel_timing'][name]
    end = report['release_clock'][name]
    if (abs(active - timing['active_ms']) > .001
            or any(number(end, key) != timing['dispatch_ms'][-1] for key in ('input_tick_ms', 'last_dispatch_ms'))):
        raise ValueError(f'{name} timer and release clocks differ')


def check_pair_motion(report, legacy_maximum=0):
    """Check unrounded gaps and the final partial interval separately."""
    peer = report.get('peer')
    if not peer:
        return
    # The legacy table rounds to whole milliseconds. A raw 150.4 ms
    # interval must still fail a one-off pair, just as it does for peers.
    motion = next((m['values'] for m in report['metrics'] if m['key'] == 'motion'
                   and m['scope'] == f'{peer} · Luma'), [])
    message = f'Luma scroll gap > {STALL_MS} ms'
    if max(motion, default=legacy_maximum) > STALL_MS and message not in report['issues']:
        timing_issue(report, message)
    if report.get('scroll_pane') is None or not report['metrics']:
        return
    clocks = report.get('release_clock')
    if 'release_clock' in report and (not isinstance(clocks, dict) or set(clocks) != {'Luma', peer}):
        raise ValueError('missing paired release clocks')
    for name in ('Luma', peer):
        scope = f'{peer} · {name}'
        rows = {m['key']: m for m in report['metrics'] if m['scope'] == scope}
        first, = rows['first_change']['values']
        gaps = rows['motion']['values']
        stalls = rows['stalls']
        active = number(stalls, 'total') * 60000
        validate_short_release(report, name, active)
        if stalls['count'] != sum(g > STALL_MS for g in gaps):
            raise ValueError(f'{name} inconsistent scroll stall count')
        # Early reports saved only the first response rounded to 0.1 ms.
        # Duration in minutes and inter-paint gaps retain full precision.
        estimate = active - first - math.fsum(gaps)
        if estimate < -.050001:
            raise ValueError(f'{name} motion exceeds input duration')
        if clocks is not None:
            clock = clocks[name]
            end = number(clock, 'last_dispatch_ms')
            seen = number(clock, 'last_visible_ms')
            release = number(clock, 'input_tick_ms')
            tick = number(clock, 'visible_tick_ms')
            tail = number(clock, 'tail_ms')
            if (not tick <= release <= end or tick > seen or (seen > release and tick != release)
                    or release + .000001 < active or abs(tail - max(0, end - seen)) > .000001
                    or abs(estimate - (release - tick)) > .050001):
                raise ValueError(f'{name} inconsistent scroll release clock')
        elif name == 'Luma' and STALL_MS - .05 < estimate <= STALL_MS + .050001:
            message = 'Luma final scroll pause too close to threshold for rounded timestamps'
            if message not in report['missing']:
                report['missing'].append(message)
            continue
        else:
            tail = estimate
        # Slow peer response describes the reference. Only Luma must meet
        # the absolute pause budget, on every run and every endpoint.
        if name == 'Luma' and tail > STALL_MS:
            message = f'Luma no visible change for {tail:g} ms before release'
            if message not in report['issues']:
                timing_issue(report, message)


def validate_pane(pane):
    # Use the same viewport and minimum document length for live and saved runs.
    if (not isinstance(pane, list) or len(pane) != 5 or any(type(v) is not int for v in pane)
            or pane[:2] != [848, 436] or not 800 <= pane[2] <= 848 or pane[3] != 436
            or pane[4] < 16000 + 2400 + pane[3]):
        raise ValueError('unexpected card viewport or document height')


def validate_short_dispatch(row, name):
    """Recompute the 120-event schedule from the same viewer clock as motion."""
    times = row.get('dispatch_ms')
    if not isinstance(times, list) or len(times) != 120:
        raise ValueError(f'{name} missing short dispatch timestamps')
    inputs = [number(times, i) for i in range(120)]
    gaps = sorted(b - a for a, b in zip(inputs, inputs[1:]))
    turns = [inputs[i] - inputs[i-1] for i in range(20, 120, 20)]
    late = sorted(t - inputs[0] - i * 40 for i, t in enumerate(inputs))
    if gaps[0] < 32 or min(turns) < 40 or late[0] < 0:
        raise ValueError(f'{name} early input or bunched wheel steps')
    actual = dict(min_ms=gaps[0], p95_ms=gaps[(95 * len(gaps) - 1) // 100], max_ms=gaps[-1],
                  active_ms=inputs[-1]-inputs[0], reversal_min_ms=min(turns),
                  lateness_p95_ms=late[(95 * len(late) - 1) // 100], lateness_max_ms=late[-1])
    if any(number(row, key) != value for key, value in actual.items()):
        raise ValueError(f'{name} short dispatch times differ from their summary')


def validate_scroll_clock(report):
    clock = report.get('scroll_clock', 'raf')
    if clock == 'raf' and 'wheel_timing' not in report:
        return
    timing = report.get('wheel_timing')
    peer = report.get('peer')
    sway = peer == PEERS['wayvnc']
    if (peer not in PEERS.values() or clock not in (('timer', 'paced') if sway else ('paced',))
            or report.get('scroll_cycles') != (4 if sway else 1)
            or report.get('fixed_travel') is not True or not isinstance(timing, dict)
            or set(timing) != {'Luma', peer}):
        raise ValueError('expected a fixed-travel pair with matching timer evidence')
    if not sway and (report.get('scroll_pane') is None or report.get('network') != {'rtt_ms': 90, 'mbps': 4}
                     or report.get('motion_detection') != 'thumbnail-rows'
                     or (report.get('wheel_unit'), report.get('wheel_delta')) not in (('line', 3), ('pixel', 50))):
        raise ValueError('expected matched X11 cards with calibrated input')
    steps = 480 if sway else 120
    intervals = steps - 1
    for name, row in timing.items():
        shortest = 32 if clock == 'paced' else 40
        if (not isinstance(row, dict) or row.get('target_ms') != 40 or row.get('intervals') != intervals
                or not shortest <= number(row, 'min_ms') <= number(row, 'p95_ms') <= number(row, 'max_ms')
                or number(row, 'sample_after_release_ms') < 640):
            raise ValueError(f'{name} missing or invalid timer intervals')
        # Do not let an overloaded JS thread turn a 25 Hz trial into a slower task.
        active = number(row, 'active_ms')
        if (not intervals * 40 <= active <= intervals * 40 * 1.05 or active < intervals * row['min_ms'] - .001
                or active > intervals * row['max_ms'] + .001):
            raise ValueError(f'{name} invalid timer duration or over 5% drift')
        if clock == 'paced':
            if (row.get('reversals') != steps // 20 - 1 or number(row, 'early_inputs') != 0
                    or not max(40, row['min_ms']) <= number(row, 'reversal_min_ms') <= row['max_ms']):
                raise ValueError(f'{name} early input or wrong reversal timing')
            # Bound lateness against the absolute schedule independently of duration.
            p95, worst = number(row, 'lateness_p95_ms'), number(row, 'lateness_max_ms')
            if (not p95 <= worst <= STALL_MS or p95 > 40
                    or worst + .001 < max(active - intervals * 40, row['max_ms'] - 40)):
                raise ValueError(f'{name} invalid input lateness or missed paced deadlines')
            if not sway:
                validate_short_dispatch(row, name)


def validate_sway_idle(luma, other):
    # The two native Chrome roots are siblings of their desktop services.
    # Count the peer's authenticated bridge as well as the display server.
    orders = (luma.get('order'), other.get('order'))
    if any(type(n) is not int for n in orders) or orders not in ((1, 2), (2, 1)):
        raise ValueError('invalid Wayland idle measurement order')
    if luma.get('guest_background') not in ('disabled', 'default'):
        raise ValueError('missing Wayland guest background policy')
    if luma.get('scroll_cycles') != 4 or luma.get('disable_smooth_scrolling') is not True:
        raise ValueError('expected four fixed-travel cycles before Wayland idle sampling')
    for row, roots in ((luma, {'session', 'guest'}),
                       (other, {'dbus-daemon', 'sway', 'wayvnc', 'websockify', 'guest'})):
        idle = row['idle_resources']
        if set(idle['components']) != roots or not number(idle, 'guest_age_s'):
            raise ValueError('incomplete Wayland idle resources')


def pair(data, report):
    endpoint, = PEERS.keys() & data.keys()
    luma, other = data['luma'], data[endpoint]
    peer = report['peer'] = PEERS[endpoint]
    cycles = luma.get('scroll_cycles', 1)
    other_cycles = other.get('scroll_cycles', 1)
    if (type(cycles) is not int or type(other_cycles) is not int or cycles != other_cycles
            or cycles not in (1, 4) or (cycles != 1 and endpoint != 'wayvnc')):
        raise ValueError('unexpected or mismatched scroll cycles')
    report['scroll_cycles'] = cycles
    report['packages'] = other.get('packages')
    if 'novnc_quality' in other:
        quality = other['novnc_quality']
        if endpoint == 'kasm' or type(quality) is not int or not 0 <= quality <= 9:
            raise ValueError('invalid noVNC quality')
        report['novnc_quality'] = quality
    report['guest_browser'] = other.get('guest_browser')
    report['guest_background'] = other.get('guest_background')
    report['network'] = other.get('network')
    report['luma_order'] = luma.get('order')
    report['fixed_travel'] = luma.get('disable_smooth_scrolling')
    if luma.get('scroll_clock', 'raf') != other.get('scroll_clock', 'raf'):
        raise ValueError('mismatched scroll clock')
    if luma.get('scroll_clock', 'raf') != 'raf' or any('wheel_timing' in row for row in (luma, other)):
        report['scroll_clock'] = luma.get('scroll_clock', 'raf')
        report['wheel_timing'] = {'Luma': luma.get('wheel_timing'), peer: other.get('wheel_timing')}
    pane = luma.get('scroll_pane')
    report['peer_desktop'] = other.get('peer_desktop')
    report['wheel_unit'] = luma.get('wheel_unit')
    report['wheel_delta'] = luma.get('wheel_delta')
    report['motion_detection'] = luma.get('motion_detection')
    report['peer_resources'] = 'idle_resources' in luma
    desktop = 'Sway' if endpoint == 'wayvnc' else 'Xfce'
    if report['peer_resources'] != ('idle_resources' in other) or (
            report['peer_resources'] and report['peer_desktop'] != desktop):
        raise ValueError('unmatched idle resource workload')
    if report['peer_resources'] and endpoint == 'wayvnc':
        validate_sway_idle(luma, other)
    if report['peer_resources'] and any('guest_age_s' in row['idle_resources'] for row in (luma, other)):
        report['guest_age_s'] = {name: number(row['idle_resources'], 'guest_age_s')
                                 for name, row in (('Luma', luma), (peer, other))}
    if endpoint in ('kasm', 'wayvnc') and (report['wheel_unit'], report['wheel_delta']) != ('pixel', 50):
        raise ValueError(f'{peer} requires calibrated one-notch inputs')
    # Keep the validated viewport even when calibration rejects a pair.
    # A missing report field would look like a cross-round viewport change.
    if pane is not None:
        validate_pane(pane)
        report['scroll_pane'] = pane
    if endpoint == 'wayvnc':
        report['sway_scroll_factor'] = other.get('sway_scroll_factor')
        if (report['peer_desktop'] != 'Sway' or not other.get('sway_windows') or
                any(row.get('sway_scroll_factor') != '2/3' or row.get('page_dpr') != 2
                    for row in (luma, other))):
            raise ValueError('expected a calibrated Sway comparison with matched travel')
    if endpoint == 'wayvnc' or report.get('scroll_clock') == 'paced':
        expected = [2400, -2400] * (3 * cycles)
        for name, row in (('Luma', luma), (peer, other)):
            actual = row.get('wheel_segments')
            if actual != expected:
                if isinstance(actual, list) and len(actual) == len(expected) and all(type(v) is int for v in actual):
                    reason = ', '.join(f'segment {i} got {got}, expected {want}'
                                       for i, (got, want) in enumerate(zip(actual, expected), 1) if got != want)
                else:
                    reason = f'expected {len(expected)} alternating segments of 2400 CSS px'
                raise ValueError(f'unmatched wheel travel for {name} ({reason})')
    validate_scroll_clock(report)
    if pane is not None:
        for row in (luma, other):
            # A repaint already in flight cannot be a response to this input.
            # Allow one millisecond for the integer wheel timestamps.
            earliest = number(row['network'], 'rtt_ms') - 1
            if (number(row['scroll_start'], 'first_change_ms') < earliest
                    or any(number(step, 'first_ms') < earliest for step in row.get('idle', []))
                    or any(number(event, 'ms') < earliest for event in row.get('web_input', []))):
                raise ValueError('sub-RTT card response')
    if ([event.get('dispatch_delay_ms') for event in luma.get('web_input', [])] !=
            [event.get('dispatch_delay_ms') for event in other.get('web_input', [])]):
        raise ValueError('mismatched input schedules')
    for name, row in [('Luma', luma), (peer, other)]:
        if number(row, 'inputs') != 120 * cycles or number(row, 'changes') <= 5:
            raise ValueError(f'{name} insufficient input or visible changes')
        first, p95, gap = (number(row, key) for key in METRICS)
        if not 0 < p95 <= gap:
            raise ValueError(f'{name} invalid motion timing')
        changes = row['changes']
        legacy = []
        if 'gaps' in row:
            gaps = row['gaps']
            if not isinstance(gaps, list) or len(gaps) != changes or gaps[0] != first:
                raise ValueError(f'{name} inconsistent gap samples')
            legacy = [number(gaps, i) for i in range(1, len(gaps))]
        if 'scroll_start' in row:
            first = number(row['scroll_start'], 'first_change_ms')
        paired_metrics(row, report, name)
        active = row.get('while_scrolling', {})
        if cycles == 1 and report.get('scroll_clock') == 'paced' and (
                'active_gaps_ms' not in active or 'release_clock' not in active):
            raise ValueError(f'{name} missing paced release evidence')
        if 'active_gaps_ms' in active:
            # motion() validated the intervals between active changes. Legacy
            # gaps also include post-release paints and start before dispatch.
            intervals = active['active_gaps_ms']
            if 'release_clock' in active:
                report.setdefault('release_clock', {})[name] = active['release_clock']
            count = len(intervals) + 1
            if count > changes or active.get('changes', count) != count:
                raise ValueError(f'{name} inconsistent active changes')
            changes = count
            typical = median(intervals)
        else:
            typical = median(legacy) if legacy else None
            if typical is not None and typical > p95:
                raise ValueError(f'{name} inconsistent motion median')
        report['samples'].append([name, first, p95, gap, typical, changes])
    for key in ('scale', 'wheel_unit', 'wheel_delta', 'page_dpr', 'cards', 'sidebar_px', 'from_dock',
                'network', 'browser_version', 'guest_browser', 'requested_window', 'disable_smooth_scrolling',
                'scroll_pane', 'peer_desktop', 'motion_detection', 'guest_background'):
        if luma.get(key) != other.get(key):
            raise ValueError(f'mismatched {key}')
    if not all(luma.get(k) for k in ('scale', 'wheel_unit', 'page_dpr', 'cards')):
        raise ValueError('expected browser card scroll measurements')
    span = number(other, 'span')
    if span <= 0 or abs(number(luma, 'span') - span) > .05 * span:
        raise ValueError('scroll ranges differ')
    target = 14400 if 'feed_repaint_diff' in luma else 0
    if any(type(row.get('offset')) not in (float, int) or
           not abs(row['offset'] - target) <= 1 for row in (luma, other)):
        raise ValueError('incomplete or mismatched scroll distance')
    if number(luma, 'feed_repaint_diff' if target else 'rgbDiff'):
        report['issues'].append('Luma final pixels differ')
    # Use the same event-to-paint interval as the table and the leaderboard.
    # Legacy first_ms starts at the sampling loop, before wheel dispatch.
    if ('scroll_start' in luma) != ('scroll_start' in other):
        raise ValueError('mismatched first input timestamps')
    for index, key in enumerate(METRICS, start=1):
        delta = report['samples'][0][index] - report['samples'][1][index]
        if delta > 0:
            timing_issue(report, f'{key} exceeds {peer} by {delta:g} ms')
    check_pair_motion(report, luma['longest_during_scroll_ms'])


READERS = dict(grid=grid, precision=precision, pair=pair, latency=latency, sharpness=sharpness, resources=resources,
               recovery=recovery, reliability=workflow, apps=workflow, agent=workflow)


def identify(data):
    if data.get('diagnostic') == 'Luma precision scroll':
        return 'precision'
    if 'hd_grid' in data:
        return 'grid'
    if 'luma' in data or PEERS.keys() & data.keys():
        return 'pair'
    if 'input_kind' in data and 'cases' in data:
        return 'latency'
    if 'connection_phases' in data or 'measurement' in data:
        return 'resources'
    if 'grid_refinement' in data:
        return 'sharpness'
    if 'recovery_s' in data or 'reconnect_attempts' in data:
        return 'recovery'
    if data.get('workflow') in ('reliability', 'apps', 'agent'):
        return data['workflow']


def evaluate(path, exit_code=None, expected=None):
    path = Path(path)
    if path.is_dir():
        path /= 'result.json'
    report = dict(source=str(path), scenario=expected, execution='unknown', exit_code=exit_code,
                  samples=[], metrics=[], issues=[], missing=[])
    if exit_code is not None:
        report['execution'] = 'passed' if exit_code == 0 else 'failed'
    try:
        raw = path.read_bytes()
        report['sha256'] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('expected JSON object')
        if data.get('passed') is False:
            report['execution'] = 'failed'
        kind = identify(data)
        if not kind or expected and kind != expected:
            raise ValueError('unsupported or incomplete result')
        report['scenario'] = kind
        # A direct offline report can still inspect legacy probes. A scheduled
        # benchmark must confirm that its fixed protocol actually ran.
        if data.get('passed') is True:
            if expected == 'precision' and (data.get('rounds') != 4 or not data.get('guest_browser')
                                            or not data.get('browser_version')):
                raise ValueError('expected four precision rounds and both browser versions')
            if expected == 'grid':
                if data.get('settle_grid') is not True or number(data, 'rtt_ms') != 90:
                    raise ValueError('expected a settled grid at 90 ms RTT')
                for row in data['hd_grid']:
                    sample = row['animation']
                    if len(sample['active_gaps_ms']) + 1 != sample['changes']:
                        raise ValueError('grid changes do not match the active intervals')
            if expected == 'recovery' and data.get('idle_recovery') is not True:
                raise ValueError('expected an idle recovery cut')
        if kind == 'pair':
            endpoints = PEERS.keys() & data.keys()
            if 'luma' not in data:
                raise ValueError('incomplete pair, Luma result missing')
            if len(endpoints) != 1:
                raise ValueError('expected exactly one peer result alongside Luma')
        else:
            # Pair writes both rows before its final assertions. Only the actual
            # process exit code can certify that run, never a field in its JSON.
            if data.get('passed') is True and exit_code is None:
                report['execution'] = 'passed'
            elif data.get('passed') is not True:
                report['missing'].append('no positive completion marker')
        info = data['luma'] if kind == 'pair' else data
        report['core'] = info.get('core') or info.get('compositor_build', {}).get('sha256')
        report['browser'] = info.get('browser_version') or info.get('browser')
        READERS[kind](data, report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
        report['metrics'] = []
        report['missing'].append(str(exc))
    return report


def status(report):
    if report['execution'] == 'failed' or report['issues']:
        return 1
    if report['execution'] == 'unknown' or report['missing']:
        return 2
    return 0
