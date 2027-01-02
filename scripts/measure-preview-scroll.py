#!/usr/bin/env python3
"""Compare a Qt or Chrome list on isolated VNC and Luma displays through the same delayed link."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import groupby
import json
import math
import os
import re
from pathlib import Path
import runpy
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread, Timer
import time
from urllib.parse import parse_qs, urlsplit
import zlib

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def qt_scroll_log():
    path = Path(sys.argv[2])
    with path.open('w', buffering=1) as positions, path.with_suffix('.events').open('w', buffering=1) as events:
        def record(value):
            print(time.time_ns() // 1_000_000, file=events)
            print(value, file=positions)
        yield record


def show_grid():
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQuick import QQuickView

    app = QGuiApplication([])
    window = QQuickView()
    window.setFlags(Qt.FramelessWindowHint)
    window.engine().addImportPath(str(ROOT/'ui'))
    window.setSource(QUrl.fromLocalFile(str(ROOT/'scripts/PreviewScrollGrid.qml')))
    assert window.status() == QQuickView.Ready, window.errors()
    window.setPosition(240, 130)
    with qt_scroll_log() as record:
        window.rootObject().scrolled.connect(record)
        window.show()
        app.exec()


def show_list():
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QListWidget, QVBoxLayout, QWidget

    app = QApplication([])
    window = QWidget()
    window.setWindowFlag(Qt.FramelessWindowHint)
    window.setFixedSize(640, 400)
    window.move(240, 130)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    marker = QWidget()
    marker.setFixedHeight(28)
    marker.setStyleSheet('background-color: #1030ff')
    layout.addWidget(marker)
    rows = QListWidget()
    rows.setAlternatingRowColors(True)
    rows.setVerticalScrollMode(QListWidget.ScrollPerPixel)
    rows.addItems([f'Document {i:04}     Project notes for meeting {i % 31:02}' for i in range(1000)])
    layout.addWidget(rows)
    window.show()
    rows.scrollToItem(rows.item(500), QListWidget.PositionAtCenter)
    with qt_scroll_log() as record:
        rows.verticalScrollBar().valueChanged.connect(record)
        app.exec()


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def stop(process):
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def require_grid_ink(minimum):
    assert minimum['icon'] >= 200 and minimum['caption'] >= 80, minimum


def grid_ink(canvas, point):
    # Check three complete rows on the delivered canvas, including the
    # lightest icon. Missing artwork must not make the workload cheaper.
    minimum = canvas.evaluate("""(c, [x, y]) => {
        const ctx = c.getContext('2d');
        const scale = c.width / 1120;
        function ink(left, top, height) {
            const data = ctx.getImageData(left*scale, top*scale, 54*scale, height*scale).data;
            let count = 0;
            for (let p = 0; p < data.length; p += 4)
                if (Math.max(Math.abs(data[p]-237), Math.abs(data[p+1]-241),
                             Math.abs(data[p+2]-248)) > 32) count++;
            return count / (scale*scale);
        }
        let icon = Infinity, caption = Infinity;
        for (let i = 0; i < 18; i++) {
            const left = x - 120 + 106 * (i % 6) + 26;
            const top = y - 180 + 28 + 96 * Math.floor(i / 6);
            icon = Math.min(icon, ink(left, top + 10, 48));
            caption = Math.min(caption, ink(left, top + 64, 18));
        }
        return {icon, caption};
    }""", point)
    return minimum


def continuous_motion(timeline):
    changes = timeline['changes']
    start, end = timeline['inputs'][0], timeline['inputs'][-1]
    # Preserve the raw gaps, but separate complete intervals within each
    # input burst from the deliberate pause and post-input refinement.
    # Do not infer breaks from slow dispatch: those stalls count.
    spans = [(start, end)]
    if 'input_break' in timeline:
        before, after = timeline['input_break']
        assert start <= before < after <= end
        spans = [(start, before), (after, end)]
    continuous = [(a, b) for a, b in zip(changes, changes[1:])
                  if any(lo <= a and b <= hi for lo, hi in spans)]
    return spans, continuous


def panel_rollover(timeline, log):
    """Find captures covering the HD clock area after the minute boundary."""
    epoch = timeline['epoch_ms']
    start = epoch + timeline['inputs'][0]
    end = epoch + timeline['inputs'][-1]
    boundary = (int(start) // 60000 + 1) * 60000
    captures = []
    current = None
    for line in log.splitlines():
        if current is not None:
            if line.startswith('damage '):
                current['copied_pixels'] = int(line.split()[1])
            elif line.startswith('sparse '):
                pieces, actual, bounds = map(int, line.split()[1:])
                current['sparse'] = dict(pieces=pieces, pixels=actual, bounds=bounds)
            elif line.startswith('send '):
                current['quality'] = int(line.split()[2])
                current = None
        if not line.startswith('capture '):
            continue
        current = None
        stamp, x, y, width, height = map(int, line.split()[1:6])
        # The paired viewer is 1120 CSS pixels wide at 2x. A combined
        # capture may include the browser even when no pixels were copied.
        if boundary <= stamp <= end and y < 56 and x + width >= 2100:
            current = dict(ms=stamp - epoch, rect=[x, y, width, height])
            captures.append(current)
    return dict(boundary_ms=boundary - epoch, captures=captures)


def copy_capture_gaps(timeline, log, level=3):
    """Measure send to next capture, including compositor scheduling, on either exporter version."""
    start = timeline['epoch_ms'] + timeline['inputs'][0]
    end = timeline['epoch_ms'] + timeline['inputs'][-1]
    sent = None
    paced = eligible = False
    gaps = []
    for line in log.splitlines():
        if line.startswith('capture '):
            fields = line.split()
            stamp = int(fields[1])
            if sent is not None and start <= sent <= stamp <= end:
                gaps.append(stamp - sent)
            sent = None
            paced = len(fields) == 10 and fields[6] == '1'
            eligible = False
        elif line.startswith('damage ') and paced:
            copied, changed = map(int, line.split()[1:3])
            eligible = copied >= 768 * 1024 and changed <= 768 * 1024
        elif line.startswith('send '):
            if eligible:
                _, stamp, quality, _, _, ok = line.split()
                if quality == str(level) and int(ok):
                    sent = int(stamp)
            paced = eligible = False
    return gaps


def summarize_capture(timeline, log):
    """Time from the latest exporter capture to the next local send, not presentation."""
    start = timeline['epoch_ms'] + timeline['inputs'][0]
    end = timeline['epoch_ms'] + timeline['inputs'][-1]
    samples = {}
    capture = damage = previous = pull = None
    requested = None
    refresh = encoding = finished = None
    for line in log.splitlines():
        if line.startswith('capture '):
            fields = line.split()
            capture = int(fields[1])
            requested = fields[-1] if len(fields) == 10 else None
            pull = None
            damage = refresh = encoding = finished = None
        elif line.startswith('refresh_ms '):
            refresh = tuple(map(int, line.split()[1:]))
        elif line.startswith('pull_ms ') and refresh and pull is None and requested == '0':
            pull = int(line.split()[1])
        elif line.startswith('encode_start '):
            encoding = int(line.split()[1])
        elif line.startswith('encode_end '):
            finished = int(line.split()[1])
        elif line.startswith('damage '):
            damage = tuple(map(int, line.split()[1:3]))
        elif line.startswith('send '):
            sent, quality, _, total, ok = map(int, line.split()[1:])
            if (capture is not None and start <= capture <= end and sent >= capture
                    and damage and ok and previous is not None and total >= previous):
                copied, changed = damage
                if copied or changed:
                    kind = 'copy' if copied else 'paint'
                    # Use monotonic stamps within the exporter. The waiting
                    # interval includes scheduling and waiting for a viewer pull.
                    stages = ()
                    pull_wait = None
                    if refresh and encoding is not None and finished is not None:
                        begin, ready = refresh
                        assert begin <= ready <= encoding <= finished
                        stages = (ready - begin, encoding - ready, finished - encoding)
                        # Only split waits with no request at capture. The first
                        # callback may still be a probe, not the pull that drains it.
                        if pull is not None and ready <= pull <= encoding:
                            pull_wait = (pull - ready, encoding - pull)
                    samples.setdefault(f'q{quality}_{kind}', []).append(
                        (sent - capture, total - previous, stages, copied, changed, pull_wait))
            previous = total
            capture = damage = None
    result = {}
    for key, rows in samples.items():
        delays, sizes = map(sorted, zip(*(row[:2] for row in rows)))
        n = len(rows)
        result[key] = dict(count=n, mean_ms=round(sum(delays) / n, 1),
                           p95_ms=delays[math.ceil(.95 * n) - 1], max_ms=delays[-1],
                           encoded_bytes=sum(sizes),
                           copied_pixels=sum(row[3] for row in rows),
                           modified_pixels=sum(row[4] for row in rows))
        pulls = [row[5] for row in rows if row[5] is not None]
        if pulls:
            before, after = zip(*pulls)
            result[key]['first_request'] = dict(count=len(pulls), before_ms=sum(before),
                after_ms=sum(after), max_before_ms=max(before), max_after_ms=max(after))
        if all(row[2] for row in rows):
            for stage, values in zip(('refresh', 'wait', 'encode_send'), zip(*(row[2] for row in rows))):
                result[key][stage] = dict(mean_ms=round(sum(values) / n, 1),
                                          p95_ms=sorted(values)[math.ceil(.95 * n) - 1], max_ms=max(values))
    return result


def summarize_delivery(timeline, frames):
    """Intersect visible stalls with incomplete RFB updates on the viewer clock."""
    _, continuous = continuous_motion(timeline)
    pauses = [(a, b) for a, b in continuous if b - a >= 150]
    # Updates are decoded serially. A fragment interval can include both
    # network waits and browser work. Its complement need not be idle time.
    by_update = dict(copy_rect=0, other=0, unclassified=0)
    for frame in frames:
        rects = frame.get('rectangles')
        kind = 'unclassified'
        if rects:
            # A CopyRect update may also contain many new Tight strips.
            kind = 'copy_rect' if any(r['encoding'] == 1 for r in rects) else 'other'
        by_update[kind] += sum(max(0, min(b, frame['end']) - max(a, frame['start']))
                               for a, b in pauses)
    # Split long gaps at decoder boundaries, clipping both ends. An update
    # already in progress at the last visible change has no leading wait.
    long_gaps = []
    for a, b in pauses:
        if b - a < 200:
            continue
        spans = [(max(a, f['start']), min(b, f['end'])) for f in frames
                 if f['start'] < b and f['end'] > a and f['start'] < f['end']]
        row = dict(start_ms=round(a, 2), duration_ms=round(b-a, 2), updates=len(spans))
        if spans:
            row.update(before_ms=round(spans[0][0]-a, 2),
                       fragmented_ms=round(sum(y-x for x, y in spans), 2),
                       between_ms=round(sum(y[0]-x[1] for x, y in zip(spans, spans[1:])), 2),
                       after_ms=round(b-spans[-1][1], 2))
        long_gaps.append(row)
    overlap = sum(by_update.values())
    duration = sum(b - a for a, b in pauses)
    return dict(count=len(pauses), duration_ms=round(duration, 2), gaps_200ms=long_gaps,
                fragmented_by_update_ms={k: round(v, 2) for k, v in by_update.items()},
                fragmented_ms=round(overlap, 2), remaining_ms=round(duration - overlap, 2))


def wheel_levels(levels, observations):
    """Validate the exporter's sequence against each observed rapid HD downgrade."""
    if levels != [str(row['wire']) for row in observations]:
        raise AssertionError('viewer and exporter quality sequences differ')
    normalized = []
    for level, row in zip(levels, observations):
        if level == '0':
            if not (row['hd'] and row['fast'] and row['pressure'] and row['requested'] == 3):
                raise AssertionError('unexplained switch to quality 0')
            level = '3'
        normalized.append(level)
    return normalized


def track_line_setup(args):
    return args.verify_adaptive_wheel and args.line_wheel and args.matched_pane and not args.feed


def observe_line_setup(source):
    """Trace the actual HD pressure branch and every SetEncodings before Dock entry."""
    send = '    RFB.messages.clientEncodings(this._sock, ['
    slow = '        this.previewMotion(SLOW_SCROLL_QUALITY, 500);'
    # The original viewer only sends fast quality at level 1. It cannot
    # generate a pressure transition while loading. Never infer one.
    legacy = 'const fast = level === 1 && this.fastWheel;'
    pressure = 'this.hdPressure' in source
    if (source.count(send) != 1
            or (pressure and (source.count(slow) != 1 or legacy in source))
            or (not pressure and (source.count(legacy) != 1 or slow.strip() in source))):
        raise AssertionError('unrecognized line-wheel viewer hooks')
    # Keep the viewer and the original JPEG trace intact. The second trace
    # also records requests without a JPEG level, including lossless resets.
    source = 'window.lineProbe = {modes: [], slow: []};\n' + source
    source = source.replace(send, """
    window.lineProbe?.modes.push(this.scrollPreviewQuality
        ? available.at(-1) - encodings.pseudoEncodingQualityLevel0 : -1);
""" + send)
    if not pressure:
        return source
    return source.replace(slow, """
        window.lineProbe?.slow.push({at: window.lineProbe.modes.length, bytes, ms: elapsed});
""" + slow)


def exporter_modes(log):
    """Reconstruct each HD Tight negotiation, including omitted JPEG settings."""
    if log.count('Client Protocol Version ') != 1:
        return None
    modes = []
    for kind, level in re.findall(r'Using (compression|image quality) level ([0-9]+) ', log):
        if kind == 'compression' and level == '3':
            modes.append(-1)
        elif kind == 'image quality' and modes and modes[-1] == -1:
            modes[-1] = int(level)
        else:
            return None
    return modes


def line_gesture_levels(row, normalized):
    """Verify the setup trace before isolating the Dock and all wheel events."""
    setup = row.get('line_setup')
    if not isinstance(setup, dict):
        raise AssertionError('missing line-wheel setup boundary')
    boundary, preview = setup.get('count'), setup.get('preview')
    modes, slow = setup.get('modes'), setup.get('slow')
    exporter = row.get('line_modes')
    if (type(boundary) is not int or not 0 <= boundary < len(normalized)
            or type(preview) is not int or not isinstance(modes, list) or not modes
            or not isinstance(exporter, list) or not isinstance(slow, list)
            or any(type(q) is not int for q in modes + exporter)
            or exporter[:len(modes)] != modes
            or [str(q) for q in exporter if q != -1] != row['quality_levels']
            or [str(q) for q in modes if q != -1] != row['quality_levels'][:boundary]):
        raise AssertionError('invalid line-wheel setup boundary')
    for event in row['viewer_qualities'][:boundary]:
        if (event['hd'] is not True or event['fast'] is not False or event['requested'] != event['wire']
                or (event['wire'] == 3 and event['pressure'] is not True)):
            raise AssertionError('unexplained line-wheel setup quality')
    # Each switch to 3 must come from a distinct slow HD transfer. A
    # pressure flag alone can stay set for several seconds afterwards.
    starts = [i for i, q in enumerate(modes) if q == 3 and (not i or modes[i-1] != 3)]
    if len(slow) != len(starts):
        raise AssertionError('unmatched setup pressure events')
    for i, sample in zip(starts, slow):
        if not isinstance(sample, dict):
            raise AssertionError('missing setup pressure event')
        size, ms = sample.get('bytes'), sample.get('ms')
        if not (type(sample.get('at')) is int and sample['at'] == i
                and type(size) is int and size >= 96 * 1024
                and type(ms) in (float, int) and math.isfinite(ms) and ms >= 180
                and size * 8 < ms * 7000):
            raise AssertionError('invalid setup pressure event')
    # Allow one initial preview at 6, with at most one independent slow
    # lossless transfer before and after it. Each must return to lossless.
    shape = ''.join('L' if q == -1 else str(q) for q, _ in groupby(modes))
    if preview == 0 and shape in ('L', 'L3L', 'L6L', 'L3L6L', 'L6L3L', 'L3L6L3L'):
        return normalized[boundary:]
    # Only a still-active 6 can span the cut. A reset followed by a new
    # Dock entry must supply its own 6 even if the last JPEG level was 6.
    if preview == 6 and shape == 'L6':
        carry = ['6'] if exporter[len(modes)] != -1 else []
        return carry + normalized[boundary:]
    raise AssertionError(f'unsettled line-wheel setup {shape}, preview {preview}')


def verify_quality_levels(args, row):
    """Check preparation and the complete Dock-to-wheel sequence separately."""
    levels = row['quality_levels']
    if args.verify_adaptive_wheel:
        trace = row['viewer_qualities']
        normalized = wheel_levels(levels, trace)
        if args.pixel_notch:
            # This fixture sends an explicit cold wheel on the header.
            boundary = row['pre_gesture_levels']
            assert normalized[:boundary] and set(normalized[:boundary]) <= {'6', '3'}, normalized
            levels = normalized[boundary:]
        elif track_line_setup(args):
            levels = line_gesture_levels(row, normalized)
        else:
            levels = normalized
    # Renegotiation can repeat a quality. A narrow Dock sweep must
    # restore 6 on exit before the page negotiates its scroll quality.
    expected = ['6', '4', '6'] if '4' in levels else ['6']
    expected.append(str(args.check_refinement))
    if args.resume_wheel and args.check_refinement == 0:
        expected.extend(['1', '0'])
    actual = [level for level, _ in groupby(levels)]
    if actual != expected:
        raise AssertionError(f'gesture quality levels {actual}, expected {expected}')


def active_scroll_metrics(timeline):
    """Measure intervals between visible changes while input is active."""
    start, release = timeline['inputs'][0], timeline['inputs'][-1]
    active = [t for t in timeline['changes'] if start <= t <= release]
    intervals = sorted(b - a for a, b in zip(active, active[1:]))
    result = dict(changes=len(active), active_ms=release-start, active_gaps_ms=intervals,
                  p95_ms=round(intervals[(95 * len(intervals) - 1) // 100]) if intervals else None,
                  longest_ms=round(intervals[-1]) if intervals else None,
                  pauses_over_100_ms=sum(gap > 100 for gap in intervals))
    # A final pause can have no second paint. Keep this partial interval
    # separate from the distribution of complete inter-paint intervals.
    if active and ('last_dispatch_ms' in timeline or 'last_visible_ms' in timeline):
        end = timeline['last_dispatch_ms']
        visible = timeline['last_visible_ms']
        assert release <= end and active[-1] <= visible
        assert visible <= release or active[-1] == release
        result['release_clock'] = dict(input_tick_ms=release, visible_tick_ms=active[-1],
                                       last_dispatch_ms=end, last_visible_ms=visible, tail_ms=max(0, end-visible))
    return result


def wheel_timing(timeline, *, steps=480):
    """Check actual dispatch, including the transition between opposite legs."""
    inputs = timeline['inputs']
    # Use the requested length. A truncated Sway trial is never an X11 trial.
    assert steps == 480 or (steps == 120 and timeline.get('scroll_clock') == 'paced')
    assert len(inputs) == steps and all(math.isfinite(t) for t in inputs)
    gaps = sorted(b - a for a, b in zip(inputs, inputs[1:]))
    tail = timeline['ticks'][-1] - inputs[-1]
    assert math.isfinite(tail) and tail >= 640, tail
    result = dict(target_ms=40, intervals=len(gaps), min_ms=gaps[0],
                  p95_ms=gaps[(95 * len(gaps) - 1) // 100], max_ms=gaps[-1],
                  active_ms=inputs[-1] - inputs[0], sample_after_release_ms=tail)
    if timeline.get('scroll_clock') == 'paced':
        turns = [inputs[i] - inputs[i-1] for i in range(20, len(inputs), 20)]
        late = sorted(t - inputs[0] - i * 40 for i, t in enumerate(inputs))
        assert gaps[0] >= 32 and min(turns) >= 40 and late[0] >= 0, (gaps[0], min(turns), late[0])
        if steps == 120:
            result['dispatch_ms'] = inputs
        result.update(reversals=len(turns), reversal_min_ms=min(turns), early_inputs=sum(v < 0 for v in late),
                      lateness_p95_ms=late[(95 * len(late) - 1) // 100], lateness_max_ms=late[-1])
    else:
        assert gaps[0] >= 40, gaps[0]
    return result


def grid_position_ms(samples):
    """Estimate return to the starting row separately from later refinement."""
    settled = None
    for sample in reversed(samples):
        original, *shifted = sample['errors']
        # Require a close match and a clear margin over the other three
        # candidate rows. Do not count a transient crossing or ambiguous tail.
        if not (original <= 2.5 and min(shifted) - original >= 1):
            break
        settled = sample['ms']
    return settled


def summarize_timeline(timeline):
    # Each source reports its own intervals. Socket writes may split one
    # encoded update or carry several, so they are not presentation times.
    summary = {}
    for source in ('inputs', 'scroll', 'exports', 'ticks', 'changes'):
        if source not in timeline:
            continue
        times = timeline[source]
        gaps = sorted(b - a for a, b in zip(times, times[1:]))
        assert gaps and gaps[0] >= 0, (source, times)
        summary[source] = dict(count=len(times), start_ms=round(times[0], 2),
                               end_ms=round(times[-1], 2), p95_ms=round(gaps[(95 * len(gaps) - 1) // 100], 2),
                               max_ms=round(gaps[-1], 2))
    changes = timeline['changes']
    # Count time spent looking at unchanged pixels beyond 100 ms, including
    # the first response and any unfinished interval at the last input.
    start, end = timeline['inputs'][0], timeline['inputs'][-1]
    edges = [start, *(t for t in changes if start < t < end), end]
    stale = sum(max(0, b - a - 100) for a, b in zip(edges, edges[1:]))
    summary['unchanged_beyond_100ms'] = dict(ms=round(stale, 2),
        percent=round(100 * stale / (end - start), 2) if end > start else None)
    long_gaps = [(a, b) for a, b in zip(changes, changes[1:]) if b - a >= 50]
    summary['gaps_at_least_50ms'] = len(long_gaps)
    summary['gaps_with_writes'] = sum(any(a < t <= b for t, _ in timeline['writes'])
                                      for a, b in long_gaps)
    # Include gaps that start during the first second even if they end
    # later. Keep the initial response separate from ongoing motion.
    onset = [(a, b) for a, b in zip(changes, changes[1:]) if a < 1000]
    def pause(start, end):
        writes = [(t, size) for t, size in timeline['writes'] if start < t <= end]
        edges = [start, *(t for t, _ in writes), end]
        # No sample can observe a new canvas while the viewer callback
        # itself is stalled. Report the gap without attributing its cause.
        ticks = [t for t in timeline.get('ticks', []) if start <= t <= end]
        longest_tick = max((b-a for a, b in zip(ticks, ticks[1:])), default=None)
        # Count concurrent activity only. The delayed link means these
        # exports need not be the frames presented at the interval end.
        counts = {key: sum(start < t <= end for t in timeline[key])
                  for key in ('scroll', 'exports') if key in timeline}
        return dict(start_ms=round(start, 2), duration_ms=round(end - start, 2),
                    activity=counts,
                    max_tick_ms=round(longest_tick, 2) if longest_tick is not None else None,
                    bytes=sum(size for _, size in writes),
                    max_without_write_ms=round(max(b-a for a, b in zip(edges, edges[1:])), 2))

    if onset:
        summary['early_pause'] = pause(*max(onset, key=lambda pair: pair[1] - pair[0]))
    spans, continuous = continuous_motion(timeline)
    durations = sorted(b - a for a, b in continuous)
    # Include clipped gaps here so a burst with no visible updates cannot
    # look smooth merely because it contains no complete intervals.
    excess = 0
    for lo, hi in spans:
        edges = [lo, *(t for t in changes if lo < t < hi), hi]
        excess += sum(max(0, b - a - 100) for a, b in zip(edges, edges[1:]))
    summary['continuous_motion'] = dict(
        intervals=len(durations), input_ms=round(sum(hi-lo for lo, hi in spans), 2),
        p95_ms=round(durations[(95 * len(durations) - 1) // 100], 2) if durations else None,
        unchanged_beyond_100ms=round(excess, 2))
    active = [(a, b) for a, b in continuous if int(b - a + .5) > 100]
    stalls = [pause(a, b) for a, b in active]
    summary['active_pauses'] = dict(count=len(stalls), intervals=stalls,
                                    longest=max(stalls, key=lambda row: row['duration_ms'], default=None),
                                    bytes=sum(row['bytes'] for row in stalls),
                                    duration_ms=round(sum(row['duration_ms'] for row in stalls), 2))
    if timeline.get('viewer'):
        # Compare unchanged canvas samples inside pauses. Render work and
        # a fragmented update can overlap, so report the joint state too.
        samples = [sample for t, sample in zip(timeline['ticks'], timeline['viewer'])
                   if any(a < t < b for a, b in active)]
        summary['viewer_during_pauses'] = dict(samples=len(samples),
            fragment=sum(s['fragment'] for s in samples),
            pending=sum(s['pending'] for s in samples),
            both=sum(s['pending'] and s['fragment'] for s in samples))
    return summary


def pointer_events(log, start_byte, *, check_wheel=False, suffix='', feed=False, steps=120):
    with log.open('rb') as wire:
        wire.seek(start_byte)
        events = [line for line in wire if b'wl_pointer' in line]
    if check_wheel:
        values = [int(match[1]) for line in events
                  if (match := re.search(rb'\.axis_value120\(0, (-?\d+)\)', line))]
        (log.parent/f'wheel-wayland{suffix}.json').write_text(json.dumps(values) + '\n')
        # Each back-and-forth contains exactly 20 notches per direction.
        assert feed or steps % 40 == 0, steps
        assert values == ([120]*steps if feed else ([120]*20 + [-120]*20)*(steps // 40)), values
    return {key: sum(b'.' + key.encode() + b'(' in line for line in events)
            for key in ('motion', 'axis')}


class ImageTraceDecoder:
    """Rebuild the negotiated image-cache stream before looking for JPEG markers."""
    def __init__(self, version=1, *, pixel=0):
        self.pixel = pixel if version == 3 and pixel in (1, 2) else 0
        self.last_pixel = None
        self.minimum = 128 if version >= 2 else 256
        self.packed = version == 3
        self.slots = {}
        self.cursor = 0
        self.webp_references = self.webp_reused_bytes = 0

    def decode(self, payload):
        if self.pixel and payload[0] == 0x40:
            assert len(payload) == 6
            update = bytes.fromhex('00000001 00000000 00010001 000000') + payload[1:]
            if self.pixel == 2:
                self.last_pixel = update
            return update
        if self.pixel == 2 and payload[0] == 0x41:
            assert len(payload) == 1 and self.last_pixel is not None
            return self.last_pixel
        if self.packed and payload[0] == 0x80:
            decoder = zlib.decompressobj()
            payload = decoder.decompress(payload[1:], 16514)
            assert decoder.eof and not decoder.unused_data and len(payload) <= 16513
        count = payload[0]
        pos = 1 + 4 * count
        assert count <= 32 and pos <= len(payload)
        output = bytearray()
        for i in range(1, pos, 4):
            prefix = int.from_bytes(payload[i:i+2], 'big')
            code = int.from_bytes(payload[i+2:i+4], 'big')
            output.extend(payload[pos:pos+prefix])
            pos += prefix
            if code & 0x8000:
                block = self.slots[code & 0x7fff]
                if block.startswith(b'RIFF') and block[8:16] == b'WEBPVP8L':
                    self.webp_references += 1
                    self.webp_reused_bytes += len(block)
            else:
                assert code >= self.minimum and pos + code <= len(payload)
                block = payload[pos:pos+code]
                pos += code
                self.slots[self.cursor] = block
                self.cursor = (self.cursor + 1) % 512
            output.extend(block)
        assert pos <= len(payload)
        output.extend(payload[pos:])
        assert len(output) <= 16384
        return bytes(output)


def repeated_images(messages):
    """Estimate exact reuse on the isolated fixture, without retaining desktop bytes."""
    stream = b''.join(messages)
    images = re.findall(rb'\xff\xd8\xff.*?\xff\xd9', stream, re.S)
    seen = set()
    repeated = 0
    for image in images:
        if image in seen:
            repeated += len(image)
        seen.add(image)
    return dict(payload=len(stream), candidates=len(images), unique=len(seen),
                image_bytes=sum(map(len, images)), repeated_bytes=repeated)


def replay_image_cache(messages, cache_type):
    """Compare lossless payload sizes offline, excluding WebSocket framing."""
    v1, v2, v3 = cache_type(1), cache_type(2), cache_type(3)
    original = cached = compressed = packed = 0
    for message in messages:
        original += len(v1.encode(message))
        packed += len(v3.encode(message))
        packet = v2.encode(message)
        cached += len(packet)
        compressed += min(len(packet), len(zlib.compress(packet, 1)))

    # Counterfactual: deliver each JPEG as a separate message, ignoring
    # waiting time. Keep the 16 KiB limit even on very large images.
    aligned = cache_type(2)
    stream = b''.join(messages)
    total = offset = 0
    def cost(start, end):
        return sum(len(aligned.encode(stream[i:min(end, i+16384)]))
                   for i in range(start, end, 16384))
    for match in re.finditer(rb'\xff\xd8\xff.*?\xff\xd9', stream, re.S):
        total += cost(offset, match.start()) + cost(match.start(), match.end())
        offset = match.end()
    total += cost(offset, len(stream))
    return dict(cold_v1=original, cold_v2=cached, cold_v2_zlib=compressed,
                cold_v2_aligned=total, cold_v3=packed)


def measure(page, proxy, url, password, screenshot, chrome, tab, sidebar, grid, control, pointer_log=None, cards=False, scale=1, from_dock=False, trace_images=False, feed=False, line_wheel=False, resume_wheel=False, stall_wheel=False, delay_tail=False, steps=120, check_cards=False,
            minute_rollover=False, floating_bar=False, matched_pane=False, kasm=False, pixel_notch=False, novnc_quality=None, scroll_clock='raf',
            record_line_setup=False):
    from network_fault import viewer_url

    stock = password is not None
    messages = []
    recording = False
    pulls = []
    if feed and control and trace_images:
        # CDP timestamps the actual browser send even when Python is busy.
        # Only retain timing for standalone incremental framebuffer pulls.
        cdp = page.context.new_cdp_session(page)
        clocks = {}

        def handshake(event):
            clocks[event['requestId']] = event['wallTime'] - event['timestamp']

        def sent(event):
            frame = event['response']
            offset = clocks.get(event['requestId'])
            if offset is None or frame['opcode'] != 2 or len(frame['payloadData']) != 16:
                return
            data = base64.b64decode(frame['payloadData'])
            if len(data) == 10 and data[:2] == bytes((3, 1)):
                pulls.append((event['timestamp'] + offset) * 1000)

        cdp.on('Network.webSocketWillSendHandshakeRequest', handshake)
        cdp.on('Network.webSocketFrameSent', sent)
        cdp.send('Network.enable')
    if trace_images:
        from remote_measurement import compact_echo, health_reply
        wire_bytes = text_bytes = health_bytes = packed_packets = webp_references = webp_reused_bytes = 0

        def attach(socket):
            # Populate the dictionary during warm-up too. Reconnects start empty.
            parts = urlsplit(socket.url)
            if parts.path != '/websocket':
                return
            compact = compact_echo(socket.url)
            query = parts.query
            cached = parse_qs(query).get('images')
            options = parse_qs(query, keep_blank_values=True)
            pixel = options.get('pixel')
            pixel_mode = int(pixel[0]) if options.get('images') == ['3'] and pixel in (['1'], ['2']) else 0
            decoder = (ImageTraceDecoder(int(cached[0]), pixel=pixel_mode)
                       if cached in (['1'], ['2'], ['3']) else None)

            def capture(payload):
                nonlocal wire_bytes, text_bytes, health_bytes, packed_packets, webp_references, webp_reused_bytes
                # Count the original downlink once even when it is a control message.
                if recording:
                    if isinstance(payload, bytes):
                        wire_bytes += len(payload)
                    else:
                        text_bytes += len(payload.encode('utf-8'))
                if health_reply(payload, compact) is not None:
                    if recording:
                        health_bytes += len(payload)  # Both health formats are ASCII.
                    return
                if isinstance(payload, bytes):
                    if decoder:
                        refs, reused = decoder.webp_references, decoder.webp_reused_bytes
                    decoded = decoder.decode(payload) if decoder else payload
                    if recording:
                        if decoder and decoder.packed and payload[0] == 0x80:
                            packed_packets += 1
                        if decoder:
                            webp_references += decoder.webp_references - refs
                            webp_reused_bytes += decoder.webp_reused_bytes - reused
                        messages.append(decoded)

            socket.on('framereceived', capture)

        page.on('websocket', attach)
    if kasm:
        # Scale client coordinates as well as the image on a 2× guest.
        page.goto(proxy.url('') + '?resize=scale&enable_hidpi=true&video_quality=1')
        page.wait_for_function("document.querySelector('#noVNC_setting_video_quality')?.value === '1'")
    elif stock:
        page.goto(proxy.url('') + 'core/')
        page.evaluate("""async ([password, scale, quality]) => {
            const RFB = (await import('/core/rfb.js')).default;
            const viewer = document.createElement('div');
            viewer.style.cssText = 'width:1120px;height:704px';
            document.body.replaceChildren(viewer);
            window.client = new RFB(viewer, 'ws://' + location.host + '/websockify',
                                    {credentials:{password}});
            if (quality !== null) window.client.qualityLevel = quality;
            if (scale > 1) window.client.scaleViewport = true;
        }""", [password, scale, novnc_quality])
    else:
        if control:
            # Read only the isolated viewer's state. Never expose the client
            # or modify its decoder or render queue in the shipped viewer.
            source = (ROOT/'remote/viewer.js').read_text() + """
                window.sampleFrame = () => ({
                    wheelPaintDelay: rfb?.fastWheel && rfb.wheelPaintAt > rfb.lastWheelAt
                        ? rfb.wheelPaintAt - rfb.lastWheelAt : null,
                    fragment: !!rfb?.frameStart,
                    pulled: !!rfb?.frameStart?.pulled,
                    frameBytes: rfb?.frameStart ? rfb.health.receivedBytes - rfb.frameStart.bytes : null,
                    losslessBitsPerMs: Math.round(rfb?.losslessBitsPerMs),
                    previewQuality: rfb?.scrollPreviewQuality,
                    tailPending: !!rfb?.wheelTailTimer && rfb.wheelTailTimer === rfb.scrollEnd,
                    wheelFrameAge: rfb?.fastWheel ? rfb.lastWheelAt - rfb.lastWheelFrameStart : null,
                    reuseActive: performance.now() < rfb?.imageReuse?.until,
                    lastFragmentMs: rfb?.lastFragmentMs,
                    handshakeMs: rfb?.initRoundTripMs,
                    pending: !!rfb?._display.pending(),
                    bytes: rfb?.health?.receivedBytes ?? null
                });
            """
            if trace_images:
                quality = 'available.push(encodings.pseudoEncodingQualityLevel0 + (fast ? 0 : sweep ? 4 : level));'
                assert source.count(quality) == 1
                if record_line_setup:
                    # Inspect the actual viewer before the observer references hdPressure.
                    source = observe_line_setup(source)
                source = source.replace(quality, quality + """
                    (window.wireQualities ??= []).push({
                        wire: available.at(-1) - encodings.pseudoEncodingQualityLevel0,
                        requested: level, hd: hd.checked, fast: !!this.fastWheel,
                        pressure: performance.now() < this.hdPressure?.until
                    });
                """)
                # Observe completed rectangles in Luma's handler, without
                # consuming socket bytes or altering the upstream decoder.
                # Time both the visible-canvas fast path and the decoder fallback.
                start_hook = '  _handleDataRect() {'
                end_hook = 'const complete = strip || super._handleDataRect();'
                assert source.count(start_hook) == source.count(end_hook) == 1
                start = source.index(start_hook) + len(start_hook)
                hook = source[start:source.index(end_hook, start) + len(end_hook)]
                source = source.replace(hook, """
                    const traceCopy = window.copyTrace && this._FBU.encoding === encodings.encodingCopyRect;
                    const queued = traceCopy && this._display.pending();
                    const callAt = traceCopy && performance.now();
                """ + hook + """
                    if (complete && window.feedFrames && this.frameStart) {
                        const {x, y, width, height, encoding} = this._FBU;
                        (this.frameStart.rectangles ??= []).push({
                            x, y, width, height, encoding, end: performance.now() - window.feedStart,
                            pending: this._display.pending()
                        });
                    }
                    if (complete && traceCopy) {
                        const {x, y, width, height} = this._FBU;
                        window.copyTrace.push({rect:[x, y, width, height], queued, strip,
                            at:callAt, duration:performance.now()-callAt});
                    }
                """)
            if grid or check_cards:
                source += """
                window.checkPanePixels = async (canvas, x, y, w, h, trackTail=false) => {
                    const read = () => new Uint32Array(canvas.getContext('2d').getImageData(x,y,w,h).data.buffer);
                    // Keep the original deadline pixels even when a slow link
                    // is still delivering the natural lossless repaint.
                    const before = read(), deadline = performance.now();
                    let waited = false;
                    while (rfb.frameStart || rfb.scrollPreviewQuality || rfb._display.pending()) {
                        waited = true;
                        if (!trackTail || performance.now()-deadline > 8000)
                            throw Error('pane still moving');
                        await new Promise(requestAnimationFrame);
                    }
                    const start = performance.now();
                    const settled = trackTail ? read() : before;
                    rfb.fullFrameReady = false;
                    rfb.unpaintedFrame = [[x,y,x+w,y+h]];
                    clearTimeout(rfb.restoreTextTimer);
                    rfb.restoreTextTimer = setTimeout(() => {}, 15000);
                    rfb._sendEncodings();
                    if (rfb.standardJPEG) throw Error('expected lossless pane reference');
                    RFB.messages.fbUpdateRequest(rfb._sock, false, x,y,w,h);
                    while (!rfb.fullFrameReady || rfb._display.pending()) {
                        if (performance.now()-start > 12000) throw Error('pane repaint timed out');
                        await new Promise(requestAnimationFrame);
                    }
                    clearTimeout(rfb.restoreTextTimer);
                    rfb.restoreTextTimer = null;
                    rfb._sendEncodings();
                    const reference = read();
                    const diff = pixels => reference.reduce((n,v,i) => n + (v !== pixels[i]), 0);
                    if (!trackTail) return diff(before);
                    return {grid_repaint_diff: diff(before), grid_settled_diff: diff(settled),
                            grid_extra_wait_ms: waited ? Math.ceil(start-deadline) : 0};
                };
                """
            if feed or trace_images:
                trigger = "frame.pulled = this.requestInputFrame();"
                assert source.count(trigger) == 1
                source = source.replace(trigger, """{
                    frame.pulled = this.requestInputFrame();
                    if (frame.pulled) frame.pullBytes = bytes;
                }""")
                hook = 'const bytes = this.health.receivedBytes - this.frameStart.bytes;'
                assert source.count(hook) == 1
                source = source.replace(hook, hook + """
                    if (window.feedFrames) window.feedFrames.push({
                        start: this.frameStart.time - window.feedStart, end: now - window.feedStart,
                        rectangles: this.frameStart.rectangles,
                        bytes, pullBytes: this.frameStart.pullBytes, qualityAtDecode: this.scrollPreviewQuality, deferred: !!this.frameStart.deferPull
                    });
                """)
                source += """
                window.feedState = () => ({
                    quality: rfb.scrollPreviewQuality, pending: rfb._display.pending(),
                    frameAgeMs: rfb.frameStart ? Math.round(performance.now()-rfb.frameStart.time) : null,
                    frameBytes: rfb.frameStart ? rfb.health.receivedBytes-rfb.frameStart.bytes : 0,
                    bytes: rfb.health.receivedBytes, ms: performance.now()
                });
                window.repaintFeed = (x,y,w,h) => {
                    if (rfb.scrollPreviewQuality || rfb.frameStart || rfb._display.pending())
                        throw Error('feed did not settle: ' + JSON.stringify(window.feedState()));
                    rfb.fullFrameReady = false;
                    rfb.unpaintedFrame = [[x,y,x+w,y+h]];
                    RFB.messages.fbUpdateRequest(rfb._sock, false, x,y,w,h);
                };
                window.feedReady = () => rfb.fullFrameReady && !rfb._display.pending();
                """
            page.route('**/viewer.js*', lambda route: route.fulfill(content_type='application/javascript', body=source))
        page.goto(viewer_url(proxy.url(url), 'hd' if scale == 2 else 'low-bandwidth'))
        page.locator('body[data-state=connected]').wait_for(timeout=25000)
        # Keep the guest viewport identical to TigerVNC across toolbar changes.
        chrome_height = page.locator('#desktop').evaluate('el => innerHeight - el.clientHeight')
        page.set_viewport_size(dict(width=1120, height=704 + chrome_height))
    canvas = page.locator('canvas:visible' if stock else '#desktop canvas').first
    canvas.wait_for()
    page.wait_for_function("""([c, scale]) => c.width === 1120*scale && c.height === 704*scale
        && c.getBoundingClientRect().width === 1120""", arg=[canvas.element_handle(), scale], timeout=30000)
    page.wait_for_timeout(2500)
    if tab or (chrome and not stock):
        # Focus the inert test document below Chrome's update bubble.
        # Its close button can move with the window size and theme.
        box = canvas.bounding_box()
        page.mouse.click(box['x'] + 450, box['y'] + 380)
        page.wait_for_timeout(800)
        if matched_pane:
            page.keyboard.press('Escape')
            page.wait_for_timeout(600)
    if (feed or grid or matched_pane) and stock:
        # A constrained link can still be delivering the initial desktop
        # when the first scroll starts. Require an idle baseline before sampling the rail.
        socket = proxy.latest()
        for _ in range(40):
            received = socket['sent_down']
            page.wait_for_timeout(250)
            if not socket['queued_down'] and socket['sent_down'] == received:
                break
        else:
            raise AssertionError('initial VNC frame did not settle')
    canvas.screenshot(path=screenshot)
    locate = """(c, [scale, matched]) => {
        const g = c.getContext('2d');
        if (c.width !== 1120*scale || c.height !== 704*scale) throw Error('unexpected resolution');
        const data = g.getImageData(0,0,c.width,c.height).data;
        for (let y=0;y<704-360;y+=4) {
            for (let x=0;x<1120-620;x+=4) {
                // The Chrome update bubble can cover the right third of the page.
                if (matched && (x+1024 > 1120 || y+464 > 704)) continue;
                if ((matched ? [0,300,600,800,960,1000] : [0,300,600]).every(dx => {
                    const i = (y*c.width+x+dx)*scale*4;
                    return data[i]<40 && data[i+1]<80 && data[i+2]>220;
                })) return [x+120,y+180];
            }
        }
        return null;
    }"""
    point = canvas.evaluate(locate, [scale, matched_pane])
    if not point and chrome:
        # The update bubble can appear after the first focus click, or
        # its dismissal may still be in flight on a constrained HD link.
        screenshot.rename(screenshot.with_suffix('.obscured.png'))
        page.keyboard.press('Escape')
        for _ in range(16):
            page.wait_for_timeout(250)
            if canvas.evaluate(locate, [scale, matched_pane]):
                page.wait_for_timeout(500)
                point = canvas.evaluate(locate, [scale, matched_pane])
                if point:
                    break
        canvas.screenshot(path=screenshot)
    assert point, 'list not visible'
    if grid:
        initial_grid = grid_ink(canvas, point)
        require_grid_ink(initial_grid)
    point[0] += sidebar
    if cards:
        def card_ink():
            counts = canvas.evaluate("""(c,[x,y]) => {
                const ctx = c.getContext('2d');
                const count = (left, width, test) => {
                    const scale = c.width / 1120;
                    const data = ctx.getImageData(left*scale,(y-110)*scale,width*scale,260*scale).data;
                    let ink = 0;
                    for (let i=0; i<data.length; i+=4)
                        if (test(data[i],data[i+1],data[i+2])) ink++;
                    return ink;
                };
                return {thumbnail:count(x-98,110,(r,g,b)=>b-r>40),
                        text:count(x+50,190,(r,g,b)=>Math.max(r,g,b)<135)};
            }""", point)
            assert counts['thumbnail'] > 2000 and counts['text'] > 500, counts
            return counts
        initial_cards = card_ink()
    if pixel_notch:
        from peer_input import first_wheel
        cold = first_wheel(canvas, point, screenshot.with_suffix('.first-wheel'))
        cold_levels = page.evaluate('window.wireQualities?.length ?? 0')
    box = canvas.bounding_box()
    page.mouse.move(box['x'] + point[0], box['y'] + point[1])
    page.wait_for_timeout(300)
    if matched_pane:
        from peer_input import CARD_MOTION, CARD_PANE_SETUP
        canvas.evaluate(CARD_MOTION)
        # Settle the previous paint before moving through the Dock. Keep
        # the real transition from the Dock to the first wheel uninterrupted.
        pane_setup = canvas.evaluate(CARD_PANE_SETUP, [*point, record_line_setup])
    if minute_rollover and control:
        # Start the real wheel gesture about two seconds before the panel
        # clock changes. Never alter the host clock or the desktop timer.
        page.wait_for_timeout(round((57.8 - time.time() % 60) % 60 * 1000))
    if control:
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
    ws = proxy.latest()
    if chrome:
        ws['packet_times'] = []
    ws['delivery_trace'] = []
    if pointer_log:
        start_byte = pointer_log.stat().st_size
    if from_dock:
        for x in (480, 508, 536):
            page.mouse.move(box['x'] + x, box['y'] + 668)
            page.wait_for_timeout(28)
        page.mouse.move(box['x'] + point[0], box['y'] + point[1])
        if pixel_notch:
            # A coalesced move and button can target the surface under the
            # old pointer. Give every endpoint the same short lead-in.
            page.wait_for_timeout(50)
    if control and trace_images:
        page.evaluate('() => { window.copyTrace = []; }')
    start = ws['sent_down']
    tail_blocks = []
    if delay_tail:
        def hold_uplink():
            blocked = proxy.latest()['blocked']
            blocked.add('up')
            tail_blocks.append(time.time_ns() // 1_000_000)
            Timer(.55, blocked.discard, args=('up',)).start()
        page.expose_function('delayTail', hold_uplink)
    recording = True
    result, trace = record_scroll(canvas, control, """(c,[x,y,sidebar,fromDock,feed,lineWheel,resumeWheel,steps,grid,stallWheel,cards,pixelNotch,timerWheel]) => new Promise((resolve, reject) => {
        const rect = c.getBoundingClientRect(), ctx = c.getContext('2d');
        const scale = c.width / 1120;
        const pixelsAt = (left, width, height) =>
            ctx.getImageData(left*scale,(y-110)*scale,width*scale,height*scale).data;
        const snapshot = () => pixelsAt(x-sidebar-80,520,260);
        const initial = snapshot();
        const rail = () => pixelsAt(x-sidebar-110,sidebar-20,260);
        const fixed = sidebar ? rail() : null;
        let railChanges = 0;
        const ticks = [], changes = [], inputs = [], gaps = [], epoch = Date.now(), start = performance.now();
        let next = 0, previous, last = 0;
        // The grid ends at its starting offset. Compare the visible band
        // with four rows of the initial image to distinguish a late move
        // from a quality-only repaint. Keep all errors, including ties.
        // Compare horizontal bands of the thumbnail column with the
        // starting layout. Keep the raw error too: a lossless repaint
        // can change colors without moving any card boundaries.
        const cardTail = [];
        function cardBands() {
            const width = 80 * scale;
            const pixels = pixelsAt(x-80,80,260);
            const bands = [];
            for (let i=0; i<pixels.length; i+=4*width) {
                let sum = 0;
                for (let j=i; j<i+4*width; j+=4) sum += pixels[j];
                bands.push(Math.round(sum/width));
            }
            return bands;
        }
        const baseline = cards && !feed ? cardBands() : null;
        let lastBands;
        const gridTail = [];
        const reference = grid ? pixelsAt(x-110,240,212) : null;
        const movement = window.trackCardMotion?.(scale);
        const content = [];
        let moved = false;
        function sampleHash(t) {
            const pixels = pixelsAt(x-110,240,68);
            let hash = 0;
            for (let i=0;i<pixels.length;i+=4) hash=(31*hash+pixels[i])|0;
            if (movement && hash !== previous) {
                const peak = movement(pixels);
                content.push([t, peak]);
                moved = peak > 32;
            }
            if (baseline && next === steps) {
                const bands = cardBands();
                const edges = [];
                let error = 0;
                for (let i=0; i<bands.length; ++i) {
                    error += Math.abs(bands[i]-baseline[i]);
                    if (i && (bands[i]<220) !== (bands[i-1]<220)) edges.push(i);
                }
                if (!lastBands || bands.some((value,i) => value !== lastBands[i])) {
                    cardTail.push({ms:Math.round(t-inputs.at(-1)), edges,
                                   error:Math.round(100*error/bands.length)/100});
                    lastBands = bands;
                }
            }
            if (grid && next === steps && (!gridTail.length || hash !== previous)) {
                const errors = [0,48,96,144].map(offset => {
                    let total = 0;
                    const shift = 4 * 240 * scale * offset * scale;
                    for (let i=0; i<pixels.length; i+=4) {
                        for (let j=i; j<i+3; j++)
                            total += Math.abs(pixels[j]-reference[j+shift]);
                    }
                    return Math.round(total * 400 / (3*pixels.length)) / 100;
                });
                gridTail.push({ms:Math.round(t-inputs.at(-1)), errors});
            }
            return hash;
        }
        if (window.feedState) {
            window.feedStart = start;
            window.feedFrames = [];
        }
        const viewer = [], sampleCosts = [];
        const shortPaced = timerWheel === 'paced' && steps === 120;
        let last_dispatch_ms, last_visible_ms;
        function dispatch(t) {
            if (next === steps - 5) window.delayTail?.();
            const event = new WheelEvent('wheel', {bubbles:true, clientX:rect.left+x,
                clientY:rect.top+y, deltaMode:lineWheel ? WheelEvent.DOM_DELTA_LINE : WheelEvent.DOM_DELTA_PIXEL,
                deltaY:(feed || next%40<20 ? 1 : -1) * (lineWheel ? 3 : pixelNotch ? 50 : 60)});
            // On the short fixed schedule record dispatch after event creation.
            // Keep the existing frame and 480-event protocols unchanged.
            if (shortPaced) t = performance.now() - start;
            if (next === steps - 1) last_dispatch_ms = shortPaced ? t : performance.now() - start;
            c.dispatchEvent(event);
            inputs.push(t);
            next++;
        }

        // The relative timer shifts the rest of the gesture after a delay.
        // The paced timer uses the same 25 Hz time grid for both endpoints.
        // Recover at most 8 ms per step, never on an actual change of direction.
        let wheelTimer, stopped = false, due = 0;
        function nextDue(t, following) {
            return Math.max((inputs[0] ?? t) + following * 40, t + (following % 20 === 0 ? 40 : 32));
        }
        function timerStep() {
            if (stopped) return;
            const t = performance.now() - start;
            if (timerWheel === 'paced') {
                const ready = t >= due;
                const following = ready ? next + 1 : next;
                if (ready) due = nextDue(t, following);
                if (following < steps) {
                    // Schedule the next input before the synchronous wheel handler.
                    // Treat it as input work on both viewers, independently of painting.
                    window.scheduler.postTask(timerStep, {priority:'user-blocking',
                        delay:Math.ceil(due - t)}).catch(reject);
                }
                if (ready) {
                    dispatch(t);
                    // A late construction may move the deadline past the
                    // already scheduled task. Its ready check will re-arm it.
                    if (shortPaced) due = nextDue(inputs.at(-1), following);
                }
                return;
            }
            if (!next || t - inputs.at(-1) >= 40) dispatch(t);
            if (next < steps) {
                const remaining = 40 - (performance.now() - start - inputs.at(-1));
                wheelTimer = setTimeout(timerStep, Math.max(0, Math.ceil(remaining)));
            }
        }
        if (timerWheel === 'paced' && !window.scheduler?.postTask)
            throw new Error('paced wheel input requires scheduler.postTask in both viewers');
        const watchdog = setTimeout(() => {
            stopped = true;
            clearTimeout(wheelTimer);
            reject(new Error('timed out waiting for wheel dispatch and canvas samples'));
        }, steps * 40 + 10000);
        if (timerWheel) timerStep();
        let paintBeforeStall;
        function tick() {
            if (stopped) return;
            // Reproduce one busy viewer callback after a normal paint.
            // Leave the scheduled mid-feed pause responsive.
            if (stallWheel && next === 30) {
                stallWheel = false;
                paintBeforeStall = window.sampleFrame?.().wheelPaintDelay;
                const until = performance.now() + 130;
                while (performance.now() < until) {}
            }
            const t = performance.now() - start;
            if (window.sampleFrame) viewer.push(window.sampleFrame());
            ticks.push(t);
            // Pause longer than the gesture timeout but shorter than refinement.
            // When the viewer falls behind, the absolute schedule alone can
            // consume the entire break. Anchor it to the last actual wheel
            // event too, shifting the rest of the feed by the same amount.
            const pause = resumeWheel && next >= 60
                ? Math.max(160, inputs[59] + 160 - 60*40) : 0;
            if (!timerWheel && next < steps && t >= next*40 + pause) dispatch(t);
            const readStart = performance.now();
            const hash = sampleHash(t);
            sampleCosts.push(performance.now() - readStart);
            if (previous !== undefined && hash !== previous && (!movement || moved)) {
                if (fixed) {
                    const current = rail();
                    for (let i=0; i<fixed.length; i++) {
                        if (Math.abs(current[i]-fixed[i]) > 32) { railChanges++; break; }
                    }
                }
                // Keep the original tick times for cadence, motion and P95.
                // A change seen on the final wheel tick leaves no partial
                // interval. Subsequent refinement must never reset this mark.
                if (next < steps || t === inputs.at(-1)) last_visible_ms = readStart - start;
                changes.push(t);
                gaps.push(Math.round(t-last));
                last=t;
            }
            previous=hash;
            // A stalled animation frame can arrive past the nominal end of
            // the entire run. Finish the full gesture on both viewers and
            // keep sampling for 640 ms after the actual last wheel event.
            if (next < steps || t - last_dispatch_ms < 640)
                requestAnimationFrame(tick);
            else {
                // Keep the historical sample window intact. Observe later
                // changes during the existing wait for the final snapshot.
                const late = [];
                let observed = t, pending;
                function observe() {
                    if (stopped) return;
                    observed = performance.now() - start;
                    const current = sampleHash(observed);
                    if (current !== previous && (!movement || moved)) late.push(observed);
                    previous = current;
                    pending = requestAnimationFrame(observe);
                }
                pending = requestAnimationFrame(observe);
                setTimeout(() => {
                    function difference() {
                        const end = snapshot();
                        let changed = 0, rgbDiff = 0;
                        for (let i=0;i<end.length;i+=4) {
                            if (Math.abs(initial[i]-end[i]) > 32) changed++;
                            if (initial[i] !== end[i] || initial[i+1] !== end[i+1] ||
                                initial[i+2] !== end[i+2]) rgbDiff++;
                        }
                        return {rgbDiff, changed};
                    }
                    if (pixelNotch) window.finalPaneDifference = difference;
                    const report = {...difference(),timeline:{ticks, changes, inputs, viewer, late, observed, sampleCosts},inputs:next,gaps,railChanges,epoch};
                    Object.assign(report.timeline, {last_dispatch_ms, last_visible_ms});
                    if (paintBeforeStall !== undefined) report.paint_before_stall_ms = paintBeforeStall;
                    if (baseline) report.timeline.card_tail = cardTail;
                    if (movement) report.timeline.content = content;
                    if (grid) report.grid_tail = gridTail;
                    // Keep the original RGB deadline. A slow link can still
                    // be painting then, even if an intermediate frame happened
                    // to match the starting image. Observe both peers equally.
                    function finish() {
                        cancelAnimationFrame(pending);
                        report.timeline.observed = observed;
                        if (fromDock && !feed) {
                            const current = snapshot();
                            report.elapsedAfterInput = Math.round(performance.now()-start-last_dispatch_ms);
                            report.exact = current.every((v,i) => v === initial[i]);
                        }
                        clearTimeout(watchdog);
                        resolve(report);
                    }
                    if (!fromDock || feed) return finish();
                    setTimeout(finish, Math.max(0, start + last_dispatch_ms + 4000 - performance.now()));
                }, 1400);
            }
        }
        tick();
    })""", [*point, sidebar, from_dock, feed, line_wheel, resume_wheel, steps, grid, stall_wheel, cards, pixel_notch,
            scroll_clock if scroll_clock != 'raf' else None])
    # Capture the wire count as soon as the browser returns its final
    # sample. Offline analysis and the later queue drain can take seconds.
    deadline = time.monotonic()
    at_deadline = ws['sent_down'] - start
    if resume_wheel:
        inputs = result['timeline']['inputs']
        if stall_wheel:
            if not stock:
                delay = result['paint_before_stall_ms']
                assert delay is not None and 0 < delay < 100, delay
            result['busy_gap_ms'] = inputs[30] - inputs[29]
            assert 120 <= result['busy_gap_ms'] < 220, result['busy_gap_ms']
        result['resume_gap_ms'] = inputs[60] - inputs[59]
        assert 120 <= result['resume_gap_ms'] < 430, result['resume_gap_ms']
    result['wheel_unit'] = 'line' if line_wheel else 'pixel'
    result['wheel_delta'] = 3 if line_wheel else 50 if pixel_notch else 60
    if pixel_notch:
        result['first_wheel_delivered'] = cold
        result['pre_gesture_levels'] = cold_levels
    if matched_pane:
        result['pane_stability'] = pane_setup['pane_stability']
        if record_line_setup:
            result['line_setup'] = pane_setup['line_setup']
    recording = False
    if trace_images:
        result['reuse'] = repeated_images(messages)
        result['reuse']['wire_payload'] = wire_bytes  # Binary frames, as before.
        result['reuse']['wire_total_payload'] = wire_bytes + text_bytes
        result['reuse']['health_payload'] = health_bytes
        result['reuse']['packed_packets'] = packed_packets
        result['reuse']['webp_references'] = webp_references
        result['reuse']['webp_reused_bytes'] = webp_reused_bytes
        # Replay identical packet boundaries from empty dictionaries. This
        # excludes warm-up entries and avoids comparing different frame counts.
        sys.path[:0] = [str(ROOT/'remote'), str(ROOT/'.local/remote/usr/lib/python3/dist-packages')]
        try:
            from transport import ImageCache
        finally:
            del sys.path[:2]
        result['reuse'].update(replay_image_cache(messages, ImageCache))
        messages.clear()
    if pointer_log:
        counts = pointer_events(pointer_log, start_byte, check_wheel=True, feed=feed, steps=steps)
        result['wheel_pointer_events'] = counts
        assert counts == dict(motion=steps, axis=steps), counts
    timeline = result.pop('timeline')
    if scroll_clock != 'raf':
        result['scroll_clock'] = timeline['scroll_clock'] = scroll_clock
        result['wheel_timing'] = wheel_timing(timeline, steps=steps)
    release = timeline['inputs'][-1]
    samples = timeline['changes'] + timeline['late']
    # Sampled canvas changes include the wait for the next animation frame.
    # A response after release is still an observable first response.
    first_input = timeline['inputs'][0]
    first_change = next((t for t in samples if t > first_input), None)
    result['scroll_start'] = dict(
        dispatch_ms=round(first_input, 1),
        first_change_ms=round(first_change - first_input, 1) if first_change is not None else None)
    active = result['while_scrolling'] = active_scroll_metrics(timeline)
    if matched_pane and active['changes']:
        assert 'release_clock' in active
    result['after_release'] = dict(
        changes=sum(t > release for t in samples),
        last_change_ms=round(max(0, samples[-1] - release)) if samples else None,
        observed_ms=round(timeline['observed'] - release),
        quiet_ms=round(timeline['observed'] - max(release, samples[-1])) if samples else None)
    if resume_wheel:
        timeline['input_break'] = timeline['inputs'][59:61]
    if control:
        if trace_images:
            # CopyRect can finish before the first incomplete fragment creates
            # frameStart. Keep the complete call trace independent of delivery.
            calls = page.evaluate('''() => {
                const calls = window.copyTrace;
                delete window.copyTrace;
                for (const call of calls) call.at -= window.feedStart;
                return calls;
            }''')
            first_copy = next((call['at'] for call in calls if call['at'] > first_input), None)
            if first_copy is not None:
                result['scroll_start']['first_copy_ms'] = round(first_copy - first_input, 1)
            timeline['copy_calls'] = calls
            copies = [call['rect'] for call in calls]
            timeline['copy_rects'] = copies
            result['copy_pixels'] = sum(w * h for _, _, w, h in copies)
        assert len(timeline['viewer']) == len(timeline['ticks'])
        assert all(sample['bytes'] is not None for sample in timeline['viewer'])
        control.request('trace_frames', enabled=False)
        origin = trace['session_epoch_us'] / 1000 - result['epoch']
        timeline['exports'] = [origin + (frame['start_us'] + frame['total_us']) / 1000
                               for frame in trace['samples'] if 'headless_export' in frame]
        assert timeline['exports']
        screenshot.with_suffix('.frames.json').write_text(json.dumps(trace, indent=2)+'\n')
    if grid:
        result['grid_position_ms'] = grid_position_ms(result['grid_tail'])
        result['grid_ink'] = [initial_grid, grid_ink(canvas, point)]
    if cards:
        result['card_ink'] = [initial_cards, card_ink()]
    assert not result['railChanges'], result
    gaps = sorted(result['gaps'])
    assert ws is proxy.latest() and result['inputs'] == steps and len(gaps) >= 2, result
    # The legacy gaps array includes early post-release repainting.
    # Keep it intact but don't count refinement as a scroll pause.
    result.update(motion_p95_ms=active['p95_ms'],
                  pauses_over_100_ms=active['pauses_over_100_ms'])
    result.update(first_ms=result['gaps'][0], longest_during_scroll_ms=active['longest_ms'],
                  changes=len(gaps), p95_ms=gaps[(95 * len(gaps) - 1) // 100], max_ms=max(gaps),
                  bytes=ws['sent_down']-start)
    epoch = result.pop('epoch')
    if chrome:
        # A pause can split a gesture into several beacons. Keep the earliest
        # scroll event after dispatch, ignoring initial page positioning.
        times = screenshot.with_name(screenshot.stem + '-scroll.starts').read_text().splitlines()
        seen = [int(t) - epoch for t in times if int(t) >= epoch]
        assert seen, 'no scroll reached the guest page'
        app = min(seen)
        first = result['first_ms']
    timestamps = screenshot.with_name(screenshot.stem + '-scroll.events').read_text().splitlines()
    timeline['scroll'] = [int(t) - epoch for t in timestamps if int(t) >= epoch]
    deliveries = ws.pop('delivery_trace')
    timeline['writes'] = [(t / 1000 - epoch, size) for t, size in deliveries]
    timeline['epoch_ms'] = epoch
    if delay_tail:
        assert len(tail_blocks) == 1, tail_blocks
        timeline['tail_block_ms'] = tail_blocks[0] - timeline['epoch_ms']
    if chrome:
        timeline['reads'] = [(t - epoch, direction, size)
                             for t, direction, size in ws.pop('packet_times')]
    if feed and control and trace_images:
        cdp.detach()
        timeline['pulls_ms'] = [round(t - epoch, 2) for t in pulls if t >= epoch]
    result['timing'] = summarize_timeline(timeline)
    screenshot.with_suffix('.timeline.json').write_text(json.dumps(timeline)+'\n')
    if chrome:
        result['onset'] = dict(
            epoch_ms=epoch, app_ms=app, canvas_ms=first,
            reads=[row for row in timeline['reads'] if 0 <= row[0] <= first],
            writes=[((t - epoch * 1000) / 1000, size) for t, size in deliveries
                    if 0 <= t - epoch * 1000 <= first * 1000])

    def save_delivery():
        frames = page.evaluate('() => { const frames = window.feedFrames; delete window.feedFrames; return frames; }')
        screenshot.with_suffix('.delivery.json').write_text(json.dumps(frames, indent=2)+'\n')
        result['timing']['delivery_pauses_150ms'] = summarize_delivery(timeline, frames)

    if control and trace_images and not feed:
        save_delivery()
    if feed and control:
        region = [(point[0]-sidebar-80)*scale, (point[1]-110)*scale, 520*scale, 260*scale]
        # Compare the card text and thumbnail at the original deadline with
        # a later forced lossless repaint. Keep the full-region gate below.
        canvas.evaluate("""(c, [x,y,w,h]) => {
            const capture = () => new Uint32Array(c.getContext('2d').getImageData(x,y,w,h).data.buffer);
            const first = capture(), scale = w / 520;
            const text = () => new Uint32Array(c.getContext('2d').getImageData(
                x+306*scale,y,w-306*scale,h).data.buffer);
            const samples = [], start = performance.now();
            window.sampleText = () => {
                const pixels = text(), prev = samples.at(-1);
                if (samples.length < 12 && (!prev || !pixels.every((v,i) => prev.pixels[i] === v)))
                    samples.push({ms: Math.round(performance.now()-start), pixels});
            };
            window.sampleText();
            window.feedDeadlineDiff = floatingBar => {
                const current = capture(), counts = {text:0, thumbnail:0, full:0};
                for (let i = 0; i < first.length; i++) {
                    if (first[i] === current[i]) continue;
                    const col = (i % w) / scale;
                    counts.full++;
                    if (col >= 306) counts.text++;
                    if (col >= 150 && col < 280) counts.thumbnail++;
                }
                if (floatingBar) {
                    // Both solid edges must be inside the original deadline crop.
                    const rgba = new Uint8Array(first.buffer);
                    counts.toolbarRows = [195,445].map(col => {
                        let rows = 0;
                        for (let y=12*scale; y<h-12*scale; y++) {
                            const i = 4*(y*w+col*scale);
                            if (rgba[i]===48 && rgba[i+1]===53 && rgba[i+2]===64) rows++;
                        }
                        return rows/scale;
                    });
                }
                const final = text();
                counts.textMatchMs = samples.find(s => final.every((v,i) => s.pixels[i] === v))?.ms ?? null;
                return counts;
            };
        }""", region)
        # Preserve the original deadline even when collecting late recovery evidence.
        samples = []
        for _ in range(120):
            state = page.evaluate('() => { window.sampleText(); return window.feedState(); }')
            samples.append(state)
            if not state['quality'] and not state['pending'] and state['frameAgeMs'] is None:
                break
            page.wait_for_timeout(50)
        save_delivery()
        recovery = screenshot.with_suffix('.recovery.json')
        recovery.write_text(json.dumps(samples)+'\n')
        canvas.evaluate("""(c,rect) => {
            const read = () => new Uint32Array(c.getContext('2d').getImageData(...rect).data.buffer);
            const before = read();
            window.feedDiff = () => read().reduce((n,v,i) => n + (v !== before[i]), 0);
            window.repaintFeed(...rect);
        }""", region)
        for _ in range(240):
            page.wait_for_timeout(50)
            if page.evaluate('window.feedReady()'):
                break
        else:
            raise AssertionError('feed repaint timed out')
        result['feed_repaint_diff'] = page.evaluate('window.feedDiff()')
        result['deadline_diff'] = page.evaluate('flag => window.feedDeadlineDiff(flag)', floating_bar)
        screenshot.with_suffix('.deadline.json').write_text(json.dumps(result['deadline_diff'])+'\n')
        assert len(samples) == 1, ('feed did not settle', samples[0], samples[-1], result['feed_repaint_diff'])
        assert not result['deadline_diff']['full'], result['deadline_diff']
        if floating_bar:
            assert min(result['deadline_diff']['toolbarRows']) >= 22, result['deadline_diff']
    if check_cards and control:
        result['card_repaint_diff'] = canvas.evaluate(
            '(c,[x,y,s]) => window.checkPanePixels(c,(x-80)*s,(y-110)*s,520*s,260*s)', [*point, scale])
        screenshot.with_suffix('.cards.json').write_text(json.dumps(result['card_repaint_diff'])+'\n')
        assert result['card_repaint_diff'] == 0, 'cards retained lossy pixels'
    if grid and control:
        grid_check = canvas.evaluate(
            '(c,[x,y,s]) => window.checkPanePixels(c,(x-80)*s,(y-110)*s,520*s,260*s,true)', [*point, scale])
        result.update(grid_check)
        screenshot.with_suffix('.grid.json').write_text(json.dumps(grid_check)+'\n')
        assert result['grid_settled_diff'] == 0, 'grid retained lossy pixels after settling'
        if proxy.bits_per_second >= 4_000_000:
            assert result['grid_repaint_diff'] == 0, 'grid retained lossy pixels'
    if matched_pane:
        # Keep the four-second pixel deadline. Drain any remaining stream
        # before the separate idle trials and count those bytes too.
        result['bytes_at_deadline'] = at_deadline
        result['motion_detection'] = 'thumbnail-rows'
        if ws['bits_per_second'] != proxy.bits_per_second or ws['delay'] != .045:
            raise AssertionError('desktop did not use the shaped WebSocket')
        for _ in range(120):
            received = ws['sent_down']
            page.wait_for_timeout(250)
            if not ws['queued_down'] and ws['sent_down'] - received <= 256:
                break
        else:
            raise AssertionError('desktop stream still busy 30 seconds after the pixel deadline')
        assert not ws['closed'] and ws is proxy.latest(), 'desktop reconnected'
        result['drain_ms'] = round((time.monotonic() - deadline) * 1000)
        result['bytes'] = ws['sent_down'] - start
        if pixel_notch:
            result['after_drain'] = canvas.evaluate("""() => {
                const diff = window.finalPaneDifference();
                delete window.finalPaneDifference;
                return diff;
            }""")
        assert canvas.evaluate(locate, [scale, True]), 'scroll pane covered or moved during the trial'
    return result, canvas, point


def page_samples(log, start=0):
    times = log.with_suffix('.events').read_text().splitlines()
    positions = log.read_text().splitlines()
    assert len(times) == len(positions) and len(times) > start, (len(times), len(positions), start)
    return [[int(t), float(y)] for t, y in zip(times[start:], positions[start:])]


def wheel_segments(wheel):
    """Signed page deltas between direction changes, ignoring zero events."""
    deltas = (delta for _, _, delta in wheel if delta)
    return [sum(group) for _, group in groupby(deltas, key=lambda delta: delta > 0)]


def wheel_excursions(wheel, samples):
    """Observed CSS offsets per direction, including the final smooth-scroll tail."""
    baseline = samples[0][1]
    groups = [list(group) for _, group in groupby(
        (row for row in wheel if row[2]), key=lambda row: row[2] > 0)]
    rows = []
    for index, group in enumerate(groups):
        start = group[0][0]
        end = groups[index+1][0][0] if index+1 < len(groups) else math.inf
        offsets = [y-baseline for t, y in samples if start <= t < end]
        rows.append(dict(delta=sum(row[2] for row in group), events=len(group),
                         min_px=min(offsets, default=None), max_px=max(offsets, default=None)))
    return rows


def trace_reversals(canvas, point, base):
    """Repeat the measured wheel path without changing Chrome's scroll position."""
    wire = base/'process.log'
    log = base/'luma-scroll.txt'
    rows = []
    for index, interval in enumerate((40, 32, 24, 20, 16)):
        start_byte = wire.stat().st_size
        samples = page_samples(log)
        before = samples[-1][1]
        wheel_start = len(json.loads(log.with_suffix('.wheel').read_bytes()))
        inputs = canvas.evaluate("""async (c, [x,y,interval]) => {
            const rect = c.getBoundingClientRect();
            const start = performance.now(), inputs = [];
            while (inputs.length < 120) {
                const t = performance.now() - start;
                if (t >= inputs.length * interval) {
                    const deltaY = inputs.length % 40 < 20 ? 60 : -60;
                    c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, clientX:rect.left+x,
                        clientY:rect.top+y, deltaY}));
                    inputs.push([t, deltaY]);
                }
                await new Promise(requestAnimationFrame);
            }
            return inputs;
        }""", [*point, interval])
        canvas.page.wait_for_timeout(1000)
        wheel = json.loads(log.with_suffix('.wheel').read_bytes())[wheel_start:]
        positions = page_samples(log, len(samples))
        after = positions[-1][1]
        row = dict(interval_ms=interval, positions=positions, inputs=inputs, wheel=wheel,
                   before=before, after=after, offset=after-before, segments=wheel_segments(wheel),
                   total=sum(v for _, _, v in wheel), distance=sum(abs(v) for _, _, v in wheel))
        rows.append(row)
        (base/'reversals.json').write_text(json.dumps(rows) + '\n')
        counts = pointer_events(wire, start_byte, check_wheel=True, suffix=f'-{index+1}')
        assert counts == dict(motion=120, axis=120), counts
        assert wheel and all(mode == 0 for _, mode, _ in wheel), wheel
        print('wheel return', interval, len(wheel), row['distance'], row['total'], row['offset'], flush=True)
    return [{k: v for k, v in row.items() if k not in ('inputs', 'wheel', 'positions')} for row in rows]


def record_scroll(canvas, control, expression, args):
    if not control:
        return canvas.evaluate(expression, args), None

    # The compositor ring can wrap several times while Playwright waits
    # for the animation. Only the sampler uses the control socket here.
    stop = Event()

    def collect():
        samples = {}
        generation = None
        while True:
            done = stop.is_set()
            trace = control.request('metrics')['frame_trace']
            if generation is None:
                generation = trace['generation']
            assert trace['enabled'] and trace['generation'] == generation
            samples.update((frame['index'], frame) for frame in trace['samples'])
            if done:
                assert sorted(samples) == list(range(1, trace['total'] + 1)), 'lost scroll frames'
                trace['samples'] = [samples[i] for i in sorted(samples)]
                return trace
            stop.wait(.5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        frames = pool.submit(collect)
        try:
            result = canvas.evaluate(expression, args)
        finally:
            stop.set()
        return result, frames.result()


def idle_scroll(canvas, point, log, start_y, connection, control, step=60):
    # Keep isolated wheel notches out of the continuous-motion statistics.
    samples = []
    if control:
        previous = control.request('metrics')['remote_pointer_redraw_requests']
    for delta in (step, -step) * 8:
        connection["packet_times"] = []
        epoch, sample = canvas.evaluate("""async (c, [x, y, deltaY]) => {
            const ctx = c.getContext('2d'), rect = c.getBoundingClientRect();
            const scale = c.width / 1120;
            const read = () => ctx.getImageData((x-110)*scale,(y-110)*scale,240*scale,68*scale).data;
            const initial = read();
            const movement = window.trackCardMotion?.(scale);
            movement?.(initial);
            const epoch = Date.now(), start = performance.now();
            c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, clientX:rect.left+x,
                clientY:rect.top+y, deltaY}));
            while (performance.now() - start < 2000) {
                await new Promise(requestAnimationFrame);
                const row = read();
                let changed = 0;
                for (let i=0; i<row.length; i+=4)
                    if (Math.abs(row[i]-initial[i]) > 32) changed++;
                if (changed >= 32*scale*scale && (!movement || movement(row) > 32))
                    return [epoch, Math.round(performance.now()-start)];
            }
            throw Error('No visible response to isolated wheel input');
        }""", [*point, delta])
        # Wait through the normal HD refinement window on both endpoints.
        # A late repaint from the previous step must not count as new motion.
        canvas.page.wait_for_timeout(1300)
        offset = float(log.read_text().splitlines()[-1]) - start_y
        assert abs(offset - (120 if delta > 0 else 0)) <= 1, (delta, offset)
        app = int(log.with_suffix('.time').read_text()) - epoch
        packets = [(t-epoch, direction, size) for t, direction, size in connection.pop("packet_times")]
        samples.append(dict(epoch_ms=epoch, first_ms=sample, offset=offset, app_ms=app, packets=packets))
        if control:
            current = control.request('metrics')['remote_pointer_redraw_requests']
            samples[-1]['early_redraws'] = current - previous
            previous = current
    return samples


def chrome_lists(stack, start, private, base, session, display, auth, tab, chrome, sidebar, large_window, row_height, cards, scale, trace_pointer, feed, check_cursor, changing_title, two_axis, disable_smooth, floating_bar=False, peer='tiger', web_input=False, matched_pane=False, *, local_guest=False, desktop_env=None,
                 luma_only=False, guest_probe=None, queue_guest=None):
    # The page records its own scroll positions without a debugging port.
    html = b"""<!doctype html><meta charset=utf-8><title>Scroll comparison</title>
    <style>body{margin:0;font:16px sans-serif}header{background:#1030ff;height:28px;position:sticky;top:0}
    article{line-height:ROW_HEIGHTpx;padding-left:12px}article:nth-child(even){background:#edf2fa}</style>
    <header></header><main></main><script>
    document.querySelector('main').innerHTML=Array.from({length:1000},(_,i)=>
        '<article>Document '+i+' &nbsp; Project notes for meeting '+(i%31)+DETAILS+'</article>').join('');
    // Different window managers reserve different amounts of desktop space.
    // Give both transports exactly the same scrollable CSS area and card layout.
    const pane = MATCHED_PANE ? document.querySelector('main') : null;
    if (pane) {
        Object.assign(pane.style, {width:'848px',height:'436px',overflow:'auto'});
        document.querySelector('header').style.width = '1024px';
        document.querySelector('aside').style.height = '436px';
    }
    const scrollPosition = () => pane ? pane.scrollTop : scrollY;
    const scroller = pane || window;
    scroller.scrollTo(0,16000);
    if (location.pathname === '/luma' && location.search === '?history') {
        history.replaceState('first', '');
        history.pushState('second', '');
        addEventListener('popstate', e => navigator.sendBeacon('/history', e.state));
    }
    const wheel = [];
    if (TRACE_WHEEL) addEventListener('wheel', event => {
        if (pane && event.target === document.querySelector('header')) {
            navigator.sendBeacon(location.pathname + '/first-wheel', [event.deltaMode, event.deltaY].join(','));
            return;
        }
        wheel.push([Date.now(), event.deltaMode, event.deltaY]);
    }, {passive:true});
    const positions = [scrollPosition()], events = [Date.now()];
    let timer, first = 0;
    scroller.addEventListener('scroll', () => {
        if (CHANGING_TITLE) document.title = 'Scroll comparison ' + Math.floor(scrollPosition() / 300);
        if (!timer) first = Date.now();
        events.push(Date.now());
        positions.push(scrollPosition());
        clearTimeout(timer);
        timer=setTimeout(()=>{
            timer = null;
            const rect = pane?.getBoundingClientRect();
            const size = pane ? [JSON.stringify([rect.width, rect.height, pane.clientWidth, pane.clientHeight,
                pane.scrollHeight, rect.right <= innerWidth && rect.bottom <= innerHeight])] : [];
            navigator.sendBeacon(location.pathname, [first, devicePixelRatio, JSON.stringify(wheel), scrollX, events.join(','), ...size, ...positions].join('\\n'));
        },150);
    });
    </script>"""

    if two_axis:
        html = html.replace(b'body{margin:0;', b'body{width:200vw;margin:0;')
    html = html.replace(b"CHANGING_TITLE", b"true" if changing_title else b"false")
    html = html.replace(b"MATCHED_PANE", b"true" if matched_pane else b"false")
    html = html.replace(b"TRACE_WHEEL", b"true" if trace_pointer else b"false")
    html = html.replace(b"ROW_HEIGHT", str(row_height).encode())
    details = b"''"
    images = {}
    if cards:
        images = {'/' + name: (ROOT/'ui/wallpapers'/name).read_bytes()
                  for name in ('blue-hour.jpg', 'tide.png')}
        html = html.replace(b'</style>', b"""
            header{z-index:1}
            article{position:relative;padding:14px 12px 14px 162px;font-weight:600;line-height:24px}
            article::before{content:"";position:absolute;left:14px;top:12px;width:132px;height:76px;
              background:center/cover url('/blue-hour.jpg');border-radius:9px}
            article:nth-child(even)::before{background-image:url('/tide.png')}
            p{margin:4px 0 0;color:#485069;font:14px/20px sans-serif}
            </style>""")
        details = b"""'<p>Review the notes and share edits with the team.<br>Updated '+(i%59+1)+
            ' minutes ago'+(i%3 ? '' : '<br>Includes attachments')+'</p>'"""
    if feed:
        # Use different crops of the bundled wallpapers for successive cards.
        html = html.replace(b'<article>Document', b"""<article style="--crop:'+(i*37%101)+'% '+(i*53%97)+'%">Document""")
        html = html.replace(b'center/cover', b'var(--crop)/320px 192px')
    html = html.replace(b'DETAILS', details)
    if check_cursor:
        html = html.replace(b'<header></header>', b"""<header><a href="#notes" style="display:inline-block;width:100px;height:28px"></a><span
        style="display:inline-block;width:100px;height:28px;cursor:text"></span></header>""")
    if sidebar:
        rail = f"""<aside style="position:fixed;top:28px;bottom:0;width:{sidebar}px;
            background:#eef0f4;line-height:34px;text-indent:16px">
            {''.join(f'<div>Folder {i}</div>' for i in range(24))}</aside>
            <main style="margin-left:{sidebar}px">"""
        html = html.replace(b'<main>', rail.encode())

    if floating_bar:
        html = html.replace(b'<main ', b"""<div style="position:fixed;z-index:2;top:51%;left:220px;width:280px;
            line-height:34px;text-align:center;color:white;background:#303540;border-radius:12px;
            pointer-events:none">Selection &nbsp; Copy &nbsp; Share &nbsp; Save</div><main """)

    if web_input:
        from peer_input import GUEST
        html += GUEST
    if guest_probe is not None:
        html += guest_probe.html

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path in images:
                self.send_response(200)
                self.send_header('Content-Type', 'image/png' if self.path.endswith('.png') else 'image/jpeg')
                self.end_headers()
                self.wfile.write(images[self.path])
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            if guest_probe is not None and self.path == '/luma/probe':
                return guest_probe.post(self)
            if self.path in ('/luma/first-wheel', '/' + peer + '/first-wheel'):
                size = int(self.headers['Content-Length'])
                if not 0 < size <= 32:
                    return self.send_error(400)
                with (base/(self.path.split('/')[1] + '.first-wheel')).open('ab') as log:
                    log.write(self.rfile.read(size) + b'\n')
                self.send_response(204)
                self.end_headers()
                return
            if self.path == '/history':
                size = int(self.headers['Content-Length'])
                if size not in (5, 6):
                    return self.send_error(400)
                with (base/'history.txt').open('ab') as log:
                    log.write(self.rfile.read(size) + b'\n')
                self.send_response(204)
                self.end_headers()
                return
            if self.path not in ('/' + peer, '/luma'):
                return self.send_error(404)
            size = int(self.headers['Content-Length'])
            if not 0 < size < 65536:
                return self.send_error(400)
            first, ratio, wheel, left, events, positions = self.rfile.read(size).split(b'\n', 5)
            log = base/f'{self.path[1:]}-scroll.txt'
            if matched_pane:
                size, positions = positions.split(b'\n', 1)
                log.with_suffix('.pane').write_bytes(size)
            with log.with_suffix('.starts').open('ab') as starts:
                starts.write(first + b'\n')
            if trace_pointer:
                log.with_suffix('.wheel').write_bytes(wheel)
            log.with_suffix('.ratio').write_bytes(ratio)
            log.with_suffix('.time').write_bytes(first)
            log.with_suffix('.events').write_bytes(events.replace(b',', b'\n'))
            if two_axis:
                log.with_suffix('.xy').write_bytes(left + b' ' + positions.splitlines()[-1])
            log.write_bytes(positions)
            self.send_response(204)
            self.end_headers()

    server = stack.enter_context(HTTPServer(('127.0.0.1', 0), Handler))
    Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    from peer_desktop import guest_environment
    version = subprocess.check_output([chrome, '--version'], text=True,
                                      env=guest_environment(private/'version-home')).strip()
    (base/'browser.txt').write_text(version+'\n')
    print(version, flush=True)
    # Apply the same policy to both fresh profiles. An update in only one
    # idle window can dominate a short CPU sample.
    policy = ['--disable-background-networking', '--disable-component-update'] if local_guest else []
    if luma_only:
        references = ()
    elif peer == 'wayvnc':
        sway = guest_environment(private/'sway-home', runtime=desktop_env['XDG_RUNTIME_DIR'],
                                 address=desktop_env['DBUS_SESSION_BUS_ADDRESS'])
        sway.update(WAYLAND_DISPLAY=desktop_env['WAYLAND_DISPLAY'], XDG_SESSION_TYPE='wayland',
                    XDG_CURRENT_DESKTOP='sway', GDK_BACKEND='wayland')
        references = ((peer, 'wayland', sway),)
    else:
        if desktop_env:
            x11 = guest_environment(private/'x11-home', runtime=desktop_env['XDG_RUNTIME_DIR'],
                                    address=desktop_env['DBUS_SESSION_BUS_ADDRESS'])
            x11.update(XDG_CURRENT_DESKTOP=desktop_env['XDG_CURRENT_DESKTOP'], GDK_SCALE=desktop_env['GDK_SCALE'])
        else:
            x11 = guest_environment(private/'x11-home')
        x11.update(DISPLAY=display, XAUTHORITY=auth, XDG_SESSION_TYPE='x11', GDK_BACKEND='x11')
        references = ((peer, 'x11', x11),)
    luma = guest_environment(private/'wayland-home', runtime=session['runtime'], address=session.get('dbus_address'))
    luma.update(WAYLAND_DISPLAY=session['wayland_display'], XDG_SESSION_TYPE='wayland',
                XDG_CURRENT_DESKTOP='Luma', GDK_BACKEND='wayland')
    if trace_pointer:
        luma['WAYLAND_DEBUG'] = 'client'
    for name, platform, env in (*references, ('luma', 'wayland', luma)):
        # X11 needs an explicit device scale. Wayland follows the output
        # when the viewer switches to HD, so forcing it would double it.
        command = [chrome, '--no-first-run', '--no-default-browser-check', '--disable-gpu', *policy,
                   *(['--disable-smooth-scrolling'] if disable_smooth else []),
                   *(['--force-device-scale-factor=2'] if scale == 2 and platform == 'x11' else []),
                   f'--ozone-platform={platform}', f'--user-data-dir={private/name}',
                   '--window-size=1080,640' if large_window else '--window-size=720,500',
                   '--window-position=20,32' if large_window else '--window-position=180,90',
                   ("" if tab else "--app=") + f'http://127.0.0.1:{server.server_port}/{name}' +
                   ('?history' if tab else '')]
        if queue_guest is not None:
            queue_guest(name, command, isolated=env)
        else:
            start(command, isolated=env)


def check_history(page, canvas, point, base):
    # The outer viewer also has a history entry. Only the remote tab should move.
    page.evaluate('''() => {
        history.pushState('viewer', '');
        history.pushState('next', '');
        history.back();
    }''')
    page.wait_for_function("history.state === 'viewer'", timeout=4000)
    box = canvas.bounding_box()
    cdp = page.context.new_cdp_session(page)
    log = base/'history.txt'
    expected = []
    try:
        for button, bits, state in [('back', 8, 'first'), ('forward', 16, 'second')]:
            for event, buttons in [('mousePressed', bits), ('mouseReleased', 0)]:
                cdp.send('Input.dispatchMouseEvent', dict(type=event, x=box['x']+point[0],
                    y=box['y']+point[1], button=button, buttons=buttons, clickCount=1))
            expected.append(state)
            for _ in range(40):
                page.wait_for_timeout(100)
                actual = log.read_text().splitlines() if log.exists() else []
                if actual == expected:
                    break
            assert page.evaluate('history.state') == 'viewer', button
            assert actual == expected, (button, actual)
    finally:
        cdp.detach()
    return actual


def check_tabs(page, run, desktop_id):
    def active(original):
        for _ in range(60):
            state = json.loads((run/'shell-state.json').read_text())
            panel = state['top_panel']
            for window in state['state']['windows']:
                if not window['active'] or str(window['id']) != panel['window']:
                    continue
                if ('Scroll comparison' in window['title']) != original:
                    continue
                row = next((r for r in state['dock_applications'] if window['id'] in r['window_ids']), None)
                if not row or not row.get('external_browser'):
                    continue
                entry = next(r for r in state['application_catalog'] if r['desktop_id'] == desktop_id)
                assert row['name'] == panel['name'] == entry['name'] and not panel['truncated']
                assert row['has_icon'] and row['icon_url'] and not row['desktop_id']
                assert not row['desktop_actions'] and not row['file_drop_capability']
                return window['id'], row['id'], row['name'], row['icon_url']
            page.wait_for_timeout(100)
        raise AssertionError(('active browser tab missing', original, panel['name']))

    initial = active(True)
    page.keyboard.press('Control+t')
    assert active(False) == initial
    page.keyboard.press('Control+w')
    assert active(True) == initial
    return initial[2]


def peer_display(stack, private, start):
    """Reserve the display across checkouts before writing Xauthority or starting the server."""
    from display_lease import DisplayLease
    lease = stack.enter_context(DisplayLease(300, 400))
    display = f':{lease.number}'
    auth = private / 'auth'
    auth.touch(mode=0o600)
    subprocess.run(['xauth', '-f', str(auth), 'add', display, '.', secrets.token_hex(16)], check=True)
    # Only the X server inherits the lease. The parent keeps it until all
    # processes registered later on the stack have stopped.
    return display, str(auth), partial(start, pass_fds=(lease.fd,))


def start_peer(start, start_display, peer, display, auth, secret, port, scale):
    geometry = f'{1120*scale}x{704*scale}'
    if peer == 'tiger':
        return start_display(['Xtigervnc', display, '-auth', auth, '-nolisten', 'tcp', '-localhost',
                      '-rfbport', str(port), '-geometry', geometry, '-SecurityTypes', 'VncAuth',
                      '-PasswordFile', str(secret)])
    screen = start_display(['Xvfb', display, '-auth', auth, '-nolisten', 'tcp', '-screen', '0', geometry + 'x24'])
    deadline = time.monotonic() + 5
    while screen.poll() is None and time.monotonic() < deadline:
        if subprocess.run(['xdpyinfo', '-display', display], env=dict(os.environ, XAUTHORITY=auth),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            # Let the input thread drain the same 25 Hz wheel stream while the
            # output thread is blocked by the shaped link.
            return start(['x11vnc', '-norc', '-display', display, '-auth', auth, '-rfbauth', str(secret),
                          '-localhost', '-rfbport', str(port), '-forever', '-threads'])
        time.sleep(.05)
    raise RuntimeError('private Xvfb display did not start')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--peer', choices=('tiger', 'x11vnc', 'kasm', 'wayvnc'), default='tiger')
    parser.add_argument('--novnc-quality', type=int, choices=range(10),
                        help='set the noVNC JPEG quality before connecting (0–9)')
    parser.add_argument('--wayvnc-scroll-factor', choices=('native', '2/3'), default='native',
                        help='leave Sway unchanged or run a separate 2/3 scroll-factor comparison')
    parser.add_argument('--peer-resources', action='store_true', help='measure idle service and Chrome CPU, PSS and traffic after input')
    parser.add_argument('--local-guest', action='store_true',
                        help='disable background networking and component updates on both guest browsers')
    parser.add_argument('--xfce', action='store_true', help='add an isolated Xfce desktop on the peer display')
    parser.add_argument('--luma-first', action='store_true', help='reverse the measurement order')
    browsers = parser.add_mutually_exclusive_group()
    browsers.add_argument('--chrome', action='store_true', help='compare the installed Google Chrome')
    browsers.add_argument('--chromium', action='store_true', help='compare Debian Chromium')
    browsers.add_argument('--grid', action='store_true', help='compare Qt Quick with the launcher wheel handler')
    parser.add_argument("--tab", action="store_true", help="open the webpage in a normal Chrome tab")
    parser.add_argument('--idle', action='store_true', help='measure isolated wheel responses in Chrome')
    parser.add_argument('--matched-pane', action='store_true', help='measure an identical 848 × 436 CSS pixel scroll pane')
    parser.add_argument('--web-input', action='store_true',
                        help='measure 24 trusted key and 24 trusted pointer presses to a numbered guest paint')
    parser.add_argument('--sidebar', action='store_const', const=176, default=0,
                        help='add a fixed navigation column alongside the browser list')
    content = parser.add_mutually_exclusive_group()
    content.add_argument('--cards', action='store_true', help='scroll thumbnails and variable-height browser cards')
    content.add_argument('--row-height', type=int, choices=range(24, 49), metavar='24..48',
                        help='browser list line height in CSS pixels (default 36)')
    parser.add_argument('--check-refinement', type=int, choices=(0, 1, 3, 6), nargs='?', const=3,
                        help='require temporary HD compression and exact RGB recovery on the Chrome cards')
    parser.add_argument('--verify-adaptive-wheel', action='store_true',
                        help='cross-check temporary HD quality 0 against measured wheel and link pressure')
    parser.add_argument('--hd', action='store_true', help='compare Chrome or the Qt Quick grid at 2x on both desktops')
    parser.add_argument('--large-window', action='store_true', help='use a 1080 by 640 browser window')
    parser.add_argument('--mbps', type=float, default=4, help='simulated bandwidth in Mbps')
    parser.add_argument('--two-axis', action='store_true',
                        help='verify horizontal and diagonal touchpad travel in a wide browser document')
    parser.add_argument('--delay-tail', action='store_true',
                        help='hold upstream traffic for 550 ms near the final five wheel inputs')
    parser.add_argument('--stall-wheel', action='store_true',
                        help='block one viewer callback for 130 ms during --resume-wheel')
    parser.add_argument('--resume-wheel', action='store_true',
                        help='pause halfway through a rapid line-wheel feed and verify quality re-entry')
    parser.add_argument('--pixel-notch', action='store_true', help='use one 50 px notch for each continuous and isolated wheel input')
    parser.add_argument('--line-wheel', action='store_true',
                        help='send three-line wheel steps to both viewers instead of 60 pixel steps')
    parser.add_argument('--changing-title', action='store_true',
                        help='update the browser tab title while scrolling the feed')
    parser.add_argument('--scroll-clock', choices=('raf', 'timer', 'paced'), default='raf',
                        help='frame callback or fixed 25 Hz for matched peers, relative timer only for long Sway trials')
    parser.add_argument('--scroll-cycles', type=int, choices=(1, 4), default=1,
                        help='repeat the continuous 120-input path on both sides of a WayVNC comparison')
    parser.add_argument('--extended-feed', action='store_true', help='double both feed runs to 240 steps for slow links')
    parser.add_argument('--feed', action='store_true', help='scroll 120 steps down through varied Chrome cards and check a lossless repaint')
    parser.add_argument('--check-webp', action='store_true', help='require a lossless WebP update on a constrained feed')
    parser.add_argument('--check-text-webp', action='store_true', help='require both text tiles and a dense WebP update')
    parser.add_argument('--check-card-repaint', action='store_true', help='compare settled browser cards to a lossless repaint')
    parser.add_argument('--check-cursor', action='store_true', help='verify browser link and text cursor shapes in Luma')
    parser.add_argument('--minute-rollover', action='store_true', help='time the Luma scroll across the next panel minute')
    parser.add_argument('--from-dock', action='store_true', help='start scrolling immediately after sweeping the bottom edge')
    parser.add_argument('--disable-smooth-scrolling', action='store_true',
                        help='diagnose Chrome return offsets without native smooth scrolling on both endpoints')
    parser.add_argument('--check-dense-reuse', action='store_true', help='repeat a Chrome card round trip and verify lossless image reuse')
    parser.add_argument('--trace-reversals', action='store_true', help='trace five extra Chrome wheel round trips')
    parser.add_argument('--trace-pointer', action='store_true', help='check Wayland pointer events during Chrome wheel and pixel input')
    parser.add_argument('--trace-images', action='store_true', help='estimate repeated JPEG bytes in the isolated Luma stream')
    parser.add_argument('--trace-frames', action='store_true', help='include Luma compositor timings in scroll comparisons')
    parser.add_argument('--memory-trace', action='store_true', help='archive the exporter trace after playback')
    parser.add_argument('--floating-bar', action='store_true', help='overlay a fixed selection toolbar on both browser feeds')
    args = parser.parse_args()
    if args.floating_bar and not (args.chrome and args.sidebar and args.feed and args.trace_frames):
        parser.error('--floating-bar requires --chrome --sidebar --feed --trace-frames')
    if args.extended_feed and (not args.feed or args.resume_wheel):
        parser.error('--extended-feed requires --feed and excludes --resume-wheel')
    if args.scroll_cycles != 1 and (args.peer != 'wayvnc' or args.feed or args.grid):
        parser.error('--scroll-cycles 4 requires the WayVNC card comparison without --feed or --grid')
    if args.scroll_clock == 'paced' and args.peer != 'wayvnc':
        if not (args.chrome and args.tab and args.matched_pane and args.hd and args.web_input and args.idle
                and args.from_dock and args.mbps == 4 and args.disable_smooth_scrolling
                and (args.line_wheel or args.pixel_notch) and not args.feed and not args.grid):
            parser.error('--scroll-clock paced requires the fixed-travel 4 Mbps HD Chrome card comparison')
    elif args.scroll_clock != 'raf' and not (args.scroll_cycles == 4 and args.wayvnc_scroll_factor == '2/3'
                                             and args.disable_smooth_scrolling):
        parser.error(f'--scroll-clock {args.scroll_clock} requires --scroll-cycles 4, --wayvnc-scroll-factor 2/3 '
                     'and --disable-smooth-scrolling')
    # One continuous pass. The existing rAF sampler uses steps * 40 ms and
    # keeps the same release-relative pixel deadlines for either length.
    steps = 240 if args.extended_feed else 120 * args.scroll_cycles
    if args.minute_rollover and not (args.chrome and args.hd and args.trace_frames):
        parser.error('--minute-rollover requires --chrome --hd --trace-frames')
    if args.delay_tail and not args.resume_wheel:
        parser.error('--delay-tail requires --resume-wheel')
    if args.stall_wheel and not args.resume_wheel:
        parser.error('--stall-wheel requires --resume-wheel')
    if args.resume_wheel and not (args.feed and args.line_wheel and args.from_dock and args.check_refinement in (0, 3)):
        parser.error('--resume-wheel requires --feed --line-wheel --from-dock --check-refinement 0 or 3')
    if args.changing_title and not (args.tab and args.feed):
        parser.error('--changing-title requires --tab --feed')
    if args.check_text_webp:
        args.check_webp = True
    if args.check_webp and not (args.feed and args.check_refinement in (0, 1, 3)):
        parser.error('--check-webp requires --feed --check-refinement 0, 1 or 3')
    if args.feed:
        if not args.cards or args.trace_reversals or args.check_refinement is None:
            parser.error('--feed requires --cards --check-refinement and excludes --trace-reversals')
        args.trace_pointer = args.trace_frames = True
    if args.disable_smooth_scrolling and not (args.chrome and args.trace_reversals):
        parser.error('--disable-smooth-scrolling requires --chrome --trace-reversals')
    if args.check_dense_reuse and not (args.chrome and args.cards and args.hd and args.trace_frames and not args.feed):
        parser.error('--check-dense-reuse requires --chrome --cards --hd --trace-frames without --feed')
    if args.trace_reversals:
        args.trace_pointer = True
    if not math.isfinite(args.mbps * 1_000_000) or args.mbps <= 0:
        parser.error('--mbps must be finite and positive')
    use_browser = args.chrome or args.chromium or args.tab
    if args.check_cursor and not use_browser:
        parser.error('--check-cursor requires a browser')
    scale = 2 if args.hd else 1
    if args.check_card_repaint and (not args.cards or not args.trace_frames or args.feed or args.sidebar):
        parser.error('--check-card-repaint requires --cards --trace-frames without --feed or --sidebar')
    if args.check_refinement is not None and not (args.hd and args.cards):
        parser.error('--check-refinement requires --hd --cards')
    if args.pixel_notch and not (args.matched_pane and args.trace_pointer and args.hd):
        parser.error('--pixel-notch needs HD matched cards with a pointer trace')
    if args.line_wheel and args.pixel_notch:
        parser.error('choose one wheel unit')
    if args.peer == 'kasm' and not (args.pixel_notch and args.matched_pane and args.hd):
        parser.error('KasmVNC requires the HD matched pane with --pixel-notch')
    if args.verify_adaptive_wheel and not (args.check_refinement == 3 and args.trace_frames and
                                           args.trace_images and (args.line_wheel or args.pixel_notch) and args.from_dock):
        parser.error('--verify-adaptive-wheel needs the HD notch pair with quality 3 and frame/image traces')
    if args.two_axis and not use_browser:
        parser.error('--two-axis requires a browser')
    if args.hd and not (use_browser or args.grid):
        parser.error('--hd requires a browser or --grid')
    if (args.cards or args.row_height) and not use_browser:
        parser.error('--cards and --row-height require --tab, --chrome or --chromium')
    if args.peer == 'kasm' and args.novnc_quality is not None:
        parser.error('KasmVNC uses its own viewer and quality setting')
    if args.wayvnc_scroll_factor != 'native' and args.peer != 'wayvnc':
        parser.error('--wayvnc-scroll-factor is only for --peer wayvnc')
    if args.peer == 'wayvnc':
        if args.xfce or not (args.hd and args.chrome and args.tab and args.pixel_notch
                and args.matched_pane and args.web_input and args.idle and args.from_dock and args.mbps == 4):
            parser.error('WayVNC needs the calibrated 4 Mbps HD Chrome pair without --xfce')
        if args.peer_resources and (args.scroll_cycles != 4 or args.wayvnc_scroll_factor != '2/3'
                                    or not args.disable_smooth_scrolling or not args.trace_reversals):
            parser.error('WayVNC idle resources require four calibrated fixed-travel scroll cycles')
    elif args.peer_resources and not (args.xfce and args.matched_pane and args.web_input):
        parser.error('--peer-resources needs Xfce, matched cards and trusted input')
    if args.matched_pane and not (use_browser and args.cards and args.sidebar and args.large_window):
        parser.error('--matched-pane requires browser cards, a sidebar and a large window')
    if args.memory_trace and not args.trace_frames:
        parser.error('--memory-trace requires --trace-frames')
    if args.grid and args.tab:
        parser.error('--grid cannot be used with --tab')
    if (args.idle or args.sidebar or args.large_window or args.trace_pointer or args.web_input) and not use_browser:
        parser.error('--idle, --sidebar, --large-window and --trace-pointer require --tab, --chrome or --chromium')
    executable = '/usr/bin/chromium' if args.chromium else '/usr/bin/google-chrome-stable'
    from playwright.sync_api import sync_playwright
    from network_fault import FaultProxy
    from peer_trace import delivery_log

    launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']
    base = Path(tempfile.mkdtemp(prefix='scroll-pair-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    with ExitStack() as stack:
        exporter_log, exporter_fd = stack.enter_context(delivery_log(run, args.memory_trace))
        supervisor, session = stack.enter_context(launch(run, home, None, demo=False, remote=True,
            extra_env={'LUMA_TRACE_DELIVERY': '1'} if args.trace_frames else None,
            exporter_fd=exporter_fd,
            extra_args=['--headless', '--desktop-preview', '--profile', 'release']))
        url = (run/'remote-url').read_text().strip()
        private = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        process_log = stack.enter_context((base/'process.log').open('w'))

        desktop_env = None
        meter = None
        if args.peer_resources:
            from peer_resources import PeerResources
            meter = PeerResources(supervisor, args.peer)

        def start(command, *, isolated=None, cleanup=stack, pass_fds=(), guest=None, **env):
            process = subprocess.Popen(command, env=isolated or dict(os.environ, **env), pass_fds=pass_fds,
                                       stdout=process_log, stderr=process_log)
            cleanup.callback(stop, process)
            if meter:
                meter.record(command, process, guest=guest)
            return process

        peer, web = args.peer, port()
        display = auth = None
        if peer != 'wayvnc':
            display, auth, start_display = peer_display(stack, private, start)
        if peer == 'wayvnc':
            from peer_wayvnc import record_wheel, start_wayvnc
            password, versions, desktop_running, desktop_env = start_wayvnc(
                start, private, web, scroll_factor=args.wayvnc_scroll_factor)
            packages = ('novnc', 'websockify')
        elif peer == 'kasm':
            from peer_kasm import start_kasm
            password, versions = start_kasm(start_display, private, display, auth, web, scale)
            packages = ()
        else:
            password = secrets.token_hex(4)
            secret = private/'pwd'
            secret.write_bytes(subprocess.check_output(['tigervncpasswd', '-f'], input=(password+'\n').encode()))
            vnc = port()
            while web == vnc:
                vnc = port()
            server = start_peer(start, start_display, peer, display, auth, secret, vnc, scale)
            bridge = start(['/usr/bin/websockify', '--web=/usr/share/novnc', f'127.0.0.1:{web}', f'127.0.0.1:{vnc}'])
            time.sleep(1)
            assert server.poll() is None and bridge.poll() is None
            versions = {}
            packages = ('novnc', 'websockify', *(['tigervnc-standalone-server'] if peer == 'tiger' else ['x11vnc', 'xvfb']))
        if args.xfce:
            from peer_desktop import PACKAGES, start_desktop
            desktop_running, desktop_env = start_desktop(start, private/'xfce', display, auth, scale)
            packages += PACKAGES
        if use_browser:
            chrome_lists(stack, start, private, base, session, display, auth, args.tab, executable,
                         args.sidebar, args.large_window, args.row_height or 36, args.cards, scale, args.trace_pointer, args.feed, args.check_cursor, args.changing_title, args.two_axis,
                         args.disable_smooth_scrolling, args.floating_bar, peer, args.web_input, args.matched_pane,
                         local_guest=args.local_guest, desktop_env=desktop_env,
                         queue_guest=meter.queue_guest if meter else None)
        else:
            app = [sys.executable, __file__, '--show-grid' if args.grid else '--list']
            start(app + [base/f'{peer}-scroll.txt'], LD_LIBRARY_PATH=str(ROOT/'.local/compat/usr/lib/x86_64-linux-gnu'),
                  QT_QUICK_BACKEND='software', QT_QPA_PLATFORM='xcb', QT_SCALE_FACTOR=str(scale), DISPLAY=display, XAUTHORITY=auth)
            start(app + [base/'luma-scroll.txt'], QT_QUICK_BACKEND='software', QT_QPA_PLATFORM='wayland', XDG_RUNTIME_DIR=session['runtime'],
                  WAYLAND_DISPLAY=session['wayland_display'])
        driver = stack.enter_context(sync_playwright())
        browser = driver.chromium.launch(executable_path=os.environ.get('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                         chromium_sandbox=True)
        stack.callback(browser.close)
        results = {}
        endpoints = [(peer, web, '/websockify', password), ('luma', urlsplit(url).port, '/websocket', None)]
        if args.luma_first:
            endpoints.reverse()
        if packages:
            query = subprocess.run(['dpkg-query', '-W', *packages], stdout=subprocess.PIPE, text=True, check=True)
            versions.update(line.split('\t') for line in query.stdout.splitlines())
        reference = None
        for name, target, path, pw in endpoints:
            guest = meter.guest(name, start) if meter else nullcontext()
            with guest, closing(FaultProxy(target, delay=.045, bits_per_second=args.mbps * 1_000_000,
                                           path=path, backpressure=args.matched_pane)) as proxy:
                kasm = name == 'kasm'
                http_auth = kasm or name == 'wayvnc'
                credentials = dict(username='benchmark', password=pw, origin=proxy.url('').rstrip('/')) if http_auth else None
                if name == 'wayvnc':
                    # Keep the HTTP credential out of the RFB client and URL.
                    pw = ''
                page = browser.new_page(viewport=dict(width=1120, height=704 if kasm else 800),
                                        device_scale_factor=scale, http_credentials=credentials)
                control = None
                if args.trace_frames and name == 'luma':
                    from control_client import ControlClient
                    control = stack.enter_context(ControlClient(session['runtime']))
                results[name], canvas, point = measure(
                    page, proxy, url, pw, base/f'{name}.png', use_browser, args.tab, args.sidebar, args.grid, control,
                    base/'process.log' if args.trace_pointer and name == 'luma' else None,
                    cards=args.cards, scale=scale, from_dock=args.from_dock, check_cards=args.check_card_repaint,
                    minute_rollover=args.minute_rollover, floating_bar=args.floating_bar,
                    trace_images=args.trace_images and name == 'luma', feed=args.feed, line_wheel=args.line_wheel,
                    resume_wheel=args.resume_wheel, stall_wheel=args.stall_wheel, delay_tail=args.delay_tail, steps=steps, matched_pane=args.matched_pane,
                    kasm=kasm, pixel_notch=args.pixel_notch, novnc_quality=args.novnc_quality,
                    scroll_clock=args.scroll_clock,
                    record_line_setup=name == 'luma' and track_line_setup(args))
                if name != 'luma' and not kasm:
                    actual = page.evaluate('window.client.qualityLevel')
                    if args.novnc_quality is not None:
                        assert actual == args.novnc_quality, (actual, args.novnc_quality)
                    results[name]['novnc_quality'] = actual
                if control:
                    timeline = json.loads((base/'luma.timeline.json').read_text())
                    log = exporter_log.read_text()
                    if args.memory_trace:
                        assert 'capture ' in log and 'send ' in log, 'missing in-memory delivery trace'
                        results[name]['trace_storage'] = 'memfd'
                    markers = ('capture ', 'refresh_ms ', 'damage ', 'pull_ms ', 'encode_start ',
                               'encode_end ', 'send ', 'sparse ', 'refine ', 'split-hd ', 'shared-hd ', 'prepare-hd-copy')
                    (base/'luma.capture.log').write_text(''.join(
                        line for line in log.splitlines(True) if line.startswith(markers)))
                    results[name]['timing']['q1_copy_to_capture_ms'] = copy_capture_gaps(timeline, log, 1)
                    results[name]['timing']['q3_copy_to_capture_ms'] = copy_capture_gaps(timeline, log)
                    results[name]['timing']['capture_to_send'] = summarize_capture(timeline, log)
                    if args.floating_bar:
                        results[name]['split_hd'] = sum(line.startswith('split-hd ') for line in log.splitlines())
                        results[name]['shared_hd'] = sum(line.startswith('shared-hd ') for line in log.splitlines())
                    if args.minute_rollover:
                        results[name]['panel_rollover'] = panel_rollover(timeline, log)
                if args.check_cursor and name == 'luma':
                    box = canvas.bounding_box()
                    shapes = results[name]['cursors'] = []
                    for dx, shape in [(50, 'pointer'), (150, 'text'), (250, 'default')]:
                        page.mouse.move(box['x'] + point[0] - args.sidebar - 120 + dx,
                                        box['y'] + point[1] - 166)
                        page.wait_for_function('''expected =>
                            getComputedStyle(document.querySelector('#desktop canvas')).cursor === expected''',
                            arg=shape, timeout=3500)
                        shapes.append(shape)
                    page.mouse.move(box['x'] + point[0], box['y'] + point[1])
                if args.check_webp and name == 'luma':
                    log = exporter_log.read_text()
                    sizes = re.findall(r'^dense \d+ \d+ (\d+) 1$', log, re.M)
                    assert sizes, 'no lossless WebP rectangle sent'
                    results[name]['webp_bytes'] = list(map(int, sizes))
                    tiles = re.findall(r'^text (\d+) (\d+) 1$', log, re.M)
                    results[name]['text_webp'] = [dict(tiles=int(n), bytes=int(size)) for n, size in tiles]
                    if args.check_text_webp:
                        assert tiles, 'no lossless WebP text tiles sent'
                if args.from_dock:
                    results[name]['from_dock'] = True
                    if name == 'luma':
                        log = exporter_log.read_text()
                        results[name]['quality_levels'] = re.findall(r'Using image quality level ([0-9]) ', log)
                        if args.verify_adaptive_wheel:
                            results[name]['viewer_qualities'] = page.evaluate('window.wireQualities ?? []')
                            if track_line_setup(args):
                                results[name]['line_modes'] = exporter_modes(log)
                results[name]['network'] = dict(mbps=args.mbps, rtt_ms=90)
                results[name]['browser_version'] = browser.version
                if name == 'luma':
                    results[name]['core'] = session['compositor_build']['sha256']
                else:
                    results[name]['packages'] = versions
                if args.xfce or peer == 'wayvnc':
                    desktop_running()
                    results[name]['peer_desktop'] = 'Sway' if peer == 'wayvnc' else 'Xfce'
                results[name]['order'] = len(results)
                results[name]['scale'] = scale
                if args.scroll_cycles != 1:
                    results[name]['scroll_cycles'] = args.scroll_cycles
                results[name]['sidebar_px'] = args.sidebar
                if args.floating_bar:
                    results[name]['floating_bar'] = True
                if use_browser:
                    results[name]['guest_browser'] = (base/'browser.txt').read_text().strip()
                    results[name]['guest_background'] = 'disabled' if args.local_guest else 'default'
                    ratio = float((base/f'{name}-scroll.ratio').read_text())
                    assert ratio == scale, (name, ratio, scale)
                    results[name]['page_dpr'] = ratio
                    if args.matched_pane:
                        size = json.loads((base/f'{name}-scroll.pane').read_bytes())
                        assert size[:2] == [848, 436] and size[3] == 436 and size[5] is True, (name, size)
                        results[name]['scroll_pane'] = size[:5]
                    if args.changing_title:
                        results[name]['changing_title'] = True
                    if args.cards:
                        results[name]['cards'] = True
                    else:
                        results[name]['row_height'] = args.row_height or 36
                    results[name]['requested_window'] = [1080, 640] if args.large_window else [720, 500]
                positions = [float(v) for v in (base/f'{name}-scroll.txt').read_text().splitlines()]
                assert positions and min(positions) < max(positions)
                if args.grid:
                    expected = [48 * (20 - abs(20 - i % 40)) for i in range(1, 121)]
                    assert positions == expected, (name, positions)
                    results[name]['grid'] = True
                if use_browser:
                    results[name]['offset'] = positions[-1] - positions[0]
                    if args.trace_pointer:
                        wheel = json.loads((base/f'{name}-scroll.wheel').read_bytes())
                        if args.trace_reversals or (args.chrome and args.from_dock and not args.feed):
                            results[name]['disable_smooth_scrolling'] = args.disable_smooth_scrolling
                            results[name]['wheel_segments'] = wheel_segments(wheel)
                            samples = page_samples(base/f'{name}-scroll.txt')
                            results[name]["excursions"] = wheel_excursions(wheel, samples)
                            (base/f'{name}-positions.json').write_text(json.dumps(samples) + '\n')
                        (base/f'{name}-wheel.json').write_text(json.dumps(wheel) + '\n')
                        assert wheel and all(mode == 0 for _, mode, _ in wheel), wheel
                        results[name]['page_wheel'] = dict(count=len(wheel), total=sum(row[2] for row in wheel),
                            distance=sum(abs(row[2]) for row in wheel))
                elif reference is None:
                    reference = positions
                else:
                    assert positions == reference, 'the lists did not receive identical scroll steps'
                results[name].update(scroll_events=len(positions), span=max(positions)-min(positions))
                if peer == 'wayvnc':
                    record_wheel(base, name, results[name], args.wayvnc_scroll_factor)
                if args.idle:
                    connection = proxy.latest()
                    if name == "luma":
                        results[name]["pull_only"] = page.locator("#continuous-updates-control").evaluate("c => c.hidden")
                    results[name]['idle'] = idle_scroll(
                        canvas, point, base/f'{name}-scroll.txt', positions[-1], connection, control, 50 if args.pixel_notch else 60)
                    assert proxy.latest() is connection
                if args.web_input:
                    from peer_input import measure_input
                    # Finish the common workload before the Luma-only diagnostics.
                    # Keep a previous wheel's refinement out of the key timings.
                    connection = proxy.latest()
                    page.wait_for_timeout(2000)
                    results[name]['web_input'] = measure_input(page, canvas, point, args.sidebar)
                    assert proxy.latest() is connection
                    box = canvas.bounding_box()
                    page.mouse.move(box['x'] + point[0], box['y'] + point[1])
                if meter:
                    results[name]['idle_resources'] = meter.measure(name, page, proxy, base/f'{name}.idle.json')
                if use_browser and name == 'luma':
                    if args.check_dense_reuse:
                        log = exporter_log
                        cursor = log.stat().st_size
                        repeat = canvas.evaluate("""async (c,[x,y]) => {
                            const rect = c.getBoundingClientRect(), ctx = c.getContext('2d');
                            const read = () => new Uint32Array(ctx.getImageData(
                                (x-100)*2,(y-110)*2,1040,520).data.buffer);
                            const initial = read();
                            const same = () => read().every((value,i) => value === initial[i]);
                            const wait = ms => new Promise(resolve => setTimeout(resolve,ms));
                            // The Dock sweep can extend the first snapshot
                            // below the page. Repeat twice inside Chrome.
                            const rounds = [];
                            for (let round=0; round<2; round++) {
                                let moved = false, release;
                                for (let i=0; i<40; i++) {
                                    if (i === 39) release = performance.now();
                                    c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, clientX:rect.left+x,
                                        clientY:rect.top+y, deltaY:i<20 ? 60 : -60}));
                                    if (i === 20) moved = !same();
                                    await wait(40);
                                }
                                let firstExact = null;
                                while (performance.now() - release < 2500) {
                                    if (same()) {
                                        firstExact = Math.round(performance.now() - release);
                                        break;
                                    }
                                    await wait(40);
                                }
                                await wait(Math.max(0, release+2500-performance.now()));
                                rounds.push({moved, firstExact, exact:same()});
                            }
                            return {rounds};
                        }""", point)
                        repeat['dense'] = [line for line in log.read_bytes()[cursor:].decode().splitlines()
                                           if line.startswith('dense ')]
                        (base/'dense-reuse.json').write_text(json.dumps(repeat)+'\n')
                        assert all(row['moved'] and row['exact'] for row in repeat['rounds']), repeat
                        assert any(line.endswith(' 0 1') for line in repeat['dense']), repeat
                        results[name]['dense_reuse'] = repeat
                    # A single sub-notch movement must reach an unmodified
                    # Wayland browser without accumulating a full wheel step.
                    # CDP injects physical wheel pixels. Verify the viewer's
                    # actual DOM deltas before judging Chrome's CSS offsets.
                    canvas.evaluate("""c => {
                        window.testWheelDeltas = [];
                        c.addEventListener('wheel', e => window.testWheelDeltas.push(e.deltaY), true);
                    }""")
                    offsets = []
                    for delta in (12, -12):
                        page.mouse.wheel(0, delta * scale)
                        page.wait_for_timeout(900)
                        current = (base/'luma-scroll.txt').read_text().splitlines()
                        offsets.append(float(current[-1]) - positions[-1])
                    observed = page.evaluate('window.testWheelDeltas.splice(0)')
                    assert observed == [12, -12], observed
                    results[name]['wheel_dom_deltas'] = observed
                    print('small scroll offsets', offsets, flush=True)
                    assert abs(offsets[0] - 12) <= 1 and abs(offsets[1]) <= 1, offsets
                    results[name]['small_scroll_offsets'] = offsets
                    fractional = []
                    for delta in (0.25, -0.25):
                        for _ in range(48):
                            page.mouse.wheel(0, delta * scale)
                        page.wait_for_timeout(900)
                        current = (base/'luma-scroll.txt').read_text().splitlines()
                        fractional.append(float(current[-1]) - positions[-1])
                    observed = page.evaluate('window.testWheelDeltas.splice(0)')
                    assert sum(v for v in observed if v > 0) == 12 and sum(observed) == 0, observed
                    assert abs(fractional[0] - 12) <= 1 and abs(fractional[1]) <= 1, fractional
                    results[name]['fractional_offsets'] = fractional
                    # Dispatch each touchpad burst in one browser task so
                    # automation round trips cannot end the gesture prematurely.
                    for jitter, key in ((0, 'fast_scroll_offsets'), (1, 'fast_drift_offsets')):
                        fast = []
                        for sign in (1, -1):
                            if args.trace_pointer and not jitter:
                                start_byte = (base/'process.log').stat().st_size
                            canvas.evaluate("""(c, [x, y, sign, jitter]) => {
                                const rect = c.getBoundingClientRect();
                                for (const [i, dy] of [8.5, 50, 83.5, 6].entries()) {
                                    c.dispatchEvent(new WheelEvent('wheel', {
                                        bubbles: true, cancelable: true, clientX: rect.left+x+(i%2)*jitter,
                                        clientY: rect.top+y, deltaY: dy*sign
                                    }));
                                }
                            }""", [*point, sign, jitter])
                            page.wait_for_timeout(900)
                            current = (base/'luma-scroll.txt').read_text().splitlines()
                            fast.append(float(current[-1]) - positions[-1])
                            if args.trace_pointer and not jitter:
                                counts = pointer_events(base/'process.log', start_byte)
                                results[name].setdefault('fast_pointer_events', []).append(counts)
                                assert counts == dict(motion=1, axis=5), counts
                        print(key, fast, flush=True)
                        assert abs(fast[0] - 148) <= 1 and abs(fast[1]) <= 1, fast
                        results[name][key] = fast
                    # A one-pixel pointer tremor must not erase subpixel travel.
                    drift = []
                    for sign in (1, -1):
                        canvas.evaluate("""(c, [x, y, sign]) => {
                            const rect = c.getBoundingClientRect();
                            for (let i = 0; i < 48; i++) {
                                c.dispatchEvent(new WheelEvent('wheel', {
                                    bubbles: true, cancelable: true, clientX: rect.left+x+(i%2),
                                    clientY: rect.top+y, deltaY: 0.25*sign
                                }));
                            }
                        }""", [*point, sign])
                        page.wait_for_timeout(900)
                        current = (base/'luma-scroll.txt').read_text().splitlines()
                        drift.append(float(current[-1]) - positions[-1])
                    print('drifting pointer offsets', drift, flush=True)
                    assert abs(drift[0] - 12) <= 1 and abs(drift[1]) <= 1, drift
                    results[name]['drift_offsets'] = drift
                    if args.two_axis:
                        # Isolate the first diagonal sample after the finger timeout.
                        steps = [(24, 0), (16, 12), (16, 72), (70, 12)]
                        travel, expected = [], []
                        left = top = 0
                        for dx, dy in steps + [(-x, -y) for x, y in reversed(steps)]:
                            left += dx
                            top += dy
                            expected.append([left, top])
                            page.mouse.wheel(dx * scale, dy * scale)
                            page.wait_for_timeout(900)
                            x, y = map(float, (base/'luma-scroll.xy').read_text().split())
                            travel.append([x, y - positions[-1]])
                        print('two-axis offsets', travel, flush=True)
                        results[name]['two_axis_offsets'] = travel
                        assert all(abs(a-b) <= 1 for pair, target in zip(travel, expected)
                                   for a, b in zip(pair, target)), travel
                    if args.trace_reversals:
                        results[name]['reversals'] = trace_reversals(canvas, point, base)
                if args.grid and control and args.hd:
                    # Outside the timed sweep, verify one isolated large step.
                    # Require real displacement before comparing with lossless.
                    canvas.evaluate("""(c,[x,y]) => {
                        const r = c.getBoundingClientRect();
                        c.dispatchEvent(new WheelEvent("wheel", {bubbles:true, cancelable:true,
                            clientX:r.left+x, clientY:r.top+y, deltaY:60}));
                    }""", point)
                    page.wait_for_timeout(2000)
                    after = (base/'luma-scroll.txt').read_text().splitlines()
                    assert len(after) == len(positions) + 1 and float(after[-1]) == 48, after[-3:]
                    step = canvas.evaluate(
                        '(c,[x,y,s]) => window.checkPanePixels(c,(x-80)*s,(y-110)*s,520*s,260*s,true)', [*point, scale])
                    (base/'luma.step.json').write_text(json.dumps(step)+'\n')
                    results[name]['isolated_step_diff'] = step['grid_repaint_diff']
                    results[name]['isolated_step_wait_ms'] = step['grid_extra_wait_ms']
                    results[name]['isolated_step_settled_diff'] = step['grid_settled_diff']
                if args.tab and name == 'luma':
                    desktop_id = 'chromium.desktop' if args.chromium else 'google-chrome.desktop'
                    connection = proxy.latest()
                    results[name]['history'] = check_history(page, canvas, point, base)
                    assert proxy.latest() is connection
                    results[name]['tab_switch'] = check_tabs(page, run, desktop_id)
                if name == 'wayvnc':
                    results[name]['sway_windows'] = desktop_running(windows=True)
                elif args.xfce or peer == 'wayvnc':
                    desktop_running()
                page.close()
                print(name, {k: v for k, v in results[name].items() if k not in ('gaps', 'idle', 'onset')}, flush=True)
                (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')
        if args.matched_pane:
            assert results['luma']['scroll_pane'] == results[peer]['scroll_pane'], 'different content geometry'
            for name, row in results.items():
                assert row['scroll_start']['first_change_ms'] >= 89, f'{name} unexpected pre-response paint'
        if args.minute_rollover:
            assert results['luma']['panel_rollover']['captures'], 'no panel capture during the scroll'
        # Keep the sample minimum for both endpoints, but collect the other
        # endpoint even when the first has too few visible changes.
        for name, row in results.items():
            # A late frame can leave a partial row on either endpoint.
            # Preserve both traces before checking the final artwork.
            if args.grid:
                require_grid_ink(row['grid_ink'][-1])
                if name == 'luma':
                    if args.hd:
                        assert not any(row[key] for key in ('isolated_step_diff', 'isolated_step_wait_ms',
                                                           'isolated_step_settled_diff')), 'isolated step failed'
                    assert not row['grid_extra_wait_ms'], f"pane still moving for {row['grid_extra_wait_ms']} ms"
            assert row["changes"] > 5, (name, row["gaps"])
        if use_browser:
            # Native smooth scrolling interpolates different numbers of steps.
            # Both lists must cover comparable distances and return to the start.
            if args.feed:
                assert all(abs(row['offset'] - steps * 120) <= 1 for row in results.values()), results
            else:
                assert all(abs(row['offset']) <= 1 for row in results.values()), results
            if (args.chrome and args.from_dock and args.trace_pointer and not args.feed
                    and (not args.line_wheel or args.scroll_clock == 'paced')):
                expected = [2400, -2400] * (3 * args.scroll_cycles)
                assert results['luma']['wheel_segments'] == expected, results['luma']['wheel_segments']
                if args.scroll_cycles != 1 or args.scroll_clock == 'paced':
                    # Coalescing cannot remove any signed distance on either endpoint.
                    assert results[peer]['wheel_segments'] == expected, results[peer]['wheel_segments']
            assert abs(results[peer]['span'] - results['luma']['span']) <= .05 * results[peer]['span']
        if args.trace_pointer:
            assert results['luma']['page_wheel']['total'] == (steps * 120 if args.feed else 0), results['luma']['page_wheel']
        if args.trace_reversals:
            assert all(not row['total'] for row in results['luma']['reversals']), results['luma']['reversals']
            assert all(abs(row['offset']) <= 1 for row in results['luma']['reversals']), results['luma']['reversals']
        if args.check_refinement is not None:
            assert f'Using image quality level {args.check_refinement} ' in exporter_log.read_text()
            if args.from_dock and args.check_refinement in (0, 1, 3):
                verify_quality_levels(args, results['luma'])
            if args.feed:
                assert all(row['rgbDiff'] > 10000 for row in results.values())
                assert not results['luma']['feed_repaint_diff'], results['luma']
                return
            assert not results['luma']['rgbDiff'], 'HD preview retained changed pixels after returning'
            if args.from_dock:
                assert results['luma']['exact'], 'HD preview changed again after returning'
        # Validate the returned content on a settled canvas even when a
        # viewer queues updates for longer than the 4 s recovery deadline.
        # The earlier deadlines and Luma's strict RGB checks remain separate.
        for name, row in results.items():
            returned = row['after_drain'] if args.pixel_notch else row
            assert returned['changed'] < 520*260*scale*scale*.01, f'{name} return pixels differ: {returned["changed"]}'
            if args.pixel_notch and name == 'luma':
                assert not returned['rgbDiff'], 'Luma changed after the pixel deadline'


if __name__ == '__main__':
    if sys.argv[1:2] == ['--show-grid']:
        show_grid()
    elif sys.argv[1:2] == ['--list']:
        show_list()
    else:
        main()
