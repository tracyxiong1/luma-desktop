#!/usr/bin/env python3
"""Verify SDR Wayland descriptions and rendered RGB through isolated desktop outputs."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import selectors
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from validation import DesktopTarget, path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ACCESS = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
APP = 'org.luma.SdrProbe'
RGB = [(17, 93, 201), (50, 182, 71), (218, 70, 43),
       (4, 4, 4), (128, 128, 128), (244, 233, 222)]


def build(base):
    protocol_root = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13'))/'protocols'
    protocols = {
        'color-management-v1': protocol_root/'staging/color-management/color-management-v1.xml',
        'xdg-shell': protocol_root/'stable/xdg-shell/xdg-shell.xml',
    }
    sysroot = ROOT/'.local/sysroot/usr'
    sources = [ROOT/'tests/clients/sdr-color.c']
    with (base/'scanner.log').open('w') as log:
        for name, xml in protocols.items():
            source = base/(name+'.c')
            sources.append(source)
            for mode, output in [('client-header', base/(name+'-client.h')), ('private-code', source)]:
                subprocess.run([sysroot/'bin/wayland-scanner', mode, xml, output], stderr=log, check=True)
    binary = base/'sdr-client'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                    '-I'+str(sysroot/'include'), '-I'+str(base), *sources,
                    '-L'+str(sysroot/'lib/x86_64-linux-gnu'), '-lwayland-client', '-o', binary], check=True)
    return binary, {name: sha256(xml.read_bytes()).hexdigest() for name, xml in protocols.items()}


def client_environment(session):
    return {key: value for key, value in dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display']).items() if key != 'WAYLAND_SOCKET'}


@contextmanager
def probe(desk, binary, version):
    with (desk.run/f'client-v{version}.log').open('w') as log:
        process = subprocess.Popen([binary, str(version)], env=client_environment(desk.session),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)

            def response(expected):
                assert selector.select(12), f'no response for {expected}; see client-v{version}.log'
                actual = process.stdout.readline().strip()
                assert actual == expected, (expected, actual, process.poll())

            def send(command):
                process.stdin.write(command+'\n')
                process.stdin.flush()
                response(command)

            try:
                response('ready')
                yield send
            finally:
                process.stdin.close()
                try:
                    status = process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4)
                    raise
                finally:
                    process.stdout.close()
            assert status == 0


def swatches(desk, name, *, remote=False):
    w = wait(lambda: desk.window(APP), 'real swatch window')
    output = desk.state()['outputs'][0]
    assert output['scale'] == 1 and w['width'] == 192 and w['height'] == 120
    x, y = w['x'], w['y']
    positions = [(32, 30), (96, 30), (160, 30), (32, 90), (96, 90), (160, 90)]
    session = desk.session

    def frame_matches():
        image = capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])
        return [image.getpixel((x+dx,y+dy)) for dx,dy in positions] == RGB

    wait(frame_matches, f'opaque SDR pixels for {name}')
    if remote:
        def remote_matches():
            image = REMOTE_STRIP(desk.remote, x, 192, 120, y=y)
            return [image.getpixel(point) for point in positions] == RGB
        wait(remote_matches, f'decoded RFB opaque SDR pixels for {name}')


def secondary(desk, connected):
    if desk.remote:
        desk.remote.sequence += 1
        code, _, result = desk.remote.http('/output/secondary', dict(
            lease=desk.remote.lease, sequence=desk.remote.sequence, connected=connected))
        assert code == 202, result
    else:
        result = desk.control.request('set_virtual_secondary_connected', connected=connected)
        assert result['status'] == 'accepted', result
    wait(lambda: desk.state()['virtual_secondary_connected'] is connected, 'committed secondary topology')


def exercise(desk, binary, record):
    def tagged(explicit):
        window = desk.window(APP)
        return window and window.get('explicit_srgb', False) is explicit

    with probe(desk, binary, 2) as send:
        outputs = desk.state()['outputs']
        assert len(outputs) == 2 and outputs[0]['scale'] == 1 and outputs[1]['scale'] == 1.5
        assert all(output['color_encoding'] == 'srgb' and output['refresh_millihz'] == 60000 for output in outputs)
        record('real version 2 client reads SDR capabilities, matching output and surface descriptions, and the declared virtual modes')
        swatches(desk, 'implicit-srgb', remote=bool(desk.remote))
        assert tagged(False)
        send('set')
        assert tagged(False)
        send('commit')
        wait(lambda: tagged(True), 'explicit description committed')
        swatches(desk, 'explicit-srgb', remote=bool(desk.remote))
        record('pending metadata waits for commit and both implicit and explicit sRGB preserve six opaque color values')
        send('clear')
        assert tagged(True)
        send('commit')
        wait(lambda: tagged(False), 'unset commits')
        send('set')
        send('commit')
        wait(lambda: tagged(True), 'set commits again')
        send('rebind')
        assert tagged(True)
        send('commit')
        wait(lambda: tagged(False), 'releasing the tag commits an unset')
        send('set')
        send('commit')
        wait(lambda: tagged(True), 'rebound tag works')
        record('unset and color object destruction take effect on commit and a replacement tag is accepted')
        secondary(desk, False)
        send('remove')
        secondary(desk, True)
        send('reconnect')
        swatches(desk, 'reconnected-srgb', remote=bool(desk.remote))
        record('a retired output description stays inert after reconnect, and the replacement exposes its own SDR capability')
    wait(lambda: not desk.window(APP), 'first probe retired')

    with probe(desk, binary, 1) as send:
        send('set')
        send('commit')
        wait(lambda: tagged(True), 'version 1 description committed')
        swatches(desk, 'version-1-srgb', remote=bool(desk.remote))
        record('the version 1 client receives the legacy sRGB identifiers and renders the same swatches')
    for scenario in ('duplicate', 'inert', 'hdr', 'information'):
        completed = subprocess.run([binary, '2', scenario], env=client_environment(desk.session),
                                   capture_output=True, text=True, timeout=10, check=True)
        assert completed.stdout == 'protocol-error-ok\n'
        record('the real Wayland client receives the defined error for '+scenario)

    settings = desk.open_app('System Settings', 'org.luma.Settings')
    actor = ACCESS(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=settings['pid']), 'real accessible settings window')
        labels = ['Primary display', 'Secondary display']
        for prefix in labels:
            wait(lambda: next((row for row in actor.snapshot() if row.get('name', '').startswith(prefix)
                               and row['name'].endswith('SDR sRGB · 60 Hz virtual mode')), None),
                 prefix+' shows nominal mode and encoding')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'sdr-display-settings.png',
                desk.session['host_window'])
        record('both real Settings output rows label sRGB and the virtual refresh rate')
    finally:
        actor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='sdr-color-', dir=ROOT/'.local/verification'))
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    sources = [Path(__file__).resolve(), *(ROOT/name for name in (
        'tests/clients/sdr-color.c', 'crates/luma-compositor/src/color_management.rs',
        'crates/luma-compositor/src/main.rs', 'crates/luma-compositor/src/control.rs',
        'crates/luma-compositor/src/winit.rs', 'crates/luma-compositor/src/winit/virtual_secondary.rs',
        'crates/luma-compositor/src/winit/render.rs', 'settings/Displays.qml', 'Cargo.lock'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256=target.sources(sources))
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, result['protocol_sha256'] = build(base)
        options = ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
        with target.launch(run, home, None, remote=args.remote_input, demo=False, extra_args=options,
                               extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                device = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, device), binary, record)
                finally:
                    if device is not None:
                        device.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == original
        record('the isolated desktop retires and reference display is untouched')
        target.check_seal(result)
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
