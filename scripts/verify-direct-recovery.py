#!/usr/bin/env python3
"""Exercise T13 on a private HD desktop. Nothing in the report grants access."""
import argparse
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import tempfile
import time
import traceback
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy
from remote_measurement import SOLID_CANVAS as SOLID, ViewerMeasurement, check_capture, link_mode
from validation import wait
from validation_browser import browser_driver, browser_sources, direct_children, headless_browser
from validation_remote import wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
HEADLESS = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))
SESSION = HEADLESS['SESSION']
LOCK = HEADLESS['PORTAL']['LOCK']
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-core-recovery.py'))
read = SESSION['read']


def elapsed(start, now=None):
    return round(((now or time.monotonic_ns()) - start) / 1e6, 2)


def clean_seat(metrics):
    return (not any(metrics[key] for key in ('keyboard_pressed_count', 'keyboard_forwarded_pressed_count',
                                            'pointer_internal_pressed_count', 'pointer_buttons_pressed',
                                            'pointer_grabbed'))
            and not any(metrics['keyboard_modifiers']['serialized'].values()))


def check_lease(previous, current, gateway_changed=False):
    assert current['phase'] == 'active' and current['delivery'] == 'control' and current['browser_lease']
    if previous:
        assert current['source_epoch'] == previous['source_epoch']
        assert current['browser_lease'] != previous['browser_lease']
        assert current['terminal_count'] == previous['expected_terminal']
        assert current['lease_generation'] > previous['lease_generation']
        if gateway_changed:
            assert current['owner_generation'] > previous['owner_generation']
        else:
            assert current['owner_generation'] == previous['owner_generation']
    return {k: current[k] for k in ('owner_generation', 'lease_generation', 'terminal_count')}


def check_queues(transport):
    # Fetch the gateway's last retired stream. The fault relay's queued bytes
    # are separate from the gateway budgets and are not included in them.
    limits, last = transport['limits'], transport['last']
    report = {}
    for metric, limit in (('input_bytes', 'input_bytes'), ('output_bytes', 'output_bytes'),
                          ('unconfirmed_bytes', 'interactive_window_bytes'),
                          ('input_chunks', 'queue_chunks'), ('output_chunks', 'queue_chunks')):
        peak, bound = last['peak_'+metric], limits[limit]
        assert 0 <= peak <= bound, metric
        report[metric] = dict(peak=peak, limit=bound)
    return report


def check_rejected(session, link, cookie):
    token, = parse_qs(urlsplit(link).fragment)['token']
    code = RECOVERY['EXIT']['session_code']
    url = session['remote']['url']
    assert code(url, token=token) == 403
    assert code(url, cookie=cookie) == 401


def kill_child(process, pid):
    # Only signal an immediate child of this private launcher. Pin the identity
    # before checking parentage so a recycled PID cannot receive the signal.
    with closing(os.fdopen(os.pidfd_open(pid), 'rb')) as handle:
        parent = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[1]
        assert process.poll() is None and int(parent) == process.pid
        start = time.monotonic_ns()
        signal.pidfd_send_signal(handle.fileno(), signal.SIGKILL)
        return start


# Browser timestamps use the first retry notice as their origin. Keep only
# fixed labels and numbers. A resource URL can contain a live lease.
RECOVERY_CLOCK = """() => {
    const body = document.body, bandwidth = document.querySelector('#bandwidth-saving');
    const started = performance.now(), phases = {}, loss = {};
    const badge = document.querySelector('#response-notice');
    const feedback = {available: Boolean(badge), shown: 0};
    const canvas = document.querySelector('#desktop canvas'), desktop = document.querySelector('#desktop');
    const geometry = () => {
        const {x, y, width, height} = canvas.getBoundingClientRect();
        return [x, y, width, height, canvas.width, canvas.height];
    };
    const before = badge ? geometry() : null;
    let retry, announced, sampled;
    const offset = time => Math.round((time - retry) * 100) / 100;
    const observer = new MutationObserver(records => {
        const data = body.dataset, state = data.state, now = performance.now();
        if (badge?.textContent && records.some(r => r.target === badge)) {
            feedback.shown++;
            announced ??= now;
            feedback.connected = state === 'connected' && !desktop.inert;
            requestAnimationFrame(() => {
                if (retry !== undefined || !badge.textContent) return;
                sampled ??= performance.now();
                const style = getComputedStyle(badge), box = badge.getBoundingClientRect();
                feedback.in_view = style.visibility === 'visible' && Number(style.opacity) > 0 &&
                    box.width > 0 && box.height > 0 && box.x >= 0 && box.y >= 0 &&
                    box.right <= innerWidth && box.bottom <= innerHeight;
                feedback.canvas_unchanged = geometry().every((n, i) => n === before[i]);
                feedback.canvas_focus = document.activeElement === canvas;
                feedback.pass_through = style.pointerEvents === 'none' && !badge.contains(
                    document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
            });
        }
        if (retry === undefined) {
            if (state !== 'retrying') return;
            retry = now;
            feedback.clear_on_retry = !badge?.textContent;
            if (announced !== undefined) feedback.notice_lead_ms = -offset(announced);
            if (sampled !== undefined) feedback.sample_lead_ms = -offset(sampled);
            const reasons = ['probe_timeout', 'graphics_timeout', 'send_timeout',
                'connect_timeout', 'handshake_closed', 'transport_closed'];
            loss.reason = reasons.includes(data.healthReason) ? data.healthReason : 'other';
            let details;
            try { details = JSON.parse(data.healthDetails || 'null'); } catch {}
            for (const k of ['pendingFrameAgeMs', 'lastFrameProgressAgeMs', 'pendingProbeAgeMs', 'closeCode'])
                if (Number.isFinite(details?.[k])) loss[k] = details[k];
        }
        if (['connecting', 'draining', 'resizing', 'connected'].includes(state))
            phases[state] ??= offset(now);
        if (records.some(r => r.attributeName === 'data-input-ready') && data.inputReady === 'true')
            phases.input_ready_status ??= offset(now);
        if (phases.connecting !== undefined && records.some(r => r.target === bandwidth)
            && bandwidth.dataset.handshakeMs !== '') {
            const duration = Number(bandwidth.dataset.handshakeMs);
            if (Number.isFinite(duration)) {
                phases.rfb_notice ??= offset(now);
                phases.client_init_duration ??= duration;
            }
        }
        if (state === 'connected') observer.disconnect();
    });
    observer.observe(body, {attributeFilter: ['data-state', 'data-input-ready']});
    if (badge) observer.observe(badge, {childList: true});
    observer.observe(bandwidth, {attributeFilter: ['data-handshake-ms']});
    return () => {
        observer.disconnect();
        const http = [];
        let count = 0;
        for (const e of performance.getEntriesByType('resource')) {
            if (retry === undefined || phases.connected === undefined ||
                e.startTime < started || offset(e.startTime) > phases.connected) continue;
            const u = new URL(e.name);
            if (u.origin !== location.origin || !['/disconnect', '/session', '/output'].includes(u.pathname)) continue;
            if (++count <= 16) http.push({path: u.pathname, start: offset(e.startTime),
                headers: e.responseStart ? offset(e.responseStart) : null,
                end: e.responseEnd ? offset(e.responseEnd) : null});
        }
        feedback.clear_on_return = !badge?.textContent;
        return {loss, phases, http, http_count: count, feedback};
    };
}"""


def retired_stream(last):
    reasons = ('output_timeout', 'client_disconnect', 'pong_timeout', 'input_timeout',
               'health_timeout', 'message_timeout', 'peer_closed', 'socket_error', 'target_closed')
    reason = last.get('reason')
    report = dict(reason=reason if reason in reasons else 'other')
    if reason == 'output_timeout' and last.get('output_timeout_phase') in ('receipt', 'queue'):
        report['output_timeout_phase'] = last['output_timeout_phase']
    return report


class Desktop:
    def __init__(self, stack, browser, process, run, commands, result, product, manifest):
        self.stack, self.process = stack, process
        self.run, self.commands, self.result = run, commands, result
        self.product, self.manifest = product, manifest
        self.dpr = result['dpr']
        self.page = browser.new_page(viewport={'width': 1280, 'height': 900}, device_scale_factor=self.dpr)
        self.errors = []
        self.page.on('pageerror', lambda error: self.errors.append(type(error).__name__))
        self.viewer = stack.enter_context(closing(ViewerMeasurement(self.page)))
        self.page.on('response', self.response)
        self.page.on('websocket', self.socket_created)
        if result.get('held_key_recovery'):
            # Observe just the fixture key, before viewer capture and at the
            # document on the way to the canvas. Never inspect text or URLs.
            self.page.add_init_script("""(() => {
                for (const type of ['keydown', 'keyup']) {
                    for (const [root, stage] of [[window, 'window'], [document, 'document']]) {
                        root.addEventListener(type, event => {
                            if (event.code !== 'KeyN' || !window.lumaHeldN) return;
                            const canvas = document.querySelector('#desktop canvas');
                            window.lumaHeldN.push([stage, type, event.repeat, event.isTrusted,
                                event.target === canvas && document.activeElement === canvas]);
                        }, {capture: true, passive: true});
                    }
                }
            })()""")

    def socket_created(self, socket):
        if 'handoff' in self.step and urlsplit(socket.url).path == '/websocket':
            self.step['handoff'].setdefault('socket_observed_ms', elapsed(self.start))

    def response(self, response):
        path = urlsplit(response.url).path
        if path == '/disconnect' and 'handoff' in self.step and 'connected_ms' not in self.step:
            self.step['handoff'].setdefault('retirement', dict(status=response.status, headers_ms=elapsed(self.start)))
        if path == '/session' and response.status == 200:
            key = 'authorized_ms' if response.request.method == 'POST' else 'session_checked_ms'
            self.step.setdefault(key, elapsed(self.start))

    def begin(self, name, start=None):
        print(self.result['browser'], name, flush=True)
        self.start = start or time.monotonic_ns()
        self.step = dict(start_ns=self.start)
        self.result['checks'][name] = self.step

    def mark(self, name, when=None):
        self.step[name+'_ms'] = elapsed(self.start, when)

    def session(self):
        return read(self.run/'session.json')

    def metrics(self):
        return self.control.request('metrics')

    def lease(self):
        return self.control.request('remote_input_status')['remote_input']

    def generation(self, number):
        session = RECOVERY['ready'](self.process, self.run, number)
        self.directory = self.run/f'generation-{number:03}'
        assert Path(session['run_directory']) == self.directory and session['session_pid'] == self.process.pid
        self.control = self.stack.enter_context(ControlClient(session['runtime']))
        self.step['backend'] = HEADLESS['check_backend'](self.directory, session, self.control)
        self.step['capture'] = check_capture(session, 'headless', self.product, self.manifest)
        self.step['core_sha256'] = session['compositor_build']['sha256']
        self.app = None
        self.text = ''
        return session

    def open_link(self, session, previous=None, *, locked=False):
        # Emulate updating an SSH forward when the gateway's port changes.
        self.proxy = self.stack.enter_context(closing(FaultProxy(session['remote']['port'], path='/websocket')))
        self.link = (self.run/'remote-url').read_text().strip()
        assert link_mode(self.link) == 'hd' and urlsplit(self.link).port == self.proxy.target_port
        self.start_viewer()
        self.mark('open_link')
        self.page.goto(self.proxy.url(self.link), wait_until='commit')
        self.connected(previous, locked=locked, gateway_changed=previous is not None)
        assert 'authorized_ms' in self.step
        cookies = [item for item in self.page.context.cookies() if item['name'].startswith('luma_session_')
                   and item['name'].endswith('_'+str(session['remote']['port']))]
        cookie, = cookies
        self.cookie = cookie['name'] + '=' + cookie['value']

    def start_viewer(self):
        self.viewer.handshakes.clear()
        self.exporter_log = self.directory/'remote-exporter-1.log'
        self.log_offset = self.exporter_log.stat().st_size

    def connected(self, previous, *, locked=False, gateway_changed=False):
        self.canvas = self.page.locator('#desktop canvas')
        if locked:
            # The viewer only enters connected after decoding the full frame.
            # Return an object even on mismatch: never retry a bad first sample.
            first = self.page.wait_for_function("""color => {
                if (document.body.dataset.state !== 'connected') return false;
                const solid = """ + SOLID + """;
                return {black: solid(document.querySelector('#desktop canvas'), color)};
            }""", arg=LOCK['BLACK'], timeout=20000)
            self.mark('connected')
            assert first.json_value()['black'], 'unprotected first connected canvas'
            self.mark('protected_frame')
        else:
            # The selector wait backs off by hundreds of milliseconds. Sample
            # on animation frames and still verify the exact visible locator.
            selector = 'body[data-state=connected] #desktop canvas'
            self.page.wait_for_function("""selector => {
                const canvas = document.querySelector(selector);
                if (!canvas || getComputedStyle(canvas).visibility !== 'visible') return false;
                const box = canvas.getBoundingClientRect();
                return box.width > 0 && box.height > 0;
            }""", arg=selector, timeout=20000)
            assert self.page.locator(selector).is_visible(), 'connected canvas ceased to be visible'
            self.mark('connected')
        self.step['viewer'] = self.viewer.read('hd')
        assert self.step['viewer']['dpr'] == self.dpr
        assert not self.errors and '#' not in self.page.url
        current = self.lease()
        self.step['lease'] = check_lease(previous, current, gateway_changed)
        assert current['owner_pid'] == self.session()['remote']['pid']
        wait(lambda: clean_seat(self.metrics()), 'neutral keyboard and pointer')
        wait_for_frame_encoding(self.exporter_log, 'tight', self.log_offset)
        self.step['encoding'] = 'tight'
        if not locked:
            self.frame()

    def frame(self):
        window = wait(lambda: HEADLESS['visible'](self.control, 'org.luma.Probe'), 'mapped Notes')
        identity = {k: window[k] for k in ('pid', 'id', 'window_generation')}
        if self.app is None:
            self.app = identity
        session = self.session()
        assert self.app == identity and session['demo_pid'] == identity['pid']
        self.step['notes'] = identity
        output, = self.control.state()['state']['outputs']
        assert output['presented_configuration_id'] == output['configuration_id']
        assert output['scale'] == self.dpr
        self.page.wait_for_function("""([x, y, w, h, scale]) => {
            const c = document.querySelector('#desktop canvas');
            if (!c || c.width !== w || c.height !== h) return false;
            const ctx = c.getContext('2d');
            // The inactive window uses three neutral discs. Check their
            // contrast with the header, including before the first focus.
            const rgb = dx => ctx.getImageData((x+dx)*scale, (y+20)*scale, 1, 1).data;
            const bg = rgb(32);
            return [22,42,62].every(x => rgb(x).some((v,i) => i<3 && Math.abs(v-bg[i])>30))
                && [[0,0],[0,h-1],[w-1,0],[w-1,h-1]]
                .every(([a,b]) => ctx.getImageData(a,b,1,1).data[3] === 255);
        }""", arg=[window['x'], window['y'], output['physical_width'], output['physical_height'], self.dpr],
                                    timeout=10000)
        self.mark('notes_frame')
        box = self.canvas.bounding_box()
        self.point = [box[k] + (window[k]+delta)*self.dpr*box[size]/output['physical_'+size]
                      for k, size, delta in [('x', 'width', 140), ('y', 'height', 180)]]

    def type_key(self, key):
        log = self.directory/'input.txt'
        assert (log.read_text() if log.exists() else '') == self.text, 'unexpected input before action'
        self.page.mouse.click(*self.point)
        self.page.keyboard.press('End')
        self.page.keyboard.press(key)
        self.text += key
        wait(lambda: log.exists() and log.read_text() == self.text, 'exact Notes text with no replay')
        self.mark('notes_input')
        wait(lambda: clean_seat(self.metrics()), 'clean seat after input')

    def interrupt(self, *, lock):
        previous = self.lease()
        stream = self.proxy.latest()
        clock = self.page.evaluate_handle(RECOVERY_CLOCK)
        origin = self.page.evaluate('performance.timeOrigin')
        if not lock:
            self.page.mouse.move(*self.point)
            self.page.keyboard.down('Shift')
            self.page.mouse.down()
            wait(lambda: (m := self.metrics())['keyboard_pressed_count'] and m['pointer_buttons_pressed'],
                 'held modifier and button')
        self.start_viewer()
        self.begin('stalled_lock' if lock else 'original_page')
        self.step['handoff'] = {}
        hold = not lock and self.result.get('held_key_recovery')
        stream['blocked'].add('down')
        if lock:
            self.page.keyboard.press('Meta+l')
            wait(lambda: (self.commands/'locked').exists() and self.metrics()['session_lock'] == 'locked',
                 'locked during downlink stall')
            self.mark('locked')
            assert not self.metrics()['presented_windows']
            wait(lambda: stream['queued_down'] > 0, 'stalled viewer has queued output')
        else:
            stream['blocked'].add('up')
            self.page.keyboard.up('Shift')
            self.page.mouse.up()
            self.page.keyboard.press('z')
            wait(lambda: stream['queued_up'] > 0, 'input held on obsolete connection')
            if hold:
                self.page.evaluate('() => { window.lumaHeldN = []; }')
                self.page.keyboard.down('n')
        self.page.wait_for_function("() => document.body.dataset.state === 'retrying'", timeout=10000)
        self.mark('detected')
        self.connected(previous, locked=lock)
        assert self.proxy.latest() is not stream and self.page.evaluate('performance.timeOrigin') == origin
        if hold:
            try:
                self.page.keyboard.down('n')
            finally:
                self.page.keyboard.up('n')
                self.step['held_key_events'] = self.page.evaluate("""() => {
                    const events = window.lumaHeldN;
                    delete window.lumaHeldN;
                    return events;
                }""")
        stream['blocked'].clear()
        wait(lambda: stream['closed'], 'old connection drained')
        self.step.update(relay_queued_down_max=stream['peak_queued_down'], relay_queued_up_max=stream['peak_queued_up'],
                         late_write_bytes=stream['late_write_attempted'], original_page=True)
        transport = self.page.evaluate("""async () => {
            const {transport} = await (await fetch('/session')).json();
            return transport;
        }""")
        self.step['gateway_queues'] = check_queues(transport)
        self.step['handoff']['gateway'] = retired_stream(transport['last'])
        if lock:
            self.unlock()
        self.type_key('l' if lock else 'n')
        if hold:
            assert self.step['held_key_events'] == [
                ['window', 'keydown', False, True, True],
                ['document', 'keydown', False, True, True],
                ['window', 'keydown', True, True, True],
                ['window', 'keyup', False, True, True],
            ], 'stale repeat must reach viewer capture only, and a fresh n must edit Notes exactly once'
        self.step['handoff']['page_from_retry_ms'] = clock.evaluate('read => read()')
        clock.dispose()

    def unlock(self):
        assert self.metrics()['session_lock'] == 'locked' and not self.metrics()['presented_windows']
        (self.commands/'draw').touch()
        wait(lambda: self.canvas.evaluate(SOLID, LOCK['LOCK_COLOR']), 'locker replaces black canvas')
        self.mark('locker_frame')
        self.page.keyboard.press('a')
        self.page.keyboard.press('Enter')
        wait(lambda: self.metrics()['session_lock'] == 'unlocked', 'unlock from browser')
        self.mark('unlocked')
        self.frame()

    def replace_gateway(self):
        before, previous = self.session(), self.lease()
        self.begin('gateway', kill_child(self.process, before['remote']['pid']))
        wait(lambda: self.lease()['phase'] == 'fenced', 'gateway loss retires input')
        self.mark('fenced')
        current = wait(lambda: s if (s := self.session()).get('remote_status') == 'running'
                       and s.get('remote') and s['remote']['pid'] != before['remote']['pid'] else None,
                       'gateway restarted', 25)
        self.mark('new_link')
        assert current['compositor_pid'] == before['compositor_pid']
        assert current['remote_exporter'] == before['remote_exporter']
        check_rejected(current, self.link, self.cookie)
        self.step.update(old_token_status=403, old_cookie_status=401, human_wait_ms=0,
                         port_changed=current['remote']['port'] != before['remote']['port'])
        self.open_link(current, previous)
        self.type_key('g')

    def replace_shell(self):
        before, previous = self.session(), self.lease()
        self.begin('shell', kill_child(self.process, before['shell_pid']))
        current = wait(lambda: s if (s := self.session()).get('shell_status') == 'running'
                       and s['shell_pid'] != before['shell_pid'] else None, 'replacement Shell')
        last = current['shell_last_exit']
        assert last['pid'] == before['shell_pid'] and last['exit_code'] == -signal.SIGKILL
        self.mark('detected', last['detected_ns'])
        self.mark('ready', current['shell_ready_ns'])
        self.step['detection_to_ready_ms'] = elapsed(last['detected_ns'], current['shell_ready_ns'])
        assert self.lease()['browser_lease'] == previous['browser_lease']
        self.page.keyboard.press('Meta+F6')
        wait(lambda: self.control.state()['state']['dock_keyboard']['panel'] == 'dock', 'replacement Dock focus')
        self.page.keyboard.press('Escape')
        self.frame()
        self.type_key('s')

    def replace_core(self):
        before, epoch, old_dir = self.session(), self.control.epoch, self.directory
        (self.commands/'draw').unlink(missing_ok=True)
        with ExitStack() as old:
            fds = [RECOVERY['pidfd'](old, pid) for pid in (before['compositor_pid'], before['shell_pid'],
                   before['demo_pid'], before['dbus_pid'], before['remote_exporter']['pid'], before['remote']['pid'])]
            self.begin('core', kill_child(self.process, before['compositor_pid']))
            current = self.generation(2)
            self.mark('new_generation')
            failure = read(old_dir/'session.json')['session_failure']
            assert failure['component'] == 'compositor' and failure['exit_code'] == -signal.SIGKILL
            self.mark('detected', failure['detected_ns'])
            assert all(select.select([fd], [], [], 0)[0] for fd in fds)
            assert not Path(before['runtime']).exists() and epoch != self.control.epoch
            assert current['remote_input_source'] != before['remote_input_source']
            check_rejected(current, self.link, self.cookie)
        wait(lambda: self.metrics()['session_lock'] == 'locked', 'replacement starts locked')
        self.step.update(human_wait_ms=0, old_cookie_status=401, old_token_status=403)
        self.open_link(current, locked=True)
        self.unlock()
        self.type_key('c')

    def block_exporter(self):
        # T13 covers today's fail-closed contract. A future T16 verifier must
        # separately prove authenticated source replacement and failure handling.
        before = self.session()
        self.begin('exporter_blocked', kill_child(self.process, before['remote_exporter']['pid']))
        wait(lambda: self.lease()['phase'] == 'blocked', 'source blocked')
        self.mark('blocked')
        assert self.lease()['blocked_reason'] == 'exporter_exited'
        wait(lambda: clean_seat(self.metrics()), 'failed source releases seat')
        assert SESSION['command'](self.run, 'restart-remote', session_root=self.product).returncode == 0
        current = wait(lambda: s if (s := self.session())['remote_restart_requests']
                       > before['remote_restart_requests'] else None, 'restart request processed')
        assert current['remote_restart_request_outcome'] == current['remote_status'] == 'source_blocked'
        assert current['remote'] is None and current['remote_restarts'] == before['remote_restarts']
        assert not (self.run/'remote-url').exists() and self.lease()['phase'] == 'blocked'
        assert not self.lease()['allows_input']
        assert all(before[k] == current[k] for k in ('remote_input_source', 'remote_exporter', 'compositor_pid'))
        window = HEADLESS['visible'](self.control, 'org.luma.Probe')
        assert all(window[k] == value for k, value in self.app.items())
        assert (self.directory/'input.txt').read_text() == self.text
        self.step['status'] = current['remote_status']
        self.mark('restart_refused')

    def exercise(self):
        self.begin('initial')
        self.open_link(self.generation(1))
        self.type_key('a')
        self.interrupt(lock=False)
        self.replace_gateway()
        self.replace_shell()
        self.interrupt(lock=True)
        self.replace_core()
        self.block_exporter()
        assert not self.errors


def exercise(driver, driver_pid, kind, args, base, binary, launch, product, manifest, result):
    case = base/kind
    case.mkdir()
    home, commands, run = case/'home', case/'commands', case/'live'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    wrapper = case/'locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    wrapper.chmod(0o700)
    flags = ['--direct-desktop', '--recover-core', '--session-locker', str(wrapper)]
    if not manifest:
        flags += ['--profile', args.profile]
    with launch(run, home, case/'profile', extra_args=flags) as (process, _), ExitStack() as stack:
        executable = args.chromium_executable if kind == 'chromium' else args.firefox_executable
        browser, result['browser_sha256'] = stack.enter_context(
            headless_browser(driver, driver_pid, case/'browser-home', kind, executable))
        result['version'] = browser.version
        Desktop(stack, browser, process, run, commands, result, product, manifest).exercise()
    assert process.returncode == 0 and not (run/'remote-url').exists()
    result['passed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    target.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--browser', choices=('chromium', 'firefox', 'both'), default='both')
    parser.add_argument('--dpr', type=int, choices=(1, 2), default=2)
    parser.add_argument('--held-key-recovery', action='store_true',
                        help='hold a desktop key through automatic reconnect (functional check only)')
    parser.add_argument('--chromium-executable', default='/usr/bin/chromium')
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.firefox_executable:
        args.firefox_executable = args.firefox_executable.resolve(strict=True)
    root = ROOT/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    # The launcher records canonical run paths even when a checkout shares .local.
    base = Path(tempfile.mkdtemp(prefix='t13-', dir=root)).resolve(strict=True)
    print(base, flush=True)
    result = dict(passed=False, gpu_validation=False, cases=[], mode='hd',
                  timing='monotonic ms from fault or initial launch observation, automated link opening',
                  source_sha256=browser_sources(ROOT),
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    try:
        product, manifest, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
            result.update(commit=manifest['commit'], payload_sha256=manifest['payload']['sha256'])
        binary, _ = LOCK['build_fixture'](base)
        with browser_driver(sync_playwright) as (driver, driver_pid):
            for kind in (('chromium', 'firefox') if args.browser == 'both' else (args.browser,)):
                case = dict(browser=kind, dpr=args.dpr, passed=False, checks={})
                if args.held_key_recovery:
                    case['held_key_recovery'] = True
                result['cases'].append(case)
                try:
                    exercise(driver, driver_pid, kind, args, base, binary, launch, product, manifest, case)
                except Exception as error:
                    # Playwright exception messages may contain the private link.
                    case['failure'] = dict(kind=type(error).__name__,
                                           frames=[f'{Path(f.filename).name}:{f.lineno}'
                                                   for f in traceback.extract_tb(error.__traceback__)])
                    if isinstance(error, AssertionError) and str(error).startswith('Timed out: ') and len(str(error)) < 120:
                        case['failure']['timeout'] = str(error)
                    print(kind, case['failure'], flush=True)
                finally:
                    (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        if args.installed_bundle:
            store, name = args.installed_bundle
            from releasectl import Releases
            result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
            assert result['sealed_after_run']
        result['passed'] = all(case['passed'] for case in result['cases'])
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
