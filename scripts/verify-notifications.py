#!/usr/bin/env python3
"""Exercise session notifications through real D-Bus clients and Shell input."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import time

from capture import capture
from control_client import ControlClient
from portal_runtime import verify
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus

NAME = 'org.freedesktop.Notifications'
PATH = '/org/freedesktop/Notifications'


async def exercise(desk, a11y, record):
    run, state, send = desk.run, desk.state, desk.send
    address = desk.session['dbus_address']
    owner = await MessageBus(bus_address=address).connect()
    stranger = await MessageBus(bus_address=address).connect()
    signals = []
    other_signals = []

    def gather(target):
        def receive(message):
            if message.message_type == MessageType.SIGNAL and message.interface == NAME:
                target.append((message.member, *message.body))
        return receive

    owner.add_message_handler(gather(signals))
    stranger.add_message_handler(gather(other_signals))
    await stranger.call(Message(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
                                interface='org.freedesktop.DBus', member='AddMatch', signature='s',
                                body=[f"type='signal',interface='{NAME}'"]))

    async def call(bus, member, signature='', body=None, *, error=None):
        response = await asyncio.wait_for(bus.call(Message(destination=NAME, path=PATH, interface=NAME,
                                                         member=member, signature=signature, body=body or [])), 6)
        if error:
            assert response.message_type == MessageType.ERROR and response.error_name == f'{NAME}.Error.{error}', response.body
        else:
            assert response.message_type == MessageType.METHOD_RETURN, response.body
        return response

    async def notify(title, timeout=0, replaces=0, actions=None, bus=None, error=None, body='Literal <b>body</b>'):
        response = await call(bus or owner, 'Notify', 'susssasa{sv}i',
                              ['Luma fixture', replaces, '', title, body, actions or [], {}, timeout], error=error)
        if error is None:
            assert response.signature == 'u' and response.body[0] > 0, response.body
            return response.body[0]
        return None

    async def event(expected):
        for _ in range(100):
            if expected in signals:
                return
            await asyncio.sleep(.04)
        raise AssertionError(f'Missing {expected!r}; received {signals!r}')

    def banner():
        return next((row for row in state()['windows'] if row.get('shell_panel') == 'notification' and row['visible']), None)

    def shown(title):
        a11y.node(title, 'label')
        return wait(banner, 'actual notification is on the primary output')

    def point(name):
        frame = a11y.node('Luma Notification', 'frame')
        item = a11y.node(name, 'push button')
        window = wait(banner, 'mapped banner')
        x, y, w, h = item['rect']
        fx, fy, *_ = frame['rect']
        scale = state()['outputs'][0]['scale']
        return round((window['x']+x-fx+w/2)*scale), round((window['y']+y-fy+h/2)*scale)

    def note():
        return next((row for row in state()['windows'] if row['title'] == 'Luma Notes' and row['active']), None)

    try:
        for _ in range(100):
            response = await owner.call(Message(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
                                                interface='org.freedesktop.DBus', member='NameHasOwner',
                                                signature='s', body=[NAME]))
            if response.body == [True]:
                break
            await asyncio.sleep(.05)
        caps = await call(owner, 'GetCapabilities')
        assert caps.signature == 'as' and caps.body == [['body', 'actions']]
        information = await call(owner, 'GetServerInformation')
        assert information.signature == 'ssss' and information.body[0] == 'Luma'
        notes = wait(lambda: next((row for row in state()['windows'] if row['title'] == 'Luma Notes'
                                  and row['mapped'] and (row.get('buffer') or {}).get('width')), None),
                     'test Notes application is mapped')
        activate_window_menu(desk.control, run, notes['id'], send)
        wait(lambda: note() and helpers.read(run/'qt-ime.json').get('focused'), 'Notes owns real keyboard focus')
        pin = await notify('Notification alpha')
        panel = shown('Notification alpha')
        a11y.node('Literal <b>body</b>', 'notification')
        send('key', 'a')
        wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'a', 'real keystroke reaches original Notes')
        assert note() and not panel['active']
        image = capture(desk.session['display'], desk.session['xauthority'], run/'banner.png', desk.session['host_window'])
        assert image.getpixel((panel['x']+7, panel['y']+panel['height']//2)) != image.getpixel((5, 50))
        record('standard D-Bus notification presents literal content without taking keyboard focus')

        assert await notify('Replacement title', replaces=pin) == pin
        replaced = shown('Replacement title')
        assert replaced['id'] == panel['id']
        await notify('Foreign replacement', replaces=pin, bus=stranger, error='UnknownNotification')
        await call(stranger, 'CloseNotification', 'u', [pin], error='UnknownNotification')
        assert shown('Replacement title')
        record('replacement preserves the original ID and another bus client cannot replace or close it')

        queued = await notify('Queued timeout witness', timeout=750)
        await asyncio.sleep(.9)
        assert not signals and shown('Replacement title')
        await call(owner, 'CloseNotification', 'u', [pin])
        await event(('NotificationClosed', pin, 3))
        shown('Queued timeout witness')
        await event(('NotificationClosed', queued, 1))
        wait(lambda: banner() is None, 'expired queued banner retires')
        assert not other_signals
        record('queue wait does not consume the displayed timeout, and close reasons go to the sender',
               signals=list(signals))

        original = await notify('Held dismissal')
        shown('Held dismissal')
        send('mousemove', *point('Dismiss notification'), 'mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'actual primary press is held')
        assert await notify('Replacement during press', replaces=original) == original
        shown('Replacement during press')
        send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'actual release drains')
        assert shown('Replacement during press') and note()
        if desk.remote:
            a11y.press('Dismiss notification', 'push button')
            await asyncio.sleep(.1)
            assert shown('Replacement during press') and ('NotificationClosed', original, 2) not in signals
            send('mousemove', *point('Dismiss notification'), 'click', 1)
        else:
            a11y.press('Dismiss notification', 'push button')
        await event(('NotificationClosed', original, 2))
        wait(lambda: banner() is None, 'dismissal removes the currently displayed notice')
        record('an old pressed dismiss button cannot dismiss a replacement, while an explicit new action can')

        actionable = await notify('Action witness', actions=['open', 'Show details'])
        shown('Action witness')
        send('mousemove', *point('Show details'), 'click', 1)
        await event(('ActionInvoked', actionable, 'open'))
        await event(('NotificationClosed', actionable, 2))
        assert signals[-2:] == [('ActionInvoked', actionable, 'open'), ('NotificationClosed', actionable, 2)]
        assert not other_signals and note()
        record('the original pointer action sends its key to the original client and preserves application focus')

        send('key', 'Super_L+F9')
        wait(lambda: state().get('overview'), 'the current desktop is in overview')
        floating = await notify('Notification in overview', actions=['inspect', 'Inspect'])
        shown('Notification in overview')
        send('mousemove', *point('Inspect'), 'click', 1)
        await event(('ActionInvoked', floating, 'inspect'))
        assert state().get('overview') and note()
        send('key', 'Escape')
        wait(lambda: not state().get('overview'), 'overview closes normally')
        record('notification actions remain usable above overview without changing the selected application')

        transient = await MessageBus(bus_address=address).connect()
        try:
            await notify('Short lived sender', bus=transient)
        finally:
            transient.disconnect()
            await transient.wait_for_disconnect()
        shown('Short lived sender')
        send('mousemove', *point('Dismiss notification'), 'click', 1)
        wait(lambda: banner() is None, 'notification remains dismissible after its sender exits')
        record('notification survives a one-shot sender disconnect and is still dismissible')

        queued = [await notify(f'Bounded notification {index}') for index in range(8)]
        await notify('Beyond sender queue', error='LimitsExceeded')
        await notify('Malformed actions', actions=['missing label'], error='InvalidRequest')
        for identity in queued:
            await call(owner, 'CloseNotification', 'u', [identity])
        wait(lambda: banner() is None, 'draining bounded queue removes the last banner')
        assert await notify('After queue drains') not in queued
        shown('After queue drains')
        record('sender limits and malformed actions leave the queue usable')

    finally:
        owner.disconnect()
        stranger.disconnect()
        await asyncio.gather(owner.wait_for_disconnect(), stranger.wait_for_disconnect())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'notifications-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('NotificationBanner.qml', 'notifications.py',
              'Shell.qml', 'main.py')], ROOT/'tests/clients/atspi_probe.py', *[ROOT/'scripts'/name for name in
              ('verify-overview-accessibility.py', 'verify-session-profile.py', 'verify-shell-accessibility.py',
               'portal_runtime.py', 'validation_dock.py', 'validation_remote.py', 'capture.py')],
              *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], remote=args.remote_input, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = Accessibility(session, run)
                try:
                    wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
                    asyncio.run(exercise(desk, a11y, record))
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('private notification session exits and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
