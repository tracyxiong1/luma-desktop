#!/usr/bin/env python3
"""Import wallpaper through real Settings and verify rendered desktop pixels."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import signal
import time

from PIL import Image

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_wallpaper import ASSET, filled, near


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_profile', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
SETTINGS = 'org.luma.Settings'
FIRST = (38, 112, 183)
SECOND = (154, 67, 128)


def key(desk, key_name):
    desk.send('keydown', 'Super_L', 'key', key_name, 'keyup', 'Super_L')


def ui(desk):
    return helpers.read(desk.run/'display-settings.json').get('ui', {})


def background(desk):
    return next((window for window in desk.state()['windows'] if window.get('shell_panel') == 'wallpaper'
                 and window['mapped'] and window['buffer']), None)


def click(desk, control):
    geometry = wait(lambda: ui(desk).get('wallpaper', {}).get(control), control+' wallpaper control')
    desk.click(wait(lambda: desk.window(SETTINGS), 'actual Settings window'), geometry)


def choose_first_image(desk, title='Choose Wallpaper'):
    owner = desk.window(SETTINGS)['id']
    def chooser(window):
        return window['parent'] == owner and window['title'].startswith(title)

    click(desk, 'choose')
    last_windows = []
    def shown():
        last_windows[:] = desk.state()['windows']
        return next((w for w in last_windows if chooser(w)
                     and w['visible'] and w['buffer']), None)
    try:
        dialog = wait(shown, 'actual wallpaper file dialog')
    except AssertionError:
        details = [(w['title'], w['parent'], w['mapped'], w['visible']) for w in last_windows]
        raise AssertionError(f'Wallpaper chooser state {ui(desk).get("wallpaper")}, windows {details}') from None
    desk.click(dialog, dict(x=dialog['width']*.38, y=dialog['height']*.135, width=0, height=0))
    desk.send('key', 'Return')
    wait(lambda: not any(chooser(w) and w['mapped'] for w in desk.state()['windows']),
         'real file selection accepted')


def pixels(desk, name, expected, tolerance=0):
    def sample():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])
        pixel = image.getpixel((image.width//2, image.height//2))
        return pixel if all(abs(a-b) <= tolerance for a, b in zip(pixel, expected, strict=True)) else None
    return wait(sample, 'isolated displayed pixels match '+name)


def default_pixels(desk, name):
    points = ((.36, .25), (.5, .5), (.83, .66), (.25, .76))

    def sample():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])
        reference = filled(image.size)
        at = [(round(image.width*x), round(image.height*y)) for x, y in points]
        actual = [image.getpixel(point) for point in at]
        return actual if all(near(pixel, reference.getpixel(point)) for pixel, point in zip(actual, at)) else None

    return wait(sample, 'actual desktop presents the bundled wallpaper')


def default_preview(desk):
    def sample():
        view = ui(desk).get('wallpaper', {})
        settings = desk.window(SETTINGS)
        if not settings or not view.get('image_ready') or not view.get('using_default'):
            return None
        output_scale = desk.state()['outputs'][0]['scale']
        box, offset = view['preview'], settings['geometry_offset']
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/'default-preview.png', session['host_window'])
        left = round((settings['x'] - offset['x'] + box['x']) * output_scale)
        top = round((settings['y'] - offset['y'] + box['y']) * output_scale)
        width = round(box['width'] * output_scale)
        height = round(box['height'] * output_scale)
        reference = filled((width, height))
        points = [(round(width*x), round(height*y)) for x, y in ((.22, .34), (.5, .5), (.72, .67))]
        actual = [image.getpixel((left+x, top+y)) for x, y in points]
        return actual if all(near(pixel, reference.getpixel(point)) for pixel, point in zip(actual, points)) else None

    return wait(sample, 'actual Settings preview shows the bundled wallpaper')


def settings_page(desk):
    settings = desk.window(SETTINGS)
    if settings is None:
        desk.open_app('System Settings', SETTINGS)
    elif not settings['active']:
        activate_window_menu(desk.control, desk.run, settings['id'], desk.send)
    wait(lambda: (settings := desk.window(SETTINGS)) and settings['active'], 'actual Settings focus')
    desk.control_click('display-settings.json', SETTINGS, 'wallpaper_navigation')
    wait(lambda: ui(desk).get('section') == 'wallpaper', 'real Wallpaper page')


def main():
    base = ROOT/'.local/verification'/f'wallpaper-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    source = home/'01-sky.png'
    Image.new('RGB', (320, 180), FIRST).save(source)
    stored = profile/'config/wallpaper.png'
    sources = workspace.sources()
    files = [Path(__file__).resolve(), ROOT/'scripts/capture.py', ROOT/'shell/WallpaperWindow.qml', ASSET,
             ROOT/'scripts/validation_wallpaper.py', ROOT/'ui/Luma/WallpaperImage.qml',
             ROOT/'scripts/wallpaper.py', ROOT/'scripts/wallpaper_import.py', ROOT/'scripts/raster_image.py']
    files.extend(p for p in (ROOT/'settings').glob('*.*') if p.suffix in ('.py', '.qml'))
    for item in files:
        sources[str(item.relative_to(ROOT))] = hashlib.sha256(item.read_bytes()).hexdigest()
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'native'
        with helpers.launch(run, home, profile) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                ready = wait(lambda: background(desk), 'bundled image has a background surface on a fresh profile')
                assert ready['role'] == 'background' and not ready['active']
                key(desk, 'd')
                wait(lambda: workspace.model(desk)['desktop_shown'], 'expose the fresh wallpaper')
                sample = default_pixels(desk, 'bundled-cold-start')
                assert not stored.exists()
                key(desk, 'd')
                wait(lambda: not workspace.model(desk)['desktop_shown'], 'return from Show Desktop')
                settings_page(desk)
                preview = default_preview(desk)
                assert not ui(desk)['wallpaper']['clear']['enabled'] and not ui(desk)['wallpaper']['fit_choice']['enabled']
                record('a fresh profile presents the bundled wallpaper and previews the same image', pixels=sample, preview=preview)
                tide = ROOT/'ui/wallpapers/tide.png'
                click(desk, 'tide')
                wait(stored.is_file, 'Tide is imported for the selected display')
                with Image.open(tide) as artwork:
                    center = artwork.convert('RGB').getpixel((artwork.width//2, artwork.height//2))
                key(desk, 'd')
                pixels(desk, 'tide-desktop', center, tolerance=10)
                key(desk, 'd')
                wait(lambda: not workspace.model(desk)['desktop_shown'], 'restore Wallpaper settings')
                click(desk, 'clear')
                wait(lambda: not stored.exists(), 'restore default after Tide')
                default_preview(desk)
                record('Tide displays through the wallpaper importer and resets to the default')
                choose_first_image(desk)
                wait(stored.is_file, 'import publishes a normalized wallpaper copy')
                background_id = ready['id']
                ready = wait(lambda: background(desk), 'actual wallpaper surface maps')
                assert ready['id'] == background_id and ready['role'] == 'background' and not ready['active']
                assert stored.stat().st_mode & 0o777 == 0o600
                key(desk, 'd')
                wait(lambda: workspace.model(desk)['desktop_shown'], 'real Show Desktop')
                sample = pixels(desk, 'png', FIRST)
                assert ready['id'] in control.request('metrics')['presented_windows']
                record('real PNG selection writes a private copy and renders behind the shell on Show Desktop', pixel=sample)

                key(desk, 'd')
                editor = next(w for w in desk.state()['windows'] if w['pid'] == session['demo_pid'])
                activate_window_menu(control, run, editor['id'], desk.send)
                current = next(w for w in desk.state()['windows'] if w['id'] == editor['id'])
                desk.click(current, dict(x=100, y=205, width=0, height=0))
                desk.send('type', '--clearmodifiers', '--', 'wallpaper leaves input alone')
                wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'wallpaper leaves input alone',
                     'actual Notes accepts pointer and typing above wallpaper')
                activate_window_menu(control, run, editor['id'], desk.send, operation='fullscreen')
                wait(lambda: editor['id'] in (shown := control.request('metrics')['presented_windows'])
                     and ready['id'] not in shown, 'fullscreen omits wallpaper from the presented frame')
                activate_window_menu(control, run, editor['id'], desk.send, operation='unfullscreen')
                wait(lambda: any(w['id'] == editor['id'] and not w['fullscreen'] and not w['layout_pending']
                                 for w in desk.state()['windows']), 'Notes exits fullscreen before choosing another image')
                record('ordinary windows retain input over wallpaper and fullscreen suppresses its presentation')

                settings_page(desk)
                # Keep one stable picker row while replacing its contents.
                # The Qt picker may still display a recently removed filename
                # while its directory model refreshes.
                source.write_bytes(b'not an image')
                original_copy = stored.read_bytes()
                choose_first_image(desk)
                wait(lambda: 'Choose a supported' in ui(desk).get('wallpaper', {}).get('message', ''),
                     'a malformed file reports failure on the actual Wallpaper page')
                assert stored.read_bytes() == original_copy and background(desk)['id'] == ready['id']
                record('invalid image leaves the previous private copy and active background intact')

                Image.new('RGB', (300, 240), SECOND).save(source, format='JPEG')
                choose_first_image(desk)
                wait(lambda: stored.read_bytes() != original_copy, 'replacement wallpaper copy published')
                workspace.choose(desk, 'New Desktop')
                wait(lambda: workspace.model(desk)['active'] == '2', 'the new desktop becomes active')
                changed = pixels(desk, 'jpeg-other-workspace', SECOND, tolerance=3)
                assert background(desk)['id'] == ready['id']
                assert not list(stored.parent.glob('.wallpaper-*'))
                source.unlink()
                record('live JPEG replacement keeps the same surface across a workspace switch', pixel=changed)

                fd = os.pidfd_open(session['compositor_pid'])
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    assert process.wait(timeout=18) == 1
                finally:
                    os.close(fd)

        run = base/'remote'
        with helpers.launch(run, home, profile, remote=True, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                ready = wait(lambda: next((w for w in control.state()['state']['windows']
                                            if w.get('shell_panel') == 'wallpaper' and w['visible']), None),
                             'saved wallpaper reappears before any RFB client input')
                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    reloaded = pixels(desk, 'reloaded', SECOND, tolerance=3)
                    assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                    record('authenticated session reuses the normalized file after Core loss and source deletion', pixel=reloaded)

                    resized = client.configure_output(960, 640, 1.25)
                    wait(lambda: desk.state()['outputs'][0]['configuration_id'] == resized['configuration_id'],
                         'authenticated gateway resizes the output at 1.25 scale')
                    wait(lambda: (w := background(desk)) and (w['width'], w['height']) == (960, 640)
                         and (w['buffer']['width'], w['buffer']['height']) == (1200, 800),
                         'wallpaper tracks the committed logical and physical output geometry')
                    assert background(desk)['id'] == ready['id']
                    key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'real remote Show Desktop after resize')
                    assert pixels(desk, 'resized', SECOND, tolerance=3)
                    key(desk, 'd')
                    wait(lambda: not workspace.model(desk)['desktop_shown'], 'restore Settings after pixel check')
                    record('the same wallpaper surface fills the resized remote output')

                    settings_page(desk)
                    damaged = stored.with_name('damaged.png')
                    damaged.write_bytes(b'not a normalized image')
                    damaged.chmod(0o600)
                    damaged.replace(stored)
                    wait(lambda: 'saved image could not be read' in ui(desk)['wallpaper']['message'],
                         'damaged saved image reports the fallback on the actual Wallpaper page')
                    preview = default_preview(desk)
                    assert ui(desk)['wallpaper']['clear']['enabled'] and not ui(desk)['wallpaper']['fit_choice']['enabled']
                    key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'expose the fallback after decode failure')
                    fallback = default_pixels(desk, 'damaged-fallback')
                    key(desk, 'd')
                    wait(lambda: not workspace.model(desk)['desktop_shown'], 'restore Settings after fallback')
                    record('an undecodable saved image falls back on the desktop and in the preview', pixels=fallback,
                           preview=preview)

                    click(desk, 'clear')
                    wait(lambda: not stored.exists() and ui(desk)['wallpaper']['using_default'], 'real Use Default restores the bundled image')
                    preview = default_preview(desk)
                    key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'remote view of default background')
                    cleared = default_pixels(desk, 'default')
                    output = desk.state()['outputs'][0]
                    size = (output['physical_width'], output['physical_height'])
                    point = (size[0]//2, size[1]//2)
                    framebuffer = runpy.run_path(str(ROOT/'scripts/verify-output-churn.py'))['FramebufferSample'](client)
                    expected = filled(size).getpixel(point)
                    wire = wait(lambda: sample if near(sample := framebuffer.read(*point), expected) else None,
                                'bundled wallpaper pixels arrive over authenticated RFB')
                    record('real Use Default removes the saved copy and restores the image in Settings and over RFB',
                           pixels=cleared, preview=preview, rfb_pixel=wire)
                finally:
                    client.close(control)
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
