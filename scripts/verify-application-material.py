#!/usr/bin/env python3
"""Verify the standard wl_surface blur region with a real xdg-shell client."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from PIL import Image, ImageDraw

from capture import capture
from session_profile import SessionProfile
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
menu = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))
helpers = menu['helpers']
SETTINGS, LEFT, RIGHT = (menu[name] for name in ('SETTINGS', 'LEFT', 'RIGHT'))
APP = 'org.luma.BackgroundEffectProbe'


def build(directory):
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    package = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13'))
    protocols = {
        'xdg-shell': package/'protocols/stable/xdg-shell/xdg-shell.xml',
        'background-effect': package/'protocols/staging/ext-background-effect/ext-background-effect-v1.xml',
    }
    for name, source in protocols.items():
        subprocess.run([scanner, 'client-header', source, directory/(name+'-client.h')], check=True)
        subprocess.run([scanner, 'private-code', source, directory/(name+'.c')], check=True)
    binary = directory/'background-effect'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(ROOT/'.local/sysroot/usr/include'), '-I'+str(directory),
                    ROOT/'tests/clients/background_effect.c',
                    *(directory/(name+'.c') for name in protocols),
                    '-l:libwayland-client.so.0', '-o', binary], check=True)
    return binary, protocols['background-effect']


@contextmanager
def launch_client(binary, run, session, name):
    environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'])
    transcript, errors = run/(name+'.log'), run/(name+'-stderr.log')
    with transcript.open('wb') as output, errors.open('wb') as error:
        process = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=output, stderr=error,
                                   env=environment, text=True)
        try:
            yield process, transcript, errors
        finally:
            if process.poll() is None:
                process.stdin.write('quit\n')
                process.stdin.flush()
            process.wait(timeout=10)
            process.stdin.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='application-material-', dir=directory))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'live'
    home.mkdir(mode=0o700)
    # Existing profiles without appearance preferences start with blur off.
    SessionProfile(profile).close()
    binary, protocol = build(base)
    target = profile/'config/wallpaper.png'
    preferences = profile/'config/luma/appearance.json'
    inputs = ['crates/luma-compositor/src/background_effect.rs', 'crates/luma-compositor/src/main.rs',
              'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/state.rs',
              'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/render.rs',
              'crates/luma-compositor/src/render/backdrop.rs',
              'crates/luma-compositor/src/render/backdrop_blur.frag',
              'scripts/appearance.py', 'scripts/appearance_preferences.py', 'settings/Displays.qml',
              'shell/main.py', 'tests/clients/background_effect.c', 'scripts/verify-application-material.py']
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  protocol_sha256=hashlib.sha256(protocol.read_bytes()).hexdigest(),
                  source_sha256={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in inputs})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def exercise(desk, remote):
        session = desk.session

        def output():
            return desk.state()['outputs'][0]

        def shot(name):
            return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

        def rect():
            window = wait(lambda: desk.window(APP), 'real fixture has its own surface')
            scale = output()['scale']
            return tuple(round(window[key]*scale) for key in ('x', 'y', 'width', 'height'))

        def wallpaper(left=LEFT, right=RIGHT):
            x, _, width, _ = rect()
            info = output()
            image = Image.new('RGB', (info['physical_width'], info['physical_height']), left)
            ImageDraw.Draw(image).rectangle((x+width//2, 0, image.width-1, image.height-1), fill=right)
            temporary = target.with_suffix('.next')
            image.save(temporary, format='PNG')
            temporary.chmod(0o600)
            temporary.replace(target)
            wait(lambda: shot('wallpaper').getpixel((2, image.height//2)) == left, 'live wallpaper')

        def row(image, height):
            x, y, w, _ = rect()
            return [image.getpixel((x+w//2+offset, y+round(height*output()['scale'])))
                    for offset in (-60, -3, 3, 60)]

        def samples(name, check):
            def read():
                image = shot(name)
                return [row(image, height) for height in (42, 72, 152)]
            try:
                return wait(lambda: value if check(value := read()) else None, name)
            except AssertionError as error:
                raise AssertionError(f'{error}, actual {read()}') from error

        def raw(points):
            return points[0] == points[1] and points[2] == points[3] and abs(points[0][0]-points[3][0]) > 120

        def gradient(points, reverse=False):
            a, left, right, b = [pixel[0] for pixel in points]
            return (a > left > right > b) if reverse else (a < left < right < b)

        def configure(control):
            desk.open_app('System Settings', SETTINGS)
            desk.control_click('display-settings.json', SETTINGS, 'appearance')
            def ready():
                ui = helpers.read(run/'display-settings.json').get('ui', {})
                return (ui.get('section') == 'appearance' and ui.get('native_focused')
                        and ui['application_blur_control']['x'] >= ui['viewport']['x'])
            wait(ready, 'real Appearance control coordinates')
            desk.appearance_click(SETTINGS, control)
            desk.control_click('display-settings.json', SETTINGS, 'close')
            wait(lambda: not desk.window(SETTINGS), 'Settings closes')

        with launch_client(binary, run, session, 'client') as (client, transcript, _):
            def caps():
                return [int(line.split()[1]) for line in transcript.read_text().splitlines() if line.startswith('capability ')]

            def issue(command):
                expected = f'done {command}'
                count = transcript.read_text().splitlines().count(expected)
                client.stdin.write(command+'\n')
                client.stdin.flush()
                wait(lambda: transcript.read_text().splitlines().count(expected) > count, 'protocol '+command)

            wait(lambda: caps() == [0], 'new client receives no capability while the preference is off')
            wallpaper()
            issue('stage')
            issue('commit')
            samples('initial-opaque-policy', lambda p: all(map(raw, p)))
            rejected = desk.control.request('set_application_material', enabled=True)
            assert rejected['status'] == 'rejected'
            record('the real client sees an initially disabled capability and cannot enable the policy')

            configure('application_blur_control')
            wait(lambda: caps()[-1] == 1, 'existing client receives blur capability')
            sample = samples('masked-effect', lambda p: gradient(p[0]) and raw(p[1]) and raw(p[2]))
            x, y, width, _ = rect()
            image = shot('clipped-effect')
            outside = (x+width+8, y+42)
            # Compare with the same active window after clearing the region.
            # Opening Settings earlier changes focus and therefore shadow density.
            filtered_outside = image.getpixel(outside)
            record('the committed region clips to the real surface and respects subtraction and untouched rows',
                   rows=sample)

            issue('clear')
            wallpaper(RIGHT, LEFT)
            samples('pending-clear', lambda p: gradient(p[0], True) and raw(p[1]))
            issue('commit')
            samples('committed-clear', lambda p: all(map(raw, p)))
            wallpaper()
            assert shot('outside-disabled').getpixel(outside) == filtered_outside
            wallpaper(RIGHT, LEFT)
            issue('stage')
            wallpaper()
            samples('pending-add', lambda p: all(map(raw, p)))
            issue('commit')
            samples('committed-add', lambda p: gradient(p[0]) and raw(p[1]))
            record('staging a region or NULL has no effect before wl_surface.commit')

            configure('contrast_control')
            wait(lambda: caps()[-1] == 0, 'high contrast withdraws the live advertised capability')
            samples('contrast-disabled', lambda p: all(map(raw, p)))
            assert helpers.read(preferences)['application_blur'] is True
            configure('contrast_control')
            wait(lambda: caps()[-1] == 1, 'the compositor advertises blur again')
            samples('contrast-restored', lambda p: gradient(p[0]) and raw(p[1]))
            record('Increase contrast withdraws the capability and restoring it reuses the committed region')

            issue('oversized')
            issue('commit')
            samples('excessive-region', lambda p: all(map(raw, p)))
            issue('stage')
            issue('commit')
            samples('region-recovered', lambda p: gradient(p[0]) and raw(p[1]))
            record('excess region complexity falls back to the application surface and a later simple region works')

            if remote:
                remote.configure_output(1440, 960, 1.5)
                wait(lambda: output()['scale'] == 1.5, 'real remote fractional output')
                wallpaper()
                shown = samples('fractional', lambda p: gradient(p[0]) and raw(p[1]))
                x, y, width, height = rect()
                strip = menu['remote_strip'](remote, x, width, height, y=y)
                strip.save(run/'decoded-rfb.png')
                pixels = [strip.getpixel((width//2+offset, 63)) for offset in (-60, -3, 3, 60)]
                assert pixels == shown[0]
                record('authenticated RFB decodes the same 1.5× application backdrop pixels', pixels=pixels)

                issue('fill')
                issue('commit')
                samples('full-region-under-budget', lambda p: all(map(gradient, p)))
                remote.configure_output(1600, 1000, 2.0)
                wait(lambda: output()['scale'] == 2.0, 'real remote 2× output')
                wallpaper()
                samples('full-region-over-budget', lambda p: all(map(raw, p)))
                issue('stage')
                issue('commit')
                samples('smaller-region-on-2x', lambda p: gradient(p[0]) and raw(p[1]))
                record('the same full-window request exceeds the physical sampling budget at 2×')

            issue('destroy')
            wallpaper(RIGHT, LEFT)
            samples('pending-destroy', lambda p: gradient(p[0], True))
            issue('commit')
            samples('destroyed-effect', lambda p: all(map(raw, p)))
            record('destroying the effect clears the region on the next surface commit')

        with launch_client(binary, run, session, 'duplicate') as (client, transcript, errors):
            wait(lambda: 'capability 1' in transcript.read_text(), 'second real connection advertises blur')
            client.stdin.write('stage\n')
            client.stdin.flush()
            wait(lambda: 'done stage' in transcript.read_text(), 'second connection creates its first effect')
            client.stdin.write('duplicate\n')
            client.stdin.flush()
            assert client.wait(timeout=10) == 2
            assert 'surface already has a background effect' in errors.read_text()
            assert desk.control.request('metrics')['status'] == 'accepted'
        record('a second effect object on the same surface is a Wayland protocol error')

    try:
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), remote)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in reference] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
