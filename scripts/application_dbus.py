"""Call a desktop entry on the original private session bus."""
from dataclasses import dataclass
import json
import os
import re
import shlex
import shutil
import subprocess
import time

from application_model import process_start
from desktop_catalog import EntryError

DAEMON = ('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus')
CALL_TIMEOUT = 3.0


def bus_command(environment):
    executable = shutil.which('busctl', path=environment.get('PATH', os.defpath))
    address = environment.get('DBUS_SESSION_BUS_ADDRESS', '')
    runtime = environment.get('XDG_RUNTIME_DIR')
    if not executable or not runtime or address != 'unix:path='+os.path.join(runtime, 'bus'):
        raise EntryError('D-Bus activation requires the private Luma session bus')
    return executable, address


class BusOwnerChanged(EntryError):
    pass


@dataclass
class BusProcess:
    identity: object
    owner: str
    closed: bool = False
    disconnected: bool = False

    @property
    def pid(self):
        return self.identity.pid

    def poll(self):
        return None if not self.disconnected and self.identity.live() else 0


def activate(command, name, expected_owner=None, content=None, desktop_action='', activation_token=None,
             x11_startup_id=None):
    executable, address = command
    deadline = time.monotonic()+CALL_TIMEOUT

    def call(target, member, *args):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise EntryError('The D-Bus application did not respond in time')
        try:
            reply = subprocess.run([executable, '--address='+address, '--timeout='+str(remaining),
                                    'call', *target, member, *args], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=remaining, check=True)
        except subprocess.TimeoutExpired as error:
            raise EntryError('The D-Bus application did not respond in time') from error
        except subprocess.CalledProcessError as error:
            detail = ' '.join(error.stderr.split())
            raise EntryError('D-Bus activation failed. '+detail.encode()[:176].decode(errors='ignore')) from error
        return shlex.split(reply.stdout)

    def check_files():
        try:
            content.validate_files()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise EntryError('The selected application content is no longer available') from error
        except OSError as error:
            raise EntryError('Could not read the selected application content') from error

    if expected_owner is None:
        if call(DAEMON, 'NameHasOwner', 's', name) == ['b', 'false']:
            if content is not None:
                check_files()
            call(DAEMON, 'StartServiceByName', 'su', name, '0')
    else:
        if call(DAEMON, 'NameHasOwner', 's', name) != ['b', 'true']:
            raise BusOwnerChanged('The D-Bus application closed. Choose it again to start it.')
    owner = call(DAEMON, 'GetNameOwner', 's', name)
    if len(owner) != 2 or owner[0] != 's' or not re.fullmatch(r':[0-9]+\.[0-9]+', owner[1]):
        raise EntryError('D-Bus returned an invalid application owner')
    owner = owner[1]
    if expected_owner is not None and owner != expected_owner:
        raise BusOwnerChanged('The D-Bus application changed owners. Choose it again.')
    pid = call(DAEMON, 'GetConnectionUnixProcessID', 's', owner)
    if len(pid) != 2 or pid[0] != 'u' or not pid[1].isascii() or not pid[1].isdigit():
        raise EntryError('D-Bus returned an invalid application process')
    pid = int(pid[1])
    start = process_start(pid)
    if not start or call(DAEMON, 'GetConnectionUnixUser', 's', owner) != ['u', str(os.getuid())]:
        raise EntryError('Cannot verify the D-Bus application process')
    target = (owner, '/'+name.replace('.', '/').replace('-', '_'), 'org.freedesktop.Application')
    if call(DAEMON, 'GetNameOwner', 's', name) != ['s', owner]:
        raise BusOwnerChanged('The D-Bus application changed owners. Choose it again.')
    strings = [(key, value) for key, value in (('activation-token', activation_token),
                                              ('desktop-startup-id', x11_startup_id)) if value]
    platform = (str(len(strings)), *(part for key, value in strings for part in (key, 's', value)))
    if content is not None:
        check_files()
        uris = content.uris
        call(target, 'Open', 'asa{sv}', str(len(uris)), *uris, *platform)
    elif desktop_action:
        call(target, 'ActivateAction', 'sava{sv}', desktop_action, '0', *platform)
    else:
        call(target, 'Activate', 'a{sv}', *platform)
    if call(DAEMON, 'GetNameOwner', 's', name) != ['s', owner] or process_start(pid) != start:
        raise BusOwnerChanged('The D-Bus application changed during activation. Choose it again.')
    return owner, pid, start
