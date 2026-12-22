#!/usr/bin/env python3
"""Exercise the network radio with live Shell input and a private D-Bus peer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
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
from validation_panel import activate_status

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT/'tests/clients/network_manager_radio.py'
network = runpy.run_path(str(ROOT/'scripts/verify-network-status.py'))
helpers, Accessibility = network['helpers'], network['Accessibility']
stop = network['stop']
TITLE = 'Wi-Fi'
ROLE = 'check box'


class RadioFixture:
    def __init__(self, directory, evidence, log):
        self.directory = directory
        self.evidence = evidence
        self.log = log
        self.socket = directory/'network.sock'
        self.address = f'unix:path={self.socket}'
        self.bus = None
        self.service = None
        self.config = directory/'radio.json'
        self.events = None

    def start_bus(self):
        self.bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'])
        wait(lambda: self.socket.is_socket() and self.bus.poll() is None, 'isolated network D-Bus')

    def serve(self, name, **state):
        self.publish(**state)
        events = self.evidence/f'{name}.jsonl'
        with self.log.open('ab') as log:
            self.service = subprocess.Popen([sys.executable, str(CLIENT), self.address, str(self.config), str(events)],
                                            stdout=log, stderr=subprocess.STDOUT)
        self.events = events
        return wait(lambda: next((e['owner'] for e in self.read_events() if e['operation'] == 'ready'), None),
                    'radio daemon owns the test name')

    def current(self):
        return json.loads(self.config.read_text())

    def publish(self, *, enabled=True, hardware=True, flags=1, mode='apply', hold=False, tag='', **topology):
        temporary = self.config.with_suffix('.tmp-test')
        temporary.write_text(json.dumps(dict(enabled=enabled, hardware=hardware, flags=flags,
                                             mode=mode, hold=hold, tag=tag, **topology)))
        temporary.replace(self.config)

    def read_events(self):
        if self.events is None or not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_bytes().split(b'\n')[:-1]]

    def writes(self):
        return [event for event in self.read_events() if event['operation'] == 'set']

    def stop_service(self):
        if self.service is not None:
            stop(self.service)
            self.service = None

    def close(self):
        self.stop_service()
        if self.bus is not None:
            stop(self.bus)


def signal_frame(desk, status, level):
    wait(lambda: status()['network'].get('strength') == level, f'primary signal {level}%', timeout=5)
    button = status()['network']
    scale = desk.state()['outputs'][0]['scale']
    x = round((button['x'] + button['width']/2)*scale)
    def shot():
        image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        values = [image.getpixel((x, round(y*scale)))[1] for y in (8, 11, 15)]
        dot = max(image.getpixel((x, round(y*scale)))[1] for y in (18, 19))
        if dot > 170 and [v > 170 for v in values] == [level >= 67, level >= 34, level >= 0]:
            image.save(desk.run/(f'panel-wifi-{level}.png' if level >= 0 else 'panel-wifi-unknown.png'))
            return values
    return wait(shot, f'menu bar arcs at {level}%')


def exercise(desk, a11y, radio, record, *, check_switch=False, chinese_menu=False, read_only=False, baseline=False, networks=False, saved=False, join=False,
             disconnect=False, forget=False, hidden=False, reconnect=False, enterprise=False):
    run, send = desk.run, desk.send
    if networks and radio.current().get('primary_type') == '802-11-wireless':
        def status():
            return helpers.read(run/'shell-state.json').get('top_panel', {})
        wait(lambda: status().get('network', {}).get('visible'), 'Wi-Fi status icon')
        if chinese_menu:
            signal_frame(desk, status, 42)
            for level in (19, 82, 255, 0, 42):
                model = radio.current()
                model['points'][AP+'1']['strength'] = level
                radio.publish(**model)
                # 255 fits the D-Bus byte but lies outside the percentage range.
                signal_frame(desk, status, level if level <= 100 else -1)
                if level == 255:
                    button = status()['network']
                    scale = desk.state()['outputs'][0]['scale']
                    send('mousemove', round((button['x']+button['width']/2)*scale), round(14*scale))
                    wait(lambda: status()['header_hint'].get('text') == '无线局域网已连接 · 信号强度未知',
                         'the menu bar distinguishes missing signal from disconnection')
                    capture(desk.session['display'], desk.session['xauthority'], run/'signal-unknown.png',
                            desk.session['host_window'])
                elif level == 0:
                    hint = wait(lambda: h if (h := status()['header_hint']).get('text') ==
                                '无线局域网已连接 · 信号 0%' else None, 'live signal returns under a stationary pointer')
                    assert abs(hint['x'] + hint['width']/2 - button['x'] - button['width']/2) <= 1, hint
                    send('mousemove', round(500*scale), round(220*scale))
                    wait(lambda: not status()['header_hint'], 'recovered signal hint closes')
            record('an invalid signal leaves the connection dot visible and zero restores the first arc')
            record('menu bar follows the connected access point across all three signal levels')
            activate_status(desk, status, 'network', '无线局域网已连接 · 信号 42%')
            a11y.node('Wi-Fi 网络', 'heading')
            a11y.node('返回控制中心', 'push button', focused=True)
            a11y.node('设计工作室 · 加密 · 42% · 已连接', 'label')
            a11y.node('WWWW-WWWW-WWWW-WWWW-WWWW-WWWW-02 · 开放 · 91%', 'label')
            capture(desk.session['display'], desk.session['xauthority'], run/'menu-wifi-zh.png',
                    desk.session['host_window'])
            send('key', 'Return')
            a11y.node('Wi-Fi 网络…', 'push button', focused=True)
            send('key', 'Escape')
            wait(lambda: not status()['control_center']['visible'], 'Chinese Wi-Fi menu closes')
            assert not any(event['operation'] == 'scan' for event in radio.read_events())
            record('Chinese menu preserves full accessible network names and returns without scanning')
            return
        activate_status(desk, status, 'network', 'Wi-Fi connected · Signal 42%')
        a11y.node('Wi-Fi Networks', 'heading')
        a11y.node('Back to Control Center', 'push button', focused=True)
        a11y.node('Studio <Lab> · Protected · 42% · Connected', 'label')
        assert not any(event['operation'] == 'scan' for event in radio.read_events())
        capture(desk.session['display'], desk.session['xauthority'], run/'menu-wifi.png',
                desk.session['host_window'])
        send('key', 'Return')
        a11y.node('Wi-Fi Networks…', 'push button', focused=True)
        send('key', 'Escape')
        wait(lambda: not status()['control_center']['visible'], 'Wi-Fi popup closes')
        record('menu bar Wi-Fi opens cached networks without a scan and Back focuses the network entry')
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and
             desk.state()['outputs'][0]['scale'] == 1.5, 'fractional remote viewport')

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes window')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'Notes initially focused')
    send('key', 'Super_L+F2')
    wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'menu bar focus')
    focus_control_center(send, panel)
    send('key', 'Down')
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'Controls popup focus')

    if enterprise:
        return exercise_enterprise(desk, a11y, radio, record, read_only, baseline)
    if reconnect:
        return exercise_reconnect(desk, a11y, radio, record, read_only, baseline)
    if hidden:
        return exercise_hidden(desk, a11y, radio, record, read_only, baseline)
    if forget:
        return exercise_forget(desk, a11y, radio, record, read_only, baseline)
    if disconnect:
        return exercise_disconnect(desk, a11y, radio, record, read_only, baseline)
    if join:
        return exercise_join(desk, a11y, radio, record, read_only, baseline)
    if saved:
        return exercise_saved(desk, a11y, radio, record, read_only, baseline)
    if networks:
        return exercise_networks(desk, a11y, radio, record, read_only, baseline)

    def shown_wired():
        a11y.node('Internet available', 'label')
        a11y.node('Ethernet · Luma Wired', 'label')

    def radio_state(checked, enabled=True):
        def matches():
            node = a11y.find(TITLE, ROLE)
            return node if (node and ('checked' in node['states']) == checked
                            and ('enabled' in node['states']) == enabled) else None
        return wait(matches, f'Wi-Fi checked={checked} enabled={enabled}')

    def point(checked):
        x, y, w, h = radio_state(checked)['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(checked):
        send('mousemove', *point(checked), 'click', 1)

    shown_wired()
    if baseline:
        assert not a11y.find(TITLE, ROLE) and not radio.writes()
        record('the previous release reports wired connectivity without a Wi-Fi control')
        return
    if read_only:
        radio_state(True, enabled=False)
        assert not radio.writes()
        record('authenticated RFB without a configured network bus reports Wi-Fi as read-only')
        return

    original_owner = next(e['owner'] for e in radio.read_events() if e['operation'] == 'ready')
    def painted_switch(checked, name):
        def frame():
            return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])

        if not check_switch:
            frame().save(run/name)
            return
        x, y, width, height = radio_state(checked)['rect']
        scale = desk.state()['outputs'][0]['scale']

        def settled():
            image = frame()
            left, right = (image.getpixel((round((x + width - offset)*scale),
                                          round((y + height/2)*scale)))[:3] for offset in (31, 17))
            track, thumb = (left, right) if checked else (right, left)
            active = track[2] - track[0] > 140
            if min(thumb) >= 245 and active == checked and max(track[:2]) < 180:
                return image

        wait(settled, 'confirmed Wi-Fi switch position '+name).save(run/name)

    painted_switch(True, 'wifi-on.png')
    if desk.remote:
        a11y.press(TITLE, ROLE)
        assert not radio.writes()
        radio_state(True)
        record('authenticated RFB uses input receipts for writes and rejects AT-SPI Press')
        x, y = point(True)
        send('mousemove', x, y, 'mousedown', 1, 'mouseup', 1)
    else:
        a11y.press(TITLE, ROLE)
    radio_state(False)
    painted_switch(False, 'wifi-off.png')
    assert radio.current()['enabled'] is False
    assert [(e['enabled'], e['interactive']) for e in radio.writes()] == [(False, True)]
    shown_wired()
    record('the real popup disables Wi-Fi through one authorized D-Bus write while retaining wired status')

    send('mousemove', *point(False), 'mousedown', 1)
    wait(lambda: (node := a11y.find(TITLE, ROLE)) and 'pressed' in node['states'], 'fresh pointer press')
    send('mouseup', 1)
    radio_state(True)
    assert radio.current()['enabled'] is True and [e['enabled'] for e in radio.writes()] == [False, True]
    record('a fresh input turns Wi-Fi on and the checked state follows the service readback')

    radio.publish(mode='deny', tag='denied')
    click(True)
    a11y.node('Permission denied for Wi-Fi changes.', 'label')
    radio_state(True)
    if check_switch:
        painted_switch(True, 'wifi-denied.png')
    assert radio.current()['enabled'] and radio.writes()[-1]['tag'] == 'denied'
    record('authorization denial leaves the previous state checked')

    radio.publish(mode='ack', tag='unconfirmed')
    click(True)
    a11y.node('Could not confirm the Wi-Fi change.', 'label')
    radio_state(True)
    assert radio.current()['enabled'] and radio.writes()[-1]['tag'] == 'unconfirmed'
    record('a successful reply without the requested state leaves the displayed radio unchanged')

    before = radio.writes()
    send('mousemove', *point(True), 'mousedown', 1)
    wait(lambda: (node := a11y.find(TITLE, ROLE)) and 'pressed' in node['states'], 'original radio press')
    radio.publish(enabled=False, tag='external')
    radio_state(False)
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'original release drains')
    assert radio.writes() == before
    record('an external radio change invalidates an already pressed control')

    radio.publish(enabled=False, hardware=False, tag='rfkill')
    message_path = a11y.node('Wi-Fi hardware switch is off', 'label')['path']
    radio_state(False, enabled=False)
    assert radio.writes() == before
    record('hardware blocking disables the control and provides a visible reason')
    radio.publish(enabled=False, flags=0, tag='no-radio')
    wait(lambda: not a11y.find(TITLE, ROLE), 'radio disappears')
    shown_wired()
    record('no detected WLAN hides the radio while wired network status remains visible')

    radio.publish(enabled=False, tag='ready')
    position = point(False)
    radio.publish(enabled=False, hold=True, tag='held-owner')
    send('mousemove', *position, 'click', 1)
    # The pending read lasts at most one second. Query the same status label
    # directly so a full AT-SPI tree walk cannot hide the transition.
    def changing():
        node = a11y.request('node', path=message_path)
        return (node.get('name') == 'Changing Wi-Fi…' and node.get('role') == 'label'
                and {'visible', 'showing'}.issubset(node.get('states', ())))
    wait(changing, 'pending Wi-Fi change is visible to AT-SPI')
    wait(lambda: any(e['operation'] == 'read' and e['tag'] == 'held-owner' for e in radio.read_events()),
         'old owner holds the configuration read')
    assert radio.writes() == before
    radio.stop_service()
    a11y.node('Network service unavailable', 'label')
    a11y.node('Wi-Fi changed. Check its state and try again.', 'label')
    assert radio.serve('replacement', enabled=False) != original_owner
    radio_state(False)
    assert not radio.writes()
    shown_wired()
    click(False)
    radio_state(True)
    assert len(radio.writes()) == 1 and radio.writes()[0]['enabled'] is True
    record('owner replacement discards the outstanding old action and accepts a new gesture')

    send('key', 'Escape')
    wait(lambda: panel().get('native_focused') and not panel().get('control_center', {}).get('visible'),
         'focus returns to the menu bar')
    send('key', 'Escape')
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'Notes editing focus returns')
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes receives focused input')
    record('closing Controls restores ordinary typing to the original window')


DEVICE = '/org/freedesktop/NetworkManager/Devices/'
AP = '/org/freedesktop/NetworkManager/AccessPoint/'


def wifi_topology():
    def sample(name, strength, *, secured=True):
        return dict(ssid=list(name), strength=strength, privacy=int(secured), rsn=0x100 if secured else 0)

    return dict(devices={
        DEVICE+'1': dict(type=2, name='wlan0', udi='fixture:radio-one', state=100, managed=True,
                         active=AP+'1', points=[AP+str(i) for i in (1,2,3,4,5)], last=-1),
        DEVICE+'2': dict(type=2, name='wlan1', udi='fixture:radio-two', state=30, managed=True,
                         active='/', points=[AP+'6'], last=-1),
        DEVICE+'3': dict(type=1, name='eth0', udi='fixture:wired', state=100, managed=True,
                         active='/', points=[], last=-1),
    }, points={
        AP+'1': sample(b'Studio <Lab>', 42),
        AP+'2': sample(b'Studio <Lab>', 89),
        AP+'3': sample(b'Studio <Lab>', 91, secured=False),
        AP+'4': sample(b'', 99),
        AP+'5': sample(b'Control\x01\xff', 255),
        AP+'6': sample(b'Annex', 78),
    })


def exercise_networks(desk, a11y, radio, record, read_only, baseline):
    send = desk.send
    entry, heading = 'Wi-Fi Networks…', 'Wi-Fi Networks'

    def point(name, role='push button'):
        x, y, w, h = a11y.node(name, role)['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name):
        send('mousemove', *point(name), 'click', 1)

    def scans():
        return [(event['path'], event['tag']) for event in radio.read_events() if event['operation'] == 'scan']

    def open_page():
        click(entry)
        a11y.node(heading, 'heading')
        a11y.node('Back to Control Center', 'push button', focused=True)

    if baseline:
        a11y.node(TITLE, ROLE)
        assert not a11y.find(entry) and not scans()
        record('previous installation exposes the Wi-Fi switch without a network list')
        return

    open_page()
    active = 'Studio <Lab> · Protected · 42% · Connected'
    a11y.node(active, 'label')
    a11y.node('Studio <Lab> · Open · 91%', 'label')
    a11y.node('Control�� · Protected · Signal unavailable', 'label')
    assert not a11y.find('Studio <Lab> · Protected · 89%') and not scans()
    assert not a11y.find(' · Protected · 99%')
    assert not a11y.find('Adapter · eth0')
    record('cached results group duplicate APs, retain open and protected variants, and display the active signal')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-networks.png', desk.session['host_window'])

    if read_only:
        assert 'enabled' not in a11y.node('Scan', 'push button')['states']
        assert not scans()
        record('default authenticated RFB can read cached results with Scan disabled')
        return

    if desk.remote:
        a11y.press('Scan', 'push button')
        assert not scans()
        record('remote AT-SPI cannot submit a scan on the explicitly configured bus')

    click('Next Adapter')
    a11y.node('Adapter · wlan1', 'label')
    a11y.node('Annex · Protected · 78%', 'label')
    assert not a11y.find(active)
    topology = wifi_topology()
    radio.publish(**topology, tag='accepted')
    if desk.remote:
        click('Scan')
    else:
        a11y.press('Scan', 'push button')
    wait(lambda: scans() == [(DEVICE+'2','accepted')], 'scan goes to the selected adapter')
    assert next(e for e in radio.read_events() if e['operation'] == 'scan')['interactive']
    a11y.node('Scanning for Wi-Fi networks…', 'label')
    assert 'enabled' not in a11y.node('Scan', 'push button')['states']
    record('the selected adapter receives one request and its acknowledgement leaves the scan pending')

    topology['points'][AP+'6']['ssid'] = list(b'New Annex')
    topology['devices'][DEVICE+'2']['last'] = 1
    radio.publish(**topology, tag='old-time')
    wait(lambda: any(e['operation']=='last-scan' and e['tag']=='old-time' for e in radio.read_events()),
         'NetworkManager reports a stale scan time')
    a11y.node('Scanning for Wi-Fi networks…', 'label')
    assert not a11y.find('New Annex · Protected · 78%')
    topology['devices'][DEVICE+'2']['last'] = time.clock_gettime_ns(time.CLOCK_BOOTTIME)//1_000_000
    radio.publish(**topology, tag='completed')
    a11y.node('New Annex · Protected · 78%', 'label')
    a11y.node('Wi-Fi scan complete.', 'label')
    assert not a11y.find('Annex · Protected · 78%') and not a11y.find('Scanning for Wi-Fi networks…')
    record('only a scan timestamp at or after submission refreshes the visible list')

    click('Next Adapter')
    a11y.node(active, 'label')
    assert not a11y.find('Wi-Fi scan complete.')
    click('Next Adapter')
    a11y.node('New Annex · Protected · 78%', 'label')
    a11y.node('Wi-Fi scan complete.', 'label')
    record('the completion notice remains scoped to the adapter that was scanned')

    radio.publish(**topology, scan='deny', tag='denied')
    click('Scan')
    a11y.node('Permission denied for Wi-Fi scans.', 'label')
    a11y.node('New Annex · Protected · 78%', 'label')
    assert scans()[-1] == (DEVICE+'2','denied')
    record('NetworkManager authorization denial keeps the cached results visible')

    radio.publish(**topology, tag='timeout')
    click('Scan')
    a11y.node('Scanning for Wi-Fi networks…', 'label')
    a11y.node('Wi-Fi scan timed out.', 'label')
    assert scans()[-1] == (DEVICE+'2','timeout')
    record('a scan with an unchanged LastScan reaches a visible timeout')

    radio.publish(**topology, scan='hold', tag='close-page')
    click('Scan')
    wait(lambda: scans()[-1] == (DEVICE+'2','close-page'), 'old scan has been sent')
    click('Back to Control Center')
    a11y.node(entry, 'push button', focused=True)
    assert not a11y.find(heading, 'heading')
    open_page()
    a11y.node(active, 'label')
    events = [e for e in radio.read_events() if e.get('tag') == 'close-page']
    submitted = next(e['monotonic_ns'] for e in events if e['operation'] == 'scan')
    reopened = next(e['monotonic_ns'] for e in events
                    if e['operation'] == 'inventory' and e['monotonic_ns'] > submitted)
    assert (reopened - submitted) / 1e9 < 14, (reopened - submitted) / 1e9
    assert not a11y.find('Scanning for Wi-Fi networks…')
    assert scans()[-1] == (DEVICE+'2','close-page')
    record('closing the page stops observing the old scan and reopening starts from the current cache')

    radio.publish(**topology, tag='retiring-service')
    click('Scan')
    wait(lambda: scans()[-1] == (DEVICE+'1','retiring-service'), 'old service received the scan')
    radio.stop_service()
    a11y.node('Wi-Fi networks unavailable.', 'label')
    assert not a11y.find(active)
    topology['points'][AP+'1']['ssid'] = list(b'Replacement AP')
    radio.serve('replacement', **topology)
    a11y.node('Replacement AP · Protected · 42% · Connected', 'label')
    assert not scans() and not a11y.find(active)
    record('a new NetworkManager owner replaces the old cache without replaying the request')

    send('key', 'Escape')
    # The popup's last frame can disappear before focus returns to the bar.
    wait(lambda: (panel := helpers.read(desk.run/'shell-state.json').get('top_panel', {}))
         .get('native_focused') and not panel.get('control_center', {}).get('visible'),
         'Controls closes and the menu bar receives focus')
    send('key', 'Escape')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('focused'), 'Notes editing focus returns')
    record('Escape returns focus to the original Notes window')


SETTINGS = '/org/freedesktop/NetworkManager/Settings/'
WIFI_ACTIVE = '/org/freedesktop/NetworkManager/ActiveConnection/42'
UUID_PREFIX = 'cf13a252-5f41-42fa-92ca-bd0cc3ab'


def saved_topology():
    topology = wifi_topology()
    device = topology['devices'][DEVICE+'1']
    device.update(state=30, active='/', profiles=[SETTINGS+str(i) for i in (1, 2, 3, 4)])
    topology['points'][AP+'1']['bssid'] = '02:00:00:00:00:01'
    topology['points'][AP+'2']['bssid'] = '02:00:00:00:00:02'

    def profile(number, name, ssid, *, security='wpa-psk', bssid=b''):
        return dict(id=name, uuid=UUID_PREFIX+f'{number:04x}', type='802-11-wireless',
                    ssid=list(ssid), security=security, bssid=list(bssid))

    topology['profiles'] = {
        SETTINGS+'1': profile(1, 'Office Portable', b'Studio <Lab>'),
        SETTINGS+'2': profile(2, 'Office <Fixed>', b'Studio <Lab>', bssid=bytes.fromhex('020000000001')),
        SETTINGS+'3': profile(3, 'Open Lab', b'Studio <Lab>', security=''),
        SETTINGS+'4': profile(4, 'Other network', b'Different'),
    }
    return topology


def exercise_saved(desk, a11y, radio, record, read_only, baseline):
    send = desk.send
    heading = 'Wi-Fi Networks'
    protected = 'Saved profiles for Studio <Lab> (Protected)'
    public = 'Saved profiles for Studio <Lab> (Open)'
    portable = 'Connect with Office Portable'
    fixed = 'Connect with Office <Fixed>'
    joining = 'Connecting to Wi-Fi…'
    changed = 'Wi-Fi network or saved profile changed. Try again.'

    def point(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name):
        send('mousemove', *point(name), 'click', 1)

    def activations():
        return [event for event in radio.read_events() if event['operation'] == 'activate']

    def requested(tag, profile, ap):
        event = wait(lambda: next((e for e in activations() if e['tag'] == tag), None), tag)
        assert (event['profile'], event['device'], event['ap']) == (profile, DEVICE+'1', ap)
        assert event['interactive']
        return event

    def activation(profile, state, uuid=None):
        return dict(profile=profile, state=state, device=DEVICE+'1',
                    uuid=uuid or topology['profiles'][profile]['uuid'])

    def expand():
        if not a11y.find(portable, 'push button'):
            click(protected)
        a11y.node(portable, 'push button')
        a11y.node(fixed, 'push button')

    click('Wi-Fi Networks…')
    a11y.node(heading, 'heading')
    a11y.node('Studio <Lab> · Protected · 89%', 'label')
    a11y.node('Studio <Lab> · Open · 91%', 'label')
    if baseline or read_only:
        assert not a11y.find(protected) and not a11y.find(public) and not activations()
        assert not any(e['operation']=='settings' for e in radio.read_events())
        record('the previous release or default remote route exposes the network list without saved profiles')
        return

    click(public)
    a11y.node('Connect with Open Lab', 'push button')
    assert not a11y.find(portable) and not a11y.find('Connect with Other network')
    expand()
    assert not a11y.find('Connect with Open Lab')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-saved.png', desk.session['host_window'])
    record('saved choices match exact SSID and security and preserve two compatible profiles')

    if desk.remote:
        a11y.press(fixed, 'push button')
        assert not activations()
        record('remote AT-SPI cannot activate a saved profile on the configured bus')

    topology = saved_topology()
    selected = SETTINGS+'2'
    radio.publish(**topology, activation=activation(selected,1), tag='authorized')
    if desk.remote:
        click(fixed)
    else:
        a11y.press(fixed, 'push button')
    requested('authorized',selected,AP+'1')
    a11y.node(joining, 'label')
    assert not a11y.find('Wi-Fi connection active.')
    record('the chosen BSSID-bound profile reaches NetworkManager and an acknowledgement stays pending')

    connected = saved_topology()
    connected['devices'][DEVICE+'1'].update(state=100, active=AP+'1', active_connection=WIFI_ACTIVE)
    radio.publish(**connected, activation=activation(selected,2), tag='active')
    a11y.node('Wi-Fi connection active.', 'label')
    a11y.node('Studio <Lab> · Protected · 42% · Connected', 'label')
    assert len(activations()) == 1
    record('matching connection, device and wireless State confirm success and update the active row')

    open_profile = SETTINGS+'3'
    radio.publish(**connected, activation=activation(open_profile,1), tag='open-profile')
    click(public)
    click('Connect with Open Lab')
    requested('open-profile', open_profile, AP+'3')
    a11y.node(joining, 'label')
    open_connected = saved_topology()
    open_connected['devices'][DEVICE+'1'].update(state=100, active=AP+'3', active_connection=WIFI_ACTIVE)
    radio.publish(**open_connected, activation=activation(open_profile,2), tag='open-active')
    a11y.node('Studio <Lab> · Open · 91% · Connected', 'label')
    a11y.node('Wi-Fi connection active.', 'label')
    record('a saved open profile activates only the open access point with the same SSID')

    radio.publish(**topology, activate_mode='deny', tag='denied')
    a11y.node('Studio <Lab> · Protected · 89%', 'label')
    wait(lambda: not a11y.find('Wi-Fi connection active.'), 'disconnection clears the active notice')
    expand()
    click(portable)
    requested('denied',SETTINGS+'1',AP+'2')
    a11y.node('Permission denied for this Wi-Fi connection.', 'label')
    a11y.node(portable, 'push button')
    record('authorization refusal keeps the saved choices available to the user')

    radio.publish(**topology, activation=activation(selected,1), tag='wrong-profile')
    click(fixed)
    requested('wrong-profile',selected,AP+'1')
    a11y.node(joining, 'label')
    radio.publish(**topology, activation=activation(selected,2,UUID_PREFIX+'ffff'), tag='wrong-uuid')
    a11y.node(changed, 'label')
    assert not a11y.find('Wi-Fi connection active.')
    record('an active object with a different profile UUID cannot confirm the original request')

    radio.publish(**topology, activation=activation(selected,1), tag='failure')
    click(fixed)
    requested('failure',selected,AP+'1')
    radio.publish(**topology, activation=activation(selected,4), tag='deactivated')
    a11y.node('Could not connect to Wi-Fi.', 'label')
    record('a deactivated target reports failure after the initial method acknowledgement')

    before = activations()
    radio.publish(**topology, tag='old-profile')
    send('mousemove', *point(fixed), 'mousedown', 1)
    wait(lambda: (node:=a11y.find(fixed,'push button')) and 'pressed' in node['states'], 'original profile press')
    replacement = saved_topology()
    replacement['profiles'][selected].update(id='Replaced profile', uuid=UUID_PREFIX+'ffee')
    radio.publish(**replacement, tag='replacement-uuid')
    a11y.node('Connect with Replaced profile', 'push button')
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'old press release drains')
    assert activations() == before
    record('a held press becomes invalid if a saved object path is reused for another UUID')

    radio.publish(**replacement, activate_mode='hold', tag='old-owner')
    click('Connect with Replaced profile')
    requested('old-owner',selected,AP+'1')
    a11y.node(joining, 'label')
    radio.stop_service()
    a11y.node('Wi-Fi networks unavailable.', 'label')
    radio.serve('replacement', **topology)
    a11y.node('Studio <Lab> · Protected · 89%', 'label')
    assert not activations() and not a11y.find(joining)
    record('NetworkManager replacement discards the old pending activation without replay')

    send('key','Escape')
    wait(lambda: not helpers.read(desk.run/'shell-state.json').get('top_panel', {})
         .get('control_center', {}).get('visible'), 'Controls closes')
    send('key','Escape')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('focused'), 'Notes regains edit focus')
    record('leaving the Wi-Fi page restores the original editing focus')


JOIN_POINTS = {
    'WPA2 Lab': (1, 91, 0x100, 'wpa-psk'),
    'WPA3 Lab': (2, 82, 0x500, 'sae'),
    'Open Lab': (3, 73, 0, 'open'),
    'OWE Lab': (4, 64, 0x800, 'owe'),
    'Suite B Lab': (5, 55, 0x2000, ''),
}


def join_topology():
    topology = wifi_topology()
    topology['devices'][DEVICE+'1'].update(state=30, active='/')
    for name, (number, strength, rsn, _) in JOIN_POINTS.items():
        topology['points'][AP+str(number)] = dict(ssid=list(name.encode()), strength=strength,
                                                  privacy=int(bool(rsn)), rsn=rsn)
    return topology


def exercise_join(desk, a11y, radio, record, read_only, baseline):
    password_field = 'Wi-Fi password'
    connect = 'Connect'
    remember = 'Remember Network'
    back = 'Back to Wi-Fi networks'

    def click(name):
        x, y, w, h = a11y.node(name)['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def row(name):
        _, strength, rsn, _ = JOIN_POINTS[name]
        return f'{name} · {"Protected" if rsn else "Open"} · {strength}%'

    def open_form(name, security):
        click('Join '+name)
        a11y.node('Join Wi-Fi Network', 'heading')
        a11y.node(name, 'label')
        a11y.node(security, 'label')

    def joined():
        return [event for event in radio.read_events() if event['operation'] == 'join']

    def enabled(name, status):
        def matches():
            node = a11y.find(name)
            return node if node and ('enabled' in node['states']) == status else None
        return wait(matches, f'{name} enabled={status}')

    def enter(password):
        a11y.node(password_field, focused=True)
        desk.send('type', '--clearmodifiers', '--', password)
        wait(lambda: (node := a11y.find(password_field)) and node.get('text') == '•' * len(password),
             'password is available to accessibility as mask characters')

    def request(name, password='', persist=False, *, deny=False, keyboard=False):
        point, _, _, mode = JOIN_POINTS[name]
        offset = len(joined())
        radio.publish(**join_topology(), expected_password=password, tag=name,
                      activate_mode='deny' if deny else 'apply')
        if keyboard:
            desk.send('key', 'Return')
        else:
            click(connect)
        event = wait(lambda: next((e for e in joined()[offset:] if e['tag'] == name), None), name+' activation')
        assert (event['device'], event['ap'], event['ssid'], event['mode']) == (
            DEVICE+'1', AP+str(point), list(name.encode()), mode)
        assert event['proto'] == ([] if mode == 'open' else ['rsn'])
        assert event['interactive'] and event['password_present'] == bool(password) and event['password_matches']
        assert event['persist'] == ('disk' if persist else 'volatile') and event['autoconnect'] == persist
        if deny:
            a11y.node('Permission denied for this Wi-Fi connection.', 'label')
            return
        a11y.node('Connecting to Wi-Fi…', 'label')
        assert not a11y.find('Wi-Fi connection active.')
        active = join_topology()
        active['devices'][DEVICE+'1'].update(state=100, active=AP+str(point), active_connection=WIFI_ACTIVE)
        radio.publish(**active, activation=dict(profile=SETTINGS+'42', state=2, uuid=event['uuid'],
                                               device=DEVICE+'1'))
        a11y.node(row(name)+' · Connected', 'label')
        a11y.node('Wi-Fi connection active.', 'label')
        radio.publish(**join_topology())
        a11y.node(row(name), 'label')
        wait(lambda: not a11y.find('Wi-Fi connection active.'), 'active notice clears on disconnection')

    click('Wi-Fi Networks…')
    a11y.node('Wi-Fi Networks', 'heading')
    for name in JOIN_POINTS:
        a11y.node(row(name), 'label')
    if baseline or read_only:
        assert all(not a11y.find('Join '+name) for name in JOIN_POINTS)
        assert not joined()
        record('the previous release or default remote route shows networks without a Join action')
        return

    assert not a11y.find('Join Suite B Lab')
    open_form('WPA2 Lab', 'WPA2 Personal')
    assert 'checked' not in a11y.node(remember, 'check box')['states']
    enter('mini')
    enabled(connect, False)
    a11y.node('Use 8–63 ASCII characters or 64 hexadecimal digits.', 'label')
    click(back)
    a11y.node('Wi-Fi Networks', 'heading')
    assert not joined()
    open_form('WPA2 Lab', 'WPA2 Personal')
    assert a11y.node(password_field, focused=True).get('text') == ''
    enabled(connect, False)
    record('WPA2 rejects a short password and reopening after Back starts with an empty field')

    psk = 'labonlypass'
    enter('discard')
    desk.send('key', 'ctrl+a', 'BackSpace')
    wait(lambda: (node := a11y.find(password_field)) and node.get('text') == '', 'password selection clears')
    enter(psk)
    enabled(connect, True)
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-join.png', desk.session['host_window'])
    if desk.remote:
        a11y.press(connect, 'push button')
        a11y.node('Could not submit the Wi-Fi connection.', 'label')
        assert not joined()
        enter(psk)
        record('remote AT-SPI cannot submit a pending password to NetworkManager')
    request('WPA2 Lab', psk, keyboard=True)
    record('physical input activates WPA2 with the masked password and a volatile profile by default')

    open_form('WPA3 Lab', 'WPA3 Personal')
    sae = 'mesh'
    enter(sae)
    click(remember)
    wait(lambda: (node := a11y.find(remember, 'check box')) and 'checked' in node['states'], 'remember enabled')
    request('WPA3 Lab', sae, persist=True)
    record('WPA2/WPA3 transition mode selects SAE and explicit Remember creates an autoconnecting disk profile')

    open_form('Open Lab', 'Open network')
    assert not a11y.find(password_field)
    request('Open Lab')
    record('an open network activates without credentials or a wireless security setting')
    open_form('OWE Lab', 'Enhanced Open')
    assert not a11y.find(password_field)
    request('OWE Lab', deny=True)
    open_form('OWE Lab', 'Enhanced Open')
    request('OWE Lab')
    record('Enhanced Open activates OWE without credentials after an earlier permission refusal')

    open_form('WPA2 Lab', 'WPA2 Personal')
    enter(psk)
    replacement = join_topology()
    replacement['points'][AP+'1']['ssid'] = list(b'Replacement')
    radio.publish(**replacement)
    a11y.node('Wi-Fi network changed. Choose it again.', 'label')
    enabled(connect, False)
    assert not a11y.find(password_field) and len(joined()) == 5
    record('a reused access-point path invalidates the open form before another write')

    for filename in ('atspi-events.jsonl', 'shell.log'):
        path = desk.run/filename
        contents = path.read_bytes()
        assert not any(credential.encode() in contents for credential in (psk, sae))
    assert not any(credential in json.dumps(radio.read_events()) for credential in (psk, sae))
    record('the accessibility trace, Shell log and recorded D-Bus events omit fixture passwords')


SECOND_ACTIVE = '/org/freedesktop/NetworkManager/ActiveConnection/43'
NEW_ACTIVE = '/org/freedesktop/NetworkManager/ActiveConnection/44'


def enterprise_topology():
    topology = wifi_topology()
    topology['devices'][DEVICE+'1'].update(state=30, active='/', points=[AP+'1', AP+'2'])
    topology['points'] = {
        AP+'1': dict(ssid=list(b'Enterprise Lab'), strength=90, privacy=1, rsn=0x200),
        AP+'2': dict(ssid=list(b'Suite B Lab'), strength=65, privacy=1, rsn=0x2000),
    }
    return topology


def exercise_enterprise(desk, a11y, radio, record, read_only, baseline):
    username = 'Wi-Fi username'
    domain = 'Authentication server domain'
    password = 'Wi-Fi password'
    connect = 'Connect'
    pending = 'Connecting to Wi-Fi…'
    online = 'Wi-Fi connection active.'
    security = 'WPA Enterprise (PEAP)'
    identity, server, secret = 'member@office.example', 'Radius.Office.EXAMPLE', 'fixture-enterprise-pass'
    ca = next(path for path in ('/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt',
                                '/etc/ssl/cert.pem') if Path(path).is_file())

    def click(name, role=None):
        x, y, w, h = a11y.node(name, role)['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def enter(field, text):
        if not a11y.find(field, focused=True):
            click(field)
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', text)
        shown = '•' * len(text) if field == password else text
        wait(lambda: (node := a11y.find(field)) and node.get('text') == shown, f'{field} updated')

    def enabled(expected):
        return wait(lambda: (node := a11y.find(connect)) and ('enabled' in node['states']) == expected,
                    f'{connect} enabled={expected}')

    def requests():
        return [event for event in radio.read_events() if event['operation'] == 'join']

    def submit(name, adapter, *, hidden=False, remember=False, deny=False):
        offset = len(requests())
        topology = hidden_topology if hidden else enterprise_topology
        point = AP+'7' if hidden else AP+'1'
        radio.publish(**topology(), expected_password=secret, expected_identity=identity,
                      expected_ca=list(f'file://{ca}\0'.encode()), tag=name,
                      activate_mode='deny' if deny else 'apply')
        enabled(True)
        click(connect)
        event = wait(lambda: next(iter(requests()[offset:]), None), name+' addressed to NetworkManager')
        assert event['tag'] == name and event['device'] == adapter and event['ap'] == ('/' if hidden else point)
        assert event['hidden'] == hidden and event['ssid'] == list(name.encode())
        assert event['mode'] == 'wpa-eap' and event['proto'] == ['rsn'] and event['eap'] == ['peap']
        assert event['phase2'] == 'mschapv2' and event['server'] == server.lower()
        assert all(event[key] for key in ('interactive', 'identity_matches', 'ca_cert_matches',
                                          'password_present', 'password_matches')) and not event['personal_secret_present']
        assert event['persist'] == ('disk' if remember else 'volatile') and event['autoconnect'] == remember
        if deny:
            a11y.node('Permission denied for this Wi-Fi connection.', 'label')
            return
        a11y.node(pending, 'label')
        connected = topology()
        device = connected['devices'][adapter]
        device.update(state=100, active=point, active_connection=WIFI_ACTIVE)
        if hidden:
            device['points'] = [point]
        connected['points'][point] = dict(ssid=list(name.encode()), strength=90, privacy=1, rsn=0x100)
        active = dict(profile=SETTINGS+'42', state=2, uuid=event['uuid'], device=adapter)
        radio.publish(**connected, activation=active, tag='wrong-eap-security')
        wait(lambda: sum(e['operation'] == 'active-read' and e['tag'] == 'wrong-eap-security'
                         for e in radio.read_events()) >= 2, 'active object read with an incompatible AP')
        a11y.node(pending, 'label')
        assert not a11y.find(online)
        connected['points'][point]['rsn'] = 0x200
        radio.publish(**connected, activation=active)
        a11y.node(online, 'label')

    click('Wi-Fi Networks…')
    a11y.node('Enterprise Lab · Protected · 90%', 'label')
    a11y.node('Suite B Lab · Protected · 65%', 'label')
    assert not a11y.find('Join Suite B Lab')
    if baseline or read_only:
        assert not a11y.find('Join Enterprise Lab') and not requests()
        if read_only:
            assert not a11y.find('Join Hidden Network…')
        record('the previous release or default read-only input exposes no PEAP form')
        return

    click('Join Enterprise Lab')
    a11y.node(security, 'label')
    a11y.node(username, focused=True)
    enter(username, identity)
    enter(password, secret)
    enabled(False)
    enter(domain, '*.office.example')
    enabled(False)
    enter(domain, 'radius.office.example;other.example')
    enabled(False)
    enter(domain, server)
    enabled(True)
    assert not requests()
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-enterprise.png', desk.session['host_window'])
    record('visible PEAP starts with username focus and requires a single exact DNS name and a masked password')

    if desk.remote:
        a11y.press(connect, 'push button')
        a11y.node('Could not submit the Wi-Fi connection.', 'label')
        assert not requests() and a11y.node(password).get('text') == ''
        enter(password, secret)
        record('authentication credentials are cleared from the password field after a rejected remote accessibility submit')
    submit('Enterprise Lab', DEVICE+'1', deny=True)
    click('Join Enterprise Lab')
    assert all(a11y.node(field).get('text') == '' for field in (username, domain, password))
    enter(username, identity)
    enter(domain, server)
    enter(password, secret)
    submit('Enterprise Lab', DEVICE+'1')
    record('visible PEAP provides permission feedback and uses a volatile profile with system CA and exact server matching')

    radio.publish(**hidden_topology())
    a11y.node('No Wi-Fi networks found.', 'label')
    click('Next Adapter')
    a11y.node('Adapter · wlan1', 'label')
    click('Join Hidden Network…')
    enter('Network name (SSID)', 'Hidden Enterprise')
    click(security, 'radio button')
    enter(username, identity)
    enter(domain, server)
    enter(password, secret)
    click('WPA2 Personal', 'radio button')
    click(security, 'radio button')
    assert all(a11y.node(field).get('text') == '' for field in (username, domain, password))
    enter(username, identity)
    enter(domain, server)
    enter(password, secret)
    click('Remember Network', 'check box')
    submit('Hidden Enterprise', DEVICE+'2', hidden=True, remember=True)
    record('hidden PEAP clears credentials on security changes and uses the selected adapter and explicit persistent storage')

    for filename in ('atspi-events.jsonl', 'shell.log'):
        assert secret.encode() not in (desk.run/filename).read_bytes()
    assert secret not in json.dumps(radio.read_events())
    record('GUI submissions wait for compatible RSN readback and evidence contains no raw password')


def disconnect_topology():
    topology = saved_topology()
    topology['devices'][DEVICE+'1'].update(state=100, active=AP+'1', active_connection=WIFI_ACTIVE)
    topology['devices'][DEVICE+'2'].update(state=100, active=AP+'6', active_connection=SECOND_ACTIVE)
    topology['activation'] = dict(profile=SETTINGS+'2', state=2, device=DEVICE+'1', uuid=UUID_PREFIX+'0002')
    topology['other_activations'] = {
        SECOND_ACTIVE: dict(profile=SETTINGS+'6', state=2, device=DEVICE+'2', uuid=UUID_PREFIX+'0006'),
    }
    return topology


def exercise_disconnect(desk, a11y, radio, record, read_only, baseline):
    button = 'Disconnect Studio <Lab>'
    annex = 'Disconnect Annex'
    pending = 'Disconnecting from Wi-Fi…'
    finished = 'Selected Wi-Fi connection ended.'
    connected = 'Studio <Lab> · Protected · 42% · Connected'

    def point(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name):
        desk.send('mousemove', *point(name), 'click', 1)

    def writes():
        return [event for event in radio.read_events() if event['operation'] in ('deactivate', 'set', 'activate', 'join')]

    def request(tag, mode='apply', *, accessible=False):
        radio.publish(**disconnect_topology(), tag=tag, deactivate_mode=mode)
        if accessible:
            a11y.press(button, 'push button')
        else:
            click(button)
        event = wait(lambda: next((event for event in writes() if event['tag'] == tag), None), tag)
        assert event['operation'] == 'deactivate' and event['active'] == WIFI_ACTIVE and event['interactive']

    def restore():
        radio.publish(**disconnect_topology())
        a11y.node(connected, 'label')
        a11y.node(button, 'push button')

    click('Wi-Fi Networks…')
    a11y.node(connected, 'label')
    if read_only or baseline:
        assert not a11y.find(button) and not writes()
        record('the prior release or default remote route shows the active Wi-Fi without a disconnect action')
        return

    a11y.node(button, 'push button')
    assert not a11y.find(annex)
    capture(desk.session['display'], desk.session['xauthority'],
            desk.run/'wifi-disconnect.png', desk.session['host_window'])
    if desk.remote:
        a11y.press(button, 'push button')
        assert not writes() and not a11y.find(pending)
        record('remote AT-SPI cannot deactivate an active connection on the configured bus')

    request('denied', 'deny', accessible=not desk.remote)
    a11y.node('Permission denied for disconnecting Wi-Fi.', 'label')
    a11y.node(connected, 'label')
    record('permission denial keeps the selected link and its disconnect action available')

    request('malformed', 'malformed')
    a11y.node('Could not disconnect from Wi-Fi.', 'label')
    a11y.node(connected, 'label')
    record('a malformed method reply does not confirm a disconnection')

    request('accepted')
    a11y.node(pending, 'label')
    a11y.node(connected, 'label')
    assert not a11y.find(finished)
    half = disconnect_topology()
    half['devices'][DEVICE+'1'].update(state=30, active='/', active_connection='/')
    radio.publish(**half, tag='device-only')
    wait(lambda: sum(e['operation'] == 'active-read' and e['tag'] == 'device-only'
                     for e in radio.read_events()) >= 2, 'device released while active object remains')
    a11y.node(pending, 'label')
    assert not a11y.find(finished)
    half.pop('activation')
    radio.publish(**half, tag='gone')
    a11y.node(finished, 'label')
    a11y.node('Studio <Lab> · Protected · 89%', 'label')
    a11y.node('Saved profiles for Studio <Lab> (Protected)', 'push button')
    assert not a11y.find(button)
    click('Next Adapter')
    a11y.node('Annex · Protected · 78% · Connected', 'label')
    a11y.node(annex, 'push button')
    a11y.node('Wi-Fi Networks', 'heading')
    assert not a11y.find(finished)
    click('Next Adapter')
    a11y.node(finished, 'label')
    record('only verified deactivation ends the selected link while the profile and second adapter stay available')

    restore()
    request('handoff')
    a11y.node(pending, 'label')
    replacement = disconnect_topology()
    replacement['devices'][DEVICE+'1'].update(active=AP+'3', active_connection=NEW_ACTIVE)
    replacement['activation']['state'] = 4
    replacement['other_activations'][NEW_ACTIVE] = dict(profile=SETTINGS+'3', state=2, device=DEVICE+'1',
                                                        uuid=UUID_PREFIX+'0003')
    radio.publish(**replacement, tag='next-link')
    a11y.node(finished, 'label')
    a11y.node('Studio <Lab> · Open · 91% · Connected', 'label')
    a11y.node(button, 'push button')
    assert [event['active'] for event in writes()] == [WIFI_ACTIVE]*4
    record('a newly activated profile on the same adapter stays connected as the targeted object deactivates')
    radio.publish(**half)
    a11y.node('Studio <Lab> · Open · 91%', 'label')
    restore()

    before = writes()
    desk.send('mousemove', *point(button), 'mousedown', 1)
    wait(lambda: (node := a11y.find(button, 'push button')) and 'pressed' in node['states'], 'disconnect press held')
    reused = disconnect_topology()
    reused['activation']['uuid'] = UUID_PREFIX+'0abc'
    radio.publish(**reused, tag='stale-press')
    wait(lambda: (node := a11y.find(button, 'push button')) and 'pressed' not in node['states'],
         'a different active identity replaces the held button')
    desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'stale release drains')
    assert writes() == before
    record('a held press cannot deactivate a replacement active UUID using the same object path')

    radio.publish(**half)
    a11y.node('Studio <Lab> · Protected · 89%', 'label')
    restore()
    request('stuck')
    a11y.node(pending, 'label')
    wait(lambda: a11y.find('Wi-Fi disconnection timed out.', 'label'), 'disconnect timeout', 28)
    a11y.node(connected, 'label')
    record('acknowledgement without a change of active state times out with the connection still shown')

    request('old-service', 'hold')
    a11y.node(pending, 'label')
    radio.stop_service()
    a11y.node('Wi-Fi networks unavailable.', 'label')
    radio.serve('replacement', **disconnect_topology())
    a11y.node(button, 'push button')
    assert not writes() and not a11y.find(pending)
    record('a replacement NetworkManager owner repopulates the active link without replaying deactivation')


def forget_topology():
    topology = saved_topology()
    profiles = topology['profiles']
    profiles[SETTINGS+'5'] = dict(profiles[SETTINGS+'4'], uuid=UUID_PREFIX+'0005', ssid=list(b'Other SSID'))
    profiles[SETTINGS+'6'] = dict(profiles[SETTINGS+'4'], uuid=UUID_PREFIX+'0006', id='Temporary', flags=5)
    profiles[SETTINGS+'7'] = dict(profiles[SETTINGS+'4'], uuid=UUID_PREFIX+'0007', id='Ethernet', type='802-3-ethernet')
    profiles[SETTINGS+'8'] = dict(profiles[SETTINGS+'4'], uuid=UUID_PREFIX+'0008', id='Dirty saved profile', flags=1,
                                  filename='/fixture/dirty.nmconnection')
    return dict(topology, enabled=False, hardware=False, flags=0)


def exercise_forget(desk, a11y, radio, record, read_only, baseline):
    entry = 'Saved Wi-Fi Networks…'
    title = 'Saved Wi-Fi Networks'
    confirm = 'Forget Network'
    pending = 'Forgetting Wi-Fi profile…'
    successful = 'Wi-Fi profile removed.'
    changed = 'Saved Wi-Fi profile changed. Choose it again.'
    first = 'Other network ('+(UUID_PREFIX+'0004')[-8:]+')'
    second = 'Other network ('+(UUID_PREFIX+'0005')[-8:]+')'
    target = SETTINGS+'4'

    def click(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def deleted():
        return [e for e in radio.read_events() if e['operation'] == 'delete']

    def choose(name=first):
        click('Forget '+name)
        a11y.node('Keep Network', 'push button', focused=True)
        a11y.node(confirm, 'push button')

    def confirm_request(tag, mode='ack', *, accessible=False, expected=target):
        radio.publish(**forget_topology(), tag=tag, delete_mode=mode)
        if accessible:
            a11y.press(confirm, 'push button')
        else:
            click(confirm)
        event = wait(lambda: next((e for e in deleted() if e['tag'] == tag), None), tag)
        assert event['path'] == expected and event['interactive']

    a11y.node('Internet available', 'label')
    assert not a11y.find(TITLE, ROLE)
    assert not a11y.find('Wi-Fi Networks…')
    if baseline or read_only:
        assert not a11y.find(entry) and not any(e['operation'] == 'profiles' for e in radio.read_events())
        record('the prior release or default remote route does not enumerate stored Wi-Fi profiles')
        return

    click(entry)
    a11y.node(title, 'heading')
    a11y.node(first+' · Different', 'label')
    a11y.node(second+' · Other SSID', 'label')
    a11y.node('Forget Dirty saved profile', 'push button')
    assert not a11y.find('Forget Temporary') and not a11y.find('Forget Ethernet')
    assert not any(e['operation'] == 'inventory' for e in radio.read_events())
    record('with no available adapter at startup, the list shows out-of-range and dirty file-backed profiles')

    radio.publish(**forget_topology(), list_mode='deny')
    a11y.node('Saved Wi-Fi networks unavailable.', 'label')
    assert not a11y.find('No saved Wi-Fi networks.') and not a11y.find('Forget '+first)
    radio.publish(**(forget_topology() | {'flags': 1}))
    click('Back to Control Center')
    a11y.node(TITLE, ROLE)
    assert not a11y.find('Wi-Fi Networks…')
    click(entry)
    a11y.node('Forget '+first, 'push button')
    record('the settings list recovers with Wi-Fi off and a read error never appears as an empty list')

    if desk.remote:
        a11y.press('Forget '+first, 'push button')
        assert not a11y.find(confirm) and not deleted()
        record('remote AT-SPI cannot prepare a destructive confirmation')

    choose()
    a11y.node('Forget '+first+' (Different)?', 'label')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-forget.png', desk.session['host_window'])
    click('Keep Network')
    a11y.node('Forget '+first, 'push button')
    assert not deleted()
    record('the confirmation identifies the exact duplicate by profile and SSID, and Keep Network performs no write')

    choose()
    if desk.remote:
        a11y.press(confirm, 'push button')
        assert not deleted() and a11y.find(confirm)
        record('remote AT-SPI cannot commit a confirmation opened by physical input')
    confirm_request('denied', 'deny', accessible=not desk.remote)
    a11y.node('Permission denied for removing this Wi-Fi profile.', 'label')
    a11y.node('Forget '+first, 'push button')
    record('authorization denial retains the original profile and offers another attempt')

    choose()
    confirm_request('accepted')
    a11y.node(pending, 'label')
    wait(lambda: sum(e['operation'] == 'profiles' and e['tag'] == 'accepted'
                     for e in radio.read_events()) >= 3, 'successful Delete reply while profile is still listed')
    a11y.node(pending, 'label')
    assert not a11y.find(successful)
    updated = forget_topology()
    updated['profiles'].pop(target)
    radio.publish(**updated)
    a11y.node(successful, 'label')
    a11y.node('Other network · Other SSID', 'label')
    assert not a11y.find(first+' · Different') and len(deleted()) == 2
    record('only readback of the removed profile confirms success while the other saved configuration remains')

    radio.publish(**forget_topology())
    choose()
    replacement = forget_topology()
    replacement['profiles'][target]['uuid'] = UUID_PREFIX+'beef'
    radio.publish(**replacement)
    a11y.node(changed, 'label')
    assert 'enabled' not in a11y.node(confirm, 'push button')['states']
    click('Keep Network')
    assert len(deleted()) == 2
    record('reusing a profile path for a new UUID invalidates the open confirmation')

    radio.publish(**forget_topology())
    choose()
    confirm_request('stuck')
    wait(lambda: a11y.find('Could not confirm removal of the Wi-Fi profile.', 'label'), 'unconfirmed deletion', 20)
    a11y.node('Forget '+first, 'push button')
    record('a successful method reply without deletion readback times out with the profile still present')

    choose()
    confirm_request('old-owner', 'hold')
    a11y.node(pending, 'label')
    assert not any(e['operation'] in ('secrets', 'deactivate', 'scan', 'set') for e in radio.read_events())
    radio.stop_service()
    a11y.node('Saved Wi-Fi networks unavailable.', 'label')
    radio.serve('replacement', **forget_topology())
    a11y.node('Forget '+first, 'push button')
    assert not deleted() and not a11y.find(pending)
    record('NetworkManager replacement drops the pending request without replay or secret retrieval')


def hidden_topology():
    topology = wifi_topology()
    for number in (1, 2):
        topology['devices'][DEVICE+str(number)].update(state=30, active='/', points=[])
    topology['points'] = {}
    return topology


def exercise_hidden(desk, a11y, radio, record, read_only, baseline):
    entry = 'Join Hidden Network…'
    heading = 'Join Hidden Network'
    network = 'Network name (SSID)'
    password_field = 'Wi-Fi password'
    connect = 'Connect'
    back = 'Back to Wi-Fi networks'
    pending = 'Connecting to Wi-Fi…'
    successful = 'Wi-Fi connection active.'
    chosen = DEVICE+'2'

    def click(name):
        x, y, w, h = a11y.node(name)['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        desk.send('mousemove', round((x+w/2)*scale), round((y+h/2)*scale), 'click', 1)

    def enabled(name, status):
        return wait(lambda: (node := a11y.find(name)) and ('enabled' in node['states']) == status,
                    f'{name} enabled={status}')

    def joins():
        return [event for event in radio.read_events() if event['operation'] == 'join']

    def start():
        click(entry)
        a11y.node(heading, 'heading')
        a11y.node(network, focused=True)

    def type_field(field, text):
        if not a11y.find(field, focused=True):
            click(field)
        desk.send('type', '--clearmodifiers', '--', text)
        shown = '•'*len(text) if field == password_field else text
        wait(lambda: (node := a11y.find(field)) and node.get('text') == shown, f'{field} contains the expected text')

    def choose(security):
        click(security)
        wait(lambda: (node := a11y.find(security, 'radio button')) and 'checked' in node['states'],
             security+' selected')

    def activate(name, mode, rsn, *, password='', remember=False, check_mismatch=False, deny=False):
        offset = len(joins())
        radio.publish(**hidden_topology(), expected_password=password, tag=mode,
                      activate_mode='deny' if deny else 'apply')
        enabled(connect, True)
        click(connect)
        event = wait(lambda: next((item for item in joins()[offset:] if item['tag'] == mode), None), mode+' activation')
        raw = name.encode()
        assert (event['device'], event['ap'], event['ssid'], event['hidden']) == (chosen, '/', list(raw), True)
        assert event['mode'] == mode and event['proto'] == ([] if mode == 'open' else ['rsn'])
        assert event['interactive'] and event['password_present'] == bool(password) and event['password_matches']
        assert event['persist'] == ('disk' if remember else 'volatile') and event['autoconnect'] == remember
        if deny:
            a11y.node('Permission denied for this Wi-Fi connection.', 'label')
            return

        a11y.node(pending, 'label')
        assert not a11y.find(successful)
        connected = hidden_topology()
        connected['devices'][chosen].update(state=100, active=AP+'7', active_connection=WIFI_ACTIVE)
        connected['points'][AP+'7'] = dict(ssid=list(raw), strength=78, privacy=int(bool(rsn)), rsn=rsn)
        facts = dict(profile=SETTINGS+'42', state=2, uuid=event['uuid'], device=chosen)
        if check_mismatch:
            mismatch = hidden_topology()
            mismatch['devices'][chosen] = connected['devices'][chosen]
            mismatch['points'][AP+'7'] = dict(ssid=list(raw), strength=78, privacy=1, rsn=0x400)
            radio.publish(**mismatch, activation=facts, tag='wrong-security')
            wait(lambda: sum(e['operation'] == 'active-read' and e['tag'] == 'wrong-security'
                             for e in radio.read_events()) >= 2, 'active object exists with the wrong AP security')
            a11y.node(pending, 'label')
            assert not a11y.find(successful)
        radio.publish(**connected, activation=facts)
        a11y.node(successful, 'label')
        radio.publish(**hidden_topology())
        a11y.node('No Wi-Fi networks found.', 'label')
        wait(lambda: not a11y.find(successful), 'detaching the hidden AP clears the success status')

    click('Wi-Fi Networks…')
    a11y.node('No Wi-Fi networks found.', 'label')
    if baseline or read_only:
        assert not a11y.find(entry) and not joins()
        record('the previous release or default remote route exposes no manual hidden-network join action')
        return

    click('Next Adapter')
    a11y.node('Adapter · wlan1', 'label')
    start()
    enabled(connect, False)
    choose('Open')
    enabled(connect, False)
    type_field(network, 'n'*33)
    a11y.node('Use a network name between 1 and 32 UTF-8 bytes.', 'label')
    enabled(connect, False)
    ssid_path = a11y.node(network)['path']
    exact = '界'*10+'é'
    assert a11y.request('set_text', path=ssid_path, text=exact)
    enabled(connect, True)
    assert a11y.request('set_text', path=ssid_path, text=exact+'x')
    enabled(connect, False)
    click(back)
    start()
    assert a11y.node(network).get('text') == '' and not joins()
    record('the form rejects empty and oversized SSIDs, counts UTF-8 bytes, and clears the draft on Back')

    name = ' Hidden Lab '
    type_field(network, name)
    enabled(connect, False)
    choose('WPA2 Personal')
    type_field(password_field, 'fixturepass')
    click('Open')
    assert not a11y.find(password_field)
    choose('WPA2 Personal')
    assert a11y.node(password_field).get('text') == ''
    type_field(password_field, 'fixturepass')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-hidden.png', desk.session['host_window'])
    if desk.remote:
        a11y.press(connect, 'push button')
        a11y.node('Could not submit the Wi-Fi connection.', 'label')
        assert not joins()
        type_field(password_field, 'fixturepass')
        record('remote AT-SPI cannot submit manually entered Wi-Fi credentials')
    activate(name, 'wpa-psk', 0x500, password='fixturepass', check_mismatch=True)
    record('WPA2 retains exact raw SSID and selected adapter, clears credentials on security change, and waits for compatible AP security')

    start()
    type_field(network, 'Hidden SAE')
    choose('WPA3 Personal')
    type_field(password_field, 'mesh')
    click('Remember Network')
    wait(lambda: (node := a11y.find('Remember Network', 'check box')) and 'checked' in node['states'], 'remember selected')
    activate('Hidden SAE', 'sae', 0x400, password='mesh', remember=True)
    record('WPA3 submits SAE and persists the profile only after Remember Network is selected')

    start()
    type_field(network, 'Denied hidden')
    choose('Open')
    activate('Denied hidden', 'open', 0, deny=True)
    record('authorization denial returns to the original adapter with the hidden-join entry available')

    for label, mode, rsn in (('Open', 'open', 0), ('Enhanced Open', 'owe', 0x800)):
        start()
        type_field(network, 'Hidden '+label)
        choose(label)
        assert not a11y.find(password_field)
        activate('Hidden '+label, mode, rsn)
    record('Open and Enhanced Open use distinct security settings and no password')

    start()
    type_field(network, 'Changed adapter')
    choose('Open')
    replaced = hidden_topology()
    replaced['devices'][chosen]['udi'] = 'fixture:replacement'
    radio.publish(**replaced)
    a11y.node('Wi-Fi network changed. Choose it again.', 'label')
    enabled(connect, False)
    assert not a11y.find(network) and len(joins()) == 5
    record('a replacement adapter invalidates the open form before it can issue a write')


def reconnect_topology():
    topology = hidden_topology()
    ssid = list(b'Hidden Office')
    topology['profiles'] = {
        SETTINGS+'1': dict(id='Office Fixed', uuid=UUID_PREFIX+'0011', type='802-11-wireless',
                           ssid=ssid, security='wpa-psk', protocols=['rsn'], interface='wlan1',
                           hidden=True, bssid=list(bytes.fromhex('020000000010'))),
        SETTINGS+'2': dict(id='Office Roaming', uuid=UUID_PREFIX+'0012', type='802-11-wireless',
                           ssid=ssid, security='wpa-psk', hidden=True, bssid=[]),
        SETTINGS+'3': dict(id='Visible Lab', uuid=UUID_PREFIX+'0013', type='802-11-wireless',
                           ssid=list(b'Visible Lab'), security='', bssid=[]),
    }
    return topology


def exercise_reconnect(desk, a11y, radio, record, read_only, baseline):
    entry = 'Saved Wi-Fi Networks…'
    button = 'Connect to Office Fixed'
    connected = 'Connected to Office Fixed'
    pending = 'Connecting to Wi-Fi…'
    active = 'Wi-Fi connection active.'
    selected = DEVICE+'2'
    target = SETTINGS+'1'

    def point(name):
        x, y, w, h = a11y.node(name, 'push button')['rect']
        output = desk.state()['outputs'][0]
        assert w > 0 and h > 0 and 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
        scale = output['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(name):
        desk.send('mousemove', *point(name), 'click', 1)

    def enabled(name, status):
        return wait(lambda: (node := a11y.find(name, 'push button')) and ('enabled' in node['states']) == status,
                    f'{name} enabled={status}')

    def activations():
        return [item for item in radio.read_events() if item['operation'] in ('activate', 'join', 'secrets', 'delete')]

    def request(tag, mode='apply', *, accessible=False):
        radio.publish(**reconnect_topology(), tag=tag, activate_mode=mode)
        if accessible:
            a11y.press(button, 'push button')
        else:
            click(button)
        event = wait(lambda: next((e for e in activations() if e['tag'] == tag), None), tag)
        assert event['operation'] == 'activate' and event['interactive']
        assert (event['profile'], event['device'], event['ap']) == (target, selected, '/')

    a11y.node('Internet available', 'label')
    if read_only:
        assert not a11y.find(entry) and not activations()
        record('default remote mode does not expose saved-profile activation')
        return
    click(entry)
    a11y.node('Saved Wi-Fi Networks', 'heading')
    a11y.node('Office Fixed · Hidden Office', 'label')
    if baseline:
        assert not a11y.find(button) and not activations()
        record('the previous release lists the saved profile without a hidden-network activation action')
        return

    a11y.node('Adapter · wlan0', 'label')
    enabled(button, False)
    enabled('Connect to Office Roaming', True)
    assert not a11y.find('Connect to Visible Lab')
    click('Next Adapter')
    a11y.node('Adapter · wlan1', 'label')
    enabled(button, True)
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'wifi-reconnect.png', desk.session['host_window'])
    record('adapter selection respects the saved interface while unbound hidden profiles stay available')

    if desk.remote:
        a11y.press(button, 'push button')
        assert not activations() and not a11y.find(pending)
        record('remote AT-SPI cannot activate a stored hidden profile')

    request('denied','deny',accessible=not desk.remote)
    a11y.node('Permission denied for this Wi-Fi connection.', 'label')
    enabled(button, True)
    record('authorization denial keeps the original hidden configuration available')

    request('requested')
    a11y.node(pending, 'label')
    assert not a11y.find(connected)
    topology = reconnect_topology()
    topology['devices'][selected].update(state=100, active=AP+'7', active_connection=WIFI_ACTIVE)
    topology['points'][AP+'7'] = dict(ssid=list(b'Hidden Office'), strength=85, privacy=1,
                                      rsn=0x100, bssid='02:00:00:00:00:99')
    facts = dict(profile=target, state=2, uuid=topology['profiles'][target]['uuid'], device=selected)
    radio.publish(**topology, activation=facts, tag='wrong-bssid')
    wait(lambda: sum(e['operation'] == 'active-read' and e['tag'] == 'wrong-bssid'
                     for e in radio.read_events()) >= 2, 'the wrong BSSID appears on the selected device')
    a11y.node(pending, 'label')
    assert not a11y.find(active)
    topology['points'][AP+'7'].update(bssid='02:00:00:00:00:10', rsn=0, wpa=0x100)
    radio.publish(**topology, activation=facts, tag='wrong-protocol')
    wait(lambda: sum(e['operation'] == 'active-read' and e['tag'] == 'wrong-protocol'
                     for e in radio.read_events()) >= 2, 'the AP advertises legacy WPA instead of RSN')
    a11y.node(pending, 'label')
    assert not a11y.find(active)
    topology['points'][AP+'7'].update(rsn=0x100, wpa=0)
    radio.publish(**topology, activation=facts, tag='actual')
    a11y.node(active, 'label')
    enabled(connected, False)
    assert len(activations()) == 2
    record('existing-profile activation without a scan result confirms only the requested UUID, BSSID and RSN')

    click('Next Adapter')
    a11y.node('Adapter · wlan0', 'label')
    enabled(button, False)
    assert not a11y.find(active)
    click('Next Adapter')
    a11y.node(active, 'label')
    radio.publish(**reconnect_topology(), enabled=False)
    a11y.node('A managed Wi-Fi adapter is required to connect.', 'label')
    enabled(button, False)
    enabled('Forget Office Fixed', True)
    radio.publish(**reconnect_topology())
    a11y.node('Adapter · wlan1', 'label')
    enabled(button, True)
    assert not a11y.find(active)
    record('switching adapters scopes status and radio-off keeps saved profiles manageable but disables connection')

    before = activations()
    desk.send('mousemove', *point(button), 'mousedown', 1)
    wait(lambda: (node := a11y.find(button, 'push button')) and 'pressed' in node['states'], 'old activation press')
    replaced = reconnect_topology()
    replaced['profiles'][target]['uuid'] = UUID_PREFIX+'abcd'
    radio.publish(**replaced)
    wait(lambda: (node := a11y.find(button, 'push button')) and 'pressed' not in node['states'], 'replacement button')
    desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'old release drains')
    assert activations() == before
    record('the release from an old press cannot activate a profile at a reused object path')

    radio.publish(**reconnect_topology(), enabled=False)
    a11y.node('A managed Wi-Fi adapter is required to connect.', 'label')
    radio.publish(**reconnect_topology())
    enabled(button, True)
    request('owner-change', 'hold')
    a11y.node(pending, 'label')
    radio.stop_service()
    a11y.node('Saved Wi-Fi networks unavailable.', 'label')
    radio.serve('replacement', **reconnect_topology())
    enabled(button, True)
    assert not activations() and not a11y.find(pending)
    record('service replacement rereads saved profiles without replaying activation or querying credentials')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug','release'), default='release')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--baseline', action='store_true')
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument('--networks', action='store_true', help='exercise discovery and explicit scans')
    cases.add_argument('--saved', action='store_true', help='exercise activation of saved Wi-Fi profiles')
    cases.add_argument('--join', action='store_true', help='exercise first-time Wi-Fi connections')
    cases.add_argument('--disconnect', action='store_true', help='exercise deactivation of an active Wi-Fi link')
    cases.add_argument('--forget', action='store_true', help='exercise removing a selected saved Wi-Fi profile')
    cases.add_argument('--hidden', action='store_true', help='exercise manually joining a hidden Wi-Fi network')
    cases.add_argument('--reconnect', action='store_true', help='exercise reconnecting a saved hidden Wi-Fi profile')
    cases.add_argument('--enterprise', action='store_true', help='exercise visible and hidden PEAP joins')
    parser.add_argument('--chinese-menu', action='store_true', help='check localized menu with a long SSID')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
    if args.chinese_menu and (not args.networks or args.baseline or args.installed_bundle):
        parser.error('--chinese-menu requires --networks in the worktree')
    if args.read_only and (not args.remote_input or args.baseline):
        parser.error('--read-only requires --remote-input and the Wi-Fi implementation')
    options = dict(extra_args=('--profile', args.profile))
    bundle = None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, extra_args=(),
                       launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'), '--store',
                                 str(releases.store), 'launch', '--bundle', name, '--'])

    suite, topology_for = next(((name, topology) for selected, name, topology in (
        (args.enterprise, 'wifi-enterprise', enterprise_topology),
        (args.reconnect, 'wifi-reconnect', reconnect_topology),
        (args.hidden, 'wifi-hidden', hidden_topology),
        (args.forget, 'wifi-forget', forget_topology),
        (args.disconnect, 'wifi-disconnect', disconnect_topology), (args.join, 'wifi-join', join_topology),
        (args.saved, 'wifi-saved', saved_topology), (args.networks, 'wifi-networks', wifi_topology),
    ) if selected), ('wifi-radio', dict))
    base = ROOT/'.local/verification'/f'{suite}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    result = dict(passed=False, remote=args.remote_input, baseline=args.baseline, read_only=args.read_only,
                  networks=args.networks, saved=args.saved, join=args.join, disconnect=args.disconnect,
                  forget=args.forget, hidden=args.hidden, reconnect=args.reconnect, enterprise=args.enterprise, checks=[])
    sources = (Path(__file__), CLIENT, *(ROOT/p for p in ('shell/network_status.py', 'shell/ControlCenter.qml', 'shell/TopPanel.qml', 'shell/panel_network.py',
               'shell/PanelSymbol.qml', 'shell/NetworkSymbol.qml', 'shell/panel_translations.py', 'scripts/validation_panel.py',
               'shell/system_service_status.py', 'shell/system_bus.py', 'shell/wifi_networks.py',
               'shell/network_manager.py', 'shell/wifi_profiles.py', 'shell/wifi_join.py', 'scripts/run-session.py')))
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    if bundle:
        result['bundle_commit'] = bundle['commit']

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    references = tuple(map(Path, ('/tmp/.X11-unix/X1','/tmp/.X1-lock','/run/dbus/system_bus_socket','/dev/rfkill')))
    before = tuple(map(path_identity, references))
    try:
        with tempfile.TemporaryDirectory(prefix='wifi-radio-') as temporary:
            radio = RadioFixture(Path(temporary), base, base/'network-fixture.log')
            run = base/'session'
            try:
                radio.start_bus()
                initial = topology_for()
                if args.networks and not bundle and not args.baseline:
                    initial['primary_type'] = '802-11-wireless'
                if args.chinese_menu:
                    for key, name in enumerate(('设计工作室', '设计工作室', 'WWWW-WWWW-WWWW-WWWW-WWWW-WWWW-02',
                                                '', '访客网络'), 1):
                        initial['points'][AP+str(key)]['ssid'] = list(name.encode())
                radio.serve('original', **initial)
                address = radio.address
                if args.remote_input and not args.read_only and not args.baseline:
                    options['extra_args'] += ('--network-manager-socket', str(radio.socket))
                    address = f'unix:path={Path(temporary)/"no-default-bus"}'
                with helpers.launch(run, home, base/'profile', remote=args.remote_input, **options,
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': address,
                                               **({'LC_ALL': 'zh_CN.UTF-8'} if args.chinese_menu else {}),
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
                    result['compositor_build'] = session['compositor_build']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'Shell AT-SPI registration')
                            exercise(helpers.Desktop(run, session, control, remote), a11y, radio, record,
                                     check_switch=not bundle, chinese_menu=args.chinese_menu, baseline=args.baseline, read_only=args.read_only, networks=args.networks,
                                     saved=args.saved, join=args.join, disconnect=args.disconnect, forget=args.forget,
                                     hidden=args.hidden, reconnect=args.reconnect, enterprise=args.enterprise)
                        finally:
                            a11y.close()
                            if remote:
                                remote.close(control)
                assert proc.returncode == 0
            finally:
                radio.close()
        assert not radio.socket.exists() and tuple(map(path_identity, references)) == before
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['sealed_after_run'] = True
        record('private session and service exit with the reference display, system bus and rfkill device intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
