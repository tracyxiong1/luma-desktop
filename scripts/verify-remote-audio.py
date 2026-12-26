#!/usr/bin/env python3
"""Exercise remote audio through actual PulseAudio capture and browser playback."""
import argparse
from array import array
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from measurement_window import browser_window_pid
from network_fault import FaultProxy
from orca_runtime import ORCA_RUNTIME
from releasectl import Releases, version_name
from remote_audio import AUDIO_FORMAT, VOICE_AUDIO_FORMAT, AudioRuntime, FRAME_BYTES, SINK
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from validation import owned_process, path_identity, wait
from validation_orca import OrcaSpeech, capture_speech
from validation_remote import wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
LAUNCH = LOCK['HELPERS']['launch']
FREQUENCIES = (440, 730)
SHARED_LINK_READY_TIMEOUT_MS = 45000
LAUNCHER_TRACE_LIMIT = 128


def audio_call(audio, *args):
    return json.loads(subprocess.check_output(
        ['/usr/bin/pactl', '--format=json', *args], env=dict(os.environ, **audio.client_environment()),
        timeout=3,
    ))


def command(audio, *args):
    subprocess.run(['/usr/bin/pactl', *args], env=dict(os.environ, **audio.client_environment()),
                   timeout=3, check=True, capture_output=True)


def remote_capture(audio):
    return next((entry for entry in audio_call(audio, 'list', 'source-outputs')
                 if entry['properties'].get('application.name') == 'Luma Remote Audio'), None)


def generate_tone(path):
    rate = AUDIO_FORMAT['rate']
    tone = array('h')
    for index in range(rate):
        tone.extend(round(13000 * math.sin(2 * math.pi * hz * index / rate)) for hz in FREQUENCIES)
    with path.open('wb') as stream:
        for _ in range(60):
            tone.tofile(stream)


def tone_powers(raw):
    samples = array('h')
    samples.frombytes(raw)
    rate = AUDIO_FORMAT['rate']
    measured = []
    for channel in range(2):
        values = samples[channel::2]
        energies = []
        for hz in FREQUENCIES:
            phase = math.tau * hz / rate
            coefficient = 2 * math.cos(phase)
            previous = older = 0.
            for value in values:
                older, previous = previous, value + coefficient * previous - older
            power = max(0., previous**2 + older**2 - coefficient*previous*older)
            energies.append(round(math.sqrt(power)*2 / len(values)))
        measured.append(energies)
    return measured


def wait_for_stereo(browser_audio, check):
    with browser_audio.capture() as fd:
        def capture():
            data = bytearray()
            while len(data) < FRAME_BYTES * 5:
                if not select.select([fd], [], [], .5)[0]:
                    return None
                block = os.read(fd, FRAME_BYTES * 5 - len(data))
                assert block, 'browser sound monitor remains live'
                data.extend(block)
            power = tone_powers(data)
            return power if check(power) else None
        return wait(capture, 'audio emitted by the browser PulseAudio sink', 6)


def stereo_present(power):
    left, right = power
    return left[0] > 1500 and right[1] > 1500 and left[1] < left[0]/8 and right[0] < right[1]/8


def verified_daemon(source):
    daemon = int(subprocess.check_output(['/usr/bin/fuser', str(source.socket)],
                                        stderr=subprocess.DEVNULL, timeout=3).split()[0])
    assert Path('/proc', str(daemon), 'exe').resolve() == source.daemon.resolve()
    return daemon


@contextmanager
def playing_tone(source, tone, log):
    with tone.open('rb') as signal_source, owned_process(
        [str(source.recorder.with_name('pacat')), '--playback', '--raw',
         '--channels=2', '--format=s16le', '--rate=48000'],
        env=source.child_environment(**source.client_environment()),
        stdin=signal_source, stdout=subprocess.DEVNULL, stderr=log,
    ):
        yield


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_environment(pid, **expected):
    environment = Path('/proc', str(pid), 'environ').read_bytes().split(b'\0')
    for name, value in expected.items():
        assert value and os.fsencode(f'{name}={value}') in environment, name


def browser_stream(speaker, browser_pid):
    """Bind playback on the private sink to the browser or its audio process."""
    index, = (sink['index'] for sink in audio_call(speaker, 'list', 'sinks') if sink['name'] == SINK)
    stream, = (stream for stream in audio_call(speaker, 'list', 'sink-inputs') if stream['sink'] == index)
    return browser_audio_pid(stream, browser_pid)


def browser_audio_pid(stream, browser_pid):
    """Bind a PulseAudio recording or playback stream to the browser process tree."""
    pid = int(stream['properties']['application.process.id'])
    owner = pid
    for _ in range(8):
        if owner <= 1:
            break
        if owner == browser_pid:
            return pid
        # Parent PID follows the state field. comm may contain spaces and ')'.
        stat = Path('/proc', str(owner), 'stat').read_text()
        owner = int(stat.rsplit(') ', 1)[1].split()[1])
    raise AssertionError('Private audio stream belongs to a different process')


def verify_direct_desktop(report, run, session, control, product, manifest, browser, firefox, speaker):
    headless = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))
    report['render_backend'] = headless['check_backend'](run, session, control)
    report['capture'] = check_capture(session, 'headless', product, manifest)
    link = (run/'remote-url').read_text().strip()
    assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
    kind = 'firefox' if firefox else 'chromium'
    assert browser.browser.browser_type.name == kind
    pid = browser_window_pid(browser)
    expected = dict(DISPLAY=f':{browser.display_lease.number}', **speaker.client_environment())
    assert all(browser.env.get(key) == value for key, value in expected.items())
    executable = Path('/proc', str(pid), 'exe').resolve(strict=True)
    if firefox:
        verify_environment(pid, **expected)
        assert executable in (firefox, firefox.with_name('firefox-bin'))
        assert digest(executable) == digest(firefox)
    else:
        # Chromium can clear /proc/PID/environ. Verify the actual visible
        # window and the PulseAudio stream from this process tree instead.
        assert pid == browser.children[-1].pid and executable.name == 'chromium'
    report['browser'] = dict(kind=kind, pid=pid, version=browser.browser.version, executable=str(executable),
                             sha256=digest(executable), audio_pid=verified_daemon(speaker))
    report['connections'] = []


def verify_observer(orca, browser):
    session = orca.session
    assert session['xwayland_display'] != browser.env['DISPLAY']
    assert Path('/proc', str(session['xwayland_pid']), 'exe').resolve(strict=True).name == 'Xwayland'
    verify_environment(orca.reader.pid, DISPLAY=session['xwayland_display'],
                       XAUTHORITY=session['xwayland_authority'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                       **orca.pulse)
    argv = Path('/proc', str(orca.reader.pid), 'cmdline').read_bytes().split(b'\0')
    assert os.fsencode(orca.runtime.bin/'orca') in argv
    dispatcher = Path('/proc', str(orca.dispatcher.pid), 'exe').resolve(strict=True)
    assert dispatcher == (orca.runtime.bin/'speech-dispatcher').resolve(strict=True)
    return dict(role='external AT-SPI observer', display='session XWayland', integrated_orca=False,
                reader_pid=orca.reader.pid, speech_dispatcher_sha256=digest(dispatcher))


def direct_connection(desk):
    owner = desk.owner()
    verified = desk.measurement.hd_connection(desk.session, desk.control, owner, desk.leases[-1], scale=2)
    return dict(verified, terminal_count=owner['terminal_count'], expected_terminal=owner['expected_terminal'])


def launcher_frame(trace, frame):
    """Timestamp delivery to the Playwright callback. Never retain key identifiers."""
    if 'end_us' in trace or not isinstance(frame, bytes):
        return
    now = time.monotonic_ns() // 1000
    offset, edges = 0, []
    while offset < len(frame):
        if frame[offset] == 4 and frame[offset+2:offset+4] == b'\0\0':
            size, down = 8, frame[offset+1]
        elif frame[offset:offset+3] == b'\xff\0\0' and offset + 12 <= len(frame):
            size, down = 12, frame[offset+3]
        else:
            return
        if down > 1 or offset + size > len(frame):
            return
        if len(trace['frames']) + len(edges) >= LAUNCHER_TRACE_LIMIT:
            trace['frames_truncated'] = True
            break
        edges.append(dict(monotonic_us=now, down=bool(down), extended=size == 12))
        offset += size
    trace['frames'].extend(edges)


def collect_launcher_seat(run, direct):
    """Keep seat RPCs overlapping the launch, including pointer and keyboard batches."""
    trace = direct and direct.get('launcher_timing')
    if not trace or trace['seat_status'] == 'captured':
        return
    try:
        delivery = json.loads((run/'remote-delivery.json').read_bytes())
        if not isinstance(delivery['seat'], list) or type(delivery['truncated']) is not bool:
            raise ValueError('Invalid delivery trace')
        batches = []
        for start, end, count in delivery['seat']:
            if (any(type(value) is not int for value in (start, end, count))
                    or not 0 <= start <= end or not 1 <= count <= 64):
                raise ValueError('Invalid seat timing')
            if start <= trace['end_us'] and end >= trace['start_us']:
                batches.append(dict(start_us=start, end_us=end, count=count))
                if len(batches) > LAUNCHER_TRACE_LIMIT:
                    break
        trace.update(seat=batches[:LAUNCHER_TRACE_LIMIT], seat_status='captured' if batches else 'no_overlap',
                     seat_truncated=len(batches) > LAUNCHER_TRACE_LIMIT or delivery['truncated'])
    except FileNotFoundError:
        trace['seat_status'] = 'missing'
    except Exception:
        # A diagnostic failure must not mask the original launcher or playback failure.
        trace['seat_status'] = 'invalid'


class Viewer:
    def __init__(self, page, run, session, control, *, link=None, ready_timeout_ms=15000, direct=None, speaker=None):
        self.page = page
        self.control = control
        self.run = run
        self.ready_timeout_ms = ready_timeout_ms
        self.base = (link.partition('#')[0] if link else session['remote']['url']).rstrip('/')
        self.direct = direct
        if direct is not None:
            self.speaker = speaker
            self.session = session
            self.base = urlsplit(self.base)._replace(query='').geturl().rstrip('/')
            self.measurement = ViewerMeasurement(page)
            self.exporter_log = run/'remote-exporter-1.log'
            self.log_offset = self.exporter_log.stat().st_size
        self.leases = []
        self.launcher_socket = None
        self.errors = []
        self.connection_events = deque(maxlen=32)
        self.button = page.locator('#audio')
        self.status = page.locator('#audio-status')
        self.voice = page.locator('#audio-voice')
        page.on('websocket', self.socket_opened)
        page.on('console', self.console_message)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto(link or (run/'remote-url').read_text().strip())
        self.ready()

    def socket_opened(self, socket):
        url = urlsplit(socket.url)
        if url.path != '/websocket':
            return
        lease = parse_qs(url.query).get('lease')
        if lease:
            self.leases.append(lease[0])
            connection = len(self.leases)
            if connection == 1 and self.direct is not None and os.getenv('LUMA_TRACE_DELIVERY') == 'segments':
                self.launcher_socket = socket
            self.connection_event('socket_created', connection=connection)
            socket.on('close', lambda _: self.connection_event('socket_closed', connection=connection))
            socket.on('socketerror', lambda _: self.connection_event('socket_error', connection=connection))

    def console_message(self, message):
        path = urlsplit(message.location.get('url', '')).path
        if message.type in ('warning', 'error') and path.startswith('/novnc/'):
            self.connection_event('novnc_console', level=message.type,
                                  text=message.text[:256] if self.direct is None else None)

    def connection_event(self, event, **fields):
        self.connection_events.append(dict(monotonic_ns=time.monotonic_ns(), event=event, **fields))

    def owner(self):
        return self.control.request('remote_input_status')['remote_input']

    def status_snapshot(self):
        return self.page.evaluate('''() => ({
            state: document.body.dataset.state,
            health_reason: document.body.dataset.healthReason ?? null,
            health_details: JSON.parse(document.body.dataset.healthDetails ?? 'null'),
            audio_pressed: document.querySelector('#audio').getAttribute('aria-pressed'),
            audio_status: document.querySelector('#audio-status').textContent,
            input_disabled: document.querySelector('#desktop').inert
        })''')

    def ready(self):
        started = time.monotonic()
        try:
            self.page.wait_for_selector('body[data-state=connected] canvas', timeout=self.ready_timeout_ms)
        except BrowserError as error:
            with suppress(BrowserError):
                error.add_note(f'Browser state at the connection deadline: {self.status_snapshot()}')
            raise
        assert self.leases
        wait(lambda: self.owner()['phase'] == 'active' and
             self.owner()['browser_lease'] == self.leases[-1], 'active browser lease')
        if self.direct is not None:
            connections = self.direct['connections']
            assert len(self.leases) == len(connections) + 1
            current = direct_connection(self)
            if connections:
                assert current['owner_generation'] == connections[-1]['owner_generation']
                assert current['lease_generation'] == connections[-1]['lease_generation'] + 1
                assert current['terminal_count'] == connections[-1]['expected_terminal']
            wait_for_frame_encoding(self.exporter_log, 'tight', self.log_offset)
            self.direct['encoding'] = 'tight'
            connections.append(current)
        self.connection_event('desktop_ready', connection=len(self.leases),
                              wait_milliseconds=round((time.monotonic() - started) * 1000))

    def post(self, *, client=None, origin=None, lease=None, profile=None, playback=None, replace=False):
        data = {'lease': lease or self.leases[-1]}
        if profile is not None:
            data['profile'] = profile
        if playback is not None:
            data['playback'] = playback
        if replace:
            data['replace'] = True
        response = (client or self.page.request).post(self.base+'/audio',
            data=data, headers={'Origin':origin or self.base},
            timeout=3500)
        return response.status, response.json()

    def capability(self):
        return self.page.request.get(self.base+'/session').json()['audio']

    def start(self):
        self.button.click()
        expect(self.status).to_contain_text('正在播放', timeout=6000)
        expect(self.button).to_have_attribute('aria-pressed', 'true')

    def stopped(self):
        expect(self.button).to_have_attribute('aria-pressed', 'false', timeout=6000)
        assert not self.errors, self.errors

    def open_settings(self, app):
        if self.launcher_socket is None:
            return open_settings(app)
        trace = self.direct['launcher_timing'] = dict(frames=[], frames_truncated=False, completed=False,
                                                      observer_attached=False, seat_status='pending')
        observe = partial(launcher_frame, trace)
        with suppress(Exception):
            self.launcher_socket.on('framesent', observe)
            trace['observer_attached'] = True
        trace['start_us'] = time.monotonic_ns() // 1000
        try:
            settings = open_settings(app)
            trace['completed'] = True
            return settings
        finally:
            trace['end_us'] = time.monotonic_ns() // 1000
            with suppress(Exception):
                self.launcher_socket.remove_listener('framesent', observe)

    def reconnect(self):
        self.connection_event('requested_disconnect', connection=len(self.leases))
        self.page.locator('#disconnect').click()
        wait(lambda: self.owner()['phase'] == 'fenced', 'old browser fenced')
        if self.direct is not None:
            # Each disconnect replaces the previous file. Publication can race the fence.
            collect_launcher_seat(self.run, self.direct)
            assert len(self.measurement.handshakes) == 1
            self.measurement.handshakes.clear()
            self.log_offset = self.exporter_log.stat().st_size
        try:
            self.page.locator('#reconnect').click()
            self.ready()
        finally:
            collect_launcher_seat(self.run, self.direct)

    def check_direct(self):
        assert direct_connection(self) == self.direct['connections'][-1] and not self.errors
        assert len(self.leases) == len(set(self.leases)) == len(self.direct['connections'])
        assert all(row.get('stream_pid') for row in self.direct['playback'])
        assert {row['connection'] for row in self.direct['playback']} == set(range(1, len(self.leases)+1))
        self.measurement.close()

    def check_playback(self):
        if self.direct is not None:
            pid = browser_stream(self.speaker, self.direct['browser']['pid'])
            self.direct.setdefault('playback', []).append(dict(connection=len(self.leases), stream_pid=pid))


def default_session(root, playwright, record, *, session_root=ROOT, profile='debug'):
    home, run = root/'home', root/'session'
    home.mkdir(parents=True)
    with LAUNCH(run, home, None, remote=True, extra_args=['--profile', profile],
                session_root=session_root) as (_, session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright)
        try:
            desk = Viewer(browser.page, run, session, control)
            expect(desk.button).to_be_disabled()
            expect(desk.voice).to_be_hidden()
            assert desk.capability() is None
            assert desk.page.request.get(desk.base+'/session').json()['microphone'] is None
            expect(desk.page.locator('#microphone')).to_be_hidden()
            assert desk.post() == (403, {'error':'audio_disabled'})
            assert not AudioRuntime(session['runtime']).socket.exists()
            record('default remote sessions launch no audio server and visibly disable playback')
        finally:
            browser.close()


def exercise(desk, source, browser_audio, commands, daemon, playwright, record):
    page, control = desk.page, desk.control
    assert desk.capability() == AUDIO_FORMAT
    assert desk.post(origin='http://localhost:1') == (403, {'error':'origin'})
    anonymous = playwright.request.new_context()
    try:
        assert desk.post(client=anonymous) == (403, {'error':'authentication'})
    finally:
        anonymous.dispose()
    identity = {k:desk.owner()[k] for k in ('source_epoch','owner_generation','lease_generation','browser_lease')}
    rejected = control.request('remote_audio', **identity)
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'remote_owner_mismatch'
    assert not remote_capture(source)
    record('audio requires the authenticated same-origin active browser lease and a separate playback gesture')

    def audible():
        powers = wait_for_stereo(browser_audio, stereo_present)
        return dict(browser_monitor_stereo_amplitudes=powers)

    def silent():
        return wait_for_stereo(browser_audio, lambda p: max(v for channel in p for v in channel)<40)

    desk.start()
    stream = wait(lambda: remote_capture(source), 'actual PulseAudio monitor source output')
    assert desk.post() == (409, {'error':'audio_busy'})
    if desk.page.request.get(desk.base+'/session').json().get('audio_handoff'):
        assert desk.post(profile='voice', replace=True) == (400, {'error':'audio_handoff'})
        assert desk.post(profile='voice', playback='00000000-0000-0000-0000-000000000000',
                         replace=True) == (409, {'error':'audio_handoff'})
        assert remote_capture(source)['index'] == stream['index']
        record('a missing or unrelated handoff token leaves the active recorder intact')
    record('the remote application and Chromium use distinct audio servers and stereo channel content survives',
           **audible())
    assert Path('/proc',str(stream['properties']['application.process.id']), 'exe').exists()

    command(source, 'set-sink-mute', SINK, '1')
    silent()
    command(source, 'set-sink-mute', SINK, '0')
    audible()
    record('the session sink mute controls what Chromium actually plays')

    desk.button.click()
    desk.stopped()
    wait(lambda: not remote_capture(source), 'stop retires the actual monitor capture')
    silent()
    desk.start()
    audible()
    record('stop closes the capture and playback, and a new gesture resumes both')

    page.locator('canvas').focus()
    page.keyboard.press('Meta+l')
    wait(lambda: (commands/'locked').exists(), 'the real session locks')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locker focused')
    desk.stopped()
    wait(lambda: not remote_capture(source), 'lock retires actual monitor capture')
    assert desk.post() == (409, {'error':'audio_locked'})
    silent()
    page.locator('canvas').focus()
    page.keyboard.press('a')
    page.keyboard.press('Enter')
    wait(lambda: (commands/'unlocked').exists(), 'the real session unlocks')
    assert not remote_capture(source)
    desk.start()
    audible()
    record('lock stops audio and rejects new capture, unlock requires another browser gesture')

    former = desk.leases[-1]
    desk.reconnect()
    assert desk.leases[-1] != former
    desk.stopped()
    wait(lambda: not remote_capture(source), 'old capture is reaped across reconnect')
    assert desk.post(lease=former) == (409, {'error':'stale_connection'})
    desk.start()
    audible()
    record('disconnect retires playback, and a fresh lease rejects the previous audio request')

    os.kill(daemon, signal.SIGSTOP)
    try:
        desk.stopped()
        assert page.locator('body').get_attribute('data-state') == 'connected'
        expect(desk.button).to_have_text('重试声音')
        silent()
    finally:
        os.kill(daemon, signal.SIGCONT)
    wait(lambda: not remote_capture(source), 'failed monitor source output is released')
    desk.start()
    audible()
    record('a stalled audio source times out without disconnecting the desktop and can be retried')

    page.screenshot(path=str(commands.parent/'audio-toolbar.png'))
    gateway = json.loads((desk.run/'remote.json').read_text())
    command_line = Path('/proc', str(gateway['pid']), 'cmdline').read_bytes().split(b'\0')
    assert b'remote/gateway.py' in command_line and str(desk.run).encode() in command_line
    os.kill(gateway['pid'], signal.SIGKILL)
    desk.stopped()
    wait(lambda: not remote_capture(source), 'dead gateway no longer owns an audio capture')

    def replacement():
        try:
            current = json.loads((desk.run/'remote.json').read_text())
            return current if current['pid'] != gateway['pid'] else None
        except FileNotFoundError:
            return None
    restarted = wait(replacement, 'replacement gateway publishes a new link')
    assert restarted['source_epoch'] == gateway['source_epoch']
    same_session = {'remote': restarted}
    new_desk = Viewer(page, desk.run, same_session, control)
    assert new_desk.leases[-1] != former
    assert not remote_capture(source)
    new_desk.start()
    audible()
    new_desk.button.click()
    new_desk.stopped()
    wait(lambda: not remote_capture(source), 'replacement capture can be stopped')
    record('gateway death reaps capture and the same private audio server works through a new authenticated link')


@contextmanager
def audio_browser(root, run, playwright, firefox=None, *, direct=False):
    home = root/'browser-home'
    home.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix='luma-browser-audio-') as runtime:
        output = AudioRuntime(runtime)
        with (root/'browser-audio.log').open('wb') as log:
            server = output.start(lambda args, name, env: subprocess.Popen(args, env=env, stdout=log, stderr=log))
            try:
                wait(output.socket.is_socket, 'browser private PulseAudio server')
                viewport = dict(size=(1024, 768), device_scale_factor=2) if direct else {}
                browser = BrowserFixture(run, playwright, environment=dict(output.client_environment(), HOME=str(home)),
                                         firefox=firefox is not None, firefox_executable=firefox, **viewport)
                try:
                    yield browser, output, log
                finally:
                    browser.close()
            finally:
                server.terminate()
                server.wait(timeout=5)


def enabled_session(root, playwright, record, *, session_root=ROOT, profile='debug'):
    home, run, commands = root/'home', root/'session', root/'commands'
    home.mkdir(parents=True)
    commands.mkdir()
    locker, _ = LOCK['build_fixture'](root)
    launcher = root/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(locker),str(commands)])+'\n')
    launcher.chmod(0o700)
    tone = root/'tone.raw'
    generate_tone(tone)
    flags = ['--profile', profile, '--with-remote-audio', '--session-locker', str(launcher)]
    with LAUNCH(run, home, None, remote=True, extra_args=flags, session_root=session_root) as (_, session):
        runtime = runpy.run_path(str(session_root/'scripts/remote_audio.py'))
        source = runtime['AudioRuntime'](session['runtime'])
        source_info = audio_call(source, 'info')
        assert source_info['default_sink_name'] == SINK and source.socket.is_socket()
        sinks = audio_call(source, 'list', 'sinks')
        assert [entry['name'] for entry in sinks] == [SINK]
        assert [entry['name'] for entry in audio_call(source, 'list', 'sources')] == [SINK+'.monitor']

        daemon = verified_daemon(source)
        with ControlClient(session['runtime']) as control, audio_browser(root, run, playwright) as (
            browser, browser_audio, log
        ):
            assert source.socket != browser_audio.socket
            desk = Viewer(browser.page, run, session, control)
            browser.focus()
            with playing_tone(source, tone, log):
                exercise(desk, source, browser_audio, commands, daemon, playwright, record)
        digest = hashlib.sha256(Path('/proc',str(session['compositor_pid']),'exe').read_bytes()).hexdigest()
        assert digest == session['compositor_build']['sha256']
        return digest


@contextmanager
def bundle_launch(support, store, name, run, home, manifest, direct):
    if not direct:
        with support['launch'](store, run, home, run.parent/'profile', bundle=name, remote=True, with_audio=True) as session:
            yield session
        return

    _, validated, launch = LOCK['HELPERS']['installed_launch'](store, name)
    assert validated == manifest
    with launch(run, home, None, demo=False, extra_args=['--direct-desktop', '--with-remote-audio']) as (proc, session):
        assert proc.pid == session['session_pid']
        yield session
    assert proc.returncode == 0 and not (run/'remote-url').exists()


def record_installation(report, name, manifest):
    report['installed_bundle'] = dict(name=name, commit=manifest['commit'], payload=manifest['payload'],
                                      profile=manifest['profile'], sealed_after_run=False)


def bundle_session(root, playwright, store, name, record, report, *, direct=None, firefox=None):
    release = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))
    support = release['BUNDLE']
    selection = support['cli'](store, 'status')
    releases = Releases(store)
    bundle, manifest = releases.validate(name)
    record_installation(report, name, manifest)
    home, run, tone = root/'home', root/'session', root/'tone.raw'
    home.mkdir(mode=0o700)
    generate_tone(tone)
    with bundle_launch(support, store, name, run, home, manifest, direct is not None) as session:
        release['check_release'](session, bundle, manifest)
        bundled_audio = runpy.run_path(str(bundle/'scripts/remote_audio.py'))
        source = bundled_audio['AudioRuntime'](session['runtime'])
        assert source.daemon.is_relative_to(bundle) and source.socket.is_socket()
        assert audio_call(source, 'info')['default_sink_name'] == SINK
        verified_daemon(source)
        record('the sealed release loads its own Qt, exporter and PulseAudio daemon')

        with ControlClient(session['runtime']) as control, \
                audio_browser(root, run, playwright, firefox, direct=direct is not None) as (browser, browser_audio, log):
            assert source.socket != browser_audio.socket
            if direct is not None:
                verify_direct_desktop(direct, run, session, control, bundle, manifest, browser, firefox, browser_audio)
            desk = Viewer(browser.page, run, session, control, direct=direct, speaker=browser_audio)
            assert desk.capability() == AUDIO_FORMAT
            browser.focus()
            with playing_tone(source, tone, log):
                desk.start()
                stream = wait(lambda: remote_capture(source), 'real audio capture from the release')
                recorder = Path('/proc', stream['properties']['application.process.id'], 'exe')
                assert recorder.resolve() == source.recorder.resolve()
                levels = wait_for_stereo(browser_audio, stereo_present)
                desk.check_playback()
                kind = 'Firefox' if firefox else 'Chromium'
                record(f'authenticated {kind} receives both real channels from the sealed release',
                       browser_monitor_stereo_amplitudes=levels)
                desk.button.click()
                desk.stopped()
                wait(lambda: not remote_capture(source) and not recorder.exists(), 'the bundled recorder exits')
                record('stopping playback releases the bundled recorder')
                if direct is not None:
                    desk.check_direct()

    assert support['cli'](store, 'status') == selection
    assert releases.validate(name) == (bundle, manifest)
    report['installed_bundle']['sealed_after_run'] = True
    return dict(bundle=manifest, running_core_sha256=session['compositor_build']['sha256'])


def pcm_since(path, offset):
    with path.open('rb') as stream:
        stream.seek(offset - offset % 4)
        raw = stream.read()
    samples = array('h')
    samples.frombytes(raw[:len(raw) - len(raw) % 4])
    return samples[::2]


def speech_correlation(reference, browser):
    # Average eight consecutive 48 kHz samples to compare at 6 kHz.
    def downsample(samples):
        return [sum(samples[i:i + 8]) / 8 for i in range(0, len(samples) - 7, 8)]

    spoken, played = downsample(reference), downsample(browser)
    active = [i for i, value in enumerate(spoken) if abs(value) > 120]
    assert active, 'session output contains speech'
    spoken = spoken[active[0]:active[-1] + 1]
    assert len(spoken) >= 1800, 'reference phrase is at least 300 ms'
    width = 144
    length = len(spoken) // 3
    powers = [0]
    for sample in played:
        powers.append(powers[-1] + sample * sample)

    placements = len(played) - width + 1
    matches = [()] * placements
    for part in range(3):
        starts = range(part * length, (part + 1) * length - width, width)
        reference_start = max(starts, key=lambda i: sum(v * v for v in spoken[i:i + width]))
        segment = spoken[reference_start:reference_start + width]
        power = sum(v * v for v in segment)
        previous, matches = matches, [()] * placements
        prefix = ()
        for i in range(part * width, placements):
            if part:
                # Keep the best ordered prefix ending before this window. A later
                # repeated sound can otherwise claim an earlier speech segment.
                candidate = previous[i - width]
                if min(candidate, default=-1) > min(prefix, default=-1):
                    prefix = candidate
                if not prefix:
                    continue
            received = powers[i + width] - powers[i]
            if received < power / 64:
                continue
            cross = sum(a * b for a, b in zip(segment, played[i:i + width]))
            score = cross / math.sqrt(power * received)
            matches[i] = (*prefix, score)

    best = max(matches, key=lambda scores: min(scores, default=-1), default=())
    return [round(score, 3) for score in best] or [0.0] * 3


def freeze_exporter(desk, source, descriptor, record):
    pid = descriptor['pid']
    stat_path = Path('/proc', str(pid), 'stat')
    stock_capture = '-viewonly' in descriptor['argv']
    paused_phase = 'fenced' if stock_capture else 'draining'

    def stat():
        return stat_path.read_text().rsplit(') ', 1)[1].split()

    lease = desk.leases[-1]
    with os.fdopen(os.pidfd_open(pid), 'rb') as process:
        assert stat()[19] == str(descriptor['start_ticks'])
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        started = time.monotonic()
        try:
            wait(lambda: stat()[0] == 'T', 'the private RFB exporter is paused')
            assert desk.page.request.get(desk.base+'/session').ok
            expect(desk.page.locator('body')).to_have_attribute('data-state', 'lost', timeout=5000)
            status = desk.status_snapshot()
            assert status['health_reason'] == 'graphics_timeout' and status['input_disabled'], status
            assert status['audio_pressed'] == 'false', status
            desk.stopped()
            wait(lambda: not remote_capture(source), 'graphics loss releases the audio monitor')
            owner = wait(lambda: (state if (state := desk.owner())['phase'] == paused_phase else None),
                         f'the old lease reaches {paused_phase} while capture is paused')
            if stock_capture:
                assert owner['terminal_count'] == owner['expected_terminal'], owner
            assert desk.post(lease=lease) == (409, {'error': 'stale_connection'})
            record('graphics loss stops actual audio capture and retires the old lease',
                   milliseconds=round((time.monotonic() - started) * 1000), browser=status,
                   input_phase_while_capture_paused=paused_phase)
        finally:
            signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)

    wait(lambda: desk.owner()['phase'] == 'fenced', 'the resumed exporter retires the old lease')
    desk.page.locator('#reconnect').click()
    desk.ready()
    assert desk.leases[-1] != lease
    desk.stopped()


def browser_speech(desk, source, orca, browser_pcm, action, phrase, *, audible, timeout=8):
    speech_start = orca.checkpoint()
    browser_start = browser_pcm.stat().st_size
    action()
    speech = orca.hear(speech_start, phrase, timeout=timeout)
    reference = pcm_since(orca.pcm, speech_start[1])
    # Allow the final output samples to drain through the playback queue.
    end = browser_pcm.stat().st_size + 15 * FRAME_BYTES
    wait(lambda: browser_pcm.stat().st_size >= end, 'browser monitor drains the utterance')
    samples = pcm_since(browser_pcm, browser_start)
    if audible:
        correlations = []

        def matching_waveform():
            correlations[:] = speech_correlation(reference, pcm_since(browser_pcm, browser_start))
            return min(correlations) >= .8

        try:
            wait(matching_waveform, 'browser waveform matches all three speech segments', 2)
        except AssertionError as error:
            raise AssertionError(f'{error}: {correlations}') from error
        capture = remote_capture(source)
        assert capture
        desk.check_playback()
        return dict(speech=speech, browser_waveform_correlations=correlations,
                    capture_sample_specification=capture['sample_specification'])
    desk.stopped()
    assert not remote_capture(source)
    assert max(map(abs, samples)) <= 4, 'browser stayed silent'
    return dict(speech=speech, browser_peak_pcm=max(map(abs, samples)))


def exercise_speech_playback(desk, source, record, begin, advance, retreat, *, exporter=None):
    before = begin(audible=False)
    record('Orca speaks in the session, and the browser remains silent before the playback gesture', **before)

    desk.start()
    wait(lambda: remote_capture(source), 'browser starts its authenticated capture')
    played = advance(audible=True)
    record('the browser plays the actual Orca waveform from a browser keypress', **played)

    expect(desk.button).to_have_attribute('aria-pressed', 'true')
    desk.button.click(timeout=3000)
    wait(lambda: not remote_capture(source), 'the stop gesture retires the capture')
    stopped = retreat(audible=False)
    record('stopping browser playback keeps Orca speaking on the session side', **stopped)

    desk.start()
    wait(lambda: remote_capture(source), 'the browser can restart playback')
    lease = desk.leases[-1]
    desk.reconnect()
    assert desk.leases[-1] != lease
    wait(lambda: not remote_capture(source), 'reconnect retires the old capture')
    assert desk.post(lease=lease) == (409, {'error':'stale_connection'})
    reconnected = advance(audible=False)
    record('a fresh browser lease stays silent until another gesture',
           **reconnected)

    desk.start()
    wait(lambda: remote_capture(source), 'the new lease starts capture after the gesture')
    resumed = retreat(audible=True)
    record('the new browser lease plays a new Orca utterance', **resumed)

    if exporter:
        freeze_exporter(desk, source, exporter, record)
        silent = advance(audible=False)
        record('after graphics recovery the session speaks while the reconnected browser is silent',
               **silent)
        desk.start()
        wait(lambda: remote_capture(source), 'a new gesture resumes the recovered monitor')
        recovered = retreat(audible=True)
        record('a new gesture restores browser playback after graphics loss', **recovered)


def open_settings(app):
    settings = app.open_app('System Settings', 'org.luma.Settings')
    read = LOCK['HELPERS']['read']

    def settled():
        if read(app.run/'shell-state.json').get('catalog_popup_visible') is not False:
            return False
        window = app.window('org.luma.Settings')
        return (window and window['id'] == settings['id'] and window['active']
                and read(app.run/'display-settings.json').get('ui', {}).get('native_focused'))

    wait(settled, 'Launcher closes and the original Settings window has compositor and Qt focus')
    return settings


def exercise_orca(desk, app, source, orca, browser_pcm, record, settings, *, exporter=None):
    page = desk.page
    canvas = page.locator('canvas')
    canvas.focus()
    checkpoint = orca.checkpoint()
    page.keyboard.press('Control+f')
    orca.hear(checkpoint, 'Find a setting')
    checkpoint = orca.checkpoint()
    page.keyboard.type('translucent')
    # The first full result can start behind pending accessibility events.
    orca.hear(checkpoint, '3 matching settings. Translucent menu bar', timeout=15)

    def speak(key, phrase, *, audible):
        canvas.focus()
        heard = browser_speech(desk, source, orca, browser_pcm, lambda: page.keyboard.press(key),
                               phrase, audible=audible)
        assert app.window('org.luma.Settings')['id'] == settings['id']
        return heard

    second = 'Translucent Dock, Appearance. 2 of 3'
    third = 'Translucent popups, Appearance. 3 of 3'
    exercise_speech_playback(desk, source, record, partial(speak, 'ArrowDown', second),
                             partial(speak, 'ArrowDown', third), partial(speak, 'ArrowUp', second),
                             exporter=exporter)


def exercise_overview(desk, app, source, orca, browser_pcm, record, a11y, notes, settings, *, exporter=None):
    page = desk.page

    def quiet_source():
        # Drain startup and previous speech before taking the next PCM checkpoint.
        end = orca.pcm.stat().st_size
        return end >= 15 * FRAME_BYTES and max(map(abs, pcm_since(orca.pcm, end - 15 * FRAME_BYTES))) <= 4

    def speak(key, window, position, *, audible):
        phrase = f"Window overview. {window['title']}. {position} of 2"
        events = a11y.request('events')
        event_start = events[-1]['sequence'] if events else 0
        app.canvas.focus()
        wait(quiet_source, 'the source monitor is quiet before the overview keypress')
        speech_start = orca.checkpoint()
        heard = browser_speech(desk, source, orca, browser_pcm, lambda: page.keyboard.press(key),
                               phrase, audible=audible)
        assert heard['speech']['text'] == phrase
        if audible:
            utterances = list(orca.utterances_since(speech_start))
            assert utterances == [(phrase, True)], utterances
        state = app.state()
        overview = state['overview']
        assert overview['scope'] == 'workspace' and overview['windows'] == 2
        selection = overview['selection']
        assert (selection['name'], selection['position']) == (window['title'], position)
        assert any(row['active'] and row['id'] == settings['id'] for row in state['windows'])
        label = a11y.node(phrase, 'label')
        assert 'focused' not in label['states']
        announcements = [event for event in a11y.request('events', after=event_start)
                         if event['sender'] == label['service'] and event['path'] == label['path']
                         and event['member'] == 'Announcement']
        assert len(announcements) == 1 and announcements[0]['args'][3] == phrase, announcements
        return dict(**heard, selection=selection, announcement=announcements[0]['args'][3])

    def open_overview(*, audible):
        # The toolbar and connection handoff release remote input. Open a fresh
        # overview after returning to the canvas in each playback state.
        app.canvas.focus()
        if app.state().get('overview') is not None:
            page.keyboard.press('Escape')
            wait(lambda: app.state().get('overview') is None, 'the previous overview is dismissed')
        return speak('Meta+F9', settings, 1, audible=audible)

    exercise_speech_playback(desk, source, record, open_overview, open_overview, open_overview, exporter=exporter)
    record('the reconnected browser plays the second title after Tab changes the selection',
           **speak('Tab', notes, 2, audible=True))
    page.keyboard.press('Escape')
    wait(lambda: app.state().get('overview') is None, 'the browser dismisses the current overview')
    assert app.window('org.luma.Settings')['active']


def exercise_savefiles(desk, app, source, orca, browser_pcm, record, *, exporter=None,
                       verify_chooser=None, shared_relay=None):
    folder = desk.run.parent/'destination'
    folder.mkdir(mode=0o700)
    names = [f'review-{number:02}.txt' for number in range(28)]
    options = desk.run.parent/'savefiles-options.json'
    options.write_text(json.dumps(dict(current_folder=list(os.fsencode(folder) + b'\0'),
                                       files=[list(os.fsencode(name) + b'\0') for name in names])))
    client_state = desk.run.parent/'savefiles-response.json'

    def read(path):
        return json.loads(path.read_text()) if path.is_file() else {}

    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=app.session['dbus_address'])
    with (desk.run.parent/'savefiles-client.log').open('wb') as log, owned_process(
        [sys.executable, str(ROOT/'scripts/portal_probe.py'), '--method', 'SaveFiles',
         '--title', 'Review browser audio', '--options', str(options), '--state', str(client_state)],
        env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as caller:
        handle = wait(lambda: read(client_state).get('handle'), 'standard SaveFiles request handle')
        state_path = desk.run/(handle.rsplit('/', 1)[-1] + '-chooser.json')
        original = wait(lambda: app.window('org.luma.FileChooser'), 'actual SaveFiles window')
        if verify_chooser:
            verify_chooser(original['pid'])

        def frame():
            return read(state_path).get('ui', {})

        def active_row(index):
            view = frame()
            rows = view.get('reviewLabels', [])
            if not view.get('overwriteReady') or len(rows) != len(names):
                return False
            row = rows[index]
            box = row['geometry']
            viewport = view['review']
            return (row['text'] == names[index] and box['focused']
                    and box['y'] >= viewport['y'] - 1
                    and box['y'] + box['height'] <= viewport['y'] + viewport['height'] + 1)

        def painted_review():
            window = app.window('org.luma.FileChooser')
            output = app.state()['outputs'][0]
            box = frame()['review']
            scale = output['scale']
            offset = window['geometry_offset']
            x = round((window['x'] - output['x'] - offset['x'] + box['x']) * scale)
            y = round((window['y'] - output['y'] - offset['y'] + box['y']) * scale)
            size = [round(box[axis] * scale) for axis in ('width', 'height')]
            return app.canvas.evaluate('''(canvas, rectangle) => {
                const pixels = canvas.getContext('2d').getImageData(...rectangle).data;
                let checksum = 0;
                for (let i = 0; i < pixels.length; i += 16) {
                    checksum = Math.imul(checksum, 31) + pixels[i] + 3 * pixels[i + 1] + 7 * pixels[i + 2] | 0;
                }
                return checksum;
            }''', [x, y, *size])

        def delivered_bytes():
            with shared_relay.lock:
                return {
                    '/audio': sum(row.get('stream_sent_down', 0) for row in shared_relay.connections
                                  if row.get('stream_path') == '/audio'),
                    '/websocket': sum(row['sent_down'] for row in shared_relay.connections if row['websocket']),
                }

        def key_speech(key, index, *, audible, timeout=8):
            desk.page.locator('canvas').focus()
            observe_shared = shared_relay is not None and audible
            if observe_shared:
                old_pixels = painted_review()
                old_bytes = delivered_bytes()
            observation = browser_speech(desk, source, orca, browser_pcm, lambda: desk.page.keyboard.press(key),
                                         names[index] + '.', audible=audible, timeout=timeout)
            wait(lambda: active_row(index), 'actual focus matches the spoken file name')
            assert app.window('org.luma.FileChooser')['id'] == original['id']
            if observe_shared:
                wait(lambda: painted_review() != old_pixels, 'the browser canvas repaints the driven review')
                received = {path: count - old_bytes[path] for path, count in delivered_bytes().items()}
                assert all(count > 0 for count in received.values()), received
                observation['shared_downstream_bytes'] = received
            return observation

        button = wait(lambda: button if (button := frame().get('currentFolder', {})).get('enabled') else None,
                      'SaveFiles folder confirmation control')
        # The window and dialog introductions play before the first name.
        before = browser_speech(desk, source, orca, browser_pcm, lambda: app.click(original, button),
                                names[0] + '.', audible=False, timeout=20)
        wait(lambda: active_row(0), 'the original batch review focuses the first proposed name')
        record('the browser opens SaveFiles and stays silent without a playback gesture', **before)

        desk.start()
        wait(lambda: remote_capture(source), 'SaveFiles browser starts authenticated audio capture')
        played = key_speech('ArrowDown', 1, audible=True)
        record('the browser plays the actual speech for the next proposed name', **played)
        last = key_speech('End', len(names) - 1, audible=True)
        desk.page.screenshot(path=str(desk.run.parent/'savefiles-audible.png'))
        record('the browser plays the offscreen final name after End focuses it', **last)

        desk.button.click()
        wait(lambda: not remote_capture(source), 'the stop gesture retires the SaveFiles capture')
        stopped = key_speech('ArrowUp', len(names) - 2, audible=False)
        record('stopping playback leaves SaveFiles focus and session speech working', **stopped)

        desk.start()
        wait(lambda: remote_capture(source), 'the original SaveFiles lease restarts capture')
        lease = desk.leases[-1]
        desk.reconnect()
        assert desk.leases[-1] != lease
        wait(lambda: not remote_capture(source), 'SaveFiles reconnect retires the original capture')
        assert desk.post(lease=lease) == (409, {'error': 'stale_connection'})
        resumed = key_speech('Home', 0, audible=False, timeout=20)
        record('a fresh browser lease keeps the original SaveFiles review silent until another gesture', **resumed)

        desk.start()
        wait(lambda: remote_capture(source), 'the fresh SaveFiles lease starts audio after a gesture')
        audible = key_speech('ArrowDown', 1, audible=True)
        record('the new lease plays the original SaveFiles review after a new gesture', **audible)

        if exporter:
            freeze_exporter(desk, source, exporter, record)
            silent = key_speech('Home', 0, audible=False, timeout=20)
            record('after graphics recovery the same SaveFiles review speaks while the browser remains silent', **silent)
            desk.start()
            wait(lambda: remote_capture(source), 'graphics recovery restores SaveFiles audio after a new gesture')
            recovered = key_speech('End', len(names) - 1, audible=True)
            record('browser playback resumes for SaveFiles after graphics recovery', **recovered)

        desk.page.keyboard.press('Tab')
        focus = wait(lambda: next((name for name in ('overwriteYes', 'overwriteNo')
                                   if frame()[name]['focused']), None),
                     'browser Tab reaches an actual SaveFiles confirmation button')
        if focus == 'overwriteNo':
            desk.page.keyboard.press('Tab')
            wait(lambda: frame()['overwriteYes']['focused'], 'browser Tab reaches Yes')
        desk.page.keyboard.press('Space')
        response = wait(lambda: state if 'response' in (state := read(client_state)) else None,
                        'actual SaveFiles response after browser keyboard activation')
        assert response['handle'] == handle and response['response'] == 0
        assert response['results']['uris'] == [(folder/name).as_uri() for name in names]
        assert caller.wait(timeout=5) == 0 and not any(folder.iterdir())
        wait(lambda: app.window('org.luma.FileChooser') is None, 'the original chooser is retired')
        record('browser keyboard confirmation returns every original SaveFiles location in order without creating files')


def exercise_stereo_override(desk, source, record):
    desk.button.click()
    wait(lambda: not remote_capture(source), 'voice capture stops before switching to stereo')
    desk.voice.uncheck()
    expect(desk.voice).to_have_attribute('data-mode', 'manual')
    desk.reconnect()
    expect(desk.voice).to_have_attribute('data-mode', 'manual')
    expect(desk.voice).not_to_be_checked()
    desk.stopped()
    assert not remote_capture(source)
    desk.start()
    capture = wait(lambda: remote_capture(source), 'a new gesture starts stereo capture')
    assert capture['sample_specification'] == 's16le 2ch 48000Hz', capture
    desk.button.click()
    wait(lambda: not remote_capture(source), 'the stereo override capture stops')
    record('a manual stereo override survives reconnect and waits for a new play gesture',
           sample_specification=capture['sample_specification'])


def orca_session(root, playwright, record, result, args):
    home, run = root/'home', root/'session'
    home.mkdir()
    firefox = args.firefox_executable.resolve() if args.firefox_executable else None
    BrowserDesktop = runpy.run_path(str(ROOT/'scripts/verify-remote-dual-output.py'))['Viewer']
    settings = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    product_root = args.session_root.resolve(strict=True)
    launcher = release = None
    profile = args.profile
    orca_runtime = args.orca_runtime
    if args.bundle_store:
        releases = Releases(args.bundle_store.resolve(strict=True))
        bundle_name = args.bundle or 'after'
        product_root, manifest = releases.validate(bundle_name)
        record_installation(result, bundle_name, manifest)
        profile = manifest['profile']
        release = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
        if args.bundled_orca:
            if 'orca' not in manifest:
                raise ValueError('The sealed bundle has no Debian Orca runtime')
            orca_runtime = product_root/ORCA_RUNTIME
    result['orca'] = dict(source='bundle' if args.bundled_orca else 'external', path=str(orca_runtime),
                         entry_sha256=hashlib.sha256((orca_runtime/'usr/bin/orca').read_bytes()).hexdigest())
    flags = ['--with-remote-audio', '--profile', profile]
    direct = result.get('direct_desktop')
    if args.direct_desktop:
        # Only the external test observer needs the session's XWayland display.
        flags += ['--direct-desktop', '--with-xwayland']
    if args.remote_stock_capture:
        flags.append('--remote-stock-capture')
    if args.savefiles:
        flags.append('--with-portal')
    with settings['launch'](run, home, None, demo=args.overview, remote=not args.direct_desktop, extra_args=flags,
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'},
                            session_root=product_root, launcher=launcher) as (proc, session):
        runtime = runpy.run_path(str(product_root/'scripts/remote_audio.py'))['AudioRuntime']
        source = runtime(session['runtime'])
        if release:
            release['check_release'](session, product_root, manifest)
            assert source.daemon.is_relative_to(product_root)
            verified_daemon(source)
            record('the sealed release launches its bundled Qt, exporter and audio server')
        with ExitStack() as cleanup, ControlClient(session['runtime']) as control, \
                audio_browser(root, run, playwright, firefox, direct=args.direct_desktop) as (browser, speaker, _):
            assert source.socket != speaker.socket
            if args.direct_desktop:
                assert proc.pid == session['session_pid']
                verify_direct_desktop(direct, run, session, control, product_root, manifest, browser, firefox, speaker)
            proxy = link = None
            rate_kbps = args.shared_link_kbps or args.audio_limit_kbps
            if rate_kbps or args.audio_delay_ms:
                proxy = FaultProxy(urlsplit(session['remote']['url']).port, delay=args.audio_delay_ms / 1000,
                                   bits_per_second=rate_kbps * 1000 if rate_kbps else None,
                                   path=None if args.shared_link_kbps else '/audio',
                                   shared_rate=bool(args.shared_link_kbps),
                                   watch_stream='/audio' if args.shared_link_kbps else None)
                cleanup.callback(proxy.close)
                link = proxy.url((run/'remote-url').read_text().strip())
            # A full initial framebuffer shares the explicitly limited link with the page.
            ready_timeout_ms = SHARED_LINK_READY_TIMEOUT_MS if args.shared_link_kbps else 15000
            desk = Viewer(browser.page, run, session, control, link=link, ready_timeout_ms=ready_timeout_ms,
                          direct=direct, speaker=speaker)
            browser.focus()
            if args.direct_desktop:
                assert desk.capability() == AUDIO_FORMAT
            if args.shared_link_kbps:
                bandwidth = desk.page.locator('#bandwidth-saving')
                record('the browser opens the desktop through a shared audio and graphics bottleneck',
                       mode=bandwidth.get_attribute('data-mode'), lossless=bandwidth.is_checked(),
                       handshake_ms=bandwidth.get_attribute('data-handshake-ms'),
                       startup_bits_per_second=bandwidth.get_attribute('data-startup-bits-per-second'))
            if args.voice:
                assert desk.page.request.get(desk.base+'/session').json()['audio_voice'] == VOICE_AUDIO_FORMAT
                assert desk.post(profile='unavailable') == (400, {'error': 'audio_profile'})
                desk.voice.check()
                assert not remote_capture(source)
                record('voice mode is advertised and selected without starting an audio capture')
            if args.expect_audio_profile:
                expect(desk.voice).to_have_attribute('data-mode', 'automatic')
                expect(desk.voice).to_be_checked(checked=args.expect_audio_profile == 'voice')
                assert not remote_capture(source)
                record('the browser selects an audio profile without starting capture',
                       profile=args.expect_audio_profile)
            app = BrowserDesktop(run, session, control, browser.page)
            notes = wait(lambda: app.window('org.luma.Probe'), 'the original Notes window') if args.overview else None
            if args.overview:
                settings_window = desk.open_settings(app)
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                a11y = accessibility(session, run)
                cleanup.callback(a11y.close)
                wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
            orca = OrcaSpeech(orca_runtime, session, run, pulse=source.client_environment(), xwayland=args.direct_desktop)
            orca.directory.mkdir()
            browser_pcm = root/'browser.pcm'
            try:
                with capture_speech(source, orca.pcm), capture_speech(speaker, browser_pcm):
                    try:
                        # Keep the waveform checks focused on announcements and result names.
                        record('Orca starts with the private PulseAudio output',
                               speech=orca.start(key_echo=args.savefiles))
                        if args.direct_desktop:
                            result['orca'].update(verify_observer(orca, browser))
                        exporter = session['remote_exporter'] if args.graphics_fault else None
                        if args.savefiles:
                            def verify_chooser(pid):
                                release['BUNDLE']['verify_qt'](pid, product_root, 'scripts/portal_ui.py')
                                record('the live SaveFiles dialog uses the sealed release Qt runtime')

                            exercise_savefiles(desk, app, source, orca, browser_pcm, record, exporter=exporter,
                                               verify_chooser=verify_chooser if release else None,
                                               shared_relay=proxy if args.shared_link_kbps else None)
                        elif args.overview:
                            wait(lambda: any(value.casefold().rstrip(':') == 'object:announcement'
                                             for value in a11y.request('registered_event_types')),
                                 'Orca registers for standard AT-SPI announcements')
                            exercise_overview(desk, app, source, orca, browser_pcm, record, a11y, notes,
                                              settings_window, exporter=exporter)
                        else:
                            # Complete Orca's greeting before the first application takes focus.
                            settings_window = desk.open_settings(app)
                            if args.direct_desktop:
                                release['BUNDLE']['verify_qt'](settings_window['pid'], product_root, 'settings/main.py')
                            exercise_orca(desk, app, source, orca, browser_pcm, record, settings_window,
                                          exporter=exporter)
                        profile = 'voice' if args.voice else args.expect_audio_profile
                        if profile:
                            sample_specification = ('s16le 1ch 24000Hz' if profile == 'voice' else 's16le 2ch 48000Hz')
                            captures = [check['capture_sample_specification'] for check in result['checks']
                                        if 'capture_sample_specification' in check]
                            assert captures and set(captures) == {sample_specification}, captures
                            expect(desk.voice).to_be_checked(checked=profile == 'voice')
                            expect(desk.voice).to_be_disabled()
                            record('all audible stages used the selected capture format, including after reconnect',
                                   profile=profile, sample_specification=sample_specification)
                    finally:
                        clean = orca.close()
                assert clean, 'Orca and Speech Dispatcher exit after the last speech check'
                if args.expect_audio_profile == 'voice':
                    exercise_stereo_override(desk, source, record)
                if args.direct_desktop:
                    desk.check_direct()
            except Exception:
                with suppress(BrowserError):
                    result['browser_failure'] = desk.status_snapshot()
                raise
            finally:
                result['browser_connection_events'] = list(desk.connection_events)
                if proxy:
                    result['audio_link'] = dict(limit_kbps=rate_kbps, shared=bool(args.shared_link_kbps),
                        one_way_delay_ms=args.audio_delay_ms,
                        connections=[{key: item[key] for key in (
                                         'channel', 'sent_up', 'sent_down', 'peak_queued_down',
                                         'stream_path', 'stream_sent_down') if key in item}
                                     for item in proxy.connections if item['delay'] or item['bits_per_second']])
            browser_version = browser.browser.version
        digest = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
        assert digest == session['compositor_build']['sha256']
    assert proc.returncode == 0
    if args.direct_desktop:
        assert not (run/'remote-url').exists()
    record('the isolated desktop, browser and speech processes clean up')
    if release:
        assert releases.validate(bundle_name) == (product_root, manifest)
        result['installed_bundle']['sealed_after_run'] = True
    return dict(running_core_sha256=digest, browser='Firefox' if firefox else 'Chromium', browser_version=browser_version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    speech = parser.add_mutually_exclusive_group()
    speech.add_argument('--orca-runtime', type=Path, help='compare real speech from an external Orca runtime')
    speech.add_argument('--bundled-orca', action='store_true', help='compare real speech from the sealed Orca runtime')
    store = parser.add_mutually_exclusive_group()
    store.add_argument('--bundle-store', type=Path, help='test the selected sealed release')
    store.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), help='test a sealed release')
    parser.add_argument('--bundle', type=version_name, help='name in --bundle-store (default: after)')
    parser.add_argument('--direct-desktop', action='store_true',
                        help='test Headless HD on a sealed release, with an external XWayland observer for Orca tests')
    parser.add_argument('--firefox-executable', type=Path, help='use the Playwright Firefox fixture for Orca or HD')
    parser.add_argument('--graphics-fault', action='store_true', help='pause the private exporter during Orca playback')
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--savefiles', action='store_true', help='exercise SaveFiles review instead of Settings search')
    scenario.add_argument('--overview', action='store_true', help='exercise window overview with standard Orca announcements')
    audio_profile = parser.add_mutually_exclusive_group()
    audio_profile.add_argument('--voice', action='store_true', help='enable the browser voice bandwidth option')
    audio_profile.add_argument('--expect-audio-profile', choices=['voice', 'stereo'],
                               help='verify the actual capture format chosen automatically by the browser')
    relay = parser.add_mutually_exclusive_group()
    relay.add_argument('--audio-limit-kbps', type=int, help='limit each audio connection in the loopback relay')
    relay.add_argument('--shared-link-kbps', type=int, help='set one shared bit rate per direction for all connections')
    parser.add_argument('--audio-delay-ms', '--link-delay-ms', type=int, default=0,
                        help='one-way propagation delay for the shaped connections')
    parser.add_argument('--session-root', type=Path, default=ROOT, help='launch the checkout with the pinned runtime')
    parser.add_argument('--profile', choices=['debug', 'release'], default='debug')
    parser.add_argument('--remote-stock-capture', action='store_true',
                        help='select the original Debian capture in a workspace Orca test')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.installed_bundle:
        if args.bundle:
            parser.error('--bundle is supplied by --installed-bundle')
        store_path, bundle_name = args.installed_bundle
        try:
            args.bundle = version_name(bundle_name)
        except ValueError as error:
            parser.error(str(error))
        args.bundle_store = Path(store_path)
    if args.bundled_orca and not args.bundle_store:
        parser.error('--bundled-orca requires an installed bundle')
    if args.direct_desktop:
        if args.graphics_fault:
            parser.error('--graphics-fault requires X11 manual reconnect, Headless HD retries automatically')
        if not args.bundle_store:
            parser.error('--direct-desktop requires an installed bundle')
        if args.firefox_executable:
            args.firefox_executable = args.firefox_executable.resolve(strict=True)
    with_orca = args.orca_runtime is not None or args.bundled_orca
    if ((args.firefox_executable and not args.direct_desktop) or args.graphics_fault or args.savefiles
            or args.overview or args.voice
            or args.expect_audio_profile or args.audio_limit_kbps is not None or args.shared_link_kbps is not None
            or args.audio_delay_ms) and not with_orca:
        parser.error('voice, relay and other Orca scenario options require --bundled-orca or --orca-runtime')
    if args.audio_delay_ms < 0 or any(
        rate is not None and rate <= 0 for rate in (args.audio_limit_kbps, args.shared_link_kbps)
    ):
        parser.error('relay delay must be nonnegative and its bandwidth limit must be positive')
    if args.bundle and not args.bundle_store:
        parser.error('--bundle requires --bundle-store')
    if args.remote_stock_capture and (args.bundle_store or not with_orca):
        parser.error('--remote-stock-capture requires a workspace Orca test')
    prefix = 'remote-audio-orca-' if with_orca else 'remote-audio-'
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local'))
    print(base, flush=True)
    # This is the checkout driving the test. A sealed product has a separate
    # commit and payload, including when its browser run fails partway through.
    sources = (Path(__file__).resolve(), *(ROOT/path for path in (
        'scripts/validation.py', 'scripts/control_client.py', 'scripts/control_frames.py',
        'scripts/validation_orca.py', 'scripts/orca_runtime.py', 'scripts/browser_fixture.py', 'scripts/verify-session-profile.py',
        'scripts/verify-remote-dual-output.py', 'scripts/verify-session-lock.py', 'scripts/run-session.py',
        'scripts/remote_audio.py', 'remote/gateway.py', 'remote/transport.py', 'remote/audio.js', 'remote/viewer.js',
        'remote/connection-health.js', 'remote/index.html', 'scripts/network_fault.py',
        'settings/main.py', 'settings/SettingsFinder.qml', 'settings/AccessibleSearchStatus.qml',
    )))
    if args.bundle_store:
        sources += tuple(ROOT/'scripts'/path for path in (
            'releasectl.py', 'verify-release-bundle.py', 'verify-remote-release-bundle.py',
        ))
    if args.direct_desktop:
        sources += tuple(ROOT/'scripts'/path for path in (
            'verify-headless.py', 'remote_measurement.py', 'validation_remote.py', 'measurement_window.py',
        ))
    if args.savefiles:
        sources += tuple(ROOT/path for path in (
            'scripts/portal_probe.py', 'scripts/portal_backend.py', 'scripts/portal_ui.py',
            'files/Chooser.qml', 'files/chooser.py',
        ))
    if args.overview:
        sources += tuple(ROOT/path for path in (
            'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py',
            'shell/OverviewStatus.qml', 'shell/main.py',
        ))
    def driver_sources():
        return {str(path.relative_to(ROOT)): digest(path) for path in sources}

    result = dict(checks=[], passed=False, source_scope='verifier checkout', source_sha256=driver_sources())
    if args.direct_desktop:
        result['direct_desktop'] = {}

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    try:
        with sync_playwright() as playwright:
            if with_orca:
                result.update(orca_session(base, playwright, record, result, args))
            elif args.bundle_store:
                result.update(bundle_session(base, playwright, args.bundle_store.resolve(strict=True),
                                             args.bundle or 'after', record, result, direct=result.get('direct_desktop'),
                                             firefox=args.firefox_executable))
            else:
                default_session(base/'default', playwright, record, session_root=args.session_root,
                                profile=args.profile)
                result['running_core_sha256'] = enabled_session(base/'enabled', playwright, record,
                                                               session_root=args.session_root, profile=args.profile)
        assert [path_identity(path) for path in refs] == before
        result['sources_unchanged'] = driver_sources() == result['source_sha256']
        assert result['sources_unchanged']
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        result['passed'] = True
    except Exception as error:
        if args.direct_desktop:
            # A browser exception can include the authenticated URL.
            result['error'] = dict(kind=type(error).__name__, frames=[
                f'{Path(frame.filename).name}:{frame.lineno}' for frame in traceback.extract_tb(error.__traceback__)
            ])
            raise SystemExit(1) from None
        result['error'] = str(error) or repr(error)
        raise
    finally:
        # On a failure before reconnect, closing the browser retires the first lease.
        collect_launcher_seat(base/'session', result.get('direct_desktop'))
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
