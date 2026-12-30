"""Optional, read-only AT-SPI identities for the active session Chromium.

No Name, Text, Value, attributes, cache dump or debugging connection. Never
activate a service. Missing or ambiguous information leaves the visual fallback.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import socket
import sys

from portal_runtime import verify

ROOT = '/org/a11y/atspi/accessible/root'
ACCESSIBLE = 'org.a11y.atspi.Accessible'
DBUS = 'org.freedesktop.DBus'
# Playwright's synchronous driver owns the calling thread's asyncio loop.
_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix='browser-context')
FOCUSED, MODAL, SELECTED, SHOWING = 12, 16, 23, 25
PAGE_TAB, DOCUMENT_WEB = 37, 95
ROLES = {7: 'checkbox', 11: 'combo_box', 16: 'dialog', 37: 'tab', 40: 'password',
         43: 'button', 44: 'radio', 61: 'text', 79: 'entry', 88: 'link', 95: 'document'}


@lru_cache(maxsize=1)
def dbus_client():
    # Bind only the pinned portal dependency, without changing import searches
    # for unrelated modules in the viewer or its browser driver.
    spec = spec_from_file_location('_luma_browser_dbus', verify()/'dbus_next/__init__.py')
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    try:
        spec.loader.exec_module(package)
    except BaseException:
        del sys.modules[spec.name]
        raise

    class BrowserBus(package.aio.MessageBus):
        # dbus-next 0.2.3 connects synchronously before setting nonblocking
        # mode. For the session Unix socket, fail fast on a full listen queue.
        def _setup_socket(self):
            (transport, options), = self._bus_address
            if transport != 'unix' or set(options) != {'path'}:
                raise ValueError('Expected the session accessibility socket')
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_NONBLOCK)
            try:
                self._sock.connect(options['path'])
                self._fd = self._sock.fileno()
                self._stream = self._sock.makefile('rwb')
            except OSError:
                self._sock.close()
                raise

        async def _auth_readline(self):
            # The pinned reader otherwise retries EOF without yielding, so
            # neither asyncio's deadline nor interpreter shutdown can stop it.
            line = bytearray()
            while not line.endswith(b'\r\n'):
                chunk = await self._loop.sock_recv(self._sock, 256)
                if not chunk:
                    raise EOFError
                line.extend(chunk)
                if len(line) > 4096:
                    raise ValueError('Oversized accessibility bus response')
            return line[:-2].decode()

        def close(self):
            self.disconnect()
            self._stream.close()
            self._sock.close()

    return package, BrowserBus


def match_rule(state, role):
    # AT-SPI Collection.MatchRule uses signed 32-bit words for both bitsets.
    roles = [0] * 4
    if role:
        word, bit = divmod(role, 32)
        roles[word] = -(1 << 31) if bit == 31 else 1 << bit
    all_of, any_of = 1, 2
    return [[1 << state, 0], all_of, {}, all_of, roles, any_of if role else all_of, [], all_of, False]


async def project(call, pid):
    apps = await call('org.a11y.atspi.Registry', ROOT, ACCESSIBLE, 'GetChildren', 'a(so)')
    if len(apps) > 64:
        return {}

    async def owner(name):
        return await call(DBUS, '/org/freedesktop/DBus', DBUS, 'GetConnectionUnixProcessID',
                          'u', 's', [name])

    candidates = [name for name, path in apps if path == ROOT and re.fullmatch(r':1\.[0-9]+', name)]
    pids = await asyncio.gather(*map(owner, candidates))
    app, = [name for name, process in zip(candidates, pids) if process == pid]

    def paths(items):
        for name, path in items:
            if name != app or not re.fullmatch(r'/org/a11y/atspi/accessible/[0-9]+', path):
                raise ValueError('Unexpected accessibility reference')
        return [path for _, path in items]

    async def matches(node, state, role=None, limit=2):
        items = await call(app, node, 'org.a11y.atspi.Collection', 'GetMatches', 'a(so)',
                           '(aiia{ss}iaiiasib)uib', [match_rule(state, role), 1, limit, True])
        return paths(items)

    # Chromium also publishes auxiliary frames with their own focused nodes.
    # Scope the query to the sole frame containing a selected browser tab.
    frames = paths(await call(app, ROOT, ACCESSIBLE, 'GetChildren', 'a(so)'))
    if len(frames) > 16:
        return {}
    selected = await asyncio.gather(*(matches(frame, SELECTED, PAGE_TAB) for frame in frames))
    (frame, tab), = [(frame, tab) for frame, tabs in zip(frames, selected) for tab in tabs]

    def frame_state():
        return asyncio.gather(matches(frame, FOCUSED, limit=8), matches(frame, MODAL),
                              matches(frame, SHOWING, DOCUMENT_WEB))

    focus, modal, documents = await frame_state()
    if len(focus) >= 8 or len(modal) > 1:
        return {}
    document = documents[0] if len(documents) == 1 else None
    # On the new tab page both the browser entry and nested web documents
    # report focus. A sole non-document control is unambiguous.
    roles = await asyncio.gather(*(call(app, node, ACCESSIBLE, 'GetRole', 'u') for node in focus))
    controls = [(node, role) for node, role in zip(focus, roles) if role != DOCUMENT_WEB or len(focus) == 1]
    field, role = controls[0] if len(controls) == 1 else (None, None)
    # The same tab can navigate, change focus or replace a dialog while
    # GetRole is outstanding. Compare object paths before reducing to roles.
    current, selected = await asyncio.gather(frame_state(), matches(frame, SELECTED, PAGE_TAB))
    if selected != [tab] or current != [focus, modal, documents]:
        return {}

    def identity(path):
        return app + '/' + path.rsplit('/', 1)[1] if path else None

    return dict(kind='browser', tab=identity(tab), document=identity(document),
                field=identity(field), focus=ROLES.get(role),
                modal='dialog' if modal else None)


async def query(address, pid):
    dbus, BrowserBus = dbus_client()
    bus = BrowserBus(bus_address=address)

    async def call(destination, path, interface, member, expected, signature='', body=None):
        reply = await bus.call(dbus.Message(destination=destination, path=path, interface=interface,
                                            member=member, signature=signature, body=body or [],
                                            flags=dbus.MessageFlag.NO_AUTOSTART))
        if reply.message_type != dbus.MessageType.METHOD_RETURN or reply.signature != expected:
            raise ValueError('Accessibility state unavailable')
        return reply.body[0]

    try:
        await bus.connect()
        return await project(call, pid)
    except (dbus.AuthError, dbus.DBusError):
        return {}
    finally:
        bus.close()


def read_browser(address, pid):
    return asyncio.run(asyncio.wait_for(query(address, pid), .25))


def context(directory, active):
    if (not active or not active.get('active') or active.get('blocked_by') or not active.get('pid')
            or active.get('app_id') not in ('chromium', 'chromium-browser', 'google-chrome', 'org.chromium.Chromium')):
        return {}
    try:
        session = json.loads((directory/'session.json').read_bytes())
        if session.get('collaboration_browser') is not True or session['remote']['collaboration'] is not True:
            return {}
        # Never fall back to the host bus or an unrelated Chromium instance.
        runtime = Path(session['runtime'])
        if (session['dbus_address'] != f'unix:path={runtime}/bus'
                or not re.fullmatch(r'/[a-zA-Z0-9._/-]+', str(runtime))
                or not runtime.name.startswith(f'luma-{os.getuid()}-')
                or runtime.stat().st_uid != os.getuid() or runtime.stat().st_mode & 0o077):
            return {}
        address, = (runtime/'at-spi').glob('bus_*')
        if (not address.is_socket() or address.resolve() != address
                or not re.fullmatch(r'bus_[0-9]*', address.name)):
            return {}
        launches = json.loads((directory/'application-service-state.json').read_bytes())['launches']
        owners = [row for row in launches if row['desktop_id'] == 'org.luma.Chromium.desktop'
                  and row['pid'] == active['pid'] and row['window_ids'] == [active['id']]
                  and row['instance_generation'] == active['launch_instance_generation']]
        if len(owners) != 1:
            return {}
        return _reader.submit(read_browser, f'unix:path={address}', active['pid']).result(timeout=.4)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, ImportError, EOFError):
        return {}
