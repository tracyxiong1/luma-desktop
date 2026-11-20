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


@dataclass(frozen=True)
class BusInvocation:
    command: tuple
    name: str
    owner: str
    pid: int
    start: str
    deadline: float

    def check_owner(self):
        if (bus_call(self.command, self.deadline, DAEMON, 'GetNameOwner', 's', self.name) != ['s', self.owner]
                or process_start(self.pid) != self.start):
            raise BusOwnerChanged('The D-Bus application changed during activation. Choose it again.')

    def deliver(self, content=None, desktop_action='', activation_token=None, x11_startup_id=None,
                *, authorize=None, check_request=None):
        self.check_owner()
        target = (self.owner, '/'+self.name.replace('.', '/').replace('-', '_'), 'org.freedesktop.Application')
        strings = [(key, value) for key, value in (('activation-token', activation_token),
                                                  ('desktop-startup-id', x11_startup_id)) if value]
        platform = (str(len(strings)), *(part for key, value in strings for part in (key, 's', value)))
        if content is not None:
            if authorize is not None:
                check_files(content)
                authorize()
                self.check_owner()
            check_files(content)
            if check_request is not None:
                check_request()
            uris = content.uris
            bus_call(self.command, self.deadline, target, 'Open', 'asa{sv}', str(len(uris)), *uris, *platform)
        elif desktop_action:
            bus_call(self.command, self.deadline, target, 'ActivateAction', 'sava{sv}', desktop_action, '0', *platform)
        else:
            bus_call(self.command, self.deadline, target, 'Activate', 'a{sv}', *platform)
        self.check_owner()
        return self.owner, self.pid, self.start


def bus_call(command, deadline, target, member, *args):
    executable, address = command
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


def check_files(content):
    try:
        content.validate_files()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise EntryError('The selected application content is no longer available') from error
    except OSError as error:
        raise EntryError('Could not read the selected application content') from error


def prepare_activation(command, name, expected_owner=None, content=None, *, deadline=None):
    deadline = time.monotonic() + CALL_TIMEOUT if deadline is None else deadline

    def call(target, member, *args):
        return bus_call(command, deadline, target, member, *args)

    owned = call(DAEMON, 'NameHasOwner', 's', name)
    if expected_owner is not None and owned != ['b', 'true']:
        raise BusOwnerChanged('The D-Bus application closed. Choose it again to start it.')
    if expected_owner is None and owned == ['b', 'false']:
        if content is not None:
            check_files(content)
        call(DAEMON, 'StartServiceByName', 'su', name, '0')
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
    return BusInvocation(command, name, owner, pid, start, deadline)


def activate(command, name, expected_owner=None, content=None, desktop_action='', activation_token=None,
             x11_startup_id=None):
    invocation = prepare_activation(command, name, expected_owner, content)
    return invocation.deliver(content, desktop_action, activation_token, x11_startup_id)
