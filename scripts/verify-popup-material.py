#!/usr/bin/env python3
"""Check bounded backdrop rendering on real, input-authorized Shell popups."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
menu = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))
helpers = menu['helpers']
SETTINGS, LEFT, RIGHT = (menu[name] for name in ('SETTINGS', 'LEFT', 'RIGHT'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--release', action='store_true')
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='popup-material-', dir=directory))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'live'
    home.mkdir(mode=0o700)
    # Existing profiles without appearance preferences start opaque.
    SessionProfile(profile).close()
    target = profile/'config/wallpaper.png'
    preference = profile/'config/luma/appearance.json'
    inputs = ['crates/luma-compositor/src/winit.rs', 'crates/luma-compositor/src/winit/render.rs',
              'crates/luma-compositor/src/winit/render/backdrop.rs',
              'crates/luma-compositor/src/winit/render/shadow.rs', 'crates/luma-compositor/src/winit/render/shadow.frag',
              'crates/luma-compositor/src/winit/render/backdrop_blur.frag',
              'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/control.rs',
              'crates/luma-compositor/src/shell_input/popup.rs', 'shell/PopupBackdrop.qml',
              'scripts/appearance.py', 'scripts/appearance_preferences.py', 'settings/Displays.qml',
              'shell/main.py', 'shell/Shell.qml', 'shell/WorkspaceMenu.qml', 'shell/ControlCenter.qml',
              'shell/NotificationCenter.qml', 'shell/GtkApplicationMenu.qml', 'ui/tokens.json',
              'scripts/verify-popup-material.py', 'scripts/verify-menu-bar-material.py']
    tokens = helpers.read(ROOT/'ui/tokens.json')
    normal_panel = tuple(bytes.fromhex(tokens['colors']['light']['panel'][1:]))
    contrast_panel = tuple(bytes.fromhex(tokens['highContrastColors']['light']['panel'][1:]))
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    result = dict(passed=False, release=args.release, remote_input=args.remote_input, checks=[],
                  source_sha256={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in inputs})

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    def exercise(desk, remote):
        session = desk.session

        def layout():
            return desk.state()['outputs'][0]

        def shot(name):
            return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

        def shell():
            return helpers.read(run/'shell-state.json')

        def panel(role):
            return next((w for w in desk.state()['windows'] if w['shell_panel'] == role and w['buffer']), None)

        def popup():
            return desk.control.request('metrics').get('shell_popup_geometry')

        def rect():
            current = wait(lambda: value if (value := popup()) and value['width'] > 180 else None,
                           'actual native popup role has geometry')
            scale = layout()['scale']
            return tuple(round(current[key]*scale) for key in ('x', 'y', 'width', 'height'))

        def wallpaper(split, left=LEFT, right=RIGHT):
            output = layout()
            width, height = output['physical_width'], output['physical_height']
            image = Image.new('RGB', (width, height), left)
            ImageDraw.Draw(image).rectangle((split, 0, width-1, height-1), fill=right)
            temporary = target.with_suffix('.next')
            image.save(temporary, format='PNG')
            temporary.chmod(0o600)
            temporary.replace(target)
            wait(lambda: shot('wallpaper').getpixel((2, height//2)) == left, 'live wallpaper reaches the output')

        def launcher_target():
            # Closing Settings removes its running icon, shifting the Dock.
            positions = []
            def target():
                dock = panel('dock')
                button = shell().get('switcher_ui', {}).get('buttons', {}).get('launcher')
                if not dock or not button or not dock['visible']:
                    positions.clear()
                    return None
                positions.append((dock['x'], dock['y'], dock['width'], button))
                return (dock, button) if positions[-6:] == [positions[-1]] * 6 else None
            return wait(target, 'actual launcher button settles')

        def launcher():
            dock, button = launcher_target()
            desk.click(dock, button)
            wait(lambda: shell().get('catalog_popup_visible') and
                 shell().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                 'real launcher popup owns focus')
            # Dock magnification can reposition the popup after keyboard
            # focus arrives. Sample corners only at the settled native bounds.
            recent = []
            def settled():
                recent.append(rect())
                return recent[-1] if recent[-6:] == [recent[-1]] * 6 else None
            bounds = wait(settled, 'launcher anchor settles after opening')
            dock = panel('dock')
            button = shell()['switcher_ui']['buttons']['launcher']
            scale = layout()['scale']
            center = (dock['x'] + button['x'] + button['width']/2) * scale
            margin = tokens['space']['xl'] * scale
            expected = max(margin, min(center - bounds[2]/2, layout()['physical_width'] - bounds[2] - margin))
            assert abs(bounds[0] - expected) <= scale, (bounds, expected, button, dock['x'])
            record('launcher centers above Applications within the screen margins',
                   bounds=bounds, button_center=center, scale=scale)
            return bounds

        def desktop_menu(button, model):
            top = wait(lambda: panel('menu_bar'), 'mapped menu bar')
            control = wait(lambda: shell().get('top_panel', {}).get(button), 'top panel button')
            desk.click(top, control)
            wait(lambda: shell().get('top_panel', {}).get(model, {}).get('native_focused'), 'native '+model)
            return rect()

        def close_popup():
            desk.send('key', 'Escape')
            wait(lambda: popup() is None and not shell().get('catalog_popup_visible')
                 and not shell().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                 'native popup grab and launcher focus retired')

        def samples(name, bounds, check, *, inset=7):
            x, y, width, _ = bounds
            row = y+round(inset*layout()['scale'])
            def read():
                image = shot(name)
                colors = [image.getpixel((x+width//2+dx, row)) for dx in (-65, -3, 3, 65)]
                colors += [image.getpixel((x+3, y+3)), image.getpixel((x+width-4, y+3))]
                return colors
            try:
                return wait(lambda: value if check(value := read()) else None, name)
            except AssertionError as error:
                raise AssertionError(f'{error}, observed {read()}, bounds {bounds}') from error

        def corners(colors, left=LEFT, right=RIGHT):
            # The black shadow can darken the wallpaper but must not tint it.
            for pixel, source in zip(colors[4:], (left, right)):
                factor = max(pixel) / max(source)
                if not 0.6 <= factor <= 1 or any(abs(a-factor*b) > 2 for a, b in zip(pixel, source)):
                    return False
            return True

        def gradient(colors, reverse=False):
            a, l, r, b = [color[0] for color in colors[:4]]
            if reverse:
                a, l, r, b = b, r, l, a
            return a < l < r < b and b-a >= 28

        def configure(*controls):
            launcher_target()
            desk.open_app('System Settings', SETTINGS)
            desk.control_click('display-settings.json', SETTINGS, 'appearance')
            def ready():
                ui = helpers.read(run/'display-settings.json').get('ui', {})
                return (ui.get('section') == 'appearance' and ui.get('native_focused')
                        and ui['popup_material_control']['x'] >= ui['viewport']['x'])
            wait(ready, 'real Appearance layout')
            for control in controls:
                desk.appearance_click(SETTINGS, control)
            desk.control_click('display-settings.json', SETTINGS, 'close')
            wait(lambda: not desk.window(SETTINGS), 'Settings closes')

        denied = desk.control.request('set_popup_material', radius=tokens['radius']['panel'])
        assert denied['status'] == 'rejected' and denied['reason'] == 'shell_registration_required'
        denied = desk.control.request('set_popup_columns', width=240, left_height=134, right_top=61)
        assert denied['status'] == 'rejected' and denied['reason'] == 'shell_registration_required'
        wall_center = layout()['physical_width']//2
        wallpaper(wall_center)
        bounds = launcher()
        samples('opaque-default', bounds, lambda colors: colors[:4] == [normal_panel]*4)
        close_popup()
        record('an existing profile starts opaque and an unregistered peer cannot request popup material')

        configure('material_control', 'dock_material_control', 'popup_material_control')
        saved = helpers.read(preference)
        assert all(saved[name] for name in ('translucent_menu_bar', 'translucent_dock', 'translucent_popups'))
        bounds = launcher()
        x, y, width, _ = bounds
        wallpaper(x+width//2)
        colors = samples('launcher-blurred', bounds, lambda colors: gradient(colors) and corners(colors))
        image = shot('three-materials')
        # A straight edge should fade continuously through the glass. Five
        # aligned sample columns used to leave a conspicuous central step.
        ramp = [image.getpixel((x+width//2+dx, y+7))[0] for dx in range(-14, 15)]
        peak = max(abs(a-b) for a, b in zip(ramp, ramp[1:]))
        assert ramp[-1] - ramp[0] >= 28 and peak <= 5, ramp
        record('popup softens a vertical edge without visible bands', red=ramp, peak=peak)
        dock = panel('dock')
        # Sample the empty top rim of the Dock and the center of the menu bar.
        # Both must retain the hue of the underlying split wallpaper.
        for py in (dock['y']+8, 14):
            a, b = [image.getpixel((x+width//2+dx, py)) for dx in (-65, 65)]
            assert a[2] > a[0]+40 and b[0] > b[2]+40, (py, a, b)
        record('the authorized launcher forms a third bounded material with unfiltered corners', pixels=colors)
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', 'org.luma.Files.desktop')
        wait(lambda: any(item['desktop_id'] == 'org.luma.Files.desktop'
                         for item in shell().get('filtered_catalog', [])), 'actual search remains editable')
        wallpaper(x+width//2, RIGHT, LEFT)
        samples('launcher-wallpaper-changed', bounds, lambda c: gradient(c, True) and corners(c, RIGHT, LEFT))
        close_popup()
        samples('launcher-retired', bounds, lambda c: c[:4] == [RIGHT, RIGHT, LEFT, LEFT])
        record('typing works through the native launcher and closing removes all sampled pixels')

        for label, button, model in [('desktops', 'desktop_button', 'menu'),
                                     ('controls', 'control_button', 'control_center'),
                                     ('notifications', 'notification_button', 'notification_center')]:
            bounds = desktop_menu(button, model)
            x, _, width, _ = bounds
            wallpaper(x+width//2)
            # The workspace menu highlights its first row from y=6. Sample
            # the exposed glass between that row and the reflected rim.
            samples(label+'-blurred', bounds, lambda c: gradient(c) and corners(c),
                    inset=4 if label == 'desktops' else 7)
            close_popup()
            record('the real '+label+' popup samples the scene at its own bounds')

        note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
        # Place the editor body behind the launcher's top inset even when
        # initial placement centers Notes below the sample row.
        if note['y'] > 90:
            menu['placement']['drag'](desk, dict(x=110, y=12, width=66, height=12),
                                      0, 36-note['y'], window=note)
            note = wait(lambda: w if (w := desk.window('org.luma.Probe')) and w['y'] == 36 else None,
                        'Notes is under the launcher')
        wallpaper(layout()['physical_width']//2)
        before = shot('notes-without-popup')
        bounds = launcher()
        x, y, width, _ = bounds
        point = max(x+30, note['x']+24), y+7
        assert point[0] < min(x+width//2-40, note['x']+note['width']-24)
        assert note['y']+50 < point[1] < note['y']+note['height']-24
        underlying = before.getpixel(point)
        assert underlying[0] > 175, underlying
        opacity = tokens['material']['popupTintAlpha']
        expected = tuple(round(channel*opacity + content*(1-opacity))
                         for channel, content in zip(normal_panel, underlying))
        def blended_notes():
            pixel = shot('popup-over-notes').getpixel(point)
            return pixel if all(abs(a-b) <= 3 for a, b in zip(pixel, expected)) else None
        painted = wait(blended_notes, 'the live Notes buffer is visible through the launcher')
        close_popup()
        activate_window_menu(desk.control, run, note['id'], desk.send, operation='minimize')
        wait(lambda: not desk.window('org.luma.Probe'), 'Notes is minimized')
        record('the popup samples an ordinary native window in front of the wallpaper',
               underlying=underlying, painted=painted)

        configure('contrast_control')
        bounds = launcher()
        samples('opaque-contrast', bounds, lambda colors: colors[:4] == [contrast_panel]*4)
        assert helpers.read(preference)['translucent_popups'] is True
        close_popup()
        configure('contrast_control')
        record('Increase contrast restores an opaque popup without changing the preference')

        if remote:
            remote.configure_output(1440, 960, 1.5)
            wait(lambda: layout()['scale'] == 1.5, 'actual remote fractional scale')
            bounds = launcher()
            x, y, width, _ = bounds
            wallpaper(x+width//2)
            local = samples('fractional', bounds, lambda c: gradient(c) and corners(c))
            strip = menu['remote_strip'](remote, x, width, 24, y=y)
            strip.save(run/'decoded-rfb.png')
            decoded = [strip.getpixel((width//2+dx, round(7*1.5))) for dx in (-65, -3, 3, 65)]
            decoded += [strip.getpixel((3, 3)), strip.getpixel((width-4, 3))]
            assert decoded == local, (decoded, local)
            close_popup()
            record('authenticated RFB decodes the same 1.5× popup pixels', pixels=decoded)

        configure('popup_material_control')
        bounds = launcher()
        samples('opaque-disabled', bounds, lambda colors: colors[:4] == [normal_panel]*4)
        close_popup()
        saved = helpers.read(preference)
        assert not saved.get('translucent_popups', False)
        assert saved['translucent_menu_bar'] and saved['translucent_dock']
        record('disabling popup material preserves the separate Dock and menu bar settings')

    try:
        extra = ('--profile', 'release') if args.release else ()
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=extra) as (_, session):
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
