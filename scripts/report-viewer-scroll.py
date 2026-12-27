#!/usr/bin/env python3
"""Compare an HD ABBA block and optionally the following reversed block without launching a desktop."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
from statistics import fmean, median

from delivery_measurement import PULL_REASONS, streams
from measurement_clock import CLOCK_GUARD_NS, CLOCK_MAX_WIDTH_NS, clock_bounds
from remote_measurement import NETWORK_PROFILES


ORDER = ('a1', 'b1', 'b2', 'a2')
BROWSERS = ('chromium', 'firefox')
VISIBLE = ('visible_changes_per_second', 'p95_ms', 'longest_ms', 'tail_ms', 'first_ms',
           'last_active_to_release_ms', 'gaps_over_50ms', 'input_duration_ms', 'visible_changes', 'bytes_down')
OPTIONAL = ('ink_return_ms', 'input_payload_bytes', 'settling_payload_bytes',
            'opening_gaps_over_50ms', 'later_gaps_over_50ms', 'opening_gaps_over_80ms',
            'later_gaps_over_80ms', 'later_changes_per_second', 'later_p95_ms')
CONTEXT = ('browser_version', 'browser_sha256', 'link', 'propagation_rtt_ms', 'bits_per_second_each_direction',
           'viewer', 'pixel_region', 'endpoint', 'input_method', 'interval_ns', 'notches')
FIXTURES = ('scripts/measure-viewer-scroll.py', 'scripts/network_fault.py', 'tests/clients/x11_scroll_pixels.c')
OBSERVERS = ('scripts/measurement_window.py', 'scripts/verify-session-profile.py', 'scripts/verify-remote-input.py',
             'scripts/browser_fixture.py', 'scripts/measurement_clock.py', 'scripts/delivery_measurement.py',
             'scripts/remote_measurement.py')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def p95(values):
    values = sorted(values)
    return values[math.ceil(.95 * len(values)) - 1] if values else None


def split_releases(run, trace, notches):
    # The gateway records counts, not button values. Infer the phase only
    # for a complete, ordered 2*N sequence in this fixed-point wheel fixture.
    data = dict(inferred_releases=None, release_io_overlap=None, release_p95_ms=None)
    if not trace:
        return data
    seat, io = trace
    start, stop = run['commands_ns'][0], run['release_ns'] + 1_000_000_000
    rows = [(a, b, n) for a, b, n in seat if start <= a * 1000 < stop]
    if sum(n for a, b, n in rows) != 2 * notches:
        return data
    require(all(a <= b and n > 0 for a, b, n in rows) and
            all(x[1] <= y[0] for x, y in zip(rows, rows[1:])), 'invalid seat trace')
    offset = 0
    releases = []
    for a, b, n in rows:
        if n == 1 and offset % 2:
            releases.append((a, b))
        offset += n
    return dict(inferred_releases=len(releases), release_p95_ms=p95((b-a)/1000 for a, b in releases),
                release_io_overlap=sum(bisect_right(io, a) < bisect_left(io, b) for a, b in releases))


def input_delays(run, method):
    # Only the fixed-target XTest fixture has known, equal-sized detents.
    # A merged event acknowledges all of its commands at the same callback.
    commands, events = run['commands_ns'], run['events']
    data = dict(dom_events=len(events), cmd_dom_p95_lo_ms=None, cmd_dom_p95_hi_ms=None,
                dom_press_p95_lo_ms=None, dom_press_p95_hi_ms=None, cmd_press_reply_p95_ms=None)
    anchors, split = run.get('clock_anchors'), run.get('before_anchor_count')
    if (method != 'XTest wheel on the private browser display' or not anchors
            or run.get('clock_guard_ns') != CLOCK_GUARD_NS or not split or not 0 < split < len(anchors)):
        return data
    try:
        lo, hi = clock_bounds(anchors)
    except AssertionError:
        return data
    if not (0 < hi-lo < CLOCK_MAX_WIDTH_NS and (lo, hi) == tuple(run['clock_offset_bounds_ns'])
            and anchors[split-1]['after_ns'] <= commands[0] and anchors[split]['before_ns'] >= run['settle_end_ns']
            and commands[-1] <= run['release_ns'] < run['settle_end_ns']
            and all(a < b for a, b in zip(commands, commands[1:]))):
        return data
    unit = min(abs(e['delta']) for e in events)
    callbacks = []
    for e in events:
        if not (unit and e['trusted'] is True and e['canvas'] is True and
                e['mode'] == events[0]['mode'] and e['mode'] in (0, 1)):
            return data
        count = e['delta'] * run['direction'] / unit
        when = round(e['ms'] * 1e6)
        if not (1 <= count <= 16 and count.is_integer()) or (callbacks and callbacks[-1] > when):
            return data
        callbacks.extend([when] * int(count))
    if len(callbacks) != len(commands) or any(t+hi < c for t, c in zip(callbacks, commands)):
        return data
    observed = p95(t-c for t, c in zip(callbacks, commands))
    data.update(cmd_dom_p95_lo_ms=max(0, observed+lo)/1e6, cmd_dom_p95_hi_ms=(observed+hi)/1e6)

    # Infer presses only for an ordered sequence of N press/release pairs.
    # Include RPCs started during settling, and never infer a visible frame.
    if 'settling_server' not in run:
        return data
    rows = run['server']['seat'] + run['settling_server']['seat']
    if (sum(r['events'] for r in rows) != 2 * len(commands)
            or any(type(r['events']) is not int or r['events'] <= 0 or r['start_us'] > r['response_us']
                   or r['start_us']*1000 > run['settle_end_ns'] for r in rows)
            or any(a['response_us'] > b['start_us'] for a, b in zip(rows, rows[1:]))):
        return data
    presses = [r for r in rows for _ in range(r['events'])][::2]
    starts = [r['start_us']*1000 for r in presses]
    if any(a < max(t+lo, c) for a, t, c in zip(starts, callbacks, commands)):
        return data
    arrived = p95(a-t for a, t in zip(starts, callbacks))
    data.update(dom_press_p95_lo_ms=max(0, arrived-hi)/1e6, dom_press_p95_hi_ms=(arrived-lo)/1e6,
                cmd_press_reply_p95_ms=p95(r['response_us']*1000-c for r, c in zip(presses, commands))/1e6)
    return data


def metrics(run, trace, notches, method):
    # Measurement already brackets XDamage against physical input. Do not
    # subtract browser timestamps from that clock, even for the tail.
    data = {k: run[k] for k in VISIBLE}
    require(all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in data.values()),
            'invalid visible metric')
    duration = run['release_ns'] - run['commands_ns'][0]
    require(run['visible_changes'] >= 2 and run['p95_ms'] <= run['longest_ms'] and
            run['input_duration_ms'] == duration / 1e6 and
            run['visible_changes_per_second'] == round(run['visible_changes'] * 1e9 / duration, 2),
            'inconsistent movement or physical input duration')
    require(run['trace_overflow'] is False and run['updates'], 'missing or overflowed delivery trace')
    server = run['server']
    seat, exports = server['seat'], server['exports']
    damage = [c.get('damage') for c in server['captures']]
    # Events and updates both use the browser clock. Count only complete
    # content updates in this interval. An idle 1x1 probe is not motion.
    start, end = run['events'][0]['ms'], run['events'][-1]['ms']
    updates = [u for u in run['updates'] if start <= u['complete_ms'] <= end and u['rectangles']
               and not (u['rectangles'] == [[0, 0, 1, 1]] and u['gateway']['rfb_bytes'] == 20)]
    data.update(split_releases(run, trace, notches))
    data.update(input_delays(run, method))
    data.update(exports=len(exports), seat_calls=len(seat), seat_singletons=sum(s['events'] == 1 for s in seat),
                seat_p95_ms=p95((s['response_us'] - s['start_us']) / 1000 for s in seat),
                readback_p95_ms=p95(e['readback_us'] / 1000 for e in exports),
                export_p95_ms=p95((e['sent_us'] - e['start_us']) / 1000 for e in exports),
                captures=len(damage), dom_updates=len(updates),
                viewer_active_p95_ms=p95(u['active_ms'] for u in updates),
                gateway_p95_ms=p95(u['gateway']['gateway_window_ms'] for u in updates))
    requests = server.get('requests')
    for reason in (PULL_REASONS[2], PULL_REASONS[3], PULL_REASONS[4]):
        data[reason] = sum(r['reason'] == reason for r in requests) if requests is not None else None
    for key in ('copy_pixels', 'modified_pixels'):
        data[key] = sum(d[key] for d in damage) if damage and all(d and key in d for d in damage) else None
    data['input_pulls'] = (sum(u['input_pulls'] for u in updates)
                           if updates and all('input_pulls' in u for u in updates) else None)
    require(all(v is None or (type(v) in (int, float) and math.isfinite(v) and v >= 0) for v in data.values()),
            'invalid delivery metric')
    return data


def identity(report):
    if 'bundle' in report:
        require(report.get('sealed_after_run') is True, 'unsealed bundle')
        bundle = report['bundle']
        version = bundle['commit'], bundle['payload']['sha256']
        require(all(isinstance(v, str) and v for v in version), 'invalid bundle identity')
        return version
    # Unbundled trials have no verified Git revision. Keep them identifiable
    # by the binaries and sources actually measured, never by the current HEAD.
    measured = [report[key] for key in ('capture', 'compositor_build', 'sources')]
    return ('source', hashlib.sha256(json.dumps(measured, sort_keys=True).encode()).hexdigest())


def payload_timing(run, writes):
    # Use the gateway's monotonic write timestamps, not browser time.
    # Count each successful write once even if it spans multiple updates.
    # Payload excludes WebSocket framing and can precede delivery by an RTT.
    start, stop, end = run['commands_ns'][0], run['release_ns'], run['settle_end_ns']
    require(start < stop < end, 'invalid payload interval')
    active = settling = 0
    for write in writes:
        at = write.wall_us * 1000
        if start <= at < stop:
            active += write.payload
        elif stop <= at < end:
            settling += write.payload
    require(active + settling > 0, 'no gateway writes in scroll interval')
    return dict(input_payload_bytes=active, settling_payload_bytes=settling)


def inspect(report, browser, expected, path, *, payload=False):
    require(report['browser'] == browser, 'browser differs from slot')
    require(report['backend'] == 'headless' and report['viewer_mode'] == 'hd' and
            report['delivery_timing'] is True and report['framebuffer_updates'] == 'pull', 'wrong measurement mode')
    viewer = report['viewer']
    require(viewer['mode'] == 'hd' and viewer['hd'] and viewer['interactive'] and viewer['connected'] and
            (viewer['width'], viewer['height'], viewer['dpr']) == (2560, 1600, 2), 'wrong viewer negotiation')
    require(report['link'] in NETWORK_PROFILES, 'unknown network profile')
    delay, rate = NETWORK_PROFILES[report['link']]
    require((report['propagation_rtt_ms'], report['bits_per_second_each_direction']) ==
            (round(2000 * delay), rate), 'network profile mismatch')
    require(report['sources_unchanged'] is True and report['cleanup'] is True and report['reconnections'] == 0 and
            set(report['encodings']) == {'tight'}, 'changed sources, cleanup, reconnect or encoding failure')
    version = identity(report)
    require(not expected or (version[0] != 'source' and version[0].startswith(expected)), 'unexpected commit')
    down, up = report['runs']
    require((down['direction'], up['direction']) == (1, -1), 'expected one down then one up')
    require(down['release_ns'] < up['commands_ns'][0], 'overlapping directions')
    require(report['returned_to_start'] and report['full_down_distance'] and report['final_text_difference'] < .1
            and abs(down['offset'] - 48 * report['notches']) <= 1 and abs(up['offset']) <= 1, 'bad text or distance')
    for run in (down, up):
        require(len(run['commands_ns']) == report['notches'] and
                run['commands_ns'][0] < run['release_ns'], 'bad input window')
    context = {k: report[k] for k in CONTEXT}
    if 'pixel_target' in report:
        context['pixel_target'] = report['pixel_target']
    context['fixtures'] = {k: report['sources'][k] for k in FIXTURES}
    # Older series may predate individual helpers. Keep those intact, but
    # never silently combine different coordinates, XTest drivers or clocks.
    context['fixtures'].update({k: report['sources'][k] for k in OBSERVERS if k in report['sources']})
    trace = writes = None
    raw = path.parent/'session/remote-delivery.json'
    if raw.is_file():
        delivery = json.loads(raw.read_bytes())
        _, writes = streams(delivery)  # validate completeness and monotonic order
        trace = delivery['seat'], [mark[1] for mark in delivery['events']]
    result = dict(version=version, context=context, start=down['commands_ns'][0], end=up['release_ns'])
    for direction, run in (('down', down), ('up', up)):
        result[direction] = metrics(run, trace, report['notches'], report['input_method'])
        if payload:
            require(writes is not None, 'missing gateway writes')
            result[direction].update(payload_timing(run, writes))
    return result


def verify_movement(run, movements):
    """Recompute the observed movement statistics, including the two input boundaries."""
    start, stop, end = run['commands_ns'][0], run['release_ns'], run['settle_end_ns']
    active = [ns for ns in movements if start <= ns <= stop]
    require(len(active) >= 2, 'insufficient visible changes in pixel trace')
    gaps = [(b-a)/1e6 for a, b in zip(active, active[1:])]
    last = max((ns for ns in movements if stop < ns <= end), default=stop)
    expected = dict(visible_changes=len(active), first_ms=(active[0]-start)/1e6,
                    last_active_to_release_ms=(stop-active[-1])/1e6, tail_ms=(last-stop)/1e6,
                    p95_ms=p95(gaps), longest_ms=max(gaps), gaps_over_50ms=sum(g > 50 for g in gaps))
    for key, value in expected.items():
        require(run[key] == value, f'pixel trace disagrees with {key}')
    # Assign a crossing gap to the phase in which it started. Use the
    # entire later input window for the rate, even if no pixels changed.
    boundary = start + 600_000_000
    split = bisect_left(active, boundary)
    phase = {}
    for limit in (50, 80):
        phase[f'opening_gaps_over_{limit}ms'] = sum(g > limit for g in gaps[:split])
        phase[f'later_gaps_over_{limit}ms'] = sum(g > limit for g in gaps[split:])
    phase['later_changes_per_second'] = ((len(active) - split) * 1e9 / (stop - boundary)
                                         if stop > boundary else None)
    phase['later_p95_ms'] = p95(gaps[split:])
    return phase


def pixel_timing(path, report, sample, motion):
    """Time the final exact text match and optionally replay both directions."""
    up = report['runs'][1]
    start, stop, end = up['commands_ns'][0], up['release_ns'], up['settle_end_ns']
    require(start < stop < end, 'invalid return interval')
    initial = report['initial_ink']
    require(type(initial) is int and initial >= 100, 'insufficient reference ink')
    previous = match = None
    changed = observed = False
    movements = []
    with (path.parent/'pixels.jsonl').open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):  # Ignore a partial record at probe shutdown.
                break
            row = json.loads(line)
            ns, ink, difference = row['ns'], row['ink'], row['difference']
            require(type(ns) is int and (previous is None or ns > previous), 'unordered pixel trace')
            require(type(ink) is int and type(difference) is int and ink >= 0 and
                    abs(ink-initial) <= difference <= ink+initial, 'invalid ink difference')
            if previous is None:
                require(ns < report['runs'][0]['commands_ns'][0] and difference == 0,
                        'missing initial text mask')
            if motion:
                require(type(row['moved']) is bool and (previous is not None or not row['moved']),
                        'invalid movement marker')
                if row['moved']:
                    movements.append(ns)
            previous = ns
            if not start <= ns <= end:
                continue
            observed |= ns >= stop
            if difference:
                changed = True
                match = None
            elif match is None:
                match = ns
    require(changed and observed, 'incomplete text return trace')
    # A small residual difference can pass the movement check. Never
    # substitute the last large movement or the timeout for an exact match.
    sample['up']['ink_return_ms'] = max(0, match-stop) / 1e6 if match is not None else None
    if motion:
        require(report['final_text_difference'] == difference / initial, 'final text difference mismatch')
        for direction, run in zip(('down', 'up'), report['runs']):
            sample[direction].update(verify_movement(run, movements))


def read_sample(log, browser, slot, expected, *, settling=False, ink_return=False, payload=False, motion=False):
    sample = dict(slot=slot, browser=browser, log=str(log), passed=None, problems=[])
    try:
        if log.is_dir() or log.name == 'result.json':
            path = log if log.name == 'result.json' else log/'result.json'
        else:
            roots = [Path(line.strip()) for line in log.read_text(errors='replace').splitlines()
                     if Path(line.strip()).name.startswith('viewer-scroll-')]
            require(len(roots) == 1, 'expected exactly one measurement directory')
            root, = roots
            path = (root if root.is_absolute() else log.parent/root)/'result.json'
        sample['result'] = str(path.resolve())
        report = json.loads(path.read_bytes())
        require(isinstance(report, dict), 'invalid report')
        sample['actual_browser'] = report.get('browser')
        for key in ('passed', 'failure', 'bundle', 'browser_version', 'backend', 'viewer_mode', 'link',
                    'propagation_rtt_ms', 'bits_per_second_each_direction', 'delivery_timing', 'load_average_before',
                    'final_text_difference', 'reconnections', 'capture', 'compositor_build', 'transport'):
            if key in report:
                sample[key] = report[key]
        require(report.get('passed') is True, 'failed run: ' + str(report.get('failure', 'unknown')))
        sample.update(inspect(report, browser, expected, path, payload=payload))
        if settling or payload or motion:
            down, up = report['runs']
            for run in (down, up):
                commands = run['commands_ns']
                require(type(run['settle_end_ns']) is int and
                        all(a < b for a, b in zip(commands, commands[1:])) and
                        commands[-1] <= run['release_ns'] < run['settle_end_ns'] and
                        run['tail_ms'] <= (run['settle_end_ns'] - run['release_ns']) / 1e6,
                        'invalid input or settling interval')
            require(down['settle_end_ns'] < up['commands_ns'][0], 'overlapping settling intervals')
            sample['settle_end_ns'] = up['settle_end_ns']
        if ink_return or motion:
            pixel_timing(path, report, sample, motion)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        sample['problems'].append(str(exc))
    return sample


def paired(samples, direction):
    # Exclude BOTH sides when a metric is missing. Each pair, not each
    # individual frame, has equal weight. Mean(p95) is not a pooled p95.
    pairs = [(i, samples['a'+i][direction], samples['b'+i][direction]) for i in ('1', '2')
             if not any(samples[arm+i]['problems'] for arm in 'ab')]
    result = {}
    for key in (pairs[0][1] if pairs else ()):
        # For [lo, hi] intervals, B minus A spans [B.lo-A.hi, B.hi-A.lo].
        other = key
        if key.endswith(('_lo_ms', '_hi_ms')):
            other = key[:-6] + ('_hi_ms' if key.endswith('_lo_ms') else '_lo_ms')
        rows = [(i, a, b) for i, a, b in pairs if a[key] is not None and b[key] is not None]
        diffs = {i: b[key]-a[other] for i, a, b in rows}
        result[key] = dict(n=len(rows), a=fmean(a[key] for _, a, _ in rows) if rows else None,
                           b=fmean(b[key] for _, _, b in rows) if rows else None,
                           delta=fmean(diffs.values()) if rows else None, differences=diffs)
    return dict(pairs=[i for i, _, _ in pairs], metrics=result)


def block_report(directory, pattern, browsers, a, b, *, settling, ink_return=False, payload=False, motion=False):
    samples = [read_sample(directory/pattern.format(slot=slot, browser=browser), browser, slot,
                           a if slot.startswith('a') else b, settling=settling, ink_return=ink_return,
                           payload=payload, motion=motion)
               for browser in browsers for slot in ORDER]
    paths = Counter(s.get('result') for s in samples)
    for s in samples:
        if 'result' in s and paths[s['result']] > 1:
            s['problems'].append('duplicate result')
    for arm in 'ab':
        valid = [s for s in samples if s['slot'][0] == arm and not s['problems']]
        if len({s['version'] for s in valid}) > 1:
            for s in valid:
                s['problems'].append('inconsistent version in arm ' + arm)
    summary = {}
    for browser in browsers:
        block = {s['slot']: s for s in samples if s['browser'] == browser}
        valid = [s for s in block.values() if not s['problems']]
        problems = []
        if any(left['end'] >= right['start'] for left, right in zip(valid, valid[1:])):
            problems.append('measurements overlap or are out of ABBA order')
        if len({json.dumps(s['context'], sort_keys=True) for s in valid}) > 1:
            problems.append('mixed links, browsers, viewer settings or fixtures')
        if len({s['slot'][0] for s in valid}) == 2 and len({s['version'] for s in valid}) == 1:
            problems.append('identical A and B versions')
        if len({s['version'][0] == 'source' for s in valid}) > 1:
            problems.append('mixed sealed and unbundled versions')
        for s in valid:
            s['problems'].extend(problems)
        summary[browser] = {d: paired(block, d) for d in ('down', 'up')}
    return dict(complete=not any(s['problems'] for s in samples), samples=samples, summary=summary)


def combined_medians(forward, reverse):
    require(forward['complete'] and reverse['complete'], 'both blocks must be complete')
    first, second = forward['samples'], reverse['samples']
    samples = first + second
    require(len({s['result'] for s in samples}) == len(samples), 'duplicate result across blocks')
    require(max(s['settle_end_ns'] for s in first) < min(s['start'] for s in second),
            'reverse block must follow the entire forward block')
    timeline = sorted(samples, key=lambda s: s['start'])
    require(all(left['settle_end_ns'] < right['start'] for left, right in zip(timeline, timeline[1:])),
            'overlapping browser measurements')
    # Each complete block has a single version per arm. Compare payloads
    # as well as commit IDs, even when the caller supplies no prefixes.
    a, b = first[0]['version'], first[1]['version']
    require((second[0]['version'], second[1]['version']) == (b, a), 'versions were not swapped')
    common = ('link', 'viewer', 'endpoint', 'input_method', 'interval_ns', 'notches', 'fixtures')
    require(all(s['context'][k] == first[0]['context'][k] for k in common for s in samples),
            'different measurement scenarios')
    medians = {}
    for browser in forward['summary']:
        runs = [s for s in samples if s['browser'] == browser]
        require(all(s['context'] == runs[0]['context'] for s in runs), f'{browser} context changed between blocks')
        medians[browser] = {}
        for direction in ('down', 'up'):
            table = medians[browser][direction] = {}
            fields = VISIBLE + tuple(k for k in OPTIONAL if all(s[direction].get(k) is not None for s in runs))
            for arm, version in (('a', a), ('b', b)):
                bursts = [s[direction] for s in runs if s['version'] == version]
                require(len(bursts) == 4, 'expected four bursts per version')
                table[arm] = dict(version=version, n=4, metrics={k: median(r[k] for r in bursts) for k in fields})
    return medians


def compare(directory, pattern, browsers=BROWSERS, a=None, b=None, reverse_pattern=None, *,
            ink_return=False, payload=False, motion=False):
    checks = dict(ink_return=ink_return, payload=payload, motion=motion)
    forward = block_report(directory, pattern, browsers, a, b, settling=reverse_pattern is not None,
                           **checks)
    if reverse_pattern is None:
        return forward
    reverse = block_report(directory, reverse_pattern, browsers, b, a, settling=True, **checks)
    result = dict(complete=False, forward=forward, reverse=reverse, problems=[], medians={})
    try:
        result['medians'] = combined_medians(forward, reverse)
        result['complete'] = True
    except ValueError as exc:
        result['problems'].append(str(exc))
    return result


def show(report, details=False):
    if 'medians' not in report:
        return show_block(report, details)
    for key in ('forward', 'reverse'):
        print(f'{key.capitalize()} block (local A and B)')
        show_block(report[key], details)
    if not report['complete']:
        print('No combined medians:', *report['problems'])
        return
    print('Medians of four bursts per version. P95 rows use burst P95s. A and B follow the forward block.')
    for browser, directions in report['medians'].items():
        for direction, table in directions.items():
            a, b = table['a'], table['b']
            print(browser, direction, 'n=4', 'A', *a['version'], 'B', *b['version'])
            print(f"{'metric':<27} {'A':>11} {'B':>11}")
            for name in a['metrics']:
                print(f"{name:<27} {a['metrics'][name]:11.3f} {b['metrics'][name]:11.3f}")


def show_block(report, details):
    samples = report['samples']
    print(f"Usable runs {sum(not s['problems'] for s in samples)}/{len(samples)}")
    for s in samples:
        bundle = s['bundle'] if isinstance(s.get('bundle'), dict) else {}
        version, payload = s.get('version', (bundle.get('commit', '?'), '?'))
        rate = s.get('bits_per_second_each_direction', '?')
        link = f"{s.get('link', '?')} {s.get('propagation_rtt_ms', '?')}ms {rate}bps/dir"
        status = ', '.join(s['problems']) or 'OK'
        print(s['browser'], s['slot'], str(version)[:10], str(payload)[:10], link, status, s.get('result', s['log']))
    print('Equal-weight paired means. P95 rows average burst P95s. Deltas are B minus A.')
    if details:
        print('Input P95s weight physical notches. Press RPCs are inferred. Clock bounds propagate through deltas.')
    for browser, directions in report['summary'].items():
        for direction, table in directions.items():
            print(f"{browser} {direction}   pairs={len(table['pairs'])}/2")
            print(f"{'metric':<27} n {'A':>11} {'B':>11} {'delta':>11} {'B1-A1':>11} {'B2-A2':>11}")
            for name, row in table['metrics'].items():
                if not details and name not in VISIBLE and name not in OPTIONAL:
                    continue
                values = [row['a'], row['b'], row['delta'], *(row['differences'].get(i) for i in ('1', '2'))]
                print(f"{name:<27} {row['n']}", *(f'{v:11.3f}' if v is not None else f"{'-':>11}" for v in values))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--pattern', default='{slot}-hd-{browser}.log',
                        help='relative log or result.json template with {slot} and {browser}')
    parser.add_argument('--reverse-pattern',
                        help='template for a later block with A and B swapped, to compute four-burst medians')
    parser.add_argument('--browser', choices=BROWSERS, help='restrict to one browser')
    parser.add_argument('--a', help='expected sealed A commit prefix')
    parser.add_argument('--b', help='expected sealed B commit prefix')
    parser.add_argument('--details', action='store_true', help='include diagnostic stage metrics')
    parser.add_argument('--ink-return', action='store_true',
                        help='read pixels.jsonl to time the final exact return of the initial text mask on scroll up')
    parser.add_argument('--verify-motion', action='store_true',
                        help='include --ink-return, split gaps over 50 and 80 ms at 600 ms and replay later motion')
    parser.add_argument('--payload-timing', action='store_true',
                        help='split gateway WebSocket payload at wheel release using successful write times')
    parser.add_argument('--json', action='store_true', help='include raw per-sample measurements and metadata')
    options = parser.parse_args()
    browsers = [options.browser] if options.browser else BROWSERS
    try:
        report = compare(options.directory, options.pattern, browsers, options.a, options.b, options.reverse_pattern,
                         ink_return=options.ink_return, payload=options.payload_timing, motion=options.verify_motion)
    except (KeyError, IndexError, ValueError) as exc:
        parser.error(str(exc))
    if options.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        show(report, options.details)
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
