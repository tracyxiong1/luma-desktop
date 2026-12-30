#!/usr/bin/env python3
"""Local application workflows. Use a disposable, offline Devbox with the selected packages installed."""
import argparse
from contextlib import nullcontext
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from PIL import Image

from validation import paused_process, wait
from validation_apps import ROOT, desktop, executable, foreground, launch, save_edit
from validation_office import libreoffice, wps


def xfe(home, desk, page):
    folder = home/'case'
    folder.mkdir()
    launch(desk, [executable('xfe'), folder])
    main = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'Xfe'), 'Xfe file manager')
    assert main['backend'] == 'x11'
    for index, duration in enumerate((15, 85, 15, 15, 85, 85)):
        expected = f'folder{index}x42mno'
        before = set(folder.iterdir())
        desk.send('key', 'F7')
        wait(lambda: foreground(desk, lambda w: w['id'] != main['id'] and w['x11_owner']
                                and w['x11_owner']['pid'] == main['x11_owner']['pid']), 'new folder dialog')
        desk.send('key', 'ctrl+a')
        for char in expected:
            page.keyboard.press(char, delay=duration)
        desk.send('key', 'Return')
        created = wait(lambda: set(folder.iterdir()) - before, 'Xfe created a directory', 5)
        assert created == {folder/expected} and (folder/expected).is_dir(), (duration, index)
        wait(lambda: foreground(desk, lambda w: w['id'] == main['id']), 'focus returned to Xfe')


def chinese(desk, page):
    bus = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'],
               XDG_RUNTIME_DIR=desk.session['runtime'], WAYLAND_DISPLAY=desk.session['wayland_display'])
    editor = foreground(desk)
    assert editor is not None

    def mode():
        return subprocess.check_output(['fcitx5-remote'], env=bus, timeout=3).strip()

    def candidate():
        state = desk.state()
        windows = state['windows']
        owner = next((w for w in windows if w['id'] == editor['id'] and w['active']), None)
        assert owner, 'editor lost input focus'
        if editor['backend'] == 'wayland':
            assert state['input_method_keyboard_grabbed'], 'native input method lost the keyboard'
            return bool(owner['input_popups'])
        return any(w['visible'] and w['buffer'] and w['title'] == 'Fcitx5 Input Window'
                   and (w.get('x11_owner') or {}).get('pid') == desk.session['ime_pid'] for w in windows)

    if editor['backend'] == 'wayland':
        wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'native text input active')
    wait(lambda: mode() == b'1', 'Fcitx accepts Latin input')
    desk.send('key', 'ctrl+space')
    wait(lambda: mode() == b'2', 'Fcitx accepts pinyin')
    for letter in 'nihao':
        page.keyboard.press(letter, delay=90)
    wait(candidate, 'Fcitx candidates for the focused editor')
    page.keyboard.press('Space', delay=90)
    wait(lambda: not candidate(), 'candidate dismissed after selection')
    desk.send('key', 'ctrl+space')
    wait(lambda: mode() == b'1', 'return to Latin input')
    page.keyboard.press('x', delay=90)


def qt_input(home, desk, page, app):
    doc = home/'edit.txt'
    doc.write_text('original')
    launch(desk, [executable(app), doc])
    window = wait(lambda: foreground(desk, lambda w: doc.name in w['title']), 'Qt editor')
    assert window['backend'] == 'wayland'
    # Keep Select All, the first letter and Save back to back. A clipboard
    # round trip or waiting for the title would hide out-of-order key replies.
    for value, stall in (('luma42', False), ('editor17', True), ('luma42', False)):
        if stall:
            wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'private input method owns the keyboard')
        # The middle edit forces several key events to wait for Fcitx.
        # SIGCONT is guaranteed even if the viewer disconnects.
        with paused_process(desk.session['ime_pid']) if stall else nullcontext():
            desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', value)
        save_edit(desk, doc, value, 'latin', 'replace', timeout=15)
        assert foreground(desk, lambda w: w['id'] == window['id'] and doc.name in w['title'])
    # FeatherPad can append a newline on save and move to the empty line.
    desk.send('key', 'ctrl+Home', 'key', 'End')
    chinese(desk, page)
    save_edit(desk, doc, 'luma42你好x', 'mixed', 'append')
    assert foreground(desk, lambda w: w['id'] == window['id'] and doc.name in w['title'])


def blender(home, desk, page):
    output, script = home/'scene.blend', home/'scene.py'
    script.write_text(f"""import bpy
bpy.ops.mesh.primitive_uv_sphere_add(location=(2, 0, 0))
def save():
    assert bpy.context.screen is not None
    bpy.ops.wm.save_as_mainfile(filepath={str(output)!r})
    print('scene saved', flush=True)
bpy.app.timers.register(save, first_interval=2.0)
""")
    binary = executable('blender')
    launch(desk, [binary, '--factory-startup', '-noaudio', '--python', script])
    window = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'Blender'), 'Blender UI', 45)
    assert window['backend'] == 'x11'
    wait(lambda: any('scene saved' in log.read_text(errors='replace')
                     for log in (desk.run/'applications').glob('*/output.log')), 'save completed', 30)
    check = ('import bpy; assert sorted(o.name for o in bpy.context.scene.objects '
             'if o.type == "MESH") == ["Cube", "Sphere"]; print("verified meshes")')
    result = subprocess.run([binary, '--factory-startup', '-b', '-noaudio', '--disable-autoexec', output,
                             '--python-exit-code', '12', '--python-expr', check], env=dict(os.environ, HOME=str(home)),
                            check=True, capture_output=True, timeout=45)
    assert b'verified meshes' in result.stdout


def clip(home, *, project=False):
    # A silent, alternating colour marker makes actual playback observable
    # through the viewer even if the player publishes no media controls.
    path = home/'motion.mp4'
    # Use the default HD project format for editing so Kdenlive never
    # needs to ask whether to change the project's resolution or frame rate.
    video = '1920x1080:rate=25:duration=3' if project else '640x360:rate=10:duration=60'
    subprocess.run([executable('ffmpeg'), '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'color=red:size=' + video, '-vf',
                    "drawbox=color=blue:t=fill:enable='gte(mod(t,1),0.5)'",
                    '-pix_fmt', 'yuv420p', '-c:v', 'mpeg4', path], check=True, timeout=30)
    return path


def video_colour(page):
    # At this sampling size a monitor covers hundreds of pixels. A tiny
    # thumbnail or the player's controls alone cannot satisfy this check.
    frame = Image.open(BytesIO(page.screenshot())).convert('RGB').resize((80, 60))
    pixels = frame.getcolors(80 * 60)
    if sum(n for n, (r, g, b) in pixels if r > 180 and g < 70 and b < 70) > 150:
        return 'red'
    if sum(n for n, (r, g, b) in pixels if b > 180 and g < 70 and r < 70) > 150:
        return 'blue'


def smplayer(home, desk, page):
    path = clip(home)
    launch(desk, [executable('smplayer'), path])
    window = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'smplayer'), 'SMPlayer')
    assert window['backend'] == 'x11'

    def player():
        return foreground(desk, lambda w: w['id'] == window['id'])

    def colour():
        assert player(), 'video lost focus'
        return video_colour(page)

    def playing():
        seen = set()
        def both():
            seen.add(colour())
            return {'red', 'blue'} <= seen
        wait(both, 'both frames of live playback', 10)

    playing()
    desk.send('key', 'space')
    page.wait_for_timeout(500)
    paused = colour()
    assert paused
    for _ in range(5):
        page.wait_for_timeout(210)
        assert colour() == paused, 'video kept advancing during pause'
    desk.send('key', 'space')
    playing()
    desk.send('key', 'f')
    wait(lambda: (w := player()) and w['fullscreen'], 'SMPlayer enters fullscreen', 6)
    playing()
    desk.send('key', 'f')
    wait(lambda: (w := player()) and not w['fullscreen'], 'SMPlayer exits fullscreen', 6)


def kdenlive(home, desk, page):
    path = clip(home, project=True)
    launch(desk, [executable('kdenlive'), '-i', path])
    window = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'org.kde.kdenlive' and
                                     'Untitled*' in w['title']), 'modified Kdenlive project', 45)
    assert window['backend'] == 'wayland'
    wait(lambda: video_colour(page) == 'red' and foreground(desk, lambda w: w['id'] == window['id']),
         'the imported video renders in the active clip monitor')
    desk.send('key', 'ctrl+s')
    wait(lambda: foreground(desk, lambda w: w['parent'] == window['id'] and 'save' in w['title'].lower()),
         'project save dialog')
    desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', 'project.kdenlive', 'key', 'Return')

    def imported():
        for file in home.rglob('project.kdenlive'):
            try:
                root = ET.parse(file)
            except ET.ParseError:
                continue
            if any(p.text and Path(p.text).name == path.name for p in root.iterfind(".//property[@name='resource']")):
                return True
    wait(imported, 'project references the imported video', 12)


CASES = {'xfe': xfe, 'featherpad': partial(qt_input, app='featherpad'), 'kate': partial(qt_input, app='kate'),
         'libreoffice': libreoffice, 'blender': blender,
         'smplayer': smplayer, 'kdenlive': kdenlive,
         **{'wps-' + kind: partial(wps, kind=kind, compose=chinese, colour=video_colour)
            for kind in ('docx', 'xlsx', 'pptx')}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', choices=CASES, nargs='+')
    parser.add_argument('--scale', type=int, choices=(1, 2), default=1)
    parser.add_argument('--wps-keyboard-only', action='store_true',
                        help='navigate WPS documents with the keyboard from the start, without a content click')
    args = parser.parse_args()
    if len(set(args.cases)) != len(args.cases):
        parser.error('choose each workflow once')
    os.umask(0o077)
    folder = ROOT/'.local/verification'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in args.cases:
        with tempfile.TemporaryDirectory(prefix='flow-', dir=folder) as temp:
            base = Path(temp)
            with desktop(base, scale=args.scale, x11=True, ime=True) as (desk, page):
                options = {'keyboard_only': args.wps_keyboard_only} if name.startswith('wps-') else {}
                CASES[name](base/'home', desk, page, **options)
        print(json.dumps(dict(workflow=name, scale=args.scale, passed=True, **options)), flush=True)


if __name__ == '__main__':
    main()
