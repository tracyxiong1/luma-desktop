#!/usr/bin/env python3
"""Measure browser input to decoded canvas and optional Xvfb window pixels."""
import argparse
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
import json
import math
import os
from pathlib import Path
import random
import runpy
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from capture import capture
from control_client import ControlClient
from measurement_clock import CLOCK_GUARD_NS, CLOCK_MAX_WIDTH_NS, clock_anchors, clock_bounds
from measurement_window import browser_pixel, build_host_marker, calibrate_browser_window, browser_window_pid
from network_fault import FaultProxy
from remote_measurement import (DEFAULT_LINKS, MODES, NETWORK_PROFILES, ViewerMeasurement, check_capture,
                                framebuffer_update_mode, frame_encoding_history, launch_flags, link_mode,
                                set_fixed_viewer_size)
from releasectl import CHROMIUM_RUNTIME, Releases
from qt_runtime import prepare
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
LOAD_TITLES = ('Luma Notes', 'Luma GTK Probe', 'Luma Chromium Probe', 'Luma X11 Probe',
               'Luma Render Probe', 'Latency load motion A', 'Latency load motion B', 'Latency load static')
DUAL_SIZE = (2400, 1000)
SECONDARY_SCALE = 1.25
LOSS_ORIGIN_NAMESPACE = 'LUMA_LATENCY_LOSS_ORIGIN_NETNS'


def isolate_tcp_packet_loss():
    namespace = os.readlink('/proc/self/ns/net')
    caller = os.environ.get(LOSS_ORIGIN_NAMESPACE)
    if caller is None:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', **{LOSS_ORIGIN_NAMESPACE: namespace})
        os.execvpe('unshare', [
            'unshare', '--user', '--map-current-user', '--keep-caps', '--net', '--',
            'setpriv', '--bounding-set=-all,+net_admin', '--inh-caps=-all,+net_admin',
            '--ambient-caps=-all,+net_admin', '--',
            sys.executable, '-B', str(Path(__file__).resolve()), *sys.argv[1:],
        ], env)
    interfaces = json.loads(subprocess.check_output(['ip', '-j', 'link', 'show'], text=True))
    if caller == namespace or [link['ifname'] for link in interfaces] != ['lo']:
        raise RuntimeError('TCP packet loss requires a fresh network namespace with only loopback')
    # Keep CAP_NET_ADMIN for shaping without granting filesystem permission overrides to browser children.
    bounding = next(line.split()[1] for line in Path('/proc/self/status').read_text().splitlines()
                    if line.startswith('CapBnd:'))
    if int(bounding, 16) != 1 << 12:
        raise RuntimeError('TCP packet loss requires CAP_NET_ADMIN as the only retained capability')
    subprocess.run(['ip', 'link', 'set', 'dev', 'lo', 'mtu', '1500', 'up'], check=True)
    subprocess.run(['ethtool', '-K', 'lo', 'tso', 'off', 'gso', 'off', 'gro', 'off'], check=True)
    return namespace


def configure_tcp_packet_loss(port, percent):
    # Keep browser automation, capture, and the relay-to-gateway leg out of netem.
    subprocess.run(['tc', 'qdisc', 'add', 'dev', 'lo', 'root', 'handle', '1:', 'prio',
                    'bands', '2', 'priomap', *(['0'] * 16)], check=True)
    subprocess.run(['tc', 'qdisc', 'add', 'dev', 'lo', 'parent', '1:2', 'handle', '20:',
                    'netem', 'loss', 'random', f'{percent}%'], check=True)
    for endpoint in ('sport', 'dport'):
        subprocess.run(['tc', 'filter', 'add', 'dev', 'lo', 'parent', '1:', 'protocol', 'ip', 'prio', '1', 'u32',
                        'match', 'ip', 'protocol', '6', '0xff', 'match', 'ip', endpoint, str(port), '0xffff',
                        'flowid', '1:2'], check=True)


def tcp_packet_counters():
    queues = json.loads(subprocess.check_output(['tc', '-s', '-j', 'qdisc', 'show', 'dev', 'lo'], text=True))
    queue = next(item for item in queues if (item['kind'], item['handle']) == ('netem', '20:'))
    return {field: queue[field] for field in ('packets', 'drops', 'bytes', 'overlimits')}


def calibrate(rate, delay):
    payload = random.Random(20261106).randbytes(1024 * 1024)
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def setup(self):
            super().setup()
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        def do_GET(self):
            body = b'pong' if self.path == '/ping' else payload
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    proxy = FaultProxy(server.server_port, delay=delay, bits_per_second=rate)
    try:
        started = time.monotonic()
        with urllib.request.urlopen(proxy.url(''), timeout=10) as response:
            received = response.read()
        elapsed = time.monotonic() - started
        assert received == payload
        ideal = (len(payload) * 8 / rate if rate is not None else 0) + delay
        # Scheduling may slow the relay, but it must not bypass its bit budget.
        assert elapsed >= ideal * .95, (elapsed, ideal)
        roundtrips = []
        connection = HTTPConnection('127.0.0.1', proxy.port, timeout=3)
        try:
            for index in range(11):
                started = time.monotonic()
                connection.request('GET', '/ping')
                assert connection.getresponse().read() == b'pong'
                if index:  # First request headers establish the relay.
                    roundtrips.append((time.monotonic() - started) * 1000)
        finally:
            connection.close()
        expected_ms = delay * 2000
        assert min(roundtrips) >= expected_ms * .95
        assert max(roundtrips) < expected_ms + 30, roundtrips
        return {'bytes': len(payload), 'sha256': hashlib.sha256(received).hexdigest(),
                'rate_bits_per_second': rate, 'one_way_delay_seconds': delay,
                'elapsed_seconds': elapsed, 'ideal_payload_seconds': ideal,
                'observed_payload_bits_per_second': len(payload) * 8 / elapsed,
                'relative_to_ideal': elapsed / ideal, 'small_message_rtt_ms': roundtrips, 'passed': True}
    finally:
        proxy.close()
        server.shutdown()
        server.server_close()
        worker.join(3)


OBSERVER = """async ({marker, sequence, rfbTiming, rfbRectangles, deliveryTiming, motionPoints, inputKind, windowPixelsOnly}) => {
  if (window.latency) window.latency.stop();
  const canvas = document.querySelector('#desktop canvas');
  const ctx = windowPixelsOnly ? null : canvas.getContext('2d');
  let active = true, raf, pending = null;
  const {left, top, width, columns} = marker;
  function barcode() {
    const rgb = ctx.getImageData(left, top, width, 1).data;
    if (rgb[0] !== 128 || rgb[1] !== 128 || rgb[2] !== 128) return null;
    let value = 0;
    for (let bit = 0; bit < 16; bit++) {
      const offset = columns[bit] * 4;
      if (rgb[offset] + rgb[offset + 1] + rgb[offset + 2] > 384) value += 1 << bit;
    }
    return value;
  }
  let initial = windowPixelsOnly ? sequence : barcode();
  const readyUntil = performance.now() + 6000;
  while (initial !== sequence && performance.now() < readyUntil) {
    await new Promise(requestAnimationFrame);
    initial = barcode();
  }
  if (initial !== sequence) return initial;
  const state = {samples: [], error: null, sequence, initial};

  let restoreRfb = () => {};
  if (deliveryTiming) {
    // Luma reports the exact RFB byte range. Only credit an update when it
    // intersects the marker and its completed pixels identify this click.
    const delivered = ({detail}) => {
      if (!pending || pending.rfb || detail.pending || detail.truncated || detail.start_ms < pending.start_ms) return;
      if (!detail.rectangles.some(([x,y,w,h]) => y <= top && top < y+h && x < left+width && left < x+w)) return;
      if (barcode() !== pending.sequence) return;
      const {rectangles, ...matched} = detail;
      pending.rfb = matched;
    };
    canvas.addEventListener('luma-delivery', delivered);
    canvas.dataset.lumaDeliveryTrace = '1';
    restoreRfb = () => {
      canvas.removeEventListener('luma-delivery', delivered);
      delete canvas.dataset.lumaDeliveryTrace;
    };
  }
  if (rfbTiming) {
    const {default: RFB} = await import('/novnc/core/rfb.js');
    const update = RFB.prototype._framebufferUpdate;
    const rectangle = RFB.prototype._handleRect;
    let incoming = null;
    let restoreFlip = () => {};
    let restoreDisplayFlip = null;
    function addRectangle(list, rect) {
      if (list.length < 128) list.push(rect);
      else incoming.damage.truncated = true;
    }
    if (rfbRectangles) {
      const {default: Display} = await import('/novnc/core/display.js');
      const flip = Display.prototype.flip;
      Display.prototype.flip = function (fromQueue) {
        if (this._target === canvas && incoming?.damage && (!this.pending() || fromQueue)) {
          const bounds = this._damageBounds;
          const view = this._viewportLoc;
          const left = Math.max(bounds.left, view.x), top = Math.max(bounds.top, view.y);
          const right = Math.min(bounds.right, view.x + view.w), bottom = Math.min(bounds.bottom, view.y + view.h);
          if (left < right && top < bottom) {
            addRectangle(incoming.damage.copies, [left, top, right - left, bottom - top]);
          }
        }
        return flip.call(this, fromQueue);
      };
      restoreFlip = () => { Display.prototype.flip = flip; };
    }
    function observeDisplayFlip(display) {
      const saved = Object.getOwnPropertyDescriptor(display, 'flip');
      const flip = display.flip;
      display.flip = function (fromQueue) {
        const damage = incoming?.damage;
        if (!damage || (this.pending() && !fromQueue)) return flip.call(this, fromQueue);
        const copiesBefore = damage.copies.length;
        const started = performance.now();
        const result = flip.call(this, fromQueue);
        if (damage.copies.length > copiesBefore) {
          damage.flip_start_ms ??= started;
          damage.flip_end_ms = performance.now();
          damage.flip_submit_ms += damage.flip_end_ms - started;
        }
        return result;
      };
      return () => {
        if (saved) Object.defineProperty(display, 'flip', saved);
        else delete display.flip;
      };
    }
    RFB.prototype._framebufferUpdate = function () {
      if (this._canvas !== canvas) return update.call(this);
      if (rfbRectangles && !restoreDisplayFlip) restoreDisplayFlip = observeDisplayFlip(this._display);
      incoming ??= {start_ms: performance.now(), touches_marker: false,
                    damage: rfbRectangles ? {rectangles: [], copies: [], truncated: false,
                                             flip_submit_ms: 0} : null};
      const complete = update.call(this);
      if (complete) {
        const done = performance.now();
        if (pending && !pending.rfb && incoming.touches_marker &&
            !this._display.pending() && barcode() === pending.sequence) {
          pending.rfb = {start_ms: incoming.start_ms, complete_ms: done};
          if (incoming.damage) pending.rfb.damage = incoming.damage;
        }
        incoming = null;
      }
      return complete;
    };
    RFB.prototype._handleRect = function () {
      const {encoding, x: rx, y: ry, width: rw, height: rh} = this._FBU;
      const decoded = rectangle.call(this);
      if (this._canvas === canvas && incoming && decoded && encoding >= 0) {
        if (ry <= top && top < ry + rh && rx < left + width && left < rx + rw) {
          incoming.touches_marker = true;
        }
        if (incoming.damage) addRectangle(incoming.damage.rectangles, [rx, ry, rw, rh]);
      }
      return decoded;
    };
    restoreRfb = () => {
      RFB.prototype._framebufferUpdate = update;
      RFB.prototype._handleRect = rectangle;
      restoreDisplayFlip?.();
      restoreFlip();
    };
  }

  const release = inputKind === 'pointer-release';
  const eventName = release ? 'pointerup' : inputKind === 'pointer' ? 'pointerdown' : 'keydown';
  let down = null;
  function beginHold(event) {
    if (event.target !== canvas || event.pointerType !== 'mouse' || event.button !== 0 ||
        !event.isTrusted || event.buttons !== 1 || !document.hasFocus() || down || pending) {
      state.error = 'Expected one trusted left mouse press on the canvas';
      return;
    }
    down = {at: performance.now(), id: event.pointerId, x: event.clientX, y: event.clientY};
  }
  function interruptHold(event) {
    if (!down || (event.type === 'pointermove' && event.pointerId === down.id &&
                  event.clientX === down.x && event.clientY === down.y && event.buttons === 1)) return;
    down = null;
    state.error = 'Interrupted mouse hold';
  }
  function beginInput(event) {
    if (release) {
      // Pointer capture may redirect the release target. Match the pointer,
      // its unchanged coordinates and both edges of the same trusted click.
      if (state.error || !down || event.pointerType !== 'mouse' || event.button !== 0 ||
          event.buttons !== 0 || !event.isTrusted || !document.hasFocus() ||
          down.id !== event.pointerId || down.x !== event.clientX || down.y !== event.clientY) {
        state.error = 'Unpaired or displaced release';
        return;
      }
    } else if (inputKind === 'pointer') {
      if (event.target !== canvas || event.pointerType !== 'mouse' || event.button !== 0) return;
    } else if (event.code !== 'Space' || event.repeat) return;
    if (pending) { state.error = 'Overlapping measurement inputs'; return; }
    const now = performance.now();
    const input = {sequence: ++state.sequence, start_ms: now, trusted: event.isTrusted};
    if (release) {
      input.browser_hold_ms = now - down.at;
      down = null;
    }
    if (windowPixelsOnly) state.samples.push(input);
    else pending = {...input, last_missing_ms: now};
  }
  function frame() {
    if (!active) return;
    if (pending) {
      const value = barcode();
      const now = performance.now();
      if (value === pending.sequence) {
        if (rfbTiming && !pending.rfb) {
          state.error = `No matching RFB update for frame ${value}`;
          return;
        }
        if (motionPoints.length) {
          pending.motion_colors = motionPoints.map(([x, y]) =>
            Array.from(ctx.getImageData(x, y, 1, 1).data.slice(0, 3)).join(','));
        }
        state.samples.push({...pending, observed_ms: now, latency_ms: now - pending.start_ms,
          observation_window_ms: now - pending.last_missing_ms});
        pending = null;
      } else if (value > pending.sequence || now - pending.start_ms > 5000) {
        state.error = `Unexpected or missing frame ${value}, expected ${pending.sequence}`;
      } else {
        pending.last_missing_ms = now;
      }
    }
    raf = requestAnimationFrame(frame);
  }
  const interruptions = ['blur', 'pointercancel', 'pointermove', 'wheel', 'keydown'];
  if (release) {
    window.addEventListener('pointerdown', beginHold, true);
    for (const name of interruptions) window.addEventListener(name, interruptHold, true);
  }
  window.addEventListener(eventName, beginInput, true);
  state.stop = () => {
    active = false;
    cancelAnimationFrame(raf);
    window.removeEventListener(eventName, beginInput, true);
    if (release) {
      window.removeEventListener('pointerdown', beginHold, true);
      for (const name of interruptions) window.removeEventListener(name, interruptHold, true);
    }
    restoreRfb();
  };
  window.latency = state;
  if (!windowPixelsOnly) raf = requestAnimationFrame(frame);
  return initial;
}"""


def workload_windows(control):
    windows = {w['title']: w for w in control.state()['state']['windows']
               if w['role'] == 'application' and w['mapped'] and w['visible'] and w['buffer']}
    if all(title in windows for title in LOAD_TITLES):
        return {title: windows[title] for title in LOAD_TITLES}


def canvas_position(outputs, x, y):
    # This workload uses side-by-side, unrotated displays. Logical and
    # physical positions diverge at the seam when their scales differ.
    physical_left = 0
    for output in outputs:
        if x < output['x'] + output['width']:
            assert output['rotation'] == 0 and x >= output['x'] and y >= output['y']
            scale = output['scale']
            return (physical_left + (x - output['x']) * scale, (y - output['y']) * scale)
        physical_left += output['physical_width']
    raise AssertionError(f'Logical point ({x}, {y}) is outside the benchmark outputs')


def browser_position(box, outputs, x, y):
    px, py = canvas_position(outputs, x, y)
    width = sum(output['physical_width'] for output in outputs)
    height = outputs[0]['physical_height']
    return box['x'] + px * box['width'] / width, box['y'] + py * box['height'] / height


def move_workload_window(page, control, canvas, outputs, window, handle, destination, session):
    box = canvas.bounding_box()

    x, y = destination
    dx, dy = handle
    title = window['title']

    def location():
        return next(((w['x'], w['y']) for w in control.state()['state']['windows']
                     if w['id'] == window['id']), None)

    pickup = browser_position(box, outputs, window['x'] + dx, window['y'] + dy)
    page.mouse.move(*pickup, steps=3)
    try:
        wait(lambda: control.request('metrics')['pointer_window'] == window['id'], f'picking up {title}', 3)
    except AssertionError as error:
        hit = control.request('metrics')['pointer_window']
        owner = next((w['title'] for w in control.state()['state']['windows'] if w['id'] == hit), None)
        target = page.evaluate('([x,y]) => document.elementFromPoint(x,y)?.tagName', pickup)
        pointer = 'not applicable'
        if session['display']:
            env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
            pointer = subprocess.check_output(['xdotool', 'getmouselocation'], env=env, text=True, timeout=3).strip()
        raise AssertionError(f'{title} at {(window["x"], window["y"])} could not take the pointer; '
                             f'browser point {pickup} hit {target}, remote hit {owner!r}, X11 pointer {pointer}') from error
    page.mouse.down()
    try:
        wait(lambda: control.request('metrics')['pointer_grabbed'], f'{title} started moving')
        page.mouse.move(*browser_position(box, outputs, x + dx, y + dy), steps=6)
        try:
            wait(lambda: (point := location()) and abs(point[0] - x) <= 2 and abs(point[1] - y) <= 2,
                 f'{title} moved to the requested position')
        except AssertionError as error:
            raise AssertionError(f'{title} placement expected {destination}, observed {location()}') from error
    finally:
        page.mouse.up()
    wait(lambda: not control.request('metrics')['pointer_grabbed'], f'{title} released')


def observe_workload(page, control, outputs, expected, run, session, window_motion=None):
    windows = wait(lambda: (w := workload_windows(control)) and all(not row['layout_pending']
                   for row in w.values()) and w, 'all eight workload windows settled')
    identity = {title: [w[k] for k in ('id', 'pid', 'window_generation', 'backend')]
                for title, w in windows.items()}
    if expected is not None:
        assert identity == expected
    panels = [windows[title] for title in LOAD_TITLES[-3:-1]]
    assert {w['id'] for w in panels} <= set(control.request('metrics')['presented_windows'])
    # Check the entire animated window is on its intended display, not just the sampled pixel.
    for window, output in zip(panels, (outputs[0], outputs[-1]), strict=True):
        assert output['x'] <= window['x'] and window['x'] + window['width'] <= output['x'] + output['width']
        assert output['y'] <= window['y'] and window['y'] + window['height'] <= output['y'] + output['height']
    points = [list(map(round, canvas_position(outputs, w['x'] + 20, w['y'] + 56))) for w in panels]
    observed = window_motion(points) if window_motion else page.evaluate("""async points => {
      const context = document.querySelector('#desktop canvas').getContext('2d');
      const palette = new Set(['206,34,34', '31,158,65', '40,65,198', '202,129,32']);
      const observed = points.map(() => new Set());
      const started = performance.now();
      do {
        await new Promise(requestAnimationFrame);
        for (const [index, [x, y]] of points.entries()) {
          const color = Array.from(context.getImageData(x, y, 1, 1).data.slice(0, 3)).join(',');
          if (palette.has(color)) observed[index].add(color);
        }
      } while (observed.some(colors => colors.size < 3) && performance.now() - started < 3500);
      return {colors: observed.map(colors => [...colors]), elapsed_ms: performance.now() - started};
    }""", points)
    if not all(len(colors) >= 3 for colors in observed['colors']):
        pixels = []
        for attempt in range(3 if session['display'] else 0):
            image = capture(session['display'], session['xauthority'], run / f'workload-failure-{attempt}.png',
                            session['host_window'])
            pixels.append([image.getpixel(tuple(point)) for point in points])
            time.sleep(.23)
        raise AssertionError(dict(browser=observed, points=points, native_pixels=pixels))
    return identity, dict(points=points, **observed)


def summarize(values):
    values = sorted(values)
    def percentile(p):
        return values[max(0, math.ceil(len(values) * p) - 1)]
    return {'count': len(values), 'min_ms': values[0], 'p50_ms': percentile(.50),
            'p95_ms': percentile(.95), 'p99_ms': percentile(.99), 'max_ms': values[-1],
            'mean_ms': sum(values) / len(values), 'percentile_method': 'nearest rank'}


def attach_segments(samples, qt_marks, bounds, event):
    lower, upper = bounds
    for sample in samples:
        mark = qt_marks[str(sample['sequence'])]
        input_ns, swap_ns = mark[f'{event}_ns'], mark['frame_swapped_ns']
        start_ns = round(sample['start_ms'] * 1_000_000)
        assert swap_ns >= input_ns, mark
        arrival = [(input_ns - start_ns - offset) / 1_000_000 for offset in (upper, lower)]
        sample.update(qt_marks=mark)
        if 'browser_hold_ms' in sample:
            assert sample['browser_hold_ms'] >= 0 and mark['pressed_ns'] <= input_ns, mark
            sample['qt_hold_ms'] = (input_ns - mark['pressed_ns']) / 1_000_000
        sample[f'qt_{event}_to_swap_ms'] = (swap_ns - input_ns) / 1_000_000
        sample[f'dom_to_qt_{event}_ms'] = arrival
        assert arrival[1] >= 0, sample
        observed_ns = None
        if 'observed_ms' in sample:
            observed_ns = round(sample['observed_ms'] * 1_000_000)
            assert observed_ns + upper >= input_ns, sample
            sample['qt_swap_to_canvas_ms'] = [(observed_ns + offset - swap_ns) / 1_000_000
                                              for offset in (lower, upper)]
        host_ns = sample.get('x11_observed_ns')
        if host_ns is not None:
            sample['qt_swap_to_host_ms'] = (host_ns - swap_ns) / 1_000_000
        browser_ns = sample.get('browser_window_observed_ns')
        if browser_ns is not None:
            assert browser_ns >= input_ns, sample
            sample['dom_to_browser_window_ms'] = [(browser_ns - start_ns - offset) / 1_000_000
                                                 for offset in (upper, lower)]
            if host_ns is not None:
                sample['host_to_browser_window_ms'] = (browser_ns - host_ns) / 1_000_000
        if rfb := sample.get('rfb'):
            rfb_begin_ns = round(rfb['start_ms'] * 1_000_000)
            assert rfb['start_ms'] <= rfb['complete_ms'] <= sample['observed_ms']
            sample.update(qt_swap_to_rfb_start_ms=[
                (rfb_begin_ns + offset - swap_ns) / 1_000_000 for offset in (lower, upper)],
                rfb_update_ms=rfb['complete_ms'] - rfb['start_ms'],
                rfb_complete_to_sample_ms=sample['observed_ms'] - rfb['complete_ms'])
            if host_ns is not None:
                sample['host_to_rfb_start_ms'] = [(rfb_begin_ns + offset - host_ns) / 1_000_000
                                                 for offset in (lower, upper)]
            if browser_ns is not None:
                rfb_complete_ns = round(rfb['complete_ms'] * 1_000_000)
                sample.update(rfb_complete_to_browser_window_ms=[(browser_ns - rfb_complete_ns - offset) / 1_000_000
                                                                 for offset in (upper, lower)],
                              canvas_sample_to_browser_window_ms=[(browser_ns - observed_ns - offset) / 1_000_000
                                                                 for offset in (upper, lower)])
            if damage := rfb.get('damage'):
                flip_start, flip_end = damage['flip_start_ms'], damage['flip_end_ms']
                assert rfb['start_ms'] <= flip_start <= flip_end <= rfb['complete_ms'], rfb
                sample['rfb_start_to_visible_flip_ms'] = flip_start - rfb['start_ms']
                sample['visible_flip_submit_ms'] = damage['flip_submit_ms']
                if browser_ns is not None:
                    flip_end_ns = round(flip_end * 1_000_000)
                    sample['visible_flip_to_browser_window_ms'] = [
                        (browser_ns - flip_end_ns - offset) / 1_000_000 for offset in (upper, lower)]


def frame_marker(outputs, geometry, scale):
    x, y = geometry['x'], geometry['y'] + 28
    def physical(column):
        return tuple(math.floor(pos + .5) for pos in canvas_position(outputs, x + column, y))

    left, top = physical(18)
    return dict(left=left, top=top, width=math.ceil(198 * scale),
                columns=[physical(30 + bit * 12)[0] - left for bit in range(16)])


def start_marker(executable, window, env, marker, path, *, compressed=False):
    args = [window, marker['left'], marker['top'], marker['width'], *marker['columns']]
    if compressed:
        args.append('--compressed-preview')
    with path.open('wb') as samples, path.with_suffix('.stderr').open('wb') as errors:
        return subprocess.Popen([str(executable), *map(str, args)], stdout=samples, stderr=errors, env=env)


def host_markers(path):
    rows = path.read_bytes().splitlines(keepends=True)
    return [json.loads(line) for line in rows if line.endswith(b'\n')]


def wait_for_marker(probe, path, sequence):
    def observed():
        if probe.poll() is not None:
            raise RuntimeError(path.with_suffix('.stderr').read_text().strip()
                               or f'X11 marker probe exited with status {probe.returncode}')
        return next((row for row in host_markers(path) if row['sequence'] == sequence), None)

    return wait(observed, f'frame {sequence} observed on the private Xvfb window')


def observe_window_motion(browser, window, points):
    palette = {(206, 34, 34), (31, 158, 65), (40, 65, 198), (202, 129, 32)}
    colors = [set() for _ in points]
    started = time.monotonic()
    while time.monotonic() - started < 3.5 and any(len(seen) < 3 for seen in colors):
        frame = capture(browser.env['DISPLAY'], browser.env['XAUTHORITY'], None, window)
        for point, seen in zip(points, colors, strict=True):
            rgb = frame.getpixel(point)[:3]
            if rgb in palette:
                seen.add(rgb)
        time.sleep(.02)
    return dict(colors=[[','.join(map(str, rgb)) for rgb in sorted(seen)] for seen in colors],
                elapsed_ms=(time.monotonic() - started) * 1000)


def browser_window_marker(browser, canvas, marker, view):
    window, calibration = calibrate_browser_window(browser)
    box = canvas.bounding_box()
    def project(frame_x, frame_y):
        return browser_pixel(box, view, calibration, frame_x, frame_y)

    left, top = project(marker['left'], marker['top'])
    columns = [project(marker['left'] + bit, marker['top'])[0] - left for bit in marker['columns']]
    assert columns[0] > 0 and len(set(columns)) == 16 and columns == sorted(columns)
    return window, dict(left=left, top=top, width=columns[-1] + 1, columns=columns), calibration


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--samples', type=int, default=100)
    parser.add_argument('--spacing-ms', nargs=2, type=int, metavar=('MIN', 'MAX'), default=[5, 45],
                        help='wait a random number of milliseconds after observing each sample (default: 5 45)')
    parser.add_argument('--links', nargs='+', choices=tuple(NETWORK_PROFILES), default=list(DEFAULT_LINKS),
                        help='run selected network profiles in the specified order')
    parser.add_argument('--tcp-loss-percent', type=int, choices=(0, 1),
                        help='apply random kernel packet loss to the browser TCP leg in a private network namespace')
    parser.add_argument('--scales', nargs='+', type=float, choices=(1, 1.5, 2), default=[1])
    parser.add_argument('--profile', choices=('debug', 'release'), help='workspace profile (default: debug)')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--backend', choices=('x11', 'headless'), help='desktop backend (default: x11)')
    parser.add_argument('--viewer-mode', choices=MODES, help='default: hd on headless, rfb on x11')
    parser.add_argument('--stock-capture', action='store_true',
                        help='measure the checkout with the stock Debian x11vnc capture runtime')
    browsers = parser.add_mutually_exclusive_group()
    browsers.add_argument('--bundled-viewer', action='store_true',
                          help='open the viewer in the Chromium shipped with the installed bundle')
    browsers.add_argument('--firefox-executable', type=Path,
                          help='open the viewer in the selected Playwright-compatible Firefox binary')
    parser.add_argument('--report-dir', type=Path, help='new directory for the isolated session and samples')
    parser.add_argument('--background-load', action='store_true',
                        help='include eight mapped windows, two with visible continuous updates')
    parser.add_argument('--mixed-dpi-dual-output', action='store_true',
                        help='place one moving load window on each output of a 1×/1.25× virtual desktop')
    parser.add_argument('--input-output', choices=('primary', 'secondary'), default='primary',
                        help='display on which the measured application receives input')
    parser.add_argument('--input-kind', choices=('keyboard', 'pointer', 'pointer-release'), default='keyboard',
                        help='sample Space keydown, left mouse press, or stationary left mouse release')
    parser.add_argument('--hold-ms', type=int, help='requested hold for pointer-release only (default 128 ms)')
    bandwidth_options = parser.add_mutually_exclusive_group()
    bandwidth_options.add_argument('--bandwidth-saving', action='store_true',
                                   help='force the viewer’s lossless bandwidth-saving option')
    bandwidth_options.add_argument('--automatic-bandwidth', action='store_true',
                                   help='leave the viewer in automatic encoding mode and record exporter decisions')
    parser.add_argument('--expect-framebuffer-updates', choices=('pull', 'continuous'),
                        help='require the selected viewer to report this framebuffer update mode')
    parser.add_argument('--rfb-timing', action='store_true',
                        help='measure the browser parser’s matching RFB update as well as canvas sampling')
    parser.add_argument('--rfb-rectangles', action='store_true',
                        help='record decoded rectangles, visible canvas copies and flip timing in each matching RFB update')
    parser.add_argument('--bounding-canvas', action='store_true',
                        help='bypass the regional copy module for a same-bundle comparison')
    parser.add_argument('--host-timing', action='store_true',
                        help='also observe numbered pixels on the private Xvfb window after XDamage')
    parser.add_argument('--browser-window-timing', action='store_true',
                        help='also observe numbered pixels on the browser window in its private Xvfb')
    parser.add_argument('--window-pixels-only', action='store_true',
                        help='measure the browser window without reading the browser canvas or instrumenting RFB')
    parser.add_argument('--delivery-timing', action='store_true',
                        help='trace one Headless pointer case across export, capture, gateway and browser')
    args = parser.parse_args()
    explicit_mode = bool(args.backend or args.viewer_mode)
    backend = args.backend or 'x11'
    mode = args.viewer_mode or ('hd' if backend == 'headless' else 'rfb')
    try:
        remote_flags = launch_flags(backend, mode)
    except ValueError as error:
        parser.error(str(error))
    if backend == 'headless' and (args.host_timing or args.stock_capture):
        parser.error('headless has neither an X11 host window nor an X11 capture process')
    if mode != 'rfb' and (args.bandwidth_saving or args.bounding_canvas):
        parser.error('direct viewer measurements must retain the product encoding and canvas policy')
    # Preserve historical unqualified X11 runs. Explicit modes use product defaults.
    if explicit_mode and not args.bandwidth_saving:
        args.automatic_bandwidth = True
    args.rfb_timing = args.rfb_timing or args.rfb_rectangles
    if args.delivery_timing:
        if (backend != 'headless' or args.input_kind != 'pointer' or args.window_pixels_only or args.rfb_timing
                or args.bounding_canvas or len(args.links) != 1 or len(args.scales) != 1):
            parser.error('--delivery-timing needs one headless pointer case without window-only or legacy RFB probes')
        args.browser_window_timing = True
    if args.window_pixels_only and args.rfb_timing:
        parser.error('--window-pixels-only cannot be combined with --rfb-timing or --rfb-rectangles')
    args.browser_window_timing = args.browser_window_timing or args.window_pixels_only
    if not args.window_pixels_only and not args.delivery_timing:
        args.rfb_timing = args.rfb_timing or args.host_timing or args.browser_window_timing
    release = args.input_kind == 'pointer-release'
    if args.hold_ms is not None and (not release or args.hold_ms < 0):
        parser.error('--hold-ms requires pointer-release and a nonnegative duration')
    if release and args.hold_ms is None:
        args.hold_ms = 128
    event = 'key' if args.input_kind == 'keyboard' else 'pointer'
    if not 20 <= args.samples <= 1000:
        parser.error('samples must be in 20..1000')
    if not 0 <= args.spacing_ms[0] <= args.spacing_ms[1]:
        parser.error('--spacing-ms requires 0 <= MIN <= MAX')
    run = args.report_dir.resolve() if args.report_dir else (
        ROOT / '.local/verification' / f"latency-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}")
    if run.exists():
        parser.error('report directory already exists')
    if len(set(args.scales)) != len(args.scales):
        parser.error('each scale may only be selected once')
    if len(set(args.links)) != len(args.links):
        parser.error('each link may only be selected once')
    if args.mixed_dpi_dual_output and (not args.background_load or args.scales != [1]):
        parser.error('--mixed-dpi-dual-output requires --background-load and primary scale 1')
    if args.input_output == 'secondary' and not args.mixed_dpi_dual_output:
        parser.error('--input-output secondary requires --mixed-dpi-dual-output')
    if args.bundled_viewer and not args.installed_bundle:
        parser.error('--bundled-viewer requires --installed-bundle')
    if args.stock_capture and args.installed_bundle:
        parser.error('installed bundles select their own capture runtime')
    loss_namespace = isolate_tcp_packet_loss() if args.tcp_loss_percent is not None else None
    firefox = args.firefox_executable
    if firefox is not None:
        firefox = firefox.resolve()
        if not firefox.is_file() or not os.access(firefox, os.X_OK):
            parser.error('--firefox-executable must identify an executable browser file')
    product_root, manifest = ROOT, None
    profile = args.profile or 'debug'
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', profile]
    prepare_fixture = prepare
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        try:
            product_root, manifest = releases.validate(bundle_name)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if 'remote' not in manifest or (args.profile and args.profile != manifest['profile']):
            parser.error('the installed bundle must include remote support and match the requested profile')
        profile = manifest['profile']
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
        prepare_fixture = runpy.run_path(str(product_root/'scripts/qt_runtime.py'))['prepare']
    viewer_executable = None
    if args.bundled_viewer:
        if 'chromium' not in manifest:
            parser.error('the installed bundle does not include Chromium')
        viewer_executable = product_root/CHROMIUM_RUNTIME/'chrome'
    client_script = product_root/'tests/clients/render_probe.py'
    pointer_flag = '--pointer-release-latency' if release else '--pointer-latency'
    if event == 'pointer' and pointer_flag.encode() not in client_script.read_bytes():
        parser.error(f'the selected release does not include the {pointer_flag} fixture')
    harness = ('scripts/measure-latency.py', 'scripts/remote_measurement.py', 'scripts/network_fault.py',
               'scripts/browser_fixture.py', 'scripts/measurement_window.py', 'scripts/measurement_clock.py',
               'scripts/display_lease.py', 'scripts/control_client.py', 'scripts/validation.py',
               'scripts/validation_dock.py', 'scripts/validation_remote.py', 'scripts/capture.py',
               'tests/clients/x11_frame_marker.c', 'tests/clients/marker_pixels.h')
    runtime = ('scripts/run-session.py', 'scripts/qt_runtime.py', 'scripts/remote_exporter.py',
               'dependencies/remote-exporter/source.json', 'remote/index.html', 'remote/style.css',
               'remote/viewer.js', 'remote/connection-health.js', 'remote/gateway.py', 'remote/transport.py',
               'tests/clients/render_probe.py', 'tests/clients/qt_bootstrap.py', 'tests/clients/RenderProbe.qml',
               'tests/clients/LatencyLoad.qml', 'tests/clients/gtk_probe.py', 'tests/clients/chromium.html')
    source_files = {path: ROOT/path for path in harness}
    if args.delivery_timing:
        source_files['scripts/delivery_measurement.py'] = ROOT/'scripts/delivery_measurement.py'
        export_source = 'crates/luma-compositor/src/backend/frame_export.rs'
        if not (product_root/export_source).is_file():
            export_source = 'crates/luma-compositor/src/winit/frame_export.rs'
        for path in (export_source, 'remote/headless_capture.c'):
            source_files[path] = product_root/path
    source_files.update((path, product_root/path) for path in runtime)
    wheel_module = 'remote/wheel-input.js'
    if (product_root/wheel_module).is_file():
        source_files[wheel_module] = product_root/wheel_module
    canvas_module = 'remote/canvas-damage.js'
    if (product_root/canvas_module).is_file():
        source_files[canvas_module] = product_root/canvas_module
    elif args.bounding_canvas:
        parser.error('--bounding-canvas requires a viewer with the regional copy module')
    observation = 'browser X11 window pixels' if args.window_pixels_only else 'canvas pixel observation'
    automation = 'Playwright Firefox' if firefox else 'CDP'
    result = {'scope': f'trusted {automation} browser input through RFB/native Qt to {observation}',
              'input_to_photon': False, 'gpu_validation': False, 'cases': [], 'warmup_count': 10,
              'input_kind': args.input_kind, 'viewer_mode': mode, 'backend': backend,
              'browser_family': 'firefox' if firefox else 'chromium',
              'background_load': args.background_load,
              'mixed_dpi_dual_output': args.mixed_dpi_dual_output,
              'input_output': args.input_output,
              'bandwidth_saving': args.bandwidth_saving,
              'bandwidth_mode': 'automatic' if args.automatic_bandwidth else 'manual',
              'expected_framebuffer_updates': args.expect_framebuffer_updates,
              'rfb_timing': args.rfb_timing, 'host_timing': args.host_timing,
              'delivery_timing': args.delivery_timing,
              'rfb_rectangles': args.rfb_rectangles,
              'bounding_canvas_override': args.bounding_canvas,
              'browser_window_timing': args.browser_window_timing,
              'window_pixels_only': args.window_pixels_only,
              'requested_profile': profile,
              'spacing_seed': 20261106, 'spacing_range_ms': args.spacing_ms,
              'samples_per_case': args.samples, 'scales': args.scales,
              'links': args.links,
              'clock_guard_ns': CLOCK_GUARD_NS, 'clock_max_width_ns': CLOCK_MAX_WIDTH_NS,
              'host_clock': time.get_clock_info('monotonic').implementation,
              'network_model': 'loopback TCP relay, no artificial loss',
              'source_sha256': {name: hashlib.sha256(path.read_bytes()).hexdigest()
                                for name, path in source_files.items()}}
    if release:
        result.update(requested_hold_ms=args.hold_ms, official_m4=False,
                      scope=f'trusted {automation} pointerup through Qt onClicked to {observation}')
    if loss_namespace:
        result['network_model'] = 'private loopback with port-scoped TCP netem; relay profiles calibrated without loss'
        result['tcp_loss_percent'] = args.tcp_loss_percent
        result['network_namespace'] = loss_namespace
    if args.automatic_bandwidth:
        result['automatic_encoding_observations'] = []
    if manifest:
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    process = fixture = load = browser = proxy = session = host_probe = browser_probe = None
    marker_pids = []
    browser_pids, browser_display, browser_profile_port = [], None, None
    link = ''
    try:
        result['calibration'] = []
        for name in args.links:
            delay, rate = NETWORK_PROFILES[name]
            if delay or rate is not None:
                result['calibration'].append(dict(link=name, **calibrate(rate, delay)))
        print('relay calibration passed', flush=True)
        flags = ['--with-demo', '--with-gtk', '--with-chromium', '--with-x11'] if args.background_load else []
        if args.stock_capture:
            flags.append('--remote-stock-capture')
        if args.mixed_dpi_dual_output:
            flags.extend(('--with-virtual-dual-output', '--virtual-secondary-scale', str(SECONDARY_SCALE)))
        process = subprocess.Popen([*launcher, *remote_flags, '--output-dir', str(run), *flags], cwd=product_root,
                                   env=dict(os.environ, LUMA_TRACE_DELIVERY='segments') if args.delivery_timing else None,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'latency session', 40)
        session = json.loads((run / 'session.json').read_text())
        if args.host_timing or args.browser_window_timing:
            # Observe the sealed product from the measurement host. A lossy
            # preview can shift the sentinel and binary code by a few levels.
            host_marker = build_host_marker(run, ROOT/'tests/clients/x11_frame_marker.c')
            result['browser_marker_tolerance'] = 8 if mode == 'low-bandwidth' else 0
            result['host_probe_sha256'] = hashlib.sha256(host_marker.read_bytes()).hexdigest()
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      remote_exporter=session['remote_exporter'], load_average_before=list(os.getloadavg()))
        core = Path('/proc', str(session['compositor_pid']), 'exe')
        assert core.resolve() == product_root/'target'/profile/'luma-compositor'
        assert hashlib.sha256(core.read_bytes()).hexdigest() == result['compositor_build']['sha256']
        result['capture'] = check_capture(session, backend, product_root, manifest)
        viewer_input = result['capture']['kind'] in ('headless-capture', 'stock-x11vnc')
        if args.stock_capture and result['capture']['kind'] != 'stock-x11vnc':
            raise ValueError('The checkout did not start the stock capture runtime')
        timing_path = run / 'fixture-timing.json'
        fixture_env = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache'),
            LUMA_RENDER_PROBE_TIMING=str(timing_path))
        if manifest:
            fixture_env['LUMA_QT_RUNTIME_PREFIX'] = str(product_root/'.local/qt-wayland')
        qt_env, fixture_qt = prepare_fixture(fixture_env, 'luma')
        if manifest:
            assert fixture_qt == session['qt_build']
        probe = [str(product_root/'.local/venv/bin/python'), str(client_script)]
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            viewport = {'width': 1440, 'height': 1040}
            current_scale = args.scales[0]
            browser = BrowserFixture(run, playwright, chromium_executable=viewer_executable,
                                     firefox=firefox is not None, firefox_executable=firefox,
                                     device_scale_factor=current_scale if firefox else 1)
            browser_pids = [p.pid for p in browser.children]
            browser_display = browser.display_lease.number
            page = browser.page
            overrides = 0

            def use_bounding_canvas(route):
                nonlocal overrides
                overrides += 1
                route.fulfill(content_type='text/javascript', body='export function installCanvasDamage() {}')

            if firefox:
                browser_pid = browser_window_pid(browser)
                browser_pids.append(browser_pid)
                cdp = None
            else:
                browser_profile_port = int((run / 'browser-profile/DevToolsActivePort').read_text().splitlines()[0])
                browser_pid = browser.children[-1].pid
                cdp = browser.browser.contexts[0].new_cdp_session(page)
            result['browser'] = browser.browser.version
            viewer_binary = Path('/proc', str(browser_pid), 'exe')
            viewer_path = viewer_binary.resolve(strict=True)
            if viewer_executable is not None:
                assert viewer_path == viewer_executable and result['browser'] == manifest['chromium']['version']
            with viewer_binary.open('rb') as executable:
                viewer_sha256 = hashlib.file_digest(executable, 'sha256').hexdigest()
            if firefox and viewer_path != firefox:
                with firefox.open('rb') as requested:
                    assert viewer_path == firefox.with_name('firefox-bin')
                    assert viewer_sha256 == hashlib.file_digest(requested, 'sha256').hexdigest()
            result['viewer_browser'] = {'executable': str(viewer_path), 'sha256': viewer_sha256,
                                        'bundled': args.bundled_viewer}
            result['render_backend'] = control.request('metrics')['render_backend']
            if result['render_backend']['kind'] != ('headless' if backend == 'headless' else 'winit'):
                raise ValueError('Unexpected active rendering backend')
            sequence = 0
            original_window = None
            workload_identity = None
            rng = random.Random(result['spacing_seed'])
            exporter_log = run / 'remote-exporter-1.log'
            for scale, name in product(args.scales, args.links):
                delay, rate = NETWORK_PROFILES[name]
                print('measure', scale, name, flush=True)
                if cdp is not None:
                    cdp.send('Emulation.setDeviceMetricsOverride',
                             dict(**viewport, deviceScaleFactor=scale, mobile=False))
                elif scale != current_scale:
                    page.context.close()
                    page = browser.browser.new_context(viewport=viewport, device_scale_factor=scale).new_page()
                    browser.page = page
                    current_scale = scale
                link = (run / 'remote-url').read_text().strip()
                if name != 'direct-loopback':
                    proxy = FaultProxy(session['remote']['port'], delay=delay, bits_per_second=rate)
                    link = proxy.url(link)
                if loss_namespace:
                    loss_port = proxy.port if proxy else session['remote']['port']
                    configure_tcp_packet_loss(loss_port, args.tcp_loss_percent)
                if link_mode(link) != mode:
                    raise ValueError('Launch link does not match the requested viewer mode')
                viewer = ViewerMeasurement(page)
                export_offset = exporter_log.stat().st_size
                previous_overrides = overrides
                if args.bounding_canvas:
                    page.route('**/canvas-damage.js', use_bounding_canvas)
                page.goto(link)
                page.locator('body[data-state="connected"]').wait_for()
                if args.bounding_canvas:
                    assert overrides > previous_overrides, 'bounding canvas comparison module was not served'
                width, height = DUAL_SIZE if args.mixed_dpi_dual_output else (1280, 800)
                set_fixed_viewer_size(page, width, height)
                bandwidth = page.locator('#bandwidth-saving')
                if args.automatic_bandwidth:
                    expect(bandwidth).to_have_attribute('data-mode', 'automatic')
                    initial_encodings = wait(lambda: frame_encoding_history(exporter_log, export_offset),
                                             'exporter selects the automatic encoding')
                    automatic_encoding = {'link': name, 'scale': scale, 'after_resize': initial_encodings}
                    result['automatic_encoding_observations'].append(automatic_encoding)
                else:
                    switch_offset = exporter_log.stat().st_size
                    changed = bandwidth.evaluate('''(input, requested) => {
                        const changed = input.checked !== requested;
                        input.checked = requested;
                        input.dispatchEvent(new Event('change', {bubbles: true}));
                        return changed;
                    }''', args.bandwidth_saving)
                    assert bandwidth.get_attribute('data-mode') == 'manual'
                    encoding = 'tight' if args.bandwidth_saving else 'hextile'
                    wait_for_frame_encoding(exporter_log, encoding, switch_offset if changed else export_offset)
                browser.focus()
                if fixture is None:
                    fixture_command = [*probe, pointer_flag] if event == 'pointer' else probe
                    with (run / 'render-probe.log').open('wb') as log:
                        fixture = subprocess.Popen(fixture_command, env=qt_env, stdin=subprocess.PIPE, stdout=log,
                                                   stderr=log, start_new_session=True)
                output_scale = 1 if mode == 'low-bandwidth' else scale

                def settled(focused=False, target=None):
                    desktop = control.state()['state']
                    outputs = desktop['outputs']
                    canvas_output = desktop['output_canvas'] if args.mixed_dpi_dual_output else outputs[0]
                    window = next((w for w in desktop['windows'] if w['pid'] == fixture.pid and w['mapped'] and w['buffer']), None)
                    if not window or (focused and not window['active']) or window['layout_pending']:
                        return None
                    if ([canvas_output['width'], canvas_output['height'], canvas_output['scale']] != [width, height, output_scale]
                            or any(output['pending_configuration_id'] is not None for output in outputs)):
                        return None
                    middle = window['x'] + window['width'] / 2
                    active_output = next((screen for screen in outputs if
                                          screen['x'] <= middle < screen['x'] + screen['width']), None)
                    if active_output is None or (target is not None and active_output['name'] != target):
                        return None
                    dpr = active_output['scale']
                    if [window['buffer']['width'], window['buffer']['height']] != [
                            round(window['width'] * dpr), round(window['height'] * dpr)]:
                        return None
                    return window, canvas_output, outputs

                geom, output, outputs = wait(settled, 'native fixture buffer and output at the negotiated scale')
                if manifest and original_window is None:
                    mapped = Path('/proc', str(fixture.pid), 'maps').read_text()
                    for library in ('gui_library', 'receipt_library', 'xdg_shell_plugin'):
                        assert any(line.endswith(fixture_qt[library]) for line in mapped.splitlines()), library
                assert [screen['scale'] for screen in outputs] == (
                    [output_scale, SECONDARY_SCALE] if args.mixed_dpi_dual_output else [output_scale])
                canvas = page.locator('#desktop canvas')
                view = canvas.evaluate('(canvas) => ({width:canvas.width,height:canvas.height,dpr:devicePixelRatio})')
                assert view == dict(width=output['physical_width'], height=output['physical_height'], dpr=scale), view
                target = outputs[-1] if args.input_output == 'secondary' else outputs[0]
                destination = (target['x'] + 24, 56) if not target['primary'] else (70, 90)
                if original_window is None or (not target['primary'] and geom['x'] < target['x']):
                    move_workload_window(page, control, canvas, outputs, geom, (660, 16), destination, session)
                    geom, output, outputs = wait(lambda: settled(target=target['name']),
                                                 'measured window has a buffer at its display scale')
                if args.background_load and load is None:
                    load_env = dict(qt_env)
                    del load_env['LUMA_RENDER_PROBE_TIMING']
                    with (run / 'latency-load.log').open('wb') as log:
                        load = subprocess.Popen([*probe, '--background-load'], env=load_env,
                                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                                 start_new_session=True)
                    right = outputs[-1]['x']
                    destinations = ((right + 40, 610), (right + 280, 610), (975, 100)) if args.mixed_dpi_dual_output else (
                        (1010, 500), (1010, 322), (1010, 100))
                    def send_host_input(*keys):
                        host_env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
                        subprocess.run(['xdotool', *map(str, keys)], env=host_env, check=True, timeout=5)

                    def send_viewer_input(*keys):
                        if keys == ('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L'):
                            page.keyboard.press('Meta+F6')
                        else:
                            command, key = keys
                            assert command == 'key', keys
                            page_key = {'Return': 'Enter', 'space': ' ', 'Right': 'ArrowRight', 'Down': 'ArrowDown'}
                            page.keyboard.press(page_key[key])

                    if not viewer_input:
                        send_host_input('windowfocus', '--sync', session['host_window'])
                    for title, destination in zip(reversed(LOAD_TITLES[-3:]), destinations, strict=True):
                        panel = wait(lambda: (w := workload_windows(control)) and w[title], 'all workload windows')
                        activate_window_menu(control, run, panel['id'],
                                             send_viewer_input if viewer_input else send_host_input)
                        move_workload_window(page, control, canvas, outputs, panel, (110, 16), destination, session)
                page.mouse.click(*browser_position(canvas.bounding_box(), outputs, geom['x'] + 400, geom['y'] + 60))
                geom, output, outputs = wait(lambda: settled(focused=True, target=target['name']),
                                             'actual browser pointer activates the measured window')
                assert geom['geometry_offset'] == dict(x=0, y=0), geom
                assert target['x'] <= geom['x'] and geom['x'] + geom['width'] <= target['x'] + target['width'], geom
                assert target['y'] <= geom['y'] and geom['y'] + geom['height'] <= target['y'] + target['height'], geom
                identity = (geom['id'], geom['pid'], geom['window_generation'])
                if original_window is None:
                    original_window = identity
                assert identity == original_window
                assert page.evaluate('document.hasFocus()')
                if event == 'pointer':
                    click_point = browser_position(canvas.bounding_box(), outputs,
                        geom['x'] + geom['width'] * .75, geom['y'] + geom['height'] * .25)
                    page.mouse.move(*click_point)
                marker = frame_marker(outputs, geom, target['scale'])
                if args.host_timing:
                    host_path = run / f'host-{scale:g}-{name}.jsonl'
                    host_env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
                    host_probe = start_marker(host_marker, session['host_window'], host_env, marker, host_path)
                    marker_pids.append(host_probe.pid)
                    wait_for_marker(host_probe, host_path, sequence)
                if args.browser_window_timing:
                    browser_window, browser_marker, browser_calibration = browser_window_marker(browser, canvas, marker, view)
                    browser_path = run / f'browser-window-{scale:g}-{name}.jsonl'
                    browser_probe = start_marker(host_marker, browser_window, browser.env, browser_marker, browser_path,
                                                 compressed=mode == 'low-bandwidth')
                    marker_pids.append(browser_probe.pid)
                    wait_for_marker(browser_probe, browser_path, sequence)
                window_motion = None
                if args.window_pixels_only and args.background_load:
                    canvas_box = canvas.bounding_box()

                    def window_motion(points):
                        projected = [browser_pixel(canvas_box, view, browser_calibration, x, y) for x, y in points]
                        return observe_window_motion(browser, browser_window, projected)

                if args.background_load:
                    workload_identity, load_before = observe_workload(
                        page, control, outputs, workload_identity, run, session, window_motion)
                    result['workload_windows'] = workload_identity
                viewer_state = viewer.read(mode)
                update_mode = framebuffer_update_mode(page)
                if args.expect_framebuffer_updates is not None and update_mode != args.expect_framebuffer_updates:
                    raise ValueError(f'Expected {args.expect_framebuffer_updates} framebuffer updates, '
                                     f'viewer reported {update_mode or "no settled mode"}')
                before_anchors = clock_anchors(page)
                initial = page.evaluate(OBSERVER, dict(marker=marker,
                                                       sequence=sequence, rfbTiming=args.rfb_timing, inputKind=args.input_kind,
                                                       rfbRectangles=args.rfb_rectangles,
                                                       deliveryTiming=args.delivery_timing,
                                                       windowPixelsOnly=args.window_pixels_only,
                                                       motionPoints=load_before['points'] if args.mixed_dpi_dual_output else []))
                assert initial == sequence, (initial, sequence)
                redraw_before = control.request('metrics')
                relay_before = proxy.latest().copy() if proxy else None
                packets_before = tcp_packet_counters() if loss_namespace else None
                if args.automatic_bandwidth:
                    before_sampling = frame_encoding_history(exporter_log, export_offset)
                    automatic_encoding['before_sampling'] = before_sampling
                spacing = []
                for index in range(args.samples + 10):
                    delay_ms = rng.uniform(*args.spacing_ms)
                    spacing.append(delay_ms)
                    page.wait_for_timeout(delay_ms)
                    if event == 'pointer':
                        page.mouse.down()
                        if release and args.hold_ms:
                            page.wait_for_timeout(args.hold_ms)
                        page.mouse.up()
                    else:
                        page.keyboard.press('Space')
                    if args.window_pixels_only:
                        wait_for_marker(browser_probe, browser_path, sequence + index + 1)
                    page.wait_for_function('(n) => window.latency.error || window.latency.samples.length === n', arg=index + 1, timeout=7000)
                    error = page.evaluate('latency.error')
                    assert not error, error
                    if args.browser_window_timing and not args.window_pixels_only:
                        wait_for_marker(browser_probe, browser_path, sequence + index + 1)
                page.evaluate('latency.stop()')
                if args.automatic_bandwidth:
                    expect(bandwidth).to_have_attribute('data-mode', 'automatic')
                    through_sampling = frame_encoding_history(exporter_log, export_offset)
                    assert through_sampling[:len(before_sampling)] == before_sampling
                    during_sampling = through_sampling[len(before_sampling) - 1:]
                    automatic_encoding['during_sampling'] = during_sampling
                    encoding = 'mixed' if len(set(during_sampling)) > 1 else during_sampling[0]
                state = page.evaluate('({samples:latency.samples, sequence:latency.sequence})')
                relay_after = proxy.latest().copy() if proxy else None
                if packets_before:
                    packets_after = tcp_packet_counters()
                    packet_delta = {key: packets_after[key] - count for key, count in packets_before.items()}
                    packet_total = packet_delta['packets'] + packet_delta['drops']
                    assert packet_delta['packets'] > 0 and not packet_delta['overlimits'], packet_delta
                    assert bool(packet_delta['drops']) == bool(args.tcp_loss_percent), packet_delta
                    tcp_loss = {'port': loss_port, 'requested_percent': args.tcp_loss_percent,
                                'during_samples': packet_delta,
                                'observed_percent': 100 * packet_delta['drops'] / packet_total}
                redraw_after = control.request('metrics')
                after_anchors = clock_anchors(page)
                stage = before_anchors + after_anchors
                bounds = clock_bounds(stage)
                fixture.stdin.write(b'snapshot\n')
                fixture.stdin.flush()
                def snapshot():
                    rows = json.loads(timing_path.read_text()) if timing_path.exists() else {}
                    final = rows.get(str(state['sequence']), {})
                    return rows if final.get('frame_swapped_ns') else None

                marks = wait(snapshot, 'native Qt observed every numbered frame')
                assert list(map(int, marks)) == list(range(1, state['sequence'] + 1))
                if args.host_timing:
                    wait_for_marker(host_probe, host_path, state['sequence'])
                    host_probe.terminate()
                    host_probe.wait(timeout=5)
                    host_probe = None
                    host_rows = [row for row in host_markers(host_path) if row['sequence'] > sequence]
                    assert [row['sequence'] for row in host_rows] == [s['sequence'] for s in state['samples']]
                    for sample, row in zip(state['samples'], host_rows):
                        sample['x11_observed_ns'] = row['observed_ns']
                if args.browser_window_timing:
                    browser_probe.terminate()
                    browser_probe.wait(timeout=5)
                    browser_probe = None
                    browser_rows = [row for row in host_markers(browser_path) if row['sequence'] > sequence]
                    assert [row['sequence'] for row in browser_rows] == [s['sequence'] for s in state['samples']]
                    for sample, row in zip(state['samples'], browser_rows):
                        sample['browser_window_observed_ns'] = row['observed_ns']
                attach_segments(state['samples'], marks, bounds, event)
                previous = None
                for sample, idle in zip(state['samples'], spacing):
                    sample[f'requested_idle_before_{event}_ms'] = idle
                    if previous is not None and 'observed_ms' in previous:
                        sample[f'canvas_idle_before_{event}_ms'] = sample['start_ms'] - previous['observed_ms']
                    previous = sample
                assert all(s['trusted'] for s in state['samples'])
                assert [s['sequence'] for s in state['samples']] == list(range(sequence + 1, sequence + args.samples + 11))
                sequence = state['sequence']
                assert wait(lambda: settled(focused=True), 'focus and output stay valid through the case') == (geom, output, outputs)
                if viewer.read(mode) != viewer_state or framebuffer_update_mode(page) != update_mode:
                    raise ValueError('Viewer mode or output changed during sampling')
                viewer.close()
                measured = state['samples'][10:]
                relay = proxy.latest() if proxy else None
                segments = {}
                bounded = [f'dom_to_qt_{event}_ms']
                local = [f'qt_{event}_to_swap_ms']
                if not args.window_pixels_only:
                    bounded.append('qt_swap_to_canvas_ms')
                    local.append('observation_window_ms')
                if args.rfb_timing:
                    bounded.append('qt_swap_to_rfb_start_ms')
                    local.extend(('rfb_update_ms', 'rfb_complete_to_sample_ms'))
                if args.rfb_rectangles:
                    local.extend(('rfb_start_to_visible_flip_ms', 'visible_flip_submit_ms'))
                    if args.browser_window_timing:
                        bounded.append('visible_flip_to_browser_window_ms')
                if args.host_timing:
                    local.append('qt_swap_to_host_ms')
                    if args.rfb_timing:
                        bounded.append('host_to_rfb_start_ms')
                    if args.browser_window_timing:
                        local.append('host_to_browser_window_ms')
                if args.browser_window_timing:
                    bounded.append('dom_to_browser_window_ms')
                    if args.rfb_timing:
                        bounded.extend(('rfb_complete_to_browser_window_ms', 'canvas_sample_to_browser_window_ms'))
                for field in bounded:
                    segments[field] = {'lower': summarize(s[field][0] for s in measured),
                                       'upper': summarize(s[field][1] for s in measured)}
                for field in local:
                    label = 'canvas_observation_window_ms' if field == 'observation_window_ms' else field
                    segments[label] = summarize(s[field] for s in measured)
                summary = (segments['dom_to_browser_window_ms']['upper'] if args.window_pixels_only
                           else summarize(s['latency_ms'] for s in measured))
                case = {'name': name, 'scale': scale, 'encoding': encoding, 'framebuffer_updates': update_mode,
                        'viewer': viewer_state,
                        'rendered_frames_during_samples': redraw_after['rendered_frames'] - redraw_before['rendered_frames'],
                        'remote_key_redraw_requests': redraw_after.get('remote_key_redraw_requests', 0)
                        - redraw_before.get('remote_key_redraw_requests', 0),
                        'remote_pointer_redraw_enabled': redraw_after.get('remote_pointer_redraw_enabled', False),
                        'remote_pointer_redraw_requests': redraw_after.get('remote_pointer_redraw_requests', 0)
                        - redraw_before.get('remote_pointer_redraw_requests', 0),
                        'propagation_rtt_ms': delay * 2000, 'bits_per_second_each_direction': rate,
                        'summary': summary,
                        'segments': segments, 'clock_offset_bounds_ns': bounds, 'clock_anchors': stage,
                        'clock_anchors_before': len(before_anchors),
                        'clock_anchors_after': len(after_anchors),
                        'warmup': state['samples'][:10], 'samples': measured, 'output': output, 'canvas': view,
                        'relay_bytes': {direction: relay['sent_' + direction] for direction in ('up', 'down')} if relay else None,
                        'relay_bytes_during_samples': {
                            direction: relay_after['sent_' + direction] - relay_before['sent_' + direction]
                            for direction in ('up', 'down')} if relay_after else None,
                        'geometry': geom, 'viewport': page.evaluate('({width:innerWidth,height:innerHeight,dpr:devicePixelRatio})')}
                if loss_namespace:
                    case['tcp_packet_loss'] = tcp_loss
                if args.browser_window_timing:
                    case['browser_window_marker'] = browser_marker
                    case['browser_window_calibration'] = browser_calibration
                if args.background_load:
                    _, load_after = observe_workload(page, control, outputs, workload_identity, run, session, window_motion)
                    case['workload_animation'] = dict(before=load_before, after=load_after)
                if args.mixed_dpi_dual_output:
                    case['outputs'] = outputs
                    case['input_display'] = target['name']
                    case['input_display_scale'] = target['scale']
                    case['frame_marker'] = marker
                    if not args.window_pixels_only:
                        colors = [sorted({s['motion_colors'][i] for s in measured}) for i in range(len(outputs))]
                        for index, observed in enumerate(colors):
                            reference = set(load_before['colors'][index]) | set(load_after['colors'][index])
                            assert len(reference.intersection(observed)) >= 3, (colors, reference)
                        case['workload_animation']['measured_colors'] = colors
                result['cases'].append(case)
                (run / 'partial-result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
                print(scale, name, case['summary'], flush=True)
                page.locator('#disconnect').click()
                page.locator('body[data-state="disconnected"]').wait_for()
                def released():
                    value = page.evaluate("fetch('/session').then(r => r.json())")
                    return value if not value['busy'] else None
                case['server_transport'] = wait(released, 'lease release after measurement')['transport']['last']
                if args.delivery_timing:
                    from delivery_measurement import correlate
                    wait(lambda: (run/'remote-delivery.json').exists(), 'gateway publishes private delivery trace')
                    case['delivery'] = correlate(case, run, summarize)
                    print('matched delivery samples', case['delivery']['complete_matches'], 'of', len(measured), flush=True)
                    if not case['delivery']['complete_matches']:
                        raise ValueError('No complete delivery sample could be attributed')
                if proxy:
                    proxy.close()
                    proxy = None
                page.goto('about:blank')
                if loss_namespace:
                    subprocess.run(['tc', 'qdisc', 'del', 'dev', 'lo', 'root'], check=True)
                if args.bounding_canvas:
                    page.unroute('**/canvas-damage.js', use_bounding_canvas)
            browser.close()
            browser = None
        result['passed'] = True
    except Exception as error:
        token = link.partition('#token=')[2]
        message = str(error) or type(error).__name__
        detail = traceback.format_exc()
        result.update(passed=False, error=message.replace(token, '<redacted>') if token else message,
                      error_traceback=detail.replace(token, '<redacted>') if token else detail)
    finally:
        if proxy:
            proxy.close()
        if browser:
            browser.close()
        for child in (browser_probe, host_probe, fixture, load):
            if child and child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            owned = [session['session_pid'], session['compositor_pid'], session['shell_pid'],
                     *session['remote_pids'], *browser_pids, *marker_pids,
                     *[child.pid for child in (fixture, load) if child],
                     *[session[k] for k in ('demo_pid', 'gtk_pid', 'chromium_pid', 'x11_pid') if session.get(k)]]
            with socket.socket() as probe:
                port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                'credentials_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned),
                'browser_display_removed': browser_display is not None and not Path(f'/tmp/.X11-unix/X{browser_display}').exists()
                    and not Path(f'/tmp/.X{browser_display}-lock').exists()}
            if not firefox:
                with socket.socket() as probe:
                    result['cleanup_details']['browser_devtools_closed'] = (
                        browser_profile_port is not None and probe.connect_ex(('127.0.0.1', browser_profile_port)) != 0)
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        source_changes = {}
        for name, expected in result['source_sha256'].items():
            try:
                actual = hashlib.sha256(source_files[name].read_bytes()).hexdigest()
            except OSError as error:
                source_changes[name] = dict(expected=expected, error=str(error))
                continue
            if actual != expected:
                source_changes[name] = dict(expected=expected, actual=actual)
        if source_changes:
            result['source_changes'] = source_changes
            result.setdefault('error', 'Measurement sources changed: ' + ', '.join(source_changes))
        result['sources_unchanged'] = not source_changes
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        if manifest:
            try:
                sealed = releases.validate(bundle_name)[1] == manifest
            except (ValueError, OSError) as error:
                result['installed_bundle']['seal_error'] = str(error)
                sealed = False
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result['passed'] and sealed
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'measurement failed'))


if __name__ == '__main__':
    main()
