#!/usr/bin/env python3
"""Verify SDR Wayland descriptions and rendered RGB through isolated desktop outputs."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import selectors
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from compositor_sources import presentation_sources
from validation import DesktopTarget, path_identity, verification_root, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ACCESS = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
APP = 'org.luma.SdrProbe'
RGB = [(17, 93, 201), (50, 182, 71), (218, 70, 43),
       (4, 4, 4), (128, 128, 128), (244, 233, 222)]
POINTS = [(32, 30), (96, 30), (160, 30), (32, 90), (96, 90), (160, 90)]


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
    session = desk.session

    def frame_matches():
        image = capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])
        return [image.getpixel((x+dx,y+dy)) for dx,dy in POINTS] == RGB

    wait(frame_matches, f'opaque SDR pixels for {name}')
    if remote:
        def remote_matches():
            image = REMOTE_STRIP(desk.remote, x, 192, 120, y=y)
            return [image.getpixel(point) for point in POINTS] == RGB
        wait(remote_matches, f'decoded RFB opaque SDR pixels for {name}')


def damage_events(lines, size):
    events = []
    for line in lines.splitlines():
        if 'refreshing resized SHM texture' in line:
            fields = {k: int(v) for k, v in re.findall(r'\b(width|height|regions|buffer_id)=(\d+)', line)}
            if (fields.get('width'), fields.get('height')) == size:
                events.append(fields)
    return events


def exercise_damage(desk, binary, cases, *, alpha=False):
    session = desk.session
    blue, green, red = RGB[:3]
    with probe(desk, binary, 2) as send, (desk.run/'compositor.log').open() as log:
        # The first A must already be in the GLES texture cache before either burst.
        swatches(desk, 'initial', remote=bool(desk.remote))
        original = desk.window(APP)['id']
        log.seek(0, os.SEEK_END)
        surfaces = [('alpha', (160, 48))] if alpha else [('direct', (192, 120)), ('synchronized', (160, 96))]
        for surface, size in surfaces:
            commands = [('partial', red, green), ('full', blue, blue), ('stripe', red, blue)]
            if alpha:
                commands = [('start', red, blue), ('swap', green, red), ('hold', RGB[4], red),
                            ('return', red, red), ('stripe', green, red)]
            elif surface == 'synchronized':
                commands.insert(0, ('subsurface', blue, blue))
            for command, left, rest in commands:
                name = surface+'-'+command
                send(name if alpha else command)

                def rendered():
                    window = desk.window(APP)
                    if not window:
                        return None
                    assert window['id'] == original
                    image = capture(session['display'], session['xauthority'], None, session['host_window'])
                    pixels = [image.getpixel((window['x']+x, window['y']+y)) for x, y in POINTS]
                    # Only the new stripe selects the frame. Never retry stale pixels elsewhere.
                    if pixels[0] == left:
                        image.save(desk.run/(name+'.png'))
                        return pixels

                pixels = wait(rendered, 'presented left swatch for '+name)
                remote_pixels = None
                if desk.remote:
                    window = desk.window(APP)

                    def decoded():
                        frame = REMOTE_STRIP(desk.remote, window['x'], 192, 120, y=window['y'])
                        values = [frame.getpixel(point) for point in POINTS]
                        if values[0] == left:
                            return values

                    remote_pixels = wait(decoded, 'decoded RFB left swatch for '+name)
                lines = log.read()
                events = damage_events(lines, size)
                errors = [line[line.index('GL_INVALID_VALUE'):] for line in lines.splitlines()
                          if 'GL_INVALID_VALUE' in line]
                expected = [left, rest, rest]*2
                if alpha:
                    # The transparent row reveals its own original swatch through the child.
                    black = (0, 0, 0)
                    expected[2], expected[5] = (RGB[2], black) if command in ('swap', 'hold') else (black, RGB[5])
                resized = command in ('partial', 'full')
                passed = (pixels == expected and (not desk.remote or remote_pixels == expected)
                          and not errors and len(events) == int(resized))
                cases.append(dict(name=name, size=size, pixels=pixels, remote_pixels=remote_pixels, expected=expected,
                                  refreshes=events, errors=errors, passed=passed))
                print(name, passed, flush=True)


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
    shm = parser.add_mutually_exclusive_group()
    shm.add_argument('--shm-damage', action='store_true',
                     help='test rapid SHM resizes with a synchronized child and inspect native pixels')
    shm.add_argument('--shm-alpha', action='store_true',
                     help='switch both ways between ARGB and XRGB on same-size synchronized children')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    case_key = 'alpha_cases' if args.shm_alpha else 'damage_cases'
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='sdr-color-', dir=verification_root(ROOT)))
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    sources = [Path(__file__).resolve(), *(ROOT/name for name in (
        'tests/clients/sdr-color.c', 'crates/luma-compositor/src/color_management.rs',
        'crates/luma-compositor/src/main.rs', 'crates/luma-compositor/src/control.rs',
        *presentation_sources(target.root), 'settings/Displays.qml', 'Cargo.lock'))]
    if args.shm_damage or args.shm_alpha:
        sources.extend([ROOT/'scripts/verify-menu-bar-material.py', ROOT/'scripts/verify-session-profile.py'])
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256=target.sources(sources))
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, result['protocol_sha256'] = build(base)
        options = ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
        env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
        if args.profile:
            options += ['--profile', args.profile]
        if args.shm_damage or args.shm_alpha:
            env['LUMA_COMPOSITOR_LOG'] = 'info,luma_compositor::backend::scene_renderer=debug'
            result[case_key] = []
        with target.launch(run, home, None, remote=args.remote_input, demo=False, extra_args=options,
                           extra_env=env) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                device = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS['Desktop'](run, session, control, device)
                    if args.shm_damage or args.shm_alpha:
                        exercise_damage(desk, binary, result[case_key], alpha=args.shm_alpha)
                    else:
                        exercise(desk, binary, record)
                finally:
                    if device is not None:
                        device.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == original
        record('the isolated desktop retires and reference display is untouched')
        target.check_seal(result)
        result['sources_unchanged'] = target.sources(sources) == result['source_sha256']
        assert result['sources_unchanged']
        if args.shm_damage:
            cases = result['damage_cases']
            assert len(cases) == 7 and all(case['passed'] for case in cases), 'see damage_cases'
            record('direct and synchronized SHM retain intermediate pixels and refresh only after resizing')
        if args.shm_alpha:
            cases = result['alpha_cases']
            assert len(cases) == 5 and all(case['passed'] for case in cases), 'see alpha_cases'
            record('same-size XRGB and ARGB transitions preserve opaque and transparent SHM pixels')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
