"""ScreenCast sessions served to the supervised XDG Desktop Portal frontend."""
import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
import socket
import sys

from dbus_next import Message, Variant

from screencast_capture import MONITOR, WINDOW, ScreencastCapture
from screencast_runtime import environment, verify

INTERFACE = 'org.freedesktop.impl.portal.ScreenCast'
SESSION_INTERFACE = 'org.freedesktop.impl.portal.Session'
OBJECT = '/org/freedesktop/portal/desktop'
METHODS = {'CreateSession': 'oosa{sv}', 'SelectSources': 'oosa{sv}', 'Start': 'oossa{sv}'}
PROPERTIES = {'version': Variant('u', 4), 'AvailableSourceTypes': Variant('u', MONITOR | WINDOW),
              'AvailableCursorModes': Variant('u', 1)}
XML = f'<interface name="{INTERFACE}">' + ''.join(
    f'<method name="{method}">' + ''.join(f'<arg type="{item}" direction="in"/>' for item in signature[:-5])
    + '<arg type="a{sv}" direction="in"/><arg type="u" direction="out"/><arg type="a{sv}" direction="out"/></method>'
    for method, signature in METHODS.items()
) + ''.join(f'<property name="{name}" type="u" access="read"/>' for name in PROPERTIES) + '</interface>'
SESSION_XML = (f'<node><interface name="{SESSION_INTERFACE}"><method name="Close"/><signal name="Closed"/>'
               '<property name="version" type="u" access="read"/></interface></node>')
MAX_SESSIONS = 32


def path_owner(path, kind):
    if len(path) > 1024:
        return None
    prefix = f'{OBJECT}/{kind}/'
    if path.startswith(prefix):
        return re.fullmatch(r'([0-9]+_[0-9]+)/[A-Za-z0-9_]+', path[len(prefix):])
    return None


async def stop(process):
    if process is not None and process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


@dataclass
class Session:
    path: str
    sender: str
    app: str
    source_types: int = 0
    request: str | None = None
    task: asyncio.Task | None = None
    closing: bool = False
    finishing: bool = False


class ScreenCast:
    def __init__(self, backend, fd, directory, frontend):
        self.backend = backend
        self.capture = ScreencastCapture(socket.socket(fileno=fd))
        self.frontend = frontend.resolve(strict=True)
        self.directory = directory
        self.runtime = verify()
        self.media_env = environment(backend.environment, self.runtime, directory)
        self.sessions = {}
        self.active = None
        self.starting = None

    def response(self, message, status, result=None):
        self.backend.bus.send(Message.new_method_return(message, 'ua{sv}', [status, result or {}]))

    def owns_request(self, path):
        return self.request_session(path) is not None

    def request_session(self, path):
        return next((session for session in (self.active, self.starting)
                     if session is not None and not session.closing and session.request == path), None)

    def retire(self, session):
        self.forget(session)
        if not session.closing:
            session.closing = True
            if session.task is not None and not session.finishing:
                session.task.cancel()

    def forget(self, session):
        if self.sessions.get(session.path) is session:
            del self.sessions[session.path]

    async def close_request(self, message):
        session = self.request_session(message.path)
        if session is not None and session.sender == message.sender:
            self.retire(session)
            await self.wait_for_close(session)

    async def wait_for_close(self, session):
        if session.task is not None:
            await asyncio.gather(asyncio.shield(session.task), return_exceptions=True)

    def owner_gone(self, sender):
        for session in list(self.sessions.values()):
            if session.sender == sender:
                self.retire(session)
                if session.task is not None:
                    self.backend.spawn(self.wait_for_close(session))

    async def close(self):
        for session in list(self.sessions.values()):
            self.retire(session)
        for session in (self.active, self.starting):
            if session is not None:
                await self.wait_for_close(session)
        self.capture.channel.close()

    def session_properties(self, message):
        if message.member == 'GetAll' and message.body == [SESSION_INTERFACE]:
            return Message.new_method_return(message, 'a{sv}', [{'version': Variant('u', 1)}])
        if message.member == 'Get' and message.body == [SESSION_INTERFACE, 'version']:
            return Message.new_method_return(message, 'v', [Variant('u', 1)])
        return None

    async def request(self, message):
        if message.interface == SESSION_INTERFACE:
            session = self.sessions.get(message.path)
            if session is not None and session.sender == message.sender:
                self.retire(session)
                await self.wait_for_close(session)
            self.backend.bus.send(Message.new_method_return(message))
            return

        request, path, app = message.body[:3]
        caller = path_owner(path, 'session')
        owner = path_owner(request, 'request')
        if (self.backend.stopping or caller is None or owner is None
                or caller[1] != owner[1] or len(app) > 256):
            self.response(message, 2)
            return
        if message.member == 'CreateSession':
            if path in self.sessions or len(self.sessions) >= MAX_SESSIONS:
                self.response(message, 2)
            else:
                self.sessions[path] = Session(path, message.sender, app)
                self.response(message, 0)
            return
        session = self.sessions.get(path)
        if session is None or (session.sender, session.app) != (message.sender, app) or session.task is not None:
            self.response(message, 2)
            return
        if message.member == 'SelectSources':
            options = message.body[-1]
            types = options.get('types', Variant('u', MONITOR))
            cursor = options.get('cursor_mode', Variant('u', 1))
            supported = types.value & (MONITOR | WINDOW) if types.signature == 'u' else 0
            if session.source_types or not supported or cursor != Variant('u', 1):
                self.response(message, 2)
            else:
                session.source_types = supported
                self.response(message, 0)
        elif session.source_types and self.starting is None and (
                self.active is None or self.active.closing or self.active.finishing):
            previous = self.active
            if previous is None:
                self.active = session
            else:
                self.starting = session
            session.request = request
            # Backend.request already owns a task for this D-Bus method. Enter
            # serve_session before cancellation can arrive for its Request.
            session.task = asyncio.current_task()
            await self.serve_session(session, message, previous)
        else:
            self.response(message, 2)

    async def serve_session(self, session, message, previous):
        grant = publisher = daemon = None
        frontend_fd = None
        loop = asyncio.get_running_loop()
        started = False
        status = 2
        binary = self.runtime/'bin/publish'
        try:
            if previous is not None:
                # Keep the old graph reserved until its child processes exit.
                # Canceling the successor must leave that cleanup running.
                await asyncio.shield(previous.task)
                if self.backend.stopping or self.active is not None:
                    return
                self.starting = None
                self.active = session
            pid = await self.backend.caller_pid(session.sender)
            if pid is None:
                raise OSError('The frontend exited')
            frontend_fd = os.pidfd_open(pid)
            if not self.frontend.samefile(f'/proc/{pid}/exe'):
                raise OSError('The ScreenCast frontend process changed')

            def frontend_exited():
                loop.remove_reader(frontend_fd)
                self.retire(session)

            # Keep the process lifetime independent of D-Bus owner delivery.
            loop.add_reader(frontend_fd, frontend_exited)
            if await self.backend.caller_pid(session.sender) != pid:
                raise OSError('The ScreenCast frontend connection ended')
            grant = await self.capture.review(self.backend.environment, session.app, session.source_types)
            if grant is None:
                status = 1
                return
            media_env = dict(self.media_env, LUMA_CAST_FRONTEND_PID=str(pid),
                             LUMA_CAST_FRONTEND_EXE=str(self.frontend), LUMA_CAST_PUBLISHER_EXE=str(binary))
            subprocess = ('/usr/bin/setpriv', '--pdeathsig', 'TERM')
            daemon = await asyncio.create_subprocess_exec(
                *subprocess, str(self.runtime/'usr/bin/pipewire'), '-c', 'portal-pipewire.conf',
                env=media_env, stdout=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(5):
                while not (self.directory/'luma-screencast').is_socket():
                    if daemon.returncode is not None:
                        raise OSError('The private PipeWire server exited')
                    await asyncio.sleep(.01)
            channel, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with channel, peer:
                publisher = await asyncio.create_subprocess_exec(
                    *subprocess, str(binary), str(peer.fileno()), *map(str, grant.size), '--portal', env=self.media_env,
                    pass_fds=(peer.fileno(),), stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
                peer.close()
                node = await asyncio.wait_for(publisher.stdout.readline(), 5)
                if not node.strip().isdigit():
                    raise OSError('The video node did not start')
                grant.check_active()
                properties = {'source_type': Variant('u', grant.source_type),
                              'size': Variant('(ii)', list(grant.logical_size))}
                if grant.source_type == MONITOR:
                    properties['position'] = Variant('(ii)', list(grant.position))
                streams = [[int(node), properties]]
                started = True
                session.request = None
                self.response(message, 0, {'streams': Variant('a(ua{sv})', streams)})
                await grant.publish(channel)
        except asyncio.CancelledError:
            status = 1
        except (OSError, ValueError) as error:
            print(f'ScreenCast session ended: {error}', file=sys.stderr, flush=True)
        finally:
            session.finishing = True
            if frontend_fd is not None:
                loop.remove_reader(frontend_fd)
                os.close(frontend_fd)
            if grant is not None:
                grant.close()
            await asyncio.gather(stop(publisher), stop(daemon))
            self.forget(session)
            if self.active is session:
                self.active = None
            if self.starting is session:
                self.starting = None
            if not started:
                self.response(message, status)
            elif not session.closing:
                self.backend.bus.send(Message.new_signal(session.path, SESSION_INTERFACE, 'Closed'))
