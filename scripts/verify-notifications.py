#!/usr/bin/env python3
"""Exercise session notifications through real D-Bus clients and Shell input."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import stat
import subprocess
import sys
import time

from capture import capture
from session_profile import SessionProfile
from profile_record import write_private_json
from control_client import ControlClient
from portal_runtime import verify
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_notifications import notification_button_point, showing_event, transient_node
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

NAME = 'org.freedesktop.Notifications'
PATH = '/org/freedesktop/Notifications'


def captured_press(a11y, name):
    node = a11y.find(name, 'push button')
    return node and 'pressed' in node['states']


def receipt_time(node):
    description = node['description']
    assert description.startswith('Received '), description
    return int(time.mktime(time.strptime(description.removeprefix('Received '), '%Y-%m-%d %H:%M:%S')))


def focus_notifications(desk):
    # End reaches the rightmost keyboard target on current and older panels.
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    desk.send('key', 'End')
    target = wait(lambda: name if (name := panel().get('selected_menu')) in ('clock', 'controls', 'notifications')
                  else None, 'End reaches the last status button')
    if target == 'clock':
        desk.send('key', 'Left')
        wait(lambda: panel().get('selected_menu') == 'controls', 'Controls precedes the clock')
    if target in ('clock', 'controls'):
        desk.send('key', 'Left')


async def exercise(desk, a11y, record, center=False, compact_center=False, recovery=None, preference=None,
                   orca=None, center_height=480, live_center=None, search_center=False, history_navigation=False,
                   timed_quiet=False, message_preview=False, check_symbols=False):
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

    async def notify(title, timeout=0, replaces=0, actions=None, bus=None, error=None,
                     body='Literal <b>body</b>', app='Luma fixture', hints=None):
        response = await call(bus or owner, 'Notify', 'susssasa{sv}i',
                              [app, replaces, '', title, body, actions or [], hints or {}, timeout], error=error)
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
        if (center or compact_center or live_center is not None or recovery or orca or search_center
                or history_navigation or message_preview):
            async def close(identity):
                await call(owner, 'CloseNotification', 'u', [identity])

            if orca:
                await exercise_orca(desk, a11y, orca, record, notify, close, event, banner, shown, note)
            elif search_center:
                await exercise_center_search(desk, a11y, record, notify, close, event, note, center_height, check_symbols)
            elif history_navigation:
                await exercise_history_navigation(desk, a11y, record, notify, event, note, center_height, check_symbols)
            elif message_preview:
                await exercise_message_preview(desk, a11y, record, notify, note, center_height)
            elif timed_quiet:
                await exercise_timed_quiet(desk, a11y, record, notify, close, event, banner, shown, note,
                                           preference, recovery, center_height)
            elif center:
                await exercise_center(desk, a11y, record, notify, close, event, signals, banner, shown, note, check_symbols)
            elif compact_center or live_center is not None:
                await exercise_compact_center(desk, a11y, record, notify, event, signals, note, center_height, live_center, check_symbols)
            else:
                async def bus_owner():
                    response = await owner.call(Message(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
                                                interface='org.freedesktop.DBus', member='GetNameOwner',
                                                signature='s', body=[NAME]))
                    assert response.message_type == MessageType.METHOD_RETURN and response.body[0].startswith(':')
                    return response.body[0]

                await exercise_recovery(desk, a11y, record, notify, close, event, banner, shown, note,
                                        bus_owner, preference, recovery)
            assert not other_signals
            return
        pin = await notify('Notification alpha')
        panel = shown('Notification alpha')
        a11y.node('Luma fixture. Notification alpha. Literal <b>body</b>', 'notification')
        send('key', 'a')
        wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'a', 'real keystroke reaches original Notes')
        assert note() and not panel['active']
        image = capture(desk.session['display'], desk.session['xauthority'], run/'banner.png', desk.session['host_window'])
        assert image.getpixel((panel['x']+7, panel['y']+panel['height']//2)) != image.getpixel((5, 50))
        record('standard D-Bus notification presents literal content without taking keyboard focus')

        if check_symbols:
            output = state()['outputs'][0]
            assert 76 <= panel['height'] <= 96, panel
            assert panel['x'] + panel['width'] == output['width'] - 16
            assert await notify('Long reminder', replaces=pin, body='Meeting notes and next steps. ' * 16,
                                actions=['read', 'Read', 'later', 'Later', 'done', 'Done']) == pin
            shown('Long reminder')
            expanded = wait(lambda: b if (b := banner()) and panel['height'] < b['height'] <= 156 else None,
                            'the same notification grows to fit a long preview and actions')
            assert expanded['id'] == panel['id'] and expanded['x'] == panel['x']
            scale = output['scale']
            for label in ('Read', 'Later', 'Done'):
                x, y = point(label)
                assert expanded['x'] <= x/scale < expanded['x']+expanded['width']
                assert expanded['y'] <= y/scale < expanded['y']+expanded['height']
            capture(desk.session['display'], desk.session['xauthority'], run/'long-banner.png',
                    desk.session['host_window'])
            record('short and long previews share the right edge and contain their actions',
                   short=panel['height'], long=expanded['height'])

        assert await notify('Replacement title', replaces=pin) == pin
        replaced = shown('Replacement title')
        assert replaced['id'] == panel['id']
        if check_symbols:
            wait(lambda: (b := banner()) and b['height'] == panel['height'], 'short replacement shrinks again')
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
        wait(lambda: captured_press(a11y, 'Dismiss notification'), 'Shell captures the press for the rendered banner')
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

        ordinary = await notify('Ordinary before upgrade', timeout=1600)
        shown('Ordinary before upgrade')
        critical_hint = {'urgency': Variant('y', 2)}
        assert await notify('Critical upgrade', timeout=500, replaces=ordinary, hints=critical_hint) == ordinary
        shown('Critical upgrade')
        await asyncio.sleep(1.7)
        assert not any(signal[:2] == ('NotificationClosed', ordinary) for signal in signals), signals
        shown('Critical upgrade')
        a11y.node('Critical. Luma fixture. Critical upgrade. Literal <b>body</b>', 'notification')
        assert note()
        capture(desk.session['display'], desk.session['xauthority'], run/'critical-banner.png', desk.session['host_window'])
        assert await notify('Ordinary after downgrade', timeout=1200, replaces=ordinary,
                            hints={'urgency': Variant('u', 2)}) == ordinary
        shown('Ordinary after downgrade')
        a11y.node('Luma fixture. Ordinary after downgrade. Literal <b>body</b>', 'notification')
        await event(('NotificationClosed', ordinary, 1))
        wait(lambda: not banner() and note(), 'the replacement respects its finite timeout')
        record('critical replacement cancels the old timer, stays visible and announces its urgency without taking focus')
        record('a non-byte urgency falls back to normal and a finite replacement timeout restarts')

        resident_hint = {'resident': Variant('b', True)}
        resident = await notify('Resident download', timeout=2500, app='Downloads', hints=resident_hint,
                                actions=['show', 'Show download'])
        shown('Resident download')
        queued = await notify('Banner after resident action')
        send('mousemove', *point('Show download'), 'click', 1)
        await event(('ActionInvoked', resident, 'show'))
        shown('Banner after resident action')
        await call(owner, 'CloseNotification', 'u', [queued])
        await event(('NotificationClosed', queued, 3))
        wait(lambda: not banner() and note(), 'the retained notice leaves the banner queue')
        await asyncio.sleep(2.6)
        assert not any(signal[0:2] == ('NotificationClosed', resident) for signal in signals)
        record('a resident action advances the banner queue and cancels its old expiration without taking focus')

        assert await notify('Resident download updated', timeout=450, replaces=resident, app='Downloads',
                            hints=resident_hint, actions=['review', 'Review updated download']) == resident
        send('key', 'Super_L+F2')
        a11y.node('Desktops menu', 'push button', focused=True)
        focus_notifications(desk)
        a11y.node('Notifications', 'push button', focused=True)
        send('key', 'Down')
        a11y.node('Do Not Disturb', 'check box', focused=True)
        send('key', 'Down')
        a11y.node('Downloads. Resident download updated. Literal <b>body</b>', focused=True)
        send('key', 'Tab', 'Tab')
        a11y.node('Review updated download', 'push button', focused=True)
        await asyncio.sleep(.5)
        send('key', 'space')
        await event(('ActionInvoked', resident, 'review'))
        assert not banner() and not any(signal[0:2] == ('NotificationClosed', resident) for signal in signals)
        a11y.node('Review updated download', 'push button', focused=True)
        record('updating a resident ID keeps its new action reachable in the center without replaying a banner')

        send('key', 'shift+Tab')
        a11y.node('Remove Resident download updated', 'push button', focused=True)
        send('key', 'space')
        await event(('NotificationClosed', resident, 2))
        wait(lambda: not a11y.find('Resident download updated', 'label'), 'the explicitly removed notice leaves the center')
        await call(owner, 'CloseNotification', 'u', [resident], error='UnknownNotification')
        send('key', 'Escape')
        def returned_to_bar():
            panel = helpers.read(run/'shell-state.json').get('top_panel', {})
            return (not panel.get('notification_center', {}).get('visible') and panel.get('native_focused')
                    and state()['dock_keyboard']['panel'] == 'menu_bar')
        wait(returned_to_bar, 'the first Escape returns focus to the borrowed menu bar')
        send('key', 'Escape')
        wait(note, 'closing the center restores the original editor')
        record('the user can close a retained notification and the sender receives the normal dismissal reason')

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


async def exercise_compact_center(desk, a11y, record, notify, event, signals, note, center_height, live_center, check_symbols):
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def popup():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        return box if box and box['width'] > 0 and box['height'] > 0 else None

    def resize(width, height):
        count = 1 if live_center is not None else 2
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width * count), str(height)], env=desk.env, check=True, timeout=5)
        def presented():
            outputs = desk.state()['outputs']
            return (len(outputs) == count and (outputs[0]['width'], outputs[0]['height']) == (width, height)
                    and outputs[0]['configuration_id'] == outputs[0]['presented_configuration_id']
                    and panel().get('width') == width)
        wait(presented, 'the primary output and top bar present at the requested size')

    def open_keyboard():
        desk.send('key', 'Super_L+F2')
        a11y.node('Desktops menu', 'push button', focused=True)
        focus_notifications(desk)
        a11y.node('Notifications', 'push button', focused=True)
        desk.send('key', 'Down')
        a11y.node('Do Not Disturb', 'check box', focused=True)

    def close_keyboard():
        desk.send('key', 'Escape')
        wait(lambda: not panel()['notification_center']['visible'] and panel()['native_focused'],
             'Escape closes the actual center and returns to the borrowed bar')
        desk.send('key', 'Escape')
        wait(note, 'the original Notes window recovers focus')

    def focus_action(label):
        for _ in range(20):
            if node := a11y.find(label, 'push button', focused=True):
                box = popup()
                x, y, w, h = node['rect']
                assert box and box['x'] <= x <= box['x']+box['width']-w
                assert box['y'] < y <= box['y']+box['height']-h
                return node
            desk.send('key', 'Tab')
            time.sleep(.09)
        raise AssertionError(f'Could not focus the full notification action {label}')

    resize(320, center_height)
    if check_symbols and center_height == 480:
        clock = panel()['clock_geometry']
        desk.send('mousemove', round(clock['x'] + clock['width']/2), 1, 'click', 1)
        a11y.node('Do Not Disturb', 'check box', focused=True)
        desk.send('key', 'Tab', 'space')
        a11y.node('Next month', 'push button')
        # The English fixture starts its weeks on Monday. Visit a month
        # that actually requires the sixth row before measuring the popup.
        import calendar
        now = time.localtime()
        for offset in range(15):
            year, month_index = divmod(now.tm_year * 12 + now.tm_mon - 1 + offset, 12)
            if len(calendar.Calendar().monthdayscalendar(year, month_index + 1)) == 6:
                break
        if offset:
            desk.send('key', *(['Right'] * offset))
        a11y.node(f'{calendar.month_name[month_index+1]} {year}', 'heading')
        expanded = wait(lambda: box if (box := popup()) and box['height'] >= 356 else None,
                        'month fits on the compact primary output')
        dock = next(row for row in desk.state()['windows'] if row.get('shell_panel') == 'dock' and row['visible'])
        assert expanded['y'] + expanded['height'] <= dock['y'], (expanded, dock)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'compact-month.png',
                desk.session['host_window'])
        desk.send('key', 'Escape')
        wait(note, 'clock returns focus to Notes')
        record('compact clock includes month navigation above the Dock', month_popup=expanded)
    open_keyboard()
    dock = next(row for row in desk.state()['windows'] if row.get('shell_panel') == 'dock' and row['visible'])
    box = wait(popup, 'the notification center has a real popup geometry')
    desk.send('key', 'space')
    wait(lambda: panel().get('notification_center', {}).get('quiet'), 'Quiet holds fixture notices in the center')

    labels = ('Review the original message and its delivery details',
              'Open the related document and continue editing it',
              'Keep this notification and remind me again tomorrow')
    actions = ['review', labels[0], 'document', labels[1], 'remind', labels[2]]
    def action_bounds():
        return {node['name']: node['rect'] for node in a11y.snapshot() if node.get('name') in labels
                and node.get('role') == 'push button'}

    body = 'The preview includes several lines of detail for a narrow desktop. ' * 7
    first = await notify('Three long notification actions', body=body, actions=actions)
    bounds = wait(lambda: b if len(b := action_bounds()) == len(labels) else None,
                  'the real history exposes all three long actions')
    record('the real popup and all three long action hitboxes are measured', popup=box, dock_top=dock['y'], actions=bounds)
    assert 0 <= box['x'] < box['x']+box['width'] <= 320 and 28 <= box['y'] < box['y']+box['height'] <= dock['y']
    assert len(bounds) == 3, bounds
    rows = [bounds[label] for label in labels]
    assert all(w >= 230 and h >= 32 for _, _, w, h in rows), rows
    assert all(before[1]+before[3] <= after[1] for before, after in zip(rows, rows[1:])), rows
    x, y, w, h = focus_action(labels[-1])['rect']
    if center_height == 240:
        assert desk.state()['outputs'][0]['scale'] == 1
        tokens = json.loads((ROOT/'ui/tokens.json').read_bytes())
        focus_rgb = tuple(bytes.fromhex(tokens['colors']['light']['focus'].removeprefix('#')))
        def full_focus_border():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            def border_at(edge):
                return max(sum(frame.getpixel((col, line)) == focus_rgb for col in range(x+6, x+w-6))
                           for line in range(edge-1, edge+2))
            edges = [border_at(y), border_at(y+h-1)]
            border_observation[:] = edges
            return edges if min(edges) > (w-12)*.75 else None
        border_observation = []
        try:
            edges = wait(full_focus_border, 'both edges of the focused notification action are rendered', 4)
        except AssertionError as error:
            raise AssertionError((x, y, w, h, border_observation)) from error
        record('the complete focused action is painted inside the shortest notification panel',
               action=[x, y, w, h], painted_border_pixels=edges)
    if not desk.remote:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'compact-notification-center.png',
                desk.session['host_window'])
    if live_center is not None:
        opening = panel()['notification_center']['opening']

        def anchored(width, height, label):
            resize(width, height)

            def current():
                info = panel()
                view = info['notification_center']
                fitted = popup()
                anchor = info[live_center.get('anchor', 'clock_geometry')]
                if not (fitted and fitted['width'] == min(420, width - 24) and view['native_focused']
                        and view['opening'] == opening and info['width'] == width):
                    return None
                expected_x = max(0, anchor['x'] + anchor['width'] - fitted['width'])
                live_center[label] = dict(expected_x=expected_x, popup=fitted)
                gap = 6 if height >= 600 and not live_center.get('legacy_status_gap') else 0
                if (abs(fitted['x'] - expected_x) <= 1 and fitted['y'] == info['height'] + gap
                        and fitted['y'] + fitted['height'] <= height):
                    return fitted

            return wait(current, f'the same notification popup follows its right anchor at {width}x{height}')

        def visible_action(fitted, label):
            def current():
                node = next((item for item in a11y.snapshot() if item.get('name') == labels[-1]
                             and item.get('role') == 'push button' and 'focused' in item.get('states', [])), None)
                if not node:
                    return None
                rect = node['rect']
                live_center[label]['action'] = dict(rect=rect, states=node['states'])
                x, y, w, h = rect
                if (fitted['x'] <= x < x+w <= fitted['x']+fitted['width']
                        and fitted['y'] <= y < y+h <= fitted['y']+fitted['height']
                        and 'showing' in node['states']):
                    return rect

            return wait(current, 'the original focused notification action remains fully visible')

        grown = anchored(900, 660, 'grown')
        pressed_rect = visible_action(grown, 'grown')
        x, y, w, h = pressed_rect
        desk.send('mousemove', round(x+w/2), round(y+h/2), 'mousedown', 1)
        wait(lambda: captured_press(a11y, labels[-1]), 'the original notification action receives a real press')
        wider = anchored(1040, 660, 'width_only')
        assert wider['x'] > grown['x']
        relocated_rect = visible_action(wider, 'width_only')
        assert relocated_rect[0] != pressed_rect[0]
        still_pressed = bool(captured_press(a11y, labels[-1]))
        x, y, w, h = relocated_rect
        desk.send('mousemove', round(x+w/2), round(y+h/2), 'mouseup', 1)
        await asyncio.sleep(.35)
        live_center['held_action'] = dict(before=pressed_rect, after=relocated_rect, still_pressed=still_pressed,
                                          signals=[list(signal) for signal in signals if signal[1] == first])
        assert not still_pressed and not live_center['held_action']['signals'], live_center['held_action']
        assert a11y.node(labels[-1], 'push button', focused=True)
        record('a held pointer action is cancelled when the popup moves, keeping the original action focused')
        def painted_to_bottom():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            if frame.size != (1040, 660):
                return False
            x, y = wider['x'], wider['y']
            # Sample the straight edge below the 24px corner on both ends.
            bottom = y + wider['height'] - 30
            equal = sum(frame.getpixel((x+offset, y+30)) == frame.getpixel((x+offset, bottom))
                        for offset in range(3, 9))
            live_center['width_only']['backdrop_pixels_matching'] = equal
            if not helpers.read(desk.run.parent/'profile/config/luma/appearance.json').get('translucent_popups'):
                return equal >= 4
            # Under glass the wallpaper and app differ. Check both edges
            # and the full range of legal panel tint values.
            tokens = helpers.read(ROOT/'ui/tokens.json')
            colors = tokens['colors']['light']
            tint = bytes.fromhex(colors['panel'][1:])
            alpha = tokens['material']['popupTintAlpha']
            samples = [frame.getpixel((x+offset, row)) for row in (y+30, bottom) for offset in range(3, 9)]
            edge = [frame.getpixel((x, row)) for row in (y+30, bottom)]
            rim = [frame.getpixel((x+1, row)) for row in (y+30, bottom)]
            live_center['width_only'].update(edge=edge, rim=rim, samples=samples)
            # The outer stroke lets the scene through. The inner stroke is
            # 60% white over the panel, independent of the scene beneath it.
            if live_center.get('legacy_border'):
                painted = edge[0] == edge[1]
            else:
                painted = all(sum(outside) < sum(inside) and all(
                    abs(channel - (153 + .4*base)) <= 6 for channel, base in zip(inside, nearby))
                    for outside, inside, nearby in zip(edge, rim, samples[::6]))
            return painted and all(
                t*alpha-2 <= v <= t*alpha + 255*(1-alpha)+2
                for pixel in samples for v, t in zip(pixel, tint))

        wait(painted_to_bottom, 'the notification background covers the resized native window')
        x, y, w, h = visible_action(wider, 'width_only')
        if not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'notification-center-anchored.png',
                    desk.session['host_window'])
        record('the same popup retains right alignment across height and width-only changes with its original action focused')
    desk.send('mousemove', round(x+w/2), round(y+h/2), 'click', 1)
    await event(('ActionInvoked', first, 'remind'))
    await event(('NotificationClosed', first, 2))
    record('a real click invokes the original action in the relocated popup' if live_center is not None
           else 'a real click invokes the full-width final action above the Dock')

    second = await notify('Keyboard notification action', body=body, actions=actions)
    focus_action(labels[-1])
    if live_center is not None:
        box = anchored(320, center_height, 'returned_short')
        visible_action(box, 'returned_short')
        record('shrinking the same popup restores the original wrapped action inside the short viewport')
    desk.send('key', 'space')
    await event(('ActionInvoked', second, 'remind'))
    await event(('NotificationClosed', second, 2))
    wait(lambda: not a11y.find(labels[-1]), 'the completed notice drops its action')
    record('Tab reveals the last wrapped action and Space invokes the original D-Bus key')
    bounds = focus_action('Clear Luma fixture history')['rect']
    desk.send('key', 'space')
    a11y.node('No notifications', 'label')
    quiet = a11y.node('Do Not Disturb', 'check box', focused=True)['rect']
    x, y, w, h = quiet
    assert box['x'] <= x <= box['x']+box['width']-w and box['y'] <= y <= box['y']+box['height']-h
    record('the app history control fits the compact popup and returns focus to Quiet when empty',
           control=bounds, returned_focus=quiet)
    if live_center is None:
        app = 'Compact grouped alerts'
        past = await notify('Closed slim notification', timeout=650, app=app)
        await event(('NotificationClosed', past, 1))
        first = await notify('Compact live alert one', app=app)
        second = await notify('Compact live alert two', app=app)
        dismiss = f'Dismiss {app} notifications'
        focus_action(dismiss)
        names = (f'Collapse {app} notifications', f'Clear {app} history', dismiss)
        group_buttons = [a11y.node(name, 'push button')['rect'] for name in names]
        bounds = popup()
        assert all(bounds['x'] <= x < x+w <= bounds['x']+bounds['width']
                   and bounds['y'] <= y < y+h <= bounds['y']+bounds['height']
                   for x, y, w, h in group_buttons), group_buttons
        assert all(left[0]+left[2] <= right[0] for left, right in zip(group_buttons, group_buttons[1:]))
        screenshot = 'notification-group-dismiss-compact.png'
        capture(desk.session['display'], desk.session['xauthority'], desk.run/screenshot, desk.session['host_window'])
        desk.send('key', 'space')
        await event(('NotificationClosed', first, 2))
        await event(('NotificationClosed', second, 2))
        a11y.node('Closed slim notification', 'label')
        record('group controls fit the narrow popup and keyboard dismissal keeps the prior archive',
               buttons=group_buttons, popup=bounds, screenshot=screenshot)
        focus_action(f'Clear {app} history')
        desk.send('key', 'space')
        a11y.node('No notifications', 'label')
    close_keyboard()
    record('leaving the scrolled center returns to the same editor')

    resize(640, 800)
    await notify('Actions on the restored wide output', actions=actions)
    open_keyboard()
    a11y.node('Actions on the restored wide output', 'label')
    wide = action_bounds()
    wide_row = [wide[label] for label in labels]
    assert max(y for _, y, _, _ in wide_row) < min(y+h for _, y, _, h in wide_row), wide
    assert all(before[0]+before[2] <= after[0] for before, after in zip(wide_row, wide_row[1:])), wide
    close_keyboard()
    record('restoring the wider output keeps all three actions in one accessible row', actions=wide)

    if live_center is not None and check_symbols:
        def open_clock():
            clock = panel()['clock_geometry']
            desk.send('mousemove', round(clock['x']+clock['width']/2), 1, 'click', 1)
            a11y.node(panel()['clock_date'], 'label')
            return wait(lambda: view['opening'] if (view := panel()['notification_center'])['native_focused']
                        else None, 'clock popup owns native focus before resize')

        # Qt dismisses popups on orientation changes. Same-orientation
        # resizes below must retain the live opening and its focus.
        previous = open_clock()
        resize(900, 660)
        wait(lambda: not panel()['notification_center']['visible'] and note(),
             'rotating the output dismisses the clock and restores editor focus')
        opening = open_clock()
        assert opening != previous
        anchored(320, 240, 'clock_short')
        wait(lambda: not a11y.find(panel()['clock_date'], 'label'), 'short viewport yields space to history')
        a11y.node('Actions on the restored wide output', 'label')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'clock-short.png',
                desk.session['host_window'])
        anchored(900, 660, 'clock_wide')
        a11y.node(panel()['clock_date'], 'label')
        a11y.node('Actions on the restored wide output', 'label')
        desk.send('key', 'Escape')
        wait(note, 'clock panel restores original editor focus')
        record('the clock week yields to notifications on a short display and returns after growing')


async def exercise_center_search(desk, a11y, record, notify, close, event, note, height, check_symbols):
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def visible_count(count):
        return wait(lambda: center().get('visible') and center().get('count') == count,
                    f'the center displays {count} matching notifications')

    def click(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        scale = desk.state()['outputs'][0]['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def focus_name(name, role=None):
        for _ in range(18):
            if a11y.find(name, role, focused=True):
                return
            desk.send('key', 'Tab')
        a11y.node(name, role, focused=True)

    def search(query, *, pointer=False):
        if pointer:
            click('Search notifications')
        else:
            desk.send('key', 'ctrl+f')
        wait(lambda: center().get('search_open'), 'the notification query is open')
        a11y.node('Filter notifications', 'text', focused=True)
        desk.send('type', '--clearmodifiers', '--', query)

    if height == 240:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: panel().get('width') == 320 and desk.state()['outputs'][0]['height'] == 240,
             'the actual primary output is short enough to scroll the header')

    desk.send('key', 'Super_L+F2')
    a11y.node('Desktops menu', 'push button', focused=True)
    focus_notifications(desk)
    a11y.node('Notifications', 'push button', focused=True)
    desk.send('key', 'Down')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    opening = wait(lambda: center().get('opening'), 'opening identity for the native center')
    desk.send('key', 'space')
    wait(lambda: center().get('quiet'), 'the fixtures can be received quietly')

    before = int(time.time())
    archived = await notify('Draft report', app='Accounting', body='Paid receipt')
    after = int(time.time())
    await asyncio.sleep(1.05)
    assert await notify('Archived report', app='Accounting', body='Paid receipt', replaces=archived) == archived
    await close(archived)
    await event(('NotificationClosed', archived, 3))
    await notify('Newer ledger', app='Accounting', body='Balance overview')
    await notify('Travel notice', app='Itinerary', body='Rail timetable')
    visible_count(3)

    collapse, expand = 'Collapse Accounting notifications', 'Expand Accounting notifications'
    focus_name(collapse, 'push button')
    transitions = center().get('fold_animations', 0)
    desk.send('key', 'space')
    visible_count(2)
    assert a11y.node(expand, 'push button', focused=True)['description'] == '2 notifications'
    assert not a11y.find('Archived report', 'label') and not a11y.find('Newer ledger', 'label')
    a11y.node('Travel notice', 'label')
    await notify('Fresh budget', app='Accounting', body='Spending update')
    def collapsed_count_updated():
        button = a11y.find(expand, 'push button', focused=True)
        return button and button['description'] == '3 notifications'

    wait(collapsed_count_updated, 'the focused collapsed group shows the updated notification count')
    a11y.node('Accounting', 'heading')
    visible_count(2)
    assert not a11y.find('Fresh budget', 'label')
    if check_symbols:
        popup = desk.control.request('metrics')['shell_popup_geometry']
        _, top, _, h = a11y.node(expand, 'push button', focused=True)['rect']
        x = round(popup['x'] + popup['width']/2)
        appearance = helpers.read(desk.run/'appearance'/f"{desk.session['shell_pid']}.json")
        preference = helpers.read(desk.run.parent/'profile/config/luma/appearance.json')
        for key, default in [('scheme', 'light'), ('high_contrast', False), ('reduce_motion', False)]:
            assert appearance[key] == preference.get(key, default)
        animations = center()['fold_animations'] - transitions
        assert animations == (0 if appearance['reduce_motion'] else 1), animations
        record('fold motion follows the Shell preference', animations=animations,
               scheme=appearance['scheme'], contrast=appearance['high_contrast'])
        # The front card and two inset cards end four pixels apart at 1x.
        def stack_edges():
            frame = capture(desk.session['display'], desk.session['xauthority'], None,
                            desk.session['host_window'])
            line = [frame.getpixel((x, top+h+i))[0] for i in range(2, 17)]
            if appearance['scheme'] == 'dark':
                line = [255-v for v in line]
            threshold = 100 if appearance['high_contrast'] else 10
            edges = [i for i in range(1, len(line)-1) if min(line[i-1], line[i+1]) - line[i] >= threshold]
            if any(i+4 in edges and i+8 in edges for i in edges):
                frame.save(desk.run/'collapsed-group.png')
                return edges
        record('three staggered card edges are visible below the folded heading',
               edges=wait(stack_edges, 'three folded notification cards'))
    record('collapsing an application hides its rows without changing another group, and live arrivals keep its focus')

    search('RECEIPT', pointer=height!=240)
    visible_count(1)
    if height != 240 and check_symbols:
        click('Clear search')
        a11y.node('Filter notifications', 'text', focused=True)
        wait(lambda: center().get('count', 0) > 1, 'clearing brings the other notifications back')
        assert center()['opening'] == opening
        desk.send('type', '--clearmodifiers', '--', 'RECEIPT')
        visible_count(1)
        record('Clear search restores the list and leaves the same query field ready for typing')
    a11y.node('Accounting', 'heading')
    desk.send('key', 'Return')
    summary = a11y.node('Accounting. Archived report. Paid receipt', focused=True)
    received = receipt_time(summary)
    assert before <= received <= after
    wait(lambda: not a11y.find('Newer ledger', 'label'), 'the nonmatching row leaves the accessibility tree')
    assert not a11y.find('Clear Accounting history', 'push button')
    assert not a11y.find(expand, 'push button')
    record('a case-insensitive body query finds a matching archived row inside a collapsed group')
    record('the archived search result exposes the original receipt time after the sender replaces the notice',
           received_at=received, expected_range=[before, after])

    search('itinerary')
    visible_count(1)
    desk.send('key', 'Return')
    a11y.node('Itinerary. Travel notice. Rail timetable', focused=True)
    search('Newer ledger')
    visible_count(1)
    desk.send('key', 'Return')
    a11y.node('Accounting. Newer ledger. Balance overview', focused=True)
    search('Later arrival')
    visible_count(0)
    a11y.node('No matching notifications', 'label')
    record('application and title queries replace the old text and expose an accessible empty result')

    identity = await notify('Later arrival', app='Delivery', body='Arrived while searching',
                            actions=['show','Read the matching alert'])
    visible_count(1)
    a11y.node('Filter notifications', 'text', focused=True)
    desk.send('key', 'Return')
    a11y.node('Delivery. Later arrival. Arrived while searching', focused=True)
    desk.send('key', 'Tab', 'Tab')
    a11y.node('Read the matching alert', 'push button', focused=True)
    desk.send('key', 'space')
    await event(('ActionInvoked', identity, 'show'))
    await event(('NotificationClosed', identity, 2))
    assert center().get('opening') == opening
    record('a matching live arrival retains editor focus and keyboard invocation reaches that notification ID')

    desk.send('key', 'Escape')
    wait(lambda: center().get('opening') == opening and not center().get('search_open'),
         'first Escape cancels search in the original popup')
    visible_count(3)
    focus_name(expand, 'push button')
    if height == 240:
        desk.send('key', 'space')
    else:
        click(expand)
    visible_count(5)
    a11y.node(collapse, 'push button', focused=True)
    focus_name('Accounting. Fresh budget. Spending update')
    record('leaving search restores the fold, and expanding the group reveals notifications received while folded')

    # Build a list longer than either viewport. Keep one transient live row
    # among the archived rows so leaving search also exercises its removal.
    app = 'Reading queue'
    action_name = 'Review the browsing anchor'
    for index in range(10):
        title = f'Browse record {index}'
        if index == 4:
            anchor = await notify(title, app=app, body='Archive checkpoint',
                                  hints={'transient': Variant('b', True)}, actions=['review', action_name])
        else:
            identity = await notify(title, app=app, body='Archive checkpoint')
            await close(identity)
            await event(('NotificationClosed', identity, 3))
    visible_count(15)

    desk.send('key', 'Home')
    summary = f'{app}. Browse record 4. Archive checkpoint'
    for _ in range(16):
        if a11y.find(summary, focused=True):
            break
        desk.send('key', 'Down')
    a11y.node(summary, focused=True)
    desk.send('key', 'Tab', 'Tab')

    def offset(name, role=None):
        focused = a11y.node(name, role, focused=True)
        nodes = {node['path']: node for node in a11y.last}
        parents = []
        parent = focused['parent'][1]
        while parent in nodes and parent not in parents:
            parents.append(parent)
            parent = nodes[parent].get('parent', ('', ''))[1]
        origin = center()
        popup = next((nodes[path] for path in parents if nodes[path].get('rect', [])[:2]
                      == [origin['x'], origin['y']]), None)
        assert popup, [(nodes[path].get('role'), nodes[path].get('name'), nodes[path].get('rect'))
                       for path in parents]
        last = None

        def visible_position():
            nonlocal last
            node = a11y.request('node', path=focused['path'])
            last = (node.get('rect'), node.get('states'), popup['rect'])
            if node.get('rect') and 'focused' in node.get('states', []):
                x, y, w, h = node['rect']
                px, py, pw, ph = popup['rect']
                if px <= x < x + w <= px + pw and py <= y < y + h <= py + ph:
                    return y - py,

        try:
            position, = wait(visible_position, f'{name} is focused inside the actual notification popup')
        except AssertionError as error:
            raise AssertionError(f'{error}. Last control rectangle, states and popup: {last}') from error
        return position

    before_search = offset(action_name, 'push button')
    search('Rail timetable')
    visible_count(1)
    desk.send('key', 'Return')
    a11y.node('Itinerary. Travel notice. Rail timetable', focused=True)
    # The preserved row now has a different index in the unfiltered list.
    await notify('New browse arrival', app=app, body='Arrived during a query')
    search('Fresh budget')
    visible_count(1)
    desk.send('key', 'Return')
    a11y.node('Accounting. Fresh budget. Spending update', focused=True)
    desk.send('key', 'Escape')
    visible_count(16)
    assert center()['opening'] == opening
    after_search = offset(action_name, 'push button')
    assert abs(after_search - before_search) <= 3, (before_search, after_search)
    record('leaving search restores the original live action and scroll position after an unrelated arrival',
           before_offset=before_search, after_offset=after_search)

    search('Rail timetable')
    visible_count(1)
    await close(anchor)
    await event(('NotificationClosed', anchor, 3))
    desk.send('key', 'Escape')
    visible_count(15)
    assert not a11y.find(action_name, 'push button')
    offset(f'{app}. Browse record 3. Archive checkpoint')
    assert center()['opening'] == opening
    record('leaving search after the original transient row closes focuses its surviving neighbor')

    desk.send('key', 'Escape')
    wait(lambda: not center().get('visible') and panel().get('native_focused'), 'returns to the borrowed bar')
    desk.send('key', 'Escape')
    wait(note, 'closing the filtered popup returns focus to the editor')
    record('closing the filtered popup restores focus to the editor')


async def exercise_history_navigation(desk, a11y, record, notify, event, note, height, check_symbols):
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def count(size):
        wait(lambda: center().get('count') == size, f'{size} visible notification rows')

    def focused(name, role=None):
        def in_view():
            node = a11y.find(name, role, focused=True)
            if node:
                _, y, _, h = node['rect']
                output = desk.state()['outputs'][0]
                if center().get('y', 0) < y and y + h <= output['height']:
                    return node

        return wait(in_view, f'keyboard focus reveals {name}')

    if height == 240:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: panel().get('width') == 320 and desk.state()['outputs'][0]['height'] == 240,
             'the actual notification center uses the short primary output')

    desk.send('key', 'Super_L+F2')
    a11y.node('Desktops menu', 'push button', focused=True)
    focus_notifications(desk)
    a11y.node('Notifications', 'push button', focused=True)
    desk.send('key', 'Down')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    opening = wait(lambda: center().get('opening'), 'the notification center has a native opening')
    desk.send('key', 'space')
    wait(lambda: center().get('quiet'), 'the notification fixture can arrive quietly')

    await notify('Older build', app='Builds', body='Previous logs')
    await notify('Recent build', app='Builds', body='New logs')
    task = await notify('First review', app='Checks', body='Roadmap update', actions=['check', 'Review plan'])
    await notify('Second review', app='Checks', body='Roadmap update')
    await notify('Schedule', app='Calendar', body='One meeting')
    count(5)

    desk.send('key', 'Down')
    title = focused('Calendar. Schedule. One meeting')
    if check_symbols and height != 240 and desk.state()['outputs'][0]['scale'] == 1:
        focus = tuple(bytes.fromhex(json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']['focus'][1:]))
        x, y, w, h = title['rect']

        def card_focus():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            def ink(top, bottom):
                return max(sum(frame.getpixel((col, line))[:3] == focus for col in range(x+6, x+w-6))
                           for line in range(top, bottom))
            # The top and bottom strokes surround both title and message.
            if (ink(y-18, y-4) > w*.8 and ink(y+h+12, y+h+44) > w*.8
                    and ink(y, y+h) < w*.1):
                return frame

        wait(card_focus, 'focus surrounds the card without crossing its title').save(desk.run/'card-focus.png')
        record('the summary focus ring encloses the body and leaves the title clear')
    desk.send('key', 'Up')
    focused('Calendar. Schedule. One meeting')
    desk.send('key', 'Down')
    focused('Checks. Second review. Roadmap update')
    desk.send('key', 'Tab')
    focused('Remove Second review', 'push button')
    desk.send('key', 'Down')
    focused('Checks. First review. Roadmap update')
    desk.send('key', 'Up')
    focused('Checks. Second review. Roadmap update')
    count(5)
    record('Up and Down follow the visible order from the header and from a row action without dismissing it')

    desk.send('key', 'Home')
    focused('Calendar. Schedule. One meeting')
    desk.send('key', 'Tab', 'Tab')
    focused('Collapse Checks notifications', 'push button')
    desk.send('key', 'space')
    count(4)
    focused('Expand Checks notifications', 'push button')
    desk.send('key', 'Down')
    focused('Builds. Recent build. New logs')
    desk.send('key', 'Up')
    focused('Expand Checks notifications', 'push button')
    desk.send('key', 'End')
    focused('Builds. Older build. Previous logs')
    desk.send('key', 'Down')
    focused('Builds. Older build. Previous logs')
    record('a collapsed group is one keyboard stop and Down stays at the last notification')

    desk.send('key', 'ctrl+f')
    focused('Filter notifications', 'text')
    desk.send('type', '--clearmodifiers', '--', 'roadmap')
    count(2)
    desk.send('key', 'Down')
    focused('Checks. Second review. Roadmap update')
    desk.send('key', 'Down')
    focused('Checks. First review. Roadmap update')
    desk.send('key', 'Tab', 'Tab')
    focused('Review plan', 'push button')
    desk.send('key', 'space')
    await event(('ActionInvoked', task, 'check'))
    await event(('NotificationClosed', task, 2))
    focused('Checks. First review. Roadmap update')
    record('Down navigates the filtered history and Tab still reaches the original notice action')

    desk.send('key', 'Escape')
    wait(lambda: center().get('opening') == opening and not center().get('search_open'),
         'Escape returns to the original unfiltered popup')
    count(4)
    focused('Builds. Older build. Previous logs')
    desk.send('key', 'Up')
    focused('Builds. Recent build. New logs')
    desk.send('key', 'Up')
    focused('Expand Checks notifications', 'push button')
    desk.send('key', 'Up')
    focused('Calendar. Schedule. One meeting')
    desk.send('key', 'Escape')
    wait(lambda: not center().get('visible') and panel().get('native_focused'), 'Escape returns to the borrowed bar')
    desk.send('key', 'Escape')
    wait(note, 'the original editor regains keyboard focus')
    record('closing search restores the original row and fold, and closing the center restores editor focus')


async def exercise_message_preview(desk, a11y, record, notify, note, height):
    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def body_rect(text):
        node = a11y.find(text, 'label')
        return node['rect'] if node and node['rect'][3] else None

    if height == 240:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: panel().get('width') == 320 and desk.state()['outputs'][0]['height'] == 240,
             'the primary output uses the compact notification center')

    desk.send('key', 'Super_L+F2')
    a11y.node('Desktops menu', 'push button', focused=True)
    focus_notifications(desk)
    a11y.node('Notifications', 'push button', focused=True)
    desk.send('key', 'Down')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    opening = wait(lambda: center().get('opening'), 'the notification center has a native opening')
    desk.send('key', 'space')
    wait(lambda: center().get('quiet'), 'the fixtures arrive without banners')

    title = 'Detailed agenda'
    summary = 'Agenda. Detailed agenda. '
    body = '\n'.join(f'Agenda section {index}' for index in range(1, 56))
    await notify('Reminder', app='Clock', body='A brief message')
    wait(lambda: center().get('count') == 1, 'the short notification enters the history')
    desk.send('key', 'Down')
    a11y.node('Clock. Reminder. A brief message', focused=True)
    short_rect = wait(lambda: body_rect('A brief message'), 'the short body has a measured line height')
    assert not a11y.find('Show full message for Reminder', 'push button')
    identity = await notify(title, app='Agenda', body=body)
    wait(lambda: center().get('count') == 2, 'both notifications enter the history')
    desk.send('key', 'Home')
    a11y.node(summary + body, focused=True)
    collapsed = wait(lambda: body_rect(body), 'the long body has a measurable compact preview')
    assert 2 * short_rect[3] <= collapsed[3] <= 4 * short_rect[3], (short_rect, collapsed)
    record('the long body occupies a few lines while the short notice has no extra control', preview_height=collapsed[3])

    desk.send('key', 'Tab', 'Tab')
    button = a11y.node('Show full message for ' + title, 'push button', focused=True)
    if desk.remote:
        desk.send('key', 'space')
    else:
        x, y, w, h = button['rect']
        scale = desk.state()['outputs'][0]['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)
    a11y.node('Show less of ' + title, 'push button', focused=True)
    expanded = wait(lambda: (rect := body_rect(body)) and rect[3] > 3 * collapsed[3] and rect,
                    'the expanded label lays out the full body')
    desk.send('key', 'Page_Down')
    paged = wait(lambda: (rect := body_rect(body)) and rect[1] < expanded[1] - collapsed[3] and rect,
                 'Page Down scrolls through the expanded notification')
    desk.send('key', 'Page_Up')
    wait(lambda: (rect := body_rect(body)) and rect[1] > paged[1], 'Page Up returns toward the start of the body')
    a11y.node('Show less of ' + title, 'push button', focused=True)
    record('expanded text can be paged in both directions without moving keyboard focus to a different notice',
           expanded_height=expanded[3])

    updated = body + '\nClosing marker'
    assert await notify(title, app='Agenda', body=updated, replaces=identity) == identity
    a11y.node('Show less of ' + title, 'push button', focused=True)
    wait(lambda: (rect := body_rect(updated)) and rect[3] >= expanded[3], 'the same note remains expanded after replacement')
    desk.send('key', 'ctrl+f')
    a11y.node('Filter notifications', 'text', focused=True)
    desk.send('type', '--clearmodifiers', '--', 'Closing marker')
    wait(lambda: center().get('count') == 1, 'search finds text from the end of the same notification')
    desk.send('key', 'Down')
    a11y.node(summary + updated, focused=True)
    desk.send('key', 'Tab', 'Tab')
    a11y.node('Show less of ' + title, 'push button', focused=True)
    desk.send('key', 'space')
    a11y.node('Show full message for ' + title, 'push button', focused=True)
    wait(lambda: (rect := body_rect(updated)) and rect[3] == collapsed[3], 'the matching notice returns to preview height')
    assert center()['count'] == 1 and center()['opening'] == opening
    record('replacement and search preserve expansion and the hidden text remains searchable after collapsing')

    desk.send('key', 'Escape', 'Escape')
    wait(lambda: not center().get('visible') and panel().get('native_focused'), 'the borrowed bar regains focus')
    desk.send('key', 'Escape')
    wait(note, 'the original editor regains keyboard focus')
    record('closing the center after expanding and collapsing restores the original editor')


async def exercise_timed_quiet(desk, a11y, record, notify, close, event, banner, shown, note,
                              preference, phase, height):
    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def panel():
        return shell().get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def deadline():
        return int(center().get('quiet_until_ms', 0))

    def leave_center():
        desk.send('key', 'Escape')
        wait(lambda: not center().get('visible') and panel().get('native_focused'), 'the borrowed bar regains focus')
        desk.send('key', 'Escape')
        wait(note, 'the original editor regains keyboard focus')

    def launcher_action(query, key):
        desk.send('key', 'ctrl+a', 'BackSpace')
        desk.send('type', '--clearmodifiers', '--', query)
        wait(lambda: shell().get('catalog_query') == query
             and [entry.get('system_action') for entry in shell()['filtered_catalog']] == [key], 'the selected Launcher action')
        original = (shell()['system_actions'].get('last') or {}).get('action_id')
        desk.send('key', 'Return')

        def applied():
            action = shell()['system_actions'].get('last') or {}
            return (action.get('action_id') != original and action.get('consumed')
                    and action.get('notification_status') == 'applied')

        wait(applied, 'the broker acknowledges the authorized Launcher action')

    if height == 240:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: panel().get('width') == 320 and desk.state()['outputs'][0]['height'] == 240,
             'the primary output uses the compact notification center')

    if phase == 'start-timer':
        await notify('Banner before timed Quiet')
        shown('Banner before timed Quiet')
    desk.send('key', 'Super_L+F2')
    a11y.node('Desktops menu', 'push button', focused=True)
    focus_notifications(desk)
    a11y.node('Notifications', 'push button', focused=True)
    desk.send('key', 'Down')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    if phase == 'start-timer':
        desk.send('key', 'shift+Tab', 'shift+Tab')
        button = a11y.node('Turn on Do Not Disturb for 1 hour', 'push button', focused=True)
        before = time.time_ns() // 1_000_000
        if desk.remote:
            desk.send('key', 'space')
        else:
            x, y, w, h = button['rect']
            scale = desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)
        saved = wait(deadline, 'the real hour action sets an absolute expiry')
        assert before + 3_600_000 <= saved <= time.time_ns() // 1_000_000 + 3_600_000
        assert center().get('quiet') and preference.read_text() == f'until {saved}\n' and not banner()
        end_time = time.strftime('%H:%M', time.localtime(saved / 1000))
        a11y.node(f'Do Not Disturb until {end_time}', 'label')
        hidden = await notify('Received during timed Quiet', timeout=550)
        await event(('NotificationClosed', hidden, 1))
        assert not banner()
        record('the one-hour control suppresses banners, keeps the notification history and persists the displayed deadline')
        leave_center()

        root = wait(lambda: next((win for win in desk.state()['windows'] if win.get('shell_panel') == 'dock'
                                  and win['visible']), None), 'the original Dock stays available')
        button = wait(lambda: shell()['switcher_ui']['buttons']['launcher'], 'the Launcher entry is visible')
        desk.click(root, button)
        wait(lambda: shell().get('catalog_popup_visible') and shell()['switcher_ui']['catalog_popup_native_focused'],
             'the Launcher has native input focus')
        launcher_action('> turn off do not disturb', 'system:dnd.off')
        wait(lambda: not center().get('quiet') and preference.read_bytes() == b'0\n', 'the Launcher turns off timed Quiet')
        launcher_action('> undo', 'system:undo')
        wait(lambda: center().get('quiet') and deadline() == saved, 'undo restores the original timed preference')
        assert preference.read_text() == f'until {saved}\n'
        record('Launcher undo restores the original expiry without extending the timer')
        desk.send('key', 'Escape')
    elif phase == 'reload-timer':
        assert center().get('quiet') and preference.read_text() == f'until {deadline()}\n'
        assert deadline() > time.time_ns() // 1_000_000
        record('a new session on the same profile restores the real saved timed preference')
        desk.send('key', 'space')
        wait(lambda: not center().get('quiet') and deadline() == 0, 'the usual switch cancels the timer')
        assert preference.read_bytes() == b'0\n'
        record('the regular Do Not Disturb switch cancels a restored timer and clears its saved deadline')
        leave_center()
    elif phase == 'expire-timer':
        assert center().get('quiet') and deadline() > time.time_ns() // 1_000_000
        hidden = await notify('Suppressed just before expiry')
        assert not banner()
        wait(lambda: not center().get('quiet') and deadline() == 0, 'the live timer expires automatically', 35)
        assert preference.read_bytes() == b'0\n' and not banner()
        leave_center()
        fresh = await notify('New banner after timed Quiet')
        shown('New banner after timed Quiet')
        await close(fresh)
        await event(('NotificationClosed', fresh, 3))
        wait(lambda: not banner(), 'the suppressed notice is never replayed as a banner')
        await close(hidden)
        record('expiry automatically restores the next new banner while keeping old suppressed notifications silent')
    else:
        assert not center().get('quiet') and deadline() == 0 and preference.read_bytes() == b'0\n'
        record('startup normalizes an already expired saved timer to an ordinary off preference')
        leave_center()


async def exercise_center(desk, a11y, record, notify, close, event, signals, banner, shown, note, check_symbols):
    state, send = desk.state, desk.send

    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def open_center():
        view = center()
        return view.get('visible') and view.get('native_focused') and view.get('opening')

    def point(name, role):
        x, y, w, h = a11y.node(name, role)['rect']
        scale = state()['outputs'][0]['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name, role='push button'):
        send('mousemove', *point(name, role), 'click', 1)

    def header_point():
        return wait(lambda: notification_button_point(state()['outputs'][0], panel()),
                    'Notifications button on the presented output and matching top bar')

    def verify_symbol(quiet, name, *, filled=False):
        if not check_symbols:
            return
        x, y = header_point()
        scale = state()['outputs'][0]['scale']
        left, top, width, height = a11y.node('Do Not Disturb', 'check box')['rect']
        appearance = helpers.read(desk.run/'appearance'/f"{desk.session['shell_pid']}.json")
        dark = appearance['scheme'] == 'dark'
        def painted():
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            # A crescent fills only the lower left. A full bell also covers the upper right.
            def ink(left, top, right, bottom):
                box = (x+round(left*scale), y+round(top*scale), x+round(right*scale), y+round(bottom*scale))
                patch = image.crop(box).convert('L')
                # Light high contrast uses dark ink on an opaque menu bar.
                bins = patch.histogram()
                pixels = bins[:71] if appearance['high_contrast'] and not dark else bins[185:]
                return sum(pixels) / (patch.width * patch.height)
            interior = ink(-3, 0, 0, 3)
            upper = ink(0, -3, 3, 0)
            whole = ink(-9, -9, 9, 9)
            # The switch thumb must reach the selected end, including after
            # the toggle animation. Sample the centers clear of its outline.
            level = [image.getpixel((round((left+width-dx)*scale), round((top+height/2)*scale)))[1]
                     for dx in (29, 17)]
            if (level[1] - level[0]) * (1 if quiet != dark else -1) < 60:
                return None
            if not (upper > 0.70 if filled else upper < 0.30):
                return None
            if whole > 0.10 and (interior > 0.70 if quiet or filled else interior < 0.30):
                if name == 'bar-bell':
                    image.save(desk.run/'empty-center.png')
                    popup = desk.control.request('metrics')['shell_popup_geometry']
                    if popup['height'] == 204 and not appearance['high_contrast']:
                        cx = popup['x'] + popup['width']/2
                        cy = popup['y'] + 123
                        def green(dx):
                            return image.getpixel((round((cx+dx)*scale), round(cy*scale)))[1]
                        for side in (-1, 1):
                            assert green(side*17) - green(side*27) >= 8, (side, green(side*17), green(side*27))
                image.crop((0, 0, image.width, round(28*scale))).save(desk.run/(name+'.png'))
                return dict(interior=interior, upper=upper, whole=whole, switch_green=level)
        return wait(painted, name)

    def wait_mouse_opening():
        try:
            wait(open_center, 'native notification center from the actual bar button')
        except AssertionError as error:
            shell = helpers.read(desk.run/'shell-state.json')
            core = desk.control.request('metrics')['shell_input']['popup_authority']
            raise AssertionError((center(), shell.get('popup_authority'), core, state()['dock_keyboard'])) from error

    def open_mouse():
        target = header_point()
        send('mousemove', *target, 'click', 1)
        wait_mouse_opening()
        return target

    def checked(value):
        node = a11y.find('Do Not Disturb', 'check box')
        return node and ('checked' in node['states']) == value

    def leave_center(*, borrowed=False, expect_banner=False):
        send('key', 'Escape')
        surface = None
        if expect_banner:
            # Sample the short-lived surface before polling focus or walking the accessibility tree.
            surface = wait(banner, 'a real notification is shown after closing the center')
            assert surface['mapped'] and surface['buffer'] and not surface['active']
        wait(lambda: not center().get('visible'), 'Escape closes the center')
        if borrowed:
            wait(lambda: panel().get('native_focused') and state()['dock_keyboard']['panel'] == 'menu_bar',
                 'first Escape returns actual focus to the borrowed menu bar')
            send('key', 'Escape')
        wait(note, 'Notes owns focus after leaving the center')
        return surface

    def accessibility_checkpoint():
        events = a11y.request('events')
        return events[-1]['sequence'] if events else 0

    send('key', 'Super_L+F2')
    wait(lambda: panel().get('desktop_focused') and panel().get('native_focused'), 'borrowed focus on the bar')
    focus_notifications(desk)
    wait(lambda: panel().get('notification_button', {}).get('focused'), 'keyboard focuses Notifications')
    send('key', 'Down')
    wait(open_center, 'keyboard opens the authorized native notification center')
    a11y.node('No notifications', 'label')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    if check_symbols:
        assert not a11y.find('Clear history', 'push button')
    bell = verify_symbol(False, 'bar-bell')
    keyboard_popup = desk.control.request('metrics')['shell_popup_geometry']
    if check_symbols:
        # Compare the empty bar above the popup with the same pixels after
        # dismissal. Avoid header glyphs and the button focus highlight.
        x, _ = header_point()
        scale = state()['outputs'][0]['scale']
        points = [(x-round(dx*scale), round(y*scale))
                  for dx in (135, 180, 220) for y in (1, 7, 14, 22, 26)]
        def bar_pixels():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return [frame.getpixel(point) for point in points]
        opened_pixels = bar_pixels()
    leave_center(borrowed=True)
    send('key', 'a')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'a', 'original Notes accepts text')
    record('real keyboard opening, empty center, focused switch and Escape restore the original editor')
    if check_symbols:
        closed_pixels = bar_pixels()
        delta = max(abs(a-b) for before, after in zip(opened_pixels, closed_pixels) for a, b in zip(before, after))
        assert delta <= 3, (opened_pixels, closed_pixels)
        record('opening Notification Center leaves the menu bar background unchanged', maximum_channel_delta=delta)

    def mapped_popup():
        box = desk.control.request('metrics')['shell_popup_geometry']
        return box if box and box['width'] > 0 and box['height'] > 0 else None

    clock = panel()['clock_geometry']
    scale = state()['outputs'][0]['scale']
    send('mousemove', round((clock['x'] + clock['width']/2)*scale),
         round((clock['y'] + clock['height']/2)*scale), 'click', 1)
    wait_mouse_opening()
    popup = wait(mapped_popup, 'clock popup geometry')
    assert 0 < popup['height'] <= 204, popup
    if check_symbols:
        assert keyboard_popup == popup, (keyboard_popup, popup)
        record('keyboard and clock open the same right-aligned center', geometry=popup)
        if popup['height'] == 204:
            a11y.node(panel()['clock_date'], 'label')
            def week_frame():
                frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                for day in range(7):
                    cx = popup['x'] + 14 + (day + .5) * (popup['width']-28)/7
                    cy = popup['y'] + 128
                    patch = frame.crop(tuple(round(v*scale) for v in (cx-12, cy-10, cx+12, cy+10)))
                    low, high = patch.convert('L').getextrema()
                    if high-low < 55:
                        return None
                return frame
            wait(week_frame, 'all seven day numbers are painted').save(desk.run/'clock-week.png')
            record('clock opens a localized week alongside the empty notification status')
            opening = center()['opening']
            a11y.node('Do Not Disturb', 'check box', focused=True)
            send('key', 'Tab', 'space')
            def expanded_month():
                box = desk.control.request('metrics')['shell_popup_geometry']
                return box if box and box['height'] - popup['height'] in (122, 152, 182) else None
            month = wait(expanded_month, 'Tab and Space expand the clock month')
            assert center()['opening'] == opening and month['x'] == popup['x'] and month['y'] == popup['y']
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'clock-month.png',
                    desk.session['host_window'])
            now = time.localtime()
            for key, offset in [('Left', -1), ('Right', 0), ('Right', 1), ('Home', 0)]:
                send('key', key)
                year, index = divmod(now.tm_year * 12 + now.tm_mon - 1 + offset, 12)
                a11y.node(time.strftime('%B', (year, index+1, 1, 0, 0, 0, 0, 1, -1)) + f' {year}', 'heading')
            send('key', 'space')
            wait(lambda: desk.control.request('metrics')['shell_popup_geometry'] == popup,
                 'Space restores the original clock week')
            assert center()['opening'] == opening
            record('keyboard expands and collapses the month without reopening the popup')
    assert abs(popup['x'] + popup['width'] - clock['x'] - clock['width']) <= 1
    leave_center()
    record('clicking the clock opens the center at the right edge and Escape restores Notes')

    send('mousemove', round(panel()['width'] * scale) - 1, 0, 'click', 1)
    wait_mouse_opening()
    corner = wait(mapped_popup, 'corner popup geometry')
    assert corner == popup, (corner, popup)
    leave_center()
    record('the top-right screen pixel opens the same inset panel as the clock')

    withdrawing = await notify('Banner withdrawn during a held menu click')
    shown('Banner withdrawn during a held menu click')
    send('mousemove', *header_point(), 'mousedown', 1)
    wait(lambda: captured_press(a11y, 'Notifications'), 'notification header holds the original press')
    await close(withdrawing)
    await event(('NotificationClosed', withdrawing, 3))
    wait(lambda: banner() is None, 'the old banner really withdraws while the header remains held')
    send('mouseup', 1)
    wait_mouse_opening()
    leave_center()
    record('a withdrawing banner leaves the original held menu bar click usable')

    visible = await notify('Present before quiet')
    shown('Present before quiet')
    queued = await notify('Queued before quiet', timeout=950)
    assert note() and ('NotificationClosed', queued, 1) not in signals
    open_mouse()
    wait(lambda: banner() is None, 'center never sits underneath a banner')
    a11y.node('Present before quiet', 'label')
    populated = verify_symbol(False, 'bar-populated', filled=True)
    leave_center()
    shown('Present before quiet')
    record('opening the center removes the overlapping banner and closing it restores the still-live banner')
    if check_symbols and popup['height'] == 204:
        send('mousemove', round((clock['x'] + clock['width']/2)*scale),
             round((clock['y'] + clock['height']/2)*scale), 'click', 1)
        wait_mouse_opening()
        date_box = a11y.node(panel()['clock_date'], 'label')['rect']
        notice_box = a11y.node('Present before quiet', 'label')['rect']
        assert date_box[1] + date_box[3] <= notice_box[1], (date_box, notice_box)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'clock-history.png',
                desk.session['host_window'])
        leave_center()
        shown('Present before quiet')
        record('clock shows the week above existing notifications without dismissing the live banner')
    open_mouse()
    send('key', 'space')
    wait(lambda: checked(True), 'keyboard toggles the visible Do Not Disturb switch')
    wait(lambda: banner() is None and center().get('quiet'), 'Quiet immediately withdraws the real banner')
    await event(('NotificationClosed', queued, 1))
    a11y.node('Present before quiet', 'label')
    a11y.node('Queued before quiet', 'label')
    assert ('NotificationClosed', visible, 1) not in signals
    moon = verify_symbol(True, 'bar-moon')
    record('Quiet stops current and queued banners, starts queued expiry, and retains both entries')

    critical = await notify('Critical during Quiet', timeout=500, hints={'urgency': Variant('y', 2)},
                            actions=['review', 'Review critical notice'])
    ephemeral = {'transient': Variant('b', True)}
    low = await notify('Low default timeout', timeout=-1, hints=dict(ephemeral, urgency=Variant('y', 0)))
    normal = await notify('Normal default timeout', timeout=-1, hints=dict(ephemeral, urgency=Variant('y', 1)))
    await event(('NotificationClosed', low, 1))
    assert ('NotificationClosed', normal, 1) not in signals, signals
    await event(('NotificationClosed', normal, 1))
    record('the default timeout for Low is shorter than for Normal')
    assert banner() is None and center().get('quiet')
    a11y.node('Critical. Luma fixture. Critical during Quiet. Literal <b>body</b>', 'label')
    a11y.node('Review critical notice', 'push button')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'critical-center.png', desk.session['host_window'])
    click('Remove Critical during Quiet')
    await event(('NotificationClosed', critical, 2))
    assert banner() is None
    record('Quiet keeps the critical notice actionable in the center and its removal reaches the sender')

    pin = await notify('Quiet source A', actions=['review', 'Review suppressed'], app='Fixture A')
    second = await notify('Quiet source B', timeout=900, app='Fixture B')
    latest = await notify('Quiet source A latest', actions=['later', 'Review live member'], app='Fixture A')
    a11y.node('Quiet source A latest', 'label')
    grouped = [node for node in a11y.snapshot() if 'visible' in node.get('states', [])
               and node.get('name') in ('Fixture A', 'Fixture B', 'Quiet source A latest', 'Quiet source A', 'Quiet source B')]
    order = [(node['role'], node['name']) for node in sorted(grouped, key=lambda node: node['rect'][1])]
    assert order == [('heading', 'Fixture A'), ('label', 'Quiet source A latest'), ('label', 'Quiet source A'),
                     ('heading', 'Fixture B'), ('label', 'Quiet source B')], grouped
    await event(('NotificationClosed', second, 1))
    assert banner() is None
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'notification-center.png',
            desk.session['host_window'])
    record('quiet notices are grouped by application and an expired notice remains readable', order=order)

    click('Review suppressed')
    await event(('ActionInvoked', pin, 'review'))
    await event(('NotificationClosed', pin, 2))
    a11y.node('Quiet source A', 'label')
    wait(lambda: not a11y.find('Review suppressed'), 'expired action disappears from history')
    assert open_center() and banner() is None
    record('real pointer invokes a suppressed notification and its historical copy has no stale action')

    title = 'Transient quiet notice'
    closed_count = center()['count']
    sequence = accessibility_checkpoint()
    transient = await notify(title, timeout=900, hints={'transient': Variant('b', True)})
    presented = wait(lambda: showing_event(a11y, sequence, title), 'the original transient label is exposed while live')
    await event(('NotificationClosed', transient, 1))
    wait(lambda: center().get('count') == closed_count and not a11y.find(title),
         'the transient row is retired from the mounted history after expiry')
    record('transient quiet notification is usable while live and omitted from history after expiry',
           showing_event=presented['sequence'])

    clear_app = 'Clear Fixture A history'
    send('mousemove', *point('Quiet source A latest', 'label'), 'click', 4, 'click', 4, 'click', 4)

    def aim_group_button(name):
        opening = open_center()
        assert opening
        path = None
        aimed = None
        aimed_since = 0
        moves = 0

        def settled_target():
            nonlocal path, aimed, aimed_since, moves
            assert open_center() == opening, 'The original notification center has closed'
            showing = {(node['name'], node['role']): node for node in a11y.snapshot()
                       if not node.get('error') and {'showing', 'visible'} <= set(node['states'])}
            button = showing.get((name, 'push button'))
            quiet = showing.get(('Do Not Disturb', 'check box'))
            if not button or not quiet:
                aimed = None
                return None
            x, y, width, height = button['rect']
            popup = desk.control.request('metrics')['shell_popup_geometry']
            if (not popup or y < quiet['rect'][1] + quiet['rect'][3]
                    or y + height > popup['y'] + popup['height']
                    or x < popup['x'] or x + width > popup['x'] + popup['width']):
                aimed = None
                return None
            if path is None:
                path = button['path']
            assert button['path'] == path, 'The original notification group button changed'
            scale = state()['outputs'][0]['scale']
            target = round((x + width/2)*scale), round((y + height/2)*scale)
            if target != aimed:
                # Wheel scrolling can continue after the row first enters view.
                # Move without pressing until the original button has settled.
                send('mousemove', *target)
                aimed, aimed_since = target, time.monotonic()
                moves += 1
                return None
            if time.monotonic() - aimed_since >= .15:
                return target

        target = wait(settled_target, f'{name} settles under the pointer in the original notification center')
        return target, moves

    target, clear_pointer_moves = aim_group_button(clear_app)
    send('mousedown', 1)
    try:
        try:
            wait(lambda: captured_press(a11y, clear_app), 'the app history button holds the original pointer intent')
        except AssertionError as error:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'notification-center-clear-press.png',
                    desk.session['host_window'])
            raise AssertionError((target, a11y.find(clear_app, 'push button'), center())) from error
        while_held = await notify('A record closed during the held clear', app='Fixture A')
        await close(while_held)
        await event(('NotificationClosed', while_held, 3))
        a11y.node('A record closed during the held clear', 'label')
        a11y.node(clear_app, 'push button', focused=True)
    finally:
        send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'the original group press is released')
    await asyncio.sleep(.10)
    a11y.node('Quiet source A', 'label')
    a11y.node('A record closed during the held clear', 'label')
    a11y.node('Quiet source B', 'label')
    record('a new closed record invalidates the held app history action and keeps the group button focused',
           pointer_moves=clear_pointer_moves)

    leave_center()
    open_mouse()
    send('key', 'Tab', 'Tab')
    a11y.node('Collapse Fixture A notifications', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node(clear_app, 'push button', focused=True)
    before_clear = len(signals)
    send('key', 'space')
    wait(lambda: not a11y.find('Quiet source A', 'label')
         and not a11y.find('A record closed during the held clear', 'label'),
         'keyboard clear removes only closed history in the chosen app')
    a11y.node('Fixture A. Quiet source A latest. Literal <b>body</b>', focused=True)
    a11y.node('Review live member', 'push button')
    a11y.node('Quiet source B', 'label')
    assert len(signals) == before_clear and not a11y.find(clear_app, 'push button')
    record('keyboard group clear preserves the live action and other apps and focuses the live summary')

    # A different app keeps the earlier group-clear and Quiet assertions intact.
    app = 'Grouped alerts'
    history_title = 'Previously closed alert'
    closed_alert = await notify(history_title, app=app)
    await close(closed_alert)
    await event(('NotificationClosed', closed_alert, 3))
    first = await notify('First live alert', app=app)
    second = await notify('Second live alert', app=app, hints={'resident': Variant('b', True)})
    dismiss_app = f'Dismiss {app} notifications'
    a11y.node(dismiss_app, 'push button')
    send('key', 'Home')
    send('mousemove', *point('Second live alert', 'label'), 'click', 4, 'click', 4, 'click', 4)
    _, dismiss_pointer_moves = aim_group_button(dismiss_app)
    send('mousedown', 1)
    try:
        wait(lambda: captured_press(a11y, dismiss_app), 'the live group action records the original press')
        third = await notify('Arrived during grouped dismissal', app=app)
        a11y.node('Arrived during grouped dismissal', 'label')
    finally:
        send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'the stale live group press has released')
    for title in ('First live alert', 'Second live alert', 'Arrived during grouped dismissal'):
        a11y.node(title, 'label')
    assert all(('NotificationClosed', identity, 2) not in signals for identity in (first, second, third))
    record('an arrival invalidates a held group dismissal without removing any original or new alert',
           pointer_moves=dismiss_pointer_moves)

    aim_group_button(f'Collapse {app} notifications')
    send('click', 1)
    a11y.node(f'Expand {app} notifications', 'push button', focused=True)
    if desk.remote:
        a11y.press(dismiss_app, 'push button')
        await asyncio.sleep(.15)
        assert all(('NotificationClosed', identity, 2) not in signals for identity in (first, second, third))
        send('key', 'Tab', 'Tab')
        a11y.node(dismiss_app, 'push button', focused=True)
        send('key', 'space')
    else:
        a11y.press(dismiss_app, 'push button')
    for identity in (first, second, third):
        await event(('NotificationClosed', identity, 2))
        assert signals.count(('NotificationClosed', identity, 2)) == 1
    wait(lambda: not a11y.find(dismiss_app, 'push button'), 'the cleared group no longer offers dismissal')
    a11y.node(history_title, 'label')
    a11y.node('Review live member', 'push button')
    a11y.node('Quiet source B', 'label')
    assert ('NotificationClosed', latest, 2) not in signals
    record('dismissing a collapsed app group closes each live alert once and preserves history and other apps')
    click(f'Clear {app} history')
    wait(lambda: not a11y.find(history_title, 'label'), 'the separate history action removes the remaining record')

    if desk.remote:
        a11y.press('Do Not Disturb', 'check box')
        await asyncio.sleep(.15)
        assert checked(True)
        click('Do Not Disturb', 'check box')
    else:
        a11y.press('Do Not Disturb', 'check box')
    wait(lambda: checked(False), 'Quiet ends via the allowed input channel')
    if check_symbols:
        restored = verify_symbol(False, 'bar-restored', filled=True)
        record('the menu bar switches from bell to moon and back', bell=bell, moon=moon, restored=restored)
    assert banner() is None
    assert await notify('Suppressed ID replacement', replaces=visible) == visible
    a11y.node('Suppressed ID replacement', 'label')
    assert banner() is None and not a11y.find('Present before quiet', 'label')
    title = 'New banner after quiet'
    new = await notify(title, timeout=850)
    a11y.node(title, 'label')
    await asyncio.sleep(.95)
    assert banner() is None and ('NotificationClosed', new, 1) not in signals
    sequence = accessibility_checkpoint()
    surface = leave_center(expect_banner=True)
    presented = wait(lambda: showing_event(a11y, sequence, f'Luma fixture. {title}. Literal <b>body</b>'),
                     'the newly painted banner exposes its exact announcement')
    await event(('NotificationClosed', new, 1))
    wait(lambda: banner() is None and note(), 'normal banner expires without taking focus')
    record('disabling Quiet leaves old IDs suppressed and presents fresh notifications without a focus steal',
           banner_surface=surface['id'], showing_event=presented['sequence'])

    if desk.remote:
        open_mouse()
    else:
        a11y.press('Notifications', 'push button')
        wait(open_center, 'native AT-SPI opens center from the panel')
    click('Clear history')
    wait(lambda: not a11y.find('Quiet source A', 'label') and not a11y.find('Quiet source B', 'label'),
         'clear history removes expired records')
    a11y.node('Suppressed ID replacement', 'label')
    a11y.node('Quiet source A latest', 'label')
    click('Remove Suppressed ID replacement')
    await event(('NotificationClosed', visible, 2))
    wait(lambda: center().get('count') == 1 and not a11y.find('Suppressed ID replacement', 'label'),
         'explicit removal leaves only the live Fixture A record')
    a11y.node('Fixture A. Quiet source A latest. Literal <b>body</b>', 'label', focused=True)
    remove_latest = 'Remove Quiet source A latest'
    button = a11y.node(remove_latest, 'push button')
    last = None

    def settled_button():
        nonlocal last
        item = a11y.request('node', path=button['path'])
        popup = desk.control.request('metrics')['shell_popup_geometry']
        previous, last = last, (item.get('rect'), popup)
        rect = item.get('rect')
        if not rect or not popup or item.get('name') != remove_latest:
            return None
        x, y, w, h = rect
        if (last == previous and {'showing', 'visible', 'enabled'} <= set(item['states'])
                and 0 < w and 0 < h and popup['x'] <= x < x+w <= popup['x']+popup['width']
                and popup['y'] <= y < y+h <= popup['y']+popup['height']):
            return rect

    x, y, w, h = wait(settled_button, 'the remaining remove button settles inside the popup')
    scale = state()['outputs'][0]['scale']
    send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'mousedown', 1)
    try:
        def held_button():
            item = a11y.request('node', path=button['path'])
            return item.get('name') == remove_latest and 'pressed' in item.get('states', [])

        try:
            wait(held_button, 'Shell captures the original history button press')
        except AssertionError as error:
            metrics = desk.control.request('metrics')
            raise AssertionError(dict(target=button, rect_at_press=(x, y, w, h),
                                      current=a11y.request('node', path=button['path']), center=center(),
                                      popup=metrics['shell_popup_geometry'], held=metrics['pointer_buttons_pressed'],
                                      popup_authority=metrics['shell_input']['popup_authority'])) from error
        assert await notify('Updated while held', replaces=latest, app='Fixture A') == latest
        a11y.node('Remove Updated while held', 'push button')
    finally:
        send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'original history release drains')
    await asyncio.sleep(.1)
    assert ('NotificationClosed', latest, 2) not in signals
    await close(latest)
    await event(('NotificationClosed', latest, 3))
    assert a11y.node('Updated while held', 'label')
    click('Clear history')
    a11y.node('No notifications', 'label')
    if check_symbols:
        cleared = verify_symbol(False, 'bar-cleared')
        record('the bell fills for available notices and empties after clearing', populated=populated, cleared=cleared)
    leave_center()
    record('history clear preserves live IDs, removal closes its ID, and a held action cannot dismiss a replacement')

    open_mouse()
    send('key', 'space')
    wait(lambda: checked(True), 'Quiet for focus checks')
    older = await notify('Older focus neighbor')
    selected = await notify('Focused live notice', actions=['open', 'Open focused notice'])
    a11y.node('Open focused notice', 'push button')
    send('key', 'Tab')
    a11y.node('Collapse Luma fixture notifications', 'push button', focused=True)
    send('key', 'Home')
    a11y.node('Luma fixture. Focused live notice. Literal <b>body</b>', 'label', focused=True)
    send('key', 'Tab', 'Tab')
    a11y.node('Open focused notice', 'push button', focused=True)
    newer = await notify('Newer focus neighbor', app='Fixture B')
    a11y.node('Newer focus neighbor', 'label')
    a11y.node('Open focused notice', 'push button', focused=True)
    assert await notify('Focused replacement', replaces=selected, actions=['open', 'Open replacement']) == selected
    a11y.node('Open replacement', 'push button', focused=True)
    send('key', 'space')
    await event(('ActionInvoked', selected, 'open'))
    await event(('NotificationClosed', selected, 2))
    a11y.node('Luma fixture. Focused replacement. Literal <b>body</b>', focused=True)
    record('arrivals and replacements keep focus on the same action, and archiving focuses its summary')

    send('key', 'Tab')
    a11y.node('Remove Focused replacement', 'push button', focused=True)
    send('key', 'space')
    a11y.node('Fixture B. Newer focus neighbor. Literal <b>body</b>', focused=True)
    send('key', 'Tab', 'space')
    await event(('NotificationClosed', newer, 2))
    neighbor = a11y.node('Luma fixture. Older focus neighbor. Literal <b>body</b>', focused=True)

    sequence = accessibility_checkpoint()
    title = 'Focused transient notice'
    transient = await notify(title, timeout=3000, hints={'transient': Variant('b', True)})
    wait(lambda: transient_node(a11y, sequence, neighbor['service'], title, 'label'),
         'AT-SPI shows the transient label')
    send('key', 'Shift_L+Tab')
    wait(lambda: transient_node(a11y, sequence, neighbor['service'], 'Remove ' + title, 'push button', focused=True),
         'AT-SPI focuses the live transient removal button')
    await event(('NotificationClosed', transient, 1))
    a11y.node('Luma fixture. Older focus neighbor. Literal <b>body</b>', focused=True)
    send('key', 'Tab', 'space')
    await event(('NotificationClosed', older, 2))
    a11y.node('No notifications', 'label')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    leave_center()
    record('dismissing or expiring a focused row selects its neighbor and an empty list returns to Quiet')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: next((output for output in state()['outputs'] if output['width'] == 640
                          and output['height'] == 480 and output['scale'] == 1.5), None), 'actual 640x480 output at 1.5x')
    for index in range(66):
        identity = await notify(f'Archive sample {index}', body='Archive witness')
        await close(identity)
    archive_target = open_mouse()
    wait(lambda: center().get('count') == 64, 'bounded closed history contains 64 records')
    a11y.node('Archive sample 65', 'label')
    assert not a11y.find('Archive sample 0', 'label') and not a11y.find('Archive sample 1', 'label')
    a11y.node('Do Not Disturb', 'check box', focused=True)
    opening = center()['opening']
    service = a11y.request('locate')['service']
    checkpoint = max((event['sequence'] for event in a11y.request('events')), default=0)

    def archive_summary(index):
        return f'Luma fixture. Archive sample {index}. Archive witness'

    def history_focus():
        # A full tree sample is bounded. Read the newly focused object by path,
        # including entries near the end of a completely full history.
        for event in reversed(a11y.request('events', after=checkpoint)):
            if event['sender'] == service and event['member'] == 'StateChanged' and event['args'][:2] == ['focused', 1]:
                item = a11y.request('node', path=event['path'])
                if 'focused' in item.get('states', []):
                    return item
        return None

    def visible_summary(index):
        observed = {}

        def presented():
            item = history_focus()
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            observed.update(focus=item, popup=popup)
            if item and item.get('name') == archive_summary(index) and popup and center()['opening'] == opening:
                x, y, w, h = item['rect']
                if (0 < w and 0 < h and popup['x'] <= x < x + w <= popup['x'] + popup['width']
                        and popup['y'] <= y < y + h <= popup['y'] + popup['height']):
                    return item
        try:
            return wait(presented, f'archive summary {index} is focused and wholly inside the original popup')
        except AssertionError as error:
            raise AssertionError(f'{error}: {observed}') from error

    def moved_summary(previous):
        names = {archive_summary(index): index for index in range(65, 1, -1) if index != previous}

        def current():
            item = history_focus()
            return names.get(item['name']) if item else None
        return wait(current, 'paging changes the actual focused notification')

    send('key', 'End')
    visible_summary(2)
    send('key', 'Page_Down', 'Page_Up')
    near_end = moved_summary(2)
    assert 3 < near_end < 65
    visible_summary(near_end)
    send('key', 'Home')
    visible_summary(65)
    send('key', 'Tab')
    remove = 'Remove Archive sample 65'
    a11y.node(remove, 'push button', focused=True)
    send('keydown', 'space')
    try:
        wait(lambda: captured_press(a11y, remove), 'the focused archive removal holds its original press')
        send('key', 'Page_Down')
        next_page = moved_summary(65)
        assert 2 < next_page < 64
        bounds = visible_summary(next_page)['rect']
    finally:
        send('keyup', 'space')
    send('key', 'Page_Up')
    visible_summary(65)
    assert center()['count'] == 64 and a11y.find(remove, 'push button')
    leave_center()
    record('Home, End and paging keep notification focus visible and retire a held removal',
           older_page=near_end, newer_page=next_page, focused_summary=bounds, archive_target=archive_target)
    open_mouse()
    a11y.node('Do Not Disturb', 'check box', focused=True)
    send('key', 'Tab')
    a11y.node('Clear history', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node('Collapse Luma fixture notifications', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node('Clear Luma fixture history', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node('Luma fixture. Archive sample 65. Archive witness', focused=True)
    for index in range(65, 55, -1):
        if index == 65:
            send('key', 'Tab')
        else:
            send('key', 'Tab', 'Tab')
        item = a11y.node(f'Remove Archive sample {index}', 'push button', focused=True)
    output = state()['outputs'][0]
    _, y, _, h = item['rect']
    assert center()['y'] < y and y + h <= output['height'], item
    send('key', 'space')
    next_row = a11y.node('Luma fixture. Archive sample 55. Archive witness', focused=True)
    _, y, _, h = next_row['rect']
    assert center()['y'] < y and y + h <= output['height'], next_row
    leave_center()
    record('bounded history scrolls to focused rows during navigation and after removal',
           output={key: output[key] for key in ('width', 'height', 'scale')},
           focused_button=item['rect'], next_row=next_row['rect'])


async def exercise_recovery(desk, a11y, record, notify, close, event, banner, shown, note,
                            bus_owner, preference, phase):
    run, state, send = desk.run, desk.state, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def open_center():
        box = wait(lambda: panel().get('notification_button'), 'rendered Notifications button')
        ratio = state()['outputs'][0]['scale']
        send('mousemove', round((box['x']+box['width']/2)*ratio), round((box['y']+box['height']/2)*ratio), 'click', 1)
        wait(lambda: center().get('native_focused') and center().get('opening'), 'real notification popup focus')

    def toggle(quiet):
        if not a11y.find('Do Not Disturb', 'check box', focused=True):
            x, y, w, h = a11y.node('Do Not Disturb', 'check box')['rect']
            ratio = state()['outputs'][0]['scale']
            send('mousemove', round((x+w/2)*ratio), round((y+h/2)*ratio), 'click', 1)
        else:
            send('key', 'space')
        wait(lambda: center().get('quiet') is quiet, 'notification service applied the quiet preference')
        node = a11y.node('Do Not Disturb', 'check box')
        assert ('checked' in node['states']) is quiet

    def leave_center():
        send('key', 'Escape')
        wait(lambda: not center().get('visible') and note(), 'original app focus after popup closes')

    open_center()
    if phase != 'replace-shell':
        a11y.node('No notifications', 'label')
        if phase == 'bad-preference':
            assert not center().get('quiet')
            a11y.node('Could not load Do Not Disturb. It is off until you change it.', 'label')
            assert preference.read_bytes() == b'invalid\n'
            toggle(True)
            assert preference.read_bytes() == b'1\n'
            wait(lambda: not a11y.find('Could not load Do Not Disturb. It is off until you change it.', 'label'),
                 'successful change clears the read warning')
            record('malformed profile falls back visibly and a real preference change atomically repairs it')
            return

        assert center().get('quiet') and preference.read_bytes() == b'1\n'
        assert not a11y.find('Replaced from the original D-Bus client', 'label')
        record('new session with the same profile restores Quiet and starts with empty history')
        preference.unlink()
        preference.mkdir()
        toggle(False)
        a11y.node('Could not save Do Not Disturb. The change applies to this session.', 'label')
        assert preference.is_dir()
        leave_center()
        item = await notify('Banner with unwritable preference')
        shown('Banner with unwritable preference')
        await close(item)
        await event(('NotificationClosed', item, 3))
        wait(lambda: banner() is None, 'sender closes the actual banner')
        record('write failure is visible and the in-session Quiet change still affects delivery')
        preference.rmdir()
        open_center()
        toggle(True)
        assert preference.read_bytes() == b'1\n'
        wait(lambda: not a11y.find('Could not save Do Not Disturb. The change applies to this session.', 'label'),
             'successful write clears the warning')
        assert stat.S_IMODE(preference.stat().st_mode) == 0o600
        record('after the write fault clears a new change saves privately and clears the warning')
        return

    toggle(True)
    assert preference.read_bytes() == b'1\n'
    leave_center()
    sender = await bus_owner()
    saved = await notify('Previously closed notification')
    await close(saved)
    await event(('NotificationClosed', saved, 3))
    pinned = await notify('Action before Shell replacement', actions=['original', 'Review after restart'])
    open_center()
    received = receipt_time(a11y.node('Luma fixture. Action before Shell replacement. Literal <b>body</b>'))
    leave_center()
    original = helpers.read(run/'session.json')
    with_shell = original['shell_pid']
    fd = os.pidfd_open(with_shell)
    try:
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        arrived = await notify('Notification received while Shell was paused', timeout=600)
        await event(('NotificationClosed', arrived, 1))
        assert await bus_owner() == sender and banner() is None
        record('the D-Bus owner keeps accepting and expiring suppressed notices while Shell is paused')
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)

    def wait_replacement(previous):
        def replacement():
            value = helpers.read(run/'session.json')
            if value.get('shell_status') == 'running' and value.get('shell_pid') != previous:
                return value
            return None

        fresh = wait(replacement, 'session supervisor reports a ready replacement Shell', 30)
        assert fresh['dbus_pid'] == original['dbus_pid'] and fresh['compositor_pid'] == original['compositor_pid']
        wait(lambda: a11y.request('retarget', pid=fresh['shell_pid']), 'AT-SPI locates replacement Shell')
        return fresh

    fresh = wait_replacement(with_shell)
    assert fresh['shell_last_exit']['pid'] == with_shell and fresh['shell_last_exit']['exit_code'] == -signal.SIGKILL
    assert await bus_owner() == sender
    wait(note, 'original editor stays focused without reactivation')
    send('key', 'r')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'r', 'original Notes accepts real typing after replacement')
    open_center()
    assert center().get('quiet') and banner() is None
    a11y.node('Previously closed notification', 'label')
    a11y.node('Notification received while Shell was paused', 'label')
    assert await notify('Replaced from the original D-Bus client', replaces=pinned,
                        actions=['original', 'Review after restart']) == pinned
    a11y.node('Replaced from the original D-Bus client', 'label')
    assert receipt_time(a11y.node('Luma fixture. Replaced from the original D-Bus client. Literal <b>body</b>')) == received
    record('replacement Shell keeps the original D-Bus owner, live ID, Quiet, history and editor focus',
           old_shell=with_shell, new_shell=fresh['shell_pid'], bus_owner=sender)

    if desk.remote:
        x, y, w, h = a11y.node('Review after restart', 'push button')['rect']
        ratio = state()['outputs'][0]['scale']
        send('mousemove', round((x+w/2)*ratio), round((y+h/2)*ratio), 'click', 1)
    else:
        a11y.press('Review after restart', 'push button')
    await event(('ActionInvoked', pinned, 'original'))
    await event(('NotificationClosed', pinned, 2))
    wait(lambda: not a11y.find('Review after restart', 'push button'), 'completed action retires')
    leave_center()
    record('the replacement UI action reaches the same original D-Bus sender and ID')

    open_center()
    toggle(False)
    leave_center()
    visible_title = 'Visible before orderly restart'
    queued_title = 'Waiting through orderly restart'
    timeout_ms = 1100
    visible = await notify(visible_title)
    shown(visible_title)
    queued = await notify(queued_title, timeout=timeout_ms)
    assert helpers.command(run, 'restart-shell').returncode == 0
    newest = wait_replacement(fresh['shell_pid'])
    assert newest['shell_last_exit']['reason'] == 'restart_requested'
    assert await bus_owner() == sender
    window = shown(visible_title)
    label = a11y.node(visible_title, 'label')
    frame = a11y.node('Luma Notification', 'frame')
    x, y, width, height = label['rect']
    x += window['x'] - frame['rect'][0]
    y += window['y'] - frame['rect'][1]
    ratio = state()['outputs'][0]['scale']
    bounds = tuple(round(edge*ratio) for edge in (x, y, x+width, y+height))
    assert width > 0 and height > 0

    def title_pixels():
        return capture(desk.session['display'], desk.session['xauthority'], None,
                       desk.session['host_window']).crop(bounds)

    previous = title_pixels().tobytes()
    closed_at = time.monotonic()
    await close(visible)

    def queued_frame():
        # Walking the full accessibility tree can outlast this banner.
        node = a11y.request('node', path=label['path'])
        if (node.get('error') or node.get('name') != queued_title
                or not {'visible', 'showing'}.issubset(node['states'])):
            return None
        if not (current := banner()) or current['pid'] != newest['shell_pid']:
            return None
        pixels = title_pixels()
        if pixels.tobytes() != previous and banner() == current:
            return pixels
        return None

    pixels = wait(queued_frame, 'the queued title is accessible and painted before expiry')
    presented_ms = round((time.monotonic()-closed_at)*1000, 1)
    pixels.save(run/'orderly-queued-notification.png')
    await event(('NotificationClosed', visible, 3))
    await event(('NotificationClosed', queued, 1))
    wait(lambda: banner() is None and note(), 'resumed queued banner expires without taking focus')
    open_center()
    a11y.node(queued_title, 'label')
    toggle(True)
    leave_center()
    record('orderly restart presents the queued title before expiry and archives it under the original D-Bus owner',
           timeout_ms=timeout_ms, observed_ms_after_close=presented_ms,
           title_pixel_sha256=hashlib.sha256(pixels.tobytes()).hexdigest())


async def exercise_orca(desk, a11y, orca, record, notify, close, event, banner, shown, note):
    run, send = desk.run, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('notification_center', {})

    def open_center():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('desktop_focused') and panel().get('native_focused'), 'keyboard enters menu bar')
        focus_notifications(desk)
        wait(lambda: panel().get('notification_button', {}).get('focused'), 'keyboard focuses Notifications')
        send('key', 'Down')
        wait(lambda: center().get('native_focused') and center().get('opening'), 'native popup is focused')
        a11y.node('Do Not Disturb', 'check box', focused=True)

    def leave_center():
        send('key', 'Escape')
        wait(lambda: not center().get('visible') and panel().get('native_focused'), 'popup returns focus to the bar')
        send('key', 'Escape')
        wait(lambda: note() and helpers.read(run/'qt-ime.json').get('focused'), 'origin editor receives focus')

    def say_since(checkpoint, text):
        return [speech for speech, _ in orca.utterances_since(checkpoint) if text in speech]

    outputs = desk.state()['outputs']
    if len(outputs) > 1:
        if desk.remote:
            desk.remote.configure_output(1600, 900, 1)
        else:
            send('windowsize', '--sync', desk.session['host_window'], 1600, 900)
        outputs = wait(lambda: rows if len(rows := desk.state()['outputs']) == 2 and all(
            row['physical_width'] == 800 and row['physical_height'] == 900
            and row['configuration_id'] == row['presented_configuration_id'] for row in rows) else None,
            'both outputs present the resized canvas')
        assert outputs[0]['scale'] == 1 and outputs[1]['scale'] == 1.5
        window = wait(note, 'original active Notes')
        x, y = window['x'] + window['width']//2, window['y']+15
        send('mousemove', x, y, 'mousedown', 1, 'sleep', '.1',
             'mousemove', x+30, y, 'sleep', '.12', 'mousemove', 1260, 215, 'mouseup', 1)
        wait(lambda: (active := note()) and active['x'] >= outputs[1]['x'], 'real editor moves to scaled secondary')

    speech = orca.start()
    required_events = {'object:statechanged:showing', 'object:statechanged:focused', 'window:activate'}

    def reader_ready():
        registered = {value.casefold().replace('-', '').rstrip(':')
                      for value in a11y.request('registered_event_types')}
        return registered if required_events <= registered else None

    # The reader can speak its startup message before subscribing to banner events.
    listeners = wait(reader_ready, 'Orca registers for notification showing and focus events')
    record('Orca starts real Speech Dispatcher synthesis and subscribes to notification and focus events',
           speech=speech, subscriptions=sorted(listeners))
    application = 'Harbor calendar'
    first_title, first_body = 'Blue lantern appointment', 'Meet by the northern gate'
    first = '. '.join((application, first_title, first_body))
    checkpoint = orca.checkpoint()
    identity = await notify(first_title, app=application, body=first_body)
    surface = shown(first_title)
    assert not surface['active'] and surface['x'] + surface['width'] <= outputs[0]['x'] + outputs[0]['width']
    speech = orca.hear(checkpoint, first)
    assert note()
    send('key', 'a')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'a', 'editor receives input after speech')
    record('a primary banner speaks application, title and body without taking editor focus', speech=speech,
           output_scales=[output['scale'] for output in outputs], editor_x=note()['x'])

    next_title, next_body = 'Updated harbor appointment', 'Use the western entrance'
    updated = '. '.join((application, next_title, next_body))
    checkpoint = orca.checkpoint()
    assert await notify(next_title, replaces=identity, app=application, body=next_body) == identity
    shown(next_title)
    speech = orca.hear(checkpoint, updated)
    assert len(say_since(checkpoint, updated)) == 1 and not say_since(checkpoint, first_title) and note()
    record('replacement speaks the updated snapshot once on the same notification ID', speech=speech)

    checkpoint = orca.checkpoint()
    open_center()
    entry = orca.hear(checkpoint, 'Do Not Disturb')
    checkpoint = orca.checkpoint()
    leave_center()
    shown(next_title)
    await asyncio.sleep(1)
    assert not say_since(checkpoint, next_title), 'restoring the same banner repeats its announcement'
    record('opening the center speaks the focused control and reopening the same banner stays silent', speech=entry)

    checkpoint = orca.checkpoint()
    open_center()
    orca.hear(checkpoint, 'Do Not Disturb')
    checkpoint = orca.checkpoint()
    send('key', 'space')
    wait(lambda: center().get('quiet'), 'keyboard enables Do Not Disturb')
    assert 'checked' in a11y.node('Do Not Disturb', 'check box', focused=True)['states']
    checked = orca.hear(checkpoint, 'Do Not Disturb is on')
    await close(identity)
    await event(('NotificationClosed', identity, 3))
    leave_center()
    quiet_title, quiet_body = 'Green envelope dispatch', 'The trail report is ready'
    quiet_app = 'Park dispatch'
    quiet = '. '.join((quiet_app, quiet_title, quiet_body))
    checkpoint = orca.checkpoint()
    held = await notify(quiet_title, app=quiet_app, body=quiet_body, actions=['show', 'Open trail report'])
    await asyncio.sleep(1)
    assert not banner() and note() and not say_since(checkpoint, quiet_title) and not say_since(checkpoint, quiet_body)
    record('Orca reads the enabled checkbox while Quiet suppresses unsolicited notification speech', speech=checked)

    open_center()
    send('key', 'Tab')
    a11y.node('Clear history', 'push button', focused=True)
    checkpoint = orca.checkpoint()
    send('key', 'Tab')
    summary = a11y.node(quiet, focused=True)
    speech = orca.hear(checkpoint, quiet)
    assert not banner()
    record('a keyboard user can read application, title and body of a suppressed row in the center',
           speech=speech, node=summary)
    send('key', 'Tab')
    a11y.node('Remove '+quiet_title, 'push button', focused=True)
    checkpoint = orca.checkpoint()
    send('key', 'Tab')
    a11y.node('Open trail report', 'push button', focused=True)
    action_speech = orca.hear(checkpoint, 'Open trail report')
    send('key', 'space')
    await event(('ActionInvoked', held, 'show'))
    await event(('NotificationClosed', held, 2))
    wait(lambda: not a11y.find('Open trail report', 'push button'), 'completed action is gone')
    a11y.node(quiet, focused=True)
    checkpoint = orca.checkpoint()
    send('key', 'Shift_L+Tab')
    group = 'Clear Park dispatch history'
    a11y.node(group, 'push button', focused=True)
    clear_speech = orca.hear(checkpoint, group)
    send('key', 'space')
    wait(lambda: not a11y.find(quiet_title, 'label'), 'the announced app action clears its closed record')
    record('Orca announces the specific app before clearing its history', speech=clear_speech)
    leave_center()
    send('key', 'b')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'ab', 'original editor receives text after Escape')
    record('Orca speaks the keyboard action which reaches the original sender and preserves editing',
           speech=action_speech)

    open_center()
    checkpoint = orca.checkpoint()
    send('key', 'space')
    wait(lambda: not center().get('quiet'), 'keyboard disables Do Not Disturb')
    assert 'checked' not in a11y.node('Do Not Disturb', 'check box', focused=True)['states']
    cleared = orca.hear(checkpoint, 'Do Not Disturb is off')
    leave_center()
    checkpoint = orca.checkpoint()
    resumed_title = 'Fresh weather report'
    fresh = await notify(resumed_title, app=application, body='Clear weather ahead')
    shown(resumed_title)
    resumed = orca.hear(checkpoint, 'Harbor calendar. Fresh weather report. Clear weather ahead')
    assert not say_since(checkpoint, quiet_title) and note()
    await close(fresh)
    await event(('NotificationClosed', fresh, 3))
    record('Orca confirms Quiet is off and speaks only the newly arriving banner', state=cleared, banner=resumed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--center', action='store_true', help='test notification center and Do Not Disturb')
    mode.add_argument('--search-center', action='store_true', help='test filtering the open notification center')
    mode.add_argument('--history-navigation', action='store_true', help='test keyboard navigation across visible notification rows')
    mode.add_argument('--timed-quiet', action='store_true', help='test timed Do Not Disturb, persisted expiry and undo')
    mode.add_argument('--message-preview', action='store_true', help='test expanded notification bodies in the real popup')
    mode.add_argument('--compact-center', action='store_true', help='test long actions on a compact primary output')
    mode.add_argument('--live-center', action='store_true', help='keep one live notification popup through single-output resize')
    mode.add_argument('--recovery', action='store_true', help='test supervised Shell replacement and profile recovery')
    mode.add_argument('--orca-runtime', type=Path, help='test actual Orca speech with the private runtime')
    parser.add_argument('--dual-output', action='store_true', help='run Orca with a focused editor on a scaled secondary')
    parser.add_argument('--center-height', type=int, choices=(240, 480), default=480,
                        help='set the primary output height in the compact center check')
    parser.add_argument('--expect-deferred-center', action='store_true',
                        help='verify creation on first opening and a cold center during banner-only use')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--reduce-motion', action='store_true')
    args = parser.parse_args()
    custom = args.scheme != 'light' or args.high_contrast or args.reduce_motion
    if custom and (not (args.search_center or args.center) or args.installed_bundle):
        parser.error('appearance options require --search-center or --center in the worktree')
    if args.dual_output and not args.orca_runtime:
        parser.error('--dual-output requires --orca-runtime')
    height_modes = (args.compact_center or args.search_center or args.history_navigation or args.timed_quiet or args.message_preview)
    if args.center_height != 480 and not height_modes:
        parser.error('--center-height requires a notification mode with a configurable output height')
    feature = ('notification-live-center' if args.live_center else 'notification-compact' if args.compact_center else
               'notification-orca' if args.orca_runtime else 'notification-recovery' if args.recovery
               else 'notification-search' if args.search_center else 'notification-navigation' if args.history_navigation
               else 'notification-timed-quiet' if args.timed_quiet else 'notification-message-preview' if args.message_preview
               else 'notification-center' if args.center else 'notifications')
    base = ROOT/'.local/verification'/f'{feature}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('NotificationBanner.qml', 'NotificationBadge.qml', 'NotificationCenter.qml', 'NotificationTime.qml', 'PopupBackdrop.qml',
              'notifications.py', 'system_actions.py', 'TopPanel.qml', 'PanelSymbol.qml', 'SymbolShape.qml', 'PopupTrigger.qml', 'popup_authority.py', 'Shell.qml', 'main.py')],
              ROOT/'tests/clients/atspi_probe.py', *[ROOT/'scripts'/name for name in
              ('notification_service.py', 'run-session.py', 'verify-overview-accessibility.py', 'verify-session-profile.py', 'verify-shell-accessibility.py',
               'portal_runtime.py', 'validation_dock.py', 'validation_notifications.py', 'validation_orca.py',
               'validation_remote.py', 'capture.py')],
              ROOT/'ui/tokens.json',
              *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], remote=args.remote_input, feature=feature, dual_output=args.dual_output,
                  center_height=240 if args.live_center else args.center_height,
                  live_center={} if args.live_center else None, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    profile = base/'profile'
    preference = profile/'config/luma/notification-quiet'
    if custom:
        SessionProfile(profile).close()
        preference.parent.mkdir(mode=0o700, exist_ok=True)
        write_private_json(preference.with_name('appearance.json'), dict(
            version=1, scheme=args.scheme, high_contrast=args.high_contrast,
            reduce_motion=args.reduce_motion, translucent_popups=True, translucent_menu_bar=True,
            translucent_dock=True, application_blur=True))
    phases = ('replace-shell', 'reuse-profile', 'bad-preference') if args.recovery else (None,)
    if args.timed_quiet:
        phases = ('start-timer', 'reload-timer', 'expire-timer', 'expired-at-startup')
    output_args = ()
    if args.dual_output:
        output_args = ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.5')
        if not args.remote_input:
            output_args += ('--max-output-size', '3200x2400')
    if args.compact_center:
        output_args = ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    options = dict(extra_args=(*output_args, '--profile', args.profile))
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, extra_args=output_args,
                       launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'), '--store',
                                 str(releases.store), 'launch', '--bundle', name, '--'])
        result['installed_bundle'] = dict(name=name, commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])
        if args.live_center and 'statusPopupGap' not in (product/'shell/TopPanel.qml').read_text():
            result['live_center']['legacy_status_gap'] = True
        if args.live_center and 'notificationButton.fromClock ? timeLabel' in (product/'shell/TopPanel.qml').read_text():
            result['live_center']['anchor'] = 'notification_button'
        if args.live_center and '#99ffffff' not in (product/'shell/PopupBackdrop.qml').read_text():
            result['live_center']['legacy_border'] = True
        result['installed_notification_center_sha256'] = hashlib.sha256(
            (product/'shell/NotificationCenter.qml').read_bytes()).hexdigest()
    try:
        for index, phase in enumerate(phases):
            phase_run = run if not index else base/phase
            if phase == 'bad-preference':
                preference.write_bytes(b'invalid\n')
            if phase in ('expire-timer', 'expired-at-startup'):
                expiry = time.time_ns() // 1_000_000 + (25_000 if phase == 'expire-timer' else -1000)
                preference.write_text(f'until {expiry}\n')
            with helpers.launch(phase_run, home, profile, remote=args.remote_input,
                                extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}, **options) as (process, session):
                if args.installed_bundle:
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                verify_session(session, phase_run, args, result, record, phase, preference)
            assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('private notification sessions exit and leave the reference display intact')
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


def verify_session(session, run, args, result, record, phase, preference):
    digest = session['compositor_build']['sha256']
    assert result.setdefault('running_core_sha256', digest) == digest
    with ControlClient(session['runtime']) as control:
        remote = RemoteInput(session, run, control) if args.remote_input else None
        desk = helpers.Desktop(run, session, control, remote)
        a11y = Accessibility(session, run)
        orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
        try:
            wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
            def center_instantiated(expected):
                top = helpers.read(run/'shell-state.json').get('top_panel', {})
                return top.get('notification_center', {}).get('instantiated') is expected

            if args.expect_deferred_center:
                wait(lambda: center_instantiated(False), 'Notification Center starts without a popup')
            asyncio.run(exercise(desk, a11y, record, center=args.center, compact_center=args.compact_center,
                                 recovery=phase, preference=preference, orca=orca, center_height=result['center_height'],
                                 live_center=result['live_center'], search_center=args.search_center,
                                 history_navigation=args.history_navigation, timed_quiet=args.timed_quiet,
                                 message_preview=args.message_preview, check_symbols=not args.installed_bundle))
            if args.expect_deferred_center:
                opened = bool(args.center or args.compact_center or args.live_center or args.search_center
                              or args.history_navigation or args.message_preview or phase or orca)
                wait(lambda: center_instantiated(opened), 'Notification Center popup follows its first opening')
                record('Notification Center allocates its popup on first use and retains it through closing'
                       if opened else 'banner delivery leaves Notification Center deferred', phase=phase)
        finally:
            if orca:
                result['orca_cleanup'] = orca.close()
            a11y.close()
            if remote:
                remote.close(control)
        assert not orca or result['orca_cleanup']


if __name__ == '__main__':
    main()
