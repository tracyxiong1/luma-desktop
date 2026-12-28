#!/usr/bin/env python3
"""Exercise a real application's ScreenCast session through the standard portal."""
import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager, closing, suppress
from hashlib import sha256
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
import time
from uuid import uuid4

from PIL import Image, ImageDraw

from application_model import install_fixture_entry
from capture import capture as capture_x11
from control_client import ControlClient
from portal_frontend_build import verify as verify_frontend
from portal_runtime import verify as verify_bus
from screencast_runtime import ROOT, compile_client, digest, environment, extract_packages, verify
from session_profile import SessionProfile
from validation import (chooser_libraries, focus_control_center, record_bundle_seal,
                        supervised_shell_entry, upstream_qt_mappings, wait)
from validation_remote import RemoteInput
from validation_screencast import add_bundle_arguments, select_bundle

sys.path.insert(0, str(verify_bus()))
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

SCREENSHOT = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
TRANSPORT = runpy.run_path(str(ROOT/'scripts/verify-screencast-transport.py'))
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
FRONTEND, BACKEND, OBJECT, REQUEST = (SCREENSHOT[key] for key in ('FRONTEND', 'BACKEND', 'OBJECT', 'REQUEST'))
SESSION = 'org.freedesktop.portal.Session'
INTERFACE = 'org.freedesktop.portal.ScreenCast'
PROMPT = 'org.luma.ScreencastConsent'
MONITOR_COLORS = (((41, 95, 157), (185, 126, 48)), ((172, 44, 113), (55, 147, 105)))
WINDOW_TARGET = 'org.luma.CastTarget'
WINDOW_COVER = 'org.luma.CastCover'
WINDOW_TARGET_TITLE = 'Quarterly planning and budget review archive meeting — approved'
WINDOW_COVER_TITLE = 'Quarterly planning and budget review archive meeting — draft'
WINDOW_START_COLOR = '#a62359'
WINDOW_UPDATED_COLOR = '#2bb865'
WINDOW_COVER_COLOR = '#294dcc'


def open_sharing_controls(desk):
    def panel():
        return SCREENSHOT['HELPERS']['read'](desk.run/'shell-state.json').get('top_panel', {})

    desk.send('key', 'Super_L+F2')
    wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'the top bar receives keyboard focus')
    focus_control_center(desk.send, panel)
    desk.send('key', 'Down')
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'the Controls popup is focused')


def choose_share_source(desk, index):
    desk.send('key', 'Shift_L+Tab', 'space', 'Home', *(['Down'] * index), 'Return', 'Tab')


async def confirm_requires_choice(desk, client, handle, pipe):
    window = desk.window(PROMPT)
    desk.click(window, dict(x=window['width']-42, y=window['height']-40, width=4, height=4))
    await asyncio.sleep(.3)
    assert desk.window(PROMPT) and handle not in client.replies and not pipe.exists(), (
        'an unselected chooser submitted a source', client.replies.get(handle))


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
    tokens = json.loads((ROOT/'ui/tokens.json').read_text())
    indicator_color = tuple(bytes.fromhex(tokens['colors']['light']['errorStrong'][1:]))
    media = Path(session['runtime'])/'screencast'
    pipe = media/'luma-screencast'
    base_env = environment(os.environ, runtime, media)
    product_root = runtime.parents[2]
    bus, other_bus = [await MessageBus(bus_address=session['dbus_address'], negotiate_unix_fd=True).connect()
                      for _ in range(2)]
    connections = [bus, other_bus]
    client, other = Client(bus), Client(other_bus)

    def prompt():
        window = desktop.window(PROMPT)
        if window and window['active'] and window['id'] in control.request('metrics')['presented_windows']:
            return window

    def indicator():
        return next((w for w in desktop.state()['windows'] if w.get('shell_panel') == 'screen_sharing'
                     and w['visible'] and w['buffer']), None)

    def visible_indicator():
        window = indicator()
        if window:
            scale = screen['scale']
            offset = window['geometry_offset']
            point = (round((window['x']-offset['x']+16)*scale),
                     round((window['y']-offset['y']+20)*scale))
            image = capture_x11(session['display'], session['xauthority'], None, session['host_window'])
            if image.getpixel(point) == indicator_color:
                return window

    def retired():
        wait(lambda: not pipe.exists() and not desktop.window(PROMPT) and not indicator(),
             'portal retires the prompt, indicator and media graph')

    async def approved(caller):
        share = await caller.create()
        assert await caller.select(share, types=Variant('u', 1), cursor_mode=Variant('u', 1)) == [0, {}]
        handle = await caller.start(share)
        return share, await approve_started(caller, handle)

    async def approve_started(caller, handle):
        wait(prompt, 'real consent was focused')
        assert not pipe.exists() and not indicator()
        desktop.send('key', 'Tab', 'space')
        code, details = await caller.response(handle)
        assert code == 0 and set(details) == {'streams'}, (code, details)
        (node, properties), = details['streams'].value
        expected_size = [screen['width'], screen['height']]
        assert properties['source_type'] == Variant('u', 1)
        assert properties['size'] == Variant('(ii)', expected_size), properties
        return node

    async def retire_fd(descriptor):
        poller = select.poll()
        poller.register(descriptor, select.POLLHUP | select.POLLERR)
        assert any(flags & select.POLLHUP for _, flags in await asyncio.to_thread(poller.poll, 5000))

    @asynccontextmanager
    async def closing_with_publisher_held(share):
        backend = Path('/proc', str(session['portal_backend_pid']))
        children = (backend/'task'/backend.name/'children').read_text().split()
        publisher, = (int(pid) for pid in children if (Path('/proc', pid, 'exe')).resolve() == runtime/'bin/publish')
        descriptor = os.pidfd_open(publisher)
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
            closing_share = asyncio.create_task(client.call(FRONTEND, share, SESSION, 'Close'))
            try:
                await asyncio.to_thread(wait, lambda: not indicator(),
                                        'closing share loses its indicator while the publisher is stopped', 1.5)
                yield
            finally:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                await closing_share
        finally:
            os.close(descriptor)

    async def selected_share(caller):
        share = await caller.create()
        assert await caller.select(share) == [0, {}]
        return share

    async def assert_waiting_for_close(start, label):
        await asyncio.sleep(.12)
        value = client.replies[start][0] if start in client.replies else None
        result.setdefault('handoff_response_during_close', {})[label] = value
        assert value is None, client.replies.get(start)
        assert not desktop.window(PROMPT), 'a follow-up consent appeared during teardown'

    async def handoff():
        share, _ = await approved(client)
        with closing(os.fdopen(await client.remote(share, allowed=True), 'rb')) as previous:
            competing = await selected_share(other)
            competing_start = await other.start(competing)
            assert (await other.response(competing_start))[0] == 2
            assert indicator() and not desktop.window(PROMPT)
            record('a live share keeps exclusive use of the media graph')

            following = await selected_share(client)
            competing = await selected_share(other)
            async with closing_with_publisher_held(share):
                next_start = await client.start(following)
                await assert_waiting_for_close(next_start, 'following')
                competing_start = await other.start(competing)
                assert (await other.response(competing_start))[0] == 2
                record('the portal reserves at most one follow-up Start during teardown')
            await retire_fd(previous.fileno())
            await client.remote(share, allowed=False)
            await approve_started(client, next_start)
            with closing(os.fdopen(await client.remote(following, allowed=True), 'rb')) as replacement:
                await client.call(FRONTEND, following, SESSION, 'Close')
                await retire_fd(replacement.fileno())
            retired()
            record('a follow-up Start waits for the previous media graph to close, then requires new consent')

        share, _ = await approved(client)
        following = await selected_share(client)
        async with closing_with_publisher_held(share):
            next_start = await client.start(following)
            await assert_waiting_for_close(next_start, 'canceled')
            await client.call(FRONTEND, next_start, REQUEST, 'Close')
            assert not desktop.window(PROMPT)
        await asyncio.sleep(.12)
        retired()
        await client.remote(following, allowed=False)
        share, _ = await approved(client)
        await client.call(FRONTEND, share, SESSION, 'Close')
        retired()
        record('closing a queued Request cancels its consent and allows a fresh Start')

    async def stop_frontend(frontend, key):
        evidence = result[key] = dict(pid=frontend, blocked_notice=result['frontend_owner_fault'])
        notice = base/'withheld-frontend-owner.json'
        previous = notice.read_bytes() if notice.exists() else None
        with os.fdopen(os.pidfd_open(frontend), 'rb') as process:
            expected = Path(result['frontend_executable'])
            assert Path(f'/proc/{frontend}/exe').resolve(strict=True) == expected
            poller = select.poll()
            poller.register(process.fileno(), select.POLLIN)
            started = time.monotonic()
            signal.pidfd_send_signal(process.fileno(), signal.SIGKILL)
            assert any(flags & select.POLLIN for _, flags in await asyncio.to_thread(poller.poll, 5000))
        evidence['process_exited'] = True
        if result['frontend_owner_fault']:
            observed = wait(lambda: data if notice.exists() and (data := notice.read_bytes()) != previous else None,
                            'the original frontend owner notification was delivered to the test hook')
            evidence['withheld'] = json.loads(observed)
            assert evidence['withheld']['backend_pid'] == session['portal_backend_pid']
        return started, evidence

    def replacement_frontend(previous):
        def recovered():
            current = json.loads((desktop.run/'session.json').read_text())
            if current['portal_status'] == 'running' and current['portal_frontend_pid'] != previous:
                return current['portal_frontend_pid']
        return wait(recovered, 'a replacement public portal is accepting requests', 15)

    async def stop_sharing(share, descriptor, banner):
        desktop.click(banner, dict(x=banner['width']-90, y=4, width=60, height=32))
        await client.wait_closed(share)
        await retire_fd(descriptor)
        retired()

    try:
        await client.init()
        await other.init()
        properties, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.DBus.Properties',
                                        'GetAll', 's', [INTERFACE])
        assert properties['version'].value == 4 and properties['AvailableSourceTypes'].value == 3
        assert properties['AvailableCursorModes'].value == 1
        await client.call(BACKEND, OBJECT, 'org.freedesktop.impl.portal.ScreenCast', 'CreateSession',
                          'oosa{sv}', [OBJECT+'/request/1_99/raw', OBJECT+'/session/1_99/raw', '', {}],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        record('the public frontend advertises monitor sharing and rejects direct backend calls')

        if result['handoff_only']:
            await handoff()
            return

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
        if 'installed_bundle' in result:
            backend = Path('/proc', str(session['portal_backend_pid']))
            children = (backend/'task'/backend.name/'children').read_text().split()
            executables = {Path('/proc', pid, 'exe').resolve(): Path('/proc', pid) for pid in children}
            daemon, publisher = runtime/'usr/bin/pipewire', runtime/'bin/publish'
            daemon_maps = (executables[daemon]/'maps').read_text()
            publisher_maps = (executables[publisher]/'maps').read_text()
            modules = runtime/'usr/lib/x86_64-linux-gnu/pipewire-0.3'
            access = modules/'libpipewire-module-luma-cast-access.so'
            library = product_root/'.local/portal-builds'
            assert str(access) in daemon_maps and str(library) in publisher_maps
            result['running_media_executables'] = [str(daemon), str(publisher)]
            result['running_media_access_module'] = str(access)
            record('the installed portal uses the bundled media binaries, access module and library')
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

        notes = wait(lambda: desktop.window('org.luma.Probe'), 'Notes is visible for fullscreen')
        titlebar = json.loads((desktop.run/'qt-ime.json').read_text())['chrome']['chrome']
        desktop.click(notes, titlebar['fullscreen'])
        wait(lambda: (notes := desktop.window('org.luma.Probe')) and notes['fullscreen'] and not notes['layout_pending'],
             'Notes fullscreen layout presented')
        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        try:
            banner = wait(visible_indicator, 'sharing indicator is visible over fullscreen')
            assert not any(w['visible'] and w.get('shell_panel') == 'menu_bar' for w in desktop.state()['windows'])
            generation = desktop.state()['screencast_generation']
            rejected = control.request('stop_screencast', generation=generation)
            assert rejected['status'] == 'rejected' and rejected['reason'] == 'shell_registration_required'
            assert visible_indicator()
            if not desktop.remote:
                capture_x11(session['display'], session['xauthority'], base/'sharing-indicator.png',
                            session['host_window'])
            await stop_sharing(share, descriptor, banner)
            assert desktop.window('org.luma.Probe')['fullscreen']
        finally:
            os.close(descriptor)
        record('the visible fullscreen indicator lets the user stop sharing and disconnects the media descriptor')

        share, _ = await approved(client)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted, \
                closing(Accessibility(session, desktop.run)) as a11y:
            wait(visible_indicator, 'the new fullscreen share is visible')
            open_sharing_controls(desktop)
            desktop.send('key', 'Tab')
            try:
                stop = a11y.node('Stop screen sharing', 'push button', focused=True)
            finally:
                result['sharing_controls'] = [
                    {key: item.get(key) for key in ('name', 'role', 'states', 'rect')}
                    for item in a11y.last if item.get('name') == 'Stop screen sharing'
                    or 'focused' in item.get('states', [])]
            assert stop['description'] == 'Super+F7', stop
            desktop.send('key', 'space')
            await client.wait_closed(share)
            await retire_fd(granted.fileno())
            retired()
        desktop.send('key', 'Escape')
        wait(lambda: (notes := desktop.window('org.luma.Probe')) and notes['fullscreen'] and notes['active'],
             'keyboard Stop returns focus to the original fullscreen window')
        record('keyboard Controls stops the active share from fullscreen and returns focus to the original app')

        share, _ = await approved(client)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            original = wait(lambda: (window := desktop.window('org.luma.Probe')) and window['active'] and window,
                            'the original fullscreen app is focused while sharing')
            desktop.send('keydown', 'Super_L', 'keydown', 'F7')
            try:
                await client.wait_closed(share)
                await retire_fd(granted.fileno())
                retired()
            finally:
                desktop.send('keyup', 'F7', 'keyup', 'Super_L')
            current = desktop.window('org.luma.Probe')
            assert current['id'] == original['id'] and current['fullscreen'] and current['active']
            wait(lambda: (keys := control.request('metrics')['system_keys'])['physical_keys'] == keys['consumed_keys'] == 0,
                 'both shortcut releases are drained without disturbing focus')
        record('Super+F7 stops the active display share without leaving the focused fullscreen window')

        desktop.send('key', 'F11')
        wait(lambda: (notes := desktop.window('org.luma.Probe')) and not notes['fullscreen'],
             'Notes exits fullscreen')

        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        try:
            desktop.send('key', 'Super_L+F9')
            wait(lambda: desktop.state().get('overview'), 'window overview opens during sharing')
            banner = wait(visible_indicator, 'sharing indicator is visible in window overview')
            await stop_sharing(share, descriptor, banner)
            assert desktop.state().get('overview')
        finally:
            os.close(descriptor)
        desktop.send('key', 'Escape')
        wait(lambda: not desktop.state().get('overview'), 'window overview closes')
        record('the sharing indicator remains visible and stops sharing from the window overview')

        for overview_key, scope in (('F9', 'workspace'), ('F10', 'application')):
            share, _ = await approved(client)
            with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
                original = desktop.window('org.luma.Probe')
                generation = desktop.state()['screencast_generation']
                desktop.send('keydown', 'Super_L', 'key', overview_key)
                try:
                    scene = wait(lambda: desktop.state().get('overview'), f'{scope} overview opens for keyboard stop')
                    desktop.send('key', 'F7')
                    assert desktop.state()['screencast_generation'] == generation
                finally:
                    desktop.send('keyup', 'Super_L')
                desktop.send('key', 'F7', 'Super_L+Shift_L+F7')
                desktop.send('keydown', 'F8', 'keydown', 'Super_L', 'keyup', 'F8')
                try:
                    desktop.send('key', 'F7')
                    assert desktop.state()['screencast_generation'] == generation
                finally:
                    desktop.send('keyup', 'Super_L')
                assert desktop.state()['screencast_generation'] == generation and visible_indicator()
                desktop.send('keydown', 'Super_L', 'keydown', 'F7')
                try:
                    await client.wait_closed(share)
                    await retire_fd(granted.fileno())
                    retired()
                finally:
                    desktop.send('keyup', 'F7', 'keyup', 'Super_L')
                assert desktop.state()['overview'] == scene
                wait(lambda: (keys := control.request('metrics')['system_keys'])['physical_keys'] == keys['consumed_keys'] == 0,
                     'both shortcut releases are drained in the overview')
                await client.remote(share, allowed=False)
            desktop.send('key', 'Escape')
            wait(lambda: not desktop.state().get('overview'), 'overview closes after keyboard stop')
            current = desktop.window('org.luma.Probe')
            assert current['id'] == original['id'] and current['active']
            record(f'Super+F7 stops a display share from {scope} overview without changing the selected window')

        files = desktop.open_app('Files', 'org.luma.Files')
        wait(lambda: desktop.window('org.luma.Files')['active'], 'Files has keyboard focus')
        desktop.send('key', 'ctrl+n')
        second = wait(lambda: next((window for window in desktop.state()['windows']
                                    if window['app_id'] == 'org.luma.Files' and window['id'] != files['id']
                                    and window['active'] and window['buffer']), None),
                      'a second Files window is active')

        def preview(mode, keyboard):
            state = desktop.state()['switcher']
            return state if state['active'] and state['mode'] == mode and state['keyboard'] == keyboard else None

        def active_window():
            return next((window['id'] for window in desktop.state()['windows'] if window['active']), None)

        for opener, mode, original, expected in (
                ('grave', 'windows', second['id'], files['id']),
                ('Tab', 'applications', files['id'], desktop.window('org.luma.Probe')['id']),
                (None, 'applications', desktop.window('org.luma.Probe')['id'], files['id'])):
            share, _ = await approved(client)
            with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
                wait(lambda: active_window() == original, 'consent returns focus to the original app')
                generation = desktop.state()['screencast_generation']
                if opener:
                    desktop.send('keydown', 'Super_L', 'key', opener)
                else:
                    def apps_button():
                        shell = SCREENSHOT['HELPERS']['read'](desktop.run/'shell-state.json')
                        row = shell.get('switcher_ui', {}).get('buttons', {}).get('apps', {})
                        return row if row.get('visible') and row.get('enabled') else None

                    bar = next(w for w in desktop.state()['windows'] if w.get('shell_panel') == 'dock')
                    desktop.click(bar, wait(apps_button, 'Dock Apps switcher button'))
                try:
                    chooser = wait(lambda: preview(mode, bool(opener)), 'the real switcher preview opens')
                    selected = next(entry['window'] for entry in chooser['entries'] if entry['id'] == chooser['selected'])
                    assert selected == expected and active_window() == original
                    wait(visible_indicator, 'the sharing indicator is painted over the switcher')
                    if opener:
                        desktop.send('key', 'Shift_L+F7')
                    else:
                        desktop.send('key', 'F7')
                        desktop.send('keydown', 'Super_L')
                    assert desktop.state()['screencast_generation'] == generation and visible_indicator()
                    desktop.send('key', 'F7')
                    await client.wait_closed(share)
                    await retire_fd(granted.fileno())
                    retired()
                    assert preview(mode, bool(opener)) == chooser and active_window() == original
                    await client.remote(share, allowed=False)
                finally:
                    desktop.send('keyup', 'Super_L')
                if opener:
                    wait(lambda: not desktop.state()['switcher']['active'] and active_window() == expected,
                         'releasing Super activates the original preview selection')
                else:
                    assert preview(mode, False) == chooser and active_window() == original
                    desktop.send('key', 'Escape')
                    wait(lambda: not desktop.state()['switcher']['active'] and active_window() == original,
                         'the mouse-opened preview can still be canceled after the stop')
                wait(lambda: (keys := control.request('metrics')['system_keys'])['physical_keys'] == keys['consumed_keys'] == 0,
                     'the switcher and sharing chord drain all key releases')
            entry = 'keyboard' if opener else 'mouse'
            record(f'Super+F7 stops sharing from the {entry} {mode} switcher and preserves the original preview')

        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        shell = session['shell_pid']
        try:
            wait(visible_indicator, 'the Shell presented its sharing indicator')
            with os.fdopen(os.pidfd_open(shell), 'rb') as process:
                arguments = Path(f'/proc/{shell}/cmdline').read_bytes().split(b'\0')
                entry = supervised_shell_entry(product_root)
                assert arguments[1] in (os.fsencode(entry), os.fsencode(product_root/entry))
                signal.pidfd_send_signal(process.fileno(), signal.SIGKILL)
            await client.wait_closed(share)
            await retire_fd(descriptor)
            retired()

            def shell_recovered():
                current = json.loads((desktop.run/'session.json').read_text())
                return current['shell_status'] == 'running' and current['shell_pid'] != shell

            wait(shell_recovered, 'the Shell supervisor starts a replacement', 18)
            await client.remote(share, allowed=False)
        finally:
            os.close(descriptor)
        record('losing the Shell retires the share and the replacement starts with no indicator')

        share, _ = await approved(client)
        descriptor = await client.remote(share, allowed=True)
        frontend = session['portal_frontend_pid']
        try:
            wait(visible_indicator, 'a live stream and indicator before the frontend exits')
            started, evidence = await stop_frontend(frontend, 'frontend_exit')
            poller = select.poll()
            poller.register(descriptor, select.POLLHUP | select.POLLERR)
            events = await asyncio.to_thread(poller.poll, 5000)
            evidence['media_events'] = [flags for _, flags in events]
            evidence['elapsed_seconds'] = round(time.monotonic()-started, 3)
            assert any(flags & select.POLLHUP for _, flags in events), evidence
            retired()
            replacement = replacement_frontend(frontend)
            await client.remote(share, allowed=False)
        finally:
            os.close(descriptor)
        record('frontend loss retires issued descriptors and recovery cannot reopen the old session')

        if result['frontend_owner_fault']:
            pending = await client.create()
            assert await client.select(pending) == [0, {}]
            await client.start(pending)
            wait(prompt, 'an actual consent window is pending when the replacement frontend exits')
            assert not pipe.exists() and not indicator()
            started, evidence = await stop_frontend(replacement, 'pending_frontend_exit')
            retired()
            evidence['elapsed_seconds'] = round(time.monotonic()-started, 3)
            replacement_frontend(replacement)
            await client.remote(pending, allowed=False)
            record('frontend exit also retires pending consent with its owner notification withheld')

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


def withhold_frontend_owner_notice(base):
    hook = base/'owner-notice-fixture'
    hook.mkdir()
    (hook/'sitecustomize.py').write_text("""
import builtins
import json
import os
from pathlib import Path
import sys

if sys.argv[0].endswith('scripts/portal_backend.py'):
    original_import = builtins.__import__

    def imported(name, *args, **kwargs):
        module = original_import(name, *args, **kwargs)
        if name == 'portal_screencast' and hasattr(module, 'ScreenCast'):
            def withhold(self, sender):
                destination = Path(OBSERVATION)
                temporary = destination.with_suffix('.tmp')
                temporary.write_text(json.dumps(dict(backend_pid=os.getpid(), sender=sender)))
                temporary.replace(destination)
            module.ScreenCast.owner_gone = withhold
            builtins.__import__ = original_import
        return module

    builtins.__import__ = imported
""".replace('OBSERVATION', repr(str(base/'withheld-frontend-owner.json'))))
    return {'PYTHONPATH': os.pathsep.join(filter(None, (str(hook), os.environ.get('PYTHONPATH'))))}


async def check_source_order(desk, client, begin, prompt_pid, pipe, indicator, order):
    from validation_portal_order import SHARE_FOCUSED, button_box, ordered_input
    from validation_source_order import TRIALS, check_source

    sessions, requests, windows, children = set(), set(), set(), set()
    with closing(Accessibility(desk.session, desk.run)) as access:
        for label in TRIALS:
            share, handle = await begin()
            window = desk.window(PROMPT)
            pid = prompt_pid()
            for seen, value in ((sessions, share), (requests, handle), (windows, window['id']), (children, pid)):
                assert value not in seen, label
                seen.add(value)
            mapping = upstream_qt_mappings(pid, Path(order['libraries']))
            access.request('retarget', pid=pid)
            access.node('Cancel', focused=True)
            choose_share_source(desk, 0)
            assert 'enabled' in access.node('Share Display', 'push button')['states']
            access.node('Cancel', focused=True)
            focus = 'Cancel'
            if label in SHARE_FOCUSED:
                desk.send('key', 'Tab')
                focus = 'Share Display'
                access.node(focus, focused=True)
            share_button = button_box(access, window['title'], 'Share Display', 'push button')
            button = share_button
            if label in ('cancel_click', 'approve_then_cancel'):
                assert 'enabled' in access.node('Cancel', 'push button')['states']
                button = button_box(access, window['title'], 'Cancel', 'push button')
            current = desk.window(PROMPT)
            assert current['active'] and current['id'] == window['id'] and not current['popup_count']
            assert current['id'] in desk.control.request('metrics')['presented_windows']
            assert pid == prompt_pid() and handle not in client.replies
            check_source(desk, order)
            point = desk.hit_point(window, button)
            assert point == desk.hit_point(current, button)
            share_point = desk.hit_point(current, share_button)
            if label != 'cancel_only':
                assert share_point == order['cancel_only']['point'] and share_button == order['cancel_only']['button']
            if label in ('cancel_click', 'approve_then_cancel'):
                assert point != share_point
                if label == 'approve_then_cancel':
                    assert point == order['cancel_click']['point'] and button == order['cancel_click']['button']
            case = order[label] = dict(pid=pid, window=window['id'], mapping=mapping, point=point, button=button,
                                      focus=focus, ready_us=time.monotonic_ns()//1000)
            with ordered_input(desk, access, current, button, order, label):
                code, details = await client.response(handle)
                case.update(reply_us=time.monotonic_ns()//1000, status=code, outputs=list(details),
                            pipe=pipe.exists(), indicator=bool(indicator()))
            check_source(desk, order)
            wait(lambda: not desk.window(PROMPT), 'the display chooser retires')
            if label in ('cancel_only', 'cancel_first', 'cancel_click', 'escape_then_share'):
                assert code == 1 and details == {} and not case['pipe'] and not case['indicator'], case
                await client.remote(share, allowed=False)
                case['remote_denied'] = True
                assert not pipe.exists() and not indicator() and desk.state()['screencast_generation'] is None, case
                continue

            assert code == 0, case
            (_, properties), = details['streams'].value
            output = desk.state()['outputs'][0]
            case['position'] = properties['position'].value
            assert properties['source_type'] == Variant('u', 1), case
            assert properties['position'] == Variant('(ii)', [output['x'], output['y']]), case
            assert properties['size'] == Variant('(ii)', [output['width'], output['height']]), case
            wait(lambda: pipe.exists() and indicator(), 'the fresh approval starts the selected display')
            case['generation'] = desk.state()['screencast_generation']
            assert case['generation'] is not None
            os.close(await client.remote(share, allowed=True))
            await client.call(FRONTEND, share, SESSION, 'Close')
            wait(lambda: not pipe.exists() and not indicator(), 'the fresh display share retires')
            await client.remote(share, allowed=False)


async def exercise_displays(desk, base, work, runtime, result, record):
    session = desk.session
    media = Path(session['runtime'])/'screencast'
    pipe = media/'luma-screencast'
    env = environment(os.environ, runtime, media)
    tokens = json.loads((ROOT/'ui/tokens.json').read_text())
    indicator_color = tuple(bytes.fromhex(tokens['colors']['light']['errorStrong'][1:]))
    bus = await MessageBus(bus_address=session['dbus_address'], negotiate_unix_fd=True).connect()
    client = Client(bus)

    def image(name=None):
        return capture_x11(session['display'], session['xauthority'], base/name if name else None,
                           session['host_window'])

    def prompt():
        window = desk.window(PROMPT)
        if window and window['active'] and window['id'] in desk.control.request('metrics')['presented_windows']:
            return window

    def indicator():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'screen_sharing'
                     and w['visible'] and w['buffer']), None)

    def indicator_point(banner, output, physical_x, x, y):
        offset = banner['geometry_offset']
        scale = output['scale']
        return (physical_x+round((banner['x']-output['x']-offset['x']+x)*scale),
                round((banner['y']-output['y']-offset['y']+y)*scale))

    def notes_painted(frame):
        # The sharing banner can appear before the Notes title bar has
        # finished regaining focus. Use its rendered colors on the host.
        notes = desk.window('org.luma.Probe')
        if not notes or not notes['active'] or notes['layout_pending']:
            return False
        probe = SCREENSHOT['HELPERS']['read'](desk.run/'qt-ime.json')
        chrome = probe.get('chrome', {}).get('chrome', {})
        for name in ('close', 'minimize', 'fullscreen'):
            if not chrome.get('active') or name not in chrome:
                return False
            expected = tokens['colors']['light']['chrome'+name.capitalize()]
            if frame.getpixel(desk.hit_point(notes, chrome[name])) != tuple(bytes.fromhex(expected[1:])):
                return False
        return True

    def visible_indicator(output, physical_x, *, check_notes=False):
        banner = indicator()
        if banner and output['x'] <= banner['x'] <= output['x']+output['width']-banner['width']:
            point = indicator_point(banner, output, physical_x, 16, 20)
            frame = image()
            if frame.getpixel(point) == indicator_color and (not check_notes or notes_painted(frame)):
                return banner

    async def begin():
        share = await client.create()
        assert await client.select(share) == [0, {}]
        handle = await client.start(share)
        wait(prompt, 'the real display chooser is focused and presented')
        assert not pipe.exists() and not indicator()
        return share, handle

    async def approve(index, *, compact=None):
        share, handle = await begin()
        if compact:
            window = prompt()
            area = desk.state()['outputs'][0]['work_area']
            evidence = result[compact] = {
                'work_area': area,
                'window': {key: window[key] for key in ('x', 'y', 'width', 'height', 'buffer')},
            }
            assert area['width'] == 320 and window['width'] <= area['width'] - 32, evidence
            assert area['x'] <= window['x'] <= area['x'] + area['width'] - window['width'], evidence
            assert area['y'] <= window['y'] <= area['y'] + area['height'] - window['height'], evidence
            assert window['buffer']['width'] == window['width'], evidence
            image('compact-display-picker.png' if compact == 'compact_prompt' else 'short-display-picker.png')
        choose_share_source(desk, index)
        desk.send('key', 'Tab', 'space')
        code, details = await client.response(handle)
        assert code == 0, (code, details)
        (node, properties), = details['streams'].value
        output = desk.state()['outputs'][index]
        assert properties['source_type'] == Variant('u', 1), properties
        assert properties['position'] == Variant('(ii)', [output['x'], output['y']]), properties
        assert properties['size'] == Variant('(ii)', [output['width'], output['height']]), properties
        return share, node

    async def revoked(share, descriptor, *, expect_closed=True):
        if expect_closed:
            await client.wait_closed(share)
        poller = select.poll()
        poller.register(descriptor, select.POLLHUP | select.POLLERR)
        assert any(flags & select.POLLHUP for _, flags in await asyncio.to_thread(poller.poll, 5000))
        wait(lambda: not indicator() and not pipe.exists(), 'the old indicator and media graph disappear')
        await client.remote(share, allowed=False)

    def layout_change(width, height):
        if desk.remote and width >= 1280:
            assert desk.remote.configure_output(width, height, 1)['status'] == 'accepted'
        else:
            # The isolated host can go below the viewer's minimum canvas width.
            subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), str(width), str(height)],
                           env=desk.env, check=True, timeout=5)
        wait(lambda: (canvas := desk.state()['output_canvas'])['physical_width'] == width
             and canvas['physical_height'] == height
             and canvas['configuration_id'] == canvas['presented_configuration_id'],
             'the new two-display layout is presented')

    try:
        await client.init()
        outputs = desk.state()['outputs']
        assert len(outputs) == 2 and [row['scale'] for row in outputs] == [1, 1.5], outputs
        _, handle = await begin()
        image('display-picker.png')
        await confirm_requires_choice(desk, client, handle, pipe)
        record('the two-display chooser requires an explicit source before approval')
        desk.send('key', 'Escape')
        assert await client.response(handle) == [1, {}]
        assert not pipe.exists() and not indicator()
        record('canceling the two-display chooser never starts a stream')

        def prompt_pid():
            # The backend owns the Wayland socketpair. Peer credentials
            # identify the parent rather than the Qt child.
            backend = Path('/proc', str(session['portal_backend_pid']))
            children = (backend/'task'/backend.name/'children').read_text().split()
            prompt_path = os.fsencode(runtime.parents[2]/'scripts/portal_screenshot_ui.py')
            pid, = (int(child) for child in children
                    if prompt_path in Path('/proc', child, 'cmdline').read_bytes().split(b'\0'))
            return pid

        if result['chooser_exit']:
            share, handle = await begin()
            pid = prompt_pid()
            evidence = result['chooser_fault'] = dict(pid=pid, window=prompt()['id'])
            with os.fdopen(os.pidfd_open(pid), 'rb') as child:
                # Recheck the private backend child and this chooser after
                # pinning its identity. Never signal a display-wide match.
                assert pid == prompt_pid() and prompt()['id'] == evidence['window']
                assert handle not in client.replies
                signal.pidfd_send_signal(child.fileno(), signal.SIGKILL)
                code, details = await client.response(handle)
                evidence.update(status=code, outputs=list(details))
            wait(lambda: not desk.window(PROMPT), 'the failed source chooser retires')
            await client.remote(share, allowed=False)
            assert not pipe.exists() and not indicator() and desk.state()['screencast_generation'] is None
            evidence['remote_denied'] = True
            assert code == 2 and details == {}, evidence
            record('a chooser crash reports failure without granting access or impersonating Cancel')

        if order := result.get('source_order'):
            await check_source_order(desk, client, begin, prompt_pid, pipe, indicator, order)
            record('Cancel and Share each win before an opposing click, and each click works without Return')
            record('a focused Share click starts the stream unless Escape comes first')

        if result.get('hold_source'):
            from validation_portal_order import button_box, held_button
            share, handle = await begin()
            window = prompt()
            evidence = result['held_source'] = {}
            with closing(Accessibility(session, desk.run)) as access:
                access.request('retarget', pid=prompt_pid())
                access.node('Cancel', focused=True)
                desk.send('key', 'Shift_L+Tab', 'space', 'Home', 'Return')
                access.node('Source to share', focused=True)
                access.node('Share Display')
                box = button_box(access, window['title'], 'Source to share')
                x, y = desk.hit_point(window, dict(box, width=0, height=0))

                def source_image():
                    return image().crop((x, y, x+box['width'], y+box['height'])).tobytes()

                with held_button(desk, access, window, 'Share Display', evidence):
                    first = source_image()
                    desk.send('key', 'Down')
                    wait(lambda: source_image() != first, 'selected display changes while Share is held')
                    evidence['changed'] = True
                await asyncio.sleep(.35)
                evidence.update(stream=pipe.exists(), indicator=bool(indicator()),
                                reply=client.replies.get(handle, [None])[0])
                if evidence['reply'] == 0:
                    (_, selected), = client.replies[handle][1]['streams'].value
                    evidence['shared_position'] = selected['position'].value
                    evidence['expected_second'] = [outputs[1]['x'], outputs[1]['y']]
                assert prompt() and prompt()['id'] == window['id'] and not pipe.exists() and not indicator(), evidence
                assert handle not in client.replies, evidence
                desk.click(window, button_box(access, window['title'], 'Share Display'))
            code, details = await client.response(handle)
            assert code == 0
            (_, properties), = details['streams'].value
            assert properties['position'].value == [outputs[1]['x'], outputs[1]['y']], properties
            evidence['fresh_position'] = properties['position'].value
            await client.call(FRONTEND, share, SESSION, 'Close')
            wait(lambda: not indicator() and not pipe.exists(), 'fresh display approval retires')
            record('changing displays while Share is held requires a fresh approval of the new display')

        result['outputs'] = outputs
        physical_x = 0
        for index, output in enumerate(outputs):
            share, node = await approve(index)
            width, height = output['physical_width'], output['physical_height']
            banner = wait(lambda: visible_indicator(output, physical_x, check_notes=index == 0),
                          'the sharing indicator and any primary Notes title transition are fully painted')
            with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted, ExitStack() as stack:
                descriptor = await client.remote(share, allowed=True)
                try:
                    log = stack.enter_context((base/f'display-{index+1}-subscriber.log').open('wb'))
                    subscriber = subprocess.Popen([work/'probe', str(width), str(height), str(descriptor), str(node)],
                                                  env=env, pass_fds=(descriptor,), stdout=subprocess.PIPE, stderr=log,
                                                  bufsize=0)
                    stack.callback(TRANSPORT['retire'], subscriber)
                finally:
                    os.close(descriptor)

                line = TRANSPORT['line']
                assert line(subscriber) == f'visible {node} luma-screencast'
                assert line(subscriber).startswith('node ')
                source = image(f'display-{index+1}-shared.png')
                crop = source.crop((physical_x, 0, physical_x+width, height))
                colors = MONITOR_COLORS[index]
                assert (crop.getpixel((18, 115)), crop.getpixel((18, height-85))) == colors
                checksum = await asyncio.to_thread(TRANSPORT['checksum'], crop.convert('RGBA').tobytes())
                first = line(subscriber).split()
                assert first[:3] == ['frame', str(width*height*4), str(width*4)], first
                for _ in range(12):
                    if first[-1] == checksum:
                        break
                    first = line(subscriber).split()
                else:
                    raise AssertionError((first, checksum, output, banner))
                result.setdefault('frames', []).append(dict(index=index, frame=first, source_checksum=checksum))
                record(f'display {index+1} shares exactly its own rendered pixels at its actual resolution')

                if index == 1:
                    desk.send('key', 'Super_L+F9')
                    wait(lambda: desk.state().get('overview'), 'window overview opens during right-display sharing')
                    banner = wait(lambda: visible_indicator(output, physical_x),
                                  'the right-display indicator appears above window overview')
                    image('display-2-overview.png')
                    point = indicator_point(banner, output, physical_x, banner['width']-48, 20)
                    desk.send('mousemove', *point, 'click', 1)
                else:
                    await client.call(FRONTEND, share, SESSION, 'Close')
                await revoked(share, granted.fileno(), expect_closed=index == 1)
            physical_x += width
        desk.send('key', 'Escape')
        wait(lambda: not desk.state().get('overview'), 'window overview closes')
        record('the right-display Stop sharing button stays above overview and revokes the original media descriptor')

        share, _ = await approve(1)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            layout_change(1440, 900)
            await revoked(share, granted.fileno())
        record('resizing the display layout revokes the previously approved output stream')

        share, handle = await begin()
        layout_change(1280, 800)
        code, details = await client.response(handle)
        assert code != 0 and 'streams' not in details
        await client.remote(share, allowed=False)
        assert not pipe.exists() and not indicator() and not prompt()
        record('resizing during consent retires the old chooser without opening any stream')

        # The Dock compacts at 280 pixels. A 220-pixel output exercises the shorter work area.
        layout_change(640, 220)
        share, _ = await approve(1, compact='short_prompt')
        assert result['short_prompt']['work_area']['height'] == 132
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            await client.call(FRONTEND, share, SESSION, 'Close')
            await revoked(share, granted.fileno(), expect_closed=False)
        record('keyboard navigation reaches the source chooser on a 132-pixel work area and shares the exact secondary')

        layout_change(640, 480)
        share, _ = await approve(1, compact='compact_prompt')
        record('a 320-pixel primary displays full-size consent controls and approves the selected secondary')
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted, \
                closing(Accessibility(session, desk.run)) as a11y:
            open_sharing_controls(desk)
            a11y.node('Stop screen sharing', 'push button')
            image('compact-controls-stop.png')
            a11y.press('Stop screen sharing', 'push button')
            await revoked(share, granted.fileno())
            assert not a11y.find('Stop screen sharing', 'push button')
        desk.send('key', 'Escape')
        record('assistive technology stops the secondary share from Controls on the 320-pixel primary')
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


def install_window_fixtures(work, profile):
    fixture = ROOT/'tests/clients/screencast_window.py'
    python = ROOT/'.local/venv/bin/python'
    for app_id, title, color in (
        (WINDOW_TARGET, WINDOW_TARGET_TITLE, WINDOW_START_COLOR),
        (WINDOW_COVER, WINDOW_COVER_TITLE, WINDOW_COVER_COLOR),
    ):
        paint = work/(app_id+'.color')
        paint.write_text(color)
        close = work/(app_id+'.close')
        install_fixture_entry(profile/'data', app_id+'.desktop', title,
                              [python, fixture, app_id, title, paint, close],
                              visible=True, app_ids=(app_id,))


async def exercise_window(desk, base, work, runtime, result, record):
    session = desk.session
    media = Path(session['runtime'])/'screencast'
    pipe = media/'luma-screencast'
    env = environment(os.environ, runtime, media)
    bus = await MessageBus(bus_address=session['dbus_address'], negotiate_unix_fd=True).connect()
    client = Client(bus)
    paint = work/(WINDOW_TARGET+'.color')
    close = work/(WINDOW_TARGET+'.close')

    def image(name=None):
        return capture_x11(session['display'], session['xauthority'], base/name if name else None,
                           session['host_window'])

    def prompt():
        window = desk.window(PROMPT)
        if window and window['active'] and window['id'] in desk.control.request('metrics')['presented_windows']:
            return window

    def indicator():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'screen_sharing'
                     and w['visible'] and w['buffer']), None)

    async def begin(types):
        share = await client.create()
        assert await client.select(share, types=Variant('u', types)) == [0, {}]
        handle = await client.start(share)
        wait(prompt, 'real window chooser presented')
        assert not pipe.exists() and not indicator()
        return share, handle

    async def approve(types, index):
        target = desk.window(WINDOW_TARGET)
        share, handle = await begin(types)
        choose_share_source(desk, index)
        desk.send('key', 'Tab', 'space')
        code, details = await client.response(handle)
        assert code == 0, (code, details)
        (node, properties), = details['streams'].value
        assert properties == {'source_type': Variant('u', 2),
                              'size': Variant('(ii)', [target['width'], target['height']])}, properties
        return share, node, target

    async def revoked(share, descriptor):
        await client.wait_closed(share)
        poller = select.poll()
        poller.register(descriptor, select.POLLHUP | select.POLLERR)
        assert any(flags & select.POLLHUP for _, flags in await asyncio.to_thread(poller.poll, 5000))
        wait(lambda: not indicator() and not pipe.exists(), 'window stream and sharing indicator are retired')
        await client.remote(share, allowed=False)

    try:
        await client.init()
        share, handle = await begin(2)
        assert not desk.window(WINDOW_TARGET) and not desk.window(WINDOW_COVER)
        desk.send('key', 'Escape')
        assert await client.response(handle) == [1, {}]
        await client.remote(share, allowed=False)
        record('a window-only request with an empty window list offers no desktop stream')

        desk.open_app(WINDOW_TARGET_TITLE, WINDOW_TARGET)
        desk.open_app(WINDOW_COVER_TITLE, WINDOW_COVER)
        (work/(WINDOW_COVER+'.maximize')).touch()
        wait(lambda: (cover := desk.window(WINDOW_COVER)) and cover['maximized'] and not cover['layout_pending'],
             'the independent covering window is maximized')

        share, node, target = await approve(2, 1)
        width, height = target['width'], target['height']
        point = target['x'] + width//2, target['y'] + height//2
        covering = tuple(bytes.fromhex(WINDOW_COVER_COLOR[1:]))
        wait(lambda: image().getpixel(point) == covering, 'the actual desktop shows the covering window')
        wait(indicator, 'window sharing indicator is mapped')
        assert desk.state()['screencast_window'] is True
        image('occluded-window.png')

        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted, ExitStack() as stack:
            with os.fdopen(await client.remote(share, allowed=True), 'rb') as transport:
                log = stack.enter_context((base/'window-subscriber.log').open('wb'))
                subscriber = subprocess.Popen([work/'probe', str(width), str(height), str(transport.fileno()),
                                               str(node)], env=env, pass_fds=(transport.fileno(),),
                                              stdout=subprocess.PIPE, stderr=log, bufsize=0)
                stack.callback(TRANSPORT['retire'], subscriber)
            line = TRANSPORT['line']
            assert line(subscriber) == f'visible {node} luma-screencast'
            assert line(subscriber).startswith('node ')

            async def match_frame(color):
                pixels = (bytes.fromhex(color[1:])+b'\xff')*(width*height)
                expected = await asyncio.to_thread(TRANSPORT['checksum'], pixels)
                for _ in range(45):
                    raw = line(subscriber).split()
                    assert raw[:3] == ['frame', str(width*height*4), str(width*4)], raw
                    if raw[-1] == expected:
                        return dict(color=color, frame=raw, expected_checksum=expected)
                raise AssertionError((color, raw, expected))

            first = await match_frame(WINDOW_START_COLOR)
            updated = paint.with_suffix('.new')
            updated.write_text(WINDOW_UPDATED_COLOR)
            updated.replace(paint)
            second = await match_frame(WINDOW_UPDATED_COLOR)
            assert image().getpixel(point) == covering and desk.window(WINDOW_COVER)['active']
            result['frames'] = [first, second]
            record('the fully obscured window delivers both exact RGBA frames without the covering window')
            close.touch()
            await revoked(share, granted.fileno())
        record('withdrawing the selected window closes the issued media connection')

        (work/(WINDOW_COVER+'.close')).touch()
        wait(lambda: not desk.window(WINDOW_COVER), 'only the target window remains in the combined chooser')
        close.unlink()
        replacement = desk.open_app(WINDOW_TARGET_TITLE, WINDOW_TARGET)
        assert replacement['id'] != target['id']
        wait(lambda: desk.window(WINDOW_TARGET)['active'], 'the replacement is the most recent window before consent')
        share, handle = await begin(3)
        await confirm_requires_choice(desk, client, handle, pipe)
        record('a combined display and window chooser requires a selection before approval')
        desk.send('key', 'Shift_L+Tab', 'space', 'End', 'Return', 'Tab')
        tokens = json.loads((ROOT/'ui/tokens.json').read_text())
        accent = tuple(bytes.fromhex(tokens['colors']['light']['accent'][1:]))

        def approval_enabled():
            panel = prompt()
            if panel:
                return image().getpixel((panel['x']+panel['width']-27, panel['y']+panel['height']-49)) == accent

        wait(approval_enabled, 'the selected source is shown before closing the target window')
        image('combined-window-picker.png')
        close.touch()
        wait(lambda: not desk.window(WINDOW_TARGET), 'the selected window is gone before approval')
        desk.send('key', 'Tab', 'space')
        code, details = await client.response(handle)
        assert code != 0 and 'streams' not in details and not pipe.exists(), (code, details, pipe.exists())
        await client.remote(share, allowed=False)
        record('a vanished window choice in a combined chooser never falls back to another source')

        close.unlink()
        desk.open_app(WINDOW_TARGET_TITLE, WINDOW_TARGET)
        share, _, target = await approve(3, 1)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            (work/(WINDOW_TARGET+'.maximize')).touch()
            wait(lambda: (window := desk.window(WINDOW_TARGET)) and window['maximized'] and not window['layout_pending'],
                 'the shared window has committed its new size')
            await revoked(share, granted.fileno())
        record('a committed window resize retires the old fixed-format stream')

        wait(lambda: desk.window(WINDOW_TARGET)['active'], 'the shared application owns keyboard focus')
        shortcut = close.with_suffix('.shortcut')
        desk.send('key', 'Super_L+F7')
        wait(lambda: shortcut.exists() and shortcut.read_text() == '1',
             'the ordinary chord reaches the original application when idle')

        share, _, original = await approve(3, 1)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            wait(lambda: desk.window(WINDOW_TARGET)['active'], 'the original target is focused after choosing it')
            desk.send('key', 'Super_L+F7')
            await revoked(share, granted.fileno())
            current = desk.window(WINDOW_TARGET)
            assert current['id'] == original['id'] and current['active'] and current['maximized']
            assert shortcut.read_text() == '1'
        desk.send('key', 'Super_L+F7')
        wait(lambda: shortcut.read_text() == '2', 'the command is passed through again after sharing ends')
        record('Super+F7 stops a window share from the original app and passes through when no share is active')

        create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
        share, _, original = await approve(3, 1)
        with os.fdopen(await client.remote(share, allowed=True), 'rb') as granted:
            create_workspace(desk, after_activation=original['id'], indicator=indicator)
            await revoked(share, granted.fileno())
        desk.send('key', 'Super_L+Left')
        wait(lambda: desk.state()['workspaces']['active'] == '1', 'return to the original desktop')
        wait(lambda: (window := desk.window(WINDOW_TARGET)) and window['id'] == original['id'] and window['active'],
             'the once-shared window is restored to focus')
        assert not indicator() and not pipe.exists()
        await client.remote(share, allowed=False)
        record('switching away retires the window stream and returning cannot revive the old session')
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--hold-source', action='store_true',
                        help='change the selected display during a held Share press')
    parser.add_argument('--chooser-exit', action='store_true',
                        help='terminate the unapproved display chooser and require a failure reply')
    parser.add_argument('--source-order', choices=('luma', 'upstream'), dest='chooser_runtime',
                        help='check keyboard decisions before opposing clicks with AT-SPI and verify the Qt runtime')
    add_bundle_arguments(parser)
    upstream = parser.add_mutually_exclusive_group()
    upstream.add_argument('--upstream-portal', action='store_true',
                          help='verify the unmodified 1.18.4 frontend in a workspace session')
    upstream.add_argument('--upstream-portal-version', choices=('1.22.1',))
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--dual-output', action='store_true')
    scope.add_argument('--window', action='store_true')
    scope.add_argument('--frontend-owner-fault', action='store_true',
                       help='withhold the D-Bus frontend owner notice from ScreenCast while testing frontend exit')
    scope.add_argument('--handoff', action='store_true', help='exercise a Start arriving during media teardown')
    options = parser.parse_args()
    if options.hold_source and not options.dual_output:
        parser.error('--hold-source requires --dual-output')
    if options.chooser_exit and not options.dual_output:
        parser.error('--chooser-exit requires --dual-output')
    if options.chooser_runtime and not (options.dual_output and options.remote_input):
        parser.error('--source-order requires --dual-output --remote-input')
    if (options.upstream_portal or options.upstream_portal_version) and options.installed_bundle:
        parser.error('--upstream-portal is available for workspace sessions')
    product_root, launcher, installed = select_bundle(parser, options, ROOT)
    from portal_frontend import default_version

    if installed:
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        frontend, _ = proof['portal_frontend_path'](product_root)
    elif options.upstream_portal_version or (not options.upstream_portal and default_version()):
        from portal_upstream_runtime import verify as verify_upstream

        frontend = verify_upstream()/'libexec/xdg-desktop-portal'
    else:
        frontend = verify_frontend(upstream=options.upstream_portal)
    frontend = frontend.resolve(strict=True)
    if installed:
        runtime = Path(subprocess.check_output(
            ['/usr/bin/python3', '-EBs', str(product_root/'scripts/screencast_runtime.py'), '--check'],
            text=True).strip())
        assert runtime == product_root/'.local/screencast'/installed['screencast']['runtime']
        assert digest(runtime/'manifest.json') == installed['screencast']['manifest_sha256']
    else:
        runtime = verify()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True)
    prefix = ('screencast-displays-' if options.dual_output else
              'screencast-window-' if options.window else 'screencast-portal-')
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    print(base, flush=True)
    profile_name = installed['profile'] if installed else 'release'
    compositor = product_root/'target'/profile_name/'luma-compositor'
    result = dict(passed=False, checks=[], remote_input=options.remote_input, dual_output=options.dual_output,
                  hold_source=options.hold_source, chooser_exit=options.chooser_exit,
                  capture_sha256=digest(product_root/'scripts/screencast_capture.py'),
                  window=options.window, handoff_only=options.handoff, frontend_owner_fault=options.frontend_owner_fault,
                  compositor_sha256=digest(compositor),
                  runtime=runtime.name, consent_sha256=digest(product_root/'portal/ScreenshotConsent.qml'),
                  consent_button_sha256=digest(product_root/'portal/ConsentButton.qml'),
                  driver_sha256=digest(Path(__file__)),
                  controls_sha256=digest(product_root/'shell/ControlCenter.qml'))
    if options.hold_source:
        result['hold_driver_sha256'] = digest(ROOT/'scripts/validation_portal_order.py')
    if options.chooser_runtime:
        result['source_order'] = dict(qt=options.chooser_runtime, libraries=str(chooser_libraries(options, product_root)),
                                      check_sha256=digest(ROOT/'scripts/validation_source_order.py'),
                                      driver_sha256=digest(ROOT/'scripts/validation_portal_order.py'))
    if installed:
        result['installed_bundle'] = installed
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
            profile = None
            flags = ['--profile', profile_name, '--with-screen-cast', '--session-locker', str(locker)]
            if options.upstream_portal_version:
                flags.extend(('--upstream-portal-version', options.upstream_portal_version))
            elif options.upstream_portal:
                flags.append('--with-upstream-portal')
            if options.window:
                profile = work/'profile'
                SessionProfile(profile).close()
                install_window_fixtures(work, profile)
            if options.dual_output:
                flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
                if not options.remote_input:
                    flags += ['--max-output-size', '3200x2400']
                profile = work/'profile'
                SessionProfile(profile).close()
                right = 'wallpaper-output-'+sha256(b'winit-right').hexdigest()+'.png'
                for name, colors in zip(('wallpaper.png', right), MONITOR_COLORS):
                    wallpaper = Image.new('RGB', (640, 800), colors[0])
                    ImageDraw.Draw(wallpaper).rectangle((0, 400, 639, 799), fill=colors[1])
                    path = profile/'config'/name
                    wallpaper.save(path)
                    path.chmod(0o600)
            with helpers['launch'](live, home, profile, remote=options.remote_input,
                                   demo=not options.window, extra_args=flags,
                                   session_root=product_root, launcher=launcher,
                                   extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1',
                                              **({'LUMA_TRACE_DELIVERY': 'segments'} if options.chooser_runtime else {}),
                                              **(withhold_frontend_owner_notice(base)
                                                 if options.frontend_owner_fault else {})}) as (_, session):
                running_frontend = Path(f"/proc/{session['portal_frontend_pid']}/exe").resolve(strict=True)
                assert running_frontend == frontend
                result['frontend_executable'] = str(running_frontend)
                result['frontend_sha256'] = digest(running_frontend)
                if installed:
                    assert Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True) == compositor
                    backend = Path('/proc', str(session['portal_backend_pid']))
                    assert (backend/'cwd').resolve(strict=True) == product_root
                    assert b'scripts/portal_backend.py' in (backend/'cmdline').read_bytes().split(b'\0')
                    record('the installed compositor and both portal processes run from the recipient bundle')
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, live, control) if options.remote_input else None
                    try:
                        desktop = helpers['Desktop'](live, session, control, remote)
                        scenario = (exercise_displays if options.dual_output else
                                    exercise_window if options.window else exercise)
                        asyncio.run(scenario(desktop, base, work, runtime, result, record))
                    finally:
                        if remote:
                            remote.close(control)
                    if options.chooser_runtime:
                        from validation_source_order import verify_batches
                        wait(lambda: (live/'remote-delivery.json').exists(), 'the gateway publishes its seat trace')
                        verify_batches(live, result['source_order'])
                        record('each consent trial uses one exact RFB frame and one accepted seat RPC')
            assert not Path(session['runtime']).exists()
            result['passed'] = True
    finally:
        if installed:
            record_bundle_seal(result, *options.installed_bundle, product_root, installed)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('The installed ScreenCast bundle failed its post-run integrity check.')


if __name__ == '__main__':
    main()
