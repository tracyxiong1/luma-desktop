#!/usr/bin/env python3
"""Move real Files tabs between windows and recover the resulting layout."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = runpy.run_path(str(ROOT/'scripts/verify-files-window-recovery.py'))
APP, HELPERS = WINDOWS['application'], WINDOWS['helpers']


@contextmanager
def desktop(run, session, control, remote_input):
    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        yield HELPERS.Desktop(run, session, control, remote)
    finally:
        if remote is not None:
            remote.close(control)


def tab_context_at(desk, window, index, identity, view):
    button = wait(lambda: next((entry['geometry'] for entry in view().get('tabTargets', [])
                                if entry['index'] == index), None), 'the tab has a visible pointer target')
    scale = desk.state()['outputs'][0]['scale']
    offset = window['geometry_offset']
    desk.send('mousemove', round((window['x'] - offset['x'] + button['x'] + button['width']/2)*scale),
              round((window['y'] - offset['y'] + button['y'] + button['height']/2)*scale), 'click', 3)
    return wait(lambda: (menu := view().get('tabContext', {})).get('opened') and menu['target'] == identity
                and menu['others']['focused'] and menu, 'the context menu targets the requested original tab')


def exercise(base, remote_input, record, results, launch, verify_runtime=None):
    home, profile = base/'home', base/'profile'
    saved, middle, branch = home/'Saved', home/'Middle', home/'Saved/Branch'
    branch.mkdir(parents=True)
    middle.mkdir()
    (saved/'keep.txt').write_text('moved selection\n')
    (saved/'skip.txt').write_text('filtered out\n')
    (saved/'.hidden').write_text('hidden item\n')
    record_path = profile/'state/files-tabs.json'
    flags = ('--profile', 'release')
    run = base/'original'
    windows = WINDOWS['windows']
    activate = WINDOWS['activate']

    def expect(paths, active, slot=1):
        return APP.expect_tabs(run, paths, active, slot=slot)

    def ui(slot=1):
        return APP.files_state(run, slot).get('ui', {})

    def opened_menu(identity):
        menu = ui().get('tabContext', {})
        return menu if menu.get('opened') and menu['target'] == identity and menu['others']['focused'] else None

    def new_window(desk, previous):
        return wait(lambda: next((w for w in windows(desk.control) if w['id'] not in previous), None),
                    'the moved tab maps a separate Files window')

    def expect_instance(control, identities):
        def matching():
            items = [item for item in windows(control) if item['id'] in identities]
            if (len(items) == len(identities) and all(item['application'] for item in items)
                    and len({(item['pid'], item['application']) for item in items}) == 1):
                return True

        wait(matching, 'each Files window belongs to the original registered application process')

    def saved_windows(paths_by_slot):
        def state():
            document = HELPERS.read(record_path)
            if document.get('version') != 5:
                return None
            saved_tabs = {window['slot']: [tab['history'][tab['position']] for tab in window['tabs']]
                          for window in document['windows']}
            return document if saved_tabs == {slot: list(map(str, paths)) for slot, paths in paths_by_slot.items()} else None

        return wait(state, 'the managed profile records exactly one copy of each moved tab')

    with launch(run, home, profile, demo=False, remote=remote_input, extra_args=flags) as (process, session):
        results['core'] = session['compositor_build']
        with ControlClient(session['runtime']) as control, desktop(run, session, control, remote_input) as desk:
            primary = desk.open_app('Files', APP.FILES)
            if verify_runtime is not None:
                verify_runtime(session, primary['pid'])
            desk.send('key', 'ctrl+t')
            expect([home, home], 1)
            APP.navigate(desk, saved)
            expect([home, saved], 1)
            APP.navigate(desk, branch)
            expect([home, branch], 1)
            desk.send('key', 'alt+Left')
            expect([home, saved], 1)
            desk.send('key', 'ctrl+h')
            wait(lambda: APP.files_state(run).get('hidden') and not APP.files_state(run)['busy'],
                 'the movable tab shows hidden files')
            desk.send('key', 'ctrl+f')
            wait(lambda: ui().get('nameFilterInput', {}).get('focused'), 'name filter receives focus')
            desk.send('type', '--clearmodifiers', '--', 'keep')
            desk.send('key', 'Return')
            wait(lambda: ui().get('nameFilterText') == 'keep' and ui().get('listingFocused'), 'the filter reaches the listing')
            desk.send('key', 'Home')
            wait(lambda: APP.files_state(run)['selected_rows'] == [0], 'the filtered item is selected')
            desk.send('key', 'ctrl+t')
            expect([home, saved, saved], 2)
            APP.navigate(desk, middle)
            before = expect([home, saved, middle], 2)

            window = WINDOWS['by_id'](control, primary['id'])
            menu = tab_context_at(desk, window, 1, before['tabs'][1]['id'], ui)
            assert APP.files_state(run)['path'] == str(middle)
            desk.click(window, menu['moveWindow'])
            second = new_window(desk, {primary['id']})
            after = expect([home, middle], 1)
            assert after['tabs'] == [before['tabs'][0], before['tabs'][2]]
            assert after['worker_pid'] == before['worker_pid'] and after['generation'] == before['generation']
            assert not ui()['reopenTab'], 'moving a tab cannot add it to the source close history'
            moved = expect([saved], 0, slot=2)
            assert moved['hidden'] and moved['selected_rows'] == [0]
            assert [item['name'] for item in moved['rows']] == ['keep.txt']
            wait(lambda: ui(2).get('nameFilterText') == 'keep' and ui(2).get('forward', {}).get('enabled'),
                 'the separate window keeps the filter and forward history')
            expect_instance(control, {primary['id'], second['id']})
            document = saved_windows({1: [home, middle], 2: [saved]})
            assert next(window for window in document['windows'] if window['slot'] == 2)['tabs'][0]['history'] == list(map(str, (home, saved, branch)))
            record('the inactive filtered tab moves by pointer with selection and history while the source keeps its live reader')

            activate(desk, primary)
            subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), '320', '240'],
                           env=desk.env, check=True, timeout=5)
            picker = wait(lambda: ui().get('tabPicker') if ui().get('shortBrowser') else None,
                          'the resized source shows the compact Tabs picker')
            desk.click(WINDOWS['by_id'](control, primary['id']), picker)
            wait(lambda: ui().get('tabMenuOpened') and ui()['tabChoices'][1]['geometry']['focused'],
                 'the current source tab is focused in the compact picker')
            desk.send('key', 'shift+F10')
            wait(lambda: opened_menu(after['tabs'][1]['id']), 'the compact picker opens the same tab menu')
            desk.send('key', 'End')
            wait(lambda: ui()['tabContext']['moveWindow']['focused'], 'Move Tab to New Window can be reached by keyboard')
            desk.send('key', 'Return')
            third = new_window(desk, {primary['id'], second['id']})
            expect([middle], 0, slot=3)
            assert expect([home], 0)['tabs'][0]['id'] == before['tabs'][0]['id']
            expect([saved], 0, slot=2)
            expect_instance(control, {primary['id'], second['id'], third['id']})
            final = saved_windows({1: [home], 2: [saved], 3: [middle]})
            record('the compact picker moves the current tab by keyboard and the source opens its surviving neighbor')

            wait(lambda: APP.saved(profile/'state/applications.json', {APP.FILES_ID}), 'the application restore intent is saved')
        APP.stop_core(process, session)

    run = base/'restored'
    with launch(run, home, profile, demo=False, remote=remote_input, restore_apps=True,
                extra_args=flags) as (_, session):
        with ControlClient(session['runtime']) as control, desktop(run, session, control, remote_input) as desk:
            wait(lambda: len(windows(control)) == 3, 'all three Files windows restore from the managed profile')
            assert len({w['pid'] for w in windows(control)}) == 1
            if verify_runtime is not None:
                verify_runtime(session, windows(control)[0]['pid'])
            expect([home], 0)
            expect([middle], 0, slot=3)
            restored = expect([saved], 0, slot=2)
            assert restored['hidden'] and [restored['rows'][i]['name'] for i in restored['selected_rows']] == ['keep.txt']
            assert saved_windows({1: [home], 2: [saved], 3: [middle]}) == final
            record('Core recovery restores both moved tabs in their own windows with no duplicate source entries')

            primary = next(w for w in windows(control) if w['title'] == f'{home.name} — Files')
            activate(desk, primary)
            desk.send('key', 'ctrl+t')
            original = expect([home, home], 1)
            for slot in range(4, 9):
                WINDOWS['new_window'](desk)
                expect([home], 0, slot=slot)
            activate(desk, primary)
            paths = {1: [home, home], 2: [saved], 3: [middle], **{slot: [home] for slot in range(4, 9)}}
            before_limit = saved_windows(paths)
            existing_ids = {w['id'] for w in windows(control)}
            window = WINDOWS['by_id'](control, primary['id'])
            menu = tab_context_at(desk, window, 1, original['tabs'][1]['id'], ui)
            desk.click(window, menu['moveWindow'])
            wait(lambda: APP.files_state(run).get('error') == 'You can have up to 8 Files windows.',
                 'the ninth window reports the normal window limit')
            assert expect([home, home], 1)['tabs'] == original['tabs']
            assert {w['id'] for w in windows(control)} == existing_ids and saved_windows(paths) == before_limit
            record('a full window set rejects the move and keeps the source tabs and profile intact')


def exercise_existing(base, remote_input, record, results, launch, verify_runtime):
    home, profile = base/'home', base/'profile'
    saved, branch, inbox, middle = home/'Saved', home/'Saved/Branch', home/'Inbox', home/'Middle'
    branch.mkdir(parents=True)
    inbox.mkdir()
    middle.mkdir()
    for folder, name in ((saved, 'keep.txt'), (saved, 'ignore.txt'), (inbox, 'message.txt')):
        (folder/name).touch()
    run = base/'original'
    flags = ('--profile', 'release')
    activate, windows, by_id = (WINDOWS[key] for key in ('activate', 'windows', 'by_id'))

    def expect(paths, active, slot=1):
        return APP.expect_tabs(run, paths, active, slot=slot)

    def ui(slot=1):
        return APP.files_state(run, slot).get('ui', {})

    def chosen_destination():
        menu = ui().get('tabMoveTargets', {})
        if menu.get('opened'):
            return next((item for item in menu['entries'] if item['slot'] == 2 and item['geometry']), None)

    def open_destinations(desk, window, index, identity):
        menu = tab_context_at(desk, window, index, identity, ui)
        desk.click(window, menu['moveExisting'])
        return wait(chosen_destination, 'the existing-window menu lists the actual destination')

    with launch(run, home, profile, demo=False, remote=remote_input, extra_args=flags) as (process, session):
        results['core'] = session['compositor_build']
        with ControlClient(session['runtime']) as control, desktop(run, session, control, remote_input) as desk:
            primary = desk.open_app('Files', APP.FILES)
            if verify_runtime:
                verify_runtime(session, primary['pid'])
            desk.send('key', 'ctrl+t')
            expect([home, home], 1)
            APP.navigate(desk, saved)
            expect([home, saved], 1)
            APP.navigate(desk, branch)
            expect([home, branch], 1)
            desk.send('key', 'alt+Left')
            expect([home, saved], 1)
            desk.send('key', 'ctrl+f')
            wait(lambda: ui().get('nameFilterInput', {}).get('focused'), 'the original filter editor receives focus')
            desk.send('type', '--clearmodifiers', '--', 'keep')
            desk.send('key', 'Return')
            wait(lambda: ui().get('nameFilterText') == 'keep' and ui().get('listingFocused'), 'the filter reaches the listing')
            desk.send('key', 'Home')
            wait(lambda: APP.files_state(run)['selected_rows'] == [0], 'the filtered file is selected')
            desk.send('key', 'ctrl+shift+Tab')
            before = expect([home, saved], 0)
            second = WINDOWS['new_window'](desk)
            APP.navigate(desk, inbox, slot=2)
            expect([inbox], 0, slot=2)
            desk.send('key', 'Home')
            wait(lambda: APP.files_state(run, 2)['selected_rows'] == [0], 'the destination has its own selection')
            activate(desk, primary)
            window = by_id(control, primary['id'])
            inbox_before = expect([inbox], 0, slot=2)
            target = open_destinations(desk, window, 1, before['tabs'][1]['id'])
            assert target['path'] == str(inbox)
            desk.click(window, target['geometry'])
            after = expect([home], 0)
            moved = expect([inbox, saved], 0, slot=2)
            for original, current in ((before, after), (inbox_before, moved)):
                assert current['worker_pid'] == original['worker_pid'] and current['generation'] == original['generation']
                assert current['tabs'][0] == original['tabs'][0]
            assert moved['selected_rows'] == [0] and not ui()['reopenTab']
            assert {window['id'] for window in windows(control)} == {primary['id'], second['id']}
            record('the pointer moves an inactive tab into the chosen existing window without replacing either active reader')

            activate(desk, second)
            desk.send('key', 'ctrl+Tab')
            destination = expect([inbox, saved], 1, slot=2)
            assert destination['selected_rows'] == [0] and [row['name'] for row in destination['rows']] == ['keep.txt']
            wait(lambda: ui(2).get('nameFilterText') == 'keep', 'the moved tab keeps its filter')
            desk.send('key', 'alt+Right')
            expect([inbox, branch], 1, slot=2)
            desk.send('key', 'alt+Left')
            expect([inbox, saved], 1, slot=2)
            desk.send('key', 'ctrl+shift+Tab')
            expect([inbox, saved], 0, slot=2)
            for count in range(3, 17):
                desk.send('key', 'ctrl+t')
                expect([inbox, saved, *([inbox] * (count - 2))], count - 1, slot=2)
            full = expect([inbox, saved, *([inbox] * 14)], 15, slot=2)

            activate(desk, primary)
            desk.send('key', 'ctrl+t')
            expect([home, home], 1)
            APP.navigate(desk, middle)
            pending = expect([home, middle], 1)
            middle_id = pending['tabs'][1]['id']
            target = open_destinations(desk, by_id(control, primary['id']), 1, middle_id)
            assert not target['geometry']['enabled']
            desk.send('key', 'Escape')
            wait(lambda: not ui()['tabMoveTargets']['opened'], 'the disabled destination menu is dismissed')
            assert expect([home, middle], 1)['tabs'] == pending['tabs']
            assert expect([inbox, saved, *([inbox] * 14)], 15, slot=2)['tabs'] == full['tabs']
            record('a full destination is disabled and dismissing the menu leaves both tab sets intact')

            activate(desk, second)
            for count in range(15, 1, -1):
                desk.send('key', 'ctrl+w')
                expect([inbox, saved, *([inbox] * (count - 2))], count - 1, slot=2)
            desk.send('key', 'ctrl+shift+Tab')
            expect([inbox, saved], 0, slot=2)
            activate(desk, primary)
            subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), '320', '240'],
                           env=desk.env, check=True, timeout=5)
            picker = wait(lambda: ui().get('tabPicker') if ui().get('shortBrowser') else None,
                          'the source has the compact Tabs picker')
            desk.click(by_id(control, primary['id']), picker)
            wait(lambda: ui()['tabMenuOpened'] and ui()['tabChoices'][1]['geometry']['focused'],
                 'the compact picker focuses the source tab')
            desk.send('key', 'shift+F10')
            wait(lambda: ui()['tabContext']['opened'] and ui()['tabContext']['target'] == middle_id,
                 'the compact tab menu matches the original tab')
            desk.send('key', 'End', 'Up')
            wait(lambda: ui()['tabContext']['moveExisting']['focused'], 'keyboard reaches the existing-window action')
            desk.send('key', 'Return')
            wait(lambda: (target := chosen_destination()) and target['geometry']['focused'],
                 'keyboard focuses the now available destination')
            desk.send('key', 'Return')
            expect([home], 0)
            expect([inbox, saved, middle], 0, slot=2)
            wait(lambda: ui()['listingFocused'], 'focus settles on the surviving tab in the short source')
            record('the compact keyboard picker moves a tab after capacity returns and focuses the surviving source listing')
            wait(lambda: APP.saved(profile/'state/applications.json', {APP.FILES_ID}), 'Files restore intent is saved')
        APP.stop_core(process, session)

    run = base/'restored'
    with launch(run, home, profile, demo=False, remote=remote_input, restore_apps=True,
                extra_args=flags) as (_, session):
        with ControlClient(session['runtime']) as control, desktop(run, session, control, remote_input) as desk:
            expect([home], 0)
            expect([inbox, saved, middle], 0, slot=2)
            restored = windows(control)
            assert len(restored) == 2
            if verify_runtime:
                verify_runtime(session, restored[0]['pid'])
            destination = next(window for window in restored if window['title'] == 'Inbox — Files')
            activate(desk, destination)
            desk.send('key', 'ctrl+Tab')
            after = expect([inbox, saved, middle], 1, slot=2)
            assert after['selected_rows'] == [0] and [row['name'] for row in after['rows']] == ['keep.txt']
            record('Core restart restores each moved tab only in its destination and retains its saved filter and selection')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--existing-window', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    prefix = 'files-move-existing-tab-' if args.existing_window else 'files-move-tab-'
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
    print(base, flush=True)
    paths = ('files/main.py', 'files/Files.qml', 'files/tab_session.py')
    verifier = 'scripts/verify-files-move-tab.py'
    product, launch, manifest, verify_runtime = ROOT, HELPERS.launch, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        product, manifest, launch = HELPERS.installed_launch(store, name)
        checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))

        def verify_runtime(session, pid):
            checks['verify_compositor'](session, product, manifest)
            checks['verify_qt'](pid, product, 'files/main.py')

    def hashes():
        return {**{path: sha256((product/path).read_bytes()).hexdigest() for path in paths},
                verifier: sha256((ROOT/verifier).read_bytes()).hexdigest()}

    reference = lambda: [path_identity(Path(name)) for name in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
    before = reference()
    results = dict(passed=False, checks=[], sources=hashes(), remote_input=args.remote_input)
    if manifest is not None:
        results['bundle'] = manifest

    def record(name):
        print(name, flush=True)
        results['checks'].append(name)

    try:
        verify = exercise_existing if args.existing_window else exercise
        verify(base, args.remote_input, record, results, launch, verify_runtime)
        assert reference() == before and results['sources'] == hashes()
        if manifest is not None:
            assert Releases(Path(store)).validate(name) == (product, manifest)
            results['sealed_after_run'] = True
        results['passed'] = True
    except Exception:
        results['error'] = traceback.format_exc()
        print(results['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(results, indent=2) + '\n')
    return 0 if results['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
