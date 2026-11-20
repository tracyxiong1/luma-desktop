"""Session-only PulseAudio output and bounded capture for the remote viewer."""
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
FRAME_BYTES = AUDIO_FORMAT['frame_samples'] * AUDIO_FORMAT['channels'] * 2
SINK = 'luma_remote'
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

    def start(self, launch):
        directory = self.runtime / 'remote-audio'
        directory.mkdir(mode=0o700)
        client = self.client_environment()
        self.client_config.write_text('autospawn = no\n')
        with os.fdopen(os.open(self.cookie, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as cookie:
            cookie.write(secrets.token_bytes(256))
        configuration = directory / 'pulse.pa'
        configuration.write_text(
            f'load-module module-native-protocol-unix socket={self.socket} auth-cookie={self.cookie}\n'
            f'load-module module-null-sink sink_name={SINK} rate={AUDIO_FORMAT["rate"]} '
            'channels=2 format=s16le norewinds=true sink_properties=device.description=Luma_Remote_Output\n'
            f'set-default-sink {SINK}\n'
        )
        environment = self.child_environment(**client, HOME=str(directory), XDG_CONFIG_HOME=str(directory),
                                             PULSE_RUNTIME_PATH=str(directory), PULSE_STATE_PATH=str(directory),
                                             XDG_RUNTIME_DIR=str(self.runtime))
        return launch([str(self.daemon), '-n', '-F', str(configuration), '--daemonize=no',
                       '--exit-idle-time=-1', '--use-pid-file=no', '--fail=yes', '--disallow-module-loading=yes',
                       '--disable-shm=yes',
                       f'--dl-search-path={self.modules}'], 'remote-audio', environment)

    @contextmanager
    def capture(self):
        if not self.socket.is_socket():
            raise AudioUnavailable('audio_socket_missing')
        environment = self.child_environment(**self.client_environment())
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(os.getpid()),
                                    str(self.runtime)], env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE)
        try:
            yield process.stdout.fileno()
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
                process.stdout.close()


def read_frame(fd, peer, active):
    deadline = time.monotonic() + 1.5
    frame = bytearray()
    while active() and time.monotonic() < deadline:
        ready, _, _ = select.select((fd, peer), (), (), .05)
        if peer in ready:
            # The POST body has been consumed. No further client bytes are
            # expected on this close-delimited response, including pipelining.
            return None
        if fd in ready:
            data = os.read(fd, FRAME_BYTES - len(frame))
            if not data:
                raise AudioUnavailable('audio_capture_eof')
            frame.extend(data)
            if len(frame) == FRAME_BYTES:
                return frame
    if active():
        raise AudioUnavailable('audio_capture_timeout')
    return None


def record_audio(parent, runtime):
    # prctl is performed in the fresh child so no threaded Popen preexec is
    # needed. Check the parent again to cover a crash immediately after fork.
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_pdeathsig = 1
    if libc.prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
        raise SystemExit(1)
    audio = AudioRuntime(runtime)
    os.execv(audio.recorder, [str(audio.recorder), f'--server=unix:{audio.socket}',
                             f'--device={SINK}.monitor', '--raw', '--format=s16le',
                             f'--rate={AUDIO_FORMAT["rate"]}', f'--channels={AUDIO_FORMAT["channels"]}',
                             '--latency-msec=40', '--process-time-msec=20',
                             '--client-name=Luma Remote Audio'])


if __name__ == '__main__':
    record_audio(int(sys.argv[1]), sys.argv[2])
