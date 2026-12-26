"""Observe explicit desktop playback and microphone grants on isolated PulseAudio devices."""
from array import array
from contextlib import ExitStack, contextmanager, nullcontext
import math
import os
from pathlib import Path
import tempfile
from urllib.parse import parse_qs, urlsplit

from remote_audio import MICROPHONE_FORMAT, MICROPHONE_FRAME_BYTES, MICROPHONE_SINK, MICROPHONE_SOURCE, SINK
from validation import owned_process, wait


RATE = MICROPHONE_FORMAT['rate']
FREQUENCY = 617
WINDOW = RATE // 10  # 100 ms of complete PCM frames
SILENCE = 20
ZERO_FRAME = bytes(MICROPHONE_FRAME_BYTES)


def microphone_level(samples):
    phase = math.tau * FREQUENCY / RATE
    sine = sum(value * math.sin(phase*i) for i, value in enumerate(samples))
    cosine = sum(value * math.cos(phase*i) for i, value in enumerate(samples))
    return round(2 * math.hypot(sine, cosine) / len(samples))


def wire_frame(stats, payload):
    # Keep only the maxima. Silent 40 ms frames need no spectrum analysis.
    if not isinstance(payload, bytes) or len(payload) != MICROPHONE_FRAME_BYTES:
        stats['invalid'] = True
        return
    stats['frames'] += 1
    if payload != ZERO_FRAME:
        samples = array('h', payload)
        stats['peak'] = max(stats['peak'], max(map(abs, samples)))
        stats['tone'] = max(stats['tone'], microphone_level(samples))


class Monitor:
    """Drain continuously, including while the synchronous browser click is in progress."""
    def __init__(self, stack, audio, log, *, microphone):
        channels = 1 if microphone else 2
        self.width = 2 * channels
        device = MICROPHONE_SOURCE if microphone else SINK+'.monitor'
        argv = [str(audio.recorder), '--raw', '--format=s16le', f'--channels={channels}', f'--rate={RATE}',
                f'--device={device}', '--latency-msec=40', '--process-time-msec=20']
        self.pcm = stack.enter_context(tempfile.TemporaryFile(dir=Path(log.name).parent))
        self.process = stack.enter_context(owned_process(
            argv, env=audio.child_environment(**audio.client_environment()), stdout=self.pcm, stderr=log))

    def frames(self):
        assert self.process.poll() is None, 'the restart monitor exited'
        return os.fstat(self.pcm.fileno()).st_size // self.width

    def read(self, frames):
        assert self.frames() >= frames
        data = os.pread(self.pcm.fileno(), self.width * frames, 0)
        assert len(data) == self.width * frames
        return array('h', data)

    def summary(self, end, before):
        samples = self.read(end)
        result = dict(peak=max(map(abs, samples)), frames=end, before=before)
        if result['peak'] >= SILENCE:
            # Keep frame positions on failure without retaining the recording.
            channels = self.width // 2
            first = next(i for i, value in enumerate(samples) if abs(value) >= SILENCE)
            last = next(i for i in reversed(range(len(samples))) if abs(samples[i]) >= SILENCE)
            result.update(first=first//channels, last=last//channels, ready=end-3*WINDOW,
                          before_peak=max(map(abs, samples[:before*channels])))
        return result


class DuplexCheck:
    def __init__(self, desk, source, destination, log, sink_input, audio, *, live_reference=False):
        self.desk, self.source, self.destination, self.log = desk, source, destination, log
        self.sink_input, self.audio = sink_input, audio
        self.live_reference = live_reference
        self.requests = []
        self.ended = set()
        self.sockets = []
        self.playbacks = 0
        self.restarts = []
        self.observe_wire = None
        self.captures = desk.page.evaluate('micRequests')
        desk.page.on('request', self.request)
        desk.page.on('requestfinished', self.end)
        desk.page.on('requestfailed', self.end)
        desk.page.on('websocket', self.socket)

    def request(self, request):
        if urlsplit(request.url).path == '/audio':
            self.requests.append(request)

    def end(self, request):
        if request in self.requests:
            self.ended.add(request)

    def socket(self, socket):
        if urlsplit(socket.url).path == '/microphone':
            self.sockets.append(socket)
            if self.observe_wire:
                self.observe_wire(socket)

    def check_clicks(self):
        # A Playwright call also dispatches pending frame and close callbacks.
        assert self.desk.page.evaluate('micRequests') == self.captures
        assert len(self.requests) == self.playbacks

    def microphone_click(self):
        self.check_clicks()
        self.captures += 1

    def channels(self):
        """Only one live transport per direction, both on the current lease."""
        requests = [r for r in self.requests if r not in self.ended]
        sockets = [s for s in self.sockets if not s.is_closed()]
        assert len(requests) <= 1 and len(sockets) <= 1
        lease = self.desk.leases[-1]
        if requests:
            assert requests[0].post_data_json['lease'] == lease
        if sockets:
            assert parse_qs(urlsplit(sockets[0].url).query)['lease'] == [lease]
            assert self.desk.page.evaluate('micStreams.at(-1).getAudioTracks()[0].readyState') == 'live'
        return requests[0] if requests else None, sockets[0] if sockets else None

    def active(self):
        self.check_clicks()
        owner = self.desk.owner()
        assert owner['phase'] == 'active' and owner['browser_lease'] == self.desk.leases[-1]
        assert all(self.channels()) and self.sink_input() and self.audio['remote_capture'](self.destination)
        return owner

    @contextmanager
    def silent_restart(self, *, microphone):
        playback, capture = self.channels()
        assert (capture if microphone else playback) is None, 'old transport still open at restart'
        producer, receiver = (self.source, self.destination) if microphone else (self.destination, self.source)
        # Silence only the isolated test signals. A live playback reference can
        # change the microphone samples even with the private input muted.
        mute_reference = microphone and playback is not None and not self.live_reference
        with ExitStack() as stack:
            def mute(audio, sink):
                self.audio['command'](audio, 'set-sink-mute', sink, '1')
                stack.callback(self.audio['command'], audio, 'set-sink-mute', sink, '0')

            mute(producer, MICROPHONE_SINK if microphone else SINK)
            if mute_reference:
                mute(self.destination, SINK)
            monitors = [Monitor(stack, endpoint, self.log, microphone=microphone) for endpoint in (producer, receiver)]
            wait(lambda: all(m.frames() >= WINDOW for m in monitors), 'both restart monitors started', 6)
            before = [m.frames() for m in monitors]
            if microphone:
                wire = dict(frames=0, peak=0, tone=0)
                observed = []

                def observe(socket):
                    observed.append(socket)

                    def sent(payload):
                        wire_frame(wire, payload)
                    socket.on('framesent', sent)
                    stack.callback(socket.remove_listener, 'framesent', sent)
                self.observe_wire = observe
                stack.callback(setattr, self, 'observe_wire', None)
            yield
            ends = [m.frames() + 3*WINDOW for m in monitors]
            wait(lambda: all(m.frames() >= end for m, end in zip(monitors, ends)), 'both monitors cover the new stream', 6)
            self.check_clicks()
            sent, received = (m.summary(end, start) for m, end, start in zip(monitors, ends, before))
            report = dict(channel='microphone' if microphone else 'speaker', sent=sent, **received)
            if microphone:
                report.update(wire=wire, playback_muted=mute_reference)
            if self.desk.direct is not None:
                self.desk.direct.setdefault('restart_observations', []).append(report)
            assert sent['peak'] < SILENCE, 'the muted private signal source was not silent'
            assert received['peak'] < SILENCE, 'old audio on a muted restart'
            current_playback, current_capture = self.channels()
            if microphone:
                assert current_capture and current_playback is playback, 'playback changed during microphone restart'
                assert observed == [current_capture], 'multiple microphone transports at restart'
                assert wire['frames'] and not wire.get('invalid'), 'missing or malformed microphone frames'
                assert wire['peak'] < SILENCE, 'unexpected microphone samples on the wire'
            else:
                assert current_playback and current_capture is capture, 'microphone changed during playback restart'
            assert bool(self.sink_input()) == bool(current_capture)
            assert bool(self.audio['remote_capture'](self.destination)) == bool(current_playback)
        if mute_reference:
            self.audio['wait_for_stereo'](self.source, self.audio['stereo_present'])
            assert self.channels()[0] is playback, 'playback did not survive restoring the test tone'
        self.restarts.append(report)

    def play(self, *, microphone_off):
        self.check_clicks()
        self.playbacks += 1
        with self.silent_restart(microphone=False) if self.requests else nullcontext():
            self.desk.start()
        power = self.audio['wait_for_stereo'](self.source, self.audio['stereo_present'])
        self.check_clicks()
        if microphone_off:
            if self.desk.direct is not None:
                # Chromium can retain a closed AudioContext's device briefly.
                # Check ownership of all remaining clients while waiting.
                query = self.audio['audio_call']
                index, = (s['index'] for s in query(self.source, 'list', 'sinks') if s['name'] == SINK)

                def sole_stream():
                    streams = [s for s in query(self.source, 'list', 'sink-inputs') if s['sink'] == index]
                    for stream in streams:
                        self.audio['browser_audio_pid'](stream, self.desk.direct['browser']['pid'])
                    return len(streams) == 1 and not streams[0].get('corked')
                wait(sole_stream, 'a single active private browser output', 6)
            self.desk.check_playback()
            self.microphone_silent()
        return power

    def first_window(self, *, microphone):
        receiver = self.destination if microphone else self.source
        with ExitStack() as stack:
            monitor = Monitor(stack, receiver, self.log, microphone=microphone)
            wait(lambda: monitor.frames() >= WINDOW, 'first pre-consent audio window', 6)
            samples = monitor.read(WINDOW)
        assert max(map(abs, samples)) < SILENCE, 'unexpected audio before consent'
        if microphone:
            return microphone_level(samples)
        power = self.audio['tone_powers'](samples.tobytes())
        assert max(v for channel in power for v in channel) < 40, 'desktop tone before playback gesture'
        return power

    def microphone_silent(self):
        assert not self.sink_input()
        return self.first_window(microphone=True)

    def speaker_silent(self):
        self.desk.stopped()
        assert not self.audio['remote_capture'](self.destination)
        return self.first_window(microphone=False)

    def retired(self, previous, *, reconnect):
        def closed():
            self.check_clicks()
            return (len(self.ended) == len(self.requests) and all(s.is_closed() for s in self.sockets)
                    and not self.audio['remote_capture'](self.destination))
        self.desk.stopped()
        wait(closed, 'both prior audio transports and the desktop monitor have closed')
        current = self.desk.owner()
        assert current['phase'] == 'active' and current['browser_lease'] == self.desk.leases[-1]
        assert current['source_epoch'] == previous['source_epoch']
        assert current['owner_generation'] == previous['owner_generation']
        assert current['lease_generation'] == previous['lease_generation'] + int(reconnect)
        assert (current['browser_lease'] != previous['browser_lease']) == reconnect
        assert current['terminal_count'] == previous['expected_terminal' if reconnect else 'terminal_count']
        assert current['expected_terminal'] == current['terminal_count'] + 1
        return dict(lease_generation=current['lease_generation'], terminal_count=current['terminal_count'],
                    microphone=self.microphone_silent(), speaker=self.speaker_silent())
