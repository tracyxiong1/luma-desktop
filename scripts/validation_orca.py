"""Listen to the real Orca, Speech Dispatcher and eSpeak NG in a private session."""
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import shlex
import shutil
import signal
import subprocess
from xml.etree import ElementTree

from validation import wait


class OrcaSpeech:
    def __init__(self, bundle, session, run, *, pulse=None):
        self.bundle = bundle.resolve()
        self.session = session
        self.directory = run / 'orca'
        self.speech_log = self.directory / 'speech-dispatcher.log'
        self.pcm = self.directory / 'speech.pcm'
        self.socket = Path(session['runtime']) / f'speech-{token_hex(8)}.sock'
        self.children = []
        self.pulse = pulse

    def launch(self, name, arguments, env):
        executable = self.bundle / 'usr/bin' / name
        with (self.directory / f'{name}.out').open('wb') as log:
            child = subprocess.Popen([str(executable), *arguments], env=env,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.children.append(child)
        return child

    def start(self, *, key_echo=True, debug=True):
        directory = self.directory
        config = directory / 'config'
        (config / 'modules').mkdir(parents=True)
        (directory / 'prefs').mkdir()
        lib = self.bundle / 'usr/lib/x86_64-linux-gnu'
        shutil.copyfile(self.bundle / 'etc/speech-dispatcher/modules/espeak-ng.conf',
                        config / 'modules/espeak-ng.conf')
        audio = 'AudioOutputMethod "pulse"' if self.pulse else 'AudioOutputMethod "alsa"\nAudioALSADevice "default"'
        (config / 'speechd.conf').write_text(f'''LogLevel 5
LogDir {json.dumps(str(directory))}
{audio}
AddModule "espeak-ng" "sd_espeak-ng" "espeak-ng.conf"
DefaultModule espeak-ng
''')
        if not self.pulse:
            sink = json.dumps('|/bin/cat >> ' + shlex.quote(str(self.pcm)))
            (directory / 'alsa.conf').write_text(f'''pcm.sink {{ type null }}
pcm.!default {{ type file slave.pcm "sink" file {sink} format "raw" }}
''')
        environment = os.environ.copy()
        for name in ('AT_SPI_BUS_ADDRESS', 'DBUS_SESSION_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS', 'DBUS_STARTER_BUS_TYPE',
                     'SESSION_MANAGER', 'NO_AT_BRIDGE', 'WAYLAND_DISPLAY'):
            environment.pop(name, None)
        environment.update(
            LD_LIBRARY_PATH=str(lib), ESPEAK_DATA_PATH=str(lib),
            SPEECHD_PLUGIN_DIR=str(lib / 'speech-dispatcher'),
            SPEECHD_ADDRESS=f'unix_socket:{self.socket}', XDG_RUNTIME_DIR=self.session['runtime'],
            XDG_CONFIG_HOME=str(directory / 'xdg-config'), XDG_DATA_HOME=str(directory / 'xdg-data'),
            XDG_CACHE_HOME=str(directory / 'xdg-cache'), GSETTINGS_BACKEND='memory', LC_ALL='C.UTF-8',
            PATH=f'{self.bundle / "usr/bin"}:/usr/bin:/bin')
        if self.pulse:
            environment.update(self.pulse)
        else:
            environment['ALSA_CONFIG_PATH'] = str(directory / 'alsa.conf')
        speech = self.launch('speech-dispatcher', ['-s', '-t', '0', '-P', str(directory / 'speech.pid'),
                            '-C', str(config), '-m', str(self.bundle / 'usr/lib/speech-dispatcher-modules'),
                            '-S', str(self.socket)], environment)
        wait(lambda: speech.poll() is not None or (self.socket.is_socket() and self.speech_log.is_file()),
             'private Speech Dispatcher socket and log', 8)
        if speech.poll() is not None:
            raise RuntimeError('Speech Dispatcher exited, see speech-dispatcher.out')
        environment.update(
            DISPLAY=self.session['display'], XAUTHORITY=self.session['xauthority'],
            DBUS_SESSION_BUS_ADDRESS=self.session['dbus_address'], GDK_BACKEND='x11', XDG_SESSION_TYPE='x11',
            PYTHONPATH=str(self.bundle / 'usr/lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(lib / 'girepository-1.0'), GST_PLUGIN_PATH_1_0=str(lib / 'gstreamer-1.0'),
            PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PYTHONFAULTHANDLER='1')
        checkpoint = self.checkpoint()
        # The standard launch reports any pre-existing Orca without replacing it.
        arguments = ['--user-prefs', str(directory / 'prefs')]
        if debug:
            arguments.extend(['--debug-file', str(directory / 'orca.debug')])
        if not key_echo:
            arguments.append('--disable=key-echo')
        self.launch('orca', arguments, environment)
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
