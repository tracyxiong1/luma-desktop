#!/usr/bin/env python3
"""Exercise remote audio through actual PulseAudio capture and Chromium playback."""
from array import array
from contextlib import contextmanager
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
import tempfile
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from remote_audio import AUDIO_FORMAT, AudioRuntime, FRAME_BYTES, SINK
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
LAUNCH = LOCK['HELPERS']['launch']
FREQUENCIES = (440, 730)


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


@contextmanager
def owned_process(*args, **kwargs):
    process = subprocess.Popen(*args, **kwargs)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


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
        return wait(capture, 'audio emitted by the real Chromium PulseAudio sink', 6)


class Viewer:
    def __init__(self, page, run, session, control):
        self.page = page
        self.control = control
        self.run = run
        self.base = session['remote']['url'].rstrip('/')
        self.leases = []
        self.errors = []
        self.button = page.locator('#audio')
        self.status = page.locator('#audio-status')
        page.on('websocket', self.socket_opened)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto((run/'remote-url').read_text().strip())
        self.ready()

    def socket_opened(self, socket):
        lease = parse_qs(urlsplit(socket.url).query).get('lease')
        if lease:
            self.leases.append(lease[0])

    def owner(self):
        return self.control.request('remote_input_status')['remote_input']

    def ready(self):
        self.page.wait_for_selector('body[data-state=connected] canvas', timeout=15000)
        assert self.leases
        wait(lambda: self.owner()['phase'] == 'active' and
             self.owner()['browser_lease'] == self.leases[-1], 'active browser lease')

    def post(self, *, client=None, origin=None, lease=None):
        response = (client or self.page.request).post(self.base+'/audio',
            data={'lease':lease or self.leases[-1]}, headers={'Origin':origin or self.base},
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

    def reconnect(self):
        self.page.locator('#disconnect').click()
        wait(lambda: self.owner()['phase'] == 'fenced', 'old browser fenced')
        self.page.locator('#reconnect').click()
        self.ready()


def default_session(root, playwright, record):
    home, run = root/'home', root/'session'
    home.mkdir(parents=True)
    with LAUNCH(run, home, None, remote=True) as (_, session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright)
        try:
            desk = Viewer(browser.page, run, session, control)
            expect(desk.button).to_be_disabled()
            assert desk.capability() is None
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
        powers = wait_for_stereo(browser_audio, lambda p: p[0][0]>1500 and p[1][1]>1500
                                 and p[0][1]<p[0][0]/8 and p[1][0]<p[1][1]/8)
        return dict(browser_monitor_stereo_amplitudes=powers)

    def silent():
        return wait_for_stereo(browser_audio, lambda p: max(v for channel in p for v in channel)<40)

    desk.start()
    stream = wait(lambda: remote_capture(source), 'actual PulseAudio monitor source output')
    assert desk.post() == (409, {'error':'audio_busy'})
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


def enabled_session(root, playwright, record):
    home, run, commands = root/'home', root/'session', root/'commands'
    home.mkdir(parents=True)
    commands.mkdir()
    locker, _ = LOCK['build_fixture'](root)
    launcher = root/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(locker),str(commands)])+'\n')
    launcher.chmod(0o700)
    tone = root/'tone.raw'
    generate_tone(tone)
    flags = ['--with-remote-audio', '--session-locker', str(launcher)]
    with LAUNCH(run, home, None, remote=True, extra_args=flags) as (_, session):
        source = AudioRuntime(session['runtime'])
        source_info = audio_call(source, 'info')
        assert source_info['default_sink_name'] == SINK and source.socket.is_socket()
        sinks = audio_call(source, 'list', 'sinks')
        assert [entry['name'] for entry in sinks] == [SINK]
        assert [entry['name'] for entry in audio_call(source, 'list', 'sources')] == [SINK+'.monitor']

        daemon = int(subprocess.check_output(['/usr/bin/fuser',str(source.socket)],
                                           stderr=subprocess.DEVNULL, timeout=3).split()[0])
        assert Path('/proc',str(daemon),'exe').resolve() == source.daemon.resolve()
        with tempfile.TemporaryDirectory(prefix='luma-browser-audio-') as runtime:
            browser_audio = AudioRuntime(runtime)
            assert source.socket != browser_audio.socket
            with (root/'browser-audio.log').open('wb') as log, \
                    ControlClient(session['runtime']) as control:
                sink_daemon = browser_audio.start(lambda args, name, env:
                    subprocess.Popen(args, env=env, stdout=log, stderr=log))
                try:
                    wait(browser_audio.socket.is_socket, 'Chromium private PulseAudio server')
                    browser = BrowserFixture(run, playwright, environment=browser_audio.client_environment())
                    try:
                        desk = Viewer(browser.page, run, session, control)
                        browser.focus()
                        with tone.open('rb') as signal_source, owned_process(
                            [str(source.recorder.with_name('pacat')), '--playback', '--raw',
                             '--channels=2', '--format=s16le', '--rate=48000'],
                            env=source.child_environment(**source.client_environment()),
                            stdin=signal_source, stdout=subprocess.DEVNULL, stderr=log,
                        ):
                            exercise(desk, source, browser_audio, commands, daemon, playwright, record)
                    finally:
                        browser.close()
                finally:
                    sink_daemon.terminate()
                    sink_daemon.wait(timeout=5)
        digest = hashlib.sha256(Path('/proc',str(session['compositor_pid']),'exe').read_bytes()).hexdigest()
        assert digest == session['compositor_build']['sha256']
        return digest


def main():
    base = Path(tempfile.mkdtemp(prefix='remote-audio-', dir=ROOT/'.local'))
    print(base, flush=True)
    result = {'checks':[], 'passed':False}

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    try:
        with sync_playwright() as playwright:
            default_session(base/'default', playwright, record)
            result['running_core_sha256'] = enabled_session(base/'enabled', playwright, record)
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
