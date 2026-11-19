#!/usr/bin/env python3
"""Exercise Control Center over a private D-Bus BlueZ ObjectManager fixture."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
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


def adapter(powered):
    return {ADAPTER: {'Powered': ['b', powered]}}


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

    def publish(self, owner, objects, *, tag='', hold=False, invalid=False):
        path = self.directory/f'{owner}.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(objects=objects, hold=hold, tag=tag, invalid=invalid)))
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

    def ready(self, owner):
        return (self.directory/f'{owner}.ready').exists()

    def release(self, owner):
        (self.directory/f'{owner}.release').touch()

    def close(self):
        for process in reversed(self.processes):
            stop(process)


def exercise(desk, a11y, fixture, record):
    run, send = desk.run, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def open_controls():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'menu bar focus')
        send('key', 'Right', 'Right')
        wait(lambda: panel().get('control_button', {}).get('focused'), 'keyboard selects Controls')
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
    record('an unowned BlueZ name is distinguishable from an absent adapter')

    first = fixture.serve('first', {'/org/bluez': {'org.bluez.AgentManager1': {}}})
    a11y.node('No Bluetooth adapter', 'label')
    record('a connected ObjectManager with only global interfaces reports no adapter')

    fixture.publish('first', {A: adapter(False), B: adapter(False)})
    a11y.node('Bluetooth off', 'label')
    record('two unpowered controllers expose the Bluetooth off state')

    fixture.publish('first', {A: adapter(True), B: adapter(False),
                             A+'/dev_01': device(A, False, alias='Paired but disconnected'),
                             B+'/dev_02': device(B, True, alias='Off controller device')})
    a11y.node('Bluetooth on · No connected devices', 'label')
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
    fixture.serve('third', {A: adapter(True), A+'/dev_01': device(A, True)})
    open_controls()
    x, y, width, height = a11y.node('Unnamed device', 'label')['rect']
    output = desk.state()['outputs'][0]
    frame = capture(desk.session['display'], desk.session['xauthority'], run/'bluetooth-reopened.png',
                    desk.session['host_window'])
    assert frame.size == (output['physical_width'], output['physical_height'])
    assert 0 <= x < x+width <= output['width'] and 0 <= y < y+height <= output['height']
    close_controls()
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes accepts typing after Controls')
    record('reopening shows current unnamed-device state inside the output and restores Notes input')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'bluetooth-status-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path(__file__), CLIENT, ROOT/'dependencies/portal/source.json',
             *[ROOT/'shell'/name for name in ('bluetooth_status.py', 'network_status.py', 'system_service_status.py',
                 'power_status.py', 'audio_output.py', 'system_bus.py', 'power_profiles.py',
                 'ControlCenter.qml', 'TopPanel.qml', 'main.py',
                 'PopupTrigger.qml', 'popup_authority.py')],
             *[ROOT/'scripts'/name for name in ('run-session.py', 'verify-session-profile.py',
                 'verify-shell-accessibility.py', 'validation_dock.py', 'validation_remote.py', 'capture.py',
                 'portal_runtime.py')],
             ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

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
                with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': fixture.address,
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
                    result['running_core_sha256'] = session['compositor_build']['sha256']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'shell AT-SPI registration')
                            exercise(helpers.Desktop(run, session, control, remote), a11y, fixture, record)
                        finally:
                            a11y.close()
                            if remote:
                                remote.close(control)
                assert proc.returncode == 0
            finally:
                fixture.close()
        assert not fixture.socket.exists() and [path_identity(path) for path in references] == original
        record('private services and session exit and the reference display and system bus remain intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
