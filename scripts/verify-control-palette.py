#!/usr/bin/env python3
"""Capture actual Qt Quick controls with a persisted dark palette and live changes."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import runpy
from struct import iter_unpack
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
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


def sample(image, box, *, origin=(0, 0), inset=3, scale=1):
    x, y = origin[0] + box['x'], origin[1] + box['y']
    left, top, right, bottom = (round(edge * scale) for edge in
        (x + inset, y + inset, x + box['width'] - inset, y + box['height'] - inset))
    assert 0 <= left < right <= image.width and 0 <= top < bottom <= image.height, (box, origin, scale)
    patch = image.crop((left, top, right, bottom))
    colors = Counter(iter_unpack('BBB', patch.tobytes()))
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
    state = desk.state()
    output = state['outputs'][0]
    scale = output['scale']
    assert image.size == (output['physical_width'], output['physical_height'])
    dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible'])
    window = desk.window('org.luma.Files')
    offset = window['geometry_offset']
    origin = window['x'] - offset['x'], window['y'] - offset['y']
    ui = helpers['read'](run/'files-state.json')['ui']
    samples = {key: sample(image, shell['top_panel'][key], scale=scale) for key in
               ('desktop_button', 'window_button', 'control_button', 'notification_button')}
    samples['dock_apps'] = sample(image, shell['switcher_ui']['buttons']['apps'],
                                  origin=(dock['x'], dock['y']), scale=scale)
    # The single toolbar shows the location button until path editing starts.
    location = 'locationButton' if ui.get('singleToolbar') else 'address'
    for key in ('queueButton', 'newFolderTask', location):
        assert ui[key]['enabled'], key
        samples[key] = sample(image, ui[key], origin=origin, scale=scale)
    if ui.get('singleToolbar') and not ui['hidden']:
        # Packed toolbars put Show Hidden Files in the file actions menu.
        for key in ('fileActionsButton', 'changeView'):
            assert ui[key]['enabled'], key
            samples[key] = sample(image, ui[key], origin=origin, scale=scale)
    else:
        hidden_text = dict(ui['hidden'])
        if hidden_text['width'] > 32:  # Older toolbars use a labelled checkbox.
            hidden_text['x'] += 22
            hidden_text['width'] -= 22
        samples['hidden'] = sample(image, hidden_text, origin=origin, scale=scale)
    return dict(samples=samples, output=output, screenshot_sha256=hashlib.sha256(frame.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--scale', type=float, choices=(1, 1.25, 1.5, 2), default=1)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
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
    source_paths = ('scripts/appearance.py', 'ui/tokens.json',
                    'ui/Luma/ControlPalette.qml', 'ui/Luma/qmldir', 'shell/TopPanel.qml', 'shell/Shell.qml', 'files/Files.qml')
    result = dict(passed=False, remote_input=args.remote_input, scale=args.scale, samples={})
    product, launch = ROOT, helpers['launch']
    try:
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle, launch = helpers['installed_launch'](store, bundle_name)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['sources'] = {path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in source_paths}
        result['sources']['scripts/verify-control-palette.py'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        flags = ('--max-output-size', '3200x2400') if not args.remote_input and args.scale != 1 else ()
        with launch(run, home, profile, demo=False, remote=args.remote_input,
                    extra_args=flags) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                verify_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
                verify_core(session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers['Desktop'](run, session, control, remote)
                    if remote or args.scale != 1:
                        requested = dict(width=1120, height=760, scale=args.scale)
                        change = (remote.configure_output(**requested) if remote else
                                  control.request('configure_output', **requested))
                        assert change['status'] == 'accepted', change
                        wait(lambda: (out := desk.state()['outputs'][0])['presented_configuration_id']
                             == change['configuration_id']
                             and all(out[key] == value for key, value in requested.items()),
                             'the compositor presents the selected scale at the actual output size')
                    files = desk.open_app('Files', 'org.luma.Files')
                    if args.installed_bundle:
                        command = Path('/proc', str(files['pid']), 'cmdline').read_bytes().split(b'\0')
                        assert os.fsencode(product/'files/main.py') in command, command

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
                    desk.send('mousemove', round(24*args.scale), round(350*args.scale))
                    for name, mode, contrast in (('cold-dark', 'dark', False), ('light', 'light', False),
                                                  ('live-dark', 'dark', False), ('high-contrast', 'dark', True),
                                                  ('light-high-contrast', 'light', True)):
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
        assert process.returncode == 0
        if args.installed_bundle:
            assert releases.validate(bundle_name)[1] == bundle
            result['sealed_after_run'] = True
        assert all(row['contrast'] >= MIN_CONTRAST for screen in result['samples'].values()
                   for row in screen['samples'].values()), 'Control contrast below the sample threshold'
        result['passed'] = True
    except Exception as error:
        result.update(error=str(error), traceback=traceback.format_exc())
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
