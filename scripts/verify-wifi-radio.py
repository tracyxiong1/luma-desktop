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
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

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


def exercise(desk, a11y, radio, record, *, read_only=False, baseline=False, networks=False, saved=False):
    run, send = desk.run, desk.send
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
    send('key', 'Right', 'Right')
    wait(lambda: panel().get('control_button', {}).get('focused'), 'Controls selected')
    send('key', 'Down')
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'Controls popup focus')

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
    capture(desk.session['display'], desk.session['xauthority'], run/'wifi-on.png', desk.session['host_window'])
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
    a11y.node('Wi-Fi hardware switch is off', 'label')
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
    a11y.node('Changing Wi-Fi…', 'label')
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
        AP+'5': sample(b'Control\x01\xff', 23),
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
    a11y.node('Control�� · Protected · 23%', 'label')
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
    wait(lambda: not helpers.read(desk.run/'shell-state.json').get('top_panel', {})
         .get('control_center', {}).get('visible'), 'Controls closes')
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
    a11y.node('Could not connect using the saved profile.', 'label')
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug','release'), default='release')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--baseline', action='store_true')
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument('--networks', action='store_true', help='exercise discovery and explicit scans')
    cases.add_argument('--saved', action='store_true', help='exercise activation of saved Wi-Fi profiles')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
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

    suite = 'wifi-saved' if args.saved else 'wifi-networks' if args.networks else 'wifi-radio'
    base = ROOT/'.local/verification'/f'{suite}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    result = dict(passed=False, remote=args.remote_input, baseline=args.baseline, read_only=args.read_only, networks=args.networks, saved=args.saved, checks=[])
    sources = (Path(__file__), CLIENT, *(ROOT/p for p in ('shell/network_status.py', 'shell/ControlCenter.qml',
               'shell/system_service_status.py', 'shell/system_bus.py', 'shell/wifi_networks.py',
               'shell/network_manager.py', 'shell/wifi_profiles.py', 'scripts/run-session.py')))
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
                topology = saved_topology() if args.saved else wifi_topology() if args.networks else {}
                radio.serve('original', **topology)
                address = radio.address
                if args.remote_input and not args.read_only and not args.baseline:
                    options['extra_args'] += ('--network-manager-socket', str(radio.socket))
                    address = f'unix:path={Path(temporary)/"no-default-bus"}'
                with helpers.launch(run, home, base/'profile', remote=args.remote_input, **options,
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': address,
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
                    result['compositor_build'] = session['compositor_build']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'Shell AT-SPI registration')
                            exercise(helpers.Desktop(run, session, control, remote), a11y, radio, record,
                                     baseline=args.baseline, read_only=args.read_only, networks=args.networks, saved=args.saved)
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
