#!/usr/bin/env python3
"""Preserve minimized Windows across Core loss and reopen them through Dock."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('layout_recovery', ROOT/'scripts/verify-window-layout-recovery.py')
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)
application, files, helpers = layout.application, layout.files, layout.helpers
SETTINGS = 'org.luma.Settings'


def sources():
    return layout.sources() | {
        str(Path(__file__).relative_to(ROOT)): hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def by_settings(control):
    return next(iter(application.windows(control, SETTINGS)), None)


def settings_record(path):
    return helpers.read(path).get('windows', {}).get('settings', {})


def durable(desk, record, minimized):
    def matches():
        value = record()
        return value if (value and value.get('minimized', False) is minimized
                         and desk.state()['window_placement_storage']['status'] == 'saved') else None
    return wait(matches, f'durable minimized={minimized} placement')


def main():
    base = ROOT/'.local/verification'/f'window-minimization-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    keep, later = home/'Keep', home/'Later'
    for folder in (keep, later):
        folder.mkdir()
        (folder/'marker.txt').write_text(folder.name+' contents\n')
    path = profile/'state/window-placements.json'
    intent = profile/'state/applications.json'
    tiled = dict(base={'tiled': 'left'}, fullscreen=False)
    reference_paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_refs = [path_identity(p) for p in reference_paths]
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                primary = desk.open_app('Files', files.FILES)
                files.activate(desk, primary)
                application.navigate(desk, keep)
                application.expect_tabs(run, [keep], 0)
                second = files.new_window(desk)
                files.activate(desk, second)
                application.navigate(desk, later, slot=2)
                application.expect_tabs(run, [later], 0, slot=2)
                floating = files.placement.rect(files.by_id(control, second['id']))
                layout.action(desk, second, 'tile_left')
                before = layout.mode(desk, second['id'], tile='left')
                tile_rect = files.placement.rect(before)
                layout.checkpoint(desk, path, 2, tiled)
                application.choose_desktop(desk, 'New Desktop')
                application.choose_desktop(desk, 'Switch to Desktop 1')
                files.activate(desk, second)
                application.choose_desktop(desk, 'Send current window to Desktop 2')
                files.activate(desk, second)
                layout.action(desk, second, 'minimize')
                wait(lambda: files.by_id(control, second['id']).get('minimized'), 'actual tiled window minimizes')
                placed = durable(desk, lambda: layout.layout_record(path, 2), True)
                assert placed['layout'] == tiled and placed['workspace'] == 2
                assert files.placement.rect(placed) == floating
                assert not files.by_id(control, primary['id'])['minimized']
                record('real Dock minimization checkpoints only the selected tiled Files window and preserves its floating rectangle')

                application.choose_desktop(desk, 'Switch to Desktop 1')
                settings = desk.open_app('System Settings', SETTINGS)
                assert not settings_record(path)
                minimize = wait(lambda: helpers.read(run/'display-settings.json').get('ui', {}).get('chrome', {}).get('minimize'),
                                'actual Settings native minimize button')
                desk.click(settings, minimize)
                wait(lambda: by_settings(control) and by_settings(control)['minimized'], 'native Settings titlebar minimizes')
                settings_rect = files.placement.rect(settings)
                assert files.placement.rect(durable(desk, lambda: settings_record(path), True)) == settings_rect
                assert helpers.read(path)['version'] == 3
                wait(lambda: application.saved(intent, {files.FILES_ID, SETTINGS+'.desktop'}),
                     'both applications remain eligible while minimized')
                record('native Settings minimize creates its first placement and keeps a fully minimized application in the saved set')
                old_epoch = control.epoch
                application.stop_core(process, session)
        saved = helpers.read(path)

        plain = base/'plain-profile'
        shutil.copytree(profile, plain)
        run = base/'plain'
        with helpers.launch(run, home, plain, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                settings = desk.open_app('System Settings', SETTINGS)
                assert settings['visible'] and not settings['minimized'] and files.placement.rect(settings) == settings_rect
                assert helpers.read(plain/'state'/path.name) == saved
                record('manual opening remains visible and uses the original floating rectangle')

        run = base/'remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                desk = helpers.Desktop(run, session, control, remote=True)
                primary = wait(lambda: layout.by_folder(control, 'Keep'), 'visible sibling restores')
                second = wait(lambda: layout.by_folder(control, 'Later'), 'minimized Files sibling restores')
                settings = wait(lambda: by_settings(control), 'minimized standalone Settings restores')
                second = layout.mode(desk, second['id'], tile='left', geometry=tile_rect)
                for hidden in (second, settings):
                    assert hidden['minimized'] and not hidden['visible'] and not hidden['active']
                wait(lambda: (shown if primary['id'] in (shown := control.request('metrics')['presented_windows']) else None),
                     'actual frame presents the visible sibling')
                assert second['id'] not in control.request('metrics')['presented_windows']
                assert settings['id'] not in control.request('metrics')['presented_windows']
                assert second['workspace'] == '2' and settings['workspace'] == '1'
                assert not desk.state()['launch_intents']['recent'] and helpers.read(path) == saved
                record('authenticated recovery retains both hidden windows and excludes them from actual presentation before input')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    files.activate(desk, settings)
                    shown = wait(lambda: w if (w := by_settings(control)) and w['active'] and w['visible'] else None,
                                 'real Dock action restores minimized Settings')
                    assert not shown['minimized'] and files.placement.rect(shown) == settings_rect
                    durable(desk, lambda: settings_record(path), False)
                    files.activate(desk, second)
                    visible = layout.mode(desk, second['id'], tile='left', geometry=tile_rect)
                    assert visible['active'] and visible['visible'] and not visible['minimized'] and visible['workspace'] == '2'
                    placed = durable(desk, lambda: layout.layout_record(path, 2), False)
                    assert placed['layout'] == tiled and files.placement.rect(placed) == floating
                    state = application.expect_tabs(run, [later], 0, slot=2)
                    assert [row['name'] for row in state['rows']] == ['marker.txt']
                    record('actual remote Dock restoration preserves Settings geometry and brings Files to its original tile and desktop')
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'after-dock'
        with helpers.launch(run, home, profile, restore_apps=True, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                second = wait(lambda: layout.by_folder(control, 'Later'), 'restored Files after Dock use')
                settings = wait(lambda: by_settings(control), 'restored Settings after Dock use')
                assert not settings['minimized']
                second = layout.mode(desk, second['id'], tile='left', geometry=tile_rect)
                assert second['visible'] and not second['minimized']
                layout.action(desk, second, 'untile')
                layout.mode(desk, second['id'], geometry=floating)
                assert durable(desk, lambda: layout.layout_record(path, 2), False).get('layout') is None
                record('another Core failure preserves the cleared minimized state and untile restores the original rectangle')

        assert len(set(result['core_builds'])) == 1 and sources() == result['source_sha256']
        assert [path_identity(p) for p in reference_paths] == original_refs
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
