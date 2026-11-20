#!/usr/bin/env python3
"""Capture actual Qt Quick controls with a persisted dark palette and live changes."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
MIN_CONTRAST = 4.5


def luminance(pixel):
    def channel(c):
        n = c / 255
        return n / 12.92 if n < .04045 else ((n + .055) / 1.055) ** 2.4
    return sum(v * channel(c) for v, c in zip((.2126, .7152, .0722), pixel, strict=True))


def sample(image, box, *, origin=(0, 0), inset=3):
    x, y = (round(origin[0] + box['x']), round(origin[1] + box['y']))
    patch = image.crop((x + inset, y + inset, round(x + box['width'] - inset),
                        round(y + box['height'] - inset)))
    colors = Counter(patch.getdata())
    background = colors.most_common(1)[0][0]
    # Ignore single pixels and trim borders before measuring solid glyph pixels.
    def contrast(rgb):
        light, dark = sorted((luminance(rgb) + .05, luminance(background) + .05), reverse=True)
        return light / dark
    text = max((rgb for rgb, count in colors.items() if count >= 5), key=contrast)
    return dict(background=background, text=text, contrast=round(contrast(text), 3))


def capture_controls(desk, helpers, base, name):
    run, session = desk.run, desk.session
    frame = base/(name+'.png')
    image = capture(session['display'], session['xauthority'], frame, session['host_window'])
    shell = helpers['read'](run/'shell-state.json')
    dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['visible'])
    window = desk.window('org.luma.Files')
    offset = window['geometry_offset']
    origin = window['x'] - offset['x'], window['y'] - offset['y']
    ui = helpers['read'](run/'files-state.json')['ui']
    samples = {key: sample(image, shell['top_panel'][key]) for key in
               ('desktop_button', 'window_button', 'control_button', 'notification_button')}
    samples['dock_apps'] = sample(image, shell['switcher_ui']['buttons']['apps'],
                                  origin=(dock['x'], dock['y']))
    for key in ('queueButton', 'copyTask', 'address'):
        assert ui[key]['enabled'], key
        samples[key] = sample(image, ui[key], origin=origin)
    hidden_text = dict(ui['hidden'])
    hidden_text['x'] += 22
    hidden_text['width'] -= 22
    samples['hidden'] = sample(image, hidden_text, origin=origin)
    return dict(samples=samples, screenshot_sha256=hashlib.sha256(frame.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='control-palette-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    home, profile, run = (base/name for name in ('home', 'profile', 'desktop'))
    home.mkdir()
    (home/'Sample.txt').write_text('Example file\n')
    lease = SessionProfile(profile)
    try:
        preference = profile/'config/luma/appearance.json'
        preference.parent.mkdir()
        preference.write_text('{"version":1,"scheme":"dark"}')
    finally:
        lease.close()
    source_paths = ('scripts/verify-control-palette.py', 'scripts/appearance.py', 'ui/tokens.json',
                    'ui/Luma/ControlPalette.qml', 'ui/Luma/qmldir', 'shell/TopPanel.qml', 'shell/Shell.qml', 'files/Files.qml')
    result = dict(passed=False, remote_input=args.remote_input, samples={},
                  sources={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest()
                           for path in source_paths if (ROOT/path).is_file()})
    try:
        with helpers['launch'](run, home, profile, demo=False, remote=args.remote_input) as (_, session):
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers['Desktop'](run, session, control, remote)
                    if remote:
                        remote.configure_output(1120, 760, 1)
                        wait(lambda: any(o['width'] == 1120 for o in desk.state()['outputs']), 'RFB output resized')
                    files = desk.open_app('Files', 'org.luma.Files')

                    def loaded():
                        current = desk.window('org.luma.Files')
                        state = helpers['read'](run/'files-state.json')
                        return (current and current['id'] == files['id'] and current['active']
                                and state.get('path') == str(home) and not state['busy']
                                and len(state.get('ui', {}).get('visibleRows', [])) == 1)

                    wait(loaded, 'original Files window renders the sample')
                    desk.send('key', 'Down')
                    wait(lambda: helpers['read'](run/'files-state.json').get('selected_rows') == [0],
                         'sample file selected by input')
                    desk.send('mousemove', 24, 350)
                    for name, mode, contrast in (('cold-dark', 'dark', False), ('light', 'light', False),
                                                  ('live-dark', 'dark', False), ('high-contrast', 'dark', True)):
                        if name != 'cold-dark':
                            tmp = preference.with_suffix('.tmp')
                            tmp.write_text(json.dumps(dict(version=1, scheme=mode, high_contrast=contrast)))
                            tmp.replace(preference)
                        wait(lambda: all((state := helpers['read'](run/'appearance'/f'{pid}.json')).get('scheme') == mode
                                         and state.get('high_contrast') == contrast
                                         for pid in (session['shell_pid'], files['pid'])),
                             'original processes report '+name)
                        assert loaded()
                        time.sleep(.35)
                        result['samples'][name] = capture_controls(desk, helpers, base, name)
                        ratios = [row['contrast'] for row in result['samples'][name]['samples'].values()]
                        print(name, min(ratios), flush=True)
                finally:
                    if remote:
                        remote.close(control)
        assert all(row['contrast'] >= MIN_CONTRAST for screen in result['samples'].values()
                   for row in screen['samples'].values()), 'Control contrast below the sample threshold'
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
