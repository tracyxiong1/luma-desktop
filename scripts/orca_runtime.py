"""Prepare a private Speech Dispatcher and Orca on the session's own bus."""

import json
from pathlib import Path
import shutil


class OrcaRuntime:
    def __init__(self, root):
        self.root = root.expanduser().resolve()
        self.bin = self.root / 'usr/bin'
        self.lib = self.root / 'usr/lib/x86_64-linux-gnu'
        self.modules = self.root / 'usr/lib/speech-dispatcher-modules'
        self.module_config = self.root / 'etc/speech-dispatcher/modules/espeak-ng.conf'
        for executable in (self.bin / 'orca', self.bin / 'speech-dispatcher', self.modules / 'sd_espeak-ng'):
            if not executable.is_file():
                raise ValueError(f'Missing runtime executable: {executable}')
        if not self.module_config.is_file():
            raise ValueError(f'Missing speech module configuration: {self.module_config}')

    def speech_command(self, directory, socket, *, audio, log_level):
        config = directory / 'config'
        (config / 'modules').mkdir(parents=True, mode=0o700)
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
                     'LUMA_CONTROL_TOKEN', 'QT_IM_MODULE', 'GTK_IM_MODULE', 'XMODIFIERS'):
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

    def reader_environment(self, speech_environment):
        environment = dict(
            speech_environment, GDK_BACKEND='x11', XDG_SESSION_TYPE='x11',
            PYTHONPATH=str(self.root / 'usr/lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(self.lib / 'girepository-1.0'),
            GST_PLUGIN_PATH_1_0=str(self.lib / 'gstreamer-1.0'),
            PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PYTHONFAULTHANDLER='1',
        )
        schemas = self.root / 'usr/share/glib-2.0/schemas'
        if (schemas / 'gschemas.compiled').is_file():
            environment.setdefault('GSETTINGS_SCHEMA_DIR', str(schemas))
        return environment
