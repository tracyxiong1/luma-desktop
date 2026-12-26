"""Listen to the real Orca, Speech Dispatcher and eSpeak NG in a private session."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import shlex
import signal
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from remote_audio import AudioRuntime, FRAME_BYTES, SINK
from validation import owned_process, wait
from orca_runtime import OrcaRuntime


@contextmanager
def private_audio(log_path):
    with TemporaryDirectory(prefix='luma-orca-audio-') as directory, log_path.open('wb') as log, ExitStack() as stack:
        def spawn(argv, _, env):
            return stack.enter_context(owned_process(argv, env=env, stdout=log, stderr=subprocess.STDOUT,
                                                     stop_timeout=5))

        audio = AudioRuntime(directory)
        process = audio.start(spawn)
        wait(lambda: audio.socket.is_socket() and process.poll() is None, 'private test audio socket')
        yield audio


@contextmanager
def capture_speech(audio, path):
    with path.open('wb') as output, owned_process(
        [str(audio.recorder), '--raw', '--channels=2', '--format=s16le', '--rate=48000',
         '--latency-msec=40', '--process-time-msec=20', '--client-name=Speech Verification',
         f'--device={SINK}.monitor'],
        env=audio.child_environment(**audio.client_environment()),
        stdout=output, stderr=subprocess.DEVNULL,
    ) as capture:
        wait(lambda: path.stat().st_size >= FRAME_BYTES and capture.poll() is None, 'speech monitor capturing PCM')
        yield


class OrcaSpeech:
    def __init__(self, bundle, session, run, *, pulse=None, xwayland=False):
        self.runtime = OrcaRuntime(bundle)
        self.session = session
        self.directory = run / 'orca'
        self.speech_log = self.directory / 'speech-dispatcher.log'
        self.pcm = self.directory / 'speech.pcm'
        self.socket = Path(session['runtime']) / f'speech-{token_hex(8)}.sock'
        self.children = []
        self.reader = self.dispatcher = None
        self.pulse = pulse
        self.xwayland = xwayland

    def launch(self, name, argv, env):
        with (self.directory / f'{name}.out').open('wb') as log:
            child = subprocess.Popen(argv, env=env,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.children.append(child)
        return child

    def start(self, *, key_echo=True, debug=True):
        directory = self.directory
        preferences = directory / 'prefs'
        argv = self.runtime.speech_command(directory, self.socket, audio='pulse' if self.pulse else 'alsa',
                                           log_level=5)
        preferences.mkdir(mode=0o700)
        if not self.pulse:
            sink = json.dumps('|/bin/cat >> ' + shlex.quote(str(self.pcm)))
            (directory / 'alsa.conf').write_text(f'''pcm.sink {{ type null }}
pcm.!default {{ type file slave.pcm "sink" file {sink} format "raw" }}
''')
        environment = self.runtime.speech_environment(os.environ, directory, self.socket)
        for name in ('DBUS_SESSION_BUS_ADDRESS', 'DISPLAY', 'XAUTHORITY'):
            environment.pop(name, None)
        environment.update(XDG_RUNTIME_DIR=self.session['runtime'], LC_ALL='C.UTF-8')
        if self.pulse:
            environment.update(self.pulse)
        else:
            environment['ALSA_CONFIG_PATH'] = str(directory / 'alsa.conf')
        speech = self.dispatcher = self.launch('speech-dispatcher', argv, environment)
        wait(lambda: speech.poll() is not None or (self.socket.is_socket() and self.speech_log.is_file()),
             'private Speech Dispatcher socket and log', 8)
        if speech.poll() is not None:
            raise RuntimeError('Speech Dispatcher exited, see speech-dispatcher.out')
        # The external AT-SPI test client needs X11 even on a Headless desktop.
        environment = self.runtime.reader_environment(dict(environment,
            DISPLAY=self.session['xwayland_display' if self.xwayland else 'display'],
            XAUTHORITY=self.session['xwayland_authority' if self.xwayland else 'xauthority'],
            DBUS_SESSION_BUS_ADDRESS=self.session['dbus_address'],
            LUMA_ORCA_LOCK=str(directory / 'reader.lock')), preferences=preferences)
        checkpoint = self.checkpoint()
        # The standard launch reports any pre-existing Orca without replacing it.
        arguments = self.runtime.reader_arguments(preferences)
        if debug:
            arguments.extend(['--debug-file', str(directory / 'orca.debug')])
        if not key_echo:
            if self.runtime.uses_gsettings:
                subprocess.run(['/usr/bin/python3', '-c', '''
from gi.repository import Gio

settings = Gio.Settings.new_with_path("org.gnome.Orca.TypingEcho", "/org/gnome/orca/default/typing-echo/")
if not settings.set_boolean("key-echo", False):
    raise RuntimeError("Could not disable Orca key echo in the verification profile")
Gio.Settings.sync()
'''], env=environment, check=True, timeout=5)
            else:
                arguments.append('--disable=key-echo')
        self.reader = self.launch('orca', arguments, environment)
        return self.hear(checkpoint, 'Screen reader on.', timeout=15)

    def checkpoint(self):
        return (self.speech_log.stat().st_size if self.speech_log.exists() else 0,
                self.pcm.stat().st_size if self.pcm.exists() else 0)

    def _speech_records_since(self, checkpoint):
        with self.speech_log.open('rb') as log:
            log.seek(checkpoint[0])
            data = log.read().decode('utf-8', errors='replace')
        for match in re.finditer(r'Incoming text: \|(<speak>.*?</speak>)\|\n(.*?)(?=Incoming text:|\Z)',
                                 data, re.DOTALL):
            try:
                speech = ''.join(ElementTree.fromstring(match[1]).itertext())
            except ElementTree.ParseError:
                continue
            yield speech, match[2]

    def utterances_since(self, checkpoint):
        for speech, events in self._speech_records_since(checkpoint):
            yield speech, 'Event from output module while speaking: |702 END' in events

    def synthesis_events_since(self, checkpoint, phrase):
        """Report the actual synthesizer lifecycle for a requested phrase."""
        pattern = r'^([^\n]+?) speechd:\s+Event from output module while speaking: \|70[123] (BEGIN|END|STOP)\s*$'
        return [
            dict(text=speech, events=[
                dict(timestamp=timestamp, stage=stage.lower())
                for timestamp, stage in re.findall(pattern, events, re.MULTILINE)
            ])
            for speech, events in self._speech_records_since(checkpoint) if phrase in speech
        ]

    def single_synthesis(self, checkpoint, phrase):
        """Check after a later utterance, so a duplicate cannot pass on the first END."""
        matches = self.synthesis_events_since(checkpoint, phrase)
        sequences = [[event['stage'] for event in match['events']] for match in matches]
        if sequences != [['begin', 'end']]:
            raise AssertionError(f'Expected one complete synthesis of {phrase!r}, got {sequences}')
        return matches[0]

    def hear(self, checkpoint, phrase, timeout=8, *, exact=False):
        """Require the spoken text, its synthesis END and PCM in the same observation."""
        log_start, pcm_start = checkpoint

        def utterance():
            for child in self.children:
                if child.poll() is not None:
                    raise RuntimeError(f'{Path(child.args[0]).name} exited with status {child.returncode}')
            for speech, completed in self.utterances_since(checkpoint):
                matches = (speech.strip().removesuffix('.') == phrase.strip().removesuffix('.')
                           if exact else phrase in speech)
                if not matches or not completed:
                    continue
                if not self.pcm.exists():
                    return None
                with self.pcm.open('rb') as samples:
                    samples.seek(pcm_start)
                    audio = samples.read()
                if any(audio):
                    return dict(text=speech, completed=True, pcm_bytes=len(audio), log_start=log_start)
            return None

        return wait(utterance, f'Orca synthesizes {phrase!r}', timeout)

    def close(self, *, wake=None):
        cleaned = True
        for index, child in enumerate(reversed(self.children)):
            if child.poll() is None:
                child.terminate()
                if index == 0 and wake:
                    wake()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
                cleaned = False
        retired = all(not Path(f'/proc/{child.pid}').exists() for child in self.children)
        if retired and self.socket.is_socket():
            self.socket.unlink(missing_ok=True)
        return cleaned and retired
