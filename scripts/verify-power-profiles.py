#!/usr/bin/env python3
"""Exercise power-profile changes through the real desktop and an isolated daemon."""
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
CLIENT = ROOT/'tests/clients/power_profiles_fixture.py'
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
POLKIT = 'org.freedesktop.PolicyKit1'
LEGACY = 'net.hadess.PowerProfiles'
LEGACY_PATH = '/net/hadess/PowerProfiles'
MODERN = 'org.freedesktop.UPower.PowerProfiles'


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)


class ProfileFixture:
    def __init__(self, directory, daemon, preload, log):
        self.directory, self.daemon_path, self.preload, self.log = directory, daemon, preload, log
        self.socket = directory/'profiles.sock'
        self.address = f'unix:path={self.socket}'
        self.acpi = directory/'sys/firmware/acpi'
        self.acpi.mkdir(parents=True)
        self.sysfs_mode = self.acpi/'platform_profile'
        self.choices = self.acpi/'platform_profile_choices'
        self.policy = directory/'policy'
        self.policy.write_text('allow')
        self.processes = []
        self.daemon = None

    def start_bus(self):
        bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'])
        self.processes.append(bus)
        wait(lambda: self.socket.exists() and bus.poll() is None, 'private system bus')

    def helper(self, service):
        with self.log.open('ab') as log:
            process = subprocess.Popen([sys.executable, CLIENT, self.address, self.directory, service],
                                       stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        wait(lambda: (self.directory/f'{service}.ready').exists() and process.poll() is None,
             f'private fixture {service}')
        return process

    def start_daemon(self, platform=True):
        if platform:
            self.choices.write_text('low-power balanced performance\n')
            self.sysfs_mode.write_text('balanced\n')
        else:
            self.choices.unlink(missing_ok=True)
            self.sysfs_mode.unlink(missing_ok=True)
        environment = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.address,
                           UMOCKDEV_DIR=str(self.directory), LD_PRELOAD=str(self.preload))
        with self.log.open('ab') as log:
            self.daemon = subprocess.Popen([self.daemon_path, '--verbose'], env=environment,
                                           stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(self.daemon)
        wait(lambda: self.daemon.poll() is None and self.mode(), 'actual power-profiles-daemon on private bus')

    def command(self, *args):
        return subprocess.run(['busctl', f'--address={self.address}', '--timeout=2', '--json=short', *args],
                              capture_output=True, text=True, timeout=4)

    def mode(self):
        proc = self.command('get-property', LEGACY, LEGACY_PATH, LEGACY, 'ActiveProfile')
        return None if proc.returncode else json.loads(proc.stdout)['data']

    def set_mode(self, mode):
        result = self.command('set-property', LEGACY, LEGACY_PATH, LEGACY, 'ActiveProfile', 's', mode)
        assert result.returncode == 0, result.stderr

    def auth(self):
        path = self.directory/'authorization.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_mode(self, mode, acpi):
        assert self.mode() == mode
        assert self.sysfs_mode.read_text().strip() == acpi

    def close(self):
        for process in reversed(self.processes):
            stop(process)


def controls(desk, a11y):
    run, send = desk.run, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def open_panel():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'menu bar focus')
        send('key', 'Right', 'Right')
        wait(lambda: panel().get('control_button', {}).get('focused'), 'keyboard selects Controls')
        send('key', 'Down')
        wait(lambda: panel().get('control_center', {}).get('native_focused'), 'real Controls popup focus')

    def close_panel():
        send('key', 'Escape')
        wait(lambda: panel().get('native_focused') and not panel().get('control_center', {}).get('visible'),
             'focus returns to menu bar')
        send('key', 'Escape')
        wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes focus restored')

    def checked(label):
        return wait(lambda: (node := a11y.find(label, 'radio button')) and 'checked' in node['states'] and node,
                    f'confirmed mode {label}')

    def point(label):
        x, y, w, h = a11y.node(label, 'radio button')['rect']
        scale = desk.state()['outputs'][0]['scale']
        return round((x+w/2)*scale), round((y+h/2)*scale)

    def click(label):
        send('mousemove', *point(label), 'click', 1)

    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes editing focus')
    return open_panel, close_panel, checked, point, click


def exercise(desk, a11y, fixture, record, configured):
    open_panel, close_panel, checked, point, click = controls(desk, a11y)
    send, run = desk.send, desk.run
    open_panel()
    if not configured:
        if desk.remote:
            a11y.node('Power mode · Balanced', 'label')
            assert all(not a11y.find(label, 'radio button') for label in ('Power Saver', 'Balanced', 'Performance'))
            assert not fixture.auth() and fixture.mode() == 'balanced'
            record('authenticated RFB without a configured profile bus shows system mode read-only')
        else:
            checked('Balanced')
            click('Power Saver')
            checked('Power Saver')
            fixture.assert_mode('power-saver', 'low-power')
            fixture.set_mode('balanced')
            record('ordinary native entry uses the system service and physical input can change its mode')
        close_panel()
        return

    a11y.node('Power modes unavailable', 'label')
    fixture.start_daemon()
    checked('Balanced')
    a11y.node('Performance', 'radio button')
    fixture.assert_mode('balanced', 'balanced')
    record('a live daemon supplies the three supported profiles and the checked radio button')

    if desk.remote:
        a11y.press('Power Saver', 'radio button')
        assert not fixture.auth()
        click('Power Saver')
    else:
        a11y.press('Power Saver', 'radio button')
    checked('Power Saver')
    fixture.assert_mode('power-saver', 'low-power')
    assert fixture.auth() == [{'action': f'{LEGACY}.switch-profile', 'policy': 'allow'}]
    record('authorized real interaction writes the daemon and virtual ACPI state, and remote AT is rejected')

    # With no sound controls configured, the mode buttons are the first tab stops.
    close_panel()
    open_panel()
    checked('Power Saver')
    send('key', 'Tab')
    a11y.node('Power Saver', 'radio button', focused=True)
    send('key', 'Tab', 'Tab')
    a11y.node('Performance', 'radio button', focused=True)
    send('key', 'space')
    checked('Performance')
    fixture.assert_mode('performance', 'performance')
    capture(desk.session['display'], desk.session['xauthority'], run/'power-modes-acpi.png',
            desk.session['host_window'])
    record('real keyboard navigation changes the power profile and reads it back')

    send('mousemove', *point('Power Saver'), 'mousedown', 1)
    wait(lambda: 'pressed' in a11y.node('Power Saver', 'radio button')['states'], 'held profile input')
    fixture.set_mode('balanced')
    checked('Balanced')
    before = len(fixture.auth())
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'original button released')
    assert len(fixture.auth()) == before
    fixture.assert_mode('balanced', 'balanced')
    record('external power change invalidates the held gesture before release')

    fixture.policy.write_text('deny')
    click('Power Saver')
    a11y.node('Permission denied for power mode changes.', 'label')
    checked('Balanced')
    fixture.assert_mode('balanced', 'balanced')
    assert fixture.auth()[-1]['policy'] == 'deny'
    record('daemon authorization denial leaves both active mode and kernel fixture intact')

    fixture.policy.write_text('hold')
    click('Power Saver')
    wait(lambda: fixture.auth()[-1]['policy'] == 'hold', 'an actual authorization request is held')
    a11y.node('Changing power mode…', 'label')
    a11y.node('Could not confirm the power mode change.', 'label')
    (fixture.directory/'release').touch()
    checked('Balanced')
    fixture.assert_mode('balanced', 'balanced')
    assert sum(row['policy'] == 'hold' for row in fixture.auth()) == 1
    record('a stalled authorization clears the progress state without replaying its write')

    fixture.policy.write_text('allow')
    click('Power Saver')
    checked('Power Saver')
    fixture.assert_mode('power-saver', 'low-power')
    record('a fresh physical selection succeeds after a timed-out request')

    stop(fixture.daemon)
    a11y.node('Power modes unavailable', 'label')
    fixture.start_daemon(platform=False)
    checked('Balanced')
    assert not a11y.find('Performance', 'radio button')
    record('a replacement daemon without a platform driver offers only its supported modes')

    modern = fixture.helper(MODERN)
    checked('Balanced')
    a11y.node('Performance', 'radio button')
    click('Performance')
    checked('Performance')
    assert (fixture.directory/'modern-mode').read_text() == 'performance'
    assert fixture.mode() == 'balanced'
    a11y.node('Performance is limited', 'label')
    record('the contemporary interface is preferred over legacy and surfaces degraded performance')

    close_panel()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
    open_panel()
    node = checked('Performance')
    x, y, w, h = node['rect']
    output = desk.state()['outputs'][0]
    frame = capture(desk.session['display'], desk.session['xauthority'], run/'power-modes.png',
                    desk.session['host_window'])
    assert frame.size == (output['physical_width'], output['physical_height'])
    assert 0 <= x < x+w <= output['width'] and 0 <= y < y+h <= output['height']
    close_panel()
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes accepts typing after Controls')
    stop(modern)
    record('the profile selection stays visible on reopen and original editing focus returns')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-daemon', type=Path, required=True)
    parser.add_argument('--umockdev-preload', type=Path, required=True)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    if not args.profile_daemon.is_file() or not args.umockdev_preload.is_file():
        parser.error('a power-profiles-daemon and libumockdev preload are required')
    base = ROOT/'.local/verification'/f'power-profiles-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path(__file__), CLIENT, ROOT/'dependencies/portal/source.json',
             *[ROOT/'shell'/name for name in ('power_profiles.py', 'system_bus.py', 'system_service_status.py',
                 'power_status.py', 'bluetooth_status.py', 'network_status.py', 'audio_output.py',
                 'ControlCenter.qml', 'TopPanel.qml', 'main.py', 'PopupTrigger.qml', 'popup_authority.py')],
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
        with tempfile.TemporaryDirectory(prefix='luma-profiles-') as temporary:
            fixture = ProfileFixture(Path(temporary), args.profile_daemon.resolve(),
                                     args.umockdev_preload.resolve(), base/'profile-daemon.log')
            try:
                fixture.start_bus()
                fixture.helper(POLKIT)
                for configured in (False, True):
                    if not configured:
                        fixture.start_daemon()
                    run = base/('session' if configured else 'read-only')
                    arguments = ('--power-profiles-socket', str(fixture.socket)) if configured else ()
                    env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
                    if not configured:
                        env['DBUS_SYSTEM_BUS_ADDRESS'] = fixture.address
                    with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                                        extra_args=arguments, extra_env=env) as (process, session):
                        result['running_core_sha256'] = session['compositor_build']['sha256']
                        with ControlClient(session['runtime']) as control:
                            remote = RemoteInput(session, run, control) if args.remote_input else None
                            a11y = Accessibility(session, run)
                            try:
                                wait(lambda: a11y.request('locate'), 'shell AT-SPI registration')
                                exercise(helpers.Desktop(run, session, control, remote), a11y, fixture, record, configured)
                            finally:
                                a11y.close()
                                if remote:
                                    remote.close(control)
                    assert process.returncode == 0
                    if not configured:
                        stop(fixture.daemon)
                        (fixture.directory/'authorization.jsonl').unlink(missing_ok=True)
            finally:
                (base/'authorization.json').write_text(json.dumps(fixture.auth(), indent=2)+'\n')
                fixture.close()
        assert not fixture.socket.exists() and [path_identity(path) for path in references] == original
        record('private services exit and the reference desktop and system bus remain intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
