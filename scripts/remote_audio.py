"""Private PulseAudio devices and clients for the remote viewer."""
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import sys
import time

AUDIO_FORMAT = dict(rate=48000, channels=2, frame_samples=960)
VOICE_AUDIO_FORMAT = dict(rate=24000, channels=1, frame_samples=480)
AUDIO_PROFILES = {'stereo': AUDIO_FORMAT, 'voice': VOICE_AUDIO_FORMAT}
FRAME_BYTES = AUDIO_FORMAT['frame_samples'] * AUDIO_FORMAT['channels'] * 2
MICROPHONE_FORMAT = dict(rate=48000, frame_samples=1920, window_frames=6)
MICROPHONE_FRAME_BYTES = MICROPHONE_FORMAT['frame_samples'] * 2
SINK = 'luma_remote'
MICROPHONE_SINK = 'luma_remote_mic_input'
MICROPHONE_SOURCE = 'luma_remote_microphone'
SOCKET_NAME = 'remote-audio.sock'
ROOT = Path(__file__).resolve().parents[1]


class AudioUnavailable(Exception):
    pass


class AudioRuntime:
    def __init__(self, runtime):
        self.runtime = Path(runtime)
        self.socket = self.runtime / SOCKET_NAME
        self.client_config = self.runtime / 'remote-audio-client.conf'
        self.cookie = self.runtime / 'remote-audio-cookie'
        root = ROOT / '.local/remote/usr'
        libraries = root / 'lib/x86_64-linux-gnu'
        self.modules = root / 'lib/pulse-16.1+dfsg1/modules'
        self.library_path = f'{libraries}:{libraries}/pulseaudio:{self.modules}'
        self.daemon = root / 'bin/pulseaudio'
        self.recorder = root / 'bin/parec'
        self.player = root / 'bin/pacat'
        if not all(path.is_file() for path in (self.daemon, self.recorder, self.modules / 'module-null-sink.so')):
            raise AudioUnavailable('Run scripts/bootstrap-remote.sh to prepare the isolated audio runtime')

    def client_environment(self):
        return dict(PULSE_SERVER=f'unix:{self.socket}', PULSE_SINK=SINK,
                    PULSE_CLIENTCONFIG=str(self.client_config), PULSE_COOKIE=str(self.cookie))

    def child_environment(self, **values):
        environment = dict(os.environ, LD_LIBRARY_PATH=self.library_path, **values)
        for key in ('DBUS_SESSION_BUS_ADDRESS', 'DBUS_SYSTEM_BUS_ADDRESS', 'DISPLAY', 'XAUTHORITY',
                    'LD_PRELOAD', 'PULSE_BINARY', 'PULSE_SOURCE', 'PULSE_MODULE_PATH'):
            environment.pop(key, None)
        return environment

    def start(self, launch, *, microphone=False):
        if microphone and not (self.player.is_file() and (self.modules / 'module-remap-source.so').is_file()):
            raise AudioUnavailable('Run scripts/bootstrap-remote.sh to prepare the isolated microphone runtime')
        directory = self.runtime / 'remote-audio'
        directory.mkdir(mode=0o700)
        client = self.client_environment()
        self.client_config.write_text('autospawn = no\n')
        with os.fdopen(os.open(self.cookie, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as cookie:
            cookie.write(secrets.token_bytes(256))
        configuration = directory / 'pulse.pa'
        modules = (
            f'load-module module-native-protocol-unix socket={self.socket} auth-cookie={self.cookie}\n'
            f'load-module module-null-sink sink_name={SINK} rate={AUDIO_FORMAT["rate"]} '
            'channels=2 format=s16le norewinds=true sink_properties=device.description=Luma_Remote_Output\n'
            f'set-default-sink {SINK}\n'
        )
        if microphone:
            modules += (
                f'load-module module-null-sink sink_name={MICROPHONE_SINK} rate={MICROPHONE_FORMAT["rate"]} '
                'channels=1 channel_map=mono format=s16le norewinds=true\n'
                f'load-module module-remap-source master={MICROPHONE_SINK}.monitor source_name={MICROPHONE_SOURCE} '
                'channels=1 channel_map=mono master_channel_map=mono remix=no '
                'source_properties=device.description=Luma_Remote_Microphone\n'
                f'set-default-source {MICROPHONE_SOURCE}\n'
            )
        configuration.write_text(modules)
        environment = self.child_environment(**client, HOME=str(directory), XDG_CONFIG_HOME=str(directory),
                                             PULSE_RUNTIME_PATH=str(directory), PULSE_STATE_PATH=str(directory),
                                             XDG_RUNTIME_DIR=str(self.runtime))
        return launch([str(self.daemon), '-n', '-F', str(configuration), '--daemonize=no',
                       '--exit-idle-time=-1', '--use-pid-file=no', '--fail=yes', '--disallow-module-loading=yes',
                       '--disable-shm=yes',
                       f'--dl-search-path={self.modules}'], 'remote-audio', environment)

    @contextmanager
    def capture(self, profile='stereo'):
        with self.pcm_client('capture', profile, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as process:
            yield process.stdout.fileno()

    @contextmanager
    def microphone(self):
        with self.pcm_client('microphone', stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as process:
            yield process

    @contextmanager
    def pcm_client(self, mode, *arguments, stdin, stdout):
        if not self.socket.is_socket():
            raise AudioUnavailable('audio_socket_missing')
        environment = self.child_environment(**self.client_environment())
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(os.getpid()),
                                    str(self.runtime), mode, *arguments], env=environment, stdin=stdin, stdout=stdout)
        try:
            yield process
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=.25)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            finally:
                (process.stdout if mode == 'capture' else process.stdin).close()


def read_frame(fd, peer, active, frame_bytes=FRAME_BYTES):
    deadline = time.monotonic() + 1.5
    frame = bytearray()
    while active() and time.monotonic() < deadline:
        ready, _, _ = select.select((fd, peer), (), (), .05)
        if peer in ready:
            # The POST body has been consumed. No further client bytes are
            # expected on this close-delimited response, including pipelining.
            return None
        if fd in ready:
            data = os.read(fd, frame_bytes - len(frame))
            if not data:
                raise AudioUnavailable('audio_capture_eof')
            frame.extend(data)
            if len(frame) == frame_bytes:
                return frame
    if active():
        raise AudioUnavailable('audio_capture_timeout')
    return None


def run_audio_client(parent, runtime, mode, profile='stereo'):
    # prctl is performed in the fresh child so no threaded Popen preexec is
    # needed. Check the parent again to cover a crash immediately after fork.
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_pdeathsig = 1
    if libc.prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
        raise SystemExit(1)
    audio = AudioRuntime(runtime)
    common = [f'--server=unix:{audio.socket}', '--raw', '--format=s16le']
    if mode == 'microphone':
        os.execv(audio.player, [str(audio.player), '--playback', *common,
                               f'--device={MICROPHONE_SINK}', '--channels=1',
                               f'--rate={MICROPHONE_FORMAT["rate"]}', '--latency-msec=80',
                               '--process-time-msec=40', '--client-name=Luma Remote Microphone'])
    capture = AUDIO_PROFILES[profile]
    os.execv(audio.recorder, [str(audio.recorder), *common, f'--device={SINK}.monitor',
                             f'--rate={capture["rate"]}', f'--channels={capture["channels"]}',
                             '--latency-msec=40', '--process-time-msec=20', '--client-name=Luma Remote Audio'])


if __name__ == '__main__':
    run_audio_client(int(sys.argv[1]), sys.argv[2], *sys.argv[3:])
