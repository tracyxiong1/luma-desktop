#!/usr/bin/env python3
"""Drive the desktop and a real UPower daemon on private D-Bus and udev fixtures."""
import argparse
import ctypes as c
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
from validation import focus_control_center, path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_panel import activate_status

ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
SERVICE = 'org.freedesktop.UPower'
DISPLAY = '/org/freedesktop/UPower/devices/DisplayDevice'


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)


class PowerFixture:
    def __init__(self, bundle, temporary, log):
        self.bundle, self.log = bundle.resolve(), log
        self.socket = temporary/'system-bus'
        self.address = f'unix:path={self.socket}'
        self.history = temporary/'history'
        self.history.mkdir()
        self.libraries = self.bundle/'usr/lib/x86_64-linux-gnu'
        self.library = c.CDLL(str(self.libraries/'libumockdev.so.0'))
        self.gobject = c.CDLL('libgobject-2.0.so.0')
        self.glib = c.CDLL('libglib-2.0.so.0')
        text, pointer, array = c.c_char_p, c.c_void_p, c.POINTER(c.c_char_p)
        for suffix, result, arguments in (
            ('new', pointer, ()), ('get_root_dir', pointer, (pointer,)),
            ('add_devicev', pointer, (pointer, text, text, text, array, array)),
            ('set_attribute', None, (pointer, text, text, text)),
            ('uevent', None, (pointer, text, text)), ('remove_device', None, (pointer, text)),
        ):
            method = getattr(self.library, f'umockdev_testbed_{suffix}')
            method.restype, method.argtypes = result, arguments
        self.gobject.g_object_unref.argtypes = (pointer,)
        self.glib.g_free.argtypes = (pointer,)
        self.bed = self.library.umockdev_testbed_new()
        self.sys_root = Path(self.take_string(self.library.umockdev_testbed_get_root_dir(self.bed)).decode())
        self.bus = None
        self.daemon = None

    def take_string(self, pointer):
        assert pointer
        try:
            return c.string_at(pointer)
        finally:
            self.glib.g_free(pointer)

    def add(self, name, **attributes):
        fields = [field.encode() for pair in attributes.items() for field in map(str, pair)]
        return self.take_string(self.library.umockdev_testbed_add_devicev(
            self.bed, b'power_supply', name.encode(), None, (c.c_char_p*(len(fields)+1))(*fields, None),
            (c.c_char_p*3)(b'POWER_SUPPLY_NAME', name.encode(), None)))

    def change(self, device, **attributes):
        for key, value in attributes.items():
            self.library.umockdev_testbed_set_attribute(self.bed, device, key.encode(), str(value).encode())
        self.library.umockdev_testbed_uevent(self.bed, device, b'change')

    def remove(self, device):
        self.library.umockdev_testbed_uevent(self.bed, device, b'remove')
        self.library.umockdev_testbed_remove_device(self.bed, device)

    def start_bus(self):
        self.bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'],
                                    stdout=subprocess.DEVNULL)
        wait(lambda: self.socket.exists() and self.bus.poll() is None, 'private power test bus')

    def property(self, name, *, path=DISPLAY, interface=f'{SERVICE}.Device'):
        proc = subprocess.run(['busctl', f'--address={self.address}', '--timeout=1', '--json=short',
                               'get-property', SERVICE, path, interface, name],
                              text=True, capture_output=True, timeout=2)
        return None if proc.returncode else json.loads(proc.stdout)['data']

    def start_daemon(self):
        environment = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.address, UMOCKDEV_DIR=str(self.sys_root),
                           LD_PRELOAD=str(self.libraries/'libumockdev-preload.so.0'),
                           UPOWER_CONF_FILE_NAME=str(self.bundle/'etc/UPower/UPower.conf'),
                           UPOWER_HISTORY_DIR=str(self.history))
        with self.log.open('ab') as log:
            self.daemon = subprocess.Popen([self.bundle/'usr/libexec/upowerd', '--verbose'], env=environment,
                                           stdout=log, stderr=subprocess.STDOUT)
        wait(lambda: self.property('IsPresent') is not None, 'real UPower DisplayDevice', 8)

    def close(self):
        if self.daemon:
            stop(self.daemon)
        if self.bus:
            stop(self.bus)
        self.gobject.g_object_unref(self.bed)


def estimate_text(seconds):
    assert type(seconds) is int and seconds > 0
    if seconds < 60:
        return 'less than 1 min'
    hours, minutes = divmod(seconds // 60, 60)
    return f'{hours} h {minutes} min' if hours else f'{minutes} min'


def exercise(desk, a11y, power, record, radio=None, wifi=None):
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

    def focus_battery():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel()['desktop_focused'], 'menu bar focus')
        send('key', 'Right', 'key', 'Right')
        wait(lambda: panel()['battery']['focused'] and panel()['header_hint'].get('text') == 'Battery 50%',
             'Window leads to the battery and its keyboard hint')

    def check_parked_hint(key, label):
        activate_status(desk, panel, key, label)
        wait(lambda: panel().get('control_center', {}).get('native_focused'), key+' opens Controls')
        send('key', 'Escape')
        wait(lambda: not panel().get('control_center', {}).get('visible')
             and helpers.read(run/'qt-ime.json').get('focused'), key+' popup restores Notes')
        time.sleep(.8)  # Exceed the normal 600 ms tooltip delay.
        capture(desk.session['display'], desk.session['xauthority'], run/(key+'-after-dismissal.png'),
                desk.session['host_window'])
        assert not panel()['header_hint'], panel()['header_hint']
        icon = panel()[key]
        scale = desk.state()['outputs'][0]['scale']
        send('mousemove', 240, 160)
        wait(lambda: not panel()['header_hint'], 'no hint in the editor')
        send('mousemove', round((icon['x'] + icon['width']/2)*scale), round(14*scale))
        wait(lambda: panel()['header_hint'].get('text') == label, key+' hint after pointer re-entry')
        send('mousemove', 240, 160)
        wait(lambda: not panel()['header_hint'], key+' hint clears after exit')
        record(key+' hint stays dismissed until pointer re-entry')

    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes editing focus')
    open_controls()
    a11y.node('Power', 'heading')
    a11y.node('Battery status unavailable', 'label')
    assert not a11y.find('No battery or UPS detected')
    record('an absent system-bus service exposes a readable unavailable state')

    ac = power.add('AC', type='Mains', online=0)
    power.start_daemon()
    assert power.property('IsPresent') is False
    a11y.node('No battery or UPS detected', 'label')
    assert not panel()['battery']['visible']
    record('real UPower joins the open popup and reports no display device')

    battery = power.add('BAT0', type='Battery', scope='System', present=1, status='Discharging',
                        energy_now=21000000, energy_full=42000000, energy_full_design=44000000,
                        power_now=9000000, voltage_now=12000000, capacity=50)
    a11y.node('Battery 50% · Discharging', 'label')
    assert power.property('Percentage') == 50 and power.property('State') == 2
    close_controls()
    icon = wait(lambda: b if (b := panel()['battery'])['visible'] and b['percentage'] == 50 else None,
                'live battery stays visible outside Controls')
    strip = panel()
    neighbor = strip["network"] if strip["network"]["visible"] else strip["search_button"]
    gap = neighbor["x"] - icon["x"] - icon["width"]
    assert gap == 0, (gap, icon, neighbor)
    record("battery and adjacent status targets meet without a dead strip")
    check_parked_hint('battery', 'Battery 50%')
    if radio:
        search = strip['search_button']
        radio.serve('ethernet', flags=0)
        def connected(kind):
            state = panel()
            link = state['network']
            if link['visible'] and link['kind'] == kind and state['search_button'] == search:
                if state['battery']['x'] + icon['width'] == link['x'] and link['x'] + link['width'] == search['x']:
                    return state
        wired = wait(lambda: connected('ethernet'), 'battery, Ethernet and Search form a continuous strip')
        record('adding Ethernet moves the battery left without shifting Search')
        check_parked_hint('network', 'Ethernet connected')
        focus_battery()
        send('key', 'Tab')
        wait(lambda: panel()['network']['focused'] and panel()['header_hint'].get('text') == 'Ethernet connected',
             'Tab moves from battery to Ethernet')
        radio.stop_service()
        wait(lambda: panel()['selected_menu'] == 'search' and panel()['native_focused'], 'Search takes focus when Ethernet disappears')
        send('key', 'Escape')
        wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'Notes regains focus after link loss')
        record('keyboard focus follows the status strip when the selected network disappears')
        wait(lambda: not panel()['network']['visible'], 'Ethernet leaves the panel')
        radio.serve('wifi', primary_type='802-11-wireless', **wifi['wifi_topology']())
        for level in (42, 19, 82):
            model = radio.current()
            model['points'][wifi['AP']+'1']['strength'] = level
            radio.publish(**model)
            wifi['signal_frame'](desk, panel, level)
            joined = wait(lambda: connected('wifi'), 'Wi-Fi between battery and Search')
            assert joined['battery'] == wired['battery'], (wired['battery'], joined['battery'])
            assert joined['network']['x'] == wired['network']['x']
        record('Wi-Fi replaces Ethernet and changes signal without moving the battery or Search')
    scale = desk.state()['outputs'][0]['scale']
    def painted_power(charging):
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        icon = panel()["battery"]
        center = icon['x'] + icon['width']/2
        box = frame.crop(tuple(round(v*scale) for v in (center-11, 10, center+8, 18))).convert('RGB')
        colors = box.getcolors(box.width * box.height)
        colored = sum(n for n, (r, g, b) in colors
                      if (g > r+60 and g > b+35 if charging else r > g+60 and r > b+60))
        if colored >= 6*scale*scale:
            return frame

    focus_battery()
    if radio:
        send('key', 'Right')
        wait(lambda: panel()['network']['focused'] and '82%' in panel()['header_hint'].get('text', ''),
             'keyboard focus reveals the current wireless signal')
        send('key', 'Down')
        a11y.node('Wi-Fi Networks', 'heading')
        send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and panel()['network']['focused'], 'Escape returns to Wi-Fi')
        send('key', 'Shift_L+Tab')
        wait(lambda: panel()['battery']['focused'], 'Backtab returns to battery')
        record('Down opens the network list and Escape restores the Wi-Fi header')
    send('key', 'Return')
    a11y.node('Running on battery power', 'label')
    close_controls()
    record('Return opens battery details and Escape restores the original editor')
    activate_status(desk, panel, 'battery', 'Battery 50%')
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'battery opens Controls')
    a11y.node('Running on battery power', 'label')
    a11y.node('Back to Control Center', 'push button')
    record('menu bar opens the live battery details')
    record('a kernel-device fixture added through udev reaches the live aggregate and AT-SPI')

    power.change(ac, online=1)
    power.change(battery, status='Charging', energy_now=26880000, capacity=64)
    a11y.node('Battery 64% · Charging', 'label')
    a11y.node('Connected to external power', 'label')
    a11y.node('Estimated time to full charge · ' + estimate_text(power.property('TimeToFull')), 'label')
    assert power.property('Percentage') == 64 and power.property('State') == 1
    wait(lambda: painted_power(True), 'painted charging gauge').save(run/'power-charging.png')
    record('a live AC and battery update shows the daemon’s new percentage and charging state')

    power.change(ac, online=0)
    power.change(battery, status='Discharging', energy_now=7560000, capacity=18)
    a11y.node('Battery 18% · Low · Discharging', 'label')
    assert power.property('WarningLevel') == 3
    wait(lambda: panel()['battery']['percentage'] == 18, 'low battery in menu bar')
    wait(lambda: painted_power(False), 'painted low gauge').save(run/'power-low.png')
    record('a real UPower low-battery warning is presented in text')

    power.daemon.send_signal(signal.SIGSTOP)
    try:
        a11y.node('Battery status unavailable', 'label')
        assert not a11y.find('Battery 18% · Low · Discharging')
        wait(lambda: not panel()['battery']['visible'], 'stalled service clears battery icon')
        # Pointer-opened Controls restores Notes directly, without a panel focus stop.
        send('key', 'Escape')
        wait(lambda: not panel().get('control_center', {}).get('visible')
             and helpers.read(run/'qt-ime.json').get('focused'), 'battery popup restores Notes')
        open_controls()
    finally:
        power.daemon.send_signal(signal.SIGCONT)
    a11y.node('Battery 18% · Low · Discharging', 'label')
    record('a stalled service clears stale values and resumes without blocking desktop focus or input')

    stop(power.daemon)
    a11y.node('Battery status unavailable', 'label')
    power.change(battery, energy_now=17220000, capacity=41)
    power.start_daemon()
    a11y.node('Battery 41% · Discharging', 'label')
    assert power.property('Percentage') == 41
    record('a replacement service refreshes the same open popup with the new aggregate')

    power.remove(battery)
    a11y.node('No battery or UPS detected', 'label')
    assert power.property('IsPresent') is False
    wait(lambda: not panel()['battery']['visible'], 'removed battery leaves the menu bar')
    if radio:
        assert panel()['network'] == joined['network'] and panel()['search_button'] == search
        record('removing the battery keeps Wi-Fi and Search stationary')
    close_controls()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
    open_controls()
    a11y.node('No battery or UPS detected', 'label')
    close_controls()
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes accepts typing after Controls')
    record('unplugging the battery removes its reading and reopening preserves application input')


def exercise_settings(desk, a11y, power, record):
    app = 'org.luma.Settings'
    if desk.remote is not None:
        reply = desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['configuration_id'] == reply['configuration_id'],
             'narrow fractional output for System Settings')
    window = desk.open_app('System Settings', app)
    wait(lambda: a11y.request('retarget', pid=window['pid']), 'Settings AT-SPI registration')

    def ui():
        return helpers.read(desk.run/'display-settings.json').get('ui', {})

    def open_battery():
        wait(lambda: ui().get("native_focused"), "Settings window focus before search")
        desk.send('key', 'ctrl+f')
        wait(lambda: ui().get('finder', {}).get('field', {}).get('focused'), 'Settings Finder focus')
        desk.send('type', '--clearmodifiers', '--', 'charging')
        wait(lambda: ui()['finder']['names'] == ['Battery'], 'the Battery category is searchable')
        desk.send('key', 'Return')
        wait(lambda: ui().get('section') == 'battery' and ui()['battery']['watching'], 'visible Battery page')
        a11y.node('Battery', 'heading')

    def status(summary, *, source='', estimate=''):
        def match():
            current = ui().get('battery', {})
            if (current.get('summary'), current.get('source'), current.get('estimate')) == (summary, source, estimate):
                return current
            return None
        view = wait(match, 'rendered Battery summary ' + summary)
        for label in (summary, source, estimate):
            if label:
                a11y.node(label, 'label')
        return view

    def supply_is_on_battery():
        return power.property('OnBattery', path='/org/freedesktop/UPower', interface=SERVICE)

    open_battery()
    status('Battery status unavailable')
    record('Settings Finder opens an accessible Battery page even when UPower is unavailable')

    ac = power.add('AC', type='Mains', online=0)
    power.start_daemon()
    status('No battery or UPS detected')
    record('a running UPower without a display device reports no battery and no estimate')

    battery = power.add('BAT0', type='Battery', scope='System', present=1, status='Discharging',
                        energy_now=21000000, energy_full=42000000, energy_full_design=44000000,
                        power_now=9000000, voltage_now=12000000, capacity=50)
    remaining = wait(lambda: seconds if (seconds := power.property('TimeToEmpty')) and seconds > 0 else None,
                     'UPower discharge estimate for the private battery')
    assert supply_is_on_battery() is True
    view = status('Battery 50% · Discharging', source='Running on battery power',
                  estimate='Estimated time remaining · ' + estimate_text(remaining))
    assert view['supply']['estimate_seconds'] == remaining
    record('the new device reports battery power, exact percentage and a daemon-provided runtime estimate')

    power.change(ac, online=1)
    power.change(battery, status='Charging', energy_now=26880000, capacity=64)
    required = wait(lambda: seconds if (seconds := power.property('TimeToFull')) and seconds > 0 else None,
                    'UPower charge estimate for the private battery')
    assert supply_is_on_battery() is False
    view = status('Battery 64% · Charging', source='Connected to external power',
                  estimate='Estimated time to full charge · ' + estimate_text(required))
    assert view['supply']['estimate_seconds'] == required
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'settings-battery.png',
            desk.session['host_window'])
    record('charging swaps the AC status and time-to-full estimate in the original Settings window')

    power.change(battery, status='Full', energy_now=42000000, capacity=100)
    status('Battery 100% · Fully charged', source='Connected to external power')
    record('a full battery omits obsolete charging and discharging estimates')

    power.daemon.send_signal(signal.SIGSTOP)
    try:
        status('Battery status unavailable')
        desk.control_click('display-settings.json', app, 'appearance')
        wait(lambda: ui().get('section') == 'appearance' and not ui()['battery']['watching']
             and ui()['battery']['supply']['status'] == 'loading', 'leaving the page stops its subscription')
        open_battery()
    finally:
        power.daemon.send_signal(signal.SIGCONT)
    status('Battery 100% · Fully charged', source='Connected to external power')
    record('timeouts clear stale values and the page can be left and reopened while the service is paused')

    stop(power.daemon)
    status('Battery status unavailable')
    power.remove(battery)
    power.start_daemon()
    status('No battery or UPS detected')
    assert desk.window(app)['id'] == window['id']
    record('service replacement and device removal refresh the original Settings page')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upower-root', type=Path, required=True)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--settings', action='store_true', help='exercise System Settings Battery instead of Controls')
    parser.add_argument('--with-network', action='store_true', help='add Ethernet and Wi-Fi while the battery is visible')
    args = parser.parse_args()
    if args.settings and args.with_network:
        parser.error('--with-network exercises the menu bar only')
    preload = str(args.upower_root.resolve()/'usr/lib/x86_64-linux-gnu/libumockdev-preload.so.0')
    if not Path(preload).is_file():
        parser.error("extract the umockdev package alongside libumockdev0 in --upower-root")
    if os.environ.get('LUMA_POWER_TEST_PRELOAD') != preload:
        # libumockdev's uevent sender resolves its own devices through libudev.
        # Preload in the sender as well as in the daemon, as in upstream tests.
        environment = dict(os.environ, LD_PRELOAD=preload, LUMA_POWER_TEST_PRELOAD=preload)
        os.execve(sys.executable, [sys.executable, __file__, *sys.argv[1:]], environment)
    os.environ.pop('LD_PRELOAD', None)
    os.environ.pop('LUMA_POWER_TEST_PRELOAD')
    feature = 'settings-battery' if args.settings else 'power-status'
    base = ROOT/'.local/verification'/f'{feature}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path(__file__), *[ROOT/'shell'/name for name in ('power_status.py', 'audio_output.py', 'ControlCenter.qml',
             'TopPanel.qml', 'BatterySymbol.qml', 'main.py', 'PopupTrigger.qml', 'popup_authority.py', 'network_status.py',
             'system_service_status.py', 'bluetooth_status.py', 'system_bus.py', 'power_profiles.py')],
             *[ROOT/'scripts'/name for name in ('run-session.py', 'verify-session-profile.py',
                 'verify-shell-accessibility.py', 'validation_dock.py', 'validation_panel.py', 'validation_remote.py', 'capture.py')],
             ROOT/'tests/clients/atspi_probe.py', ROOT/'ui/Luma/PowerStatusLabel.qml', ROOT/'ui/Luma/qmldir',
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    if args.settings:
        paths.extend(ROOT/'settings'/name for name in ('main.py', 'Displays.qml', 'SettingsFinder.qml', 'Battery.qml'))
    if args.with_network:
        paths.extend([ROOT/'scripts/verify-wifi-radio.py', ROOT/'tests/clients/network_manager_radio.py',
                      ROOT/'shell/panel_network.py'])
    result = dict(passed=False, with_network=args.with_network, remote=args.remote_input, settings=args.settings, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), Path('/run/dbus/system_bus_socket')]
    original = [path_identity(path) for path in references]
    try:
        with tempfile.TemporaryDirectory(prefix='luma-power-') as temporary:
            power = PowerFixture(args.upower_root, Path(temporary), base/'upower.log')
            radio = wifi = None
            try:
                power.start_bus()
                extra = ()
                if args.with_network:
                    wifi = runpy.run_path(str(ROOT/'scripts/verify-wifi-radio.py'))
                    radio = wifi['RadioFixture'](Path(temporary), base, base/'radio.log')
                    radio.start_bus()
                    extra = ('--network-manager-socket', str(radio.socket))
                run = base/'session'
                with helpers.launch(run, home, base/'profile', remote=args.remote_input, extra_args=extra,
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': power.address,
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
                    result['running_core_sha256'] = session['compositor_build']['sha256']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'shell AT-SPI registration')
                            desktop = helpers.Desktop(run, session, control, remote)
                            if args.settings:
                                exercise_settings(desktop, a11y, power, record)
                            else:
                                exercise(desktop, a11y, power, record, radio, wifi)
                        finally:
                            a11y.close()
                            if remote:
                                remote.close(control)
                assert proc.returncode == 0
            finally:
                if radio:
                    radio.close()
                power.close()
        assert not power.sys_root.exists() and not power.socket.exists()
        assert [path_identity(path) for path in references] == original
        record('private desktop, test bus and udev testbed exit while the reference display and bus remain')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
