#!/usr/bin/env python3
"""Verify the shared window menu with live appearance changes or actual Orca speech."""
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
from validation_orca import OrcaSpeech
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


def menu_selection(desk, window, label):
    chrome = NOTES['diagnostic'](desk.run, window)[1].get('chrome', {}).get('chrome', {})
    return chrome if (chrome.get('menuOpened') and chrome.get('menuSelectionFocused')
                      and chrome.get('menuSelection') == label) else None


def exercise(desk, base, preference, tokens, result):
    note = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    desk.send('type', '--clearmodifiers', '--', 'Window menu draft')
    NOTES['note_state'](desk.run, note, 'Window menu draft', dirty=True)
    desk.send('mousemove', 24, 350, 'key', 'alt+space')

    def sample(name, label, colors, high_contrast):
        chrome = menu_selection(desk, note, label)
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
        if 'bundle' not in result:
            for part, left, end in [('symbol', x+7, x+28), ('label', x+35, right-40)]:
                patch = frame.crop((left, y+5, end, bottom-5))
                count = sum(contrast(pixel, fill) >= 2.5 for pixel in iter_unpack('BBB', patch.tobytes()))
                measured[part+'_pixels'] = count
                if count < 20:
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
            wait(lambda: menu_selection(desk, note, 'Fill work area'), 'the original selection is restored')
            result['checks'].append('the high contrast focus outline follows Down and Up')

    desk.send('key', 'Escape')
    wait(lambda: NOTES['diagnostic'](desk.run, note)[1].get('focused'), 'Escape returns focus to the original editor')
    desk.send('type', '--clearmodifiers', '--', ' remains')
    NOTES['note_state'](desk.run, note, 'Window menu draft remains', dirty=True)
    result['checks'].append('the original editor retains the draft and receives input after the palette changes')


def exercise_speech(desk, runtime, result):
    accessibility_type = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    window = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    desk.send('type', '--clearmodifiers', '--', 'Window menu draft')
    NOTES['note_state'](desk.run, window, 'Window menu draft', dirty=True)
    accessibility = accessibility_type(dict(desk.session, shell_pid=window['pid']), desk.run)
    orca = OrcaSpeech(runtime, desk.session, desk.run)
    result['speech'] = {}

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    try:
        registration = wait(lambda: accessibility.request('locate'), 'original Notes AT-SPI registration')
        result['speech']['startup'] = orca.start(key_echo=False)
        editor = accessibility.node('Note text', focused=True)
        desk.send('mousemove', 24, 350)

        def fullscreen_state(fullscreen):
            return wait(lambda: (state := desk.window(NOTES['APP'])) and state['id'] == window['id']
                        and state['fullscreen'] == fullscreen and not state['layout_pending'],
                        'original Notes enters fullscreen' if fullscreen else 'original Notes leaves fullscreen')

        def move(key, label, *, after_escape=False):
            checkpoint = orca.checkpoint()
            after = max((event['sequence'] for event in accessibility.request('events')), default=0)
            desk.send('key', *(('Escape', key) if after_escape else (key,)))
            wait(lambda: menu_selection(desk, window, label), f'actual Qt focus on {label}')
            node = accessibility.node(label, 'menu item', focused=True)
            assert 'enabled' in node['states']
            menu = accessibility.node('Window actions', 'popup menu')
            assert menu['service'] == registration['service'] and node['parent'] == [menu['service'], menu['path']], node
            event = wait(lambda: next((event for event in accessibility.request('events', after=after)
                if event['sender'] == registration['service'] and event['path'] == node['path']
                and event['member'] == 'StateChanged' and event['args'][:2] == ['focused', 1]), None),
                f'positive AT-SPI focus event for {label}')
            record(label, speech=orca.hear(checkpoint, label), node=node['path'], menu=menu['path'],
                   event_sequence=event['sequence'])
            return node, menu

        def dismiss(key):
            checkpoint = orca.checkpoint()
            desk.send('key', key)
            restored = accessibility.node('Note text', focused=True)
            assert editor['path'] == restored['path'] and not accessibility.find('Window actions', 'popup menu')
            return orca.hear(checkpoint, 'Note text')

        move('alt+space', 'Fill work area')
        move('Down', 'Enter fullscreen')
        move('Down', 'Minimize')
        move('Down', 'Close')
        move('Home', 'Fill work area')
        move('End', 'Close')
        move('Up', 'Minimize')
        move('Up', 'Enter fullscreen')
        entering = dismiss('Return')
        fullscreen_state(True)
        move('alt+space', 'Exit fullscreen')
        leaving = dismiss('Return')
        fullscreen_state(False)
        record('Enter executes each spoken fullscreen action on the original window',
               editor=editor['path'], returned_speech=[entering, leaving])
        move('alt+space', 'Fill work area')
        speech = dismiss('Escape')
        desk.send('type', '--clearmodifiers', '--', ' remains')
        NOTES['note_state'](desk.run, window, 'Window menu draft remains', dirty=True)
        record('Escape restores the original accessible editor and draft', editor=editor['path'], speech=speech)
        move('alt+space', 'Fill work area')
        record('a fresh Alt press still dismisses the window menu', speech=dismiss('alt'))

        first, first_menu = move('alt+space', 'Fill work area')
        for _ in range(3):
            row, menu = move('alt+space', 'Fill work area', after_escape=True)
            assert row['path'] != first['path'] and menu['path'] != first_menu['path'], (first, row)
            retired = accessibility.request('node', path=first_menu['path'])
            assert 'error' in retired or 'defunct' in retired['states'], retired
            first, first_menu = row, menu
        record('rapid Escape and Alt+Space repeats speak a new first item without waiting for editor speech',
               speech=dismiss('Escape'))

        move('alt+space', 'Fill work area')
        entering, _ = move('Down', 'Enter fullscreen')
        desk.send('key', 'Return')
        fullscreen_state(True)
        leaving, _ = move('alt+space', 'Exit fullscreen')
        assert entering['path'] != leaving['path'], (entering, leaving)
        speech = dismiss('Return')
        fullscreen_state(False)
        NOTES['note_state'](desk.run, window, 'Window menu draft remains', dirty=True)
        desk.send('key', 'space')
        NOTES['note_state'](desk.run, window, 'Window menu draft remains ', dirty=True)
        record('rapid reopening preserves the draft and plain Space still types in the same editor',
               speech=speech)
    finally:
        accessibility.close()
        result['orca_clean'] = orca.close()
    assert result['orca_clean']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--orca-runtime', type=Path)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    suite = 'orca' if args.orca_runtime else 'palette'
    base = Path(tempfile.mkdtemp(prefix=f'title-menu-{suite}-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, remote=args.remote_input, checks=[], samples={})
    environment = {'LUMA_VERIFY_NOTE_DIGEST': '1'}
    if args.orca_runtime:
        result['orca_runtime'] = args.orca_runtime.resolve().parent.name
        environment.update(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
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
                        extra_env=environment) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['core'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                        product/'target'/bundle['profile']/'luma-compositor')
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION.Desktop(run, session, control, remote)
                    if args.orca_runtime:
                        exercise_speech(desk, args.orca_runtime, result)
                    else:
                        exercise(desk, base, preference, tokens, result)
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
