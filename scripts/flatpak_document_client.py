"""Exercise local validation probes through an original Flatpak installation."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import subprocess

from portal_sandbox import Client, verify


def fixture_digests(fixture):
    files = ('flatpak-tools.json', 'flatpak-tools/usr/bin/flatpak',
             'flatpak-tools/usr/bin/xdg-dbus-proxy', 'flatpak-drop-capabilities.py',
             'flatpak-fixture/environment.json')
    return {name: hashlib.sha256((fixture/name).read_bytes()).hexdigest() for name in files}


class FlatpakDocumentClient(Client):
    def __init__(self, session, workspace, app_id, fixture):
        self.fixture = fixture
        super().__init__(session, workspace, app_id)

    @property
    def proxy_binary(self):
        return self.fixture/'flatpak-tools/usr/bin/xdg-dbus-proxy'

    def start(self):
        environment = json.loads((self.fixture/'flatpak-fixture/environment.json').read_text())
        for key in ('HOME', 'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME',
                    'FLATPAK_USER_DIR', 'FLATPAK_SYSTEM_DIR'):
            directory = Path(environment[key]).resolve(strict=True)
            if not directory.is_relative_to(self.fixture/'flatpak-fixture'):
                raise ValueError(f'The Flatpak test profile is outside the fixture: {key}')
        environment.update(XDG_RUNTIME_DIR=self.session['xdg_runtime_dir'],
                           DBUS_SESSION_BUS_ADDRESS=self.session['dbus_address'],
                           FLATPAK_BWRAP=str(verify()/'usr/bin/bwrap'),
                           FLATPAK_DBUSPROXY=str(self.proxy_binary))
        if environment['XDG_RUNTIME_DIR'] == self.session['runtime']:
            raise ValueError('The Flatpak probe requires the standard private runtime path')
        probe = (self.fixture/'flatpak-drop-capabilities.py').read_text()
        with (self.path/'instance-id').open('wb') as instance, (self.path/'app.log').open('wb') as log, \
                (self.path/'app-stderr.log').open('wb') as error:
            command = [str(self.fixture/'flatpak-tools/usr/bin/flatpak'), 'run', '--user', '--branch=test',
                       f'--instance-id-fd={instance.fileno()}', '--command=/usr/bin/python3.11',
                       self.app_id, '-c', probe]
            self.app = subprocess.Popen(self.in_session_namespace(command), env=dict(os.environ, **environment),
                stdin=subprocess.PIPE, stdout=log, stderr=error, start_new_session=True,
                pass_fds=(*self.namespace_fds, instance.fileno()))
        self.processes.append(self.app)

    def instance(self, text):
        metadata = configparser.ConfigParser(interpolation=None)
        metadata.read_string(text)
        identity = metadata['Instance']['instance-id']
        assert identity and identity.isascii() and identity.isdecimal()
        assert identity == (self.path/'instance-id').read_text().strip()
        assert metadata['Application']['name'] == self.app_id
        state = Path(self.session['runtime'])/'.flatpak'/identity/'bwrapinfo.json'
        pid = json.loads(state.read_text()).get('child-pid')
        assert type(pid) is int and pid > 0
        return dict(instance=identity, pid=pid)
