#!/usr/bin/env python3
"""Exercise Control Center over a private D-Bus BlueZ ObjectManager fixture."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import focus_control_center, path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT/'tests/clients/bluez_fixture.py'
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
ADAPTER = 'org.bluez.Adapter1'
DEVICE = 'org.bluez.Device1'
A, B = '/org/bluez/hci0', '/org/bluez/hci1'


def adapter(powered, address=None, alias=None):
    properties = {'Powered': ['b', powered]}
    if address is not None:
        properties['Address'] = ['s', address]
    if alias is not None:
        properties['Alias'] = ['s', alias]
    return {ADAPTER: properties}


def device(parent, connected, alias=None, name=None):
    props = {'Adapter': ['o', parent], 'Connected': ['b', connected]}
    if alias is not None:
        props['Alias'] = ['s', alias]
    if name is not None:
        props['Name'] = ['s', name]
    return {DEVICE: props}


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)


class BluezFixture:
    def __init__(self, directory, log):
        self.socket = directory/'system-bus'
        self.address = f'unix:path={self.socket}'
        self.directory, self.log = directory, log
        self.processes = []

    def start_bus(self):
        bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'])
        self.processes.append(bus)
        wait(lambda: self.socket.exists() and bus.poll() is None, 'private BlueZ test bus')

    def publish(self, owner, objects, *, tag='', hold=False, invalid=False, power='', scan='', pair='', manage=''):
        path = self.directory/f'{owner}.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(objects=objects, hold=hold, tag=tag, invalid=invalid,
                                             power=power, scan=scan, pair=pair, manage=manage)))
        temporary.replace(path)
        return path

    def serve(self, owner, objects):
        snapshot = self.publish(owner, objects)
        observations = self.directory/f'{owner}.observations'
        with self.log.open('ab') as log:
            process = subprocess.Popen([sys.executable, CLIENT, self.address, snapshot, observations],
                                       stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        return process

    def observed(self, owner, event, tag):
        path = self.directory/f'{owner}.observations'
        return path.exists() and any(json.loads(line) == dict(event=event, tag=tag)
                                     for line in path.read_text().splitlines())

    def writes(self, owner):
        path = self.directory/f'{owner}.observations'
        return [row for line in path.read_text().splitlines() if (row := json.loads(line))['event'] == 'set']

    def events(self, owner, event):
        path = self.directory/f'{owner}.observations'
        return [row for line in path.read_text().splitlines()
                if (row := json.loads(line))['event'] == event] if path.exists() else []

    def background_scan(self, path):
        ready = self.directory/'background-scan'
        with self.log.open('ab') as log:
            process = subprocess.Popen([sys.executable, CLIENT, '--background-scan', self.address, path, ready],
                                       stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        wait(ready.is_file, 'independent client owns a discovery session')
        return process, ready.read_text()

    def ready(self, owner):
        return (self.directory/f'{owner}.ready').exists()

    def release(self, owner):
        (self.directory/f'{owner}.release').touch()

    def close(self):
        for process in reversed(self.processes):
            stop(process)


def exercise(desk, a11y, fixture, record, mode, check_symbol):
    run, send = desk.run, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def open_controls():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'menu bar focus')
        focus_control_center(send, panel)
        send('key', 'Down')
        wait(lambda: panel().get('control_center', {}).get('native_focused'), 'real Controls popup focus')

    def close_controls():
        send('key', 'Escape')
        wait(lambda: panel().get('native_focused') and not panel().get('control_center', {}).get('visible'),
             'focus returns to menu bar')
        send('key', 'Escape')
        wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes focus restored')

    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes editing focus')
    open_controls()
    a11y.node('Bluetooth', 'heading')
    a11y.node('Bluetooth service unavailable', 'label')
    if mode == 'power':
        exercise_power(desk, a11y, fixture, record, open_controls, close_controls, check_symbol)
        return
    if mode == 'scan':
        exercise_scan(desk, a11y, fixture, record, open_controls, close_controls)
        return
    if mode == 'pair':
        exercise_pair(desk, a11y, fixture, record, open_controls, close_controls)
        return
    if mode == 'manage':
        exercise_manage(desk, a11y, fixture, record, open_controls, close_controls)
        return
    def verify_symbol(active):
        if not check_symbol:
            return
        colors = json.loads((ROOT/'ui/tokens.json').read_text())['colors']['light']
        expected = tuple(bytes.fromhex('1675dd' if active else colors['border'][1:]))
        def painted():
            x, y, _, h = a11y.node('Bluetooth', 'heading')['rect']
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            # The paired 32px badge spans both rows. The detail can wrap on power-up.
            detail = 'Bluetooth on · No connected devices' if active else 'Bluetooth off'
            _, top, _, height = a11y.node(detail, 'label')['rect']
            cy = (y + top + height) // 2
            tile = frame.crop((x-39, cy-16, x-7, cy+16)).convert('RGB')
            return frame if sum(n for n, rgb in tile.getcolors(1024) if rgb == expected) > 300 else None
        wait(painted, 'Bluetooth symbol follows adapter power').save(run/('bluetooth-on.png' if active else 'bluetooth-off.png'))

    record('an unowned BlueZ name is distinguishable from an absent adapter')

    first = fixture.serve('first', {'/org/bluez': {'org.bluez.AgentManager1': {}}})
    a11y.node('No Bluetooth adapter', 'label')
    record('a connected ObjectManager with only global interfaces reports no adapter')

    fixture.publish('first', {A: adapter(False), B: adapter(False)})
    a11y.node('Bluetooth off', 'label')
    verify_symbol(False)
    record('two unpowered controllers expose the Bluetooth off state')

    fixture.publish('first', {A: adapter(True), B: adapter(False),
                             A+'/dev_01': device(A, False, alias='Paired but disconnected'),
                             B+'/dev_02': device(B, True, alias='Off controller device')})
    a11y.node('Bluetooth on · No connected devices', 'label')
    verify_symbol(True)
    assert not a11y.find('Paired but disconnected') and not a11y.find('Off controller device')
    record('powered status uses all controllers and disconnected or unpowered-parent devices are omitted')

    objects = {A: adapter(True), B: adapter(True),
               A+'/dev_01': device(A, True, name='Keyboard'),
               B+'/dev_02': device(B, True, alias='Headset <Lab>', name='Hardware name'),
               B+'/dev_03': device('/org/bluez/hci5', True, alias='Orphan')}
    fixture.publish('first', objects)
    a11y.node('2 devices connected', 'label')
    a11y.node('Headset <Lab>, Keyboard', 'label')
    assert not a11y.find('Orphan')
    capture(desk.session['display'], desk.session['xauthority'], run/'bluetooth-connected.png',
            desk.session['host_window'])
    record('live connections on two adapters expose aliases and fallback names literally')

    del objects[B]
    fixture.publish('first', objects)
    a11y.node('1 device connected', 'label')
    a11y.node('Keyboard', 'label')
    assert not a11y.find('Headset <Lab>, Keyboard')
    record('losing a controller removes its stale connected objects from the count')

    fixture.publish('first', {}, invalid=True)
    a11y.node('Bluetooth service unavailable', 'label')
    record('an invalid ObjectManager reply clears the former connected device')

    fixture.publish('first', objects)
    a11y.node('Keyboard', 'label')
    first.send_signal(signal.SIGSTOP)
    try:
        a11y.node('Bluetooth service unavailable', 'label')
        assert not a11y.find('Keyboard')
        close_controls()
        open_controls()
    finally:
        first.send_signal(signal.SIGCONT)
    a11y.node('Keyboard', 'label')
    record('a frozen bus service times out without blocking close, reopen or input restoration')

    fixture.publish('first', {A: adapter(True), A+'/dev_01': device(A, True, name='Old reply')},
                    tag='in-flight', hold=True)
    wait(lambda: fixture.observed('first', 'requested', 'in-flight'), 'original owner holds a snapshot')
    second = fixture.serve('second', {B: adapter(True), B+'/dev_01': device(B, True, name='New device')})
    wait(lambda: fixture.ready('second'), 'replacement owns the BlueZ name before the original reply')
    fixture.release('first')
    wait(lambda: fixture.observed('first', 'sent', 'in-flight'), 'original service sent its overlapping reply')
    def replacement_visible():
        names = {node.get('name') for node in a11y.snapshot() if 'showing' in node.get('states', [])}
        assert 'Old reply' not in names
        return 'New device' in names

    wait(replacement_visible, 'only the replacement device is visible')
    stop(first)
    stop(second)
    a11y.node('Bluetooth service unavailable', 'label')
    record('owner replacement and withdrawal discard overlapping snapshots and stale names')

    close_controls()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
    fixture.serve('third', {A: adapter(True, '02:00:00:00:00:01', 'Fixture Adapter'),
                            A+'/dev_01': device(A, True)})
    open_controls()
    x, y, width, height = a11y.node('Unnamed device', 'label')['rect']
    output = desk.state()['outputs'][0]
    frame = capture(desk.session['display'], desk.session['xauthority'], run/'bluetooth-reopened.png',
                    desk.session['host_window'])
    assert frame.size == (output['physical_width'], output['physical_height'])
    assert 0 <= x < x+width <= output['width'] and 0 <= y < y+height <= output['height']
    if desk.remote:
        assert not a11y.find('Bluetooth adapters', 'push button')
        assert not fixture.writes('third')
        record('a remote session without a private Bluetooth socket displays status and offers no power controls')
    close_controls()
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes accepts typing after Controls')
    record('reopening shows current unnamed-device state inside the output and restores Notes input')


def exercise_power(desk, a11y, fixture, record, open_controls, close_controls, check_symbol):
    send = desk.send
    first_address, second_address = '02:00:00:00:00:01', '02:00:00:00:00:02'
    first_name, second_name = 'Desk radio (hci0)', 'Headset radio (hci1)'
    moved_name = 'Replacement radio (hci0)'

    def objects(first=False, second=True, *, moved=False):
        return {A: adapter(first, '02:00:00:00:00:03' if moved else first_address,
                           'Replacement radio' if moved else 'Desk radio'),
                B: adapter(second, second_address, 'Headset radio'),
                B+'/dev_00': device(B, True, 'Headset')}

    def point(name, role):
        x, y, w, h = a11y.node(name, role)['rect']
        scale = desk.state()['outputs'][0]['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name, role='push button'):
        send('mousemove', *point(name, role), 'click', 1)

    def checked(name, value, *, focused=False):
        def state():
            node = a11y.find(name, 'check box', focused=focused)
            return node if node and ('checked' in node['states']) == value else None
        return wait(state, (name, value, focused))

    def open_adapters():
        click('Bluetooth adapters')
        a11y.node('Bluetooth adapters', 'heading')
        a11y.node('Back to Control Center', 'push button', focused=True)

    def close_adapters():
        click('Back to Control Center')
        a11y.node('Bluetooth adapters', 'push button', focused=True)

    first = fixture.serve('writer', objects())
    if check_symbol:
        x, y, width, height = a11y.node('Bluetooth adapters', 'push button')['rect']
        assert width > 250 and height >= 44, (width, height)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'bluetooth-tile.png',
                desk.session['host_window'])
        scale = desk.state()['outputs'][0]['scale']
        send('mousemove', round((x+width-18)*scale), round((y+height/2)*scale), 'click', 1)
        a11y.node('Back to Control Center', 'push button', focused=True)
    else:
        open_adapters()
    off = checked(first_name, False)
    on = checked(second_name, True)
    if check_symbol:
        def painted_switches():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            for node, enabled in ((off, False), (on, True)):
                x, y, width, height = node['rect']
                left, right = (frame.getpixel((round((x+width-offset)*scale),
                                               round((y+height/2)*scale)))[:3] for offset in (31, 17))
                track, thumb = (left, right) if enabled else (right, left)
                if min(thumb) < 245 or max(track[:2]) >= 180 or (track[2]-track[0] > 140) != enabled:
                    return None
            return frame
        wait(painted_switches, 'distinct Bluetooth adapter switch positions').save(desk.run/'adapter-switches.png')
        record('the Bluetooth tile arrow opens independent off and on switches')
    if desk.remote:
        a11y.press(first_name, 'check box')
        assert not fixture.writes('writer')
        checked(first_name, False)
    send('key', 'Tab')
    checked(first_name, False, focused=True)
    send('key', 'space')
    checked(first_name, True, focused=True)
    checked(second_name, True)
    assert [(x['path'], x['enabled']) for x in fixture.writes('writer')] == [(A, True)]
    close_adapters()
    a11y.node('1 device connected', 'label')
    a11y.node('Headset', 'label')
    record('keyboard powers only the selected adapter, preserves its focus, and leaves the other connection visible')

    open_adapters()
    if desk.remote:
        click(first_name, 'check box')
    else:
        a11y.press(first_name, 'check box')
    checked(first_name, False)
    assert [(x['path'], x['enabled']) for x in fixture.writes('writer')] == [(A, True), (A, False)]
    record('native AT-SPI or authenticated pointer writes the inverse value and the switch follows readback')

    snapshot = fixture.publish('writer', objects(), power='deny', tag='denied')
    click(first_name, 'check box')
    a11y.node('Permission denied for Bluetooth power changes.', 'label')
    checked(first_name, False)
    assert json.loads(snapshot.read_text())['objects'][A][ADAPTER]['Powered'] == ['b', False]
    record('a BlueZ authorization failure is displayed and the adapter remains off')

    fixture.publish('writer', objects(), power='ack', tag='unconfirmed')
    click(first_name, 'check box')
    a11y.node('Could not confirm the Bluetooth power change.', 'label')
    checked(first_name, False)
    assert fixture.writes('writer')[-1]['tag'] == 'unconfirmed'
    record('a successful method reply without matching readback does not report success')

    writes = fixture.writes('writer')
    send('mousemove', *point(first_name, 'check box'), 'mousedown', 1)
    wait(lambda: (node := a11y.find(first_name, 'check box')) and 'pressed' in node['states'],
         'the original adapter receives a held press')
    fixture.publish('writer', objects(moved=True))
    checked(moved_name, False)
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'the original release drains')
    checked(moved_name, False)
    assert fixture.writes('writer') == writes
    record('reusing an adapter path with a different hardware address invalidates the old pressed action')

    fixture.publish('writer', objects(moved=True), tag='before-preflight')
    wait(lambda: fixture.observed('writer', 'sent', 'before-preflight'), 'known old state was just read')
    send('mousemove', *point(moved_name, 'check box'), 'mousedown', 1)
    wait(lambda: (node := a11y.find(moved_name, 'check box')) and 'pressed' in node['states'],
         'the selected adapter receives a held press')
    fixture.publish('writer', objects(), tag='preflight')
    send('mouseup', 1)
    a11y.node('Bluetooth adapter changed. Check its state and try again.', 'label')
    checked(first_name, False)
    assert fixture.observed('writer', 'sent', 'preflight') and fixture.writes('writer') == writes
    record('a fresh preflight rejects a changed adapter before the next displayed poll')

    position = point(first_name, 'check box')
    event_log = desk.run/'atspi-events.jsonl'
    before = event_log.stat().st_size
    fixture.publish('writer', objects(), hold=True, tag='held-owner')
    wait(lambda: fixture.observed('writer', 'requested', 'held-owner'), 'the original service holds an observation')
    send('mousemove', *position, 'click', 1)

    def power_queued():
        with event_log.open('rb') as stream:
            stream.seek(before)
            return any('Changing Bluetooth power…'.encode() in line for line in stream)

    wait(power_queued, 'AT-SPI emits the pending power change before replacement')
    second = fixture.serve('replacement', objects())
    wait(lambda: fixture.ready('replacement'), 'replacement BlueZ service owns the name')
    fixture.release('writer')
    checked(first_name, False)
    checked(second_name, True)
    assert fixture.writes('writer') == writes and not fixture.writes('replacement')
    stop(first)
    record('a pending power selection is discarded on BlueZ owner replacement')

    close_adapters()
    close_controls()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
    open_controls()
    open_adapters()
    item = checked(first_name, False)
    x, y, width, height = item['rect']
    output = desk.state()['outputs'][0]
    assert 0 <= x < x+width <= output['width'] and 0 <= y < y+height <= output['height']
    click(first_name, 'check box')
    checked(first_name, True)
    assert [(row['path'], row['enabled']) for row in fixture.writes('replacement')] == [(A, True)]
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'bluetooth-power-controls.png',
            desk.session['host_window'])
    close_adapters()
    close_controls()
    send('key', 'b')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'b', 'Notes accepts input after the adapter page')
    assert second.poll() is None
    record('the replacement accepts a fresh action on the scaled desktop and returning restores the editor')


def exercise_scan(desk, a11y, fixture, record, open_controls, close_controls):
    send = desk.send
    cached, beacon, nearby, unrelated = A+'/dev_01', A+'/dev_02', A+'/dev_03', B+'/dev_01'
    objects = {A: adapter(True, '02:00:00:00:00:01', 'Desk radio'),
               B: adapter(False, '02:00:00:00:00:02', 'Off radio'),
               cached: device(A, False, 'Cached Only'),
               beacon: device(A, False, 'Known Beacon')}
    objects[beacon][DEVICE]['Paired'] = ['b', True]
    first = fixture.serve('scanner', objects)
    wait(lambda: fixture.ready('scanner'), 'fixture owns BlueZ')
    outside, outside_sender = fixture.background_scan(A)

    def click(name, role='push button'):
        x, y, w, h = a11y.node(name, role)['rect']
        scale = desk.state()['outputs'][0]['scale']
        send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def open_adapters():
        click('Bluetooth adapters')
        a11y.node('Back to Control Center', 'push button', focused=True)
        assert 'enabled' not in a11y.node('Scan with Off radio (hci1)', 'push button')['states']

    def open_scan(*, accessible=False):
        name = 'Scan with Desk radio (hci0)'
        if accessible:
            a11y.press(name, 'push button')
        else:
            click(name)
        a11y.node('Nearby devices', 'heading')
        a11y.node('Back to Bluetooth adapters', 'push button', focused=True)

    def leave_scan():
        click('Back to Bluetooth adapters')
        a11y.node('Back to Control Center', 'push button', focused=True)

    def sessions(owner):
        return [row['sender'] for row in fixture.events(owner, 'scan-start') if row['sender'] != outside_sender]

    def stopped(owner, sender):
        return any(row['sender'] == sender and row['path'] == A and row['owned']
                   for row in fixture.events(owner, 'scan-stop'))

    open_adapters()
    if desk.remote:
        a11y.press('Scan with Desk radio (hci0)', 'push button')
        assert not a11y.find('Nearby devices', 'heading')
    open_scan(accessible=not desk.remote)
    a11y.node('Looking for nearby devices…', 'label')
    active, = sessions('scanner')
    # Reuse each live AT-SPI frame for related checks. Walking the whole
    # tree per label can outlast the scan and leave only the final snapshot.
    def visible_names():
        return {node.get('name') for node in a11y.last
                if {'visible', 'showing'}.issubset(node.get('states', ()))}

    assert not visible_names().intersection({'Cached Only', 'Known Beacon · Paired'})

    objects[nearby] = device(A, False, alias='Nearby <Lab>')
    objects[unrelated] = device(B, False, alias='Foreign adapter')
    objects[beacon][DEVICE]['RSSI'] = ['n', -42]
    fixture.publish('scanner', objects)
    def live_results():
        a11y.snapshot()
        labels = {node.get('name') for node in a11y.last if node.get('role') == 'label'
                  and {'visible', 'showing'}.issubset(node.get('states', ()))}
        return {'Known Beacon · Paired', 'Nearby <Lab>'} <= labels

    wait(live_results, 'paired and nearby labels in the same scan frame')
    assert not visible_names().intersection({'Cached Only', 'Foreign adapter', 'Scan complete.'})
    record('scan observes a current advertisement and a new device on only the selected powered adapter')

    del objects[beacon]
    fixture.publish('scanner', objects)
    wait(lambda: not a11y.find('Known Beacon · Paired'), 'removed device leaves the live results')
    send('key', 'Tab')
    a11y.node('Stop Scan', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node('Nearby <Lab>', 'label', focused=True)
    send('key', 'Shift_L+Tab', 'space')
    a11y.node('Scan complete.', 'label')
    assert stopped('scanner', active)
    assert outside.poll() is None and not any(row['sender'] == outside_sender
                                               for row in fixture.events('scanner', 'scan-stop'))
    objects[A+'/dev_04'] = device(A, False, alias='Late device')
    fixture.publish('scanner', objects)
    a11y.node('Nearby <Lab>', 'label')
    assert not a11y.find('Late device')
    record('keyboard stops its own discovery and retains the result while another D-Bus client still scans')

    fixture.publish('scanner', objects, scan='filter-unsupported')
    click('Scan Again')
    a11y.node('Looking for nearby devices…', 'label')
    assert not a11y.find('Nearby <Lab>')
    active = sessions('scanner')[-1]
    assert any(row['sender']==active for row in fixture.events('scanner','scan-filter'))
    leave_scan()
    wait(lambda: stopped('scanner', active), 'Back stops discovery on its own connection')
    record('unfiltered fallback starts with fresh results and Back releases the second discovery session')

    fixture.publish('scanner', objects, tag='deny', scan='deny')
    open_scan()
    a11y.node('Permission denied for Bluetooth scanning.', 'label')
    active = sessions('scanner')[-1]
    assert not stopped('scanner', active)
    leave_scan()
    record('a denied start reports the BlueZ result and does not send StopDiscovery')

    fixture.publish('scanner', objects, tag='held-start', scan='hold-start')
    open_scan()
    wait(lambda: any(row['tag']=='held-start' for row in fixture.events('scanner','scan-start')),
         'StartDiscovery request is in flight')
    active = sessions('scanner')[-1]
    close_controls()
    (fixture.directory/'scanner.start-release').touch()
    wait(lambda: stopped('scanner', active), 'late start reply is followed by a stop from the same sender')
    assert not any(row['sender']==active for row in fixture.events('scanner','scan-disconnected'))
    record('Escape during a pending start restores Notes and releases a late successful discovery')

    fixture.publish('scanner', objects)
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
    open_controls()
    open_adapters()
    open_scan()
    a11y.node('Looking for nearby devices…', 'label')
    active = sessions('scanner')[-1]
    objects[A+'/dev_05'] = device(A, False, alias='Old owner result')
    fixture.publish('scanner', objects)
    a11y.node('Old owner result', 'label')
    replacement = fixture.serve('new-scanner', {A: objects[A], B: objects[B]})
    wait(lambda: fixture.ready('new-scanner'), 'replacement BlueZ service owns the name')
    a11y.node('Bluetooth adapter unavailable.', 'label')
    wait(lambda: stopped('scanner', active), 'the original owner receives its own stop')
    assert not a11y.find('Old owner result') and not fixture.events('new-scanner','scan-stop')
    leave_scan()
    stop(outside)
    stop(first)
    record('owner replacement withdraws stale devices and releases the scan only with the original service')

    open_scan()
    a11y.node('Looking for nearby devices…', 'label')
    active = sessions('new-scanner')[-1]
    wait(lambda: a11y.find('No devices found.', 'label'), 'scan reaches its automatic deadline', timeout=28)
    assert stopped('new-scanner', active)
    record('an empty scan ends automatically and releases the BlueZ session')

    click('Scan Again')
    a11y.node('Looking for nearby devices…', 'label')
    active = sessions('new-scanner')[-1]
    fixture.publish('new-scanner', {A: objects[A], B: objects[B],
                                   A+'/dev_09': device(A, False, alias='New owner headset')})
    item = a11y.node('New owner headset', 'label')
    x, y, w, h = item['rect']
    output = desk.state()['outputs'][0]
    assert 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'bluetooth-scan.png', desk.session['host_window'])
    os.kill(desk.session['shell_pid'], signal.SIGKILL)
    wait(lambda: any(row['sender'] == active for row in fixture.events('new-scanner','scan-disconnected')),
         'BlueZ releases the discovery sender after abrupt Shell exit')
    assert not stopped('new-scanner', active) and replacement.poll() is None
    record('a visible fresh scan disconnects and releases its BlueZ session when Shell exits abruptly')


def exercise_pair(desk, a11y, fixture, record, open_controls, close_controls):
    send = desk.send
    objects = {A: adapter(True, '02:00:00:00:00:01', 'Desk radio')}
    source = fixture.serve('pairer', objects)
    sequence = 0

    def click(name, role='push button'):
        x, y, w, h = a11y.node(name, role)['rect']
        scale = desk.state()['outputs'][0]['scale']
        send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def enter_adapters():
        click('Bluetooth adapters')
        a11y.node('Back to Control Center', 'push button', focused=True)

    def attempt(name, mode, *, tag='', initial=False, accessible=False):
        nonlocal sequence
        click('Scan with Desk radio (hci0)' if initial else 'Scan Again')
        a11y.node('Looking for nearby devices…', 'label')
        sequence += 1
        destination = f'{A}/dev_{sequence:02}'
        objects[destination] = device(A, False, alias=name)
        objects[destination][DEVICE].update(Address=['s', f'02:00:00:00:01:{sequence:02x}'],
                                          AddressType=['s', 'public'], Paired=['b', False])
        fixture.publish('pairer', objects, tag=tag or mode, pair=mode)
        action = 'Pair ' + name
        if sequence == 1 and desk.remote:
            a11y.press(action, 'push button')
            assert not fixture.events('pairer', 'pair-start')
        if accessible:
            a11y.press(action, 'push button')
        else:
            click(action)
        a11y.node('Pair Bluetooth device', 'heading')
        start = wait(lambda: next((entry for entry in fixture.events('pairer', 'pair-start')
                                   if entry['path'] == destination), None), 'BlueZ received the selected device Pair')
        filters = fixture.events('pairer', 'scan-start')
        assert any(row['sender'] == filters[-1]['sender'] and row['owned']
                   for row in fixture.events('pairer', 'scan-stop')), 'scan is released before pairing'
        assert any(row['sender'] == start['sender'] for row in fixture.events('pairer','pair-register'))
        return start['sender']

    def cleanup(sender, *, canceled=False):
        wait(lambda: any(row['sender'] == sender for row in fixture.events('pairer','pair-unregister')),
             'the explicit pairing agent was unregistered')
        if canceled:
            assert any(row['sender'] == sender for row in fixture.events('pairer','pair-cancel'))

    def done():
        click('Done')
        a11y.node('Back to Bluetooth adapters', 'push button', focused=True)

    def paired(sender, name):
        a11y.node('Device paired.', 'label')
        cleanup(sender)
        # Fixture snapshots are atomic and preserve prior bonds across runs.
        saved = json.loads((fixture.directory/'pairer.json').read_text())['objects']
        objects.update(saved)
        done()
        a11y.node(name+' · Paired', 'label')
        assert not a11y.find('Pair '+name, 'push button')

    enter_adapters()
    active = attempt('Demo headset', 'confirm', initial=True, accessible=not desk.remote)
    a11y.node('004731', 'label')
    a11y.node('Cancel Pairing', 'push button', focused=True)
    assert not a11y.find('991913') and not a11y.find('991914')
    assert fixture.events('pairer','pair-unrelated-rejected')[-1]['sender'] == active
    if desk.remote:
        a11y.press('Confirm Pairing', 'push button')
        assert not fixture.events('pairer', 'pair-prompt')
    send('key', 'Tab')
    a11y.node('Confirm Pairing', 'push button', focused=True)
    send('key', 'space')
    paired(active, 'Demo headset')
    record('numeric confirmation uses a scoped agent and rejects unrelated bus senders, devices and remote AT-SPI')

    def code_field(description):
        return wait(lambda: next((item for item in a11y.snapshot() if item.get('description') == description
                                  and {'focused', 'showing', 'visible'} <= set(item.get('states', ()))), None),
                    description + ' has real focus')

    def masked(description):
        field = code_field(description)
        mask = {'•', '●', '*'}
        assert set(field.get('text') or '') <= mask
        events = desk.run/'atspi-events.jsonl'
        for line in events.read_bytes().splitlines(keepends=True):
            if line.endswith(b'\n'):
                event = json.loads(line)
                if event['path'] == field['path'] and event['member'] == 'TextChanged':
                    assert set(event['args'][3] or '') <= mask

    active = attempt('Legacy keyboard', 'pin')
    code_field('Bluetooth PIN')
    send('type', '--clearmodifiers', '--', 'A74z')
    send('key', 'BackSpace')
    send('type', '--clearmodifiers', '--', 'x')
    masked('Bluetooth PIN')
    click('Submit Code')
    paired(active, 'Legacy keyboard')

    active = attempt('Numeric keypad', 'passkey')
    code_field('Bluetooth passkey')
    send('type', '--clearmodifiers', '--', '004731')
    masked('Bluetooth passkey')
    click('Submit Code')
    paired(active, 'Numeric keypad')
    record('real input edits and submits a masked legacy PIN and a zero-prefixed passkey without exposing either to AT-SPI')

    release = fixture.directory/'pairer.pair-release'
    active = attempt('Display keyboard', 'display-passkey')
    a11y.node('004731', 'label')
    a11y.node('3 of 6 digits entered', 'label')
    release.touch()
    paired(active, 'Display keyboard')

    release.unlink()
    active = attempt('Display PIN keyboard', 'display-pin')
    a11y.node('004731', 'label')
    release.touch()
    paired(active, 'Display PIN keyboard')
    record('display-only challenges show the zero-padded code and passkey entry progress')

    active = attempt('Consent speaker', 'authorize')
    a11y.node('Allow pairing with this Bluetooth device?', 'label')
    click('Confirm Pairing')
    paired(active, 'Consent speaker')
    record('pairing without a numeric comparison still requires explicit consent when BlueZ requests it')

    active = attempt('Unconfirmed speaker', 'ack')
    a11y.node('Could not confirm pairing.', 'label')
    cleanup(active)
    done()
    a11y.node('Pair Unconfirmed speaker', 'push button')
    record('a successful Pair reply with unpaired readback cannot mark a device paired')

    active = attempt('Cancel speaker', 'timeout', tag='cancel')
    a11y.node('004731', 'label')
    click('Cancel Pairing')
    a11y.node('Pairing canceled.', 'label')
    cleanup(active, canceled=True)
    done()
    record('Cancel rejects the pending confirmation and cancels the original Device1 request')

    active = attempt('Escape speaker', 'timeout', tag='escape')
    a11y.node('004731', 'label')
    close_controls()
    cleanup(active, canceled=True)
    record('Escape hides the pairing prompt, releases the agent and restores editor focus')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real scaled pairing output')
    open_controls()
    enter_adapters()
    active = attempt('Timeout speaker', 'timeout', initial=True)
    a11y.node('004731', 'label')
    wait(lambda: a11y.find('Pairing timed out.', 'label'), 'pairing timeout dismisses the challenge', timeout=44)
    cleanup(active, canceled=True)
    done()
    record('the pairing deadline cancels delivery and unregisters the original agent')

    active = attempt('Old owner speaker', 'timeout', tag='owner-change')
    a11y.node('004731', 'label')
    replacement = fixture.serve('new-pairer', {A: objects[A]})
    wait(lambda: fixture.ready('new-pairer'), 'replacement owns BlueZ')
    a11y.node('Bluetooth device unavailable.', 'label')
    cleanup(active, canceled=True)
    assert not a11y.find('004731') and not fixture.events('new-pairer', 'pair-cancel')
    item = a11y.node('Done', 'push button')
    x, y, w, h = item['rect']
    output = desk.state()['outputs'][0]
    assert 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'bluetooth-pairing.png', desk.session['host_window'])
    assert replacement.poll() is None and source.poll() is None
    close_controls()
    assert not fixture.events('pairer','pair-unexpected-agent-method')
    record('replacing BlueZ withdraws the old prompt and cancels only the old owner on the scaled desktop')


def exercise_manage(desk, a11y, fixture, record, open_controls, close_controls):
    send = desk.send
    headset, trackpad, blocked = A+'/dev_01', B+'/dev_02', A+'/dev_03'

    def bond(parent, alias, suffix, *, restricted=False):
        props = device(parent, False, alias)
        props[DEVICE].update(Address=['s', '02:00:00:00:01:'+suffix], AddressType=['s', 'public'],
                             Paired=['b', True], Blocked=['b', restricted])
        return props

    objects = {A: adapter(True, '02:00:00:00:00:01', 'Desk radio'),
               B: adapter(False, '02:00:00:00:00:02', 'Travel radio'),
               headset: bond(A, 'Demo headset', '01'), trackpad: bond(B, 'Travel trackpad', '02'),
               blocked: bond(A, 'Blocked speaker', '03', restricted=True),
               A+'/dev_04': device(A, False, 'Unpaired mouse')}
    source = fixture.serve('manager', objects)

    def point(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        scale = desk.state()['outputs'][0]['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name):
        send('mousemove', *point(name), 'click', 1)

    def open_bonds():
        click('Bluetooth adapters')
        click('Paired Devices')
        a11y.node('Paired devices', 'heading')
        a11y.node('Back to Bluetooth adapters', 'push button', focused=True)

    def enter(name, adapter='hci0', status='Disconnected'):
        click(f'Manage {name} ({adapter}) · {status}')
        a11y.node(name, 'heading')
        a11y.node('Back to Paired Devices', 'push button', focused=True)

    def leave():
        click('Back to Paired Devices')
        a11y.node('Back to Bluetooth adapters', 'push button', focused=True)

    def methods(owner='manager'):
        return [(row['method'], row['path'], row['destination_path']) for row in fixture.events(owner, 'manage')]

    open_bonds()
    a11y.node('Manage Demo headset (hci0) · Disconnected', 'push button')
    a11y.node('Manage Travel trackpad (hci1) · Disconnected', 'push button')
    assert not a11y.find('Manage Unpaired mouse (hci0) · Disconnected')
    assert not fixture.events('manager', 'scan-start')
    enter('Blocked speaker')
    a11y.node('Desk radio (hci0) · Blocked', 'label')
    assert 'enabled' not in a11y.node('Connect', 'push button')['states']
    leave()
    record('bonded devices are available without scanning and a blocked device cannot be connected')

    enter('Demo headset')
    if desk.remote:
        a11y.press('Connect', 'push button')
        assert not methods()
    send('key', 'Tab')
    a11y.node('Connect', 'push button', focused=True)
    send('key', 'space')
    a11y.node('Device connected.', 'label')
    a11y.node('Disconnect', 'push button')
    leave()
    enter('Demo headset', status='Connected')
    if desk.remote:
        click('Disconnect')
    else:
        a11y.press('Disconnect', 'push button')
    a11y.node('Device disconnected.', 'label')
    a11y.node('Connect', 'push button')
    assert methods() == [('Connect',headset,headset),('Disconnect',headset,headset)]
    record('keyboard connects and native accessibility or authenticated pointer disconnects the same device')

    fixture.publish('manager', objects, tag='ack', manage='ack')
    click('Connect')
    a11y.node('Could not confirm the Bluetooth change.', 'label')
    a11y.node('Desk radio (hci0) · Disconnected', 'label')
    fixture.publish('manager', objects, tag='denied', manage='deny')
    click('Connect')
    a11y.node('Permission denied for this Bluetooth operation.', 'label')
    a11y.node('Desk radio (hci0) · Disconnected', 'label')
    assert methods()[-2:] == [('Connect',headset,headset)] * 2
    leave()
    record('authorization errors and unchanged readback keep the actual disconnected state')

    count = len(methods())
    enter('Travel trackpad', adapter='hci1')
    a11y.node('Travel radio (hci1) · Bluetooth off', 'label')
    assert 'enabled' not in a11y.node('Connect', 'push button')['states']
    click('Forget Device…')
    a11y.node('Keep Device', 'push button', focused=True)
    send('key', 'space')
    a11y.node('Forget Device…', 'push button')
    assert len(methods()) == count
    click('Forget Device…')
    close_controls()
    assert len(methods()) == count
    record('keeping a device or leaving the panel abandons the explicit forget confirmation')

    open_controls()
    open_bonds()
    enter('Travel trackpad', adapter='hci1')
    if desk.remote:
        click('Forget Device…')
        a11y.press('Forget', 'push button')
        a11y.node('Forget Device…', 'push button')
        assert len(methods()) == count

    fixture.publish('manager', objects, tag='preflight-prior')
    wait(lambda: fixture.observed('manager', 'sent', 'preflight-prior'), 'previous paired device state was polled')
    click('Forget Device…')
    send('mousemove', *point('Forget'), 'mousedown', 1)
    wait(lambda: (item := a11y.find('Forget', 'push button')) and 'pressed' in item['states'],
         'the original confirmation was pressed')
    objects[trackpad] = bond(B, 'Travel trackpad', '06')
    fixture.publish('manager', objects, tag='before-remove')
    send('mouseup', 1)
    a11y.node('Bluetooth device unavailable.', 'label')
    assert fixture.observed('manager', 'sent', 'before-remove') and len(methods()) == count
    leave()
    record('identity checks reject a device replacement between the confirmation press and D-Bus removal')

    enter('Travel trackpad', adapter='hci1')
    fixture.publish('manager', objects, tag='forget')
    click('Forget Device…')
    a11y.node('Keep Device', 'push button', focused=True)
    send('key', 'Tab')
    a11y.node('Forget', 'push button', focused=True)
    send('key', 'space')
    a11y.node('Device forgotten.', 'label')
    assert methods()[-1] == ('RemoveDevice',trackpad,B)
    objects.pop(trackpad)
    leave()
    assert not a11y.find('Manage Travel trackpad (hci1) · Disconnected')
    a11y.node('Manage Demo headset (hci0) · Disconnected', 'push button')
    record('confirmed forget removes the selected adapter’s bond even when its radio is off')

    enter('Demo headset')
    click('Forget Device…')
    send('mousemove', *point('Forget'), 'mousedown', 1)
    wait(lambda: (item := a11y.find('Forget', 'push button')) and 'pressed' in item['states'],
         'the original forget confirmation has a held press')
    objects[headset] = bond(A, 'Replacement headset', '05')
    count = len(methods())
    fixture.publish('manager', objects, tag='reuse')
    a11y.node('Bluetooth device unavailable.', 'label')
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'the old pointer release drains')
    assert len(methods()) == count
    leave()
    a11y.node('Manage Replacement headset (hci0) · Disconnected', 'push button')
    record('reuse of the same object path invalidates a held forget confirmation')

    enter('Replacement headset')
    fixture.publish('manager', objects, tag='old-owner', manage='hold')
    click('Connect')
    wait(lambda: any(item['tag']=='old-owner' for item in fixture.events('manager','manage')),
         'the old BlueZ owner holds the Connect reply')
    fresh = fixture.serve('new-manager', objects)
    wait(lambda: fixture.ready('new-manager'), 'replacement service owns BlueZ')
    a11y.node('Bluetooth device unavailable.', 'label')
    (fixture.directory/'manager.manage-release').touch()
    wait(lambda: fixture.events('manager','manage-replied'), 'only the old owner replies to the accepted call')
    assert not methods('new-manager')
    leave()
    close_controls()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real narrow remote output')
    open_controls()
    open_bonds()
    wait(lambda: (item := a11y.find('Manage Replacement headset (hci0) · Disconnected', 'push button'))
         and 'enabled' in item['states'], 'fresh management after BlueZ replacement')
    enter('Replacement headset')
    click('Connect')
    a11y.node('Device connected.', 'label')
    assert methods('new-manager') == [('Connect',headset,headset)]
    x, y, width, height = a11y.node('Forget Device…','push button')['rect']
    output = desk.state()['outputs'][0]
    assert 0 <= x < x+width <= output['width'] and 0 <= y < y+height <= output['height']
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'bluetooth-manage.png',
            desk.session['host_window'])
    assert source.poll() is None and fresh.poll() is None
    close_controls()
    record('a late original reply does not act on the new owner, and a new deliberate action reconnects')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--power', action='store_true', help='verify adapter power controls on a private BlueZ socket')
    mode.add_argument('--scan', action='store_true', help='verify device discovery on a private BlueZ socket')
    mode.add_argument('--pair', action='store_true', help='verify pairing and the scoped agent on a private BlueZ socket')
    mode.add_argument('--manage', action='store_true', help='verify paired-device management on a private BlueZ socket')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = dict(extra_args=('--profile', args.profile))
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, extra_args=(),
                       launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'), '--store',
                                 str(releases.store), 'launch', '--bundle', name, '--'])
    mode = next((name for name in ('power', 'scan', 'pair', 'manage') if getattr(args, name)), 'status')
    feature = 'bluetooth-' + mode
    base = ROOT/'.local/verification'/f'{feature}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path(__file__), CLIENT, ROOT/'dependencies/portal/source.json',
             *[ROOT/'shell'/name for name in ('bluetooth_status.py', 'bluetooth_pairing.py', 'bluez.py',
                 'network_status.py', 'system_service_status.py',
                 'power_status.py', 'audio_output.py', 'system_bus.py', 'power_profiles.py',
                 'ControlCenter.qml', 'TopPanel.qml', 'main.py',
                 'PopupTrigger.qml', 'popup_authority.py')],
             *[ROOT/'scripts'/name for name in ('run-session.py', 'verify-session-profile.py',
                 'verify-shell-accessibility.py', 'validation_dock.py', 'validation_remote.py', 'capture.py',
                 'portal_runtime.py')],
             ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
    if args.installed_bundle:
        result['installed_bundle'] = dict(name=name, commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), Path('/run/dbus/system_bus_socket')]
    original = [path_identity(path) for path in references]
    try:
        with tempfile.TemporaryDirectory(prefix='luma-bluetooth-') as temporary:
            fixture = BluezFixture(Path(temporary), base/'bluez-fixture.log')
            try:
                fixture.start_bus()
                run = base/'session'
                system_address = fixture.address
                if mode != 'status' and args.remote_input:
                    options['extra_args'] += ('--bluetooth-socket', str(fixture.socket))
                    system_address = f'unix:path={fixture.directory / "no-system-bus"}'
                with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': system_address,
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}, **options) as (proc, session):
                    result['running_core_sha256'] = session['compositor_build']['sha256']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'shell AT-SPI registration')
                            exercise(helpers.Desktop(run, session, control, remote), a11y, fixture, record, mode, not args.installed_bundle)
                        finally:
                            a11y.close()
                            if remote:
                                remote.close(control)
                assert proc.returncode == 0
            finally:
                fixture.close()
                for observed in fixture.directory.glob('*.observations'):
                    shutil.copyfile(observed, base/observed.name)
        assert not fixture.socket.exists() and [path_identity(path) for path in references] == original
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
        record('private services and session exit and the reference display and system bus remain intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
