#!/usr/bin/python3
"""Round-trip synthetic RFB bytes through the gateway encoder and viewer decoder."""
import base64
import json
from pathlib import Path
import random
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'remote'), str(ROOT/'.local/remote/usr/lib/python3/dist-packages')]
from transport import ImageCache, image_chunks


def block(i):
    return b'\xff\xd8\xff' + i.to_bytes(2, 'big') + b'x' * 260 + b'\xff\xd9'


def check_motion_timing():
    metrics = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))
    excursions = metrics['wheel_excursions'](
        [[1,0,120], [2,0,0], [3,0,240], [5,0,-360], [6,0,120]],
        [[0,10], [2,12], [5,16], [6,9], [8,11]])
    assert excursions == [
        dict(delta=360, events=2, min_px=2, max_px=2),
        dict(delta=-360, events=1, min_px=6, max_px=6),
        dict(delta=120, events=1, min_px=-1, max_px=1)]
    capture = metrics['summarize_capture'](dict(epoch_ms=0, inputs=[10, 100]), """
send 0 0 1 200 -1
capture 20 0 0 100 100 1 0 0 0
refresh_ms 210 215
damage 0 450 0
pull_ms 218 1
pull_ms 219 1
encode_start 220
encode_end 221
send 25 0 2 250 -1
capture 30 0 0 100 100 0 0 0 1
refresh_ms 230 231
damage 0 350 0
pull_ms 233 1
encode_start 234
encode_end 235
send 35 0 3 290 -1
capture 40
damage 900 100 -15
send 45 0 4 310 -1
""")
    assert capture['q0_paint']['first_request'] == dict(
        count=1, before_ms=3, after_ms=2, max_before_ms=3, max_after_ms=2)
    assert 'first_request' not in capture['q0_copy']
    assert capture['q0_paint']['modified_pixels'] == 800
    assert capture['q0_paint']['encoded_bytes'] == 90
    assert capture['q0_copy']['copied_pixels'] == 900
    assert capture['q0_copy']['modified_pixels'] == 100
    gaps = metrics['copy_capture_gaps']
    assert gaps(dict(epoch_ms=100, inputs=[0, 100]), """
capture 105 0 0 2000 960 1 0 0 0
damage 786432 786432 -92
send 110 1 1 300 -1
capture 144 0 0 2000 960 1 0 0 0
damage 786432 1 -92
send 146 3 2 400 -1
capture 180
""", 1) == [34]
    assert gaps(dict(epoch_ms=100, inputs=[0, 100]), """
capture 105 0 0 2000 960 1 0 0 0
damage 786432 786432 -92
send 110 3 1 300 -1
send 112 3 2 301 -1
capture 140 0 0 2000 960 1 0 0 0
damage 786432 786433 -92
send 142 3 3 400 -1
capture 151 0 0 2000 960 1 0 0 0
damage 786432 1 -92
send 155 0 4 450 -1
capture 170 0 0 2000 960 1 0 0 0
damage 786432 1 -92
send 175 3 5 500 -1
capture 210
""") == [30]
    active = metrics['active_scroll_metrics']
    assert active(dict(inputs=[25, 300], changes=[5, 40, 160, 220, 300, 637])) == dict(
        changes=4, active_ms=275, active_gaps_ms=[60, 80, 120], p95_ms=120, longest_ms=120, pauses_over_100_ms=1)
    assert active(dict(inputs=[0, 40], changes=[30, 70])) == dict(
        changes=1, active_ms=40, active_gaps_ms=[], p95_ms=None, longest_ms=None, pauses_over_100_ms=0)
    position = metrics['grid_position_ms']
    moving = dict(ms=50, errors=[12, 1, 15, 10])
    arrived = dict(ms=100, errors=[1.5, 17, 6, 20])
    refined = dict(ms=500, errors=[0, 19, 6, 22])
    assert position([moving, arrived, refined]) == 100
    assert position([arrived, moving, refined]) == 500
    assert position([arrived, dict(ms=400, errors=[1, 1.5, 6, 20])]) is None
    assert position([dict(ms=120, errors=[8, 10, 12, 21])]) is None
    assert position([]) is None
    summarize = metrics['summarize_timeline']
    delivery = metrics['summarize_delivery']
    timeline = dict(inputs=[0, 250, 500, 800], changes=[50, 200, 510, 590, 900],
                    writes=[(100, 128), (420, 256), (850, 512)])
    # Without an explicit pause a slow input dispatch must still count.
    assert summarize(timeline)['active_pauses']['count'] == 2
    frames = [dict(start=100, end=450), dict(start=490, end=530)]
    assert delivery(timeline, frames)['count'] == 2
    assert delivery(timeline, frames)['gaps_200ms'] == [
        dict(start_ms=200, duration_ms=310, updates=2, before_ms=0,
             fragmented_ms=270, between_ms=40, after_ms=0)]
    assert delivery(timeline, [])['gaps_200ms'] == [dict(start_ms=200, duration_ms=310, updates=0)]
    assert delivery(timeline, [dict(start=360, end=450)])['gaps_200ms'] == [
        dict(start_ms=200, duration_ms=310, updates=1, before_ms=160,
             fragmented_ms=90, between_ms=0, after_ms=60)]
    timeline['input_break'] = [250, 500]
    assert delivery(timeline, frames) == dict(count=1, duration_ms=150, gaps_200ms=[], fragmented_ms=100, remaining_ms=50,
        fragmented_by_update_ms=dict(copy_rect=0, other=0, unclassified=100))
    mixed = [dict(start=10, end=110, rectangles=[dict(encoding=7), dict(encoding=1)]),
             dict(start=110, end=170, rectangles=[dict(encoding=7)]),
             dict(start=170, end=230, rectangles=None)]
    assert delivery(timeline, mixed)['fragmented_by_update_ms'] == dict(
        copy_rect=60, other=60, unclassified=30)
    timeline['ticks'] = [0, 50, 70, 200, 510, 590, 900]
    timeline['exports'] = [50, 85, 200, 201, 360]
    report = summarize(timeline)
    assert report['active_pauses']['intervals'][0]['activity'] == {'exports': 2}
    assert report['active_pauses']['longest']['max_tick_ms'] == 130
    assert report['active_pauses']['bytes'] == 128
    assert report['continuous_motion'] == dict(intervals=2, input_ms=550, p95_ms=150,
                                               unchanged_beyond_100ms=160)
    timeline['changes'] = [300, 910]
    assert summarize(timeline)['continuous_motion'] == dict(
        intervals=0, input_ms=550, p95_ms=None, unchanged_beyond_100ms=350)


def check_alignment():
    image = block(12)
    limit = 1024
    cache = ImageCache(2)
    cache.encode(image)
    for cut in range(3, len(image)):
        prefix = b'a' * (limit - cut)
        for tail in (b'', b'tail', b'z' * (limit + cut - len(image))):
            data = prefix + image + tail
            assert image_chunks(data, limit, ImageCache(2)) == (data[:limit], data[limit:])
            chunks = image_chunks(data, limit, cache)
            assert chunks[0] == prefix and chunks[1].startswith(image)
            assert len(chunks) <= 3 and all(0 < len(m) <= limit for m in chunks)
            assert b''.join(chunks) == data
    header = b'\xff\xd8\xff' + b'h'*300
    scan = b'\xff\xda' + b's'*500 + b'\xff\xd9'
    cache.encode(header + scan)
    data = b'a'*600 + header + scan
    chunks = image_chunks(data, limit, cache)
    assert chunks == (data[:600], header + scan)
    assert sum(len(cache.encode(m)) for m in chunks) < 620
    # Even an unfinished scan can reuse its header if the split moves.
    for cut in range(3, len(header) + 2):
        prefix = b'a' * (limit - cut)
        data = prefix + header + scan[:-2]
        chunks = image_chunks(data, limit, cache)
        assert chunks == (prefix, header + scan[:-2])
        assert sum(len(cache.encode(m)) for m in chunks) < len(data) - 290
    data = b'a'*600 + header + scan
    changed = data[:-3] + b'X' + data[-2:]
    assert image_chunks(changed, limit, cache) == (changed[:limit], changed[limit:])
    for data in (b'a' * 2048, b'a' * 900 + image[:-2], image * 3 + b'X' * 500,
                 b'a' * 500 + image[:3] + b'z' * 1024 + image[-2:]):
        assert image_chunks(data, limit, cache) == (data[:limit], data[limit:])


def check_replay():
    replay = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['replay_image_cache']
    image = block(12)
    payload = b'p' + image * 3 + b't'
    messages = [payload[:100], payload[100:400], payload[400:]]
    result = replay(messages, ImageCache)
    assert result['cold_v2_zlib'] < result['cold_v2']
    assert result['cold_v2_aligned'] < result['cold_v2']

    # Repartitioning cannot discard literal bytes or exceed the receiver cap.
    streams = []
    class Recorder:
        def __init__(self, version):
            self.messages = []
            streams.append(self.messages)

        def encode(self, data):
            assert 0 < len(data) <= 16384
            self.messages.append(data)
            return data

    payload += b'x' * 17000 + image[:3] + b'y' * 20000 + image[-2:] + b'tail'
    messages = [payload[i:i+4096] for i in range(0, len(payload), 4096)]
    replay(messages, Recorder)
    assert streams[:3] == [messages] * 3
    assert b''.join(streams[3]) == payload and streams[3][1:4] == [image] * 3


def pixel_frames(version, decoder, jpeg, webp):
    # Exercise the opt-in envelope without changing image dictionary slots.
    import zlib
    from unittest import TestCase
    header = bytes.fromhex('000000010000000000010001000000')
    raw = header + bytes.fromhex('0012345600')
    copy = header + bytes.fromhex('0100120034')
    marker = b'\x40' + raw[15:]
    cache, legacy = ImageCache(version, pixel=True), ImageCache(version)
    trace = decoder(version, pixel=True)
    # Each fixed byte matters. Short, extended and offset packets stay literal.
    near = [raw[:i] + bytes([raw[i] ^ 1]) + raw[i+1:] for i in range(15)]
    frames = []
    saved = 0
    for data in [jpeg + webp, raw, jpeg, copy, webp, raw[:-1], raw + b'\0', b'\0' + raw, *near]:
        packet = cache.encode(data)
        expected = legacy.encode(data)
        if data in (raw, copy):
            assert expected == b'\0' + data
            if version == 3:
                expected = b'\x40' + data[15:]
                assert cache.saved == saved + 14
        assert packet == expected and trace.decode(packet) == data
        assert cache.cursor == legacy.cursor == trace.cursor and cache.slots == legacy.slots
        saved += len(data) - len(packet)
        assert cache.saved == saved
        frames.append((data, packet))

    # A negotiated reader must also accept a legacy literal update.
    assert trace.decode(b'\0' + raw) == raw
    frames.append((raw, b'\0' + raw))
    # The repeat reference is local to one connection and independent
    # of the JPEG/WebP dictionary and any intervening literal packet.
    cache, trace = ImageCache(version, pixel=2), decoder(version, pixel=2)
    repeats = []
    for data in [raw, raw, jpeg, b'short', raw, copy, copy, jpeg, copy, raw, raw]:
        expected = cache.encode(data)
        if data in (raw, copy):
            prev = next((value for value, _ in reversed(repeats) if value in (raw, copy)), None)
            target = b'\x41' if prev == data else b'\x40' + data[15:]
            assert expected == (target if version == 3 else b'\0' + data)
        assert trace.decode(expected) == data
        repeats.append((data, expected))
    if version == 3:
        for i in range(15, 20):
            changed = raw[:i] + bytes([raw[i] ^ 1]) + raw[i+1:]
            for packet in [b'\x40' + changed[15:], b'\x41']:
                assert cache.encode(changed) == packet and trace.decode(packet) == changed
                repeats.append((changed, packet))
        with TestCase().assertRaises(AssertionError):
            trace.decode(b'\x41\x00')
        legacy_trace = decoder(3, pixel=1)
        assert legacy_trace.decode(marker) == raw
        with TestCase().assertRaises(AssertionError):
            legacy_trace.decode(b'\x41')
    invalid = [(False, marker), (0, b'\x41'), (1, b'\x41'), (2, b'\x41'), (2, b'\x41\x00')]
    if version == 3:
        invalid.extend([(True, marker[:-1]), (True, marker + b'\0'), (True, b'\x80' + zlib.compress(marker))])
    else:
        invalid.append((True, marker))
    for enabled, packet in invalid:
        reader = decoder(version, pixel=enabled)
        with TestCase().assertRaises(AssertionError):
            reader.decode(packet)
    return frames, invalid, repeats


def verify(version):
    cache = ImageCache(version)
    rng = random.Random(42)
    messages = [b'RFB 003.008\n', block(0), block(0), b'prefix' + block(0) + block(1) + block(0) + b'tail',
                block(2)[:80], block(2)[80:], block(3) * 60, block(4) * 60,
                b'\xff\xd8\xff' + b'a' * 16379 + b'\xff\xd9']
    for i in range(1100):
        messages.append(rng.randbytes(i % 47) + block(i) + block(i) + block(max(0, i-512)))
    header = b'\xff\xd8\xff' + b't' * 600
    first = header + b'\xff\xda' + b'a' * 300 + b'\xff\xd9'
    second = header + b'\xff\xda' + b'b' * 300 + b'\xff\xd9'
    pair = len(messages)
    messages.extend([first, second, first, block(7) * 31 + first, block(8) * 30 + second])
    # A message boundary after the scan marker must not prevent header reuse.
    partial = len(messages)
    messages.extend([first[:-2], first[-2:], second[:len(header)+2], second[len(header)+2:]])
    cuts = len(messages)
    for cut in range(1, len(second)):
        messages.extend([b'prefix' + second[:cut], second[cut:] + b'tail'])
    messages.extend([block(0), block(0), rng.randbytes(16384)])
    dimensions = len(messages)
    prefix = b'\xff\xd8\xff' + b'q' * 120 + b'\xff\xc0\x00\x11\x08'
    tables = b'h' * 432
    def tile(height, size):
        return prefix + height.to_bytes(2, 'big') + b'\x01\x00' + tables + b'\xff\xda' + b'z' * size + b'\xff\xd9'
    messages.extend([tile(10, 300), tile(11, 300), tile(12, 123), tile(13, 124),
                     tile(14, 300)[:-2], block(7)*29 + tile(15, 300), block(8)*30 + tile(16, 300)])
    if version >= 2:
        for cut in range(3, len(prefix) + 4 + len(tables) + 2):
            split_cache = ImageCache(version)
            split_cache.encode(tile(10, 300))
            pad = b'p' * (1024 - cut)
            data = pad + tile(cut, 300)[:-4] + cut.to_bytes(2, 'big') + b'\xff\xd9' + b'a' * 180
            chunks = image_chunks(data, 1024, split_cache)
            assert chunks[0] == pad and len(chunks) == 3
            assert b''.join(chunks) == data and max(map(len, chunks)) <= 1024
            assert sum(len(split_cache.encode(m)) for m in chunks) < len(data) - 540
            messages.extend(chunks)
    messages.extend(tile(i, i % 400) for i in range(1100))
    # The transport treats WEBP payloads as opaque, including embedded
    # JPEG markers. A malformed length or split RIFF must stay lossless.
    payload = b'WEBPVP8L' + block(9) + rng.randbytes(512)
    webp = b'RIFF' + len(payload).to_bytes(4, 'little') + payload
    webp_pair = len(messages)
    messages.extend([webp, webp, first + webp + second, webp * 3,
                     webp[:-1] + b'x', webp[:13], webp[13:],
                     b'RIFF' + bytes([255])*4 + payload + webp, b'RIFF' + webp])
    strip = tile(48, 636)
    # Rotate all slots while a changing suffix keeps reusing one prefix.
    messages.extend(strip[:-4] + i.to_bytes(2, "big") + strip[-2:] for i in range(520))
    strips = len(messages)
    changed = strip[:-3] + b'X' + strip[-2:]
    messages.extend([strip, changed, strip, tile(49, 636), tile(48, 635),
                     block(9)*28 + strip, block(9)*29 + strip])
    if version >= 2:
        aligned = ImageCache(version)
        aligned.encode(strip)
        pad = b'p' * 900
        assert image_chunks(pad + strip, 1536, aligned) == (pad, strip)
    # The changing middle shifts repeated columns, including a final
    # exactly 128-byte block. Exhaust spare commands in a packed message.
    marker = b'\xff\x00'
    columns = (marker + b'c'*254)*4 + marker + b'd'*124 + b'\xff\xd9'
    row = strip[:-128] + b'f'*256 + columns
    shifted = strip[:-128] + b'f'*263 + columns
    messages.extend([row, shifted, row, row*4, block(9)*27 + shifted,
                     row[:-4] + row[-3:], strip[:-128] + b'f'*256 + columns[:-2] + columns])
    if version >= 2:
        aligned.encode(row)
        assert image_chunks(pad + row, len(row), aligned) == (pad, row)
        # New thumbnails share the JPEG tables, but their scans must
        # not evict each other as a result of splitting every landmark.
        thumbnails = ImageCache(version)
        trace = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['ImageTraceDecoder'](version)
        samples = [row[:600] + bytes([i]) + row[601:-3] + bytes([i]) + row[-2:] for i in range(100)]
        for sample in samples:
            assert trace.decode(thumbnails.encode(sample)) == sample
        assert image_chunks(pad + samples[0], len(row), thumbnails) == (pad, samples[0])
        for sample in samples:
            repeat = thumbnails.encode(sample)
            assert len(repeat) == 21
            assert trace.decode(repeat) == sample
    frames = [cache.encode(m) for m in messages]
    assert len(frames[webp_pair+1]) == 5 and len(frames[webp_pair+3]) == 13
    wire_frames = frames
    if version == 3:
        import zlib
        assert any(frame[0] == 128 for frame in frames)
        frames = [zlib.decompress(f[1:]) if f[0] == 128 else f for f in wire_frames]
        legacy = ImageCache(2)
        for message, packet, wire in zip(messages, frames, wire_frames):
            assert legacy.encode(message) == packet
            if packet != wire:
                assert len(packet) >= 1024 and len(wire) <= len(packet) - 64
        # No extra compression for raw lossless data or incompressible scans.
        raw = b'R' * 16384
        fresh = ImageCache(3)
        assert fresh.encode(raw) == b'\0' + raw
        noisy = b'\xff\xd8\xff' + rng.randbytes(12000) + b'\xff\xd9'
        assert fresh.encode(noisy)[0] != 128
        mixed = ImageCache(3)
        reader = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['ImageTraceDecoder'](3)
        for i, enabled in enumerate((True, False, True)):
            mixed.compress = enabled
            pixels = block(i) + block(99) + b' ' * 4096
            encoded = mixed.encode(pixels)
            assert (encoded[0] == 128) == enabled
            assert reader.decode(encoded) == pixels
    if version >= 2:
        assert [packet[0] for packet in frames[strips:strips+7]] == [4, 4, 4, 3, 3, 32, 32]
        assert [p[0] for p in frames[-7:]] == [9, 9, 9, 32, 32, 8, 9]
        assert len(frames[-6]) == 41 + 263
        assert len(frames[strips+1]) == 21 + 128
        assert len(frames[strips+2]) == 21
        assert len(frames[dimensions+1]) == 17
        assert len(frames[dimensions+2]) == 13 + 127
        assert frames[dimensions+3][0] == 3
        assert len(frames[dimensions+4]) == 13 + 302
        assert frames[dimensions+5][0] == frames[dimensions+6][0] == 32
    else:
        assert len(frames[dimensions+1]) == 9 + len(prefix) + 4 + len(tables)
    trace_type = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['ImageTraceDecoder']
    trace = trace_type(version)
    assert [trace.decode(frame) for frame in wire_frames] == messages
    assert trace.webp_references == 7 and trace.webp_reused_bytes == 7 * len(webp)
    assert len(frames[2]) == 5 and len(frames[dimensions-3]) > 256 and len(frames[dimensions-2]) == 5
    assert len(frames[pair+1]) == 9 + len(second) - len(header)
    assert len(frames[pair+2]) == 9
    assert frames[pair+3][0] == frames[pair+4][0] == 32
    assert len(frames[partial]) == 5 + len(first) - 2 - len(header)
    assert len(frames[partial+2]) == 7
    for cut in range(1, len(second)):
        encoded = frames[cuts + 2 * (cut - 1)]
        # A truncated scan marker must remain literal.
        assert encoded[0] == int(cut >= len(header) + 2)
    assert cache.saved == sum(map(len, messages)) - sum(map(len, wire_frames)) > 0
    viewer = (ROOT/'remote/viewer.js').read_text()
    start = viewer.index('function installImageCache(')
    negotiate = viewer.index('function imageCacheParameters(')
    decoder = viewer[negotiate:viewer.index('\n}', start)+2]
    for marker in ('const RECOVERED_RFB_ROUND_TRIP_MS =', 'const HD_SCROLL_BITS_PER_MS =',
                   'const HD_REFINE_DEADLINE_MS =', 'const HD_PRESSURE_HOLD_MS =',
                   'const HD_RECOVERY_GUARD_MS =', 'const HD_PAINT_PAIR_MS =',
                   'const mouseButtonBits =', 'const backMask =', 'const heldMouseMask ='):
        start = viewer.index(marker)
        decoder += '\n' + viewer[start:viewer.index(';', start)+1]
    start = viewer.index('function fastStandardLink(')
    decoder += '\n' + viewer[start:viewer.index('\n}', start)+2]
    start = viewer.index('function scrollWireQuality(')
    decoder += '\n' + viewer[start:viewer.index('\n}', start)+2]
    start = viewer.index('  trackHDScroll(')
    decoder += '\nconst wheel = {\n' + viewer[start:viewer.index('  previewMotion(', start)] + '};\n'
    start = viewer.index('  finishPreview(')
    decoder += '\nconst finish = {\n' + viewer[start:viewer.index('  endHDScroll(', start)] + '};\n'
    start = viewer.index('  extendLaunchPreview(')
    decoder += '\nconst launch = {\n' + viewer[start:viewer.index('  _handleKeyEvent(', start)] + '};\n'
    start = viewer.index('  _sendMouse(')
    decoder += f"const {{wholePixels, wheelBurst, wheelUnit}} = require({json.dumps(str(ROOT/'remote/wheel-input.js'))});\n"
    decoder += f"const {{sendChord}} = require({json.dumps(str(ROOT/'remote/shortcuts.js'))});\n"
    decoder += f"const {{ViewerKeyGuard}} = require({json.dumps(str(ROOT/'remote/text-input.js'))});\n"
    wheel = viewer.index('  _handleWheel(event)')
    mouse = viewer.index('  _handleMouse(event)')
    release = viewer.index('  clearPendingMouseMove() {')
    decoder += '''
function clientToElement(x, y) { return {x, y}; }
class PointerProbe extends class {
  _gestures = {};
  _normalMsg() {
    const complete = this._framebufferUpdate();
    if (complete && !this._enabledContinuousUpdates) this.requests++;
    return complete;
  }
  _framebufferUpdate() { return !this.fragment; }
  _handleDataRect() { return this.rectComplete; }
  _handleRect() { this.paint.push("tight"); return this.rectComplete; }
  _handleMouse(e) { this.fallbackMouse = true; this.handledMouse = e; }
  _handleWheel(e) { this.notch = e.deltaY; this.notches?.push(e.deltaY); }
  _sendMouse(...args) { this.sent = args; }
} {
''' + viewer[viewer.index('  trackMouseCapture() {'):viewer.index('  _connect() {')] + viewer[
        viewer.index('  get touchInputInProgress()'):viewer.index('  get inputInProgress()')] + viewer[
        viewer.index('  previewMotion('):wheel] + viewer[
        viewer.index('  _normalMsg() {'):viewer.index('  _resize(width, height) {')] + viewer[
        viewer.index('  requestInputFrame() {'):viewer.index('  trackHDScroll(', mouse)] + viewer[
        wheel:viewer.index('  // On constrained links', start)] + viewer[
        release:viewer.index('  _sendEncodings(', release)] + '}\n'
    decoder += '''class ResizeProbe extends PointerProbe {
  _sendEncodings(marker) { this.marker = marker; }
  invalidateFrameCoverage() { this.invalidated = true; }
''' + viewer[viewer.index('  requestHealthFrame() {'):viewer.index('  invalidateFrameCoverage(width, height) {')] + '}\n'
    decoder += '''class KeyProbe extends class {
  _handleKeyEvent(symbol, code, down) { this.events.push([code,down]); }
} {
  inputConnected() { return true; }
  requestInputFrame() {}
  resumeViewportResize() {}
  extendLaunchPreview() {}
''' + viewer[
        viewer.index('  _handleKeyEvent('):viewer.index('  get touchInputInProgress()')] + viewer[
        viewer.index('  _sendEncodings(', release):viewer.index('\n}', release)] + '}\n'
    test = """
const assert = require('node:assert/strict');
const LUMA_STRIP = 0x4c535452, LUMA_CURSOR = 0x4c435552, LUMA_WEBP = 0x4c574250, LUMA_DENSE = 0x4c444e53;
const SUPPORTED_MESSAGES = -131071;
{
  const bytes = new Uint8Array(25);
  const header = new DataView(bytes.buffer);
  header.setUint32(0,0x52494646);
  header.setUint32(4,17,true);
  header.setUint32(8,0x57454250);
  header.setUint32(12,0x5650384c);
  bytes[20] = 0x2f;
  const paint = [];
  let size = 0;
  const probe = Object.assign(new PointerProbe(), {
    _fbWidth:2, _fbHeight:2, health:{limits:{lossless_webp:true}},
    _FBU:{encoding:LUMA_DENSE,x:0,y:0,width:1,height:1},
    _sock:{rQwait:()=>false,rQshift32:()=>size,rQshiftBytes:()=>bytes},
    _display:{imageRect(x,y,w,h,type,data){paint.push([...data]);}},
    _fail(reason){throw Error(reason);}
  });
  assert.throws(()=>probe._handleRect(),/Missing dense/);
  size = bytes.length;
  assert.ok(probe._handleRect());
  probe._FBU.encoding = LUMA_WEBP;
  bytes[16] = 9;
  assert.ok(probe._handleRect());
  size = 0;
  assert.throws(()=>probe._handleRect(),/Invalid WebP/);
  probe._FBU.encoding = LUMA_DENSE;
  assert.ok(probe._handleRect());
  assert.deepEqual(paint[2],paint[0]);
  assert.notDeepEqual(paint[2],paint[1]);
  probe._FBU.width = 2;
  assert.throws(()=>probe._handleRect(),/Invalid lossless/);
}
{
  const paint = [];
  let op = 2;
  const probe = Object.assign(new PointerProbe(), {
    paint, _fbWidth:2, _fbHeight:240, health:{limits:{dock_cache:true}},
    dockStrip:{width:2,data:Uint8Array.of(0,0,0,0,5,6,7,255)},
    _FBU:{encoding:LUMA_STRIP,x:1,y:0,width:1,height:1},
    _sock:{rQwait:()=>false,rQshift8:()=>op},
    _display:{blitImage(x,y,w,h,pixels){paint.push([...pixels]);}}
  });
  assert.equal(probe._handleRect(),true);
  assert.deepEqual(paint,[]);
  probe._FBU.encoding = 7;
  probe.rectComplete = false;
  assert.equal(probe._handleRect(),false);
  probe.rectComplete = true;
  assert.equal(probe._handleRect(),true);
  assert.deepEqual(paint,[[5,6,7,255],"tight","tight"]);
  op = 1;
  probe._FBU.encoding = LUMA_STRIP;
  assert.equal(probe._handleRect(),true);
  assert.deepEqual(paint[3],[5,6,7,255]);
}
let now = 1000;
let rfb;
const timers = new Set();
function setTimeout(fn, delay) {
  const timer = {fn, delay};
  timers.add(timer);
  return timer;
}
function clearTimeout(timer) { timers.delete(timer); }
const performance = {now: () => now};
let animationFrame = fn => fn();
function requestAnimationFrame(fn) { animationFrame(fn); }
const NARROW_PULL_BITS_PER_MS = 2500;
const HD_SAMPLE = {bytes:32*1024};
const hd = {checked:true}, SLOW_SCROLL_QUALITY = 3, MEDIUM_SCROLL_QUALITY = 6;
const [rows, pixelRows, invalidPixels, repeats] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
assert.equal(fastStandardLink(50_000_000, 80), true);
assert.equal(fastStandardLink(49_999_999, 1), false);
assert.equal(fastStandardLink(100_000_000, 81), false);
assert.equal(fastStandardLink(100_000_000, undefined), false);
assert.equal(fastStandardLink(null, 5), false);
assert.equal(fastStandardLink(2_000_000, 90), false);
const limits = {constrained_scroll_quality:1};
assert.equal(scrollWireQuality(3, limits, 1500), 1);
assert.equal(scrollWireQuality(3, limits, 2200), 3);
assert.equal(scrollWireQuality(3, limits, Infinity), 3);
assert.equal(scrollWireQuality(3, {}, 1500), 3);
assert.equal(scrollWireQuality(6, limits, 1500), 6);
assert.equal(scrollWireQuality(0, limits, 1500), 0);
const interactive = true;
const document = {hidden:false};
const lowBandwidthPreview = () => !hd.checked;
const STANDARD_SAMPLE = {bytes:12288, ms:32}, SLOW_FRAME_BITS_PER_MS = 7000, SLOW_FRAME_HOLD_MS = 3000;
let pullCount = 0;
const RFB = {messages:{fbUpdateRequest(){ ++pullCount; }}};
for (const previewOnly of [true,false]) {
  const resize = Object.assign(new ResizeProbe(), {
    initialUpdateReceived:true, fullFrameReady:true,
    health:{frameDecoded(){},startLayoutFrame(){return 12345;}},
  });
  const marker = resize.requestOutputFrame(previewOnly);
  assert.equal(resize.marker,true);
  assert.equal(resize.requestOutputFrame(),null);
  assert.equal(pullCount,1);
  assert.equal(resize.fullFrameReady,previewOnly);
  resize._framebufferUpdate();
  assert.equal(marker.startedAt,null);
  marker.boundaryReceived = true;
  resize._framebufferUpdate();
  assert.equal(marker.startedAt,now);
  assert.equal(!!resize.invalidated,!previewOnly);
  assert.equal(marker.deadline,previewOnly ? undefined : 12345);
  assert.equal(pullCount,previewOnly ? 1 : 2);
  pullCount = 0;
}
const stock = Object.assign(new PointerProbe(), {
  inputConnected:()=>true, frameStart:{}, losslessBitsPerMs:1500, health:{limits:{}}
});
assert.equal(stock.requestInputFrame(), false);
assert.equal(pullCount, 0);
stock.frameStart = null;
assert.equal(stock.requestInputFrame(), true);
stock.frameStart = {};
stock.health.limits.recovery_quality = 6;
assert.equal(stock.requestInputFrame(), true);
delete stock.health.limits.recovery_quality;
stock.losslessBitsPerMs = 2500;
assert.equal(stock.requestInputFrame(), true);
stock.losslessBitsPerMs = 1500;
hd.checked = false;
assert.equal(stock.requestInputFrame(), true);
stock.restoreTextTimer = {};
stock.slowFrameUntil = now + 1;
assert.equal(stock.requestInputFrame(), false);
stock.slowFrameUntil = now;
assert.equal(stock.requestInputFrame(), true);
stock.slowFrameUntil = now + 1;
stock.frameStart = null;
assert.equal(stock.requestInputFrame(), true);
hd.checked = true;
assert.equal(pullCount, 6);
for (const [fastWheel, receivedBytes, age, expected, losslessBitsPerMs, scrollTravel, hit, lastFragmentMs] of [
  [true,8191,0,0], [true,8192,119,1], [true,8192,120,0],
  [false,8192,0,0], [false,32768,0,1],
  [false,12287,0,0,4000,180], [false,12288,119,1,4000,180],
  [false,12288,120,0,4000,180], [false,12288,0,0,4000,179],
  [false,12288,0,0,2499,180], [false,12288,0,1,2500,180],
  [false,12288,0,1,1600,180,true,89], [false,12288,0,0,1599,180,true,89],
  [false,12287,0,0,2000,180,true,89], [false,12288,0,0,2000,180,false,89],
  [false,12288,0,0,2000,180,true,90], [false,12288,0,0,2000,179,true,89],
  [false,12288,0,1,6000,180], [false,12288,0,0,6001,180],
]) {
  let requests = 0;
  const probe = Object.assign(new PointerProbe(), {
    fragment:true, _FBU:{rects:1}, frameStart:{time:now,bytes:0},
    health:{receivedBytes,frameFragment(){}}, lastWheelAt:now-age,
    fastWheel, losslessBitsPerMs, scrollTravel, scrollPreviewQuality:SLOW_SCROLL_QUALITY,
    imageReuse:{until:now+(hit ? 1 : 0)}, lastFragmentMs, initRoundTripMs:90,
    requestInputFrame(){ requests++; return true; },
  });
  probe._framebufferUpdate();
  probe._framebufferUpdate();
  assert.equal(requests,expected);
}
// A split lossless text frame can overlap one request for the
// remaining picture. Do not pipeline the final single rectangle.
for (const [rects, receivedBytes, age, expected, overrides = {}] of [
  [2,8192,1499,1], [1,8192,0,0], [2,8191,0,0], [2,8192,1500,0],
  [2,8192,0,0,{continuousUpdatesSupported:true}],
  [2,8192,0,0,{initialPullDeferred:true}],
  [2,8192,0,0,{scrollPreviewQuality:MEDIUM_SCROLL_QUALITY}],
  [2,8192,0,0,{_FBU:{rects:2,encoding:7}}],
]) {
  let requests = 0;
  const probe = Object.assign(new PointerProbe(), {
    fragment:true, _FBU:{rects,encoding:LUMA_WEBP}, frameStart:{time:now,bytes:0},
    health:{receivedBytes,limits:{lossless_webp:true},frameFragment(){}}, lastWheelAt:now-age,
    requestInputFrame(){ requests++; return true; },
  }, overrides);
  probe._framebufferUpdate();
  probe._framebufferUpdate();
  assert.equal(requests,expected);
}
const changes = [];
const standard = Object.assign(new PointerProbe(), {
  health:{receivedBytes:0, frameDecoded(){}}, initialUpdateReceived:true,
  startupBitsPerSecond:100000000, initRoundTripMs:10,
  _sendEncodings() {changes.push(this.standardConstrained);}
});
function transfer(ms, bytes=65536) {
  standard.frameStart = {time:now-ms, bytes:standard.health.receivedBytes};
  standard.health.receivedBytes += bytes;
  standard._framebufferUpdate();
}
standard.observeStandardTransfer(65536, 160, true); // HD uses separate motion controls
hd.checked = false;
standard.standardJPEG = true;
standard.startupBitsPerSecond = 0;
standard.lastWheelAt = now - 120;
transfer(100);
standard.lastWheelAt = now - 119;
transfer(59, 16384);
transfer(100, 16383);
assert.equal(standard.standardScrollUntil, undefined);
transfer(60, 16384);
assert.equal(standard.standardScrollUntil, now + 240);
assert.equal(standard.standardScrollBitsPerMs, 16384 * 8 / 60);
delete standard.standardJPEG;
delete standard.standardScrollUntil;
standard.startupBitsPerSecond = 100000000;
assert.deepEqual(changes, []);
transfer(100, 32767);
assert.deepEqual(changes, []);
transfer(130);
transfer(140);
transfer(6);
transfer(8);
transfer(40);
transfer(7);
transfer(9);
assert.deepEqual(changes, [true]);
standard.initRoundTripMs = 32;
standard.followPointerMotion();
assert.equal(standard.motionUntil, undefined);
standard.initRoundTripMs = 33;
standard.followPointerMotion();
assert.equal(standard.motionUntil, now + 220);
standard.initRoundTripMs = 10;
hd.checked = true;
standard.panelPullUntil = now + 720;
standard.followPointerMotion();
assert.equal(standard.motionUntil, now + 720);
standard.panelPullUntil = now - 1;
hd.checked = false;
delete standard.motionUntil;
transfer(10);
transfer(8);
assert.deepEqual(changes, [true, false]);
standard.followPointerMotion();
assert.equal(standard.motionUntil, now + 220);
hd.checked = true;
// A lossless Dock correction can still be arriving after JPEG expires.
// Never suppress the first pull, fast links or unrelated hover requests.
for (const [rate,age,fragment,expected] of [
  [1000,0,false,1], [1000,0,true,0], [2499,219,true,0],
  [2500,0,true,1], [1000,220,true,1], [1000,Infinity,true,1],
]) {
  let requests = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, health:{check:()=>true},
    losslessBitsPerMs:rate, bottomMoveAt:now-age, scrollPreviewQuality:0,
    frameStart:fragment ? {time:now} : null,
    requestInputFrame(){ requests++; return true; },
  });
  rfb.followPointerMotion();
  assert.equal(requests,expected);
  clearTimeout(rfb.motionTimer);
  rfb = undefined;
}
const FRAMEBUFFER_UPDATE = 0, END_CONTINUOUS_UPDATES = 150;
// A sweep marker and its icon share a pull only when the marker's
// automatic pull ran. A fragmented icon must not consume another header.
for (const [rate, hidden, fragmented, requests] of [
  [1000,false,false,1], [1249,false,true,1], [1250,false,false,2], [1000,true,false,1],
]) {
  let headers = 0;
  const probe = Object.assign(new PointerProbe(), {
    losslessBitsPerMs:rate, requests:0, suspendDesktopPulls:hidden, _FBU:{rects:0},
    _sock:{rQpeek8:()=>0,rQshift8:()=>{headers++;}},
    _framebufferUpdate(){ this.sweepEdge = {}; return true; },
  });
  assert.ok(probe._normalMsg());
  assert.equal(!!probe.foregroundRefreshPending,hidden);
  probe.suspendDesktopPulls = false;
  probe._framebufferUpdate = function() {
    this.sweepEdge = null;
    if (fragmented && !this.frameStart) {
      this.frameStart = {};
      this._FBU.rects = 1;
      return false;
    }
    this.frameStart = null;
    this._FBU.rects = 0;
    return true;
  };
  assert.equal(probe._normalMsg(),!fragmented);
  if (fragmented) assert.ok(probe._normalMsg());
  assert.equal(probe.requests,requests);
  assert.equal(headers,rate < 1250 ? 1 : 0);
  probe._framebufferUpdate = () => true;
  probe._normalMsg();
  assert.equal(probe.requests,requests+1);
}
// An explicit pull during a fragmented narrow menu update replaces
// only that update's automatic pull. The next frame resumes normal pacing.
for (const [level,remaining,continuous,hidden,skip] of [
  [4,1,false,false,true], [4,0,false,false,false], [6,1,false,false,false],
  [4,1,true,false,false], [4,1,false,true,false],
]) {
  const probe = Object.assign(new PointerProbe(), {
    requests:0, inputConnected:()=>true, health:{limits:{recovery_quality:6}},
    frameStart:{}, _FBU:{rects:1}, continuousUpdatesSupported:continuous,
    suspendDesktopPulls:hidden, scrollPreviewQuality:level, panelPullUntil:now+remaining,
    _framebufferUpdate(){ this.frameStart = null; return true; },
  });
  assert.equal(probe.requestInputFrame(),!hidden);
  assert.equal(!!probe.frameStart.pulled,skip);
  probe.suspendDesktopPulls = false;
  assert.ok(probe._normalMsg());
  assert.equal(probe.requests,skip ? 0 : 1);
  assert.ok(probe._normalMsg());
  assert.equal(probe.requests,skip ? 1 : 2);
}
// Only a recently delivered icon should suppress the narrow sweep timer.
// Use wire bytes rather than the larger decoded cache payload.
for (const [rate,bytes,age,sweeping,expected] of [
  [1000,2048,0,true,0], [1249,4096,63,true,0], [1250,4096,0,true,1],
  [1000,2047,0,true,1], [1000,4096,64,true,1], [1000,4096,0,false,1],
]) {
  let requests = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, initialUpdateReceived:true,
    health:{receivedBytes:8192,frameDecoded(){},check:()=>true},
    imageReuse:{wireBytes:bytes+100}, lastWireBytes:100,
    losslessBitsPerMs:rate, bottomMoveAt:now, bottomTravel:96,
    narrowSweep:sweeping, scrollPreviewQuality:MEDIUM_SCROLL_QUALITY,
    requestInputFrame(){ requests++; return true; },
  });
  rfb._framebufferUpdate();
  now += age;
  rfb.followPointerMotion();
  assert.equal(requests,expected);
  clearTimeout(rfb.motionTimer);
  now -= age;
  rfb = undefined;
}
// Check timer spacing independently from the first, immediate request.
for (const [rate,travel,age,constrained,delay,samples] of [
  [4000,32,119,false,64,-1], [4000,32,120,false,32,-1],
  [4000,31,0,false,32,-1], [4000,32,0,false,32,1],
  [1000,0,0,undefined,96], [1249,32,119,true,96], [1250,32,0,true,64],
  [1500,0,0,undefined,32], [1000,32,120,true,32], [1000,32,0,false,32],
]) {
  let requests = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, health:{check:()=>true},
    losslessBitsPerMs:rate, bottomMoveAt:now-age, bottomTravel:travel,
    scrollPreviewQuality:MEDIUM_SCROLL_QUALITY, dockConstrained:constrained, dockSamples:samples,
    requestInputFrame(){ requests++; return true; },
  });
  rfb.followPointerMotion();
  assert.equal(requests,1);
  assert.equal(rfb.motionTimer.delay,delay);
  clearTimeout(rfb.motionTimer);
  rfb = undefined;
}
// Only pace speculative pulls during a narrow panel preview.
for (const [quality, remaining, busy, delay, expected] of [
  [4,1,false,96,1], [4,1,true,96,0], [4,0,true,32,1], [6,1,true,32,1],
]) {
  let requests = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, health:{check:()=>true},
    panelPullUntil:now+remaining, scrollPreviewQuality:quality, frameStart:busy ? {} : null,
    requestInputFrame(){ requests++; return true; },
  });
  rfb.followPointerMotion();
  assert.equal(requests,expected);
  assert.equal(rfb.motionTimer.delay,delay);
  clearTimeout(rfb.motionTimer);
  rfb = undefined;
}
// Standard wheel notches can follow cheap CopyRects at display cadence.
// Large updates, slow transfers and target changes restore normal pacing.
{
  hd.checked = false;
  for (const [bytes, copied, age, slow, fresh, delay] of [
    [4096,1024,119,false,false,16], [4097,1024,0,false,false,32],
    [4096,0,0,false,false,32], [4096,1024,120,false,false,32],
    [4096,1024,0,true,false,32], [4096,1024,0,false,true,32],
    [8192,1024,0,false,false,32],
  ]) {
    const y = {time: now-age};
    if (bytes === 8192) y.copyUntil = now+120;
    rfb = Object.assign(new PointerProbe(), {
      inputConnected:()=>true, _display:{pending:()=>false}, initialUpdateReceived:true,
      health:{receivedBytes:bytes,frameDecoded(){},check:()=>true}, lastWireBytes:0,
      wheelAxes:{y}, copiedPixels:copied, slowFrameUntil:slow ? now+10 : 0,
      requestInputFrame(){ return true; },
    });
    rfb._framebufferUpdate();
    if (fresh) rfb.wheelAxes = {y:{time:now}};
    rfb.followPointerMotion();
    assert.equal(rfb.motionTimer.delay,delay);
    clearTimeout(rfb.motionTimer);
  }
  rfb = undefined;
  hd.checked = true;
}
// Stop speculative pulls only after a full response budget with no
// downlink progress. New bytes or a new gesture reopen the timer path.
for (const [rtt, limit] of [[90,160],[200,264]]) {
  const start = now;
  let count = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, initRoundTripMs:rtt,
    health:{receivedBytes:0,check:()=>true}, pixelCarry:{scrolling:true},
    requestInputFrame(){ count++; return true; },
  });
  function sampleQuietPull(elapsed, expected, age=0) {
    now = start + elapsed;
    rfb.pixelCarry.time = now - age;
    rfb.motionTimer = null;
    rfb.followPointerMotion();
    clearTimeout(rfb.motionTimer);
    assert.equal(count,expected);
  }
  sampleQuietPull(0,1);
  sampleQuietPull(limit-1,2);
  sampleQuietPull(limit,2);
  rfb.health.receivedBytes++;
  sampleQuietPull(limit+10,3);
  sampleQuietPull(2*limit+10,3);
  rfb.pixelCarry = {scrolling:true};
  sampleQuietPull(2*limit+11,4);
  const stop = 3*limit+11;
  sampleQuietPull(stop,4);
  sampleQuietPull(stop+96,4,96);
  hd.checked = false;
  rfb.standardJPEG = true;
  sampleQuietPull(stop+96,5,96);
  sampleQuietPull(stop+112,5,112);
  rfb.frameStart = {};
  sampleQuietPull(stop+210,5,100);
  rfb.frameStart = null;
  sampleQuietPull(stop+226,6,116);
  hd.checked = true;
  rfb = undefined;
  now = start;
}
// HD corrections pause timer pulls while a fragmented or large lossless
// response is fresh. Test both thresholds and handoff to continuous motion.
for (const [bytes, age, fragment, scrolling, quality, requests] of [
  [32767,0,false,false,0,1], [32768,63,false,false,0,0],
  [32768,64,false,false,0,1], [100,0,true,false,0,0],
  [100,120,true,false,0,1], [32768,0,false,true,0,1],
  [32768,0,false,false,6,1]
]) {
  let count = 0;
  rfb = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, _display:{pending:()=>false}, initialUpdateReceived:true,
    health:{receivedBytes:bytes,frameDecoded(){},check:()=>true},
    lastWireBytes:0, pixelCarry:{time:now, scrolling}, scrollPreviewQuality:quality,
    requestInputFrame(){ count++; return true; },
  });
  rfb._framebufferUpdate();
  if (fragment) rfb.frameStart = {time:now};
  now += age;
  rfb.followPointerMotion();
  assert.equal(count,requests);
  clearTimeout(rfb.motionTimer);
  now -= age;
  rfb = undefined;
}
// Standard pixel scrolling is pull-paced only while sufficiently
// large updates are arriving. A new gesture must not inherit old debt.
{
  hd.checked = false;
  const start = now;
  for (const [bytes, age, fragment, fresh, jpeg, requests, wire, copied] of [
    [2048,0,false,false,true,1,2048,32768], [2049,0,false,false,true,0,2049,32768],
    [2048,0,false,false,true,0,2048,0], [2048,0,true,false,true,0,2048,32768],
    [8191,0,false,false,true,1], [8192,63,false,false,true,0],
    [8192,64,false,false,true,1], [8192,65,true,false,true,0],
    [8192,0,false,true,true,1], [8192,0,false,false,false,1],
    [16384,0,false,false,true,1,8191], [16384,0,false,false,true,0,8192],
  ]) {
    let count = 0;
    const probe = Object.assign(new PointerProbe(), {
      inputConnected:()=>true, _display:{pending:()=>false}, initialUpdateReceived:true,
      health:{receivedBytes:1000+bytes,frameDecoded(){},check:()=>true},
      imageReuse:wire ? {wireBytes:1000+wire} : null, lastWireBytes:1000,
      lastUpdateBytes:1000, standardJPEG:jpeg, pixelCarry:{scrolling:true,time:now},
      requestInputFrame(){ count++; return true; },
    });
    rfb = probe;
    if (copied !== undefined) {
      probe.pixelCarry.lastLargeUpdate = now;
      probe.copiedPixels = copied;
    }
    probe._framebufferUpdate();
    now += age;
    if (fresh) probe.pixelCarry = {scrolling:true,time:now};
    if (fragment) probe.frameStart = {time:now};
    probe.followPointerMotion();
    assert.equal(count,requests);
    clearTimeout(probe.motionTimer);
    now = start;
  }
  rfb = undefined;
  hd.checked = true;
}
const encodings = {encodingCopyRect:1, encodingTight:7, pseudoEncodingQualityLevel0:-32};
// Replay a large HD repaint on a busy 5 Mbps link. The pressure signal
// comes from the wire, not the much larger cache-expanded RFB stream.
{
  const original = {now,rfb,pullCount};
  const capabilities = {recovery_quality:6, fast_scroll_quality:0, constrained_scroll_quality:1};
  const probe = (wireBytes, elapsed, overrides={}) => Object.assign(new PointerProbe(), wheel, {
    _fbWidth:1440, _fbHeight:1080, _fbDepth:24, _FBU:{rects:2,encoding:7},
    inputConnected:()=>true, transportConnected:true, fullFrameReady:true,
    health:{limits:capabilities, receivedBytes:500000, frameFragment(){}},
    imageReuse:{wireBytes:wireBytes+1000}, fragment:true, initialUpdateReceived:true,
    frameStart:{time:now-elapsed, bytes:0, wire:1000},
    _sendEncodings:KeyProbe.prototype._sendEncodings, ...overrides
  });
  const levels = [];
  RFB.messages.clientEncodings = (_, values) => {
    const value = values.find(v => v >= -32 && v <= -23);
    levels.push(value === undefined ? null : value+32);
  };
  // A fast link can still spend several frame intervals on a single
  // lossless update. Only a recent, expensive transfer warrants starting
  // the next gesture in quality 6. A cache hit is not a large transfer.
  for (const [bytes,elapsed,overrides,age,delta,expected] of [
    [262144,48,{},0,80,true], [262143,48,{},0,80,false],
    [262144,47,{},0,80,false], [262144,48,{},3000,80,false],
    [262144,48,{},0,12,false], [262144,48,{frameCopied:true},0,80,false],
    [262144,48,{_fbWidth:1024},0,80,false],
    [262144,48,{health:{limits:{}}},0,80,false],
  ]) {
    const p = probe(bytes,elapsed,{_fbWidth:1920, _fbHeight:1280, ...overrides});
    p.observeHDTransfer(p.frameStart, now, true);
    assert.equal(p.hdPressure, undefined);
    p.trackHDScroll(now+age,delta,true);
    assert.deepEqual(levels.splice(0), expected ? [6] : []);
    clearTimeout(p.scrollEnd);
  }
  for (const [bytes, elapsed, overrides] of [
    [98303,200], [98304,179], [175000,200], [98304,200,{frameCopied:true}],
    [98304,200,{initialPullDeferred:true}], [98304,200,{waitingForOutputBoundary:true}],
    [98304,200,{fullFrameReady:false}], [98304,200,{continuousUpdatesSupported:true}],
    [98304,200,{health:{receivedBytes:500000,limits:{},frameFragment(){}}}],
  ]) {
    const p = probe(bytes,elapsed,overrides);
    p._framebufferUpdate();
    assert.equal(p.hdPressure,undefined);
  }
  // A SetEncodings response can consume the pending pull on a new
  // discrete wheel gesture. Refill once, only on a settled pull stream.
  for (const [change, expected] of [
    [{}, 1], [{initRoundTripMs:59}, 0], [{losslessBitsPerMs:2499}, 0],
    [{losslessBitsPerMs:6001}, 0], [{initialPullDeferred:true}, 0],
    [{continuousUpdatesSupported:true}, 0], [{frameStart:{}}, 0],
    [{scrollPreviewQuality:3}, 0], [{lastWheelAt:now-100}, 0],
    [{waitingForOutputBoundary:true}, 0], [{fullFrameReady:false}, 0],
    [{_display:{pending:()=>true}}, 0], [{hidden:true}, 0],
    [{discrete:false}, 0], [{step:49}, 0], [{step:57}, 1],
  ]) {
    let requests = 0;
    rfb = probe(120000,200,{frameStart:null, hdPressure:{until:now+5000},
      _fbWidth:2240, _fbHeight:1408, lastWheelAt:now-500,
      initRoundTripMs:90, losslessBitsPerMs:4000, _display:{pending:()=>false},
      requestInputFrame(){ requests++; return true; }, ...change});
    document.hidden = !!change.hidden;
    rfb.trackHDScroll(now,change.step ?? 50,change.discrete ?? true);
    rfb.trackHDScroll(now+40,50,true);
    assert.equal(requests,expected,JSON.stringify(change));
    clearTimeout(rfb.scrollEnd);
    levels.length = 0;
    document.hidden = false;
  }
  // Switching windows can be one slow, lossless update. It must not
  // trigger a second full repaint behind the next selection. A real
  // wheel gesture can still use the measured bandwidth immediately.
  rfb = probe(120000,200,{frameStart:null,extendLaunchPreview(){},requestInputFrame(){}});
  rfb._handleMouse({type:'mousedown',button:0});
  rfb.observeHDTransfer({time:now+100,wire:1000},now+380,true);
  assert.deepEqual(levels,[]);
  assert.ok(rfb.hdPressure.until > now+380);
  rfb.trackHDScroll(now+400,80);
  assert.deepEqual(levels.splice(0),[3]);
  clearTimeout(rfb.scrollEnd);
  rfb = probe(120000,200);
  rfb._framebufferUpdate();
  assert.equal(rfb.requestInputFrame(),false);
  const expiry = rfb.hdPressure.until;
  rfb.trackHDScroll(now,80);
  rfb.trackHDScroll(now+=60,80);
  assert.deepEqual(levels,[3,0]);
  assert.equal(rfb.hdPressure.until,expiry);
  // Two substantial paints can delay refinement, but only up to the
  // hard deadline. Pixel input and the final lossless repaint survive.
  const lastInput = now;
  const paint = () => rfb.observeHDTransfer({time:now-45, wire:81000},now,true);
  now+=180; paint();
  now+=210; paint();
  assert.ok(rfb.hdPressure.movingUntil>now);
  rfb.frameStart = null;
  now=lastInput+500;
  clearTimeout(rfb.scrollEnd);
  rfb.finishPreview();
  assert.deepEqual(levels,[3,0,3]);
  now=lastInput+1200;
  // Even after the last paint expires, an unfinished slow frame can
  // still be blocking the stream. Don't enqueue a full repaint yet.
  assert.ok(rfb.hdPressure.movingUntil < now);
  rfb.frameStart = {saturated:true};
  clearTimeout(rfb.scrollEnd);
  rfb.finishPreview();
  assert.deepEqual(levels,[3,0,3]);
  assert.equal(pullCount,original.pullCount);
  rfb.frameStart = null;
  now=lastInput+2400;
  rfb.hdPressure.movingUntil=now+600;
  clearTimeout(rfb.scrollEnd);
  rfb.finishPreview();
  assert.deepEqual(levels,[3,0,3,null]);
  assert.equal(pullCount,original.pullCount+1);
  rfb.observeHDTransfer({time:now+80,wire:1000},now+1600,true);
  assert.deepEqual(levels,[3,0,3,null]); // slow refinement stays lossless
  // A narrow HD resize can still be settling after resizePreviewUntil.
  // The next lossless band must not trigger a new preview on its own.
  // Keep the existing guard for other gestures and expire the resize
  // guard from the switch to lossless, never from the most recent reply.
  for (const [resize, at, late] of [
    [0, 899, false], [0, 900, true],
    [now-1, 1200, false], [now+1000, 2399, false], [now-1, 2400, true],
  ]) {
    rfb = probe(120000,200,{scrollPreviewQuality:6,frameStart:null,resizePreviewUntil:resize,
                             _fbWidth:1280,_fbHeight:968});
    rfb.endHDScroll();
    assert.equal(rfb.resizePreviewUntil,0);
    levels.length=0;
    rfb.observeHDTransfer({time:now+at,wire:1000},now+at+500,true);
    assert.deepEqual(levels,late ? [3] : [],'late repaint at '+at);
    assert.ok(rfb.hdPressure.until > now+at+500);
    // A fresh wheel still activates the existing slow-link behavior.
    rfb.trackHDScroll(now+at+540,80);
    assert.deepEqual(levels,[3]);
    clearTimeout(rfb.scrollEnd);
  }
  // A medium preview can produce a first large repaint even when no
  // earlier transfer has seeded the low-bandwidth path.
  rfb = probe(120000,200,{scrollPreviewQuality:6,frameStart:null});
  rfb.endHDScroll();
  rfb.observeHDTransfer({time:now+100,wire:1000},now+1300,true);
  assert.equal(rfb.scrollPreviewQuality,0);
  assert.equal(levels.at(-1),null);
  rfb.fastWheel=true;
  rfb.scrollPreviewQuality=3;
  rfb.losslessBitsPerMs=5000;
  rfb.trackHDScroll(now=rfb.hdPressure.until,10);
  assert.equal(rfb.fastWheel,false);
  assert.equal(levels.at(-1),3);
  // A second, fragmented paint can race the lossless timer. It may use
  // the remainder of the two-paint window, never the next deadline.
  for (const [age,copied,started,limit,keep,size=24576] of [
    [500,false,20,800,true], [500,false,20,800,false,24575], [650,false,20,800,false],
    [500,true,20,800,false], [500,false,-2,800,false], [500,false,20,500,false],
  ]) {
    const base = now;
    rfb = probe(size,80,{scrollPreviewQuality:3, frameCopied:copied,
      hdPressure:{until:base+5000,lastPaint:base,restoreBy:base+limit},
      frameStart:{time:base+started,wire:1000},requestInputFrame(){}});
    now = base+age;
    rfb.finishPreview();
    assert.equal(rfb.scrollPreviewQuality,keep ? 3 : 0);
    clearTimeout(rfb.scrollEnd);
    if (keep) {
      now = base+650;
      rfb.finishPreview();
      assert.equal(rfb.scrollPreviewQuality,0);
    }
    levels.length = 0;
  }
  // After a real wheel gesture, an unrelated large Tight update can
  // occupy the entire recovery period. Keep the current update lossless.
  // Only its successor can use a preview, at most once per gesture.
  for (const [test,expected] of [
    [{},true], [{size:262143},false], [{finish:899},false], [{finish:900},true],
    [{enc:LUMA_WEBP},false], [{enc:LUMA_DENSE},false], [{enc:1},false],
    [{pulled:true},false], [{copy:true},false], [{webp:false},false],
    [{resize:true},false], [{passive:true},false], [{click:true},false],
    [{sameTick:true},false], [{lostWebp:true},false],
    [{laterClick:true},false], [{hidden:true},false], [{disconnect:true},false],
    [{finish:921,size:700000},false], [{disabled:true},false],
  ]) {
    rfb = probe(98304,200,{scrollPreviewQuality:3, frameStart:null,
      hdPressure:{until:now+5000}, extendLaunchPreview(){}, requestInputFrame(){},
      health:{limits:{...capabilities,lossless_webp:test.webp ?? true},receivedBytes:850000}});
    if (!test.passive) rfb.trackHDScroll(now,24);
    if (test.click) rfb._handleMouse({type:'mousedown',button:0});
    now += 500;
    if (test.resize) rfb.resizePreviewUntil = now+100;
    rfb.endHDScroll();
    if (test.sameTick) rfb._handleMouse({type:'mousedown',button:0});
    for (let attempt=0;attempt<2;attempt++) {
      const base = now;
      const frame = {wire:1000,time:base+240,pulled:test.pulled};
      levels.length = 0;
      rfb._FBU.encoding = test.enc ?? 7;
      rfb.imageReuse.wireBytes = 99304;
      now = base+460;
      rfb.observeHDTransfer(frame,now,false);
      assert.deepEqual(levels,[]);
      if (test.laterClick) rfb._handleMouse({type:'mousedown',button:0});
      rfb.imageReuse.wireBytes = 1000+(test.size ?? 262144);
      rfb._FBU.encoding = null;
      rfb.frameCopied = test.copy;
      document.hidden = !!test.hidden;
      if (test.disconnect) rfb.inputConnected = () => false;
      if (test.lostWebp) rfb.health.limits.lossless_webp = false;
      if (test.disabled) rfb.health.limits = {};
      now = base+(test.finish ?? 1000);
      rfb.observeHDTransfer(frame,now,true);
      document.hidden = false;
      assert.deepEqual(levels,!attempt && expected ? [3] : [],JSON.stringify(test));
      if (!expected || attempt) break;
      now += 500;
      rfb.endHDScroll();
      assert.equal(levels.at(-1),null);
    }
    clearTimeout(rfb.scrollEnd);
    levels.length = 0;
  }
  now=original.now; rfb=original.rfb; pullCount=original.pullCount;
}
{
  hd.checked = false;
  for (const [rate, hdRate, capability, quality] of [
    [undefined, 1000, 1, 3], [2499, Infinity, 1, 1], [2500, 1000, 1, 3], [1500, 1000, undefined, 3]
  ]) {
    let offered;
    RFB.messages.clientEncodings = (_, values) => { offered = values; };
    const probe = Object.assign(new KeyProbe(), {_fbDepth:24, scrollPreviewQuality:3,
      standardScrollBitsPerMs:rate, losslessBitsPerMs:hdRate, health:{limits:{constrained_scroll_quality:capability}}});
    probe._sendEncodings();
    assert.ok(offered.includes(-32 + quality));
  }
  hd.checked = true;
}
{
  const events = [];
  RFB.messages.clientEncodings = (_, values) => events.push(values.includes(-25) ? 'jpeg' : 'lossless');
  hd.checked = false;
  rfb = Object.assign(new KeyProbe(), {events, _fbDepth:24, transportConnected:true, health:{limits:{}}});
  rfb._sendEncodings();
  rfb._handleKeyEvent(0,'KeyA',true);
  for (const code of ['F11','Escape']) {
    rfb._handleKeyEvent(0,code,true);
    rfb._handleKeyEvent(0,code,false);
    assert.deepEqual(events.splice(-3), ['lossless',[code,true],[code,false]]);
    const timer = rfb.restoreTextTimer;
    clearTimeout(timer);
    timer.fn();
    assert.equal(events.pop(),'jpeg');
  }
  rfb._handleKeyEvent(0,'F11',true);
  const firstRestore = rfb.restoreTextTimer;
  rfb._handleKeyEvent(0,'F11',false);
  rfb._handleKeyEvent(0,'F11',true);
  assert.ok(!timers.has(firstRestore) && timers.has(rfb.restoreTextTimer));
  assert.deepEqual(events.splice(-4), ['lossless',['F11',true],['F11',false],['F11',true]]);
  rfb.frameStart = {};
  const startTime = now;
  now += 1200;
  clearTimeout(rfb.restoreTextTimer);
  rfb.restoreTextTimer.fn();
  assert.equal(rfb.restoreTextTimer.delay,200);
  assert.equal(rfb.standardJPEG,false);
  now = startTime + 3200;
  clearTimeout(rfb.restoreTextTimer);
  rfb.restoreTextTimer.fn();
  assert.equal(events.pop(),'jpeg');
  now = startTime;
  rfb.health.limits.recovery_quality = 6;
  rfb._handleKeyEvent(0,'Escape',true);
  assert.deepEqual(events,['jpeg',['KeyA',true],['Escape',true]]);
  hd.checked = true;
  rfb.fullFrameReady = true;
  rfb.standardJPEG = false;
  rfb.previewMotion = (...args) => events.push(args);
  for (const [rate,recovery,waiting,preview] of [
    [1500,6,false,true], [2500,6,false,false], [1500,0,false,false], [1500,6,true,false]
  ]) {
    events.length = 0;
    rfb.losslessBitsPerMs = rate;
    rfb.health.limits.recovery_quality = recovery;
    rfb.waitingForOutputBoundary = waiting;
    rfb._handleKeyEvent(0,'Escape',true);
    rfb._handleKeyEvent(0,'Escape',false);
    if (preview) assert.deepEqual(events.shift(),[6,1200]);
    assert.deepEqual(events,[['Escape',true],['Escape',false]]);
  }
  for (const [code, own, waiting, bridge, level=6] of [
    ['ArrowRight',true,false,true], ['ArrowLeft',true,false,true],
    ['ArrowDown',true,false,false], ['ArrowRight',false,false,false],
    ['ArrowRight',true,true,false], ['ArrowLeft',true,false,true,4], ['ArrowRight',true,false,false,3],
  ]) {
    events.length = 0;
    rfb.waitingForOutputBoundary = waiting;
    rfb.scrollPreviewQuality = level;
    rfb.panelPreviewTimer = {};
    rfb.scrollEnd = own ? rfb.panelPreviewTimer : {};
    rfb._handleKeyEvent(0,code,true);
    rfb._handleKeyEvent(0,code,true);
    if (bridge) assert.deepEqual(events.shift(),[level,480]);
    assert.deepEqual(events,[[code,true],[code,true]]);
  }
  const start = now;
  for (const recovery of [6,0]) {
    const pulls = [];
    events.length = 0;
    rfb.health.limits.recovery_quality = recovery;
    rfb.requestInputFrame = () => { pulls.push(now-start); return now !== start; };
    for (const elapsed of [0,1,2,32,33,66]) {
      now = start + elapsed;
      rfb._handleKeyEvent(97,'KeyA',true);
      rfb._handleKeyEvent(97,'KeyA',false);
    }
    assert.deepEqual(events,Array(6).fill([['KeyA',true],['KeyA',false]]).flat());
    assert.deepEqual(pulls,recovery ? [0,1,33,66] : [0,1,2,32,33,66]);
  }
  // Chords share the keyboard pull budget and finish before any pull.
  const sent = [];
  const chord = Object.assign(new KeyProbe(), {
    events:sent, health:{limits:{recovery_quality:6}},
    sendKey(symbol,code,down) { sent.push([code,down]); },
    requestInputFrame() { sent.push('pull'); return true; },
  });
  sendChord(chord,['ctrl','shift'],'Tab');
  assert.deepEqual(sent.splice(0), [['ControlLeft',true],['ShiftLeft',true],['Tab',true],['Tab',false],
    ['ShiftLeft',false],['ControlLeft',false],'pull']);
  now += 31;
  chord._handleKeyEvent(97,'KeyA',true);
  chord._handleKeyEvent(97,'KeyA',false);
  assert.deepEqual(sent.splice(0), [['KeyA',true],['KeyA',false]]);
  now += 1;
  sendChord(chord,['ctrl'],'Space');
  assert.deepEqual(sent.splice(0), [['ControlLeft',true],['Space',true],['Space',false],['ControlLeft',false],'pull']);
  now += 32;
  const dock = ['MetaLeft','AltLeft','KeyD'];
  sendChord(chord,['super','alt'],'d');
  const edges = n => [...dock.slice(0,n).map(k => [k,true]), ...dock.slice(0,n).reverse().map(k => [k,false])];
  assert.deepEqual(sent.splice(0), [...edges(3),'pull']);
  // A failed send must not strand an earlier modifier or queue a later key.
  for (let i = 1; i <= 6; ++i) {
    chord.sendKey = (symbol,code,down) => {
      sent.push([code,down]);
      if (sent.length === i) throw Error('interrupted send');
    };
    assert.throws(() => sendChord(chord,['super','alt'],'d'), /interrupted send/);
    assert.deepEqual(sent.splice(0), edges(Math.min(i,3)));
  }
  now = start;
  rfb = null;
}
{
  let restores = 0;
  const video = Object.assign(new PointerProbe(), {
    standardJPEG:true, initialUpdateReceived:true, rectComplete:true,
    _fbWidth:1000, _fbHeight:800, _FBU:{encoding:7,width:1000,height:240},
    inputConnected:() => true, extendLaunchPreview(){}, requestInputFrame(){},
    restoreStandardText(){ restores++; },
  });
  const click = () => video._handleMouse({type:'mousedown',button:0});
  const scene = () => {
    video._handleDataRect();
    video._handleDataRect();
    video._framebufferUpdate();
  };
  scene(); scene(); click();
  assert.equal(restores,0);
  scene(); scene(); scene();
  video.sceneUntil = now;
  click();
  assert.equal(restores,0);
  scene(); scene(); scene(); click(); click();
  assert.equal(restores,1);
  video.health = {limits:{recovery_quality:6},frameDecoded(){}};
  scene(); scene(); scene(); click();
  assert.equal(restores,1);
}
{
  const original = RFB.messages.fbUpdateRequest;
  const events = [];
  RFB.messages.fbUpdateRequest = (_, ...args) => events.push(args);
  const start = now;
  hd.checked = false;
  for (const scenario of ['wheel','pixel','newTarget','resize','disconnect','busy','large','continued','menu','upperEdge','lowerEdge','retry','resumedOnce','resume','queued']) {
    now = start;
    const menu = ['menu','upperEdge','lowerEdge','retry','resumedOnce','resume'].includes(scenario);
    const top = scenario === 'upperEdge' ? 4 : scenario === 'lowerEdge' ? 432 : 20;
    const gesture = {time:now - (menu ? 120.5 : 0)};
    rfb = Object.assign(new PointerProbe(), {
      standardJPEG:true, transportConnected:true, fullFrameReady:true, rectComplete:true,
      health:{limits:{recovery_quality:6}}, inputConnected:()=>true,
      _display:{pending:()=>false}, _fbWidth:1280, _fbHeight:800,
      _FBU:{x:40,y:top,width:menu ? 320 : 600,height:300,encoding:encodings.encodingCopyRect},
      wheelAxes:{y:gesture}, pixelCarry:scenario==='pixel' ? gesture : null,
      _sendEncodings(){ events.push(this.restoreTextTimer ? 'lossless' : 'standard'); },
    });
    if (scenario === 'queued') {
      rfb.standardJPEG = false;
      rfb.scrollPreviewQuality = 3;
    }
    rfb._handleDataRect();
    const first = rfb.copyRepaint;
    assert.ok(timers.has(first));
    if (scenario === 'queued') {
      now += 390;
      rfb.standardJPEG = true;
      rfb.scrollPreviewQuality = 0;
    }
    rfb._FBU.y = scenario === 'large' ? 430 : top + 60;
    rfb._handleDataRect();
    assert.ok(!timers.has(first));
    const timer = rfb.copyRepaint;
    if (scenario === 'large') {
      assert.ok(!timers.has(timer));
      continue;
    }
    assert.equal(timer.delay,menu ? 80 : scenario === 'queued' ? 150 : 320);
    now += timer.delay;
    if (scenario === 'retry' || scenario === 'queued') rfb.frameStart = {};
    if (scenario === 'resume' || scenario === 'resumedOnce') gesture.time = now;
    if (scenario === 'newTarget') rfb.wheelAxes = null;
    if (scenario === 'resize') rfb.waitingForOutputBoundary = true;
    if (scenario === 'busy') rfb.frameStart = {};
    if (scenario === 'continued') gesture.time = now;
    if (scenario === 'disconnect') rfb = null;
    clearTimeout(timer);
    timer.fn();
    if (['retry','resumedOnce','resume','busy','continued','queued'].includes(scenario)) {
      const waits = scenario === 'queued' ? [80,80,80,80,80] :
        scenario === 'retry' ? [80] : scenario === 'resumedOnce' ? [80,80,80] : menu ? [80,80,80,10] : [80,50];
      for (const wait of waits) {
        assert.deepEqual(events,[]);
        const retry = rfb.copyRepaint;
        assert.ok(timers.has(retry));
        assert.equal(retry.delay,wait);
        now += retry.delay;
        if (scenario === 'resume') gesture.time = now;
        if (scenario === 'retry' || (scenario === 'queued' && now-start >= 940)) rfb.frameStart = null;
        clearTimeout(retry);
        retry.fn();
      }
      assert.ok(!timers.has(rfb.copyRepaint));
    }
    if (['wheel','pixel','menu','upperEdge','lowerEdge','retry','resumedOnce','queued'].includes(scenario)) {
      clearTimeout(rfb.restoreTextTimer);
      rfb.restoreTextTimer.fn();
      const area = scenario === 'upperEdge' ? [false,40,0,320,376]
        : scenario === 'lowerEdge' ? [false,40,420,320,380]
        : menu ? [false,40,8,320,384] : [false,40,20,600,360];
      assert.deepEqual(events.splice(0), ['lossless',area,'standard']);
    }
    assert.deepEqual(events,[]);
  }
  for (const scenario of ['direct','resumed','oversize','resize','stock','ordinary']) {
    const gesture = {time:now - (scenario === 'resumed' ? 100 : 240),
      previewCopies:scenario !== 'ordinary',
      copies:{left:0,top:0,right:768,bottom:scenario === 'oversize' ? 513 : 512}};
    rfb = Object.assign(new PointerProbe(), {
      transportConnected:true, fullFrameReady:true, scrollPreviewQuality:3,
      health:{limits:scenario === 'stock' ? {} : {recovery_quality:6}},
      waitingForOutputBoundary:scenario === 'resize', pixelCarry:gesture,
      copyRepaint:setTimeout(()=>{},450),
      _sendEncodings(){ events.push(this.restoreTextTimer ? 'lossless' : 'standard'); },
      requestInputFrame(){ events.push('pull'); }
    });
    rfb.endHDScroll();
    assert.equal(timers.has(rfb.copyRepaint),scenario !== 'direct');
    clearTimeout(rfb.copyRepaint);
    if (scenario === 'direct') {
      assert.equal(rfb.restoreTextTimer.delay,600);
      clearTimeout(rfb.restoreTextTimer);
      rfb.restoreTextTimer.fn();
      assert.deepEqual(events.splice(0),['lossless','pull','standard']);
    } else assert.deepEqual(events.splice(0),['standard','pull']);
  }
  now = start;
  rfb = undefined;
  hd.checked = true;
  RFB.messages.fbUpdateRequest = original;
}
const copy = Object.assign(new PointerProbe(), {
  health:{receivedBytes:200000, frameDecoded(){}}, initialUpdateReceived:true,
  _FBU:{encoding:1,width:800,height:260}, lastWheelAt:now
});
copy._framebufferUpdate();
copy.scrollPreviewQuality = 3;
copy.rectComplete = false;
copy._handleDataRect();
copy.rectComplete = true;
copy._handleDataRect();
assert.equal(copy.frameCopied, false);
copy._handleDataRect();
assert.equal(copy.frameCopied, true);
copy.health.receivedBytes += 12288;
copy._framebufferUpdate();
assert.equal(copy.smallCopyUntil, now + 120);
copy._handleDataRect();
assert.equal(copy.frameCopied, false);
copy._handleDataRect();
copy.health.receivedBytes += 12289;
copy._framebufferUpdate();
assert.equal(copy.smallCopyUntil, 0);
copy.scrollPreviewQuality = 0;
copy._handleDataRect();
copy._framebufferUpdate();
copy._handleDataRect();
assert.equal(copy.frameCopied, false); // do not combine across frames
copy._handleDataRect();
assert.equal(copy.copyScrollUntil, now + 160);
class WheelEvent {
  static DOM_DELTA_PIXEL = 0;
  static DOM_DELTA_PAGE = 2;
  constructor(type, init) { Object.assign(this, init); }
}
function stopEvent() {}
const packets = [];
const pad = Object.assign(new PointerProbe(), {
  pixelScroll:true, previewRegions:{}, inputConnected:()=>true,
  _display:{absX:x=>x,absY:y=>y}, _sock:{send:p=>packets.push([...p])},
  trackHDScroll(){}, followPointerMotion(){}
});
// Suppress only a stationary hover at an already delivered location.
for (const [state, event, handled] of [
  [{}, {}, false], [{}, {movementX:1}, true], [{}, {buttons:1}, true],
  [{_mouseMoveTimer:123}, {}, true], [{_mouseButtonMask:1}, {}, true],
  [{lastPointer:[8,9]}, {}, true], [{dragViewport:true}, {}, true],
  [{secondaryInput:true}, {}, false], [{previewView:'primary',previewRegions:{primary:{}}}, {}, true],
  [{waitingForOutputBoundary:true}, {}, true], [{}, {type:'mouseup',button:0}, true]
]) {
  let hidden = 0;
  const target = Object.assign(new PointerProbe(), {
    inputConnected:()=>true, lastPointer:[8,8], _mousePos:{x:8,y:8},
    pad:{hide(){ hidden++; }}, previewRegions:{}, _display:pad._display, ...state
  });
  const move = {type:'mousemove',clientX:8,clientY:8,...event};
  target._handleMouse(move);
  assert.equal(target.handledMouse === move, handled);
  assert.equal(hidden, move.type === 'mousemove' && !state.secondaryInput ? 1 : 0);
}
{
  const modes = [];
  const probe = Object.assign(new PointerProbe(), {
    pixelScroll:true, previewRegions:{}, inputConnected:()=>true, followPointerMotion(){},
    _display:pad._display, _sock:{send() {}},
    trackHDScroll(t,d,discrete,pixelNotch) { modes.push([discrete,pixelNotch]); },
  });
  for (const [dy, delay] of [[50,150], [8,150], [50,20]]) {
    now += delay;
    probe._handleWheel({clientX:8,clientY:8,deltaMode:0,deltaX:0,deltaY:dy});
  }
  assert.deepEqual(modes, [[true,true],[false,false],[false,false]]);
}
// Even the first sample of a diagonal gesture must retain the smaller axis.
for (const [dx,dy] of [[16,72],[-71,13],[1,-99]]) {
  now += 150;
  pad._handleWheel({clientX:8,clientY:8,deltaMode:0,deltaX:dx,deltaY:dy});
  assert.equal(pad.notch, undefined);
  const steps = packets.splice(0).map(p => {
    const v = new DataView(Uint8Array.from(p).buffer);
    return [v.getInt16(5)/16, v.getInt16(7)/16];
  });
  assert.equal(steps.length, 2);
  for (let i=0; i<2; ++i) {
    assert.ok(steps.every(step => Number.isInteger(step[i]) && Math.abs(step[i]) <= 50));
    assert.equal(steps[0][i]+steps[1][i], [dx,dy][i]);
  }
}
for (const override of [{deltaY:100}, {ctrlKey:true}, {deltaMode:1,deltaY:3}]) {
  pad._handleWheel({clientX:8,clientY:8,deltaMode:0,deltaX:1,deltaY:72,...override});
  assert.equal(pad.notch, 50);
  pad.notch = undefined;
  assert.equal(packets.length, 0);
}
function sample(x, y, dy, shiftKey=false) {
  pad._handleWheel({clientX:x, clientY:y, deltaMode:0, deltaX:0, deltaY:dy, shiftKey});
}
// A pixel packet places the pointer itself. An older delayed move would
// otherwise end the finger gesture and pull an in-progress selection back.
const staleMove = pad._mouseMoveTimer = setTimeout(() => {}, 12);
sample(24, 42, .5);
assert.ok(timers.has(staleMove)); // no whole pixel sent yet
sample(24, 42, .5);
assert.deepEqual(packets.splice(0), [[254,0,24,0,42,0,0,0,16]]);
assert.equal(pad._mouseMoveTimer, null);
assert.ok(!timers.has(staleMove));
assert.deepEqual(pad.lastPointer, [24,42]);
for (let i=0; i<4; ++i) sample(10+i%2, 20+i%2, .25);
assert.deepEqual(packets.splice(0), [[254,0,11,0,21,0,0,0,16]]);
sample(10,20,.5);
sample(11,20,.25);
sample(12,20,.25); // beyond original point, despite one-pixel increments
sample(12,20,.75,true); // changed modifier
now += 120;
sample(12,20,.25,true); // expired
assert.equal(packets.length, 0);
sample(12,20,.75,true);
assert.deepEqual(packets.splice(0), [[254,0,12,0,20,0,0,0,16]]);
sample(40,50,8.5);
sample(41,50,50);
sample(40,50,83.5);
sample(41,50,6);
assert.deepEqual(packets.splice(0).map(p => [p[2], (p[7]*256+p[8])/16]),
                 [[40,8],[41,50],[40,42],[40,42],[41,6]]);
assert.equal(pad.notch, undefined);
for (const dy of [100,120]) {
  sample(40,50,8);
  sample(41,50,dy);
  assert.equal(pad.notch, 50);
  pad.notch = undefined;
}
sample(40,50,8);
sample(42,50,64);
assert.equal(pad.notch, 50);
assert.equal(packets.length, 3);
packets.length = 0;
sample(50,50,.75);
now += 50;
sample(51,50,.75);
assert.equal(packets.length, 0);
now += 100;
sample(51,50,.25);
assert.deepEqual(packets.splice(0), [[254,0,51,0,50,0,0,0,16]]);
sample(51,50,.75);
now += 49;
sample(50,50,.25);
assert.deepEqual(packets.splice(0), [[254,0,50,0,50,0,0,0,16]]);
sample(80,50,.75);
now += 90;
sample(80,50,0);
now += 40;
sample(80,50,.25);
assert.equal(packets.length, 0); // empty samples cannot extend the gesture
pad.notch = undefined;
sample(90,50,0);
sample(90,50,64);
assert.equal(pad.notch, 50); // nor start an accelerated pixel stream
pad.notches = [];
function physical(deltaY, extra={}) {
  now += 17;
  pad._handleWheel({isTrusted:true, clientX:4, clientY:5, deltaMode:0, deltaX:0, deltaY, ...extra});
}
for (const d of [60,120,180,-60,-120]) physical(d);
assert.deepEqual(pad.notches.splice(0), [50,50,50,50,50,50,-50,-50,-50]);
physical(6,{deltaMode:1});
physical(12,{deltaMode:1});
physical(1,{deltaMode:2});
physical(2,{deltaMode:2});
physical(60,{ctrlKey:true});
physical(120,{ctrlKey:true});
assert.deepEqual(pad.notches.splice(0), Array(7).fill(50));
physical(60);
pad._handleMouse({type:'mouseup',button:0});
physical(120);
assert.deepEqual(pad.notches.splice(0), [50,50]);
now = 1000;
let captureReleases = 0;
const viewerKeys = new ViewerKeyGuard();
function canvasKey(target,type,repeat = false) {
  return viewerKeys.consumes({target,type,repeat,code:'KeyN'},target);
}
function releaseCapture() { captureReleases++; }
const pointer = Object.assign(new PointerProbe(), {
  _mousePos:{x:150, y:950}, _mouseButtonMask:1, _fbHeight:960,
  _display:{absX:x=>x, absY:y=>y}, previewRegions:{}, _gestures:{},
  health:{check:()=>true}, inputConnected:()=>true, _keyboard:{_allKeysUp(){}},
  clearPendingMouseMove(){}, resumeViewportResize(){}, followPointerMotion(){},
  fullFrameReady:true, hdScrollQuality:SLOW_SCROLL_QUALITY,
  sendInputCleanup(held, release) { assert.equal(held, true); release(); },
  previewMotion(...args) { this.preview = args; this.scrollEnd = {}; }
});
pointer.releaseInput();
assert.deepEqual(pointer.sent, [150,950,0]);
assert.equal(pointer.preview, undefined);
// Use the real capture and cleanup methods. A native loss while two
// buttons are held must cancel once, even if a late loss follows blur.
for (const reason of ['blur','lost','released','retired']) {
  const previous = rfb, before = captureReleases, handlers = {};
  let captured = null, nativeReleases = 0, cleanups = 0;
  const canvas = {
    addEventListener(name, handle) { handlers[name] = handle; },
    setPointerCapture(id) { captured = id; },
    hasPointerCapture(id) { return id === captured; },
    releasePointerCapture(id) { assert.equal(captured,id); nativeReleases++; captured = null; }
  };
  const client = rfb = Object.assign(new PointerProbe(), pointer, {
    _canvas:canvas, _gestures:{contactsRemain:true}, sent:null,
    sendInputCleanup(held, release) { assert.equal(held,true); cleanups++; release(); }
  });
  client.trackMouseCapture();
  assert.equal(canvasKey(canvas,'keydown'),false);
  const event = {isTrusted:true, pointerType:'mouse', isPrimary:true, button:0, buttons:1, pointerId:7};
  handlers.pointerdown(event);
  assert.equal(captured,null);
  client._gestures.contactsRemain = false;
  for (const change of [{isTrusted:false},{buttons:3},{pointerType:'touch'},{isPrimary:false}])
    handlers.pointerdown({...event,...change});
  assert.equal(captured,null);
  handlers.pointerdown(event);
  assert.equal(captured,7);
  const downs = [];
  client.extendLaunchPreview = () => {};
  client._handleMouseButton = (...args) => downs.push(args);
  client.requestInputFrame = () => {};
  const down = {...event, type:'mousedown', clientX:24, clientY:40};
  client._handleMouse(down);
  assert.deepEqual(downs, [[24,40,true,1]]);
  assert.equal(client.fallbackMouse, undefined);
  captured = null;
  client._handleMouse(down);
  assert.equal(client.fallbackMouse,true);
  assert.equal(downs.length,1);
  captured = 7;
  client._mouseButtonMask = reason === 'released' ? 0 : 5;
  handlers.lostpointercapture({...event,pointerId:8});
  assert.equal(client.capturedMouse,7);
  if (reason === 'blur') client.releaseInput();
  else captured = null;
  if (reason === 'retired') rfb = null;
  handlers.lostpointercapture(event);
  handlers.lostpointercapture(event);
  assert.equal(client.capturedMouse,null);
  assert.equal(nativeReleases,Number(reason === 'blur'));
  assert.equal(captureReleases-before,Number(reason !== 'retired'));
  const cancelled = reason === 'blur' || reason === 'lost';
  assert.equal(cleanups,Number(cancelled));
  assert.deepEqual(client.sent,cancelled ? [150,950,0] : null);
  assert.equal(canvasKey(canvas,'keydown',true),cancelled,reason);
  assert.equal(canvasKey(canvas,'keyup'),cancelled,reason);
  if (reason === 'retired') {
    // An old, view-only client can finish cleanup after its replacement.
    const next = {};
    rfb = {_canvas:next};
    viewerKeys.beginCanvas();
    assert.equal(canvasKey(next,'keydown'),false);
    client.inputConnected = () => false;
    client.releaseInput();
    assert.equal(canvasKey(next,'keydown',true),false,'old client retired a new press');
    assert.equal(canvasKey(next,'keyup'),false);
  }
  rfb = previous;
}
pointer._sendMouse(150,950,0);
assert.deepEqual(pointer.preview, [MEDIUM_SCROLL_QUALITY,90]);
pointer.scrollPreviewQuality = MEDIUM_SCROLL_QUALITY;
const entry = pointer.scrollEnd;
// Only a true vertical entry on a refinable HD link should span the
// delayed label animation. A first-ever sample has no known origin.
for (const [rate, supported, origin, hold] of [
  [1500,true,[150,500],320], [4000,true,[150,500],320],
  [6000,true,[150,500],90], [1500,false,[150,500],90], [1500,true,null,90],
]) {
  const icon = Object.assign(new PointerProbe(), pointer, {
    losslessBitsPerMs:rate, lastPointer:origin, scrollPreviewQuality:0, preview:null,
    health:{limits:{dock_sweep_quality:supported ? 4 : undefined}},
  });
  icon._sendMouse(150,950,0);
  assert.deepEqual(icon.preview,[MEDIUM_SCROLL_QUALITY,hold]);
  assert.equal(icon.scrollEnd,icon.dockEntryTimer);
  const originalTimer = icon.scrollEnd;
  icon.scrollPreviewQuality = MEDIUM_SCROLL_QUALITY;
  now += 60;
  icon._sendMouse(158,950,0);
  assert.equal(icon.bottomTravel,8);
  assert.equal(icon.scrollEnd === originalTimer,hold === 320);
  if (hold === 320) {
    now += 100;
    icon._sendMouse(166,950,0);
    assert.equal(icon.scrollEnd,originalTimer);
    now += 100;
    icon._sendMouse(174,950,0);
    assert.notEqual(icon.scrollEnd,originalTimer);
    assert.deepEqual(icon.preview,[MEDIUM_SCROLL_QUALITY,90]);
    now -= 200;
  }
  now -= 60;
}
// A delayed fine step can precede the entry timeout callback or land
// during its one-shot wait for pixels. Neither case should reset travel.
for (const [age, phase, renew] of [[91,'entry',true],[119,'wait',true],
                                  [120,'wait',false],[91,'other',false]]) {
  const slow = Object.assign(new PointerProbe(), pointer);
  if (phase !== 'entry') slow.scrollEnd = {};
  if (phase === 'wait') slow.dockWaitTimer = slow.scrollEnd;
  const previous = slow.scrollEnd;
  now = pointer.bottomMoveAt + age;
  slow._sendMouse(158,950,0);
  assert.equal(slow.bottomTravel, renew ? 8 : 0);
  assert.equal(slow.scrollEnd !== previous, renew);
  if (renew) {
    assert.equal(slow.scrollEnd,slow.dockEntryTimer);
    for (const x of [166,174,182]) {
      now += 60;
      slow._sendMouse(x,950,0);
    }
    assert.equal(slow.bottomTravel,32);
    assert.deepEqual(slow.preview,[MEDIUM_SCROLL_QUALITY]);
  }
}
now = pointer.bottomMoveAt;
// Four small steps spaced 60 ms apart reach the sweep threshold after
// the first extension would have expired. Never shorten another gesture.
for (const interrupted of [false, true]) {
  const slow = Object.assign(new PointerProbe(), pointer);
  for (let i = 1; i <= 3; i++) {
    now += 60;
    if (interrupted && i === 2) slow.previewMotion(MEDIUM_SCROLL_QUALITY, 430);
    const previous = slow.scrollEnd;
    slow._sendMouse(150 + 8*i, 950, 0);
    if (interrupted && i >= 2) {
      assert.equal(slow.scrollEnd, previous);
      assert.deepEqual(slow.preview, [MEDIUM_SCROLL_QUALITY,430]);
    } else {
      assert.notEqual(slow.scrollEnd, previous);
      assert.deepEqual(slow.preview, [MEDIUM_SCROLL_QUALITY,90]);
    }
  }
  if (!interrupted) {
    now += 60;
    slow._sendMouse(182,950,0);
    assert.deepEqual(slow.preview, [MEDIUM_SCROLL_QUALITY]);
  }
  now = pointer.bottomMoveAt;
}
now += 60;
pointer._sendMouse(170,950,0);
assert.notEqual(pointer.scrollEnd, entry);
assert.deepEqual(pointer.preview, [MEDIUM_SCROLL_QUALITY,90]);
const extension = pointer.scrollEnd;
now += 10;
pointer._sendMouse(170,950,0);
assert.equal(pointer.scrollEnd, extension);
now += 50;
pointer._sendMouse(190,950,0);
assert.deepEqual(pointer.preview, [MEDIUM_SCROLL_QUALITY]);
const sweep = pointer.scrollEnd;
now += 10;
pointer._sendMouse(191,950,0);
assert.equal(pointer.scrollEnd, sweep);
now += 10;
pointer._sendMouse(205,950,0);
assert.notEqual(pointer.scrollEnd, sweep);
// A late duplicate at the turning point gets one extension. Do not
// restart an expired sweep or replace a timer owned by another gesture.
for (const [age, other, bridge] of [[119,false,false],[174,false,true],
                                    [239,false,true],[240,false,false],[174,true,false]]) {
  const turn = Object.assign(new PointerProbe(), pointer);
  if (other) turn.previewMotion(MEDIUM_SCROLL_QUALITY,430);
  const original = turn.scrollEnd;
  now = pointer.bottomMoveAt + age;
  turn._sendMouse(205,950,0);
  assert.equal(turn.scrollEnd !== original,bridge);
  if (bridge) {
    assert.deepEqual(turn.preview,[MEDIUM_SCROLL_QUALITY,140]);
    const extended = turn.scrollEnd;
    now += 120;
    turn._sendMouse(205,950,0);
    assert.equal(turn.scrollEnd,extended);
    now += 10;
    turn._sendMouse(185,950,0);
    assert.notEqual(turn.scrollEnd,extended);
  }
}
now = pointer.bottomMoveAt;
// Only a sustained sweep on a refinable, constrained link spans a pause.
for (const [rate, capable, distance, extended] of [
  [4000,true,192,true], [6000,true,192,false], [4000,false,192,false], [4000,true,191,false]
]) {
  const turn = Object.assign(new PointerProbe(), pointer, {
    health:{limits:capable ? {dock_sweep_quality:4} : {}}, losslessBitsPerMs:rate,
    bottomStartX:205
  });
  now = pointer.bottomMoveAt + 10;
  turn._sendMouse(205+distance,950,0);
  assert.deepEqual(turn.preview,extended ? [MEDIUM_SCROLL_QUALITY,430] : [MEDIUM_SCROLL_QUALITY]);
  if (extended) {
    const timer = turn.scrollEnd;
    now += 320;
    turn._sendMouse(205+distance,950,0);
    assert.equal(turn.scrollEnd,timer);
    now += 70;
    turn._sendMouse(185+distance,950,0);
    assert.deepEqual(turn.preview,[MEDIUM_SCROLL_QUALITY,430]);
    assert.notEqual(turn.scrollEnd,timer);
  }
}
now = pointer.bottomMoveAt;
// A long sweep can turn back before stopping. At the start coordinate
// net travel is zero, but the final accepted step still has a direction.
for (const sign of [-1,1]) {
  for (const offset of [0,100]) {
    for (const reverse of [false,true]) {
      const turn = Object.assign(new PointerProbe(), pointer, {
        health:{limits:{dock_sweep_quality:4}}, losslessBitsPerMs:4000, bottomStartX:205
      });
      now = pointer.bottomMoveAt + 10;
      turn._sendMouse(205+sign*200,950,0);
      now += 60;
      const stop = 205+sign*offset;
      turn._sendMouse(stop,950,0);
      now += 20;
      turn._sendMouse(stop+sign*2,950,0); // below the motion threshold
      turn.endHDScroll();
      turn.preview = null;
      now += 660;
      turn._sendMouse(stop+sign*(reverse ? 16 : -16),950,0);
      assert.deepEqual(turn.preview,reverse ? [MEDIUM_SCROLL_QUALITY,160] : null);
    }
  }
}
now = pointer.bottomMoveAt;
// Only the first real reversal shortly after a long horizontal sweep
// gets an entry preview. Endpoint repeats must not extend the window.
for (const [age, dx, dy, rate, expect] of [
  [660,-16,0,4000,true], [660,-15,0,4000,false], [660,16,0,4000,false],
  [660,-20,8,4000,false], [660,-20,0,6000,false], [1100,-20,0,4000,false]
]) {
  const turn = Object.assign(new PointerProbe(), pointer, {
    health:{limits:{dock_sweep_quality:4}}, losslessBitsPerMs:4000, bottomStartX:205
  });
  now = pointer.bottomMoveAt + 10;
  turn._sendMouse(405,950,0);
  turn.endHDScroll();
  turn.preview = null;
  turn.losslessBitsPerMs = rate;
  now += age - 60;
  turn._sendMouse(405,950,0);
  assert.equal(turn.preview,null);
  now += 60;
  turn._sendMouse(405+dx,950+dy,0);
  assert.deepEqual(turn.preview,expect ? [MEDIUM_SCROLL_QUALITY,160] : null);
  if (expect) {
    assert.equal(turn.dockTurn,null);
    // Replay the 99 ms second sample and 100 ms third sample from
    // sweep 13, including a faster estimate during this gesture.
    turn.scrollPreviewQuality = MEDIUM_SCROLL_QUALITY;
    turn.awaitingDockPixels = false;
    turn.hdScrollQuality = MEDIUM_SCROLL_QUALITY;
    turn.slowFrameUntil = 0;
    turn.losslessBitsPerMs = 7689;
    for (const [delay, replaced] of [[159,false], [160,false], [99,true]]) {
      const late = Object.assign(new PointerProbe(), turn);
      if (replaced) late.previewMotion(MEDIUM_SCROLL_QUALITY, 240);
      const timer = late.scrollEnd;
      now = turn.bottomMoveAt + delay;
      late._sendMouse(405+dx-20,950,0);
      assert.equal(late.scrollEnd !== timer,delay < 160 && !replaced);
    }
    now = turn.bottomMoveAt + 99;
    turn._sendMouse(405+dx-20,950,0);
    assert.equal(turn.bottomTravel,36);
    assert.deepEqual(turn.preview,[MEDIUM_SCROLL_QUALITY]);
    now += 100;
    turn._sendMouse(405+dx-40,950,0);
    assert.equal(turn.bottomTravel,56);
  }
}
now = pointer.bottomMoveAt;
// Tiny tremors can continue after the preview expires. A small correction
// must not inherit the preceding sweep and renegotiate JPEG.
const rest = Object.assign(new PointerProbe(), pointer);
for (let i=0; i<15; i++) {
  now += 16;
  rest._sendMouse(205+i%2,950,0);
}
rest.endHDScroll();
const settled = rest.scrollEnd;
now += 16;
rest._sendMouse(213,950,0);
assert.equal(rest.scrollEnd, settled);
now += 16;
rest._sendMouse(237,950,0);
assert.notEqual(rest.scrollEnd, settled);
for (const rate of [1500, 2500]) {
  const fine = Object.assign(new PointerProbe(), rest, {
    scrollPreviewQuality:0, losslessBitsPerMs:rate, bottomMoveAt:now,
    bottomTravel:0, bottomAnchor:[200,950], lastPointer:[200,950], preview:null
  });
  fine._sendMouse(208,950,0);
  assert.equal(fine.preview,null);
  fine._sendMouse(216,950,0);
  assert.deepEqual(fine.preview,rate < 2500 ? [MEDIUM_SCROLL_QUALITY,90] : null);
}
// A sweep changes the wire quality only on a capable narrow link.
for (const [capable, rate, expected] of [[true,2499,true],[true,2500,false],[false,1500,false]]) {
  let changes = 0;
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:capable ? {dock_sweep_quality:4} : {}}, losslessBitsPerMs:rate,
    bottomTravel:0, bottomAnchor:[200,950], bottomStartX:200, bottomMoveAt:now,
    _sendEncodings(){ changes++; }
  });
  assert.equal(dock.awaitingDockPixels, true);
  for (const [x,y,width,complete] of [[220,400,64,true],[240,945,1,true],[260,840,64,false]]) {
    now += 16;
    dock._FBU = {encoding:7,y,width,height:16};
    dock.rectComplete = complete;
    dock._handleDataRect();
    dock._sendMouse(x,950,0);
    assert.ok(dock.awaitingDockPixels && !dock.narrowSweep);
  }
  dock.rectComplete = true;
  dock._handleDataRect();
  assert.equal(dock.awaitingDockPixels, false);
  // With the image available, a new horizontal run still needs 32 pixels.
  dock._sendMouse(260,925,0);
  for (const x of [267,280,292,310]) {
    now += 16;
    dock._sendMouse(x,925,0);
    assert.equal(!!dock.narrowSweep, expected && x >= 292);
  }
  dock._sendMouse(333,925,0);
  assert.equal(changes, Number(expected));
  dock._sendMouse(333,400,0);
  assert.ok(!dock.narrowSweep);
  assert.equal(changes, 2 * Number(expected));
}
// Reversals within the slow-link threshold retain the entry quality.
for (const [rate, step] of [[1000,16],[1249,24],[1000,25],[1250,16]]) {
  let changes = 0;
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:{dock_sweep_quality:4}}, losslessBitsPerMs:rate,
    bottomMoveAt:-Infinity, _sendEncodings(){ changes++; }
  });
  for (const x of [200,256,200,144,136]) {
    now += step;
    dock._sendMouse(x,950,0);
    assert.ok(dock.awaitingDockPixels);
    assert.equal(changes, 0);
  }
}
// Net travel can cross a full icon before the entry frame returns.
for (const [capable, rate, expected] of [[true,1500,true],[true,4000,false],[false,1500,false]]) {
  let changes = 0;
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:capable ? {dock_sweep_quality:4} : {}}, losslessBitsPerMs:rate,
    bottomMoveAt:-Infinity, _sendEncodings(){ changes++; }
  });
  for (const x of [200,245,200,245,220,288,296]) {
    now += 16;
    dock._sendMouse(x,950,0);
    assert.ok(dock.awaitingDockPixels);
    assert.equal(changes, Number(expected && x === 296));
  }
  dock._sendMouse(310,950,0);
  assert.equal(changes, Number(expected));
}
// On medium-rate links only a known high-latency edge crossing
// qualifies for the short preview before sustained horizontal travel.
for (const [rtt, origin, y, capable, expected, scale=1] of [
  [81,799,896,true,true], [80,799,896,true,false], [90,800,950,true,false], [90,896,950,true,false], [90,895,896,true,false],
  [90,831,832,true,false,2], [90,832,876,true,false,2],
  [90,799,895,true,false], [90,799,876,true,true,2], [90,null,950,true,false], [90,799,950,false,false]
]) {
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:capable ? {dock_sweep_quality:4} : {}},
    lastPointer:origin === null ? null : [100,origin], initRoundTripMs:rtt, framebufferScale:scale,
    losslessBitsPerMs:30000, hdScrollQuality:MEDIUM_SCROLL_QUALITY, scrollPreviewQuality:0,
    bottomMoveAt:-Infinity, preview:null,
  });
  dock._sendMouse(100,y,0);
  assert.deepEqual(dock.preview,expected ? [MEDIUM_SCROLL_QUALITY,90] : null);
  dock.preview = null;
  dock._sendMouse(100,y,0);
  assert.equal(dock.preview,null);
}
for (const [scale, delay, expected] of [[1,119,true], [2,45,true], [2,120,false]]) {
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:{dock_sweep_quality:4}}, lastPointer:[100,799],
    initRoundTripMs:90, framebufferScale:scale, losslessBitsPerMs:30000,
    hdScrollQuality:MEDIUM_SCROLL_QUALITY, scrollPreviewQuality:0, bottomMoveAt:-Infinity, preview:null,
  });
  dock._sendMouse(100,800,0);
  now += 30;
  dock._sendMouse(100,960-64*scale-1,0);
  assert.equal(dock.preview,null);
  now += delay-30;
  dock._sendMouse(100,960-64*scale,0);
  assert.deepEqual(dock.preview,expected ? [MEDIUM_SCROLL_QUALITY,90] : null);
}
// Without that crossing, keep isolated hovers and jitter sharp.
for (const [quality, capable, mask, current, expected] of [
  [6,true,0,0,true], [6,false,0,0,false], [0,true,0,0,false],
  [6,true,1,0,false], [6,true,0,3,false]
]) {
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:capable ? {dock_sweep_quality:4} : {}}, lastPointer:[100,500],
    losslessBitsPerMs:30000, hdScrollQuality:quality, scrollPreviewQuality:current,
    bottomMoveAt:-Infinity, preview:null,
  });
  for (const x of [100,110,100,110,100,116,124]) {
    dock._sendMouse(x,950,mask);
    assert.equal(dock.preview,null);
  }
  dock._sendMouse(132,950,mask);
  assert.deepEqual(dock.preview,expected ? [MEDIUM_SCROLL_QUALITY] : null);
}
// A stale fast estimate must not hide a slowdown carried by small icons.
for (const [delay, size, elapsed, leave, expected] of [
  [90,12000,70,false,true], [350,12000,70,false,false],
  [90,4095,70,false,false], [90,12000,15,false,false], [90,12000,70,true,false]
]) {
  const start = now;
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:{dock_sweep_quality:4}}, lastPointer:[100,950],
    losslessBitsPerMs:30000, hdScrollQuality:0, scrollPreviewQuality:0, preview:null,
  });
  dock._sendMouse(110,950,0);
  dock.observeDockTransfer(12000,70,now);
  assert.equal(dock.dockProbeUntil,undefined);
  if (leave) dock._sendMouse(120,500,0);
  now += delay;
  dock._sendMouse(130,950,0);
  dock.observeDockTransfer(size,elapsed,now);
  assert.equal(dock.dockProbeUntil,expected ? now+1000 : undefined);
  for (const x of [140,156,172]) dock._sendMouse(x,950,0);
  assert.equal(!!dock.preview,expected);
  assert.equal(dock.losslessBitsPerMs,30000);
  now = start;
}
// Adapt within one sweep without changing the next scroll's baseline.
{
  const levels = [];
  const dock = Object.assign(new PointerProbe(), pointer, {
    health:{limits:{dock_sweep_quality:4}}, losslessBitsPerMs:4000,
    awaitingDockPixels:false, bottomTravel:60, bottomAnchor:[205,950], bottomMoveAt:now,
    _sendEncodings(){ levels.push(this.narrowSweep); }
  });
  const observe = ms => dock.observeDockTransfer(10000,ms,now);
  observe(55);
  assert.ok(!(dock.panelNarrowUntil > now));
  assert.ok(!(dock.dockProbeUntil > now));
  dock._sendMouse(215,950,0);
  assert.deepEqual(levels, []);
  observe(22); // cancel isolated stall
  observe(55);
  dock.observeDockTransfer(2048,60,now);
  dock.observeDockTransfer(120000,600,now);
  dock.observeDockTransfer(10000,55,now+150);
  dock._sendMouse(225,950,0);
  assert.deepEqual(levels, []);
  observe(55);
  assert.deepEqual(levels,[true]); // do not wait for the next pointer event
  assert.equal(dock.panelNarrowUntil,now+5000);
  assert.equal(dock.dockProbeUntil,now+12000);
  const sampleTime = now;
  for (const [age, supported, y, expect] of [
    [8000,true,950,true], [12000,true,950,false], [8000,false,950,false], [8000,true,500,false]
  ]) {
    now = sampleTime + age;
    const icon = Object.assign(new PointerProbe(), pointer, {
      hdScrollQuality:0, losslessBitsPerMs:30000, lastPointer:[150,500],
      scrollPreviewQuality:0, preview:null, dockProbeUntil:dock.dockProbeUntil,
      health:{limits:{dock_sweep_quality:supported ? 4 : undefined}},
    });
    icon._sendMouse(150,y,0);
    assert.deepEqual(icon.preview,expect ? [MEDIUM_SCROLL_QUALITY,90] : null);
  }
  now = sampleTime;
  dock._sendMouse(235,950,0);
  observe(22);
  observe(22);
  dock._sendMouse(245,950,0);
  assert.deepEqual(levels, [true]);
  observe(22);
  assert.equal(dock.panelNarrowUntil,0);
  assert.equal(dock.panelMediumUntil,now+45000);
  observe(10);
  observe(10);
  assert.equal(dock.panelMediumUntil,now+45000);
  observe(10);
  assert.equal(dock.panelMediumUntil,0);
  assert.equal(dock.dockProbeUntil,0);
  assert.deepEqual(levels,[true,false]);
  dock._sendMouse(255,950,0);
  assert.deepEqual(levels, [true,false]);
  assert.equal(dock.losslessBitsPerMs,4000);
  // A narrow reversal often carries 4–5 KiB of icon pixels after one
  // large frame. Ignore smaller samples and require two eligible ones.
  observe(49);
  dock.observeDockTransfer(4095,24,now);
  assert.deepEqual(levels,[true,false]);
  dock.observeDockTransfer(4677,23,now);
  assert.deepEqual(levels,[true,false,true]);
  dock.scrollEnd = {}; // another gesture has replaced the sweep timer
  for (let i=0; i<3; ++i) dock.observeDockTransfer(4096,8,now);
  assert.equal(dock.dockConstrained,false);
  assert.deepEqual(levels,[true,false,true]);
  dock.endHDScroll();
  assert.equal(dock.dockConstrained,undefined);
  assert.equal(dock.dockSamples,0);
}
now = 1000;
function connect(pixel, echo = false) {
  const socket = new EventTarget();
  socket.close = code => socket.closed = code;
  socket.reuse = installImageCache(socket, Number(process.argv[2]), pixel, echo);
  socket.received = [];
  socket.addEventListener('message', e => socket.received.push(
    typeof e.data === 'string' ? e.data : Buffer.from(e.data).toString('base64')));
  return socket;
}
function receive(socket, encoded) {
  const data = Uint8Array.from(Buffer.from(encoded, 'base64')).buffer;
  socket.dispatchEvent(new MessageEvent('message', {data}));
}
{
  const legacy = {image_cache:2, image_cache_zlib:true, image_cache_pixel:true};
  for (const [change, expected] of [
    [{}, 'images=3&pixel=1'],
    [{image_cache_pixel_repeat:true}, 'images=3&pixel=2'],
    [{image_cache_pixel_repeat:1}, 'images=3&pixel=1'],
    [{image_cache_pixel:false, image_cache_pixel_repeat:true}, 'images=3'],
    [{image_cache_zlib:false, image_cache_pixel_repeat:true}, 'images=2']
  ]) {
    const params = new URLSearchParams('receipt=1');
    const cache = imageCacheParameters(params, {...legacy, ...change}, true);
    assert.equal(params.toString(), 'receipt=1&' + expected);
    assert.deepEqual(cache, {version:Number(params.get('images')), pixel:Number(params.get('pixel')), echo:false});
  }
  for (const [query, option, zlib, expected] of [
    ['receipt=1&interactive=1', true, true, true],
    ['receipt=1&interactive=1', 1, true, false],
    ['receipt=1&interactive=1', true, false, false],
    ['receipt=1', true, true, false],
    ['receipt=1&interactive=1&receipt=', true, true, false],
    ['receipt=1&interactive=0', true, true, false]
  ]) {
    const params = new URLSearchParams(query);
    const cache = imageCacheParameters(params, {...legacy, image_cache_zlib:zlib, binary_probe_reply:option}, true);
    assert.equal(cache.echo, expected);
    assert.equal(params.get('echo'), expected ? '1' : null);
  }
  for (const [receipt, interactive, version] of [[false,true,2], [true,false,2], [true,true,0]]) {
    const params = new URLSearchParams(receipt ? 'receipt=1' : '');
    assert.equal(imageCacheParameters(params, {...legacy, image_cache:version}, interactive), null);
    assert.ok(!params.has('images') && !params.has('pixel'));
  }
}
{
  const raw = Buffer.from('+/+/+/+/+/+/+/+/+/+/Ag==', 'base64');
  const reply = Buffer.concat([Buffer.from([0x42]), raw]);
  const packed = Buffer.concat([Buffer.from([0x80]), require('node:zlib').deflateSync(reply)]);
  const v3 = Number(process.argv[2]) === 3;
  for (const [enabled, packet] of [[false, reply], [true, reply.subarray(0,-1)],
        [true, Buffer.concat([reply, Buffer.from([0])])], [true, packed], [true, reply]]) {
    const socket = connect(2, enabled);
    receive(socket, packet.toString('base64'));
    if (enabled && v3 && packet === reply) {
      assert.equal(socket.closed, undefined);
      assert.deepEqual(socket.received, ['h:+/+/+/+/+/+/+/+/+/+/Ag']);
      assert.equal(socket.reuse.wireBytes, 0);
      assert.equal(socket.reuse.until, 0);
      receive(socket, Buffer.from([0x40, 0, 1, 2, 3, 4]).toString('base64'));
      receive(socket, packet.toString('base64'));
      receive(socket, Buffer.from([0x41]).toString('base64'));
      assert.equal(socket.received.length, 4);
      assert.equal(socket.received[2], socket.received[0]);
      assert.equal(socket.received[3], socket.received[1]);
      assert.equal(socket.reuse.wireBytes, 7);
      assert.equal(socket.closed, undefined);
    } else {
      assert.equal(socket.closed, 4002);
      assert.deepEqual(socket.received, []);
    }
  }
}
const probe = connect();
// Keep actual buffers across subsequent decodes, including a shorter frame
// and a dictionary hit after the inflater has overwritten its scratch space.
{
  const retained = connect(), frames = [];
  retained.addEventListener('message', e => frames.push(Buffer.from(e.data)));
  const send = packet => {
    if (Number(process.argv[2]) === 3)
      packet = Buffer.concat([Buffer.from([128]), require('node:zlib').deflateSync(packet)]);
    receive(retained, packet.toString('base64'));
  };
  const a = Buffer.alloc(512, 17), b = Buffer.alloc(256, 29);
  send(Buffer.concat([Buffer.from([1,0,0,2,0]), a]));
  send(Buffer.concat([Buffer.from([1,0,0,1,0]), b]));
  send(Buffer.from([1,0,0,128,0]));
  assert.deepEqual(frames, [a,b,a]);
  frames[0][0] = 42;
  assert.deepEqual(frames[2], a);
  send(Buffer.from([1,0,3,128,0,1]));
  assert.equal(retained.closed, 4002);
  assert.equal(frames.length, 3);
}
receive(probe, rows[1][1]);
for (let i = 0; i < 62; i++) receive(probe, rows[2][1]);
assert.equal(probe.reuse.until, 0);
receive(probe, rows[2][1]);
assert.equal(probe.reuse.until, 1180);
const previews = [];
const compact = {...wheel, fullFrameReady:true, hdScrollQuality:3,
  _fbWidth:1280, _fbHeight:1600, previewMotion(q, hold) { previews.push([q, hold]); }};
hd.checked = false;
for (const until of [80, 81]) {
  const probe = {...compact, standardJPEG:true, standardScrollUntil:until, standardScrollBitsPerMs:1500, health:{limits}};
  for (const t of [0,40,80]) probe.trackHDScroll(t,60);
  assert.equal(probe.standardScrollBitsPerMs, until === 81 ? 1500 : undefined);
  assert.deepEqual(previews.splice(0), until === 81 ? [[3,240]] : []);
}
for (const change of [{}, {standardConstrained:false}, {health:{limits:{}}},
                      {waitingForOutputBoundary:true}, {fullFrameReady:false}]) {
  const probe = {...compact, standardConstrained:true, health:{limits}, ...change};
  probe.trackHDScroll(0, 200);
  probe.trackHDScroll(120, 120);
  probe.trackHDScroll(140, 59);
  assert.deepEqual(previews, []);
  probe.trackHDScroll(160, 1);
  if (!Object.keys(change).length) {
    assert.deepEqual(previews.pop(), [3,240]);
    probe.scrollPreviewQuality = 3;
    probe.trackHDScroll(350, 4);
    assert.deepEqual(previews.pop(), [3,240]);
  }
  assert.deepEqual(previews, []);
}
hd.checked = true;
compact.trackHDScroll(0, 120);
compact.trackHDScroll(30, 59);
assert.deepEqual(previews, []);
compact.trackHDScroll(60, 1);
compact.scrollPreviewQuality = 6;
compact.trackHDScroll(179, 4);
compact.trackHDScroll(299, 4);
assert.deepEqual(previews, [[6,160], [6,160], [6,240]]);
// A fresh large copy keeps small deltas lossless only within this gesture.
const strips = {...compact, scrollPreviewQuality:0, losslessStripBudget:true,
                lastWheelAt:100, copyScrollUntil:260, scrollTravel:180};
strips.trackHDScroll(150,24);
strips.trackHDScroll(259,12);
assert.equal(previews.length, 3);
for (const change of [{copyScrollUntil:260}, {losslessStripBudget:false},
                      {scrollPreviewQuality:6}, {magnitude:25}]) {
  const probe = {...strips, copyScrollUntil:400, ...change};
  probe.trackHDScroll(260, change.magnitude || 8);
  assert.deepEqual(previews.pop(), [6,160]);
}
strips.copyScrollUntil = 400;
strips.trackHDScroll(379, 8);
assert.equal(strips.copyScrollUntil, 0);
assert.equal(previews.length, 3);
const menu = {...compact, ...launch, launchPreviewUntil:1001, inputConnected:() => true};
// Carry the existing menu preview across launch expiry only for a live
// sequence. A pause, new gesture, or finished transition must stay sharp.
for (const [change, code, hold] of [
  [{},'ArrowUp',6], [{scrollPreviewQuality:4},'ArrowDown',4],
  [{lastLaunchArrow:820},'ArrowUp',0], [{},'KeyA',0],
  [{transitionUntil:1000},'ArrowUp',0], [{launchPreviewUntil:0},'ArrowUp',0],
  [{scrollPreviewQuality:0},'ArrowUp',0], [{waitingForOutputBoundary:true},'ArrowUp',0],
]) {
  const probe = {...menu, lastLaunchArrow:910, transitionUntil:1100,
                 launchPreviewUntil:990, scrollPreviewQuality:6, ...change};
  probe.extendLaunchPreview(code);
  if (hold) {
    assert.deepEqual(previews.pop(),[hold,240]);
    assert.equal(probe.transitionUntil,1240);
  }
  assert.equal(previews.length,3);
}
for (const [rate, capability, expected] of [[1500,4,4],[2200,4,6],[1500,undefined,6]]) {
  const probe = {...menu, losslessBitsPerMs:rate, health:{limits:{dock_sweep_quality:capability}}};
  probe.extendLaunchPreview();
  assert.deepEqual(previews.pop(), [expected,1800]);
}
for (const [rate, y, capable, current, preview, panelNarrowUntil, quality=SLOW_SCROLL_QUALITY, sweep, level=sweep ?? 6, panelMediumUntil] of [
  [30000,31,true,0,true,0,6,4,6,1001], [30000,31,true,0,false,0,6,4,6,1000],
  [30000,32,true,0,false,0,6,4,6,1001], [30000,31,false,0,false,0,6,4,6,1001],
  [30000,31,true,0,true,1001,0,4], [1500,31,false,0,false,1001,0,4],
  [30000,31,true,0,true,1001,0], [30000,31,true,0,false,1000,0],
  [30000,31,true,0,true,1001,6], [30000,900,true,0,false,1001,0],
  [4000,31,true,0,true,1001], [4000,31,true,0,true,1000],
  [4000,31,true,0,true,1000,3,4,6], [4000,31,true,0,true,1001,3,4,4],
  [5999,31,true,0,true], [6000,31,true,0,false], [4000,31,false,0,false],
  [4000,32,true,0,false], [4000,31,true,6,false],
  [1500,31,true,0,true], [2500,31,true,0,true,1000,3,4,6], [1500,32,true,0,false],
  [1500,31,false,0,false], [1500,31,true,4,false],
]) {
  const probe = Object.assign(new PointerProbe(), menu, {
    launchPreviewUntil:0, losslessBitsPerMs:rate, framebufferScale:1, panelNarrowUntil, panelMediumUntil, hdScrollQuality:quality,
    health:{limits:{recovery_quality:capable ? 6 : undefined, dock_sweep_quality:sweep}}, scrollPreviewQuality:current,
    previewRegions:{}, _display:{absY:y => y}, _fbHeight:1000, requestInputFrame() {},
  });
  probe._handleMouse({type:'mousedown', button:0, clientY:y});
  if (preview) assert.deepEqual(previews.pop(), [level,480]);
  assert.equal(previews.length,3);
}
// A top-panel click must stop the longer Dock launch timer before
// extendLaunchPreview runs again on the same mouse event.
{
  const probe = Object.assign(new PointerProbe(), menu, {
    transitionUntil:3000, losslessBitsPerMs:4000, framebufferScale:1,
    hdScrollQuality:SLOW_SCROLL_QUALITY, scrollPreviewQuality:MEDIUM_SCROLL_QUALITY,
    health:{limits:{recovery_quality:6}}, previewRegions:{},
    _display:{absY:y => y}, _fbHeight:1000, requestInputFrame() {},
  });
  probe._handleMouse({type:'mousedown', button:0, clientY:12});
  assert.equal(probe.launchPreviewUntil,0);
  assert.equal(probe.transitionUntil,0);
  assert.deepEqual(previews.pop(),[6,480]);
  assert.equal(previews.length,3);
}
for (const [rate, budget, y, enabled] of [
  [4000, true, 900, true], [5000, true, 900, false],
  [Infinity, false, 900, true], [4000, true, 700, false],
]) {
  const probe = Object.assign(new PointerProbe(), menu, {
    launchPreviewUntil:0, losslessBitsPerMs:rate, losslessStripBudget:budget,
    previewRegions:{}, _display:{absY:y => y}, _fbHeight:1000, requestInputFrame() {},
  });
  probe._handleMouse({type:'mousedown', button:0, clientY:y});
  assert.equal(probe.launchPreviewUntil, enabled ? 7000 : 0);
  if (enabled) assert.equal(probe.transitionUntil, 3400);
  if (enabled) assert.deepEqual(previews.pop(), [6,1800]);
}
for (const change of [{fullFrameReady:false}, {waitingForOutputBoundary:true},
                      {inputConnected:() => false}, {launchPreviewUntil:1000}]) {
  ({...menu, ...change}).extendLaunchPreview();
}
assert.equal(previews.length, 3);
// A late Dock frame gets one extension, even if the pointer stays in a gap.
for (const [rate, waiting, own, extend] of [[1000,true,true,true],[2500,true,true,false],
    [1000,false,true,false],[1000,true,false,false]]) {
  const entryTimer = {};
  const probe = {...finish, dockEntryTimer:entryTimer, scrollEnd:own ? entryTimer : {},
    losslessBitsPerMs:rate, awaitingDockPixels:waiting, scrollPreviewQuality:MEDIUM_SCROLL_QUALITY,
    endHDScroll() { this.ended = true; }};
  probe.finishPreview();
  if (extend) {
    assert.equal(probe.ended, undefined);
    assert.equal(probe.scrollEnd.delay, 120);
    clearTimeout(probe.scrollEnd);
    probe.scrollEnd.fn();
  }
  assert.equal(probe.ended, true);
}
for (const replaced of [false,true]) {
  const entryTimer = {};
  const dock = Object.assign(new PointerProbe(), pointer, finish, {
    dockEntryTimer:entryTimer, scrollEnd:entryTimer, losslessBitsPerMs:1000,
    awaitingDockPixels:true, scrollPreviewQuality:MEDIUM_SCROLL_QUALITY,
    _FBU:{encoding:7,y:850,width:128,height:80}, rectComplete:true,
    endHDScroll() { this.ended = true; }
  });
  dock.finishPreview();
  const grace = dock.scrollEnd;
  if (replaced) {
    clearTimeout(grace);
    dock.previewMotion(MEDIUM_SCROLL_QUALITY);
  }
  const current = dock.scrollEnd;
  dock._handleDataRect();
  assert.ok(!timers.has(grace));
  if (replaced) assert.equal(dock.scrollEnd,current);
  else {
    assert.equal(dock.scrollEnd.delay,0);
    clearTimeout(dock.scrollEnd);
    dock.scrollEnd.fn();
    assert.ok(dock.ended);
  }
}
// A Dock response can precede a cold window by more than the ordinary
// idle timeout. Do not mistake an update already in flight for that window.
{
  const saved = {now,rfb};
  for (const mode of ['late','idle','dockOnly','content','partial','otherClick',
      'panel','layout','closed','hidden','fast','unsupported','stale','wheel']) {
    now = 1000;
    const previous = {time:940,bytes:0};
    const p = rfb = Object.assign(new PointerProbe(), launch, finish, wheel, {
      inputConnected:()=>true, fullFrameReady:true, _fbWidth:1280, _fbHeight:1600,
      _display:{absY:y=>y}, previewRegions:{}, framebufferScale:2,
      losslessBitsPerMs:mode==='fast' ? 2200 : 2000, hdScrollQuality:3,
      health:{receivedBytes:15000,limits:{recovery_quality:6, dock_sweep_quality:mode==='unsupported' ? 0 : 4}},
      frameStart:previous, scrollPreviewQuality:0, requests:0,
      requestInputFrame(){this.requests++;}, _sendEncodings(){},
      endHDScroll(){this.ended = now;}
    });
    p._handleMouse({type:'mousedown', button:0, clientY:1510});
    const draw = (y, width, height, complete = true) => {
      p.rectComplete = complete;
      p._FBU = {encoding:7,x:15,y,width,height};
      p._handleDataRect();
    };
    assert.equal(p.scrollEnd.delay,1800);
    assert.equal(p.transitionUntil,3400);
    assert.equal(p.requests,1);
    draw(400,800,80);
    p.frameStart = null;
    if (mode!=='idle') draw(1450,320,60,mode!=='partial');
    draw(0,1,1);
    draw(15,35,15);
    if (mode==='content') {
      draw(240,600,90);
      draw(1450,320,60);
    }
    if (mode==='layout') p.waitingForOutputBoundary = true;
    if (mode==='closed') p.inputConnected = ()=>false;
    if (mode==='stale') rfb = null;
    if (mode==='otherClick') p._handleMouse({type:'mousedown', button:0, clientY:400});
    if (mode==='panel') p._handleMouse({type:'mousedown', button:0, clientY:20});
    if (mode==='wheel') p.trackHDScroll(1200,8);
    document.hidden = mode==='hidden';
    now = 2800;
    clearTimeout(p.scrollEnd);
    p.finishPreview();
    if (mode==='late' || mode==='dockOnly') {
      assert.equal(p.ended,undefined);
      for (let step=1; step<=5; step++) {
        assert.equal(p.scrollEnd.delay,120);
        clearTimeout(p.scrollEnd);
        now += 120;
        if (mode==='late' && step===3) {
          draw(180,800,140);
          p.transitionFrameAt = now;
        }
        p.scrollEnd.fn();
      }
      assert.equal(p.ended,3400);
      assert.equal(p.requests,1);
    } else assert.equal(p.ended,2800,mode);
    document.hidden = false;
  }
  now=saved.now; rfb=saved.rfb;
}

// A late first window gets time to finish. An idle window still settles
// immediately, and continuous traffic cannot defer restoration indefinitely.
// Only the crossing from the Dock into a pane starts the grace period.
// Subsequent pointer jitter cannot refresh it or bypass the launch cap.
const pane = Object.assign(new PointerProbe(), pointer, finish, {
  transitionUntil:3400, launchUntil:4000, launchPreviewUntil:7000,
  transitionFrameAt:2000, endHDScroll() { this.ended = true; },
});
now = 2500;
pane._sendMouse(300,500,0);
assert.equal(pane.launchEntryAt, 2500);
now = 3050;
pane._sendMouse(301,500,0);
pane.finishPreview();
assert.equal(pane.ended, undefined);
assert.equal(pane.scrollEnd.delay, 120);
clearTimeout(pane.scrollEnd);
now = 3170;
pane.finishPreview();
assert.equal(pane.ended, true);
pane.ended = false;
pane._sendMouse(300,950,0);
pane._sendMouse(300,500,0);
assert.equal(pane.launchEntryAt, 3170);
now = 3400;
pane.finishPreview();
assert.equal(pane.ended, true);
const busy = {...finish, transitionUntil:3400, transitionFrameAt:2800,
  endHDScroll() { this.ended = true; }};
now = 3000;
busy.finishPreview();
assert.equal(busy.scrollEnd.delay, 120);
assert.equal(busy.ended, undefined);
clearTimeout(busy.scrollEnd);
now = 3040;
busy.finishPreview();
assert.equal(busy.ended, true);
busy.ended = false;
busy.frameStart = {};
now = 3400;
busy.finishPreview();
assert.equal(busy.ended, true);
now = 1000;
menu.extendLaunchPreview();
assert.deepEqual(previews.pop(), [6,1800]);
assert.equal(menu.transitionUntil, 3000);
menu.trackHDScroll(1000, 4);
assert.equal(menu.launchPreviewUntil, 0);
assert.equal(menu.transitionUntil, 0);
assert.deepEqual(previews.pop(), [6,240]);
const shrink = {...compact, resizePreviewUntil:1500, lastWheelAt:0};
shrink.trackHDScroll(1000, 12);
assert.deepEqual(previews.pop(), [6,1500]);
shrink.trackHDScroll(1030, 168);
assert.deepEqual(previews.pop(), [6,160]);
shrink.trackHDScroll(1500, 12);
assert.deepEqual(previews.pop(), [6,240]);
const narrow = {...compact, health:{limits}, losslessBitsPerMs:1500, lastWheelAt:0,
  _fbWidth:2240, _fbHeight:1408};
// An isolated pixel step can start a refinable preview before the
// sustained threshold. Keep fine motion, line notches and stock links lossless.
for (const [step, discrete, change, expected] of [
    [60,false,{},true], [59,false,{},false], [60,true,{},false],
    [60,false,{health:{limits}},false], [60,false,{hdScrollQuality:6},false],
    [60,false,{_fbWidth:1280},false], [60,false,{lastWheelAt:950},false],
    [60,false,{waitingForOutputBoundary:true},false]]) {
  const calls = [];
  const probe = {...narrow, health:{limits:{...limits,recovery_quality:6}},
    scrollPreviewQuality:0, previewMotion(q,hold) { calls.push([q,hold]); }, ...change};
  probe.trackHDScroll(1000,step,discrete);
  assert.deepEqual(calls, expected ? [[6,240]] : []);
}
// A single 50 px wheel step should get the same bounded preview as
// a larger pixel gesture. A continuing finger sample stays precise.
for (const pixelNotch of [false, true]) {
  const calls = [];
  const probe = {...narrow, health:{limits:{...limits,recovery_quality:6}},
    scrollPreviewQuality:0, previewMotion(q,hold) { calls.push([q,hold]); }};
  probe.trackHDScroll(1000,50,pixelNotch,pixelNotch);
  assert.deepEqual(calls, pixelNotch ? [[6,240]] : []);
}
// Limit quality zero to exporters that restore it and rapid wheel streams.
for (const [capable, rate, interval, discrete, expected] of [
  [true, 1500, 99, true, true], [true, 1500, 100, true, false],
  [false, 1500, 40, true, false], [true, 2200, 40, true, false],
  [true, 1500, 40, false, true],
]) {
  let restores = 0;
  const probe = {...narrow, fastWheel:false, losslessBitsPerMs:rate,
    health:{limits:capable ? {...limits,fast_scroll_quality:0} : limits},
    previewMotion(q) { this.scrollPreviewQuality = q; },
    _sendEncodings() { restores++; }};
  probe.trackHDScroll(1000, 120, discrete);
  assert.ok(!probe.fastWheel);
  probe.trackHDScroll(1000 + interval, 120, discrete);
  assert.equal(probe.fastWheel, expected);
  probe.trackHDScroll(1010 + interval, 8);
  assert.ok(!probe.fastWheel);
  assert.equal(restores, Number(expected));
  // The 430 ms refinement timer is still active when a second burst begins.
  probe.trackHDScroll(1250, 120, discrete);
  assert.ok(!probe.fastWheel);
  probe.trackHDScroll(1250 + interval, 120, discrete);
  assert.equal(probe.fastWheel, expected);
  probe.trackHDScroll(1250 + 2*interval, 120, discrete);
  assert.equal(restores, 2 * Number(expected)); // one restore, one re-entry
  clearTimeout(probe.scrollTailPull);
}
// Only large sustained notches on a WebP-capable quality-3 feed
// need extra time for the final browser commit before snapshotting.
for (const [rate, webp, discrete, step, hold] of [
  [4000,true,true,57,360], [4000,false,true,57,240], [4000,true,false,57,240],
  [4000,true,true,49,240], [1500,true,true,57,430],
]) {
  const probe = {...narrow, losslessBitsPerMs:rate, lastWheelAt:960, scrollTravel:180,
    health:{limits:{constrained_scroll_quality:1,lossless_webp:webp}},
    previewMotion(q,ms) { this.hold = ms; }, _sendEncodings() {}};
  probe.trackHDScroll(1000,step,discrete);
  assert.equal(probe.hold,hold);
  assert.equal(!!probe.scrollTailPull, hold > 240);
  clearTimeout(probe.scrollTailPull);
}
// Only shorten the lead-in for a rapid pair on a refinable, large HD
// preview. One isolated step and fine adjustments retain their quality.
for (const [interval,step,rate,fast,expected,busy=false,constrained=1] of [
  [40,60,1000,0,true], [40,60,1000,0,true,true],
  [40,60,1000,0,false,false,null], [99,60,1799,0,true], [99,60,2199,0,true], [100,60,1000,0,false],
  [40,59,1000,0,false], [40,60,1800,0,true], [40,60,2200,0,false], [40,59,2000,0,false], [40,60,1000,undefined,false],
]) {
  const probe = {...narrow, losslessBitsPerMs:rate, fastWheel:false, scrollPreviewQuality:0,
    pulls:0, requestInputFrame() { this.pulls++; return true; },
    health:{limits:{constrained_scroll_quality:constrained, recovery_quality:6, fast_scroll_quality:fast}},
    previewMotion(q,hold) { this.scrollPreviewQuality = q; this.hold = hold; }, _sendEncodings() {}};
  probe.trackHDScroll(1000,60);
  assert.equal(probe.scrollPreviewQuality,6);
  assert.equal(probe.hold,240);
  if (busy) probe.frameStart = {};
  probe.trackHDScroll(1000+interval,step);
  assert.equal(probe.fastWheel,expected);
  assert.equal(probe.scrollPreviewQuality,expected ? 3 : 6);
  assert.equal(probe.hold,expected ? 430 : 240);
  assert.equal(probe.pulls,Number(expected && !busy));
  probe.trackHDScroll(1010+interval,8);
  assert.ok(!probe.fastWheel);
  clearTimeout(probe.scrollTailPull);
}
// Three-line notches can expose a large strip before 180 units accumulate.
// Advance only a live preview on a slow, refinable high-latency link.
for (const [change, expected] of [
  [{},3], [{losslessBitsPerMs:2499},6], [{losslessBitsPerMs:6001},6], [{initRoundTripMs:59},6],
  [{_fbWidth:1280},6], [{health:{limits}},6], [{scrollPreviewQuality:0},0],
]) {
  const probe = {...narrow, losslessBitsPerMs:4000, initRoundTripMs:90, scrollPreviewQuality:6,
    health:{limits:{...limits, recovery_quality:6, fast_scroll_quality:0}},
    requestInputFrame() { return true; }, previewMotion(q) { this.scrollPreviewQuality = q; }, ...change};
  probe.trackHDScroll(1000,57,true);
  assert.equal(probe.scrollPreviewQuality,change.scrollPreviewQuality ?? 6);
  probe.trackHDScroll(1040,57,true);
  assert.equal(probe.scrollPreviewQuality,expected);
  assert.ok(!probe.fastWheel);
  clearTimeout(probe.scrollTailPull);
}
// Without the isolated-step preview a stream must cross the sustained travel
// threshold before reducing quality. Fine motion immediately restores it.
for (const [rate, step, expected] of [[1500,60,true],[1799,60,true],[1800,60,true],[2199,60,true],[2200,60,false],[1500,59,false]]) {
  const probe = {...narrow, losslessBitsPerMs:rate, fastWheel:false,
    health:{limits:{...limits,fast_scroll_quality:0}},
    previewMotion(q) { this.scrollPreviewQuality = q; }, _sendEncodings() {}};
  for (let i=0; i<4; ++i) {
    probe.trackHDScroll(1000+i*40,step,false);
    assert.equal(probe.fastWheel, expected && i >= 2);
  }
  probe.trackHDScroll(1160,12,false);
  assert.ok(!probe.fastWheel);
  clearTimeout(probe.scrollTailPull);
}
// Rounded intervals from a delayed Chrome wheel stream. One late event
// inside a gesture must not renegotiate quality twice.
for (const [intervals, transitions] of [
  [[47,37,29,102,29,14,36,98,24,13,3,198,49,36], [false,true]],
  [[20,46,66,108,76,48], []],
  [[40,119,100], [false]],
  [[40,120,40], [false,true]],
]) {
  const changes = [];
  const probe = {...narrow, fastWheel:false, scrollPreviewQuality:0,
    health:{limits:{...limits,fast_scroll_quality:0}},
    previewMotion(q) { this.scrollPreviewQuality = q; },
    _sendEncodings() { changes.push(this.fastWheel); }};
  let t = 1000;
  probe.trackHDScroll(t, 120, true);
  for (const dt of intervals) probe.trackHDScroll(t += dt, 120, true);
  assert.deepEqual(changes, transitions);
  clearTimeout(probe.scrollTailPull);
}
// Replay scroll-pair-pv1ijz0h. A short normal paint precedes a long gap.
// Wheel delivery can run on either side of the resumed paint callback.
for (const [gap, paints, expected] of [
  [144,[12],[]], [144,[12,144],[]], [191,[7,25,191],[]],
  [181,[36,71,78,104,120,148,164],[false]], [220,[12],[false]],
  [144,[25],[false]], [144,[24],[]],
]) {
  const changes = [];
  const probe = {...narrow, fastWheel:false, scrollPreviewQuality:0,
    health:{limits:{...limits,fast_scroll_quality:0}},
    previewMotion(q) { this.scrollPreviewQuality = q; },
    _sendEncodings() { changes.push(this.fastWheel); }};
  const frames = [];
  animationFrame = fn => frames.push(fn);
  const start = now;
  for (const offset of [0,40,80]) probe.trackHDScroll(now = start + offset,120,true);
  for (const delay of paints) {
    now = start + 80 + delay;
    for (const paint of frames.splice(0)) paint();
  }
  probe.trackHDScroll(now = start + 80 + gap,120,true);
  assert.deepEqual(changes,expected,JSON.stringify({gap,paints}));
  if (!expected.length) {
    for (const paint of frames.splice(0)) paint();
    probe.trackHDScroll(now += 144,120,true);
    assert.deepEqual(changes,[false]);
  }
  clearTimeout(probe.scrollTailPull);
}
animationFrame = fn => fn();
// Replay scroll-pair-7f_o6vl3. A busy viewer tab delivers no
// animation frame between two notches, but paints during the real pause.
for (const [gap, frameDelay, expected] of [
  [132, null, []], [132, 128, []], [132, 16, [false]],
  [125, 42, [false]], [180, null, [false]],
]) {
  const changes = [];
  const probe = {...narrow, fastWheel:false, scrollPreviewQuality:0,
    health:{limits:{...limits,fast_scroll_quality:0}},
    previewMotion(q) { this.scrollPreviewQuality = q; },
    _sendEncodings() { changes.push(this.fastWheel); }};
  const frames = [];
  animationFrame = fn => frames.push(fn);
  const start = now;
  for (const offset of [0, 40, 80, 189]) probe.trackHDScroll(now = start + offset, 120, true);
  if (frameDelay !== null) {
    now += frameDelay;
    for (const paint of frames.splice(0)) paint();
  }
  probe.trackHDScroll(now = start + 189 + gap, 120, true);
  assert.deepEqual(changes, expected, JSON.stringify({gap, frameDelay}));
  // A second gap cannot reuse the first stall, even if its callback
  // finally runs after the new wheel event.
  if (!expected.length) {
    for (const paint of frames.splice(0)) paint();
    probe.trackHDScroll(now += 132, 120, true);
    assert.deepEqual(changes, [false]);
  }
  probe.trackHDScroll(now + 10, 8);
  assert.equal(probe.fastWheel, false);
  clearTimeout(probe.scrollTailPull);
  now = start;
  animationFrame = fn => fn();
}
narrow.trackHDScroll(1000, 120);
narrow.trackHDScroll(1040, 60);
assert.deepEqual(previews.pop(), [3,430]);
let tails = 0;
narrow.requestInputFrame = () => ++tails;
narrow.scrollPreviewQuality = 3;
assert.equal(timers.size, 1);
assert.equal(narrow.scrollTailPull.delay, 265);
narrow.scrollTailPull.fn();
assert.equal(tails, 0);
rfb = narrow;
narrow.trackHDScroll(1080, 120);
assert.equal(timers.size, 1);
narrow.scrollTailPull.fn();
assert.equal(tails, 1);
narrow.trackHDScroll(1110, 12);
assert.equal(timers.size, 0);
// Replay the final update starts relative to release in w3x5x16q and
// 4cyho_am. A current frame, competing timer or disconnected viewer
// must still restore immediately without starting another request.
{
  const saved = {now,rfb};
  for (const [offset, change, delay] of [
    [-118, {}, 240], [-247, {}, 240], [392, {}, 0], [0, {}, 0],
    [-42, {frameStart:{time:1010}}, 0], [-99, {frameStart:{time:937}}, 240], [-42, {fastWheel:false}, 0],
    [-42, {wheelTailTimer:{}}, 0], [-42, {offline:true}, 0],
    [-42, {late:240}, 0], [-42, {late:185}, 55], [-42, {refused:true}, 0],
  ]) {
    const timer = {};
    let ended = 0, requested = 0;
    now = 1430 + (change.late || 0);
    const tail = {...finish, fastWheel:true, scrollEnd:timer, wheelTailTimer:timer,
      lastWheelAt:1000, lastWheelFrameStart:1000+offset, ...change,
      requestInputFrame(){ ++requested; return !change.refused; }, endHDScroll(){ ++ended; }};
    rfb = change.offline ? null : tail;
    tail.finishPreview();
    assert.equal(requested, delay || change.refused ? 1 : 0);
    if (delay) {
      assert.equal(ended,0);
      assert.equal(tail.scrollEnd.delay,delay);
      clearTimeout(tail.scrollEnd);
      now += delay;
      tail.scrollEnd.fn();
      assert.equal(requested,1);
    }
    assert.equal(ended,1);
  }
  now = saved.now;
  rfb = saved.rfb;
}
// Cover the initial round trip of a sustained large HD scroll. Old
// links, first notches, unfinished frames and the steady state keep
// their normal pull schedule. A second gesture gets its own budget.
for (const [change, expected] of [
    [{},true], [{initRoundTripMs:59},false], [{initRoundTripMs:60},true],
    [{losslessBitsPerMs:2499},false], [{losslessBitsPerMs:2500},true],
    [{losslessBitsPerMs:6000},true], [{losslessBitsPerMs:6001},false],
    [{health:{limits}},false], [{initialPullDeferred:true},false],
    [{frameStart:{}},false], [{continuousUpdatesSupported:true},false],
    [{waitingForOutputBoundary:true},false], [{fullFrameReady:false},false],
    [{_fbWidth:1280},false], [{hdScrollQuality:6},false],
]) {
  let at;
  const sent = [];
  const burst = {...narrow, health:{limits:{...limits, recovery_quality:6}},
    initRoundTripMs:80, losslessBitsPerMs:4900, scrollPreviewQuality:0,
    lastWheelAt:0, previewMotion(q) { this.scrollPreviewQuality = q; },
    requestInputFrame() { sent.push(at); return true; }, ...change};
  for (at of [1000, 1020, 1039, 1040, 1095, 1096, 1152, 1180, 1300, 1320, 1340])
    burst.trackHDScroll(at,60);
  assert.deepEqual(sent, expected ? [1040,1340] : []);
  clearTimeout(burst.scrollTailPull);
}
for (const [step, at, expected] of [[60,95,1],[60,96,0],[59,80,0]]) {
  let sent = 0;
  const burst = {...narrow, health:{limits:{...limits, recovery_quality:6}},
    initRoundTripMs:80, losslessBitsPerMs:4900, scrollPreviewQuality:0,
    lastWheelAt:0, previewMotion(q) { this.scrollPreviewQuality = q; },
    requestInputFrame() { sent++; return true; }};
  for (const t of [0,70,at]) burst.trackHDScroll(1000+t,step);
  assert.equal(sent,expected);
  clearTimeout(burst.scrollTailPull);
}
// A cache hit during a slow transfer must not queue an extra frame.
// Preserve the regular pull and resume speculation once the link drains.
for (const [elapsed, age, expected, initRoundTripMs] of [
  [90,89,0], [90,90,1], [89,20,1], [80,79,0,80], [80,80,1,80],
  [59,20,1,8], [60,59,0,8], [121,119,0,230], [121,120,1,230],
]) {
  let requests = 0;
  const probe = {...narrow, health:{limits:{...limits,fast_scroll_quality:0}},
    imageReuse:{until:2000}, fastWheel:true, lastNotch:true, lastWheelAt:960,
    lastFragmentMs:elapsed, lastFragmentEnd:1000-age, scrollTravel:240, initRoundTripMs,
    previewMotion(){}, requestInputFrame(){ requests++; return true; }};
  probe.trackHDScroll(1000,120,true);
  assert.equal(requests,expected);
  clearTimeout(probe.scrollTailPull);
}
let pulls = 0;
Object.assign(wheel, {imageReuse:probe.reuse, fullFrameReady:true, hdScrollQuality:3,
  _fbWidth:2240, _fbHeight:1408, previewMotion(q, hold) { assert.equal(hold, 240); }, requestInputFrame() {pulls++; return true;}});
for (const t of [1000, 1020]) wheel.trackHDScroll(t, 60);
assert.equal(pulls, 0);
for (const t of [1040, 1050, 1071]) wheel.trackHDScroll(t, 60);
assert.equal(pulls, 1);
wheel.trackHDScroll(1072, 60);
assert.equal(pulls, 2);
for (const key of ['frameStart','initialPullDeferred','continuousUpdatesSupported','waitingForOutputBoundary']) {
  wheel[key] = true;
  wheel.trackHDScroll(1110, 60);
  wheel[key] = false;
}
wheel.trackHDScroll(1180, 60);
assert.equal(pulls, 2);
wheel.smallCopyUntil = 1300;
wheel.trackHDScroll(1190, 25);
assert.equal(pulls, 2);
wheel.trackHDScroll(1200, 24);
wheel.trackHDScroll(1255, 12);
assert.equal(pulls, 3);
wheel.trackHDScroll(1256, 12);
wheel.trackHDScroll(1320, 12);
assert.equal(pulls, 4);
wheel.scrollPreviewQuality = 3;
wheel.smallCopyUntil = 1580;
wheel.trackHDScroll(1470, 12);
assert.equal(pulls, 4); // first input after a pause
wheel.trackHDScroll(1510, 12);
assert.equal(pulls, 5);
wheel.trackHDScroll(1550, 12);
wheel.trackHDScroll(1590, 12);
assert.equal(pulls, 5); // rate limit, then copy expiry
wheel.smallCopyUntil = 1710;
wheel.scrollPreviewQuality = 6;
wheel.trackHDScroll(1630, 12);
assert.equal(pulls, 5);
// A previous slow transfer can outlast several small scroll updates.
// The most recent copy is valid for 120 ms. Replenish the request only
// on a continuing gesture, with at least 56 ms between successful pulls.
{
  const stream = change => ({
    trackHDScroll:wheel.trackHDScroll, fullFrameReady:true, _fbWidth:2240, _fbHeight:1408,
    scrollPreviewQuality:3, scrollTravel:240, lastWheelAt:960, smallCopyUntil:1120,
    lastFragmentMs:10, hdPressure:{until:4000}, requests:0,
    previewMotion(quality, hold) { assert.equal(quality,3); assert.equal(hold,500); },
    requestInputFrame() { this.requests++; return true; }, ...change
  });
  const moving = stream({});
  for (const at of [1000, 1055, 1056, 1120]) moving.trackHDScroll(at,12);
  assert.equal(moving.requests, 2);
  assert.equal(moving.nextReusePull, 1112);
  assert.equal(moving.hdPressure.until, 4000);
  for (const change of [{lastWheelAt:880}, {frameStart:{}}, {initialPullDeferred:true},
      {continuousUpdatesSupported:true}, {smallCopyUntil:1000}, {nextReusePull:1001},
      {lastFragmentMs:45}, {waitingForOutputBoundary:true}, {hidden:true}, {magnitude:25}]) {
    const current = stream(change);
    document.hidden = !!change.hidden;
    current.trackHDScroll(1000, change.magnitude || 12);
    document.hidden = false;
    assert.equal(current.requests, 0);
  }
  const busy = stream({requestInputFrame() { return false; }});
  busy.trackHDScroll(1000,24);
  assert.equal(busy.nextReusePull, undefined);
}

function roundTrip(rows, pixel) {
  const socket = connect(pixel);
  assert.equal(socket.reuse.until, 0);
  for (const [original, encoded] of rows) {
    receive(socket, encoded);
    assert.deepEqual(socket.received.splice(0), [original]);
  }
  assert.equal(socket.closed, undefined);
  const wireTotal = rows.reduce((sum, [, packet]) => sum + Buffer.from(packet, 'base64').length, 0);
  assert.equal(socket.reuse.wireBytes, wireTotal);
  socket.dispatchEvent(new MessageEvent('message', {data:'probe'}));
  assert.deepEqual(socket.received, ['probe']);
  assert.equal(socket.reuse.wireBytes, wireTotal);
}
roundTrip(rows);
roundTrip(pixelRows, true);
roundTrip(repeats, 2);
if (Number(process.argv[2]) === 3) {
  const reusable = connect(2);
  reusable.addEventListener('message', e => new Uint8Array(e.data).fill(0));
  for (const [original, encoded] of repeats.slice(0, 2)) {
    receive(reusable, encoded);
    assert.deepEqual(reusable.received.splice(0), [original]);
  }
  receive(reusable, Buffer.from([0x41, 0]).toString('base64'));
  assert.equal(reusable.closed, 4002);
  const legacy = connect(1);
  receive(legacy, repeats[0][1]);
  receive(legacy, repeats[1][1]);
  assert.deepEqual(legacy.received, [repeats[0][0]]);
  assert.equal(legacy.closed, 4002);
}
const short = Number(process.argv[2]) >= 2 ? 127 : 255;
const undersize = Buffer.concat([Buffer.from([1,0,0,0,short]), Buffer.alloc(short)]);
const bad = [rows[2][1], '', 'AQ==', 'IQ==', undersize.toString('base64')];
if (Number(process.argv[2]) === 3) {
  const packed = Buffer.from(rows.find(([,b]) => Buffer.from(b,'base64')[0] === 128)[1], 'base64');
  const oversized = require('node:zlib').deflateSync(Buffer.alloc(16514));
  const corrupt = Buffer.from(packed);
  corrupt[corrupt.length - 1] ^= 1;
  for (const bytes of [packed.subarray(0,-1), corrupt, Buffer.concat([packed, Buffer.from([0])]),
                       Buffer.concat([Buffer.from([128]), oversized])]) bad.push(bytes.toString('base64'));
}
for (const [pixel, invalid] of [...bad.map(packet => [false, packet]), ...invalidPixels]) {
  const fresh = connect(pixel);
  receive(fresh, invalid);
  assert.equal(fresh.closed, 4002);
  receive(fresh, rows[0][1]);
  assert.deepEqual(fresh.received, []);
}
"""
    def encode_rows(pairs):
        return [[base64.b64encode(b).decode() for b in row] for row in pairs]

    pixels, invalid, repeats = pixel_frames(version, trace_type, first, webp)
    rows = encode_rows(zip(messages, wire_frames))
    cases = [rows, encode_rows(pixels), [(flag, base64.b64encode(packet).decode()) for flag, packet in invalid],
             encode_rows(repeats)]
    if version == 3:
        pako = ROOT/'.local/remote/usr/share/novnc/vendor/pako/lib/zlib'
        decoder = (f"const ZStream = require({json.dumps(str(pako/'zstream.js'))}).default;\n"
                   f"const {{inflateInit, inflate, inflateEnd, Z_OK, Z_STREAM_END}} = require({json.dumps(str(pako/'inflate.js'))});\n"
                   + decoder)
    # The viewer and probes together can exceed Linux's per-argument limit.
    with tempfile.NamedTemporaryFile(mode='w', suffix='.cjs') as script:
        script.write(decoder + test)
        script.flush()
        subprocess.run(['node', script.name, str(version)], input=json.dumps(cases).encode(), check=True)
    print(f'{len(rows)} image cache v{version} frames passed')


if __name__ == '__main__':
    check_motion_timing()
    check_alignment()
    check_replay()
    for version in (1, 2, 3):
        verify(version)
