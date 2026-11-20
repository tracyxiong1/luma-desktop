#!/usr/bin/env python3
"""Exercise the standard screenshot request with real session input and pixels."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import stat
import sys
import tempfile
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from portal_runtime import verify
from validation import path_identity, wait
from validation_remote import RemoteInput

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
HELPERS = LOCK['HELPERS']
FRONTEND = 'org.freedesktop.portal.Desktop'
BACKEND = 'org.freedesktop.impl.portal.desktop.luma'
OBJECT = '/org/freedesktop/portal/desktop'
INTERFACE = 'org.freedesktop.portal.Screenshot'
REQUEST = 'org.freedesktop.portal.Request'
PROMPT = 'org.luma.ScreenshotConsent'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PortalClient:
    def __init__(self, bus):
        self.bus = bus
        self.replies = {}
        self.changed = asyncio.Event()

    def observe(self, message):
        if (message.message_type == MessageType.SIGNAL and message.interface == REQUEST
                and message.member == 'Response'):
            self.replies[message.path] = message.body
            self.changed.set()
        return False

    async def init(self):
        self.bus.add_message_handler(self.observe)
        rule = f"type='signal',sender='{FRONTEND}',interface='{REQUEST}',member='Response'"
        await self.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                        'AddMatch', 's', [rule])

    async def call(self, destination, path, interface, member, signature='', body=None, error=None):
        result = await asyncio.wait_for(self.bus.call(Message(
            destination=destination, path=path, interface=interface, member=member,
            signature=signature, body=body or [])), 8)
        if error:
            assert result.message_type == MessageType.ERROR and result.error_name == error, result.body
        else:
            assert result.message_type == MessageType.METHOD_RETURN, result.body
        return result.body

    async def request(self, method='Screenshot'):
        options = {'handle_token': Variant('s', 'screenshot_'+uuid4().hex)}
        handle, = await self.call(FRONTEND, OBJECT, INTERFACE, method, 'sa{sv}', ['', options])
        return handle

    async def response(self, handle):
        async def read():
            while handle not in self.replies:
                await self.changed.wait()
                self.changed.clear()
            return self.replies.pop(handle)
        return await asyncio.wait_for(read(), 8)


async def exercise(desktop, directory, commands, result, record):
    session, control = desktop.session, desktop.control
    runtime = Path(session['runtime'])
    images = runtime/'screenshots'

    def prompt():
        return desktop.window(PROMPT)

    def active_prompt():
        return window if (window := prompt()) and window['active'] else None

    def frame(name):
        return capture(session['display'], session['xauthority'], directory/(name+'.png'), session['host_window'])

    def no_prompt():
        wait(lambda: not prompt(), 'consent window closed')

    def active_request():
        return HELPERS['read'](directory/'portal-state.json').get('requests')

    wait(lambda: desktop.window('org.luma.Probe'), 'Notes is visible on the captured desktop')
    bus = await MessageBus(bus_address=session['dbus_address']).connect()
    try:
        client = PortalClient(bus)
        await client.init()
        version, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.DBus.Properties',
                                     'Get', 'ss', [INTERFACE, 'version'])
        assert version.value >= 1
        backend_version, = await client.call(BACKEND, OBJECT, 'org.freedesktop.DBus.Properties', 'Get', 'ss',
                                             ['org.freedesktop.impl.portal.Screenshot', 'version'])
        assert backend_version.value == 1
        await client.call(BACKEND, OBJECT, 'org.freedesktop.impl.portal.Screenshot', 'Screenshot',
                          'ossa{sv}', [OBJECT+'/request/test/direct', '', '', {}],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        assert not list(images.iterdir())
        record('the public screenshot portal is exported and a direct backend request is rejected')

        handle = await client.request()
        window = wait(active_prompt, 'real screenshot consent window')
        assert not list(images.iterdir())
        frame('01-consent')
        concurrent = await client.request()
        assert await client.response(concurrent) == [2, {}]
        assert prompt()['id'] == window['id'] and not list(images.iterdir())
        desktop.send('key', 'Return')
        assert await client.response(handle) == [1, {}]
        no_prompt()
        assert not list(images.iterdir())
        record('capture is deferred, the default action cancels, and a second request cannot replace the open prompt')

        handle = await client.request()
        wait(active_prompt, 'controller waits for Close test prompt')
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        no_prompt()
        wait(lambda: not active_request(), 'closed request retires its backend state')
        assert not list(images.iterdir())
        record('the standard Request.Close method retires consent without creating a file')

        other_bus = await MessageBus(bus_address=session['dbus_address']).connect()
        try:
            other = PortalClient(other_bus)
            await other.init()
            await other.request()
            wait(active_prompt, 'separate caller opens its own consent prompt')
        finally:
            other_bus.disconnect()
            await other_bus.wait_for_disconnect()
        no_prompt()
        wait(lambda: not active_request(), 'disconnected caller request retired')
        assert not list(images.iterdir())
        record('caller disconnect dismisses its permission window without publishing a PNG')

        handle = await client.request()
        window = wait(active_prompt, 'new real consent for approval')
        if desktop.remote:
            desktop.send('key', 'Tab', 'space')
        else:
            desktop.click(window, dict(x=window['width']-110, y=window['height']-50, width=90, height=30))
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'uri'}, (response, values)
        uri = urlsplit(values['uri'].value)
        path = Path(unquote(uri.path))
        assert uri.scheme == 'file' and uri.netloc == '' and path.parent == images
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        no_prompt()
        with Image.open(path) as source:
            shot = source.convert('RGB')
        shutil.copyfile(path, directory/'02-approved.png')
        reference = frame('03-without-consent')
        assert shot.size == reference.size
        region = (0, 35, shot.width, shot.height-105)
        assert shot.crop(region).tobytes() == reference.crop(region).tobytes()
        assert frame('04-matching-desktop').getextrema() != ((0, 0),)*3
        record('one explicit approval returns a private native-pixel PNG after the prompt is retired')
        if desktop.remote:
            decoded = LOCK['REMOTE_STRIP'](desktop.remote, 64, 640, 438, y=80)
            assert decoded.tobytes() == shot.crop((64, 80, 704, 518)).tobytes()
            record('the approved PNG matches pixels independently decoded from authenticated RFB')

        handle = await client.request()
        wait(active_prompt, 'open prompt before locking')
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the real lock is active')
        assert not control.request('metrics')['presented_windows']
        (commands/'draw').touch()
        wait(lambda: (commands/'painted').exists(), 'the protected locker accepts credentials')
        # Retire the existing prompt from the front, then start a brand new locked request.
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        wait(lambda: not active_request(), 'closed protected request retired')
        handle = await client.request()
        assert await client.response(handle) == [2, {}]
        assert not control.request('metrics')['presented_windows'] and list(images.iterdir()) == [path]
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'test credentials restore the desktop')
        record('the compositor rejects a new screenshot request while a protected desktop is active')

        handle = await client.request()
        wait(active_prompt, 'new prompt to test lock epoch')
        for marker in commands.iterdir():
            marker.unlink()
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'second real lock')
        (commands/'draw').touch()
        wait(lambda: (commands/'painted').exists(), 'replacement locker painted')
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'second real unlock')
        wait(active_prompt, 'original consent regains focus after lock')
        desktop.send('key', 'Tab', 'space')
        assert await client.response(handle) == [2, {}]
        no_prompt()
        assert list(images.iterdir()) == [path]
        record('a confirmation begun before locking cannot authorize a screenshot after unlocking')
        result['approved_png_sha256'] = sha(path)
        result['size'] = list(shot.size)

        desktop.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
        wait(lambda: not desktop.window('org.luma.Probe'), 'Show Desktop hides the original app')
        handle = await client.request()
        wait(active_prompt, 'confirmation is visible on the shown desktop')
        assert not desktop.window('org.luma.Probe')
        desktop.send('key', 'Tab', 'space')
        response, values = await client.response(handle)
        assert response == 0
        assert not desktop.window('org.luma.Probe')
        hidden_path = Path(unquote(urlsplit(values['uri'].value).path))
        with Image.open(hidden_path) as source:
            hidden = source.convert('RGB')
        assert hidden.crop(region).tobytes() == frame('05-shown-desktop').crop(region).tobytes()
        assert hidden.crop(region).tobytes() != shot.crop(region).tobytes()
        record('Show Desktop stays in effect and hidden application pixels are absent from the screenshot')
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


async def exercise_pick_color(desktop, directory, commands, result, record):
    session, control = desktop.session, desktop.control
    images = Path(session['runtime'])/'screenshots'
    target = directory/'config/wallpaper.png'
    other_output = target.with_name('wallpaper-output-'+hashlib.sha256(b'winit-right').hexdigest()+'.png')
    left, right = (42, 141, 215), (223, 86, 39)

    def set_wallpaper(first, second):
        image = Image.new('RGB', (1280, 800), first)
        if len(desktop.state()['outputs']) == 2:
            temporary = other_output.with_suffix('.new')
            Image.new('RGB', image.size, second).save(temporary, format='PNG')
            temporary.chmod(0o600)
            temporary.replace(other_output)
        else:
            ImageDraw.Draw(image).rectangle((640, 0, 1279, 799), fill=second)
        temporary = target.with_suffix('.new')
        image.save(temporary, format='PNG')
        temporary.chmod(0o600)
        temporary.replace(target)

    def frame(name):
        return capture(session['display'], session['xauthority'], directory/(name+'.png'), session['host_window'])

    def window(title):
        w = desktop.window(PROMPT)
        return w if w and w['title'] == title else None

    def active(title):
        return w if (w := window(title)) and w['active'] else None

    def no_portal_window():
        wait(lambda: not desktop.window(PROMPT), 'portal window retired')

    def requests():
        return HELPERS['read'](directory/'portal-state.json').get('requests', [])

    wait(lambda: desktop.window('org.luma.Probe'), 'Notes ready before hiding apps')
    desktop.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
    wait(lambda: not desktop.window('org.luma.Probe'), 'desktop backgrounds are exposed')
    set_wallpaper(left, right)
    def sample(name, expected):
        def matching():
            shot = frame(name)
            x, y = shot.width//2, shot.height//2
            return shot if [shot.getpixel((x-1, y)), shot.getpixel((x, y))] == expected else None
        return wait(matching, 'real red and blue pixels on either side of the selected boundary')

    original = sample('01-original-pixels', [left, right])
    center, y = original.width//2, original.height//2
    if desktop.remote:
        decoded = LOCK['REMOTE_STRIP'](desktop.remote, center-1, 2, 1, y=y)
        assert decoded.tobytes() == bytes((*left, *right))
        record('the test pixels also decode independently from authenticated RFB')

    Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    a11y = Accessibility(session, directory)
    bus = await MessageBus(bus_address=session['dbus_address']).connect()
    try:
        client = PortalClient(bus)
        await client.init()
        await client.call(BACKEND, OBJECT, 'org.freedesktop.impl.portal.Screenshot', 'PickColor',
                          'ossa{sv}', [OBJECT+'/request/test/color', '', '', {}],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        record('the backend rejects direct requests to read a color')

        async def open_picker():
            handle = await client.request('PickColor')
            wait(lambda: active('Color Request'), 'color consent window')
            assert window('Pick a Color') is None and not list(images.iterdir())
            desktop.send('key', 'Tab', 'space')
            picker = wait(lambda: active('Pick a Color'), 'actual snapshot picker after consent')
            areas = [item['work_area'] for item in desktop.state()['outputs']]
            assert any(area['x'] <= picker['x'] and picker['x']+picker['width'] <= area['x']+area['width']
                       and area['y'] <= picker['y'] and picker['y']+picker['height'] <= area['y']+area['height']
                       for area in areas), (picker, areas)
            return handle, picker

        canceled = await client.request('PickColor')
        wait(lambda: active('Color Request'), 'rejectable color consent window')
        desktop.send('key', 'Return')
        assert await client.response(canceled) == [1, {}]
        no_portal_window()
        record('the default confirmation action cancels before opening a snapshot')

        handle, picker = await open_picker()
        pid = wait(lambda: next((r['pid'] for r in requests() if r['handle'] == handle and r['pid']), None),
                   'picker process belongs to the active portal request')
        a11y.request('retarget', pid=pid)
        a11y.node(f'{center}, {y}')
        a11y.node('#%02X%02X%02X' % right)
        loupe = a11y.node('Magnified pixels')
        frame('02-picker')
        if desktop.remote:
            bounds = a11y.node('Pick a Color')['rect']
            rect = loupe['rect']
            desktop.click(picker, dict(x=rect[0]-bounds[0]+45, y=rect[1]-bounds[1]+55, width=1, height=1))
        else:
            desktop.send('key', 'Left')
        a11y.node(f'{center-1}, {y}')
        a11y.node('#%02X%02X%02X' % left)
        desktop.send('key', 'Right', 'Left')
        a11y.node(f'{center-1}, {y}')
        frame('03-selected-adjacent-pixel')
        record('the magnifier and keyboard support selection of a single adjacent pixel')

        # Changes outside the picker must not change what an already reviewed coordinate means.
        set_wallpaper(right, left)
        wait(lambda: frame('04-changed-wallpaper').getpixel((45, y)) == right, 'wallpaper changes behind the picker')
        desktop.send('key', 'Return')
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'color'} and values['color'].signature == '(ddd)'
        assert values['color'].value == [channel/255 for channel in left]
        assert not list(images.iterdir())
        result['sample'] = dict(coordinate=[center-1, y], rgb=list(left), normalized=values['color'].value)
        record('the standard response contains only the selected snapshot RGB and creates no screenshot file')

        handle, _ = await open_picker()
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        no_portal_window()
        wait(lambda: not requests(), 'closing the request retires the picker')
        record('Request.Close dismisses the picker without delivering its selection')

        handle, _ = await open_picker()
        desktop.send('key', 'Escape')
        assert await client.response(handle) == [1, {}]
        no_portal_window()
        record('Escape dismisses the picker and reports cancellation')

        handle, _ = await open_picker()
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'Wayland session locked with live picker')
        assert await client.response(handle) == [2, {}]
        denied = await client.request('PickColor')
        assert await client.response(denied) == [2, {}]
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').exists(), 'locker has actual Wayland keyboard focus')
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'locker receives accepted credentials')
        no_portal_window()
        assert not requests() and not list(images.iterdir())
        record('locking revokes a live snapshot and rejects new picks until unlock')
    finally:
        a11y.close()
        bus.disconnect()
        await bus.wait_for_disconnect()


async def run(args, base, result, record):
    binary, protocol = LOCK['build_fixture'](base)
    result['lock_fixture_sha256'] = sha(binary)
    result['lock_protocol_sha256'] = sha(protocol)
    commands = base/'commands'
    commands.mkdir(mode=0o700)
    wrapper = base/'test-locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    wrapper.chmod(0o700)
    home, directory = base/'home', base/'live'
    home.mkdir(mode=0o700)
    extra = ['--with-portal', '--session-locker', str(wrapper)]
    if args.dual_output:
        extra += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
    env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.pick_color else None
    with HELPERS['launch'](directory, home, None, remote=args.remote_input, extra_args=extra, extra_env=env) as (_, session):
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, directory, control) if args.remote_input else None
            try:
                desktop = HELPERS['Desktop'](directory, session, control, remote)
                assert len(desktop.state()['outputs']) == (2 if args.dual_output else 1)
                exercise_path = exercise_pick_color if args.pick_color else exercise
                await exercise_path(desktop, directory, commands, result, record)
            finally:
                if remote:
                    remote.close(control)
    record('the session supervisor removes the private screenshot directory at retirement')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--pick-color', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='screenshot-portal-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    inputs = [Path(__file__), LOCK['CLIENT'], *[ROOT/name for name in (
        'scripts/run-session.py', 'scripts/portal_backend.py', 'scripts/portal_screenshot.py',
        'scripts/portal_screenshot_ui.py', 'portal/ScreenshotConsent.qml', 'portal/luma.portal',
        'portal/ConsentButton.qml', 'portal/PickColor.qml', 'scripts/verify-shell-accessibility.py',
        'tests/clients/atspi_probe.py', 'scripts/wallpaper.py',
        'dependencies/portal/frontend.json', 'dependencies/portal/source.json',
        'crates/luma-compositor/src/main.rs', 'crates/luma-compositor/src/session_lock.rs',
        'crates/luma-compositor/src/focus.rs',
        'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/window_owners.rs',
        'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/workspaces.rs',
        'crates/luma-compositor/src/screenshot.rs', 'crates/luma-compositor/src/state.rs',
        'crates/luma-compositor/src/winit.rs', 'crates/luma-compositor/src/winit/render.rs')]]
    result = dict(passed=False, checks=[], remote_input=args.remote_input, dual_output=args.dual_output, pick_color=args.pick_color,
                  compositor_sha256=sha(LOCK['CORE']),
                  source_sha256={str(path.resolve().relative_to(ROOT)): sha(path) for path in inputs})
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]

    def record(check):
        print(check, flush=True)
        result['checks'].append(check)

    try:
        asyncio.run(run(args, base, result, record))
        assert before == [path_identity(path) for path in reference]
        record('the reference display paths retain their identities')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
