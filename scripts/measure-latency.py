#!/usr/bin/env python3
"""Browser keydown -> native Qt -> decoded canvas timing; never photon timing."""
import argparse
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import random
import signal
import socket
import subprocess
import threading
import time
import urllib.request

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from network_fault import FaultProxy
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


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
        ideal = len(payload) * 8 / rate + delay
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


OBSERVER = """({x, y, sequence}) => {
  if (window.latency) window.latency.stop();
  const canvas = document.querySelector('#desktop canvas');
  const ctx = canvas.getContext('2d');
  let active = true, raf, pending = null;
  const state = {samples: [], error: null, sequence};
  function key(event) {
    if (event.code !== 'Space' || event.repeat) return;
    if (pending) { state.error = 'Overlapping measurement inputs'; return; }
    const now = performance.now();
    pending = {sequence: ++state.sequence, start_ms: now, last_missing_ms: now, trusted: event.isTrusted};
  }
  function frame() {
    if (!active) return;
    if (pending) {
      const rgb = ctx.getImageData(x + 24, y + 28, 192, 1).data;
      let value = 0;
      for (let bit = 0; bit < 16; bit++) {
        const offset = (6 + bit * 12) * 4;
        if (rgb[offset] + rgb[offset + 1] + rgb[offset + 2] > 384) value += 1 << bit;
      }
      const now = performance.now();
      if (value === pending.sequence) {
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
  window.addEventListener('keydown', key, true);
  state.stop = () => { active = false; cancelAnimationFrame(raf); window.removeEventListener('keydown', key, true); };
  window.latency = state;
  raf = requestAnimationFrame(frame);
}"""


def summarize(samples):
    values = sorted(s['latency_ms'] for s in samples)
    def percentile(p):
        return values[max(0, math.ceil(len(values) * p) - 1)]
    return {'count': len(values), 'min_ms': values[0], 'p50_ms': percentile(.50),
            'p95_ms': percentile(.95), 'p99_ms': percentile(.99), 'max_ms': values[-1],
            'mean_ms': sum(values) / len(values), 'percentile_method': 'nearest rank'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--samples', type=int, default=100)
    args = parser.parse_args()
    if not 20 <= args.samples <= 1000:
        parser.error('samples must be in 20..1000')
    run = ROOT / '.local/verification' / f"latency-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'trusted CDP browser keydown through RFB/native Qt to canvas pixel observation',
              'input_to_photon': False, 'gpu_validation': False, 'cases': [], 'warmup_count': 10,
              'spacing_seed': 20261106, 'spacing_range_ms': [5, 45],
              'samples_per_case': args.samples, 'network_model': 'loopback TCP relay, no artificial loss',
              'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                  'scripts/measure-latency.py', 'scripts/network_fault.py', 'scripts/browser_fixture.py',
                  'tests/clients/render_probe.py', 'tests/clients/RenderProbe.qml')}}
    process = fixture = browser = proxy = session = None
    link = ''
    try:
        result['calibration'] = [calibrate(50_000_000, .01), calibrate(5_000_000, .04)]
        print('relay calibration passed', flush=True)
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-remote', '--output-dir', str(run)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'latency session', 40)
        session = json.loads((run / 'session.json').read_text())
        qt_env, _ = prepare(dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache')), 'luma')
        with (run / 'render-probe.log').open('wb') as log:
            fixture = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), str(ROOT / 'tests/clients/render_probe.py')],
                                       env=qt_env, stdout=log, stderr=log, start_new_session=True)
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright)
            page = browser.page
            result['browser'] = browser.browser.version
            sequence = 0
            rng = random.Random(result['spacing_seed'])
            for name, delay, rate in [('direct-loopback', 0, None), ('relay-loopback', 0, None),
                                      ('rtt20-50mbps', .01, 50_000_000), ('rtt80-5mbps', .04, 5_000_000)]:
                print('measure', name, flush=True)
                link = (run / 'remote-url').read_text().strip()
                if name != 'direct-loopback':
                    proxy = FaultProxy(session['remote']['port'], delay=delay, bits_per_second=rate)
                    link = proxy.url(link)
                page.goto(link)
                page.locator('body[data-state="connected"]').wait_for()
                browser.focus()
                def geometry():
                    return next((w for w in control.state()['state']['windows'] if w['pid'] == fixture.pid), None)
                geom = wait(geometry, 'render fixture')
                assert control.state()['state']['outputs'][0]['scale'] == 1
                box = page.locator('#desktop canvas').bounding_box()
                page.mouse.click(box['x'] + geom['x'] + 400, box['y'] + geom['y'] + 60)
                page.wait_for_timeout(500)
                page.evaluate(OBSERVER, dict(x=geom['x'], y=geom['y'], sequence=sequence))
                spacing = []
                for index in range(args.samples + 10):
                    spacing.append(rng.uniform(5, 45))
                    page.wait_for_timeout(spacing[-1])
                    page.keyboard.press('Space')
                    page.wait_for_function('(n) => window.latency.error || window.latency.samples.length === n', arg=index + 1, timeout=7000)
                    state = page.evaluate('({error:latency.error, samples:latency.samples})')
                    assert not state['error'], state
                page.evaluate('latency.stop()')
                state = page.evaluate('({samples:latency.samples, sequence:latency.sequence})')
                for sample, idle in zip(state['samples'], spacing):
                    sample['requested_idle_before_key_ms'] = idle
                assert all(s['trusted'] for s in state['samples'])
                assert [s['sequence'] for s in state['samples']] == list(range(sequence + 1, sequence + args.samples + 11))
                sequence = state['sequence']
                measured = state['samples'][10:]
                relay = proxy.latest() if proxy else None
                case = {'name': name, 'propagation_rtt_ms': delay * 2000, 'bits_per_second_each_direction': rate,
                        'summary': summarize(measured), 'warmup': state['samples'][:10], 'samples': measured,
                        'relay_bytes': {direction: relay['sent_' + direction] for direction in ('up', 'down')} if relay else None,
                        'geometry': geom, 'viewport': page.evaluate('({width:innerWidth,height:innerHeight,dpr:devicePixelRatio})')}
                result['cases'].append(case)
                (run / 'partial-result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
                print(name, case['summary'], flush=True)
                page.locator('#disconnect').click()
                page.locator('body[data-state="disconnected"]').wait_for()
                def released():
                    value = page.evaluate("fetch('/session').then(r => r.json())")
                    return value if not value['busy'] else None
                case['server_transport'] = wait(released, 'lease release after measurement')['transport']['last']
                if proxy:
                    proxy.close()
                    proxy = None
                page.goto('about:blank')
            browser.close()
            browser = None
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error).replace(link.split('#token=')[-1], '<redacted>') if link else str(error))
    finally:
        if proxy:
            proxy.close()
        if browser:
            browser.close()
        if fixture and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            owned = [session['session_pid'], session['compositor_pid'], session['shell_pid'],
                     *session['remote_pids'], *([fixture.pid] if fixture else [])]
            with socket.socket() as probe:
                port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                'credentials_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned)}
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'measurement failed'))


if __name__ == '__main__':
    main()
