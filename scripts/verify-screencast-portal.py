#!/usr/bin/env python3
"""Exercise a real application's ScreenCast session through the standard portal."""
import argparse
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
from uuid import uuid4

from control_client import ControlClient
from portal_frontend_build import verify as verify_frontend
from portal_runtime import verify as verify_bus
from screencast_runtime import ROOT, compile_client, digest, environment, extract_packages, verify
from validation import wait
from validation_remote import RemoteInput

sys.path.insert(0, str(verify_bus()))
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

SCREENSHOT = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
TRANSPORT = runpy.run_path(str(ROOT/'scripts/verify-screencast-transport.py'))
FRONTEND, BACKEND, OBJECT, REQUEST = (SCREENSHOT[key] for key in ('FRONTEND', 'BACKEND', 'OBJECT', 'REQUEST'))
SESSION = 'org.freedesktop.portal.Session'
INTERFACE = 'org.freedesktop.portal.ScreenCast'
PROMPT = 'org.luma.ScreencastConsent'


class Client(SCREENSHOT['PortalClient']):
    def __init__(self, bus):
        super().__init__(bus)
        self.closed = set()
        self.closed_event = asyncio.Event()

    def observe(self, message):
        if message.message_type == MessageType.SIGNAL and message.interface == SESSION and message.member == 'Closed':
            self.closed.add(message.path)
            self.closed_event.set()
        return super().observe(message)

    async def init(self):
        await super().init()
        rule = f"type='signal',sender='{FRONTEND}',interface='{SESSION}',member='Closed'"
        await self.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                        'AddMatch', 's', [rule])

    async def request(self, method, signature, body, **options):
        options['handle_token'] = Variant('s', 'cast_'+uuid4().hex)
        handle, = await self.call(FRONTEND, OBJECT, INTERFACE, method, signature+'a{sv}', [*body, options])
        return handle

    async def create(self):
        handle = await self.request('CreateSession', '', [], session_handle_token=Variant('s', 'cast_'+uuid4().hex))
        response, values = await self.response(handle)
        assert response == 0, (response, values)
        return values['session_handle'].value

    async def select(self, session, **options):
        handle = await self.request('SelectSources', 'o', [session], **options)
        return await self.response(handle)

    async def start(self, session):
        return await self.request('Start', 'os', [session, ''])

    async def remote(self, session, *, allowed):
        reply = await asyncio.wait_for(self.bus.call(Message(destination=FRONTEND, path=OBJECT,
            interface=INTERFACE, member='OpenPipeWireRemote', signature='oa{sv}', body=[session, {}])), 8)
        if not allowed:
            for fd in reply.unix_fds:
                os.close(fd)
            assert reply.message_type == MessageType.ERROR and not reply.unix_fds, reply.body
            return None
        assert reply.message_type == MessageType.METHOD_RETURN and reply.signature == 'h' and reply.body == [0], reply.body
        descriptor, = reply.unix_fds
        os.set_inheritable(descriptor, False)
        return descriptor

    async def wait_closed(self, session):
        async with asyncio.timeout(10):
            while session not in self.closed:
                await self.closed_event.wait()
                self.closed_event.clear()


async def exercise(desktop, base, work, runtime, result, record):
    session, control = desktop.session, desktop.control
    screen = desktop.state()['outputs'][0]
    dimensions = list(map(str, (screen['physical_width'], screen['physical_height'])))
    width, height = map(int, dimensions)
    media = Path(session['runtime'])/'screencast'
    pipe = media/'luma-screencast'
    base_env = environment(os.environ, runtime, media)
    bus, other_bus = [await MessageBus(bus_address=session['dbus_address'], negotiate_unix_fd=True).connect()
                      for _ in range(2)]
    connections = [bus, other_bus]
    client, other = Client(bus), Client(other_bus)

    def prompt():
        window = desktop.window(PROMPT)
        if window and window['active'] and window['id'] in control.request('metrics')['presented_windows']:
            return window

    def retired():
        wait(lambda: not pipe.exists() and not desktop.window(PROMPT), 'portal retires the prompt and media graph')

    async def approved(caller):
        share = await caller.create()
        assert await caller.select(share, types=Variant('u', 1), cursor_mode=Variant('u', 1)) == [0, {}]
        handle = await caller.start(share)
        wait(prompt, 'real consent was focused')
        assert not pipe.exists()
        desktop.send('key', 'Tab', 'space')
        code, details = await caller.response(handle)
        assert code == 0 and set(details) == {'streams'}, (code, details)
        (node, properties), = details['streams'].value
        expected_size = [screen['width'], screen['height']]
        assert properties['source_type'] == Variant('u', 1)
        assert properties['size'] == Variant('(ii)', expected_size), properties
        return share, node

    async def retire_fd(descriptor):
        poller = select.poll()
        poller.register(descriptor, select.POLLHUP | select.POLLERR)
        assert any(flags & select.POLLHUP for _, flags in await asyncio.to_thread(poller.poll, 5000))

    try:
        await client.init()
        await other.init()
        properties, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.DBus.Properties',
                                        'GetAll', 's', [INTERFACE])
        assert properties['version'].value == 4 and properties['AvailableSourceTypes'].value == 1
        assert properties['AvailableCursorModes'].value == 1
        await client.call(BACKEND, OBJECT, 'org.freedesktop.impl.portal.ScreenCast', 'CreateSession',
                          'oosa{sv}', [OBJECT+'/request/1_99/raw', OBJECT+'/session/1_99/raw', '', {}],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        record('the public frontend advertises monitor sharing and rejects direct backend calls')

        share = await client.create()
        await client.remote(share, allowed=False)
        await other.remote(share, allowed=False)
        assert await client.select(share) == [0, {}]
        handle = await client.start(share)
        wait(prompt, 'cancelable consent')
        desktop.send('key', 'Escape')
        assert await client.response(handle) == [1, {}]
        retired()
        record('canceling consent yields no connection and starts no media graph')

        share = await client.create()
        assert await client.select(share) == [0, {}]
        handle = await client.start(share)
        wait(prompt, 'closable pending consent')
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        retired()
        record('closing the public Request retires the pending consent')

        share, node = await approved(client)
        await other.remote(share, allowed=False)
        direct = subprocess.check_output([runtime/'usr/bin/pw-dump'], env=base_env, timeout=5)
        assert {item['type'] for item in json.loads(direct)} <= {'PipeWire:Interface:Core'}, direct
        record('another application and a direct socket connection cannot obtain the stream')

        with ExitStack() as stack:
            keep = await client.remote(share, allowed=True)
            stack.callback(os.close, keep)
            descriptor = await client.remote(share, allowed=True)
            try:
                log = stack.enter_context((base/'subscriber.log').open('wb'))
                process = subprocess.Popen([work/'probe', *dimensions, str(descriptor), str(node)],
                                           env=dict(base_env, PIPEWIRE_REMOTE='absent-host-socket'), pass_fds=(descriptor,),
                                           stdout=subprocess.PIPE, stderr=log, bufsize=0)
                stack.callback(TRANSPORT['retire'], process)
            finally:
                os.close(descriptor)

            line = TRANSPORT['line']
            assert line(process) == f'visible {node} luma-screencast'
            assert line(process).startswith('node ')
            first = line(process).split()
            assert first[:3] == ['frame', str(width*height*4), str(width*4)], first
            desktop.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
            wait(lambda: not desktop.window('org.luma.Probe'), 'original application is hidden by Show Desktop')
            for _ in range(48):
                second = line(process).split()
                assert second[:3] == first[:3], second
                if second[3] != first[3]:
                    break
            else:
                raise AssertionError('The live screen share did not show the changed desktop')
            result['received'] = [first, second]
            record('the approved descriptor exposes one source and delivers changing real pixels with automatic linking')
            await client.call(FRONTEND, share, SESSION, 'Close')
            await retire_fd(keep)
            retired()
            await client.remote(share, allowed=False)
            record('closing the public Session retires issued media connections')
            desktop.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
            wait(lambda: desktop.window('org.luma.Probe'), 'original application is visible again')

        share, _ = await approved(other)
        await client.remote(share, allowed=False)
        descriptor = await other.remote(share, allowed=True)
        try:
            other_bus.disconnect()
            connections.remove(other_bus)
            await other_bus.wait_for_disconnect()
            await retire_fd(descriptor)
            retired()
        finally:
            os.close(descriptor)
        record('the application disconnecting retires its graph and held media connection')

        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        frontend = session['portal_frontend_pid']
        try:
            with os.fdopen(os.pidfd_open(frontend), 'rb') as process:
                assert Path(f'/proc/{frontend}/exe').resolve(strict=True) == verify_frontend().resolve()
                signal.pidfd_send_signal(process.fileno(), signal.SIGKILL)
            await retire_fd(descriptor)
            retired()

            def recovered():
                current = json.loads((desktop.run/'session.json').read_text())
                return current['portal_status'] == 'running' and current['portal_frontend_pid'] != frontend

            wait(recovered, 'a replacement public portal is accepting requests', 15)
            await client.remote(share, allowed=False)
        finally:
            os.close(descriptor)
        record('frontend loss retires issued descriptors and recovery cannot reopen the old session')

        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        try:
            desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
            await client.wait_closed(share)
            wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the protected desktop is presented')
            await retire_fd(descriptor)
            retired()
        finally:
            os.close(descriptor)
        record('locking the session emits public Closed and retires the issued media connection')
    finally:
        for connection in connections:
            connection.disconnect()
            await connection.wait_for_disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    options = parser.parse_args()
    runtime = verify()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='screencast-portal-', dir=parent))
    print(base, flush=True)
    result = dict(passed=False, checks=[], remote_input=options.remote_input,
                  compositor_sha256=digest(ROOT/'target/release/luma-compositor'), runtime=runtime.name)
    helpers, lock = SCREENSHOT['HELPERS'], SCREENSHOT['LOCK']

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-screencast-sdk-', dir='/tmp') as temporary:
            work = Path(temporary)
            cache = work/'cache'
            cache.mkdir()
            extract_packages(work/'sdk', cache, sdk_only=True)
            compile_client(ROOT/'tests/clients/screencast_frames.c', work/'probe', work/'sdk')
            executable, _ = lock['build_fixture'](work)
            commands, home, live = work/'commands', base/'home', base/'live'
            commands.mkdir()
            home.mkdir(mode=0o700)
            locker = work/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(executable), str(commands)])+'\n')
            locker.chmod(0o700)
            with helpers['launch'](live, home, None, remote=options.remote_input,
                                   extra_args=['--profile', 'release', '--with-screen-cast',
                                               '--session-locker', str(locker)]) as (_, session):
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, live, control) if options.remote_input else None
                    try:
                        desktop = helpers['Desktop'](live, session, control, remote)
                        asyncio.run(exercise(desktop, base, work, runtime, result, record))
                    finally:
                        if remote:
                            remote.close(control)
            assert not Path(session['runtime']).exists()
            result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
