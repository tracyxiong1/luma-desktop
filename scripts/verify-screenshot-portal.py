#!/usr/bin/env python3
"""Exercise the standard screenshot request with real session input and pixels."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from portal_runtime import verify
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, paused_process, record_bundle_seal, upstream_qt_mappings, verification_root, wait
from validation_dock import activate_window_menu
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

    async def request(self, method='Screenshot', *, interactive=False):
        options = {'handle_token': Variant('s', 'screenshot_'+uuid4().hex)}
        if interactive:
            options['interactive'] = Variant('b', True)
        handle, = await self.call(FRONTEND, OBJECT, INTERFACE, method, 'sa{sv}', ['', options])
        return handle

    async def response(self, handle):
        async def read():
            while handle not in self.replies:
                await self.changed.wait()
                self.changed.clear()
            return self.replies.pop(handle)
        return await asyncio.wait_for(read(), 8)


async def delayed_encoding(desktop, client, images, commands, consent, evidence, record):
    """Stop the private backend only after its real PNG encoder has started."""
    from concurrent.futures import ThreadPoolExecutor
    from validation_portal_order import lock_before_resume

    def approve(window):
        if desktop.remote:
            desktop.send('key', 'Tab', 'space')
        else:
            desktop.click(window, dict(x=window['width']-110, y=window['height']-50, width=90, height=30))

    def check_png(reply):
        status, results = reply
        assert status == 0 and set(results) == {'uri'}, reply
        uri = urlsplit(results['uri'].value)
        path = Path(unquote(uri.path))
        assert uri.scheme == 'file' and not uri.netloc and list(images.iterdir()) == [path]
        assert path.suffix == '.png' and stat.S_IMODE(path.stat().st_mode) == 0o600
        with Image.open(path) as image:
            assert image.format == 'PNG' and min(image.size) > 0
            image.verify()

    handle = await client.request()
    window = consent(handle, 'consent before the delayed PNG')
    assert not list(images.iterdir())
    pid = desktop.session['portal_backend_pid']
    with ThreadPoolExecutor(max_workers=1) as executor:
        action = executor.submit(approve, window)
        deadline = time.monotonic()+5
        while not (pending := list(images.glob('.Screenshot-*.pending'))):
            if time.monotonic() > deadline or any(images.glob('*.png')):
                action.result()
                raise AssertionError('missed the live PNG encoding interval')
            time.sleep(.001)
        with paused_process(pid):
            action.result()
            assert len(pending) == 1 and list(images.iterdir()) == pending
            evidence.update(pending_bytes=pending[0].stat().st_size, published_before_pause=False)
            lock_before_resume(desktop, commands, evidence)
            assert list(images.iterdir()) == pending
    reply = await client.response(handle)
    evidence.update(status=reply[0], outputs=list(reply[1]), files=len(list(images.iterdir())))
    if reply[0] == 0:
        check_png(reply)
    if evidence['mode'] == 'control':
        assert reply[0] == 0, evidence
        record('the uninterrupted authorization publishes one valid private PNG after the encoder resumes')
        return
    assert reply == [2, {}] and not list(images.iterdir()), evidence
    record('a lock during real PNG encoding retires both the reply and the unpublished file')
    if evidence['mode'] == 'round-trip':
        handle = await client.request()
        approve(consent(handle, 'fresh screenshot approval after unlock'))
        check_png(await client.response(handle))
        record('a new approval after unlock publishes only the new PNG')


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
        return HELPERS['read'](directory/'portal-state.json').get('requests', [])

    def consent(handle, description):
        window = wait(active_prompt, description)
        if qt := result.get('consent_qt'):
            snapshot_process(active_request, handle, qt)
        return window

    notes = wait(lambda: desktop.window('org.luma.Probe'), 'Notes is visible on the captured desktop')
    appearance = directory/'appearance'/f"{notes['pid']}.json"
    observed = wait(lambda: HELPERS['read'](appearance), 'Notes loaded its appearance')
    assert observed['reduce_motion'] == result['reduce_motion'], observed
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

        if result.get('late_encode'):
            await delayed_encoding(desktop, client, images, commands, consent, result['late_encode'], record)
            return

        handle = await client.request()
        window = consent(handle, 'real screenshot consent window')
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
        consent(handle, 'controller waits for Close test prompt')
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        no_prompt()
        wait(lambda: not active_request(), 'closed request retires its backend state')
        assert not list(images.iterdir())
        record('the standard Request.Close method retires consent without creating a file')

        other_bus = await MessageBus(bus_address=session['dbus_address']).connect()
        try:
            other = PortalClient(other_bus)
            await other.init()
            consent(await other.request(), 'separate caller opens its own consent prompt')
        finally:
            other_bus.disconnect()
            await other_bus.wait_for_disconnect()
        no_prompt()
        wait(lambda: not active_request(), 'disconnected caller request retired')
        assert not list(images.iterdir())
        record('caller disconnect dismisses its permission window without publishing a PNG')

        if result['fullscreen_notes']:
            notes = wait(lambda: desktop.window('org.luma.Probe'), 'Notes is visible for fullscreen')
            titlebar = HELPERS['read'](directory/'qt-ime.json')['chrome']['chrome']
            desktop.click(notes, titlebar['fullscreen'])
            wait(lambda: (w := desktop.window('org.luma.Probe')) and w['fullscreen'] and not w['layout_pending'],
                 'Notes fullscreen layout presented')
            desktop.send('mousemove', 300, 300)
        handle = await client.request()
        window = consent(handle, 'new real consent for approval')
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
        region = (0, 35, shot.width, shot.height-105)
        expected = shot.crop(region).tobytes()

        def matching_desktop():
            reference = frame('03-without-consent')
            return reference.size == shot.size and reference.crop(region).tobytes() == expected

        # The local and remote reads are taken independently of the screenshot.
        # The Notes caret may have changed phase in the meantime.
        wait(matching_desktop, 'the screenshot matches a local desktop frame', timeout=4)
        assert frame('04-matching-desktop').getextrema() != ((0, 0),)*3
        record('one explicit approval returns a private native-pixel PNG after the prompt is retired')
        if desktop.remote:
            expected = shot.crop((64, 80, 704, 518)).tobytes()

            def matching_rfb():
                decoded = LOCK['REMOTE_STRIP'](desktop.remote, 64, 640, 438, y=80)
                return decoded if decoded.tobytes() == expected else None

            decoded = wait(matching_rfb, 'the screenshot matches an authenticated RFB frame', timeout=4)
            decoded.save(directory/'decoded-rfb.png')
            record('the approved PNG matches pixels independently decoded from authenticated RFB')

        handle = await client.request()
        consent(handle, 'open prompt before locking')
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the real lock is active')
        assert not control.request('metrics')['presented_windows']
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').exists(), 'the protected locker has keyboard focus')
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
        consent(handle, 'new prompt to test lock epoch')
        for marker in commands.iterdir():
            marker.unlink()
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'second real lock')
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').exists(), 'replacement locker has keyboard focus')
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
        consent(handle, 'confirmation is visible on the shown desktop')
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


def resize_private_output(desktop, size):
    # The viewer enforces a larger minimum. Both input paths use this private Xvfb window.
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desktop.session['host_window']), *map(str, size)],
                   env=desktop.env, check=True, timeout=5)
    wait(lambda: any((output['width'], output['height']) == size for output in desktop.state()['outputs']),
         'the resized private output')


async def exercise_compact_consent(desktop, directory, _commands, result, record):
    session, control = desktop.session, desktop.control
    images = Path(session['runtime'])/'screenshots'
    description = 'One image of all displays will be sent to the requesting application.'
    # The Dock compacts to preserve 152 pixels of work area on a 280px output.
    # Use a shorter private output so the explanation still requires scrolling.
    compact_size = (320, 220)
    resize_private_output(desktop, compact_size)
    Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    a11y = Accessibility(session, directory)
    bus = await MessageBus(bus_address=session['dbus_address']).connect()
    try:
        client = PortalClient(bus)
        await client.init()

        def inspect(label):
            area = desktop.state()['outputs'][0]['work_area']

            def ready():
                window = desktop.window(PROMPT)
                if not window or window['layout_pending'] or not window['active']:
                    return None
                geometry = result.setdefault('consent_geometry', {})[label] = {
                    'work_area': area,
                    'window': {key: window[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')},
                }
                if any(not area[axis] <= window[axis] < window[axis]+window[size] <= area[axis]+area[size]
                       for axis, size in (('x', 'width'), ('y', 'height'))):
                    return None
                shown = [node for node in a11y.snapshot()
                         if not node.get('error') and 'showing' in node['states'] and 'rect' in node]
                bounds = next((node['rect'] for node in shown if node['name'] == 'Screenshot Request'
                               and node['rect'][2:] == [window['width'], window['height']]), None)
                if bounds is None:
                    return None
                nodes = {node['name']: node['rect'] for node in shown}
                boxes = geometry['controls'] = {}
                for name in ('Cancel', 'Allow Once'):
                    if name not in nodes:
                        return None
                    x, y, width, height = nodes[name]
                    x, y = x-bounds[0], y-bounds[1]
                    boxes[name] = dict(x=x, y=y, width=width, height=height)
                    if not (0 <= x < x+width <= window['width'] and 0 <= y < y+height <= window['height']):
                        return None
                return window, bounds, boxes

            capture(session['display'], session['xauthority'], directory/f'{label}.png', session['host_window'])
            geometry = wait(ready, f'the consent buttons fit at {label} size')
            capture(session['display'], session['xauthority'], directory/f'{label}.png', session['host_window'])
            return geometry

        async def request():
            handle = await client.request()
            requests = lambda: HELPERS['read'](directory/'portal-state.json').get('requests', [])
            pid = snapshot_process(requests, handle)
            a11y.request('retarget', pid=pid)
            window = wait(lambda: (w := desktop.window(PROMPT)) and w['active'] and w, 'actual consent')
            wait(lambda: window['id'] in control.request('metrics')['presented_windows'], 'consent frame presented')
            if qt := result.get('consent_qt'):
                assert pid == snapshot_process(requests, handle, qt)
            return handle

        handle = await request()
        window, bounds, buttons = inspect('short')
        before = node['rect'] if (node := a11y.find(description)) else None
        desktop.send('key', 'Page_Down')
        after = wait(lambda: rect if (node := a11y.find(description)) and (rect := node['rect'])
                     and (before is None or rect[1] < before[1]) else None,
                     'the actual Page Down scrolls the consent explanation')
        assert after[1]+after[3]-bounds[1] <= buttons['Allow Once']['y'], (after, bounds, buttons)
        result['explanation_scroll'] = {'before': before, 'after': after}
        capture(session['display'], session['xauthority'], directory/'explanation.png', session['host_window'])
        record('the tiny consent prompt fixes both actions in view and lets the explanation scroll independently')

        resize_private_output(desktop, (640, 490))
        wide, _, _ = inspect('wide')
        assert wide['id'] == window['id'] and wide['height'] > window['height']
        resize_private_output(desktop, compact_size)
        current, _, buttons = inspect('short-again')
        assert current['id'] == window['id'] and current['height'] == window['height']
        desktop.click(current, buttons['Cancel'])
        assert await client.response(handle) == [1, {}] and not list(images.iterdir())
        record('the same prompt can expand and shrink again before an actual Cancel click')

        if result['consent_order']:
            from validation_portal_order import cancel_first

            # Establish that Return actually selects Cancel before appending
            # a complete pointer gesture to the same WebSocket message.
            for label in ('cancel_only', 'cancel_first'):
                handle = await request()
                current, _, buttons = inspect(label)
                with cancel_first(desktop, a11y, current, buttons['Allow Once'], result, label) as evidence:
                    response = await client.response(handle)
                    evidence.update(status=response[0], outputs=list(response[1]), files=len(list(images.iterdir())))
                assert response == [1, {}] and not evidence['files'], evidence
                record('the default Cancel key dismisses the prompt while AT-SPI consumes the previous key'
                       if label == 'cancel_only' else 'the cancellation survives a later Allow Once click')

        handle = await request()
        current, _, buttons = inspect('confirm')
        desktop.click(current, buttons['Allow Once'])
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'uri'}, (response, values)
        path = Path(unquote(urlsplit(values['uri'].value).path))
        assert path.parent == images and stat.S_IMODE(path.stat().st_mode) == 0o600
        with Image.open(path) as approved:
            assert approved.size == compact_size
        record('a real Allow Once click in the short prompt publishes the requested private screenshot')
    finally:
        a11y.close()
        bus.disconnect()
        await bus.wait_for_disconnect()


async def hold_picker(desktop, access, images, client, handle, window, label, initial, changed, result, record):
    from validation_portal_order import held_button

    evidence = result['held_selection'] = {}
    access.node(initial)
    gesture = result['hold_picker']
    if gesture == 'pointer':
        with held_button(desktop, access, window, label, evidence):
            desktop.send('key', 'Right')
            access.node(changed)
            evidence['changed'] = True
    elif gesture == 'keyboard':
        desktop.send('keydown', 'Return')
        try:
            desktop.send('key', 'Right')
            access.node(changed)
            evidence['changed'] = True
        finally:
            desktop.send('keyup', 'Return')
    else:
        assert gesture == 'enter-pair'
        # Two real depressed keys. The old keypad press lost its focus,
        # so its release must not finish a newer Return gesture.
        desktop.send('keydown', 'KP_Enter')
        try:
            desktop.send('key', 'Tab', 'Shift_L+Tab')
            access.node('Desktop snapshot. Use the arrow keys to move the selection.', focused=True)
            desktop.send('keydown', 'Return')
        finally:
            desktop.send('keyup', 'KP_Enter')
    try:
        await asyncio.sleep(.35)
        reply = client.replies.get(handle)
        evidence.update(status=reply[0] if reply else None, outputs=list(reply[1]) if reply else [],
                        files=len(list(images.iterdir())))
        current = desktop.window(PROMPT)
        assert current and current['id'] == window['id'] and reply is None and not evidence['files'], evidence
    finally:
        if gesture == 'enter-pair':
            desktop.send('key', 'Tab', 'keyup', 'Return', 'key', 'Shift_L+Tab')
    if gesture != 'enter-pair':
        desktop.send('key', 'Left')
    access.node(initial)
    record('a changed selection or a mismatched release cannot authorize a held picker decision')


async def picker_order(desktop, access, images, client, open_picker, action, result, record):
    from validation_portal_order import button_box, cancel_first, focus_cancel

    for label in ('cancel_only', 'cancel_first'):
        handle, window = await open_picker()
        focus_cancel(desktop, access)
        button = button_box(access, window['title'], action)
        with cancel_first(desktop, access, window, button, result, label) as evidence:
            response = await client.response(handle)
            evidence.update(status=response[0], outputs=list(response[1]), files=len(list(images.iterdir())))
        assert response == [1, {}] and not evidence['files'], evidence
        wait(lambda: not desktop.window(PROMPT), 'the canceled picker retired')
    record('the picker keeps a keyboard cancellation ahead of a later pointer approval during AT-SPI input')


def snapshot_process(requests, handle, qt=None, previous=None):
    pid = wait(lambda: next((row['pid'] for row in requests() if row['handle'] == handle
                             and row['pid'] and row['pid'] != previous), None),
               'the active request owns the expected dialog process')
    if qt and (previous is None or qt.get('picker_lib')):
        stage = 'consent' if previous is None else 'picker'
        qt[stage][pid] = upstream_qt_mappings(pid, Path(qt[stage+'_lib']))
    return pid


async def exercise_pick_color(desktop, directory, commands, result, record):
    session, control = desktop.session, desktop.control
    images = Path(session['runtime'])/'screenshots'
    compact = result['compact_color']
    if compact:
        resize_private_output(desktop, (320, 360))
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

    notes = wait(lambda: desktop.window('org.luma.Probe'), 'Notes ready before hiding apps')
    if result['dual_output']:
        # Show Desktop paints a border on both sides of the output seam.
        # Minimize Notes to expose the two exact wallpaper pixels instead.
        activate_window_menu(control, directory, notes['id'], desktop.send, operation='minimize')
        wait(lambda: any(w['id'] == notes['id'] and w['minimized'] for w in desktop.state()['windows']),
             'Notes is minimized without painting the Show Desktop borders')
    else:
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
        expected = bytes((*left, *right))
        evidence = result['rfb_fixture_pixels'] = {'expected': list(expected)}

        def updated_strip():
            decoded = LOCK['REMOTE_STRIP'](desktop.remote, center-1, 2, 1, y=y).tobytes()
            evidence.setdefault('first', list(decoded))
            evidence['last'] = list(decoded)
            return decoded == expected

        wait(updated_strip, 'authenticated RFB delivers the fixture colors already visible on the host')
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
            qt = result.get('color_qt')
            consent = snapshot_process(requests, handle, qt) if qt else None
            desktop.send('key', 'Tab', 'space')
            picker = wait(lambda: active('Pick a Color'), 'actual snapshot picker after consent')
            if qt:
                snapshot_process(requests, handle, qt, consent)
            areas = [item['work_area'] for item in desktop.state()['outputs']]
            assert any(area['x'] <= picker['x'] and picker['x']+picker['width'] <= area['x']+area['width']
                       and area['y'] <= picker['y'] and picker['y']+picker['height'] <= area['y']+area['height']
                       for area in areas), (picker, areas)
            return handle, picker

        def inspect_picker(handle):
            a11y.request('retarget', pid=snapshot_process(requests, handle))

        def local_box(rect, bounds):
            return dict(x=rect[0]-bounds[0], y=rect[1]-bounds[1], width=rect[2], height=rect[3])

        canceled = await client.request('PickColor')
        wait(lambda: active('Color Request'), 'rejectable color consent window')
        if qt := result.get('color_qt'):
            snapshot_process(requests, canceled, qt)
        desktop.send('key', 'Return')
        assert await client.response(canceled) == [1, {}]
        no_portal_window()
        record('the default confirmation action cancels before opening a snapshot')

        if result['picker_order']:
            async def accessible_picker():
                handle, picker = await open_picker()
                inspect_picker(handle)
                return handle, picker

            await picker_order(desktop, a11y, images, client, accessible_picker, 'Use Color', result, record)

        handle, picker = await open_picker()
        wait(lambda: picker['id'] in control.request('metrics')['presented_windows'], 'picker frame is presented')
        frame('02-picker')
        inspect_picker(handle)
        a11y.node(f'{center}, {y}')
        if result['hold_picker']:
            await hold_picker(desktop, a11y, images, client, handle, picker, 'Use Color',
                              f'{center}, {y}', f'{center+1}, {y}', result, record)
        a11y.node('#%02X%02X%02X' % right)
        loupe = a11y.node('Magnified pixels')
        confirm = None
        if compact:
            def geometry(window, label):
                evidence = result.setdefault('compact_geometry', {})[label] = {
                    'window': {key: window[key] for key in ('x', 'y', 'width', 'height', 'buffer')},
                }
                names = ('Desktop snapshot. Use the arrow keys to move the selection.', 'Magnified pixels',
                         f'{center}, {y}', '#%02X%02X%02X' % right, 'Cancel', 'Use Color')

                def laid_out():
                    nodes = {node['name']: node['rect'] for node in a11y.snapshot()
                             if not node.get('error') and 'showing' in node['states'] and 'rect' in node}
                    if 'Pick a Color' not in nodes or any(name not in nodes for name in names):
                        return None
                    bounds = nodes['Pick a Color']
                    controls = evidence['controls'] = {name: local_box(nodes[name], bounds) for name in names}
                    for box in controls.values():
                        x, top, width, height = (box[key] for key in ('x', 'y', 'width', 'height'))
                        if not (0 <= x < x+width <= window['width'] and 0 <= top < top+height <= window['height']):
                            return None
                    return controls

                return wait(laid_out, f'all controls and the original sample fit at {label} size')

            geometry(picker, 'initial')
            record('the compact window contains the overview, magnifier, sample and both actions')
            for size, label in (((640, 490), 'expanded'), ((320, 360), 'restored'), ((320, 280), 'shortest')):
                previous = picker
                resize_private_output(desktop, size)

                def fitted():
                    if (current := active('Pick a Color')) and not current['layout_pending']:
                        area = desktop.state()['outputs'][0]['work_area']
                        if current['width'] == area['width'] and current['height'] == area['height']:
                            assert current['id'] == previous['id'], current
                            return current

                picker = wait(fitted, 'the same picker follows the resized output')
                controls = geometry(picker, label)
            frame('compact-shortest')
            record('the same picker preserves its original source pixel through width and height changes')
            sample_box = controls['Magnified pixels']
            cell = sample_box['width']/11
            desktop.click(picker, dict(x=sample_box['x']+4.5*cell, y=sample_box['y']+5.5*cell, width=0, height=0))
            confirm = controls['Use Color']
        elif desktop.remote:
            bounds = a11y.node('Pick a Color')['rect']
            rect = loupe['rect']
            desktop.click(picker, dict(x=rect[0]-bounds[0]+45, y=rect[1]-bounds[1]+55, width=1, height=1))
        else:
            desktop.send('key', 'Left')
        a11y.node(f'{center-1}, {y}')
        a11y.node('#%02X%02X%02X' % left)
        desktop.send('key', 'Right')
        a11y.node(f'{center}, {y}')
        desktop.send('key', 'Left')
        a11y.node(f'{center-1}, {y}')
        frame('03-selected-adjacent-pixel')
        record('the magnifier and keyboard support selection of a single adjacent pixel')

        # Changes outside the picker must not change what an already reviewed coordinate means.
        if confirm:
            desktop.click(picker, confirm)
        else:
            scale = desktop.state()['outputs'][0]['scale']
            sample_x = 45
            covers_sample_column = picker['x'] <= sample_x/scale < picker['x']+picker['width']
            sample_y = next(row for row in range(32, original.height-105)
                            if (not covers_sample_column or not picker['y'] <= row/scale < picker['y']+picker['height'])
                            and original.getpixel((sample_x, row)) == left)
            set_wallpaper(right, left)
            wait(lambda: frame('04-changed-wallpaper').getpixel((sample_x, sample_y)) == right,
                 'an exposed wallpaper pixel changes while the picker is open')
            desktop.send('key', 'Return')
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'color'} and values['color'].signature == '(ddd)'
        assert values['color'].value == [channel/255 for channel in left]
        assert not list(images.iterdir())
        result['sample'] = dict(coordinate=[center-1, y], rgb=list(left), normalized=values['color'].value)
        record('the standard response contains only the selected snapshot RGB and creates no screenshot file')
        if compact:
            resize_private_output(desktop, (320, 360))

        handle, _ = await open_picker()
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        no_portal_window()
        wait(lambda: not requests(), 'closing the request retires the picker')
        record('Request.Close dismisses the picker without delivering its selection')

        handle, picker = await open_picker()
        if compact:
            inspect_picker(handle)
            bounds = a11y.node('Pick a Color')['rect']
            preview = local_box(a11y.node('Desktop snapshot. Use the arrow keys to move the selection.')['rect'], bounds)
            fraction = min(preview['width']/original.width, preview['height']/original.height)
            projected = original.width * fraction
            desktop.click(picker, dict(x=preview['x']+(preview['width']-projected)/2+projected/4,
                                       y=preview['y']+preview['height']/2, width=0, height=0))

            def selected_overview_pixel():
                for node in a11y.snapshot():
                    match = re.fullmatch(r'(\d+), (\d+)', node.get('name', ''))
                    if match:
                        column, row = map(int, match.groups())
                        if abs(column-original.width/4) <= 1/fraction+1 and abs(row-y) <= 1/fraction+1:
                            return column, row

            column, row = wait(selected_overview_pixel, 'clicking the compact overview maps to the original canvas')
            a11y.node('#%02X%02X%02X' % original.getpixel((column, row)))
            result['overview_sample'] = [column, row]
            desktop.click(picker, local_box(a11y.node('Cancel')['rect'], bounds))
        else:
            desktop.send('key', 'Escape')
        assert await client.response(handle) == [1, {}] and not list(images.iterdir())
        no_portal_window()
        record('the compact overview supports point selection and Cancel without publishing' if compact
               else 'Escape dismisses the picker and reports cancellation')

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


async def exercise_region(desktop, directory, commands, result, record):
    session, control = desktop.session, desktop.control
    images = Path(session['runtime'])/'screenshots'
    compact = result['compact_region']

    if compact:
        resize_private_output(desktop, (320, 360))
    outputs = desktop.state()['outputs']
    target = directory/'config/wallpaper.png'
    right = target.with_name('wallpaper-output-'+hashlib.sha256(b'winit-right').hexdigest()+'.png')
    initial = ('#1374AE', '#D45528', '#326152', '#B34672')
    changed = ('#684025', '#469045', '#6E2040', '#235397')

    def wallpaper(colors):
        def write(path, indexed_colors):
            first, second, third, fourth = indexed_colors
            image = Image.new('RGB', (640, 400), first)
            draw = ImageDraw.Draw(image)
            draw.rectangle((320, 0, 639, 199), fill=second)
            draw.rectangle((0, 200, 319, 399), fill=third)
            draw.rectangle((320, 200, 639, 399), fill=fourth)
            staged = path.with_suffix('.next')
            image.save(staged, format='PNG')
            staged.chmod(0o600)
            staged.replace(path)
        a, b, c, d = colors
        if len(outputs) == 2:
            write(target, (a, a, c, c))
            write(right, (b, b, d, d))
        else:
            write(target, colors)

    def frame(name):
        return capture(session['display'], session['xauthority'], directory/(name+'.png'), session['host_window'])

    def painted(name, color):
        return wait(lambda: shot if (shot := frame(name)).getpixel((20, 60)) == tuple(bytes.fromhex(color[1:])) else None,
                    'the changed wallpaper is visible on the actual desktop')

    def portal_window(title):
        window = desktop.window(PROMPT)
        return window if window and window['title'] == title and window['active'] else None

    def requests():
        return HELPERS['read'](directory/'portal-state.json').get('requests', [])

    wait(lambda: desktop.window('org.luma.Probe'), 'Notes ready before showing the desktop')
    desktop.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
    wait(lambda: not desktop.window('org.luma.Probe'), 'underlying app is hidden')
    wallpaper(initial)
    original = painted('01-region-source', initial[0])
    if len(outputs) == 2:
        expected = tuple(bytes.fromhex(initial[1][1:]))
        original = wait(lambda: shot if (shot := frame('01-region-source')).getpixel((1000, 60)) == expected else None,
                        'right virtual output has its independent background')

    Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    a11y = Accessibility(session, directory)
    bus = await MessageBus(bus_address=session['dbus_address']).connect()
    try:
        client = PortalClient(bus)
        await client.init()

        async def open_region():
            handle = await client.request(interactive=True)
            wait(lambda: portal_window('Screenshot Request'), 'interactive screenshot consent')
            qt = result.get('region_qt')
            consent = snapshot_process(requests, handle, qt) if qt else None
            desktop.send('key', 'Tab', 'space')
            window = wait(lambda: portal_window('Select Screenshot Area'), 'interactive portal selects a real region')
            pid = snapshot_process(requests, handle, qt, consent)
            a11y.request('retarget', pid=pid)
            return handle, window

        if result['picker_order']:
            await picker_order(desktop, a11y, images, client, open_region, 'Capture', result, record)

        handle, window = await open_region()
        assert not list(images.iterdir())
        w, h = original.size
        a11y.node(f'{w//4}, {h//4} · {w//2} × {h//2}')
        if result['hold_picker']:
            await hold_picker(desktop, a11y, images, client, handle, window, 'Capture',
                              f'{w//4}, {h//4} · {w//2} × {h//2}', f'{w//4+1}, {h//4} · {w//2} × {h//2}',
                              result, record)
        desktop.send('key', 'Right', 'Down', 'Shift_L+Right', 'Shift_L+Up')
        selection = f'{w//4+1}, {h//4+1} · {w//2+1} × {h//2-1}'
        a11y.node(selection)
        record('the standard interactive request offers accessible, pixel-exact keyboard movement and resizing')

        bounds = a11y.node('Select Screenshot Area')['rect']
        preset = a11y.node('Select All')['rect']
        capture_button = None
        if compact:
            frame('compact-region-controls')
            area = outputs[0]['work_area']
            evidence = result['compact_geometry'] = {
                'work_area': area,
                'window': {key: window[key] for key in ('x', 'y', 'width', 'height', 'buffer')},
                'controls': {},
            }
            for axis, extent in (('x', 'width'), ('y', 'height')):
                assert area[axis] <= window[axis] < window[axis]+window[extent] <= area[axis]+area[extent], evidence
            for label in ('Screenshot preview', 'Select All', 'Cancel', 'Capture', selection):
                x, y, width, height = a11y.node(label)['rect']
                x, y = x-bounds[0], y-bounds[1]
                box = evidence['controls'][label] = dict(x=x, y=y, width=width, height=height)
                assert 0 <= x < x+width <= window['width'] and 0 <= y < y+height <= window['height'], evidence
                if label == 'Capture':
                    capture_button = box
            controls = evidence['controls']
            assert controls['Screenshot preview']['height'] >= 80, evidence
            assert controls['Select All']['x']+controls['Select All']['width'] <= controls[selection]['x'], evidence
            assert controls[selection]['y']+controls[selection]['height'] <= controls['Screenshot preview']['y'], evidence
            record('the compact work area leaves the preview and every action fully visible')

            def resize_picker(size, phase):
                resize_private_output(desktop, size)

                def fitted():
                    state = desktop.state()
                    output, = state['outputs']
                    if (output['width'], output['height']) != size or output.get('pending_configuration_id') is not None:
                        return None
                    if output['configuration_id'] != output['presented_configuration_id']:
                        return None
                    area = evidence[phase+'_work_area'] = output['work_area']
                    current = next((w for w in state['windows'] if w['id'] == window['id']
                                    and w['active'] and w['mapped'] and w['visible'] and w['buffer']
                                    and w['app_id'] == PROMPT and w['title'] == 'Select Screenshot Area'), None)
                    if not current or current['layout_pending']:
                        return None
                    evidence[phase+'_window'] = {k: current[k] for k in ('x', 'y', 'width', 'height', 'buffer')}
                    # Both sizes fit below the selector's 860 x 590 cap. The
                    # Dock can change its reservation between these two modes.
                    if all(current[k] == area[k] for k in ('x', 'y', 'width', 'height')):
                        return current

                return wait(fitted, f'the same picker fills the {phase} work area')

            larger = resize_picker((640, 490), 'expanded')
            assert larger['width'] > window['width'] and larger['height'] > window['height'], evidence
            a11y.node(selection)
            window = resize_picker((320, 360), 'restored')
            assert evidence['restored_work_area'] == area and evidence['restored_window'] == evidence['window'], evidence
            bounds = a11y.node('Select Screenshot Area')['rect']
            preset = a11y.node('Select All')['rect']
            a11y.node(selection)
            record('the original snapshot and pixel selection survive display expansion and return to compact size')
        desktop.click(window, dict(x=preset[0]-bounds[0], y=preset[1]-bounds[1], width=preset[2], height=preset[3]))
        a11y.node(f'0, 0 · {w} × {h}')
        assert not list(images.iterdir())
        record('Select All restores the full snapshot bounds without publishing a file')
        preview = a11y.node('Screenshot preview')['rect']
        offset_x = preview[0]-bounds[0]
        offset_y = preview[1]-bounds[1]
        ratio = min(preview[2]/w, preview[3]/h)
        width, height = w*ratio, h*ratio
        offset_x += (preview[2]-width)/2
        offset_y += (preview[3]-height)/2
        def host_point(horizontal, vertical):
            scale = outputs[0]['scale']
            x = window['x']-window['geometry_offset']['x']+offset_x+horizontal*width
            y = window['y']-window['geometry_offset']['y']+offset_y+vertical*height
            return round(x*scale), round(y*scale)

        departure, arrival = host_point(.74, .68), host_point(.27, .26)
        desktop.send('mousemove', *departure, 'mousedown', 1, 'mousemove', *arrival, 'mouseup', 1)

        def read_selection():
            for node in a11y.snapshot():
                match = re.fullmatch(r'(\d+), (\d+) · (\d+) × (\d+)', node.get('name', ''))
                if match:
                    x, y, width, height = map(int, match.groups())
                    if .24*w <= x <= .30*w and .23*h <= y <= .29*h and .43*w <= width <= .51*w and .38*h <= height <= .46*h:
                        return x, y, width, height
            return None

        x, y, width, height = wait(read_selection, 'the reverse drag is applied to the exact source rectangle')
        frame('02-region-selection')
        assert x < w//2 < x+width and y < h//2 < y+height
        expected = original.crop((x, y, x+width, y+height))
        # A raw RFB frame can include the host cursor. Leave it outside the comparison area.
        wallpaper(changed)
        if capture_button:
            desktop.click(window, capture_button)
        else:
            desktop.send('mousemove', 20, 60)
            painted('03-desktop-changes', changed[0])
            desktop.send('key', 'Return')
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'uri'}
        uri = urlsplit(values['uri'].value)
        path = Path(unquote(uri.path))
        assert uri.scheme == 'file' and uri.netloc == '' and path.parent == images
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with Image.open(path) as crop:
            assert crop.size == (width, height) and crop.convert('RGB').tobytes() == expected.tobytes()
        shutil.copyfile(path, directory/'04-region.png')
        result['region'] = dict(x=x, y=y, width=width, height=height, png_sha256=sha(path))
        record('reverse dragging across the center produces exactly the original selected subset as a private PNG')
        if desktop.remote:
            desktop.send('mousemove', 20, 60)
            wait(lambda: window['id'] not in control.request('metrics')['presented_windows'],
                 'the submitted desktop frame excludes the selector')
            def same_remote_pixels():
                current = frame('05-current-desktop').crop((x, y, x+width, y+height))
                decoded = LOCK['REMOTE_STRIP'](desktop.remote, x, width, height, y=y)
                decoded.save(directory/'06-rfb-decoded.png')
                if decoded.tobytes() == current.tobytes() and current.tobytes() != expected.tobytes():
                    return True
                return False
            wait(same_remote_pixels, 'RFB pixel stream catches up to the changed desktop')
            record('independent RFB pixels reflect the changed desktop while the approved crop retains its snapshot')

        handle, _ = await open_region()
        desktop.send('key', 'Escape')
        assert await client.response(handle) == [1, {}] and list(images.iterdir()) == [path]
        record('canceling a region selection creates no PNG')

        handle, _ = await open_region()
        await client.call(FRONTEND, handle, REQUEST, 'Close')
        wait(lambda: not requests() and not desktop.window(PROMPT), 'closed region request and window retire')
        assert list(images.iterdir()) == [path]
        record('a closed request discards the region preview')

        handle, _ = await open_region()
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'real lock while choosing the region')
        assert await client.response(handle) == [2, {}] and list(images.iterdir()) == [path]
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').exists(), 'locker keyboard focus established')
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'test locker accepts credential')
        assert not desktop.window(PROMPT) and not requests()
        record('locking closes the region picker and invalidates its snapshot after unlock')
    finally:
        a11y.close()
        bus.disconnect()
        await bus.wait_for_disconnect()


async def run(args, base, result, record, launch, product):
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
    if not args.installed_bundle:
        extra += ['--profile', args.profile]
    if args.upstream_portal_version:
        extra += ['--upstream-portal-version', args.upstream_portal_version]
    if args.dual_output:
        extra += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
    region_mode = args.region or args.compact_region
    color_mode = args.pick_color or args.compact_color
    env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if color_mode or region_mode or args.compact_consent else None
    profile = None
    if not (color_mode or region_mode or args.compact_consent):
        # The reference is read after the PNG. Notes animates its window
        # border when the prompt returns focus, so a transient frame may
        # never recur. Keep every pixel in the comparison in both layouts.
        result['reduce_motion'] = not (args.fullscreen_notes or args.animated_notes)
        if result['reduce_motion']:
            profile = base/'profile'
            SessionProfile(profile).close()
            preference = profile/'config/luma/appearance.json'
            preference.parent.mkdir(mode=0o700, exist_ok=True)
            write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    with launch(directory, home, profile, remote=args.remote_input, extra_args=extra, extra_env=env) as (_, session):
        if args.installed_bundle:
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            proof['verify_compositor'](session, product, result['installed_bundle'])
            result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
        elif args.upstream_portal_version:
            from portal_upstream_runtime import verify as verify_upstream

            frontend = Path('/proc', str(session['portal_frontend_pid']), 'exe').resolve(strict=True)
            assert frontend == verify_upstream()/'libexec/xdg-desktop-portal'
            result['frontend_sha256'] = sha(frontend)
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, directory, control) if args.remote_input else None
            try:
                desktop = HELPERS['Desktop'](directory, session, control, remote)
                assert len(desktop.state()['outputs']) == (2 if args.dual_output else 1)
                exercise_path = exercise_region if region_mode else exercise_pick_color if color_mode else exercise
                if args.compact_consent:
                    exercise_path = exercise_compact_consent
                await exercise_path(desktop, directory, commands, result, record)
            finally:
                if remote:
                    remote.close(control)
    record('the session supervisor removes the private screenshot directory at retirement')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--upstream-portal-version', choices=('1.22.1',))
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--consent-qt', choices=('luma', 'upstream'),
                        help='check the runtime of each standard screenshot approval process')
    parser.add_argument('--consent-order', action='store_true',
                        help='exercise a default cancellation ahead of a click with an active AT-SPI key listener')
    parser.add_argument('--picker-order', action='store_true',
                        help='test cancellation ahead of a click in the approved color or region picker')
    parser.add_argument('--hold-picker', choices=('pointer', 'keyboard', 'enter-pair'),
                        help='exercise held input while the proposed capture changes')
    parser.add_argument('--picker-qt', choices=('luma', 'upstream'),
                        help='check the picker runtime and verify consent (defaults to Luma Qt)')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--pick-color', action='store_true')
    mode.add_argument('--compact-color', action='store_true')
    mode.add_argument('--region', action='store_true')
    mode.add_argument('--compact-region', action='store_true')
    mode.add_argument('--compact-consent', action='store_true')
    mode.add_argument('--late-encode', choices=('control', 'locked', 'round-trip'),
                      help='pause this desktop during PNG encoding and optionally lock before publication')
    mode.add_argument('--fullscreen-notes', action='store_true',
                      help='compare pixels with normal motion and a fullscreen Notes surface')
    mode.add_argument('--animated-notes', action='store_true',
                      help='diagnose transient focus frames with normal motion and a decorated Notes window')
    args = parser.parse_args()
    if (args.compact_region or args.compact_color or args.compact_consent) and args.dual_output:
        parser.error('compact tests use a single output')
    if args.picker_qt and not (args.pick_color or args.compact_color or args.region or args.compact_region):
        parser.error('--picker-qt requires a color or region picker')
    if args.consent_order and not (args.compact_consent and args.remote_input):
        parser.error('--consent-order requires --compact-consent --remote-input')
    if args.picker_order and not (args.remote_input and (args.pick_color or args.region) and not args.dual_output):
        parser.error('--picker-order requires a single output, --remote-input and --pick-color or --region')
    if args.hold_picker and not (args.pick_color or (args.region and args.hold_picker != 'enter-pair')):
        parser.error('--hold-picker requires --pick-color or --region, and enter-pair is specific to --pick-color')
    product, launch = ROOT, HELPERS['launch']
    if args.installed_bundle:
        store, name = args.installed_bundle
        product, bundle, launch = HELPERS['installed_launch'](store, name)
        args.profile = bundle['profile']
    base = Path(tempfile.mkdtemp(prefix='screenshot-portal-', dir=verification_root(ROOT)))
    print(base, flush=True)
    inputs = [Path(__file__), LOCK['CLIENT'], *[ROOT/name for name in (
        'scripts/run-session.py', 'scripts/portal_backend.py', 'scripts/portal_screenshot.py', 'scripts/validation.py',
        'scripts/validation_dock.py', 'scripts/validation_remote.py', 'scripts/validation_portal_order.py',
        'shell/WallpaperWindow.qml', 'shell/Probe.qml', 'ui/Luma/WindowTitleBar.qml', 'ui/Luma/MotionValue.qml',
        'scripts/profile_record.py', 'scripts/session_profile.py',
        'scripts/portal_screenshot_ui.py', 'scripts/output_observer.py', 'portal/ScreenshotConsent.qml', 'portal/luma.portal',
        'portal/ConsentButton.qml', 'portal/PickColor.qml', 'portal/SelectRegion.qml', 'scripts/verify-shell-accessibility.py',
        'tests/clients/atspi_probe.py', 'scripts/wallpaper.py',
        'dependencies/portal/frontend.json', 'dependencies/portal/source.json',
        'crates/luma-compositor/src/main.rs', 'crates/luma-compositor/src/session_lock.rs',
        'crates/luma-compositor/src/focus.rs',
        'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/window_owners.rs',
        'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/workspaces.rs',
        'crates/luma-compositor/src/screenshot.rs', 'crates/luma-compositor/src/state.rs',
        'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/render.rs')]]
    if args.upstream_portal_version:
        inputs.extend(ROOT/name for name in ('dependencies/portal/modern-source.json', 'scripts/portal_upstream_runtime.py'))
    result = dict(passed=False, checks=[], remote_input=args.remote_input, dual_output=args.dual_output,
                  consent_order=args.consent_order, picker_order=args.picker_order, fullscreen_notes=args.fullscreen_notes,
                  hold_picker=args.hold_picker,
                  pick_color=args.pick_color or args.compact_color, region_mode=args.region or args.compact_region,
                  compact_region=args.compact_region, compact_color=args.compact_color, compact_consent=args.compact_consent,
                  profile=args.profile, compositor_sha256=sha(product/'target'/args.profile/'luma-compositor'),
                  source_sha256={str(path.resolve().relative_to(ROOT)): sha(path) for path in inputs})
    if args.late_encode:
        result['late_encode'] = dict(mode=args.late_encode)
    if args.installed_bundle:
        result['installed_bundle'] = bundle
        result['product_source_sha256'] = {key: sha(product/key) for key in (
            'scripts/portal_backend.py', 'scripts/portal_screenshot_ui.py', 'scripts/portal_screenshot.py',
            'portal/ScreenshotConsent.qml', 'portal/PickColor.qml', 'portal/SelectRegion.qml', 'portal/ConsentButton.qml')}
    if (product/'scripts/portal_qt.py').is_file():
        result['portal_qt_sha256'] = sha(product/'scripts/portal_qt.py')
    if args.consent_qt or args.picker_qt:
        from qt_runtime import PREFIX, PREFIX_ENV

        prefix = product/'.local/qt-wayland' if args.installed_bundle else Path(os.environ.get(PREFIX_ENV) or PREFIX)
        libraries, = product.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
        qt_key = 'color_qt' if result['pick_color'] else 'region_qt' if result['region_mode'] else 'consent_qt'
        result[qt_key] = dict(consent_lib=str(libraries if args.consent_qt == 'upstream' else prefix/'lib'), consent={})
        if args.picker_qt:
            result[qt_key].update(picker_lib=str(libraries if args.picker_qt == 'upstream' else prefix/'lib'), picker={})
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]

    def record(check):
        print(check, flush=True)
        result['checks'].append(check)

    try:
        asyncio.run(run(args, base, result, record, launch, product))
        if args.consent_qt or args.picker_qt:
            assert result[qt_key]['consent'], 'missing consent dialog Qt evidence'
        if args.picker_qt:
            assert result[qt_key]['picker'], 'missing picker Qt evidence'
        assert before == [path_identity(path) for path in reference]
        record('the reference display paths retain their identities')
        result['passed'] = True
    finally:
        if args.installed_bundle:
            record_bundle_seal(result, store, name, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('Screenshot acceptance failed. See result.json.')


if __name__ == '__main__':
    main()
