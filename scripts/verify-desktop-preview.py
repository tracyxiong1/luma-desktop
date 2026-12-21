#!/usr/bin/env python3
"""Check the README preview in an isolated desktop."""
import argparse
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation_remote import RemoteInput
from profile_record import read_private_json
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--remote", action="store_true")
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='desktop-preview-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    with tempfile.TemporaryDirectory(dir=base) as home:
        with SESSION['launch'](run, Path(home), None, demo=False, remote=args.remote,
                               extra_args=['--desktop-preview']) as (_, session):
            assert session['session_profile'] is None
            config = run/'config/luma'
            appearance = read_private_json(config/'appearance.json', 4096)
            assert all(appearance[k] for k in ('translucent_menu_bar', 'translucent_dock',
                                                'translucent_popups', 'application_blur', 'dock_magnification'))
            pins = read_private_json(config/'dock-pins.json', 4096)['entries']
            assert pins[0] == 'org.luma.Files.desktop' and pins[-1] == 'org.luma.Settings.desktop'

            def ready():
                state = SESSION['read'](run/'shell-state.json')
                ui = state.get('switcher_ui', {})
                return (ui.get('dock_magnification') and
                        [row['desktop_id'] for row in ui['dock_buttons']] == pins and
                        not any(w['role'] == 'application' for w in state['state']['windows']))

            wait(ready, 'first-run Dock without demo windows')

            def painted(image):
                w, h = image.size
                bar = image.crop((0, 0, 120, 28)).convert('L')
                dock = image.crop((w//2-120, h-76, w//2+120, h-12)).convert('L')
                coast = image.crop((0, 28, w, h-82)).convert('L')
                if all(high-low > 100 for low, high in (area.getextrema() for area in (bar, dock, coast))):
                    return image

            if args.remote:
                strip = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control)
                    try:
                        size = remote.handshake
                        frame = wait(lambda: painted(strip(remote, 0, size['width'], size['height'])),
                                     'desktop visible over RFB')
                    finally:
                        remote.close(control)
            else:
                frame = wait(lambda: painted(capture(session['display'], session['xauthority'], None,
                                                     session['host_window'])), 'desktop visible locally')
            frame.save(base/'desktop.png')


if __name__ == '__main__':
    main()
