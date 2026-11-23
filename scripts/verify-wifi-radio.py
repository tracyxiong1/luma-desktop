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

    def publish(self, *, enabled=True, hardware=True, flags=1, mode='apply', hold=False, tag=''):
        temporary = self.config.with_suffix('.tmp-test')
        temporary.write_text(json.dumps(dict(enabled=enabled, hardware=hardware, flags=flags,
                                             mode=mode, hold=hold, tag=tag)))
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


def exercise(desk, a11y, radio, record, *, read_only=False, baseline=False):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug','release'), default='release')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--baseline', action='store_true')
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

    base = ROOT/'.local/verification'/f'wifi-radio-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    result = dict(passed=False, remote=args.remote_input, baseline=args.baseline, read_only=args.read_only, checks=[])
    sources = (Path(__file__), CLIENT, *(ROOT/p for p in ('shell/network_status.py', 'shell/ControlCenter.qml',
               'shell/system_service_status.py', 'scripts/run-session.py')))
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
                radio.serve('original')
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
                                     baseline=args.baseline, read_only=args.read_only)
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
