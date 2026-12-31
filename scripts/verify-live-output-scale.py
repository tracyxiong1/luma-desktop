#!/usr/bin/env python3
"""Exercise live secondary scale transactions through native System Settings."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('mixed_dpi_validation', ROOT/'scripts/verify-mixed-dpi.py')
mixed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mixed)
wallpaper = mixed.wallpaper
dual, helpers = mixed.dual, mixed.helpers
SETTINGS = 'org.luma.Settings'


def settings(desk):
    return helpers.read(desk.run/'display-settings.json')


def choose(desk, scale):
    draft = wait(lambda: ui if (ui := settings(desk)).get('model', {}).get('can_edit_virtual_scale') else None,
                 'actual scaling control is ready')
    assert not draft['model']['can_edit']
    desk.control_click('display-settings.json', SETTINGS, 'virtual_scale')
    wait(lambda: settings(desk).get('ui', {}).get('virtual_scale_popup'), 'actual scale menu opens')
    index = draft['model']['supported_scales'].index(scale)
    desk.send('key', 'Home', *['Down'] * index, 'Return')
    wait(lambda: settings(desk)['model']['draft']['scale'] == scale
         and not settings(desk)['ui']['virtual_scale_popup'], 'actual menu edits selected scale only')


def apply(desk, scale):
    desk.control_click('display-settings.json', SETTINGS, 'apply')
    return wait(lambda: modes if (modes := mixed.model(desk, 1920, 960, scale)) else None,
                'compositor applies only the secondary scale')


def settled(desk, scale):
    def ready():
        data = settings(desk)
        model = data.get('model', {})
        if not model.get('busy') and not model.get('dirty', True) and model['draft']['scale'] == scale:
            return data
    data = wait(ready, 'Settings sees the selected scale and presented layouts')
    if data['model'].get('confirming'):
        keep_preview(desk)
        data = wait(ready, 'Settings retains the selected scale')
    return data


def keep_preview(desk):
    wait(lambda: settings(desk)['ui'].get('confirmation_visible'), 'the display confirmation is visible')
    desk.control_click('display-settings.json', SETTINGS, 'keep_display')
    def confirmed():
        data = settings(desk)
        if not data['model']['confirming'] and data['model']['message'].startswith('Display settings applied.'):
            return data
    return wait(confirmed, 'the user keeps the displayed mode')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'live-output-scale-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    wallpaper.write_image(config/'wallpaper.png', mixed.LEFT)
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    wallpaper.write_image(config/f'wallpaper-output-{digest}.png', mixed.RIGHT)
    lease.close()

    sources = dual.workspace.sources()
    paths = ('scripts/verify-live-output-scale.py', 'scripts/verify-mixed-dpi.py', 'scripts/verify-dual-output.py',
             'scripts/verify-dual-wallpaper.py', 'scripts/verify-wallpaper.py', 'scripts/wallpaper.py',
             'scripts/capture.py', 'settings/Displays.qml', 'settings/main.py', 'shell/WallpaperWindow.qml')
    sources.update({path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    result = dict(passed=False, checks=[], source_sha256=sources)

    def record(name, **data):
        result['checks'].append(dict(name=name, passed=True, **data))
        print(name, flush=True)

    try:
        run = base/'native'
        with helpers.launch(run, home, profile, demo=False,
                            extra_args=[*wallpaper.DUAL, '--profile', args.profile]) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            report = dual.install_probe(base, profile, run)
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                desk.send('windowsize', '--sync', session['host_window'], 1920, 960)
                left, right = wait(lambda: mixed.model(desk, 1920, 960, 1.0), 'actual equal scale dual modes')
                backgrounds = wait(lambda: mixed.wallpaper_ids(desk, (left, right)),
                                   'both wallpapers match the starting modes')
                assert not left['virtual_scale_editable'] and right['virtual_scale_editable']
                for name, scale in ((left['name'], 2), ('missing-output', 2), (right['name'], 1.7)):
                    denial = control.request('configure_virtual_output_scale', output=name, scale=scale)
                    assert denial['status'] == 'rejected'
                assert mixed.model(desk, 1920, 960, 1.0)
                record('the output command rejects the primary, unknown output and unsupported scale')

                probe = desk.open_app('Output Probe', dual.APP)
                wait(lambda: (w := desk.window(dual.APP)) and w['active']
                     and probe['id'] in control.request('metrics')['presented_windows'],
                     'actual probe is active and presented before the drag')
                dual.drag(desk, probe, 1400, 650)
                original = wait(lambda: w if (w := desk.window(dual.APP)) and w['x'] > 960 and w['y'] > 480
                                else None, 'real probe is near the bottom right')
                desk.send('key', 'F11')
                wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
                     and dual.rect(w) == dual.rect(right), 'actual probe is fullscreen on the right')

                desk.open_app('System Settings', SETTINGS)
                choose(desk, 2.0)
                assert settings(desk)['model']['dirty'] and not settings(desk)['events']
                assert mixed.model(desk, 1920, 960, 1.0)
                desk.control_click('display-settings.json', SETTINGS, 'reset')
                assert not settled(desk, 1.0)['events']
                record('editing and Reset leave the running modes unchanged')

                choose(desk, 1.25)
                process = os.pidfd_open(original['pid'])
                try:
                    signal.pidfd_send_signal(process, signal.SIGSTOP)
                    try:
                        _, right = apply(desk, 1.25)
                        pending = wait(lambda: data if (data := settings(desk)).get('pending', {})
                                       and data['pending'].get('configuration_id') == right['configuration_id']
                                       else None, 'Settings waits on the accepted change')
                        assert pending['model']['busy'] and not pending['ui']['apply']['enabled']
                        assert desk.window(dual.APP)['layout_pending']
                    finally:
                        signal.pidfd_send_signal(process, signal.SIGCONT)
                finally:
                    os.close(process)
                settled(desk, 1.25)
                next_window = wait(lambda: w if (w := desk.window(dual.APP)) and not w['layout_pending']
                                   and dual.rect(w) == dual.rect(right) else None, 'resumed client commits the new fullscreen geometry')
                assert next_window['id'] == original['id']
                record('Apply waits for the paused fullscreen client to commit at 125 percent')

                choose(desk, 2.0)
                _, right = apply(desk, 2.0)
                settled(desk, 2.0)
                pixels = mixed.sample(desk, 'scaled-fullscreen', [(60, 60), (1890, 930)], [mixed.LEFT, dual.COLOR])
                record('200 percent keeps the fullscreen output and leaves the primary pixels intact', pixels=pixels)

                desk.send('mousemove', *mixed.physical(right, 81, 105, desk.window(dual.APP)), 'click', 1, 'key', 'F11')
                floated = wait(lambda: w if (w := desk.window(dual.APP)) and not w['fullscreen']
                               and not w['layout_pending'] else None, 'actual client returns to a right floating window')
                assert floated['x'] >= right['x'] and floated['y'] + floated['height'] <= right['height']
                assert floated['id'] == original['id']
                pixels = mixed.sample(desk, 'restored-wallpaper', [(60, 60), (980, 60)], [mixed.LEFT, mixed.RIGHT])
                wait(lambda: mixed.wallpaper_ids(desk, (left, right)) == backgrounds,
                     'the original wallpapers match the 1x and 2x modes after unfullscreen')
                record('restoring the oversized-positioned floating window keeps it reachable and shows both wallpapers',
                       rect=dual.rect(floated), pixels=pixels)

                identifier = desk.window(SETTINGS)['id']
                activate_window_menu(control, run, identifier, desk.send)
                choose(desk, 1.5)
                _, right = apply(desk, 1.5)
                settled(desk, 1.5)
                wait(lambda: mixed.wallpaper_ids(desk, (left, right)) == backgrounds,
                     'the same wallpapers follow the 150 percent secondary scale')
                before = wait(lambda: sample if (sample := helpers.read(report)).get('dpr') == 1.5
                              and not sample['fullscreen'] else None, 'real Qt receives the new preferred density')
                window = desk.window(dual.APP)
                # The compositor reports the outer rectangle. The Qt mouse
                # event is relative to the content inside the restored frame.
                left, top = before['content_origin']
                desk.send('mousemove', *mixed.physical(right, left + 95, top + 115, window), 'click', 1)
                position = wait(lambda: pos if (sample := helpers.read(report))['click_count'] > before['click_count']
                                and (pos := sample.get('click'))
                                and abs(pos[0] - 95) <= 1 and abs(pos[1] - 115) <= 1 else None,
                                'real pointer maps through the new live scale')
                record('150 percent updates the same client DPR and actual click coordinates',
                       click=position, content_origin=[left, top])

                activate_window_menu(control, run, identifier, desk.send)
                choose(desk, 1.0)
                modes = apply(desk, 1.0)
                final = settled(desk, 1.0)
                wait(lambda: mixed.wallpaper_ids(desk, modes) == backgrounds,
                     'both wallpapers return to their initial geometry and density')
                queued = [a['request'] for a in final['events'] if a['event'] == 'queued']
                accepted = [a['reply'] for a in final['events'] if a['event'] == 'reply']
                assert [row['scale'] for row in queued] == [1.25, 2.0, 1.5, 1.0]
                assert all(row['output'] == mixed.SECONDARY and 'width' not in row and 'height' not in row for row in queued)
                assert len(accepted) == 4 and all(row['status'] == 'accepted' for row in accepted)
                assert len({r['configuration_id'] for r in accepted}) == 4
                record('each Apply sends exactly one named scale request with a distinct acknowledgement')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
