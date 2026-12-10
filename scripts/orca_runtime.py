"""Prepare a private Speech Dispatcher and Orca on the session's own bus."""

from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import time


ORCA_RUNTIME = '.local/orca'
ORCA_PACKAGES = 'dependencies/orca-packages.sha256'


def default_stock_orca(root):
    try:
        runtime = (root/'dependencies/orca/default-runtime.txt').read_text().strip()
    except FileNotFoundError:
        return False  # Historical revisions include Orca only on request.
    if runtime != 'debian':
        raise ValueError(f'Invalid default Orca runtime: {runtime}')
    return True


def verify_stock_orca(root):
    runtime = root/ORCA_RUNTIME
    packages = (root/ORCA_PACKAGES).read_bytes()
    if runtime.is_symlink() or (runtime/'packages.sha256').read_bytes() != packages:
        raise ValueError('The Debian Orca runtime differs from the package lock')
    OrcaRuntime(runtime)
    return {'package_lock_sha256': hashlib.sha256(packages).hexdigest()}


class OrcaRuntime:
    def __init__(self, root):
        self.root = root.expanduser().resolve()
        self.bin = self.root / 'usr/bin'
        self.lib = self.root / 'usr/lib/x86_64-linux-gnu'
        self.modules = self.root / 'usr/lib/speech-dispatcher-modules'
        self.module_config = self.root / 'etc/speech-dispatcher/modules/espeak-ng.conf'
        self.schemas = self.root / 'usr/share/glib-2.0/schemas'
        self.uses_gsettings = (self.schemas / 'org.gnome.Orca.gschema.xml').is_file()
        self.compiled_schemas = self.schemas / 'gschemas.compiled'
        for executable in (self.bin / 'orca', self.bin / 'speech-dispatcher', self.modules / 'sd_espeak-ng'):
            if not executable.is_file():
                raise ValueError(f'Missing runtime executable: {executable}')
        if not self.module_config.is_file():
            raise ValueError(f'Missing speech module configuration: {self.module_config}')
        if self.uses_gsettings and not self.compiled_schemas.is_file():
            raise ValueError(f'Missing compiled Orca schemas: {self.compiled_schemas}')

    def speech_command(self, directory, socket, *, audio, log_level):
        config = directory / 'config'
        (config / 'modules').mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(self.module_config, config / 'modules/espeak-ng.conf')
        (config / 'speechd.conf').write_text(
            f'LogLevel {log_level}\nLogDir {json.dumps(str(directory))}\n'
            f'AudioOutputMethod "{audio}"\n'
            'AddModule "espeak-ng" "sd_espeak-ng" "espeak-ng.conf"\nDefaultModule espeak-ng\n'
        )
        return [str(self.bin / 'speech-dispatcher'), '-s', '-t', '0', '-l', str(log_level),
                '-P', str(directory / 'speech.pid'),
                '-C', str(config), '-m', str(self.modules), '-S', str(socket)]

    def speech_environment(self, base, directory, socket):
        environment = base.copy()
        for name in ('AT_SPI_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS', 'DBUS_STARTER_BUS_TYPE',
                     'SESSION_MANAGER', 'NO_AT_BRIDGE', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET',
                     'LUMA_CONTROL_TOKEN', 'LUMA_ORCA_LOCK', 'QT_IM_MODULE', 'GTK_IM_MODULE', 'XMODIFIERS'):
            environment.pop(name, None)
        environment.update(
            LD_LIBRARY_PATH=str(self.lib), ESPEAK_DATA_PATH=str(self.lib),
            SPEECHD_PLUGIN_DIR=str(self.lib / 'speech-dispatcher'),
            SPEECHD_ADDRESS=f'unix_socket:{socket}',
            XDG_CONFIG_HOME=str(directory / 'xdg-config'), XDG_DATA_HOME=str(directory / 'xdg-data'),
            XDG_CACHE_HOME=str(directory / 'xdg-cache'), XDG_STATE_HOME=str(directory / 'xdg-state'),
            GSETTINGS_BACKEND='memory', PATH=f'{self.bin}:/usr/bin:/bin',
        )
        return environment

    def reader_environment(self, speech_environment, *, preferences=None):
        environment = dict(
            speech_environment, GDK_BACKEND='x11', XDG_SESSION_TYPE='x11',
            PYTHONPATH=str(self.root / 'usr/lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(self.lib / 'girepository-1.0'),
            GST_PLUGIN_PATH_1_0=str(self.lib / 'gstreamer-1.0'),
            PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PYTHONFAULTHANDLER='1',
        )
        if self.uses_gsettings:
            environment['GSETTINGS_SCHEMA_DIR'] = str(self.schemas)
        elif self.compiled_schemas.is_file():
            environment.setdefault('GSETTINGS_SCHEMA_DIR', str(self.schemas))
        if self.uses_gsettings and preferences is not None:
            environment.update(GSETTINGS_BACKEND='keyfile', XDG_CONFIG_HOME=str(preferences / 'config'),
                               XDG_DATA_HOME=str(preferences / 'data'))
        return environment

    def reader_arguments(self, preferences):
        arguments = [str(self.bin / 'orca')]
        if not self.uses_gsettings:
            arguments.extend(['--user-prefs', str(preferences)])
        return arguments


READER_STOP_GRACE = 2


class ScreenReader:
    """Own the current session's reader and speech service across on/off cycles."""

    def __init__(self, runtime, bundle, env, launch, retire, *, enabled=False):
        self.runtime = runtime
        self.bundle = bundle
        self.launch = launch
        self.retire = retire
        self.request = runtime / 'orca-request'
        self.inbox = runtime / 'orca-inbox'
        self.status_file = runtime / 'orca-state.json'
        self.socket = runtime / 'speech.sock'
        self.directory = runtime / 'orca'
        self.directory.mkdir(mode=0o700)
        self.prefs = Path(env['XDG_CONFIG_HOME']) / 'luma/orca'
        self.speech_env = bundle.speech_environment(env, self.directory, self.socket)
        if not self.speech_env.get('PULSE_SERVER'):
            host_runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
            pulse_socket = host_runtime / 'pulse/native'
            if pulse_socket.is_socket():
                self.speech_env['PULSE_SERVER'] = f'unix:{pulse_socket}'
        self.state = dict(status='off', requested_enabled=enabled, orca_pid=None, speech_dispatcher_pid=None,
                          runtime=str(bundle.root), audio_output='pulse' if self.speech_env.get('PULSE_SERVER') else 'alsa')
        self.reader = self.speech = None
        self.deadline = None
        self.after_stop = 'off'
        self.stopping_process = None
        self.forced = []
        if enabled:
            self.start()
        self.publish()

    def publish(self):
        temporary = self.status_file.with_suffix('.tmp')
        temporary.write_text(json.dumps({'status': self.state['status']}) + '\n')
        temporary.replace(self.status_file)

    def start(self):
        self.state.pop('failed_component', None)
        self.state.pop('exit_code', None)
        try:
            self.prefs.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.socket.unlink(missing_ok=True)
            for stale in ('speech.pid', 'speech-dispatcher.log', 'espeak-ng.log'):
                (self.directory / stale).unlink(missing_ok=True)
            argv = self.bundle.speech_command(self.directory, self.socket, audio=self.state['audio_output'], log_level=1)
            self.speech = self.launch(['setpriv', '--pdeathsig', 'TERM', *argv],
                                      'speech-dispatcher-process', self.speech_env)
        except OSError:
            self.stop('failed', 'speech-dispatcher')
            return
        self.deadline = time.monotonic() + 8
        self.state.update(status='starting', speech_dispatcher_pid=self.speech.pid)

    def stop(self, after='off', component=None, exit_code=None):
        if component:
            self.state.update(failed_component=component, exit_code=exit_code)
        self.after_stop = after
        self.stopping_process = None
        self.forced = []
        self.state['status'] = 'stopping'

    def advance_stop(self):
        # Orca may still need Speech Dispatcher for its exit announcement and
        # to close the SSIP client. Retire the daemon only after Orca exits.
        pairs = (('orca', self.reader), ('speech_dispatcher', self.speech))
        for name, process in pairs:
            if process is None or process.poll() is not None:
                continue
            now = time.monotonic()
            if self.stopping_process is not process:
                with suppress(ProcessLookupError):
                    if name == 'speech_dispatcher':
                        # Let the daemon close its synthesizer modules in order.
                        process.terminate()
                    else:
                        os.killpg(process.pid, signal.SIGTERM)
                self.stopping_process = process
                self.deadline = now + READER_STOP_GRACE
            elif self.deadline is not None and now >= self.deadline:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                    self.forced.append(name)
                self.deadline = None
            return

        if any(process is not None for _, process in pairs):
            self.state['last_shutdown'] = {
                **{f'{name}_exit_code': process.returncode if process is not None else None
                   for name, process in pairs},
                'forced': self.forced,
            }
        for _, process in pairs:
            if process is not None:
                self.retire(process)
        self.reader = self.speech = self.stopping_process = None
        self.socket.unlink(missing_ok=True)
        self.state.update(status=self.after_stop, orca_pid=None, speech_dispatcher_pid=None)

    def close(self):
        if self.state['status'] in ('starting', 'running'):
            self.stop('stopped')
        # Leave the generic session reaper in charge if a killed process has
        # not returned by the end of both grace periods.
        end = time.monotonic() + 2 * READER_STOP_GRACE + .5
        while self.state['status'] == 'stopping' and time.monotonic() < end:
            self.advance_stop()
            if self.state['status'] == 'stopping':
                time.sleep(.05)

    def consume_request(self):
        try:
            self.request.replace(self.inbox)
        except OSError:
            return
        try:
            try:
                fd = os.open(self.inbox, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as request:
                    choice = request.read(4) if stat.S_ISREG(os.fstat(fd).st_mode) else b''
            except OSError:
                return
            if choice == b'on' and self.state['status'] in ('off', 'failed'):
                self.state['requested_enabled'] = True
                self.start()
            elif choice == b'off' and self.state['status'] in ('starting', 'running'):
                self.state['requested_enabled'] = False
                self.stop()
        finally:
            with suppress(OSError):
                self.inbox.unlink()

    def tick(self):
        previous = self.state.copy()
        self.consume_request()
        status = self.state['status']
        if status in ('starting', 'running'):
            for name, process in (('speech-dispatcher', self.speech), ('orca', self.reader)):
                if process is not None and (exit_code := process.poll()) is not None:
                    self.stop('failed', name, exit_code)
                    break
            else:
                if status == 'starting':
                    if self.socket.is_socket():
                        try:
                            argv = ['setpriv', '--pdeathsig', 'TERM', *self.bundle.reader_arguments(self.prefs)]
                            self.reader = self.launch(
                                argv, 'orca',
                                dict(self.bundle.reader_environment(self.speech_env, preferences=self.prefs),
                                     LUMA_ORCA_LOCK=str(self.directory / 'reader.lock')),
                            )
                        except OSError:
                            self.stop('failed', 'orca')
                        else:
                            self.state.update(status='running', orca_pid=self.reader.pid)
                    elif time.monotonic() >= self.deadline:
                        self.stop('failed', 'speech-dispatcher')
        if self.state['status'] == 'stopping':
            self.advance_stop()
        if self.state != previous:
            self.publish()
            return True
        return False
