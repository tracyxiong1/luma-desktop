#!/usr/bin/env python3
"""Verify Control Center against NetworkManager and a private veth gateway."""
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
from validation import focus_control_center, path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_panel import activate_status

ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility
SERVICE = 'org.freedesktop.NetworkManager'
MANAGER = '/org/freedesktop/NetworkManager'
PROFILE_A = 'Luma Wired'
PROFILE_B = 'Luma <Lab> Wired'
PEER = """
set -eu
[ "$(readlink /proc/self/ns/net)" != "$1" ]
printf 'ready\n' > "$2/peer-ready"
while ! ip link show luma1 >/dev/null 2>&1; do sleep .05; done
ip link set lo up
ip addr add 192.0.2.1/24 dev luma1
ip link set luma1 up
exec python3 -c "$3" "$2"
"""
HTTP = """
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys

root = Path(sys.argv[1])

class Gateway(BaseHTTPRequestHandler):
    def do_GET(self):
        mode = (root/'connectivity-mode').read_text()
        if mode == 'drop':
            self.close_connection = True
            return
        body = b'Luma network OK' if mode == 'online' else b'Local test captive portal'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

with HTTPServer(('192.0.2.1', 18321), Gateway) as server:
    (root/'gateway-ready').touch()
    server.serve_forever()
"""
DAEMON = """
set -eu
[ "$(readlink /proc/self/ns/net)" != "$1" ]
dir=$2
peer=$3
shift 3
mount -t tmpfs -o mode=0755 tmpfs /run
# rfkill is shared across network namespaces. Give the fixture its own endpoint.
if [ -e /dev/rfkill ]; then
    mount --bind /dev/null /dev/rfkill
fi
for directory in /var/lib/NetworkManager /etc/NetworkManager; do
    test -d "$directory"
    isolated="$dir/fs$directory"
    mkdir -p "$isolated"
    mount --bind "$isolated" "$directory"
done
mount -t sysfs sysfs /sys
ip link set lo up
ip link add luma0 type veth peer name luma1
ip link set luma1 netns "$peer"
ip link set luma0 up
mkdir -p /run/udev/data
printf 'I:1\n' > "/run/udev/data/n$(cat /sys/class/net/lo/ifindex)"
printf 'I:1\nE:ID_NET_DRIVER=veth\n' > "/run/udev/data/n$(cat /sys/class/net/luma0/ifindex)"
printf '%s\n' "$(readlink /proc/self/ns/net)"
exec "$@" --no-daemon --config="$dir/nm.conf" --pid-file="$dir/nm.pid"
"""
CONFIG = """
[main]
plugins=keyfile
dns=none
rc-manager=unmanaged
auth-polkit=false
no-auto-default=*
hostname-mode=none
[connectivity]
enabled=true
uri=http://192.0.2.1:18321/check
response=Luma network OK
interval=3600
"""


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class NetworkFixture:
    def __init__(self, directory, binary, log):
        self.directory, self.binary, self.log = directory, binary, log
        self.socket = directory/'system-bus'
        self.address = f'unix:path={self.socket}'
        self.env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.address, LC_ALL='C')
        for name in tuple(self.env):
            if name.lower() in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'):
                self.env.pop(name)
        self.host_net = os.readlink('/proc/self/ns/net')
        self.bus = self.nm = self.peer = None
        (directory/'nm.conf').write_text(CONFIG)

    def start_bus(self):
        self.bus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'])
        wait(lambda: self.socket.exists() and self.bus.poll() is None, 'isolated NetworkManager test bus')

    def start_network(self):
        for name in ('peer-ready', 'gateway-ready'):
            (self.directory/name).unlink(missing_ok=True)
        self.set_mode('online')
        with self.log.open('ab') as log:
            self.peer = subprocess.Popen(['unshare', '-n', 'sh', '-c', PEER, 'gateway',
                                          self.host_net, self.directory, HTTP], stdout=log, stderr=subprocess.STDOUT)
            wait(lambda: (self.directory/'peer-ready').exists() and self.peer.poll() is None, 'isolated gateway namespace')
            self.nm = subprocess.Popen(['unshare', '-nmu', '--propagation', 'private', 'sh', '-c', DAEMON, 'manager',
                                       self.host_net, self.directory, str(self.peer.pid), self.binary], env=self.env,
                                       stdout=log, stderr=subprocess.STDOUT)
        wait(lambda: self.nm.poll() is None and self.property('Version'), 'real NetworkManager on the private bus', 10)
        wait(lambda: (self.directory/'gateway-ready').exists() and self.peer.poll() is None, 'private HTTP gateway')
        wait(lambda: self.property('Startup') is False, 'NetworkManager startup has settled')

    def property(self, name, path=MANAGER, interface=SERVICE):
        proc = subprocess.run(['busctl', f'--address={self.address}', '--timeout=1', '--json=short',
                               'get-property', SERVICE, path, interface, name],
                              capture_output=True, text=True, timeout=2)
        return None if proc.returncode else json.loads(proc.stdout)['data']

    def call(self, *arguments):
        return subprocess.run(['nmcli', '--wait', '15', *arguments], env=self.env, check=True,
                              capture_output=True, text=True, timeout=18).stdout.strip()

    def add_profile(self, name, *, default=True):
        route = ('ipv4.gateway', '192.0.2.1') if default else ('ipv4.never-default', 'yes')
        self.call('connection', 'add', 'type', 'ethernet', 'ifname', 'luma0', 'con-name', name,
                  'connection.autoconnect', 'no', 'ipv4.method', 'manual', 'ipv4.addresses', '192.0.2.2/24',
                  *route, 'ipv6.method', 'disabled')

    def assert_primary(self, name):
        path = self.property('PrimaryConnection')
        assert path and path != '/'
        assert self.property('Id', path, f'{SERVICE}.Connection.Active') == name
        assert self.property('State', path, f'{SERVICE}.Connection.Active') == 2

    def set_mode(self, mode):
        (self.directory/'connectivity-mode').write_text(mode)

    def set_checking(self, enabled):
        subprocess.run(['busctl', f'--address={self.address}', '--timeout=1', 'set-property',
                        SERVICE, MANAGER, SERVICE, 'ConnectivityCheckEnabled', 'b',
                        'true' if enabled else 'false'], check=True, timeout=2)

    def stop_network(self):
        for process in (self.nm, self.peer):
            if process:
                stop(process)

    def close(self):
        self.stop_network()
        if self.bus:
            stop(self.bus)


def exercise(desk, a11y, network, record):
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

    def show(status, profile=None):
        a11y.node(status, 'label')
        if desk.state()['outputs'][0]['width'] >= 800 and status != 'Network service unavailable':
            expected = 'ethernet' if profile else ''
            wait(lambda: panel().get('network', {}).get('kind') == expected and
                 panel()['network']['visible'] == bool(expected), 'menu bar link type '+expected)
        if profile:
            return a11y.node(f'Ethernet · {profile}', 'label')
        assert not any(node.get('name') in (f'Ethernet · {PROFILE_A}', f'Ethernet · {PROFILE_B}')
                       and 'showing' in node.get('states', []) for node in a11y.last)

    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'original Notes editing focus')
    open_controls()
    a11y.node('Network', 'heading')
    show('Network service unavailable')
    record('an absent NetworkManager name is exposed separately from disconnection')

    network.start_network()
    assert network.property('PrimaryConnection') == '/'
    show('Disconnected')
    record('starting the real daemon with no activated profile shows disconnected in the same popup')

    network.add_profile(PROFILE_A)
    network.call('connection', 'up', 'id', PROFILE_A)
    assert network.call('networking', 'connectivity', 'check') == 'full'
    network.assert_primary(PROFILE_A)
    show('Internet available', PROFILE_A)
    record('real NetworkManager reports its activated Ethernet profile and a successful private gateway check')

    close_controls()
    icon = panel()['network']
    assert icon['visible']
    capture(desk.session['display'], desk.session['xauthority'], run/'panel-link.png', desk.session['host_window'])
    activate_status(desk, panel, 'network', 'Ethernet connected')
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'link opens Controls')
    show('Internet available', PROFILE_A)
    def highlighted_owner(link):
        state = panel()
        if state['network']['visible'] != link:
            return None
        image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        scale = desk.state()['outputs'][0]['scale']

        def selected(button):
            # The clear strip above the symbol is inside the selected pill.
            x = round((button['x'] + button['width']/2)*scale)
            return image.getpixel((x, round(4*scale)))[0] - image.getpixel((x, 0))[0] > 45

        if selected(state['control_button']) == link or (link and not selected(state['network'])):
            return None
        return image

    wait(lambda: highlighted_owner(True), 'only the Ethernet shortcut is highlighted').save(run/'link-owner.png')
    record('the active Ethernet link opens Controls and retains the menu bar highlight')

    assert network.property('RadioFlags') == 0
    assert not a11y.find('Wi-Fi', 'check box')
    record('a real daemon with only private wired devices exposes no Wi-Fi switch')

    network.set_mode('portal')
    assert network.call('networking', 'connectivity', 'check') == 'portal'
    assert network.property('Connectivity') == 2
    show('Network sign-in required', PROFILE_A)
    record('an unexpected HTTP body reaches the UI as a captive portal result')

    network.set_mode('drop')
    assert network.call('networking', 'connectivity', 'check') == 'limited'
    show('Limited connection', PROFILE_A)
    record('a failed check with a retained default route appears as a limited connection')

    network.set_mode('online')
    assert network.call('networking', 'connectivity', 'check') == 'full'
    show('Internet available', PROFILE_A)
    record('a healthy gateway response clears the portal status')

    network.set_checking(False)
    assert network.property('ConnectivityCheckEnabled') is False
    show('Connected', PROFILE_A)
    network.set_checking(True)
    assert network.call('networking', 'connectivity', 'check') == 'full'
    show('Internet available', PROFILE_A)
    record('a connection without active connectivity checks makes no Internet reachability claim')

    network.add_profile(PROFILE_B)
    network.call('connection', 'up', 'id', PROFILE_B)
    assert network.call('networking', 'connectivity', 'check') == 'full'
    network.assert_primary(PROFILE_B)
    show('Internet available', PROFILE_B)
    assert not a11y.find(f'Ethernet · {PROFILE_A}')
    capture(desk.session['display'], desk.session['xauthority'], run/'network-connected.png', desk.session['host_window'])
    record('changing active profiles clears the old name and displays the literal profile name')

    network.add_profile('Luma local', default=False)
    network.call('connection', 'up', 'id', 'Luma local')
    assert network.property('PrimaryConnection') == '/'
    show('Local connection')
    record('an active link without a default route appears as a local connection')

    network.call('networking', 'off')
    assert network.property('NetworkingEnabled') is False
    show('Networking off')
    wait(lambda: highlighted_owner(False), 'Controls takes over when the link vanishes').save(run/'controls-owner.png')
    network.call('networking', 'on')
    show('Disconnected')
    record('disabling and re-enabling networking distinguishes disabled from disconnected')

    network.call('connection', 'up', 'id', PROFILE_A)
    show('Internet available', PROFILE_A)
    network.nm.send_signal(signal.SIGSTOP)
    try:
        show('Network service unavailable')
        wait(lambda: not panel()['network']['visible'], 'stalled service clears link')
        send('key', 'Escape')
        wait(lambda: not panel()['control_center']['visible'] and
             (panel()['native_focused'] or helpers.read(run/'qt-ime.json').get('focused')),
             'pointer-opened Controls releases popup focus')
        if panel()['native_focused']:
            send('key', 'Escape')
        wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'Notes regains editing focus')
        open_controls()
    finally:
        network.nm.send_signal(signal.SIGCONT)
    show('Internet available', PROFILE_A)
    record('a service timeout removes stale profile data and leaves the desktop responsive')

    network.stop_network()
    show('Network service unavailable')
    wait(lambda: not panel()['network']['visible'], 'menu bar drops lost service')
    network.start_network()
    show('Disconnected')
    network.call('connection', 'up', 'id', PROFILE_B)
    show('Internet available', PROFILE_B)
    record('a replacement daemon populates the open panel without restoring the old active connection')

    close_controls()
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 640 and desk.state()['outputs'][0]['scale'] == 1.5,
             'real fractional output')
        wait(lambda: not panel()['network']['visible'], 'compact panel hides the link')
    open_controls()
    x, y, width, height = show('Internet available', PROFILE_B)['rect']
    output = desk.state()['outputs'][0]
    scale = output['scale']
    frame = capture(desk.session['display'], desk.session['xauthority'], run/'network-reopened.png',
                    desk.session['host_window'])
    assert frame.size == (output['width'] * scale, output['height'] * scale)
    assert 0 <= x < x + width <= output['width'] and 0 <= y < y + height <= output['height'], (
        (x, y, width, height), output)
    close_controls()
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'Notes accepts typing after Controls')
    record('the network label remains visible after reopening and original editing focus returns')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--network-manager', type=Path, default=Path('/usr/sbin/NetworkManager'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    if not args.network_manager.is_file():
        parser.error('NetworkManager executable is required')
    if os.geteuid() != 0:
        os.execvp('unshare', ['unshare', '-Ur', sys.executable, __file__, *sys.argv[1:]])

    base = ROOT/'.local/verification'/f'network-status-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    paths = [Path(__file__), *[ROOT/'shell'/name for name in ('network_status.py', 'system_service_status.py',
             'bluetooth_status.py', 'panel_network.py', 'PanelSymbol.qml', 'NetworkSymbol.qml',
             'power_status.py', 'audio_output.py', 'ControlCenter.qml', 'TopPanel.qml', 'main.py',
             'PopupTrigger.qml', 'popup_authority.py')],
             *[ROOT/'scripts'/name for name in ('run-session.py', 'verify-session-profile.py',
                 'verify-shell-accessibility.py', 'validation_dock.py', 'validation_panel.py', 'validation_remote.py', 'capture.py')],
             ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), Path('/run/dbus/system_bus_socket')]
    original = [path_identity(path) for path in references]
    host_links = sorted((link['ifindex'], link['ifname']) for link in json.loads(subprocess.check_output(['ip', '-j', 'link'])))
    try:
        with tempfile.TemporaryDirectory(prefix='luma-network-') as temporary:
            network = NetworkFixture(Path(temporary), args.network_manager.resolve(), base/'network-manager.log')
            try:
                network.start_bus()
                run = base/'session'
                with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                                    extra_args=('--profile', args.profile),
                                    extra_env={'DBUS_SYSTEM_BUS_ADDRESS': network.address,
                                               'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
                    result['running_core_sha256'] = session['compositor_build']['sha256']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        a11y = Accessibility(session, run)
                        try:
                            wait(lambda: a11y.request('locate'), 'shell AT-SPI registration')
                            exercise(helpers.Desktop(run, session, control, remote), a11y, network, record)
                        finally:
                            a11y.close()
                            if remote:
                                remote.close(control)
                assert proc.returncode == 0
            finally:
                network.close()
        assert not network.socket.exists() and [path_identity(path) for path in references] == original
        assert sorted((link['ifindex'], link['ifname']) for link in json.loads(subprocess.check_output(['ip', '-j', 'link']))) == host_links
        record('all private processes exit and reference display, system bus and host interface identities are preserved')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
