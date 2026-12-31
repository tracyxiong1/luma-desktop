"""Optional, private Sway + WayVNC reference for the calibrated browser pair."""
import argparse
from contextlib import closing
import errno
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('LUMA_WAYVNC_ROOT', HERE.parent/'.local/wayvnc')).resolve()
# Debian Bookworm amd64. No package installation, scripts or host configuration changes.
PACKAGES = {
    'libaml0': ('0.2.2-1', '2cbdecd42931f4c9aed7f5c106135d2bc8ac85ade92c96b09a3072e1f82a9086'),
    'libgles2': ('1.6.0-1', '07b2f51b8aa3c8d6d928133cd46087bd8793d0d67c203f09fc289d45a2cf5f47'),
    'libneatvnc0': ('0.5.4+dfsg-1', '1983028e95d6b566baceba2f70fddf7d0b5f8aee97b75e1c9f5d75ca89a57cdb'),
    'libseat1': ('0.7.0-6', '646b162f58984f0d7d9021fb668361f6ca3cc9eaa670d1ae77352d563da686e8'),
    'libturbojpeg0': ('1:2.1.5-2', '466d8e2a6b501c43d9064e19972465e7703611a9c344f0244cb3bedbc2a328bc'),
    'libwlroots10': ('0.15.1-6', 'a11e37648d06e6b7013dae63b3a6a54187e05e59993a9ddebdf10f378aa257e8'),
    'libxcb-composite0': ('1.15-1', '2e28fe9bad7af562fd9dd46a03fb03218850848f373aa1219b66ba6245f56801'),
    'libxcb-res0': ('1.15-1', '9560d286aa2f2b53a407b8cf6d7a1433626be36a34c022526e72284d42db3b57'),
    'sway': ('1.7-6', '0ea541540d7d6ab1c520ce8f8ace7892d07454c99d62375392f47045d213e8d6'),
    'wayvnc': ('0.5.0-1', 'd2a72af251ac70cdc088d6e50693ebf25e194f2f0eba1c491fe725944250d3bf'),
}
BINARIES_SHA256 = 'cd6307068581eca6de91e9e0535d3267c51fa58f1a6e8c50beaff4d6166da5dd'


PROGRAMS = ('sway', 'swaymsg', 'wayvnc')
LOADER = '/lib64/ld-linux-x86-64.so.2'
LIB = 'usr/lib/x86_64-linux-gnu'
PREPARE = 'Run python3 -B scripts/peer_wayvnc.py to prepare the private WayVNC packages.'


def check_platform():
    if sys.platform != 'linux' or os.uname().machine != 'x86_64':
        raise RuntimeError('The pinned WayVNC packages require Debian 12 compatible Linux on amd64.')


def check_root(root):
    check_platform()
    if not root.is_dir():
        raise RuntimeError(f'Missing WayVNC package directory {root}. {PREPARE}')
    digest = hashlib.sha256()
    programs = [root/'usr/bin'/name for name in PROGRAMS]
    if not all(path.is_file() and os.access(path, os.X_OK) for path in programs):
        raise RuntimeError(f'Missing WayVNC executable. Choose a fresh LUMA_WAYVNC_ROOT. {PREPARE}')
    for path in [*programs, *sorted((root/LIB).glob('*.so.*'))]:
        digest.update(str(path.relative_to(root)).encode() + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    if digest.hexdigest() != BINARIES_SHA256:
        raise RuntimeError(f'Unexpected Sway or WayVNC files. Choose a fresh LUMA_WAYVNC_ROOT. {PREPARE}')


def check_runtime(root):
    # The private packages supplement the normal host desktop dependencies.
    # Ask glibc to resolve their libraries without executing any desktop code.
    requirements = {'/usr/bin/websockify': 'websockify', '/usr/bin/dbus-daemon': 'dbus-daemon',
                    '/usr/share/novnc/core/rfb.js': 'novnc', '/usr/share/X11/xkb/rules/evdev': 'xkb-data',
                    LOADER: 'libc6'}
    missing = [package for path, package in requirements.items()
               if not os.access(path, os.R_OK if path.startswith('/usr/share/') else os.X_OK)]
    if missing:
        raise RuntimeError('Missing WayVNC host packages: ' + ', '.join(missing))
    if any(c in str(root) for c in ':;'):
        raise RuntimeError('Use a LUMA_WAYVNC_ROOT without dynamic library path separators')
    for name in PROGRAMS:
        result = subprocess.run([LOADER, '--list', root/'usr/bin'/name],
                                env={'LD_LIBRARY_PATH': str(root/LIB)}, timeout=5,
                                capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f'Unresolved host dependency for {name}: {result.stderr.strip()}')


def prepare(root):
    check_platform()
    if root.exists():
        check_root(root)
        return
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        dest = Path(tmp)/'root'
        subprocess.run(['apt-get', '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=',
                        'download', *(f'{name}:amd64={v}' for name, (v, _) in PACKAGES.items())],
                       cwd=tmp, env=dict(os.environ, TMPDIR=tmp), check=True)
        archives = []
        for name, (_, expected) in PACKAGES.items():
            candidates = list(Path(tmp).glob(name + '_*_amd64.deb'))
            if len(candidates) != 1 or hashlib.sha256(candidates[0].read_bytes()).hexdigest() != expected:
                raise RuntimeError(f'Missing or unexpected package for {name}')
            archives.append(candidates[0])
        for archive in archives:
            subprocess.run(['dpkg-deb', '-x', archive, dest], check=True)
        check_root(dest)
        try:
            dest.rename(root)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            # Another preparer published first. Verify its complete installation.
            check_root(root)


def private_basic(source):
    # The stock bridge authenticates both the HTTP viewer and WebSocket.
    from websockify.auth_plugins import BasicHTTPAuth

    class PrivateBasic(BasicHTTPAuth):
        def authenticate(self, headers, target_host, target_port):
            # A 401 from another local bridge racing for the port is insufficient.
            if headers.get('X-Luma-Ready') == '1':
                Path(source).with_suffix('.ready').touch(mode=0o600)
            return super().authenticate(headers, target_host, target_port)

    return PrivateBasic('benchmark:' + Path(source).read_text(encoding='ascii'))


def check_output(outputs):
    output, = outputs
    mode, rect = output['current_mode'], output['rect']
    if (output['name'], output['active'], output['scale'], mode['width'], mode['height'],
        mode['refresh'], rect['width'], rect['height']) != ('HEADLESS-1', True, 2, 2240, 1408, 60000, 1120, 704):
        raise RuntimeError(f'Unexpected Sway output: {outputs}')


# Native leaves Sway's scroll defaults untouched. The explicit alternative
# scales the compositor axis value, never browser events or observed distances.
SCROLL_SETTINGS = {
    'native': '',
    '2/3': 'input type:pointer scroll_factor 0.6666666666666666',
}


def record_wheel(base, name, row, setting):
    # Preserve the unmodified header beacon even when the existing isolated
    # wheel assertion will reject the endpoint before result.json is written.
    path = base/f'{name}.first-wheel'
    row.update(sway_scroll_factor=setting, sway_scroll_setting=SCROLL_SETTINGS[setting] or None,
               first_wheel_observed=path.read_text().splitlines() if path.exists() else [])
    keys = ('sway_scroll_factor', 'sway_scroll_setting', 'first_wheel_observed', 'first_wheel_delivered',
            'scale', 'page_dpr', 'scroll_pane', 'wheel_unit', 'wheel_delta', 'inputs',
            'page_wheel', 'wheel_segments', 'span', 'offset', 'network')
    evidence = {k: row[k] for k in keys if k in row}
    (base/f'{name}.wheel-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')


def start_wayvnc(start, private, port, *, scroll_factor='native'):
    check_root(ROOT)
    check_runtime(ROOT)
    home = private/'sway'
    home.mkdir(mode=0o700)
    runtime = home/'run'
    runtime.mkdir(mode=0o700)
    if len(os.fsencode(runtime/'sway-ipc.4294967295.4294967295.sock')) >= 108:
        raise RuntimeError('Use a short TMPDIR for private Sway Unix sockets')
    bus = runtime/'bus'
    env = dict(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8', XDG_RUNTIME_DIR=str(runtime),
               XDG_CONFIG_HOME=str(home/'.config'), XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='sway',
               DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(bus),
               DBUS_SYSTEM_BUS_ADDRESS='unix:path=' + str(runtime/'no-system-bus'), NO_AT_BRIDGE='1')
    native = dict(env, LD_LIBRARY_PATH=str(ROOT/LIB))
    workers = []

    def launch(command, isolated):
        process = start(command, isolated=isolated)
        workers.append((Path(command[0]).name, process))
        return process

    def running():
        for name, process in workers:
            if process.poll() is not None:
                raise RuntimeError(f'Sway reference lost {name} (exit {process.returncode})')

    def wait(condition, name):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            running()
            if condition():
                return
            time.sleep(.05)
        raise RuntimeError(f'Private {name} did not start')

    launch(['/usr/bin/dbus-daemon', '--session', '--nofork', '--nopidfile',
            '--address=' + env['DBUS_SESSION_BUS_ADDRESS']], env)
    wait(bus.is_socket, 'session bus')
    config = home/'sway.conf'
    wheel = SCROLL_SETTINGS[scroll_factor]
    config.write_text('xwayland disable\nswaybg_command -\nswaynag_command -\n'
                      'default_border none\ndefault_floating_border none\n'
                      'output HEADLESS-1 mode --custom 2240x1408@60Hz scale 2\n'
                      'for_window [app_id=".*"] floating enable, move position 20 32\n'
                      + (wheel + '\n' if wheel else ''))
    bindir = ROOT/'usr/bin'
    sway = launch([bindir/'sway', '-c', config], dict(native, WLR_BACKENDS='headless',
                  WLR_RENDERER='pixman', WLR_LIBINPUT_NO_DEVICES='1', WLR_HEADLESS_OUTPUTS='1'))
    ipc = runtime/f'sway-ipc.{os.getuid()}.{sway.pid}.sock'
    wait(lambda: ipc.is_socket() and any(s.is_socket() for s in runtime.glob('wayland-*')), 'Sway')
    display, = [s.name for s in runtime.glob('wayland-*') if s.is_socket()]

    def query(kind):
        return json.loads(subprocess.check_output(
            [bindir/'swaymsg', '-s', ipc, '-r', '-t', kind], env=native, timeout=3))

    def ready(*, windows=False):
        running()
        check_output(query('get_outputs'))
        if windows:
            # Geometry only. Never persist titles, URLs, PIDs or the IPC dump.
            stack = [query('get_tree')]
            rectangles = []
            while stack:
                node = stack.pop()
                stack.extend(node.get('nodes', []))
                stack.extend(node.get('floating_nodes', []))
                if node.get('app_id'):
                    rectangles.append(node['rect'])
            if not rectangles:
                raise RuntimeError('Missing native Sway guest window')
            return rectangles

    ready()
    # WayVNC 0.5 requires X509Plain for RFB credentials. Keep raw RFB entirely
    # inside a private directory and authenticate HTTP and WS on the local bridge.
    vnc = runtime/'rfb'
    config = home/'wayvnc.conf'
    config.write_text('enable_auth=false\nxkb_layout=us\n')
    launch([bindir/'wayvnc', '-u', '-C', config, '-o', 'HEADLESS-1', vnc],
           dict(native, WAYLAND_DISPLAY=display))
    wait(vnc.is_socket, 'WayVNC')
    secret = home/'password'
    password = secrets.token_urlsafe(32)
    receipt = secret.with_suffix('.ready')

    def protected():
        try:
            with closing(HTTPConnection('127.0.0.1', port, timeout=2)) as check:
                check.request('GET', '/core/', headers={'X-Luma-Ready': '1'})
                if check.getresponse().status != 401 or not receipt.is_file():
                    raise RuntimeError('Expected the private authenticated websockify bridge')
        except ConnectionRefusedError:
            return False
        return True

    secret.touch(mode=0o600, exist_ok=False)
    try:
        secret.write_text(password, encoding='ascii')
        launch(['/usr/bin/websockify', '--web=/usr/share/novnc', '--web-auth',
                '--auth-plugin=peer_wayvnc.private_basic', '--auth-source', secret, '--unix-target', vnc,
                f'127.0.0.1:{port}'], dict(env, PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
                                         PYTHONPATH=str(HERE)))
        wait(protected, 'websockify')
        running()
    except BaseException:
        secret.unlink(missing_ok=True)
        raise
    finally:
        # Keep the credential in the private directory until the caller stops
        # the bridge. A fresh handler can still load it after navigation.
        receipt.unlink(missing_ok=True)
    versions = {name: version for name, (version, _) in PACKAGES.items()}
    versions.update(renderer='pixman', output='2240x1408@60Hz scale 2', wayvnc_max_fps='30 (default)')
    return password, versions, ready, dict(env, WAYLAND_DISPLAY=display)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='verify local files and dependencies without downloading')
    args = parser.parse_args(argv)
    if not args.check:
        prepare(ROOT)
    else:
        check_root(ROOT)
    check_runtime(ROOT)
    print(ROOT)


if __name__ == '__main__':
    main()
