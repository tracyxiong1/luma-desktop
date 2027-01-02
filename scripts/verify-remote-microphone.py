#!/usr/bin/env python3
"""Record a browser microphone through the remote desktop's private PulseAudio source."""
import argparse
from array import array
import base64
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import select
import shlex
from statistics import median
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from microphone_recovery import check_trace, restore_shared_link, trace_frames
from network_fault import FaultProxy
from releasectl import Releases
from remote_audio import MICROPHONE_FORMAT, MICROPHONE_SINK, MICROPHONE_SOURCE, SINK, AudioRuntime
from remote_measurement import ECHO_FLAGS, SOLID_CANVAS
from validation import check_installation_on_exit, path_identity, verification_root, wait
from validation_duplex import DuplexCheck, FREQUENCY, PlaybackWire, RATE, microphone_level
from validation_remote import supports_remote_fixed_size, wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
AUDIO = runpy.run_path(str(ROOT/'scripts/verify-remote-audio.py'))


@contextmanager
def browser_input(root):
    with tempfile.TemporaryDirectory(prefix='luma-browser-mic-') as runtime, (root/'browser-pulse.log').open('wb') as log:
        audio = AudioRuntime(runtime)

        def launch(args, _name, env):
            return subprocess.Popen(args, env=env, stdout=log, stderr=log)

        server = audio.start(launch, microphone=True)
        try:
            wait(audio.socket.is_socket, 'browser private PulseAudio input', 5)
            tone = root/'microphone.raw'
            signal = array('h', (round(13000*math.sin(math.tau*FREQUENCY*i/RATE)) for i in range(RATE)))
            tone.write_bytes(signal.tobytes()*90)
            with tone.open('rb') as raw, AUDIO['owned_process'](
                [str(audio.player), '--playback', '--raw', '--format=s16le', '--channels=1',
                 f'--device={MICROPHONE_SINK}', f'--rate={RATE}'],
                env=audio.child_environment(**audio.client_environment()), stdin=raw, stderr=log
            ):
                yield audio
        finally:
            server.terminate()
            server.wait(timeout=5)


def record_level(audio, log, audible, *, device='@DEFAULT_SOURCE@'):
    with AUDIO['owned_process'](
        [str(audio.recorder), '--raw', '--format=s16le', '--channels=1', f'--rate={RATE}',
         f'--device={device}', '--latency-msec=40'],
        env=audio.child_environment(**audio.client_environment()), stdout=subprocess.PIPE, stderr=log
    ) as process:
        deadline = time.monotonic() + 7
        raw = bytearray()
        while time.monotonic() < deadline:
            if not select.select([process.stdout], [], [], .25)[0]:
                continue
            block = os.read(process.stdout.fileno(), RATE//5 - len(raw))
            assert block, 'private recorder unexpectedly closed'
            raw.extend(block)
            if len(raw) == RATE//5:
                samples = array('h')
                samples.frombytes(raw)
                level = microphone_level(samples)
                if (audible and level > 1500) or (not audible and max(map(abs, samples)) < 20):
                    return level
                raw.clear()
        raise AssertionError(f'Expected {device} to be {"audible" if audible else "silent"}')


def exercise_system_firefox(root, browser, binary, url, destination, control, log, record):
    directory = root/'system-firefox'
    profile = directory/'profile'
    profile.mkdir(mode=0o700, parents=True)
    (profile/'user.js').write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("browser.startup.homepage_override.mstone", "ignore");\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("media.navigator.permission.disabled", true);\n'
    )
    connection = directory/'connect.html'
    connection.write_text('<script>location.replace('+json.dumps(url)+')</script>')
    connection.chmod(0o600)
    environment = dict(browser.env, HOME=str(directory), XDG_CONFIG_HOME=str(directory/'config'),
                       XDG_CACHE_HOME=str(directory/'cache'))
    environment.pop('DBUS_SESSION_BUS_ADDRESS', None)
    environment.pop('SESSION_MANAGER', None)

    def owner():
        state = control.request('remote_input_status')['remote_input']
        return state['browser_lease'] if state['phase'] == 'active' else None

    argv = [binary, '--no-remote', '--new-instance', '--profile', str(profile),
            '--remote-debugging-port', '0', '--width', '1440', '--height', '1040', connection.as_uri()]
    try:
        with (directory/'firefox.log').open('wb') as output, AUDIO['owned_process'](
            argv, env=environment, stdout=output, stderr=output, start_new_session=True
        ) as firefox:
            def window():
                names = subprocess.run(
                    ['xdotool', 'search', '--all', '--onlyvisible', '--pid', str(firefox.pid), '--name', '^Luma Desktop'],
                    env=environment, text=True, capture_output=True, timeout=4,
                )
                return next(iter(names.stdout.splitlines()), None)

            def address():
                match = re.search(r'WebDriver BiDi listening on (ws://127\.0\.0\.1:\d+)',
                                  (directory/'firefox.log').read_text(errors='replace'))
                return match.group(1) if match else None

            window_id = wait(window, 'the system Firefox viewer window')
            endpoint = wait(address, 'the private Firefox WebDriver endpoint')
            lease = wait(owner, 'system Firefox holds an authenticated desktop lease')
            probe = ROOT/'scripts/verify-native-firefox-background.mjs'
            sample = subprocess.run(['node', str(probe), endpoint, window_id, 'microphone'],
                                    env=dict(environment, **destination.client_environment()),
                                    capture_output=True, text=True, timeout=32)
            (directory/'microphone-bidi.log').write_text(sample.stdout+sample.stderr)
            assert sample.returncode == 0, sample.stderr
            assert owner() == lease
            peak = record_level(destination, log, True)
            subprocess.run(['xdotool', 'key', 'space'], env=environment, check=True, timeout=5)
            wait(lambda: not any(entry['properties'].get('application.name') == 'Luma Remote Microphone'
                                 for entry in AUDIO['audio_call'](destination, 'list', 'sink-inputs')),
                 'system Firefox stops the restarted microphone explicitly')
            silent = record_level(destination, log, False)
            record('system Firefox stops the microphone when hidden and requires an explicit restart on the same lease',
                   binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                   same_lease=True, microphone_peak=peak, silent_level=silent, states=json.loads(sample.stdout))
    finally:
        connection.unlink(missing_ok=True)


def check_direct_capture(desk):
    """Only a browser recording from our private virtual source counts."""
    if desk.direct is None:
        return
    assert AUDIO['direct_connection'](desk) == desk.direct['connections'][-1]
    index, = (entry['index'] for entry in AUDIO['audio_call'](desk.speaker, 'list', 'sources')
              if entry['name'] == MICROPHONE_SOURCE)
    stream, = (entry for entry in AUDIO['audio_call'](desk.speaker, 'list', 'source-outputs')
               if entry['source'] == index)
    pid = AUDIO['browser_audio_pid'](stream, desk.direct['browser']['pid'])
    desk.direct.setdefault('recordings', []).append(dict(connection=len(desk.leases), stream_pid=pid))


def check_direct_connections(desk, expected):
    if desk.direct is None:
        return
    assert AUDIO['direct_connection'](desk) == desk.direct['connections'][-1] and not desk.errors
    assert len(desk.leases) == len(set(desk.leases)) == len(desk.direct['connections']) == expected
    assert {row['connection'] for row in desk.direct['recordings']} == set(range(1, expected+1))
    desk.measurement.close()


def exercise(root, desk, browser, source, destination, commands, log, record, firefox, native_tab_visibility,
             *, display_session=None, duplex=None, live_reference=False, playback_wire=None,
             repeat_playback=0, diagnostics=None):
    page = browser.page
    probe = None

    def screenshot(name):
        if display_session is None:
            page.screenshot(path=str(root/name))
            return
        # page.screenshot() restores the original tab's default 1x viewport.
        # Capture directly so the 2x viewer never negotiates a smaller output.
        png = display_session.send('Page.captureScreenshot', {'format': 'png'})
        (root/name).write_bytes(base64.b64decode(png['data'], validate=True))

    button = page.locator('#microphone')
    status = page.locator('#microphone-status')
    assert page.request.get(desk.base+'/session').json()['microphone'] == MICROPHONE_FORMAT
    expect(button).to_be_enabled()
    expect(button).to_have_attribute('aria-pressed', 'false')

    def sink_input():
        return next((entry for entry in AUDIO['audio_call'](destination, 'list', 'sink-inputs')
                     if entry['properties'].get('application.name') == 'Luma Remote Microphone'), None)

    def stopped():
        expect(button).to_have_attribute('aria-pressed', 'false')
        wait(lambda: page.evaluate('micStreams.every(s => s.getTracks().every(t => t.readyState === "ended"))'),
             'browser microphone tracks stopped')
        wait(lambda: not sink_input(), 'remote microphone playback client has exited')

    def start(*, restart=False):
        if probe:
            probe.microphone_click()
        with probe.silent_restart(microphone=True) if probe and restart else nullcontext():
            button.click()
            expect(button).to_have_attribute('aria-pressed', 'true', timeout=7000)
        peak = record_level(destination, log, True)
        check_direct_capture(desk)
        return peak

    assert page.evaluate('micRequests') == 0
    assert not sink_input()
    record_level(destination, log, False)

    if not firefox:
        cdp = browser.browser.new_browser_cdp_session()
        permission = dict(origin=desk.base, permission={'name': 'microphone'})
        cdp.send('Browser.setPermission', dict(permission, setting='denied'))
        button.click()
        expect(status).to_have_text('浏览器未授权麦克风。')
        stopped()
        cdp.send('Browser.setPermission', dict(permission, setting='granted'))
        record('denying the real Chromium microphone permission leaves the remote source silent')

    peak = start()
    assert page.evaluate('micStreams.at(-1).getAudioTracks()[0].readyState') == 'live'
    sink = next(item for item in AUDIO['audio_call'](destination, 'list', 'sinks')
                if item['name'] == MICROPHONE_SINK)
    assert wait(sink_input, 'microphone writer connected to PulseAudio')['sink'] == sink['index']
    assert record_level(destination, log, False, device=SINK+'.monitor') == 0
    record('browser permission and explicit start deliver the 617 Hz tone to the default remote source only',
           sample_rate=RATE, tone_peak=peak)
    screenshot('microphone-toolbar.png')

    tone = root/'desktop-output.raw'
    AUDIO['generate_tone'](tone)
    with AUDIO['playing_tone'](destination, tone, log):
        desk.start()
        stereo = AUDIO['wait_for_stereo'](source, AUDIO['stereo_present'])
        peak = record_level(destination, log, True)
        desk.button.click()
        desk.stopped()
    record('desktop stereo playback and the mono browser microphone work at the same time',
           desktop_stereo=stereo, microphone_peak=peak)

    # An authenticated second socket for this lease must not replace the active writer.
    assert not upgrade(page, desk.leases[-1])
    button.click()
    stopped()
    record_level(destination, log, False)
    record('explicit stop ends the browser track, closes the PulseAudio writer and returns the source to silence')

    if duplex is not None:
        probe = DuplexCheck(desk, source, destination, log, sink_input, AUDIO,
                            live_reference=live_reference, playback_wire=playback_wire)
        if desk.direct is None and diagnostics is not None:
            diagnostics['restart_observations'] = probe.observations
            diagnostics['quiet_windows'] = probe.quiet_windows
        duplex.enter_context(AUDIO['playing_tone'](destination, tone, log))
        before_lock = probe.play(microphone_off=True)
    lock_peak = start()
    if probe:
        locked_owner = probe.active()
    page.locator('canvas').focus()
    page.keyboard.press('Meta+l')
    wait(lambda: (commands/'locked').exists(), 'real lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locker focused')
    if desk.direct is not None:
        wait(lambda: page.locator('#desktop canvas').evaluate(SOLID_CANVAS, AUDIO['LOCK']['LOCK_COLOR']),
             'the browser presents the entire lock surface')
    stopped()
    expect(status).to_contain_text('桌面已锁定')
    locked_close = page.evaluate('window.micClose')
    assert locked_close == dict(code=4001, reason='microphone_locked', clean=True), locked_close
    if probe:
        locked = probe.retired(locked_owner, reconnect=False)
        assert desk.post() == (409, {'error': 'audio_locked'})
        probe.microphone_click()
    button.click()
    expect(status).to_contain_text('桌面已锁定')
    stopped()
    page.locator('canvas').focus()
    if desk.direct is not None:
        assert not (commands/'credential-started').exists()
        assert AUDIO['direct_connection'](desk) == desk.direct['connections'][-1]
    page.keyboard.press('a')
    if desk.direct is not None:
        wait(lambda: (commands/'credential-started').exists(), 'the original locker receives the first key')
    page.keyboard.press('Enter')
    wait(lambda: (commands/'unlocked').exists(), 'real unlock')
    assert not sink_input()
    if probe:
        probe.retired(locked_owner, reconnect=False)
    unlock_peak = start(restart=True)
    if probe:
        probe.speaker_silent()
        before_disconnect = probe.play(microphone_off=False)
        previous = probe.active()
        record('locking stops both live channels and unlocking grants neither without a separate click',
               before_lock=before_lock, microphone_peak=lock_peak, locked=locked,
               resumed_stereo=before_disconnect, resumed_microphone=unlock_peak)
    record('lock retires input with a clean close and rejects a new stream until unlock and another click',
           locked_close=locked_close)

    former = desk.leases[-1]
    desk.reconnect()
    stopped()
    if probe:
        retired = probe.retired(previous, reconnect=True)
        stale_playback = desk.post(lease=former)
        assert stale_playback == (409, {'error': 'stale_connection'})
    assert desk.leases[-1] != former
    stale_capture = upgrade(page, former)
    assert not stale_capture
    if probe:
        # Keep the independent pre-consent checks even if the next click fails.
        target = desk.direct if desk.direct is not None else diagnostics
        if target is not None:
            target['before_playback_restart'] = dict(retired=retired, stale_playback_status=stale_playback[0],
                                                     stale_microphone_opened=stale_capture)
        resumed = probe.play(microphone_off=True)
        assert not sink_input()
        if repeat_playback:
            repeated = [probe.repeat_playback() for _ in range(repeat_playback)]
            if target is not None:
                target['repeated_stereo'] = repeated
    reconnect_peak = start(restart=True)
    if probe:
        probe.active()
        if desk.direct is not None:
            assert {row['connection'] for row in desk.direct['playback']} == {1, 2}
        desk.button.click()
        desk.stopped()
        wait(lambda: not AUDIO['remote_capture'](destination), 'new desktop monitor exits after explicit stop')
        probe.speaker_silent()
        duplex.close()
        expected = ['microphone'] + ['speaker'] * (2 + repeat_playback) + ['microphone']
        assert [r['channel'] for r in probe.restarts] == expected
        record('reconnecting ends both live channels and the new lease requires separate playback and capture clicks',
               retired=retired, resumed_stereo=resumed, resumed_microphone=reconnect_peak,
               silent_restarts=probe.restarts)
    record('disconnect retires input, the old lease is rejected and reconnect needs another click')

    if not firefox or native_tab_visibility:
        current_lease = desk.leases[-1]
        requested = page.evaluate('micRequests')
        page.evaluate('''() => {
            window.micVisibility = [];
            document.addEventListener('visibilitychange', event => {
                micVisibility.push({state: document.visibilityState, trusted: event.isTrusted});
            });
        }''')
        browser.focus()
        subprocess.run(['xdotool', 'key', 'ctrl+t'], env=browser.env, check=True, timeout=5)
        wait(lambda: page.evaluate('document.hidden'), 'real browser shortcut hides the remote tab', 5)
        stopped()
        silence = record_level(destination, log, False)
        subprocess.run(['xdotool', 'key', 'ctrl+Page_Up'], env=browser.env, check=True, timeout=5)
        wait(lambda: page.evaluate('!document.hidden'), 'real browser shortcut returns to the remote tab', 5)
        visibility = page.evaluate('micVisibility')
        assert visibility == [dict(state='hidden', trusted=True), dict(state='visible', trusted=True)], visibility
        expect(status).to_have_text('切到后台后麦克风已关闭，请重新开启。')
        expect(button).to_have_attribute('aria-pressed', 'false')
        assert not sink_input() and page.evaluate('micRequests') == requested
        assert desk.leases[-1] == current_lease and desk.owner()['browser_lease'] == current_lease
        screenshot('microphone-tab-return.png')
        peak = start()
        assert page.evaluate('micRequests') == requested + 1
        record('real tab switching stops the microphone, explains why and requires another click on the same lease',
               visibility=visibility, silent_level=silence, microphone_peak=peak, same_lease=True)

    check_direct_connections(desk, 2)
    page.goto('about:blank')
    wait(lambda: not sink_input(), 'page exit retires the microphone writer')
    wait(lambda: desk.owner()['phase'] == 'fenced', 'page exit fences the desktop lease')
    if desk.direct is not None:
        assert desk.owner()['terminal_count'] == desk.direct['connections'][-1]['expected_terminal']
    record('leaving the page closes capture and fences the old browser lease')
    assert not desk.errors, desk.errors


def upgrade(page, lease):
    return page.evaluate('''lease => new Promise(resolve => {
        const socket = new WebSocket('ws://' + location.host + '/microphone?lease=' + lease);
        socket.onopen = () => { socket.close(); resolve(true); };
        socket.onclose = () => resolve(false);
    })''', lease)


def check_desktop_input(desk, value, dpr, logical_size=(1280, 800)):
    page, control = desk.page, desk.control
    canvas = page.locator('canvas')
    state = control.state()['state']
    window = next(window for window in state['windows'] if window['app_id'] == 'org.luma.Probe')
    output = state['outputs'][0]
    scale = output['scale']
    assert scale == dpr
    if desk.direct is not None:
        # HD follows the viewport. Match the frame actually presented at negotiation.
        viewer = desk.direct['connections'][-1]['viewer']
        logical_size = (viewer['width']/dpr, viewer['height']/dpr)
    assert (output['width'], output['height']) == logical_size
    # The first line starts below the 44 px title bar and 20 px editor
    # padding. A stacked title adds 20 px, still inside this same strip.
    x, y = round((window['x']+20)*scale), round((window['y']+64)*scale)
    width, height = round(360*scale), round(72*scale)
    box = canvas.bounding_box()
    dimensions = canvas.evaluate('canvas => [canvas.width, canvas.height]')
    assert dimensions == [round(size*dpr) for size in logical_size]
    wait(lambda: canvas.evaluate('''(canvas, [x, y]) => {
        const pixel = canvas.getContext('2d').getImageData(x, y, 1, 1).data;
        return pixel[0] > 180 && pixel[1] > 180 && pixel[2] > 180 && pixel[3] === 255;
    }''', [x,y]), 'the Notes client area is visible in the decoded framebuffer')
    # Compare the text area only. The desktop clock and the caret can change
    # independently of this input.
    canvas.evaluate('''(canvas, [x, y, width, height]) => {
        window.notesBefore = canvas.getContext('2d').getImageData(x, y, width, height).data;
    }''', [x,y,width,height])
    page.mouse.click(box['x']+box['width']/dimensions[0]*(window['x']+100)*scale,
                     box['y']+box['height']/dimensions[1]*(window['y']+180)*scale)
    page.keyboard.type(value, delay=40)
    notes = desk.run/'input.txt'
    wait(lambda: notes.exists() and value in notes.read_text(), 'isolated Notes receives shaped-link input')
    wait(lambda: canvas.evaluate('''(canvas, [x, y, width, height]) => {
        const later = canvas.getContext('2d').getImageData(x, y, width, height).data;
        return later.reduce((count, byte, index) => count + Number(byte !== window.notesBefore[index]), 0) > 120;
    }''', [x,y,width,height]), 'Notes text changes decoded framebuffer pixels')


def check_firefox_resize(desk, result, record, dpr):
    page = desk.page
    page.evaluate('''() => {
      const trace = window.narrowResize = {};
      const original = document.querySelector('canvas');
      const [oldWidth, oldHeight] = [original.width, original.height];
      const observer = new MutationObserver(() => {
        const canvas = document.querySelector('canvas');
        const state = document.body.dataset.state;
        if (state === 'resizing') trace.started = performance.now();
        if (state !== 'connected' || !trace.started || !canvas ||
            canvas.width <= oldWidth || canvas.height <= oldHeight) return;
        const {width, height} = canvas;
        const context = canvas.getContext('2d');
        const samples = [[width - 1, 0], [0, height - 1], [width - 1, height - 1]]
          .map(([x, y]) => [...context.getImageData(x, y, 1, 1).data]);
        Object.assign(trace, {restored: performance.now(), width, height, samples,
                              inert: document.querySelector('#desktop').inert});
        observer.disconnect();
      });
      observer.observe(document.body, {attributes: true, attributeFilter: ['data-state']});
    }''')
    page.locator('#resize').check()
    try:
        trace = wait(lambda: page.evaluate('narrowResize.samples ? narrowResize : null'),
                     'Firefox presents the resized 2x framebuffer', 18)
        assert not trace['inert'] and all(pixel[3] == 255 for pixel in trace['samples']), trace
        logical_size = tuple(round(trace[key] / dpr) for key in ('width', 'height'))
        check_desktop_input(desk, 'After Firefox resize', dpr, logical_size)
        record('Firefox restores editing after the enlarged 2x framebuffer is painted', **trace)
    finally:
        result['firefox_resize'] = page.evaluate('window.narrowResize')


def degraded_desktop(desk, proxy, record):
    page = desk.page
    bandwidth = page.locator('#bandwidth-saving')
    expect(bandwidth).not_to_be_checked()
    desktop = next(state for state in proxy.connections if state.get('channel') == '/websocket')
    exporter = desk.run/'remote-exporter-1.log'
    offset = exporter.stat().st_size
    lease = desk.leases[-1]
    desktop['delay'], desktop['bits_per_second'] = proxy.delay, proxy.bits_per_second
    expect(bandwidth).to_be_checked(timeout=8000)
    expect(bandwidth).to_have_attribute('data-mode', 'automatic')
    wait_for_frame_encoding(exporter, 'tight', offset)
    assert desk.leases[-1] == lease and desk.owner()['phase'] == 'active'
    record('two slower probes switch the active desktop to Tight on the original lease')

    desktop['bits_per_second'] = 5_000_000
    offset = exporter.stat().st_size
    bandwidth.uncheck()
    wait_for_frame_encoding(exporter, 'hextile', offset)
    expect(bandwidth).to_have_attribute('data-mode', 'manual')
    # Keep the propagation delay. Two additional slow probes would select
    # Tight here if the explicit choice had been lost.
    page.wait_for_timeout(2600)
    expect(bandwidth).not_to_be_checked()
    expect(page.locator('body')).to_have_attribute('data-state', 'connected')
    assert desk.leases[-1] == lease
    record('manual Hextile remains selected while the same probes are still delayed')


def queue_delay(trace):
    """Shared FIFO wait ahead of microphone TCP reads, before serialization and propagation."""
    waits = [1000*ahead for _, _, ahead, _ in trace]
    if not waits:
        return dict(chunks=0)
    return dict(chunks=len(waits), at_limit=len(trace) == trace.maxlen,
                median_ms=round(median(waits), 2), max_ms=round(max(waits), 2))


def impaired_link(desk, destination, proxy, log, firefox, result, record, *, expect_automatic=False,
                  expect_bandwidth=False, interact=False, dpr=1, resize_bits_per_second=None,
                  restore=False, display_session=None, recording_overview=False):
    page = desk.page
    if not firefox:
        page.context.grant_permissions(['microphone'], origin=desk.base)
    button = page.locator('#microphone')
    trace = proxy.shared_trace
    if trace is not None:
        trace.mark('before_click')
    button.click()
    expect(button).to_have_attribute('aria-pressed', 'true')
    if trace is not None:
        trace.mark('pressed')
    if expect_automatic or expect_bandwidth:
        bandwidth = page.locator('#bandwidth-saving')
        expect(bandwidth).to_be_checked()
        expect(bandwidth).to_have_attribute('data-mode', 'automatic')
        handshake = int(bandwidth.get_attribute('data-handshake-ms'))
        if expect_bandwidth:
            assert handshake < 120
            assert 0 < int(bandwidth.get_attribute('data-startup-bits-per-second')) < 3_000_000
        else:
            assert handshake >= 120
        assert 7 in page.evaluate('desktopWire.encodings[0]')
        wait_for_frame_encoding(desk.run/'remote-exporter-1.log', 'tight')
        if expect_bandwidth:
            record('the slow startup downloads select lossless Tight despite a fast RFB handshake')
        else:
            record('the delayed RFB handshake selects lossless Tight before the first framebuffer request')
    pcm_peak = record_level(destination, log, True)
    check_direct_capture(desk)
    channel = proxy.latest()
    assert channel['channel'] == '/microphone'
    original_lease = desk.leases[-1]
    original_requests = page.evaluate('micRequests')
    if recording_overview:
        assert desk.control.state()['state'].get('overview') is None
        page.locator('canvas').focus()
    if proxy.shared_clock is not None:
        channel.update(downlink_trace=deque(maxlen=512), uplink_queue_trace=deque(maxlen=512))
    before = channel['sent_up']
    previous = page.evaluate('micMeasure()')
    begin = time.monotonic()
    if trace is not None:
        trace.mark('wire_start')
    if recording_overview:
        page.keyboard.press('Meta+F9')
    def sampled():
        state = page.evaluate('({desktop: document.body.dataset.state, captured: micMeasure().captured})')
        assert state['desktop'] == 'connected', 'desktop stopped while sampling microphone frames'
        return state['captured'] >= previous['captured'] + 60
    wait(sampled,
         'isolated browser produces sixty audio frames', 10)
    duration = time.monotonic() - begin
    wire_bytes = channel['sent_up'] - before
    if trace is not None:
        trace.mark('wire_end')
    measured = page.evaluate('micMeasure()')
    if proxy.shared_clock is not None:
        with proxy.lock:
            up = channel.pop('uplink_queue_trace').copy()
            down = channel.pop('downlink_trace').copy()
        result['microphone_queue'] = dict(up=queue_delay(up), down=queue_delay(down))
    frame_bytes = MICROPHONE_FORMAT['frame_samples'] * 2
    # Client WebSocket frames add eight bytes of length and mask to PCM.
    frames_per_second = wire_bytes / (frame_bytes + 8) / duration
    rounds = page.evaluate('micAckRounds')
    captured = measured['captured']-previous['captured']
    sent = measured['sent']-previous['sent']
    window = page.request.get(desk.base+'/session').json()['microphone'].get('window_frames', 1)
    result['impaired_link'] = dict(one_way_delay_ms=round(proxy.delay*1000),
                                   bits_per_second=proxy.bits_per_second,
                                   shared=proxy.shared_clock is not None,
                                   span_s=round(duration, 3), wire_bytes=wire_bytes,
                                   frame_rate=round(frames_per_second, 2), tone_peak=pcm_peak,
                                   captured=captured, browser_sent=sent, window=window,
                                   peak_in_flight=measured['peak'],
                                   audio_clock=round(measured['time']-previous['time'], 3),
                                   median_ack_ms=round(median(rounds), 2), max_ack_ms=round(max(rounds), 2))
    print(result['impaired_link'], flush=True)
    if recording_overview:
        overview = desk.control.state()['state'].get('overview')
        desktop_bytes = measured['desktopBytes'] - previous['desktopBytes']
        result['recording_overview'] = dict(active=overview is not None, bytes=desktop_bytes,
                                            wire_total_payload=measured['wirePayload'] - previous['wirePayload'],
                                            health_payload=measured['healthPayload'] - previous['healthPayload'])
        print(result['recording_overview'], flush=True)
        assert overview is not None and desktop_bytes > 0, 'expected a real overview and overlapping desktop traffic'
        assert desk.owner()['browser_lease'] == original_lease and desk.leases[-1] == original_lease
        assert page.evaluate('micRequests') == original_requests
        page.keyboard.press('Escape')
        wait(lambda: desk.control.state()['state'].get('overview') is None, 'dismiss overview while recording')
        record('the original microphone session survives opening and closing the overview on a busy desktop')
    assert sent >= .95 * captured and wire_bytes >= .9 * captured * (frame_bytes + 8), 'microphone drops too many captured frames'
    assert measured['peak'] <= window, 'microphone send window exceeded its limit'
    expect(button).to_have_attribute('aria-pressed', 'true')
    record('remote PulseAudio receives the known tone and the shaped link delivers at least 90% of captured frames')
    if interact:
        check_desktop_input(desk, 'Luma shaped link', dpr)
        record('keyboard input reaches Notes and the shaped desktop displays the updated pixels')

    if restore:
        recovery = result['recovery'] = {}
        restore_shared_link(desk, proxy, channel, display_session, frame_bytes, window, recovery)
        check_direct_capture(desk)
        assert desk.leases[-1] == original_lease and desk.owner()['browser_lease'] == original_lease
        assert page.evaluate('micRequests') == original_requests
        recovery['tone_peak'] = record_level(destination, log, True)
        check_desktop_input(desk, 'Luma restored link', dpr)
        record('the original microphone, lease and editor survive link restoration and four HD resizes')

    channel['blocked'] = {'up'}
    page.wait_for_timeout(270)
    acknowledgements = page.evaluate('micAckRounds.length')
    channel['blocked'] = set()
    wait(lambda: page.evaluate('micAckRounds.length') > acknowledgements, 'media ACK after the brief upstream pause')
    expect(button).to_have_attribute('aria-pressed', 'true')
    record_level(destination, log, True)
    assert proxy.latest() is channel and page.evaluate('micRequests') == original_requests
    assert desk.leases[-1] == original_lease and desk.owner()['browser_lease'] == original_lease
    check_direct_capture(desk)
    record('a brief microphone-only upstream pause recovers on the same capture and lease')

    channel['blocked'] = {'up'}
    expect(button).to_have_attribute('aria-pressed', 'false', timeout=5500)
    wait(lambda: page.evaluate('micStreams.every(s => s.getTracks().every(t => t.readyState === "ended"))'),
         'browser microphone stops after upstream loss')
    expect(page.locator('body')).to_have_attribute('data-state', 'connected')
    assert record_level(destination, log, False) == 0
    assert desk.leases[-1] == original_lease and desk.owner()['phase'] == 'active'
    check_direct_connections(desk, 1)
    record('a microphone-only upstream stall releases the real capture while the desktop remains connected')
    if expect_bandwidth:
        wait(lambda: page.evaluate('performance.now()') >= 18000, 'startup assets are older than the original connection')
        old = desk.leases[-1]
        desk.reconnect()
        assert desk.leases[-1] != old
        expect(page.locator('#bandwidth-saving')).to_be_checked()
        assert 7 in page.evaluate('desktopWire.encodings.at(-1)')
        expect(button).to_have_attribute('aria-pressed', 'false')
        assert 'Luma shaped link' in (desk.run/'input.txt').read_text()
        check_desktop_input(desk, 'Reconnected input', dpr)
        record('a later reconnect selects Tight again and displays new input in the original Notes window')
        if interact and firefox and dpr == 2:
            if resize_bits_per_second is not None:
                proxy.set_shared_rate(resize_bits_per_second)
                result['physical_resize_link_bits_per_second'] = resize_bits_per_second
            check_firefox_resize(desk, result, record, dpr)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    product = parser.add_mutually_exclusive_group()
    product.add_argument('--session-root', type=Path, default=ROOT, help='launch the checkout with the pinned runtime')
    product.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                         help='launch and verify an installed sealed bundle')
    parser.add_argument('--direct-desktop', action='store_true',
                        help='verify Headless HD at 2x on a sealed release, optionally over a shaped link')
    parser.add_argument('--duplex-retirement', action='store_true',
                        help='keep playback and microphone active across lock and disconnect on the unshaped path')
    parser.add_argument('--duplex-repeat-playback', action='store_const', const=6, default=0,
                        help='also stop and restart playback six times after reconnect, before microphone consent')
    parser.add_argument('--duplex-playback-wire', action='store_true',
                        help='diagnose muted playback restarts through an unshaped loopback relay')
    parser.add_argument('--duplex-live-reference', action='store_true',
                        help='keep the test playback audible during microphone restart, with the same silence checks')
    parser.add_argument('--profile', choices=['debug', 'release'], default='debug')
    parser.add_argument('--firefox-executable', type=Path)
    visibility = parser.add_mutually_exclusive_group()
    visibility.add_argument('--native-tab-visibility', action='store_true',
                            help='also check tab switching with a Firefox fixture that exposes native visibility')
    visibility.add_argument('--system-firefox-executable', type=Path,
                            help='also check tab switching in the system Firefox using WebDriver BiDi')
    parser.add_argument('--one-way-delay-ms', type=int, default=0)
    parser.add_argument('--bits-per-second', type=int)
    parser.add_argument('--shape-desktop', action='store_true', help='apply the same impairment to desktop traffic')
    parser.add_argument('--shared-link', action='store_true', help='share the configured bit rate across all connections')
    parser.add_argument('--trace-microphone-queue', action='store_true',
                        help='include shared relay timings, frame samples and local gateway timings')
    parser.add_argument('--recording-overview', action='store_true',
                        help='open the window overview while sampling the microphone on a shared link')
    parser.add_argument('--restore-shared-link', action='store_true',
                        help='upgrade a shared HD link to 50 Mbps / 80 ms RTT during capture and trace four resizes')
    parser.add_argument('--bandwidth-saving', action='store_true', help='select lossless compression before connecting')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--expect-automatic', action='store_true', help='require Tight on a delayed RFB handshake')
    mode.add_argument('--expect-bandwidth', action='store_true', help='require Tight on slow startup downloads')
    parser.add_argument('--degrade-desktop', action='store_true', help='apply the profile after the direct desktop connects')
    parser.add_argument('--dpr', type=float, choices=(1,1.25,1.5,2), help='default 1 for X11 and 2 for HD')
    parser.add_argument('--resize-bits-per-second', type=int, help='change the shared bit rate immediately before the Firefox 2x resize')
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error('assertions are required')
    if args.dpr is None:
        args.dpr = 2 if args.direct_desktop else 1
    if args.duplex_repeat_playback and not args.duplex_retirement:
        parser.error('--duplex-repeat-playback requires --duplex-retirement')
    if args.duplex_playback_wire and not args.duplex_retirement:
        parser.error('--duplex-playback-wire requires --duplex-retirement')
    if args.duplex_live_reference and not args.duplex_retirement:
        parser.error('--duplex-live-reference requires --duplex-retirement')
    if args.duplex_retirement and (args.one_way_delay_ms or args.bits_per_second is not None):
        parser.error('--duplex-retirement requires the unshaped lock and reconnect scenario')
    if args.direct_desktop:
        if not args.installed_bundle:
            parser.error('--direct-desktop requires --installed-bundle STORE NAME')
        if args.dpr != 2:
            parser.error('--direct-desktop requires --dpr 2')
        if (args.bandwidth_saving or args.degrade_desktop or args.expect_automatic or args.expect_bandwidth
                or args.resize_bits_per_second is not None):
            parser.error('manual encoding, automatic Tight selection tests and fixed-size resize require X11')
        if args.system_firefox_executable:
            parser.error('the separate system Firefox tab test requires X11')
        if args.shape_desktop and not (args.one_way_delay_ms or args.bits_per_second):
            parser.error('--shape-desktop requires an impairment')
        if args.native_tab_visibility and (args.one_way_delay_ms or args.bits_per_second):
            parser.error('tab switching requires the unshaped scenario')
        if args.firefox_executable:
            args.firefox_executable = args.firefox_executable.resolve(strict=True)
    if args.native_tab_visibility and not args.firefox_executable:
        parser.error('--native-tab-visibility requires --firefox-executable')
    if args.system_firefox_executable:
        args.system_firefox_executable = args.system_firefox_executable.resolve(strict=True)
    if args.one_way_delay_ms < 0 or (args.bits_per_second is not None and args.bits_per_second <= 0):
        parser.error('link delay must be nonnegative and the bit rate must be positive')
    if args.shared_link and (not args.shape_desktop or args.bits_per_second is None):
        parser.error('--shared-link requires --shape-desktop and --bits-per-second')
    if args.trace_microphone_queue and not args.shared_link:
        parser.error('--trace-microphone-queue requires --shared-link')
    if args.recording_overview and not args.shared_link:
        parser.error('--recording-overview requires --shared-link')
    if args.shared_link and args.degrade_desktop:
        parser.error('--shared-link starts with the impairment, while --degrade-desktop starts unshaped')
    if args.restore_shared_link and not (args.direct_desktop and args.shared_link and
                                         args.bits_per_second == 2_000_000 and args.one_way_delay_ms == 75):
        parser.error('--restore-shared-link starts on a shared HD link at 2 Mbps / 150 ms RTT')
    if args.resize_bits_per_second is not None and (
        args.resize_bits_per_second <= 0 or not (args.shared_link and args.expect_bandwidth
                                                and args.firefox_executable and args.dpr == 2)
    ):
        parser.error('--resize-bits-per-second must be positive and requires a shared link, slow startup and Firefox at 2x')
    return args


def session_flags(args, profile, locker, session_root):
    flags = ['--profile', profile, '--with-remote-audio', '--with-remote-microphone',
             '--session-locker', str(locker)]
    if args.direct_desktop:
        flags.append('--direct-desktop')
    elif supports_remote_fixed_size(session_root):
        flags.append('--remote-fixed-size')
    return flags


def driver_hashes():
    # These inputs come from the verification checkout, not the selected bundle.
    drivers = ('verify-remote-microphone.py', 'verify-remote-audio.py', 'verify-remote-release-bundle.py',
               'verify-headless.py', 'remote_measurement.py', 'measurement_window.py', 'browser_fixture.py',
               'remote_audio.py', 'verify-session-profile.py', 'verify-session-lock.py', 'validation_remote.py',
               'microphone_recovery.py', 'network_fault.py', 'validation_duplex.py', 'validation.py',
               'control_client.py', 'control_frames.py', 'releasectl.py', 'verify-release-bundle.py')
    hashes = {name: AUDIO['digest'](ROOT/'scripts'/name) for name in drivers}
    hashes['tests/clients/session-lock.c'] = AUDIO['digest'](AUDIO['LOCK']['CLIENT'])
    return hashes


def main():
    args = parse_args()
    session_root = args.session_root.resolve(strict=True)
    launcher = None
    check_release = None
    profile = args.profile
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store).resolve(strict=True))
        session_root, manifest = releases.validate(bundle_name)
        profile = manifest['profile']
        check_release = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))['check_release']
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
    base = verification_root(ROOT) if args.direct_desktop else ROOT/'.local'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='remote-microphone-', dir=base))
    print(root, flush=True)
    paths = ['scripts/run-session.py', 'scripts/remote_audio.py', 'remote/gateway.py', 'remote/connection-health.js',
             'remote/transport.py', 'remote/index.html',
             'remote/style.css', 'remote/viewer.js', 'remote/microphone.js', 'remote/microphone-processor.js']
    if args.duplex_retirement:
        paths += ['remote/audio.js', 'remote/input_owner.py']
    result = dict(passed=False, checks=[], source_sha256={
        name: hashlib.sha256((session_root/name).read_bytes()).hexdigest() for name in paths})
    if args.duplex_retirement:
        result.update(duplex_retirement=True, duplex_live_reference=args.duplex_live_reference)
        if args.duplex_repeat_playback:
            result['duplex_repeat_playback'] = args.duplex_repeat_playback
    if check_release:
        result['installed_bundle'] = dict(name=bundle_name, commit=manifest['commit'],
                                          payload_sha256=manifest['payload']['sha256'], sealed_after_run=False)
    direct = None
    if args.direct_desktop:
        selection = releases.state()
        direct = result['direct_desktop'] = {}
    if args.direct_desktop or args.duplex_retirement:
        result['driver_sha256'] = driver_hashes()

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    home, browser_home, run, commands = [root/name for name in ('home', 'browser-home', 'session', 'commands')]
    for directory in (home, browser_home, commands):
        directory.mkdir(mode=0o700)
    fixture, _ = AUDIO['LOCK']['build_fixture'](root)
    locker = root/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(fixture), str(commands)])+'\n')
    locker.chmod(0o700)
    flags = session_flags(args, profile, locker, session_root)
    trace = (dict(LUMA_TRACE_DELIVERY='segments')
             if args.restore_shared_link or args.trace_microphone_queue else None)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    seal = check_installation_on_exit(result, releases, (session_root, manifest)) if check_release else nullcontext()
    try:
        with seal, sync_playwright() as playwright, AUDIO['LAUNCH'](
            run, home, None, remote=not args.direct_desktop, extra_args=flags, extra_env=trace,
            session_root=session_root, launcher=launcher
        ) as (proc, session), ControlClient(session['runtime']) as control, browser_input(root) as source, ExitStack() as cleanup:
            if check_release:
                runtime = runpy.run_path(str(session_root/'scripts/remote_audio.py'))['AudioRuntime']
                destination = runtime(session['runtime'])
                result['release_runtime'] = check_release(session, session_root, manifest)
                assert destination.daemon.is_relative_to(session_root)
                AUDIO['verified_daemon'](destination)
                record('the sealed release provides the running desktop, exporter and microphone audio server')
            else:
                destination = AudioRuntime(session['runtime'])
            assert source.socket != destination.socket
            info = AUDIO['audio_call'](destination, 'info')
            assert info['default_sink_name'] == SINK and info['default_source_name'] == MICROPHONE_SOURCE
            firefox = args.firefox_executable
            proxy = None
            link = None
            playback_wire = None
            if args.duplex_playback_wire:
                playback_wire = PlaybackWire()
                relay = FaultProxy(urlsplit(session['remote']['url']).port, watch_stream='/audio',
                                   observe_stream=playback_wire.attach)
                cleanup.callback(relay.close)
                link = relay.url((run/'remote-url').read_text().strip())
                result['duplex_playback_wire'] = 'unshaped loopback relay'
            elif args.one_way_delay_ms or args.bits_per_second:
                port = urlsplit(session['remote']['url']).port
                proxy = FaultProxy(port, delay=args.one_way_delay_ms/1000, bits_per_second=args.bits_per_second,
                                   path=None if args.shape_desktop else '/microphone', shared_rate=args.shared_link,
                                   trace_shared=args.trace_microphone_queue)
                cleanup.callback(proxy.close)
                link = proxy.url((run/'remote-url').read_text().strip())
                result['relay_sha256'] = hashlib.sha256((ROOT/'scripts/network_fault.py').read_bytes()).hexdigest()
                result['desktop_shaped'] = args.shape_desktop
            size = (1024, 768) if args.direct_desktop else (1440, 1040)
            # Playwright's extra Chromium context keeps background tabs visible.
            # Use the original headed tab and override only its display metrics.
            browser = BrowserFixture(run, playwright, size=size, firefox=bool(firefox), firefox_executable=firefox,
                firefox_prefs={'media.navigator.permission.disabled': True} if firefox else None,
                device_scale_factor=args.dpr if firefox else 1,
                environment=dict(source.client_environment(), HOME=str(browser_home), PULSE_SOURCE=MICROPHONE_SOURCE))
            desk = None
            try:
                cdp = None
                if not firefox and args.dpr != 1:
                    cdp = browser.page.context.new_cdp_session(browser.page)
                    cdp.send('Emulation.setDeviceMetricsOverride',
                             dict(width=size[0], height=size[1], deviceScaleFactor=args.dpr, mobile=False))
                if args.direct_desktop:
                    assert proc.pid == session['session_pid']
                    assert browser.env['PULSE_SOURCE'] == MICROPHONE_SOURCE
                    AUDIO['verify_direct_desktop'](direct, run, session, control, session_root, manifest,
                                                   browser, firefox, source)
                digest = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
                assert digest == session['compositor_build']['sha256']
                result.update(browser=browser.browser.version, running_core_sha256=digest,
                              verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
                browser.page.add_init_script('''(() => {
                    const Socket = window.WebSocket;
                    window.WebSocket = new Proxy(Socket, {
                        construct(target, args) {
                            const socket = Reflect.construct(target, args);
                            if (new URL(args[0], location.href).pathname === '/microphone') {
                                window.micClose = null;
                                socket.addEventListener('close', event => {
                                    window.micClose = {code: event.code, reason: event.reason, clean: event.wasClean};
                                });
                            }
                            return socket;
                        }
                    });
                    const devices = navigator.mediaDevices;
                    if (!devices) return;
                    window.micRequests = 0;
                    window.micStreams = [];
                    const request = devices.getUserMedia.bind(devices);
                    devices.getUserMedia = async (...args) => {
                        window.micRequests++;
                        if (RAW_MEASUREMENT) {
                            // Keep the real private PulseAudio input. Disable voice
                            // DSP in the measurement so it does not suppress the tone.
                            args[0] = {audio:{echoCancellation:false, noiseSuppression:false, autoGainControl:false}};
                        }
                        const stream = await request(...args);
                        window.micStreams.push(stream);
                        return stream;
                    };
                })()'''.replace('RAW_MEASUREMENT', 'true' if proxy else 'false'))
                if proxy:
                    browser.page.add_init_script('''(() => {
                        window.micAckRounds = [];
                        const timing = window.micTiming = RESTORE_TIMING ? [] : null;
                        const mark = kind => {
                            if (timing && timing.length < 2048) timing.push([kind, performance.now()]);
                        };
                        const desktopWire = window.desktopWire = {bytes: 0, frames: 0, lastAt: null, encodings: [],
                                                                   wirePayload: 0, healthPayload: 0};
                        let captured = 0, written = 0, peak = 0, context;
                        window.micMeasure = () => ({captured, sent: written, peak, time: context?.currentTime ?? 0,
                                                    desktopBytes: desktopWire.bytes, wirePayload: desktopWire.wirePayload,
                                                    healthPayload: desktopWire.healthPayload});
                        window.AudioWorkletNode = new Proxy(window.AudioWorkletNode, {
                            construct(target, args) {
                                const node = new target(...args);
                                if (args[1] === 'luma-microphone') {
                                    context = args[0];
                                    node.port.addEventListener('message', () => { captured++; mark('capture'); });
                                }
                                return node;
                            }
                        });
                        const BrowserSocket = window.WebSocket;
                        window.WebSocket = new Proxy(BrowserSocket, {
                            construct(target, [url, ...options]) {
                                const socket = new target(url, ...options);
                                const path = new URL(url).pathname;
                                if (path === '/websocket') {
                                    const send = socket.send.bind(socket);
                                    socket.send = data => {
                                        if (ArrayBuffer.isView(data) && data.byteLength >= 4 && data[0] === 2 &&
                                            desktopWire.encodings.length < 12) {
                                            const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
                                            const count = view.getUint16(2);
                                            if (data.byteLength === 4 + count*4) {
                                                desktopWire.encodings.push(Array.from({length: count},
                                                    (_, index) => view.getInt32(4+index*4)));
                                            }
                                        }
                                        send(data);
                                    };
                                    const params = new URL(url).searchParams;
                                    const compact = Object.entries(ECHO_FLAGS).every(([key, value]) =>
                                        params.getAll(key).length === 1 && params.get(key) === value);
                                    socket.addEventListener('message', event => {
                                        if (!event.isTrusted) return;  // Exclude image-cache redispatch.
                                        const data = event.data;
                                        if (typeof data === 'string') {
                                            const size = new TextEncoder().encode(data).byteLength;
                                            desktopWire.wirePayload += size;
                                            if (data.startsWith('h:') || data.startsWith('luma-health:'))
                                                desktopWire.healthPayload += size;
                                            return;
                                        }
                                        const size = data.byteLength ?? data.size;
                                        desktopWire.wirePayload += size;
                                        if (compact) {
                                            // The image-cache listener selects arraybuffer before any messages.
                                            if (!(data instanceof ArrayBuffer)) throw Error('Expected image-cache bytes');
                                            if (new Uint8Array(data)[0] === 0x42) {
                                                if (size !== 17) throw Error('Invalid compact health reply');
                                                desktopWire.healthPayload += size;
                                                return;
                                            }
                                        }
                                        desktopWire.bytes += size;
                                        desktopWire.frames++;
                                        desktopWire.lastAt = performance.now();
                                    });
                                }
                                if (path !== '/microphone') return socket;
                                const sent = [];
                                socket.addEventListener('message', () => {
                                    const since = sent.shift();
                                    if (since !== undefined) {
                                        micAckRounds.push(performance.now() - since);
                                        mark('ack');
                                    }
                                });
                                const send = socket.send.bind(socket);
                                socket.send = frame => {
                                    written++;
                                    mark('send');
                                    sent.push(performance.now());
                                    peak = Math.max(peak, sent.length);
                                    send(frame);
                                };
                                return socket;
                            }
                        });
                    })()'''.replace('RESTORE_TIMING', 'true' if args.restore_shared_link else 'false')
                           .replace('ECHO_FLAGS', json.dumps(ECHO_FLAGS)))
                if args.bandwidth_saving:
                    viewer = urlsplit(link or (run/'remote-url').read_text().strip())
                    assert viewer.scheme in ('http', 'https') and viewer.username is None
                    origin = f'{viewer.scheme}://{viewer.netloc}'
                    browser.page.add_init_script('''(() => {
                        if (window !== window.top || location.origin !== VIEWER_ORIGIN) return;
                        const key = 'luma.viewer.encoding';
                        const options = JSON.parse(sessionStorage.getItem(key)) || {};
                        sessionStorage.setItem(key, JSON.stringify({...options, bandwidthSaving: true}));
                    })()'''.replace('VIEWER_ORIGIN', json.dumps(origin)))
                try:
                    ready_timeout_ms = AUDIO['SHARED_LINK_READY_TIMEOUT_MS'] if args.shared_link else 15000
                    desk = AUDIO['Viewer'](browser.page, run, session, control, link=link,
                                           ready_timeout_ms=ready_timeout_ms, direct=direct, speaker=source)
                    if args.bandwidth_saving:
                        bandwidth = browser.page.locator('#bandwidth-saving')
                        expect(bandwidth).to_have_attribute('data-mode', 'manual')
                        expect(bandwidth).to_be_checked()
                except Exception:
                    result['startup_failure'] = browser.page.evaluate('''() => ({
                        state: document.body.dataset.state,
                        status: document.querySelector('#status').textContent,
                        reason: document.body.dataset.healthReason,
                        failure: JSON.parse(document.body.dataset.healthDetails ?? 'null'),
                        wire: window.desktopWire ?? null,
                    })''')
                    result['startup_failure']['outputs'] = control.state()['state']['outputs']
                    if proxy:
                        result['startup_failure']['relay'] = [
                            {key: state[key] for key in ('sent_down','queued_down','peak_queued_down')}
                            for state in proxy.connections if state.get('channel') == '/websocket'
                        ]
                    raise
                result['dpr'] = browser.page.evaluate('devicePixelRatio')
                assert result['dpr'] == args.dpr
                browser.focus()
                with (root/'recording.log').open('wb') as log:
                    if proxy:
                        try:
                            if args.degrade_desktop:
                                degraded_desktop(desk, proxy, record)
                            else:
                                # Restoration already traces the resize in a separate report.
                                frames = args.trace_microphone_queue and not args.restore_shared_link
                                with trace_frames(desk.control, result) if frames else nullcontext():
                                    impaired_link(desk, destination, proxy, log, firefox, result, record,
                                                  expect_automatic=args.expect_automatic,
                                                  expect_bandwidth=args.expect_bandwidth,
                                                  interact=args.shape_desktop, dpr=args.dpr,
                                                  resize_bits_per_second=args.resize_bits_per_second,
                                                  restore=args.restore_shared_link, display_session=cdp,
                                                  recording_overview=args.recording_overview)
                        finally:
                            if args.trace_microphone_queue:
                                result['shared_queue'] = proxy.queue_snapshot()
                            result['desktop'] = desk.status_snapshot()
                            result['desktop'].update(browser.page.evaluate('''() => ({
                                wire: window.desktopWire,
                                clock: performance.now(),
                                healthDetails: JSON.parse(document.body.dataset.healthDetails ?? 'null'),
                                bandwidthSaving: document.querySelector('#bandwidth-saving').checked,
                                encodingMode: document.querySelector('#bandwidth-saving').dataset.mode,
                                handshakeMs: document.querySelector('#bandwidth-saving').dataset.handshakeMs,
                                startupBitsPerSecond: document.querySelector('#bandwidth-saving').dataset.startupBitsPerSecond,
                            })'''))
                            result['desktop']['relay'] = [
                                {key: state[key] for key in ('sent_down','queued_down','peak_queued_down')}
                                for state in proxy.connections if state.get('channel') == '/websocket'
                            ]
                            result['microphone'] = dict(
                                status=browser.page.locator('#microphone-status').text_content(),
                                pressed=browser.page.locator('#microphone').get_attribute('aria-pressed'),
                                close=browser.page.evaluate('window.micClose ?? null'))
                            if args.restore_shared_link:
                                result['browser_timing'] = browser.page.evaluate('micTiming')
                    else:
                        exercise(root, desk, browser, source, destination, commands, log, record, firefox,
                                 args.native_tab_visibility, display_session=cdp,
                                 duplex=cleanup.enter_context(ExitStack()) if args.duplex_retirement else None,
                                 live_reference=args.duplex_live_reference, playback_wire=playback_wire,
                                 repeat_playback=args.duplex_repeat_playback, diagnostics=result)
                        if args.system_firefox_executable:
                            browser.browser.close()
                            exercise_system_firefox(root, browser, args.system_firefox_executable,
                                                   link or (run/'remote-url').read_text().strip(),
                                                   destination, control, log, record)
            finally:
                if desk is not None:
                    result['browser_connection_events'] = list(desk.connection_events)
                browser.close()
                if args.duplex_retirement:
                    # Failed reference runs need the same generated-input provenance.
                    result['signal_sha256'] = {name: AUDIO['digest'](root/name)
                                               for name in ('microphone.raw', 'desktop-output.raw')
                                               if (root/name).is_file()}
        if args.direct_desktop:
            assert proc.returncode == 0 and not (run/'remote-url').exists()
            assert releases.state() == selection
        if args.direct_desktop or args.duplex_retirement:
            assert result['driver_sha256'] == driver_hashes()
        if args.duplex_retirement:
            assert len(result['signal_sha256']) == 2
            assert result['source_sha256'] == {name: AUDIO['digest'](session_root/name) for name in paths}
        if proxy and args.shape_desktop:
            last = json.loads((run/'remote-transport.json').read_text())
            result['transport'] = {key: last[key] for key in ('pong_count', 'max_pong_rtt_ms',
                'browser_probe_count', 'browser_receipt_count', 'peak_unconfirmed_bytes', 'peak_output_bytes')}
            assert result['transport']['browser_receipt_count'] > 0
            peak = result['transport']['peak_unconfirmed_bytes']
            if args.restore_shared_link:
                check_trace(run, result['recovery'], peak)
            else:
                assert 0 < peak <= 256 * 1024
        assert [path_identity(path) for path in refs] == before
        if args.restore_shared_link:
            assert result['recovery']['resizing']['meets_delivery'], 'too many frames lost while resizing'
        result['passed'] = True
    except Exception as error:
        if args.direct_desktop or args.duplex_retirement:
            # Browser exceptions can contain an authenticated URL.
            result['error'] = dict(kind=type(error).__name__, frames=[
                f'{Path(frame.filename).name}:{frame.lineno}' for frame in traceback.extract_tb(error.__traceback__)
            ])
            raise SystemExit(1) from None
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
