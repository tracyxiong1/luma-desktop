#!/usr/bin/env python3
"""Verify viewport thumbnails in Files with local or authenticated RFB input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time
import traceback

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def fixture(path, colors, orientation=None):
    image = Image.new('RGB', (160, 80), colors[0])
    ImageDraw.Draw(image).rectangle((80, 0, 159, 79), fill=colors[1])
    if orientation:
        exif = Image.Exif()
        exif[274] = orientation
        image.save(path, exif=exif, quality=98)
    else:
        image.save(path, 'PNG')


def exercise(desk, home, record, *, screenshot, repaint):
    first, rotated, link, invalid, oversized, fake, last = names = (
        'A Landscape.PNG', 'B Portrait.jpg', 'C Linked.png', 'D Broken.png', 'E Large.png',
        'F Vector.png', 'Z Last.png',
    )
    red_blue = ((237, 47, 63), (65, 85, 230))
    green_teal = ((44, 205, 95), (70, 213, 203))
    purple_amber = ((154, 56, 220), (245, 174, 49))
    fixture(home/first, red_blue)
    fixture(home/rotated, purple_amber, orientation=6)
    target = home/'.link-target.png'
    fixture(target, purple_amber)
    (home/link).symlink_to(target.name)
    (home/invalid).write_bytes(b'\x89PNG\r\n\x1a\ntruncated')
    with (home/oversized).open('wb') as stream:
        stream.write((home/first).read_bytes())
        stream.truncate(16 * 1024 * 1024 + 1)
    (home/fake).write_text('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>')
    for i in range(96):
        (home/f'Guide {i:02d}.txt').write_text('Ordinary file')
    fixture(home/last, green_teal)

    window = desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state(slot=1):
        return APP['files_state'](desk.run, slot)

    def view(slot=1):
        return state(slot).get('ui', {})

    def rows(slot=1):
        return {row['name']: row for row in view(slot).get('visibleRows', ())}

    def tile(name, slot=1):
        return rows(slot).get(name, {})

    def thumbnail(name, slot=1):
        return tile(name, slot).get('thumbnail')

    def displayed(names, requested):
        layout = view()
        jobs = layout.get('thumbnails', {})
        return (layout.get('iconView') and jobs.get('running') == 0 and jobs.get('requested') == requested
                and all(thumbnail(name) for name in names))

    def frame_at_host(destination=None):
        return capture(desk.session['display'], desk.session['xauthority'], destination, desk.session['host_window'])

    def pixels(box, colors, *, vertical=False, destination=None, waiting=False, frame=None):
        if frame is None:
            frame = frame_at_host(destination)
        current = desk.window(FILES)
        offset = current['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        for fraction, expected in zip((-.25, .25), colors):
            x = current['x'] - offset['x'] + box['x'] + box['width'] / 2
            y = current['y'] - offset['y'] + box['y'] + box['height'] / 2
            if vertical:
                y += fraction * box['paintedHeight']
            else:
                x += fraction * box['paintedWidth']
            actual = frame.getpixel((round(x * scale), round(y * scale)))
            if max(abs(got - want) for got, want in zip(actual, expected)) > 12:
                if waiting:
                    return False
                raise AssertionError((actual, expected))
        return True

    wait(lambda: tile(first) and view()['thumbnails']['requested'] == 0, 'the first image is visible as a list row')
    assert not view()['iconView'] and not any(thumbnail(name) for name in names)
    record('list view leaves all image files as ordinary rows and starts no thumbnail work')

    desk.send('key', 'ctrl+1')
    wait(lambda: displayed((first, rotated, link), 5), 'three raster previews and both validation attempts settle')
    assert all(tile(name) and not thumbnail(name) for name in (invalid, oversized, fake))
    assert not thumbnail(last) and view()['thumbnails']['cached'] == 5
    box = thumbnail(first)
    assert abs(box['paintedWidth'] / box['paintedHeight'] - 2) < .1
    pixels(box, red_blue, destination=desk.run/'files-image-thumbnails.png' if screenshot else None)
    box = thumbnail(rotated)
    assert abs(box['paintedWidth'] / box['paintedHeight'] - .5) < .1
    pixels(box, purple_amber, vertical=True)
    pixels(thumbnail(link), purple_amber)
    record('visible PNG, EXIF-rotated JPEG and linked PNG paint real aspect-fit thumbnails')
    record('invalid PNG, oversized PNG and disguised SVG retain ordinary icons, and the offscreen image is untouched')

    for path, colors in ((home/first, green_teal), (target, red_blue)):
        replacement = home/'.replacement.png'
        fixture(replacement, colors)
        replacement.replace(path)
    wait(lambda: displayed((first, rotated, link), 5) and view()['thumbnails']['cached'] == 7,
         'both new file identities have decoded automatically')
    # The provider can finish both decodes before the compositor presents
    # their new textures. Require both replacements in the same host frame.
    decoded = time.monotonic()
    def repainted():
        if not displayed((first, rotated, link), 5):
            return False
        frame = frame_at_host()
        repaint['frames'] += 1
        repaint['elapsed_ms'] = round(1000 * (time.monotonic() - decoded), 2)
        return (pixels(thumbnail(first), green_teal, frame=frame, waiting=True)
                and pixels(thumbnail(link), red_blue, frame=frame, waiting=True))

    wait(repainted, 'one host frame presents both updated thumbnails')
    record('replacing either the file or a link target under the same name repaints the new pixels')

    desk.send('key', 'End')
    wait(lambda: displayed((last,), 1) and view()['contentY'] > 0, 'scrolling to the last row requests its thumbnail')
    pixels(thumbnail(last), green_teal)
    assert view()['thumbnails']['cached'] == 8
    record('scrolling to the last row starts its first decode and paints that file')

    desk.send('key', 'ctrl+2')
    wait(lambda: not view().get('iconView') and tile(last) and view()['thumbnails']['requested'] == 0,
         'switching back to list releases viewport demand')
    assert not thumbnail(last)
    data = state()
    assert data['rows'][data['selected']]['name'] == last
    desk.send('key', 'ctrl+1')
    wait(lambda: displayed((last,), 1), 'returning to the grid restores the cached thumbnail at its selected row')
    assert view()['thumbnails']['cached'] == 8 and desk.window(FILES)['id'] == window['id']
    record('both modes keep the selected file and the grid reuses its in-memory result')

    desk.send('key', 'ctrl+n')
    wait(lambda: thumbnail(first, 2) and view(2)['rootActive'] and view(2)['thumbnails']['requested'] == 6,
         'the new window presents the first image while the original requests the last')
    assert thumbnail(last) and view(2)['thumbnails']['cached'] == 8
    desk.send('key', 'ctrl+w')
    wait(lambda: view()['rootActive'] and displayed((last,), 1), 'the surviving window keeps its own viewport')
    pixels(thumbnail(last), green_teal)
    record('two windows share decoded entries and closing one releases only its own demand')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: view().get('scale') == 1.5 and not desk.window(FILES)['layout_pending'],
             'the authenticated output reaches 1.5x scale')
        desk.send('key', 'Home')

        def first_row_visible():
            current = state()
            viewport = current['ui']['listing']
            visible = {row['name']: row['thumbnail'] for row in current['ui']['visibleRows']}
            return current['selected'] == 0 and all(
                (box := visible.get(name)) and viewport['y'] <= box['y'] < viewport['y'] + viewport['height']
                for name in (first, rotated, link)
            )

        wait(first_row_visible, 'the first row paints again after resizing and scaling')
        wait(lambda: first_row_visible() and pixels(thumbnail(first), green_teal, waiting=True),
             'the fractional output presents the updated thumbnail pixels')
        record('the authenticated 1.5x output paints the updated viewport at the new layout')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-image-thumbnails-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[], repaint=dict(frames=0))
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        result['sealed_after_run'] = False
    paths = [(product, name) for name in (
        'files/main.py', 'files/Files.qml', 'files/thumbnails.py', 'files/preview_worker.py', 'scripts/raster_image.py',
    )]
    paths.append((ROOT, 'scripts/verify-files-image-thumbnails.py'))
    result['sources'] = {name: hashlib.sha256((directory/name).read_bytes()).hexdigest() for directory, name in paths}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record,
                         screenshot=args.screenshot, repaint=result['repaint'])
            finally:
                if remote:
                    remote.close(control)
        if bundle:
            assert HELPERS.installed_launch(*args.installed_bundle)[:2] == (product, bundle)
            result['sealed_after_run'] = True
        assert all(hashlib.sha256((directory/name).read_bytes()).hexdigest() == result['sources'][name]
                   for directory, name in paths)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
