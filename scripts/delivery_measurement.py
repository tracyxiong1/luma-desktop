"""Correlate private Headless viewer traces using RFB byte offsets and sealed frame inodes."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import json


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    wall_us: int
    cpu_us: int
    payload: int | None


def streams(trace):
    """Reconstruct the byte stream on both sides of image packing and WebSocket retries."""
    if trace['truncated']:
        raise ValueError('Gateway delivery trace overflow')
    blocks = {'read': [], 'sent': []}
    offsets = dict.fromkeys(blocks, 0)
    wall = cpu = 0
    for kind, at, thread, size, payload in trace['events']:
        if (kind not in blocks or at < wall or thread < cpu or size <= 0
                or (kind == 'read' and payload is not None)
                or (kind == 'sent' and (payload is None or payload <= 0))):
            raise ValueError('Invalid gateway trace event')
        wall, cpu = at, thread
        blocks[kind].append(Block(offsets[kind], offsets[kind]+size, wall, cpu, payload))
        offsets[kind] += size
        if offsets['sent'] > offsets['read']:
            raise ValueError('Gateway sent unobserved bytes')
    return blocks['read'], blocks['sent']


def gateway_interval(streams, start, end):
    """Intersect half-open byte ranges. A single write can span two reads and vice versa."""
    if not 0 <= start < end:
        raise ValueError('Empty or inverted RFB byte interval')
    reads, writes = ([b for b in blocks if b.start < end and start < b.end] for blocks in streams)
    if any(not group or group[0].start > start or group[-1].end < end for group in (reads, writes)):
        raise ValueError('Incomplete RFB byte interval')
    # Attribute each byte to its own read and successful WebSocket write.
    i = j = 0
    cursor = start
    weighted = peak = 0
    while cursor < end:
        read, sent = reads[i], writes[j]
        age = sent.wall_us - read.wall_us
        if age < 0:
            raise ValueError('Write predates the corresponding read')
        stop = min(read.end, sent.end, end)
        weighted += (stop-cursor)*age
        peak = max(peak, age)
        cursor = stop
        i += int(cursor == read.end)
        j += int(cursor == sent.end)
    shared_read = reads[0].start != start or reads[-1].end != end
    shared_write = writes[0].start != start or writes[-1].end != end
    return dict(first_read_us=reads[0].wall_us, last_read_us=reads[-1].wall_us,
                first_write_us=writes[0].wall_us, last_write_us=writes[-1].wall_us,
                read_blocks=len(reads), write_blocks=len(writes), shared_read=shared_read, shared_write=shared_write,
                rfb_bytes=end-start, websocket_payload_bytes=None if shared_write else sum(b.payload for b in writes),
                gateway_byte_mean_ms=weighted/(end-start)/1000, gateway_byte_max_ms=peak/1000,
                gateway_window_ms=(writes[-1].wall_us - reads[0].wall_us)/1000,
                gateway_thread_cpu_ms=(writes[-1].cpu_us - reads[0].cpu_us)/1000)


PULL_REASONS = {1: 'connected', 2: 'pipelined', 3: 'copy_drained', 4: 'viewer_pull'}


def stages(run, *, requests=None, damage=None):
    """Never use proximity alone to choose between two candidate captures."""
    exports, captures = defaultdict(list), defaultdict(list)
    encodes = []
    for path in (run/'compositor.log', run/'remote-exporter-1.log'):
        with path.open(errors='replace') as stream:
            for line in stream:
                if not line.startswith('delivery_'):
                    continue
                kind, *values = line.split()
                inode, *fields = map(int, values)
                if kind == 'delivery_export':
                    exports[inode].append(fields)
                elif kind == 'delivery_capture':
                    captures[inode].append(fields)
                elif kind == 'delivery_damage' and damage is not None:
                    ready, quality, copied, modified, dy = fields
                    key = (inode, ready)
                    if (key in damage or copied < 0 or modified < 0 or not -1 <= quality <= 9
                            or not captures[inode] or captures[inode][-1][2] != ready):
                        raise ValueError('Inconsistent capture damage trace')
                    damage[key] = dict(tight_quality=quality, copy_pixels=copied,
                                       modified_pixels=modified, copy_dy=dy if copied else None)
                elif kind == 'delivery_encode':
                    encodes.append((inode, *fields))
                elif kind == 'delivery_request' and requests is not None:
                    start, sent, seq, reason, pulls = fields
                    if seq != len(requests)+1 or reason not in PULL_REASONS or sent < start or pulls < 0:
                        raise ValueError('Inconsistent incremental request trace')
                    # The inode identifies the preceding frame. It cannot
                    # identify a future reply or prove that one was produced.
                    requests.append(dict(trigger_inode=inode, start_us=start, sent_us=sent,
                                         sequence=seq, reason=PULL_REASONS[reason], pull_count=pulls))
    return exports, captures, encodes


def scroll_delivery(bursts, run):
    """Join viewer updates by byte range. Server activity is a separate time series.

    A wheel burst has no unique marker per input. Several gestures, captures
    and encodes can contribute to one visible change.
    """
    trace = json.loads((run/'remote-delivery.json').read_text())
    blocks = streams(trace)
    requests = []
    damage = {}
    exports, captures, encodes = stages(run, requests=requests, damage=damage)

    def activity(during):
        return dict(
            seat=[dict(start_us=a, response_us=b, events=n) for a, b, n in trace['seat'] if during(a)],
            exports=sorted((dict(inode=i, start_us=a, sent_us=b, copy_us=c, readback_us=d, pixels=n)
                            for i, rows in exports.items() for a, b, c, d, n in rows if during(a)),
                           key=lambda row: row['start_us']),
            captures=sorted((dict(inode=i, received_us=a, refresh_us=b, ready_us=c, size=n, pending=p,
                                  damage=damage.get((i, c)))
                             for i, rows in captures.items() for a, b, c, n, p in rows if during(a)),
                            key=lambda row: row['received_us']),
            encodes=[dict(inode=i, start_us=a, end_us=b, frames=n, success=ok, rectangle_bytes=size)
                     for i, a, b, n, ok, size in encodes if during(a)],
            # Old bundles do not report requests. Distinguish that from
            # an instrumented session with no requests in this interval.
            requests=[r for r in requests if during(r['start_us'])] if requests else None)

    previous_end = 0
    for burst in bursts:
        if burst['trace_overflow']:
            raise ValueError('Viewer delivery trace overflow')
        if not burst['updates']:
            raise ValueError('No viewer updates recorded during scroll and settling')
        for update in burst['updates']:
            start, end = update['start_byte'], update['end_byte']
            if start < previous_end:
                raise ValueError('Overlapping scroll updates')
            update['gateway'] = gateway_interval(blocks, start, end)
            previous_end = end
        start_ns, end_ns = burst['commands_ns'][0], burst['release_ns']
        burst['server'] = activity(lambda at: start_ns <= at*1000 <= end_ns)
        if 'clock_offset_bounds_ns' in burst:
            stop_ns = burst['settle_end_ns']
            lower, upper = burst['clock_offset_bounds_ns']
            if not start_ns < end_ns < stop_ns or not lower < upper:
                raise ValueError('Invalid scrolling interval or clock bounds')
            # Keep the input-only series stable for earlier measurements. A
            # transaction belongs to the interval where it began, exactly once.
            burst['settling_server'] = activity(lambda at: end_ns < at*1000 <= stop_ns)

            def relative(ms, base_ns):
                delta = round(ms * 1_000_000) - base_ns
                return [(delta + offset) / 1e6 for offset in (lower, upper)]

            for event in burst['events']:
                event['from_release_ms'] = relative(event['ms'], end_ns)
            for update in burst['updates']:
                gateway = update['gateway']
                update['complete_from_release_ms'] = relative(update['complete_ms'], end_ns)
                update['first_write_to_viewer_entry_ms'] = relative(update['start_ms'], gateway['first_write_us']*1000)
                update['last_write_to_viewer_complete_ms'] = relative(update['complete_ms'], gateway['last_write_us']*1000)


def capture_interval(logs, gateway, marks):
    exports, captures, encodes = logs
    pointer = marks['pointer_ns']/1000
    first, last = gateway['first_read_us'], gateway['last_read_us']
    candidates = [e for e in encodes if pointer <= e[1] <= last]
    if len(candidates) != 1:
        return None, 'multiple_or_missing_encodes'
    inode, encode_start, encode_end, count, success, encoded = candidates[0]
    if not success or encode_start > first or encode_start > encode_end:
        return None, 'inconsistent_encode'
    # The pinned exporter counts rectangle bytes separately from the four-byte
    # FramebufferUpdate header. Custom sends may not be in that counter.
    if encoded + 4 != gateway['rfb_bytes']:
        return None, 'rfb_size_mismatch'
    if count != 1:
        return None, 'merged_or_reused_capture'
    if len(exports.get(inode, ())) != 1 or len(captures.get(inode, ())) != 1:
        return None, 'missing_or_reused_frame_inode'
    start, sent, copied, readback, pixels = exports[inode][0]
    received, refresh, ready, size, pending = captures[inode][0]
    if pending:
        return None, 'prior_damage_pending'
    # A receiver on another CPU can wake before sendmsg returns.
    if not (pointer <= start <= sent and start <= received <= refresh <= ready <= encode_start
            and pixels*4 == size and 0 <= copied <= readback <= sent-start):
        return None, 'inconsistent_capture'
    return dict(frame_inode=inode, readback_bytes=size, capture_begin_us=received, capture_ready_us=ready,
                export_begin_us=start, export_sent_us=sent, encode_begin_us=encode_start, encode_end_us=encode_end,
                qt_swap_to_export_ms=(start-marks['frame_swapped_ns']/1000)/1000,
                copy_framebuffer_ms=copied/1000, readback_ms=readback/1000, export_ms=(sent-start)/1000,
                capture_ms=(ready-received)/1000, refresh_ms=(ready-refresh)/1000,
                ready_to_encode_ms=(encode_start-ready)/1000, encode_and_send_ms=(encode_end-encode_start)/1000), None


def correlate(case, run, summary):
    """Join the clicked marker to its decoded update and eligible server stages."""
    trace = json.loads((run/'remote-delivery.json').read_text())
    blocks = streams(trace)
    logs = stages(run)
    result = dict(samples=len(case['samples']), gateway_matches=0, complete_matches=0)
    unassigned = Counter()
    measures = defaultdict(list)
    previous_end = 0
    for sample in case['samples']:
        frame = sample.get('rfb')
        if frame is None:
            reason = 'no_synchronous_marker'
        elif frame['start_byte'] < previous_end:
            reason = 'overlapping_rfb_updates'
        else:
            previous_end = frame['end_byte']
            gateway = gateway_interval(blocks, frame['start_byte'], frame['end_byte'])
            sample['gateway'] = gateway
            result['gateway_matches'] += 1
            for field, value in gateway.items():
                if field.endswith(('_ms', '_bytes')) and value is not None:
                    measures[field].append(value)
            measures['viewer_update_ms'].append(sample['rfb_update_ms'])
            measures['viewer_handler_ms'].append(frame['active_ms'])
            measures['viewer_between_calls_ms'].append(sample['rfb_update_ms'] - frame['active_ms'])
            for edge, browser_ms, server_us in (
                    ('first_write_to_viewer_entry', frame['start_ms'], gateway['first_write_us']),
                    ('last_write_to_viewer_complete', frame['complete_ms'], gateway['last_write_us'])):
                bounds = [(browser_ms + offset/1e6 - server_us/1000) for offset in case['clock_offset_bounds_ns']]
                sample[edge+'_ms'] = bounds
                measures[edge+'_upper_ms'].append(bounds[1])
            measures['viewer_complete_to_window_upper_ms'].append(sample['rfb_complete_to_browser_window_ms'][1])
            capture, reason = capture_interval(logs, gateway, sample['qt_marks'])
            if capture:
                result['complete_matches'] += 1
                sample['capture'] = capture
                for field, value in capture.items():
                    if field.endswith(('_ms', '_bytes')):
                        measures[field].append(value)
        if reason:
            sample['unassigned'] = reason
            unassigned[reason] += 1
    def statistics(key, values):
        distribution = summary(values)
        if key.endswith('_bytes'):
            return {field.removesuffix('_ms'): value for field, value in distribution.items()}
        return distribution
    result.update(unassigned=dict(unassigned), segments={k: statistics(k, v) for k, v in measures.items()})
    return result
