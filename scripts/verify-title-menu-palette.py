#!/usr/bin/env python3
"""Sample the shared window menu while changing the real appearance profile."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import runpy
from struct import iter_unpack
import tempfile

from appearance_preferences import Preferences, palette_colors
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']
luminance = runpy.run_path(str(ROOT/'scripts/verify-control-palette.py'))['luminance']


def rgb(value):
    return tuple(bytes.fromhex(value.removeprefix('#')))


def contrast(ink, background):
    dark, light = sorted(luminance(color) + .05 for color in (ink, background))
    return round(light / dark, 3)


def exercise(desk, base, preference, tokens, result):
    note = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    desk.send('type', '--clearmodifiers', '--', 'Window menu draft')
    NOTES['note_state'](desk.run, note, 'Window menu draft', dirty=True)
    desk.send('mousemove', 24, 350, 'key', 'alt+space')

    def selection(label):
        chrome = NOTES['diagnostic'](desk.run, note)[1].get('chrome', {}).get('chrome', {})
        return chrome if (chrome.get('menuOpened') and chrome.get('menuSelectionFocused')
                          and chrome.get('menuSelection') == label) else None

    def sample(name, label, colors, high_contrast):
        chrome = selection(label)
        if not chrome:
            return None
        window = desk.window(NOTES['APP'])
        assert window and window['id'] == note['id'] and window['pid'] == note['pid']
        box = chrome['menuSelectionRect']
        offset = window['geometry_offset']
        x = round(window['x']-offset['x']+box['x'])
        y = round(window['y']-offset['y']+box['y'])
        right, bottom = x + round(box['width']), y + round(box['height'])
        ink, fill = rgb(colors['onAccent']), rgb(colors['accent'])
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        pixels = Counter(iter_unpack('BBB', frame.crop((x+6, y+5, right-6, bottom-5)).tobytes()))
        background = pixels.most_common(1)[0][0]
        edge = Counter(iter_unpack('BBB', frame.crop((x+6, y+2, right-6, y+4)).tobytes()))
        measured = dict(label=label, background=background, ink_pixels=pixels[ink],
                        focus_pixels=edge[ink], contrast=contrast(ink, background))
        result['samples'][name] = measured
        has_outline = edge[ink] >= right-x-12
        if (background != fill or pixels[ink] < 5 or measured['contrast'] < 4.5
                or has_outline != high_contrast):
            return None
        shot = base/f'{name}.png'
        frame.save(shot)
        measured['screenshot_sha256'] = hashlib.sha256(shot.read_bytes()).hexdigest()
        return measured

    appearance = desk.run/'appearance'/f"{note['pid']}.json"
    scenarios = (
        ('cold-dark', 'dark', False, 'default'),
        ('dark-high-contrast', 'dark', True, 'teal'),
        ('light-high-contrast', 'light', True, 'default'),
        ('live-light', 'light', False, 'default'),
    )
    for name, scheme, high_contrast, accent in scenarios:
        if name != 'cold-dark':
            write_private_json(preference, dict(version=1, scheme=scheme, high_contrast=high_contrast, accent=accent))
        wait(lambda: (state := SESSION.read(appearance)).get('scheme') == scheme
             and state.get('high_contrast') == high_contrast and state.get('accent') == accent,
             'the original Notes window adopts '+name)
        colors = palette_colors(tokens, Preferences(high_contrast=high_contrast, accent=accent), scheme)
        proof = wait(lambda: sample(name, 'Fill work area', colors, high_contrast),
                     name+' paints the original selection with the expected keyboard focus outline', 6)
        result['checks'].append(name)
        print(name, proof['contrast'], proof['focus_pixels'], flush=True)
        if name == 'dark-high-contrast':
            desk.send('key', 'Down')
            wait(lambda: sample('focus-after-down', 'Enter fullscreen', colors, True),
                 'the visible outline moves with the real keyboard focus', 6)
            desk.send('key', 'Up')
            wait(lambda: selection('Fill work area'), 'the original selection is restored')
            result['checks'].append('the high contrast focus outline follows Down and Up')

    desk.send('key', 'Escape')
    wait(lambda: NOTES['diagnostic'](desk.run, note)[1].get('focused'), 'Escape returns focus to the original editor')
    desk.send('type', '--clearmodifiers', '--', ' remains')
    NOTES['note_state'](desk.run, note, 'Window menu draft remains', dirty=True)
    result['checks'].append('the original editor retains the draft and receives input after the palette changes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='title-menu-palette-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, remote=args.remote_input, checks=[], samples={})
    product, bundle, launch = ROOT, None, SESSION.launch
    if args.installed_bundle:
        product, bundle, launch = SESSION.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    tokens = json.loads((product/'ui/tokens.json').read_text())
    result['title_qml_sha256'] = hashlib.sha256((product/'ui/Luma/WindowTitleBar.qml').read_bytes()).hexdigest()
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        with tempfile.TemporaryDirectory(prefix='luma-title-menu-palette-') as directory:
            home, profile = (Path(directory)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            preference = profile/'config/luma/appearance.json'
            preference.parent.mkdir(mode=0o700)
            write_private_json(preference, dict(version=1, scheme='dark'))
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=('--profile', bundle['profile'] if bundle else 'release'),
                        extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['core'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                        product/'target'/bundle['profile']/'luma-compositor')
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION.Desktop(run, session, control, remote), base, preference, tokens, result)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
