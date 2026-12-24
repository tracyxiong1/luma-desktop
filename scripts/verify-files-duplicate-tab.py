#!/usr/bin/env python3
"""Verify Files tab copies through the toolbar and the compact Actions menu."""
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
from validation_files import invoke_file_action
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = runpy.run_path(str(ROOT/'scripts/verify-files-window-recovery.py'))
APP, HELPERS = WINDOWS['application'], WINDOWS['helpers']


@contextmanager
def desktop(run, session, remote_input):
    with ControlClient(session['runtime']) as control:
        remote = RemoteInput(session, run, control) if remote_input else None
        try:
            yield HELPERS.Desktop(run, session, control, remote)
        finally:
            if remote is not None:
                remote.close(control)


def exercise(base, remote_input, record, launch, verify_runtime):
    home, profile = base/'home', base/'profile'
    saved, branch, middle = home/'Saved', home/'Saved/Branch', home/'Middle'
    branch.mkdir(parents=True)
    middle.mkdir()
    for folder, names in ((saved, ('keep.txt', 'skip.txt', '.hidden')), (branch, ('draft.txt', 'paper.txt'))):
        for name in names:
            (folder/name).write_text(name+'\n')

    run = base/'original'

    def view():
        return APP.files_state(run).get('ui', {})

    def expect(paths, active):
        return APP.expect_tabs(run, paths, active)

    def expect_filter(query):
        wait(lambda: view().get('nameFilterText') == query, 'the active tab displays its expected filter')

    def set_filter(desk, query):
        desk.send('key', 'ctrl+f')
        wait(lambda: view().get('nameFilterInput', {}).get('focused'), 'the tab filter receives focus')
        desk.send('type', '--clearmodifiers', '--', query)
        desk.send('key', 'Return')
        wait(lambda: view().get('nameFilterText') == query and view().get('listingFocused'),
             'the tab filter applies and returns focus to the listing')

    def tab_box(index):
        return wait(lambda: next((entry['geometry'] for entry in view().get('tabTargets', [])
                                  if entry['index'] == index), None), 'a real tab pointer target')

    def open_context(desk, window, index, identity):
        button = tab_box(index)
        scale = desk.state()['outputs'][0]['scale']
        offset = window['geometry_offset']
        desk.send('mousemove', round((window['x'] - offset['x'] + button['x'] + button['width']/2)*scale),
                  round((window['y'] - offset['y'] + button['y'] + button['height']/2)*scale), 'click', 3)
        return wait(lambda: (menu := view().get('tabContext', {})).get('opened')
                    and menu['target'] == identity and menu['others']['focused'] and menu,
                    'the tab menu identifies the intended original tab')

    def resize(desk, width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width), str(height)], env=desk.env, check=True, timeout=5)

    options = dict(demo=False, remote=remote_input, extra_args=('--profile', 'release'))
    with launch(run, home, profile, **options) as (process, session):
        with desktop(run, session, remote_input) as desk:
            primary = desk.open_app('Files', APP.FILES)
            if verify_runtime:
                verify_runtime(session, primary['pid'])
            first = expect([home], 0)['tabs'][0]['id']
            output = desk.state()['outputs'][0]
            resize(desk, 320, 240)
            wait(lambda: view().get('shortBrowser') and view().get('fileActionsButton'), 'Files fits the short output')
            assert not view()['tabPicker'], 'a single tab has no picker to use in the short layout'
            invoke_file_action('duplicateCurrentTab', view,
                               lambda box: desk.click(WINDOWS['by_id'](desk.control, primary['id']), box),
                               lambda key: desk.send('key', key))
            compact_copy = expect([home, home], 1)
            assert compact_copy['tabs'][0]['id'] == first and compact_copy['tabs'][1]['id'] != first
            desk.send('key', 'ctrl+w')
            assert expect([home], 0)['tabs'][0]['id'] == first
            record('the compact Actions menu duplicates the only tab by keyboard and closing the copy keeps the original')
            resize(desk, output['width'], output['height'])
            wait(lambda: not view()['shortBrowser'] and view()['tabs']['height'] > 0, 'the regular tab strip returns')

            desk.send('key', 'ctrl+t')
            expect([home, home], 1)
            APP.navigate(desk, saved)
            expect([home, saved], 1)
            APP.navigate(desk, branch)
            expect([home, branch], 1)
            set_filter(desk, 'draft')
            desk.send('key', 'alt+Left')
            expect([home, saved], 1)
            desk.send('key', 'ctrl+h')
            wait(lambda: expect([home, saved], 1)['hidden'], 'the original tab shows hidden files')
            desk.send('key', 'ctrl+2')
            size = wait(lambda: next((column['geometry'] for column in view().get('sortColumns', [])
                                     if column['field'] == 1), None), 'the list shows the Size sort column')
            window = WINDOWS['by_id'](desk.control, primary['id'])
            desk.click(window, size)
            wait(lambda: APP.files_state(run, 1)['sort'] == 1, 'the original tab sorts by size')
            desk.click(window, size)
            wait(lambda: APP.files_state(run, 1)['descending'], 'the original tab sorts by descending size')
            set_filter(desk, 'keep')
            desk.send('key', 'Home')
            wait(lambda: APP.files_state(run, 1)['selected_rows'] == [0], 'the visible keep entry is selected')
            desk.send('key', 'ctrl+t')
            expect([home, saved, saved], 2)
            APP.navigate(desk, middle)
            before = expect([home, saved, middle], 2)
            original_id = before['tabs'][1]['id']

            window = WINDOWS['by_id'](desk.control, primary['id'])
            menu = open_context(desk, window, 1, original_id)
            assert expect([home, saved, middle], 2)['active'] == 2 and menu['duplicateEnabled']
            desk.click(window, menu['duplicate'])
            duplicate = expect([home, saved, saved, middle], 2)
            assert [duplicate['tabs'][i]['id'] for i in (0, 1, 3)] == [tab['id'] for tab in before['tabs']]
            assert duplicate['tabs'][2]['id'] not in {tab['id'] for tab in before['tabs']}
            assert duplicate['hidden'] and duplicate['selected_rows'] == [0]
            assert duplicate['sort'] == 1 and duplicate['descending']
            assert [row['name'] for row in duplicate['rows']] == ['keep.txt']
            wait(lambda: tab_box(2)['focused'] and view()['nameFilterText'] == 'keep' and view()['forward']['enabled'],
                 'the duplicate has focus, filter and forward history')
            assert [w['id'] for w in WINDOWS['windows'](desk.control)] == [primary['id']]
            record('a pointer duplicates the inactive tab beside its source with the same selection, settings and history')

            set_filter(desk, 'skip')
            desk.send('key', 'alt+Right')
            expect([home, saved, branch, middle], 2)
            wait(lambda: view()['nameFilterText'] == 'draft', 'the copy carries the previous forward visit filter')
            # Folder sort preferences follow the visited directory. Give the
            # child a distinct descending column before testing restoration.
            child = expect([home, saved, branch, middle], 2)
            assert child['sort'] == 0 and not child['descending']
            modified = wait(lambda: next((c['geometry'] for c in view()['sortColumns'] if c['field'] == 2), None),
                            'the Modified column is available in the child folder')
            desk.click(window, modified)
            wait(lambda: APP.files_state(run, 1)['sort'] == 2, 'child sorted by modification time')
            desk.click(window, modified)
            wait(lambda: APP.files_state(run, 1)['descending'], 'child sorted in descending order')
            set_filter(desk, 'paper')
            desk.send('key', 'alt+Left')
            expect([home, saved, saved, middle], 2)
            wait(lambda: view()['nameFilterText'] == 'skip', 'the duplicate remembers its edited back visit')
            desk.send('key', 'alt+Right')
            expect([home, saved, branch, middle], 2)
            wait(lambda: view()['nameFilterText'] == 'paper', 'the duplicate remembers its edited forward visit')
            desk.click(window, tab_box(1))
            origin = expect([home, saved, branch, middle], 1)
            assert origin['selected_rows'] == [0]
            expect_filter('keep')
            desk.send('key', 'alt+Right')
            expect([home, branch, branch, middle], 1)
            expect_filter('draft')
            desk.send('key', 'alt+Left')
            expect([home, saved, branch, middle], 1)
            desk.click(window, tab_box(2))
            expect([home, saved, branch, middle], 2)
            record('each tab keeps its own directory visit filters after the copy is edited and navigated')
            wait(lambda: APP.saved(profile/'state/applications.json', {APP.FILES_ID}), 'Files is registered for restore')
        APP.stop_core(process, session)

    run = base/'restored'
    with launch(run, home, profile, restore_apps=True, **options) as (_, session):
        with desktop(run, session, remote_input) as desk:
            expect([home, saved, branch, middle], 2)
            expect_filter('paper')
            restored = expect([home, saved, branch, middle], 2)
            assert [row['name'] for row in restored['rows']] == ['paper.txt']
            assert restored['sort'] == 2 and restored['descending']
            primary, = WINDOWS['windows'](desk.control)
            if verify_runtime:
                verify_runtime(session, primary['pid'])
            desk.click(primary, tab_box(1))
            expect([home, saved, branch, middle], 1)
            expect_filter('keep')
            origin = expect([home, saved, branch, middle], 1)
            assert [row['name'] for row in origin['rows']] == ['keep.txt']
            assert origin['selected_rows'] == [0] and origin['sort'] == 1 and origin['descending']
            record('Core restart restores both tabs at their separate directories with independent filters and selection')

            paths = [home, saved, branch, middle]
            for index in range(len(paths), 16):
                desk.send('key', 'ctrl+t')
                paths.append(saved)
                full = expect(paths, index)
            active = len(paths)-1
            primary = WINDOWS['by_id'](desk.control, primary['id'])
            menu = open_context(desk, primary, active, full['tabs'][active]['id'])
            assert not menu['duplicateEnabled']
            desk.send('key', 'Escape')
            wait(lambda: not view()['tabContext']['opened'] and tab_box(active)['focused'],
                 'leaving the full-strip menu restores focus to the original tab')
            assert expect(paths, active)['tabs'] == full['tabs']
            record('a full tab strip disables duplication without changing the active tab or its selection')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-duplicate-tab-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    product, manifest, launch, verify_runtime = ROOT, None, HELPERS.launch, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        product, manifest, launch = HELPERS.installed_launch(store, name)
        checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))

        def verify_runtime(session, pid):
            checks['verify_compositor'](session, product, manifest)
            checks['verify_qt'](pid, product, 'files/main.py')

    def sources():
        paths = ('files/main.py', 'files/Files.qml', 'files/tab_session.py')
        return {**{path: sha256((product/path).read_bytes()).hexdigest() for path in paths},
                str(Path(__file__).relative_to(ROOT)): sha256(Path(__file__).read_bytes()).hexdigest()}

    references = tuple(Path(path) for path in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock'))
    original = tuple(map(path_identity, references))
    result = dict(passed=False, checks=[], sources=sources(), remote_input=args.remote_input)
    if manifest:
        result['bundle'] = manifest

    def record(message):
        print(message, flush=True)
        result['checks'].append(message)

    try:
        exercise(base, args.remote_input, record, launch, verify_runtime)
        assert tuple(map(path_identity, references)) == original and result['sources'] == sources()
        if manifest:
            assert Releases(Path(store)).validate(name) == (product, manifest)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
