#!/usr/bin/env python3
"""Exercise independent Files windows and reopen their tabs after Core loss."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_content import FIELDS, current_identity
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('application_validation', ROOT/'scripts/verify-application-recovery.py')
application = importlib.util.module_from_spec(spec)
spec.loader.exec_module(application)
helpers, placement = application.helpers, application.placement
FILES, FILES_ID = application.FILES, application.FILES_ID


def sources():
    paths = (Path(__file__), ROOT/'scripts/output_observer.py')
    return application.sources() | {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                    for path in paths}


def windows(control):
    return application.windows(control, FILES)


def by_id(control, window_id):
    return next((window for window in windows(control) if window['id'] == window_id), None)


def activate(desk, window):
    activate_window_menu(desk.control, desk.run, window['id'], desk.send)


def new_window(desk):
    ids = {window['id'] for window in windows(desk.control)}
    desk.send('key', 'ctrl+n')
    return wait(lambda: next((window for window in windows(desk.control) if window['id'] not in ids), None),
                'new independently mapped Files window')


def close_window(desk, window, slot):
    button = wait(lambda: application.files_state(desk.run, slot).get('ui', {}).get('chrome', {}).get('close'),
                  'real close button for the selected Files window')
    desk.click(window, button)
    wait(lambda: not any(w['id'] == window['id'] for w in windows(desk.control)), 'selected Files window withdrawn')


def saved_slot(desk, path, slot, predicate):
    def committed():
        file = helpers.read(path).get('files_windows', {}).get(str(slot))
        status = desk.state()['window_placement_storage']
        return file if file and status['status'] == 'saved' and predicate(file['placement']) else None
    return wait(committed, f'confirmed Files placement for slot {slot}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    flags = ('--profile', parser.parse_args().profile)
    base = ROOT/'.local/verification'/f'files-window-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    first, second, third, extra = (home/name for name in ('Alpha', 'Beta', 'Gamma', 'Extra'))
    for folder in (first, second, third, extra):
        folder.mkdir()
        (folder/(folder.name+'.txt')).write_text('real test file\n')
    record_path = profile/'state/files-tabs.json'
    intent = profile/'state/applications.json'
    placement_path = profile/'state/window-placements.json'
    references = lambda: [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
    original_references = references()
    client = ROOT/'.local/files-placement/libfiles-placement.so'
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[],
                  placement_client_sha256=hashlib.sha256(client.read_bytes()).hexdigest())

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, demo=False, extra_args=flags) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                primary = desk.open_app('Files', FILES)
                activate(desk, primary)
                desk.send('key', 'ctrl+t')
                application.expect_tabs(run, [home, home], 1)
                application.navigate(desk, first)
                application.expect_tabs(run, [home, first], 1)

                middle = new_window(desk)
                activate(desk, middle)
                application.expect_tabs(run, [first], 0, slot=2)
                application.navigate(desk, second, slot=2)
                application.expect_tabs(run, [second], 0, slot=2)

                last = new_window(desk)
                activate(desk, last)
                application.expect_tabs(run, [second], 0, slot=3)
                application.navigate(desk, third, slot=3)
                application.expect_tabs(run, [third], 0, slot=3)
                desk.send('key', 'ctrl+t')
                application.expect_tabs(run, [third, third], 1, slot=3)
                application.navigate(desk, extra, slot=3)
                application.expect_tabs(run, [third, extra], 1, slot=3)
                desk.send('key', 'ctrl+shift+Tab')
                application.expect_tabs(run, [third, extra], 0, slot=3)
                assert len({w['application'] for w in windows(control)}) == 1
                assert len({w['pid'] for w in windows(control)}) == 1
                record('actual New Window opens three independently navigable windows in one managed application')

                activate(desk, middle)
                close_window(desk, middle, 2)
                identity = helpers.read(record_path)['windows'][-1]['identity']
                assert len(identity) == 32 and set(identity) <= set('0123456789abcdef')
                history = application.tab_history
                primary_tabs = application.tab_window(1, 1, history(home), history(home, first))
                third_tabs = application.tab_window(3, 0, history(second, third), history(third, extra), identity=identity)
                original_tabs = application.tab_record(primary_tabs, third_tabs)
                assert helpers.read(record_path) == original_tabs and record_path.stat().st_mode & 0o777 == 0o600
                old_second = saved_slot(desk, placement_path, 2, lambda p: p['workspace'] == 1)
                record('closing the middle window removes only its record and preserves both other tab lists')

                activate(desk, primary)
                drag = wait(lambda: placement.diagnostic(desk).get('chrome', {}).get('drag'), 'primary Files titlebar')
                primary = by_id(control, primary['id'])
                # The top edges of the two windows can align during a small vertical drag.
                placement.drag(desk, drag, 51, 0, window=primary)
                moved = wait(lambda: w if (w := by_id(control, primary['id']))
                             and w['x'] == primary['x']+51 and w['y'] == primary['y'] else None,
                             'primary window moves while a second Files window stays mapped')
                placement.saved(desk, placement_path, lambda p: p['x'] == moved['x'] and p['y'] == moved['y'])
                old_rect, old_pid, first_epoch = placement.rect(moved), moved['pid'], control.epoch

                activate(desk, last)
                last = by_id(control, last['id'])
                drag = wait(lambda: application.files_state(run, 3).get('ui', {}).get('chrome', {}).get('drag'),
                            'third Files titlebar')
                placement.drag(desk, drag, 27, 0, window=last)
                moved_last = wait(lambda: w if (w := by_id(control, last['id'])) and w['x'] == last['x'] + 27 else None,
                                  'third Files window moves independently')
                def resize_corner():
                    ui = application.files_state(run, 3).get('ui', {})
                    handle = next((h for h in ui.get('resizeFrame', {}).get('handles', [])
                                   if h['name'] == 'bottomRight'), None)
                    return dict(x=handle['x'], y=handle['y'], width=handle['w'], height=handle['h']) if handle else None
                placement.drag(desk, wait(resize_corner, 'third window resize handle'), -127, -76, window=moved_last)
                resized_last = wait(lambda: w if (w := by_id(control, last['id']))
                                    and w['width'] == moved_last['width'] - 127
                                    and w['height'] == moved_last['height'] - 76 else None,
                                    'third Files window commits a different size from the first')
                application.choose_desktop(desk, 'New Desktop')
                application.choose_desktop(desk, 'Switch to Desktop 1')
                activate(desk, resized_last)
                application.choose_desktop(desk, 'Send current window to Desktop 2')
                placed_last = saved_slot(desk, placement_path, 3, lambda p: p['workspace'] == 2
                                         and placement.rect(p) == placement.rect(resized_last))
                assert placed_last['identity'] == identity
                third_rect = placement.rect(placed_last['placement'])
                assert old_rect != third_rect
                assert by_id(control, moved['id'])['workspace'] == '1'
                record('the two Files windows save distinct rectangles and desktop memberships')
                wait(lambda: application.saved(intent, {FILES_ID}), 'Core confirms Files application intent')
                application.stop_core(process, session)
        assert helpers.read(record_path) == original_tabs

        run = base/'plain'
        with helpers.launch(run, home, profile, demo=False, extra_args=flags) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                wait(lambda: application.restore_state(run).get('saved') == [FILES_ID], 'Files recovery intent loads')
                assert not windows(control)
        assert helpers.read(record_path) == original_tabs
        record('ordinary session opening preserves the multi-window record until a user opens Files')

        run = base/'remote'
        with helpers.launch(run, home, profile, demo=False, remote=True, restore_apps=True,
                            extra_args=flags) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert first_epoch != control.epoch
                def restored_windows():
                    visible = windows(control)
                    result['last_seen_restored_windows'] = [
                        {key: w[key] for key in ('title', 'application', 'pid', 'workspace', 'x', 'y', 'width', 'height')}
                        for w in visible]
                    items = {w['title']: w for w in visible}
                    if set(items) == {'Alpha — Files', 'Gamma — Files'}:
                        primary, third = items['Alpha — Files'], items['Gamma — Files']
                        if primary['application'] is not None and primary['application'] == third['application']:
                            return primary, third
                primary, last = wait(restored_windows, 'two reconstructed actual Files windows')
                assert primary['application'] == last['application'] and primary['pid'] == last['pid'] != old_pid
                assert placement.rect(primary) == old_rect and primary['workspace'] == '1'
                assert placement.rect(last) == third_rect and last['workspace'] == '2'
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                for slot, active, paths, expected in ((1, 1, [home, first], 'Alpha.txt'),
                                                       (3, 0, [third, extra], 'Gamma.txt')):
                    state = application.expect_tabs(run, paths, active, slot=slot)
                    assert state['window_slot'] == slot and [r['name'] for r in state['rows']] == [expected]
                record('before client input, authenticated recovery reopens both Files windows with their own rectangles, desktops and listings')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    activate(desk, last)
                    desk.send('key', 'ctrl+Tab')
                    state = application.expect_tabs(run, [third, extra], 1, slot=3)
                    assert [r['name'] for r in state['rows']] == ['Extra.txt']
                    row = wait(lambda: next((row['geometry'] for row in application.files_state(run, 3)
                                             .get('ui', {}).get('visibleRows', []) if row['name'] == 'Extra.txt'), None),
                               'the real Extra.txt row is reachable in the restored Files window')
                    desk.click(by_id(control, last['id']), row)
                    wait(lambda: application.files_state(run, 3)['selected_rows'] == [0], 'Extra.txt is selected')
                    desk.send('key', 'alt+Left')
                    assert [r['name'] for r in application.expect_tabs(run, [third, third], 1, slot=3)['rows']] == ['Gamma.txt']
                    desk.send('key', 'alt+Right')
                    state = application.expect_tabs(run, [third, extra], 1, slot=3)
                    assert state['selected_rows'] == [0] and state['selected'] == 0
                    application.expect_tabs(run, [home, first], 1)
                    third_tabs['active'] = 1
                    entry = dict(name='Extra.txt', identity=dict(zip(FIELDS, current_identity((extra/'Extra.txt').stat()))))
                    third_tabs['tabs'][1]['view'] = dict(hidden=False, sort=0, descending=False,
                                                         selection=dict(items=[entry], focus=entry, anchor=entry))
                    wait(lambda: helpers.read(record_path) == application.tab_record(primary_tabs, third_tabs),
                         'the restored selection and both tab histories are saved')
                    record('remote tab switching and history traversal leave the other window and tab histories intact')

                    reused = new_window(desk)
                    application.expect_tabs(run, [extra], 0, slot=2)
                    new_second = saved_slot(desk, placement_path, 2, lambda p: p['workspace'] == 2)
                    assert reused['workspace'] == '2' and new_second['identity'] != old_second['identity']
                    assert placement.rect(reused) == placement.rect(new_second['placement'])
                    activate(desk, reused)
                    close_window(desk, reused, 2)
                    record('reusing a closed secondary slot keeps the new window on its current desktop')

                    activate(desk, primary)
                    close_window(desk, primary, 1)
                    assert helpers.read(record_path) == application.tab_record(third_tabs)
                    assert application.saved(intent, {FILES_ID})
                    remaining_pid = last['pid']
                    remote_epoch = control.epoch
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'survivor'
        with helpers.launch(run, home, profile, demo=False, restore_apps=True, extra_args=flags) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                survivor = wait(lambda: next(iter(windows(control)), None), 'single surviving recovered Files window')
                assert control.epoch != remote_epoch and survivor['pid'] != remaining_pid
                assert len(windows(control)) == 1 and survivor['title'] == 'Extra — Files'
                assert survivor['workspace'] == '2' and placement.rect(survivor) == third_rect
                application.expect_tabs(run, [third, extra], 1, slot=3)
                assert helpers.read(record_path) == application.tab_record(third_tabs)
                record('after closing the original primary, the remaining window retains its own rectangle and desktop')

                activate(desk, survivor)
                extra_window = new_window(desk)
                application.expect_tabs(run, [extra], 0)
                assert extra_window['workspace'] == '2' and placement.rect(extra_window) != old_rect
                fresh = saved_slot(desk, placement_path, 1, lambda p: p['workspace'] == 2)
                assert fresh['identity'] and fresh['identity'] != identity
                record('a new Files window reusing slot 1 receives fresh geometry and keeps the current desktop')
                activate(desk, extra_window)
                desk.send('key', 'ctrl+q')
                wait(lambda: not windows(control) and application.saved(intent, set()), 'Quit withdraws all Files windows')
                assert helpers.read(record_path) == application.tab_record()
                record('real Quit closes the two remaining windows and clears their recovery state')

        assert len(set(result['core_builds'])) == 1 and references() == original_references
        assert sources() == result['source_sha256']
        assert hashlib.sha256(client.read_bytes()).hexdigest() == result['placement_client_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
