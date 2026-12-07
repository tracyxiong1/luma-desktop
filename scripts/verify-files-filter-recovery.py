#!/usr/bin/env python3
"""Check real Files name filters across a managed session restart."""
import argparse
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
import tempfile
import traceback
from unittest.mock import patch

from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'files'))
import tab_session

WINDOWS = runpy.run_path(str(ROOT/'scripts/verify-files-window-recovery.py'))
APP, HELPERS = WINDOWS['application'], WINDOWS['helpers']


def checkpoint_fault(directory, record):
    directory.mkdir()
    path = directory/'files-tabs.json'
    filters = directory/'files-tab-filters.json'
    session = tab_session.TabSession(path, restore=False)
    for slot in (1, 2):
        session.identity(slot, legacy_primary=slot == 1)
    alpha = tab_session.TabState((str(directory/'Alpha'),), 0, name_filter='Report')
    beta = tab_session.TabState((str(directory/'Beta'),), 0, name_filter='Notes')
    session.update_windows({1: ((alpha,), 0), 2: ((beta,), 0)})
    old = path.read_bytes()

    def stop_before_main_record(target, value):
        if target == path:
            raise OSError('Injected stop before the main checkpoint is replaced')
        write_private_json(target, value)

    changed = replace(alpha, name_filter='Summary')
    with patch.object(tab_session, 'write_private_json', side_effect=stop_before_main_record):
        session.update_windows({1: ((beta,), 0), 2: ((changed,), 0)})
    assert path.read_bytes() == old and session.error
    restored = tab_session.TabSession(path, restore=True)
    assert restored.windows[1][0][0] == alpha and restored.windows[2][0][0] == beta
    session.save()
    restored = tab_session.TabSession(path, restore=True)
    assert restored.windows[1][0][0] == beta and restored.windows[2][0][0] == changed
    record('an interruption between both writes restores the old filters, and a retry restores the new layout and queries')

    record_before = path.read_bytes()
    write_private_json(filters, {'version': 1, 'checkpoints': {'invalid': {}}})
    malformed = filters.read_bytes()
    restored = tab_session.TabSession(path, restore=True)
    assert restored.windows[1][0][0] == replace(beta, name_filter='')
    assert restored.windows[2][0][0] == replace(changed, name_filter='')
    restored.save()
    assert restored.warning(1) and filters.read_bytes() == malformed and path.read_bytes() == record_before
    record('a malformed optional filter record leaves the v5 windows readable and both records intact')


@contextmanager
def connected(run, session, remote_input):
    with ControlClient(session['runtime']) as control:
        remote = RemoteInput(session, run, control) if remote_input else None
        try:
            yield HELPERS.Desktop(run, session, control, remote)
        finally:
            if remote is not None:
                remote.close(control)


def exercise(base, remote_input, record, launch, verify_runtime=None):
    home, profile = base/'home', base/'profile'
    alpha, beta, gamma = (home/name for name in ('Alpha', 'Beta', 'Gamma'))
    for folder, names in ((alpha, ('Report 1.txt', 'Report 2.txt', '.hidden')), (beta, ('Plain.txt',)),
                          (gamma, ('Note.txt', 'Other.txt'))):
        folder.mkdir(parents=True)
        for name in names:
            (folder/name).write_text(name+'\n')
    tabs = profile/'state/files-tabs.json'
    filters = profile/'state/files-tab-filters.json'
    legacy = APP.tab_record(APP.tab_window(1, 0, APP.tab_history(alpha), APP.tab_history(beta)),
                            APP.tab_window(2, 0, APP.tab_history(gamma), identity='1'*32))
    owner = SessionProfile(profile)
    try:
        write_private_json(tabs, legacy)
        write_private_json(profile/'state/applications.json', dict(version=1, applications=[APP.FILES_ID]))
    finally:
        owner.close()

    def state(slot):
        return APP.files_state(run, slot)

    def visible(desk, location):
        return wait(lambda: next((w for w in WINDOWS['windows'](desk.control)
                                  if w['title'] == f'{location.name} — Files'), None),
                    f'the Files window for {location.name} is restored')

    def view(slot, path, query, names):
        def matches():
            snap = state(slot)
            ui = snap.get('ui', {})
            if (snap.get('path') == str(path) and not snap['busy'] and ui.get('nameFilterText') == query
                    and [row['name'] for row in snap['rows']] == names):
                return snap
        return wait(matches, f'{path.name} has the expected filter and visible rows')

    def sync(queries):
        def committed():
            value = read_private_json(tabs, tab_session.MAX_RECORD_BYTES)
            key = tab_session.checkpoint_digest(value)
            try:
                saved = read_private_json(filters, tab_session.MAX_FILTER_RECORD_BYTES)
            except FileNotFoundError:
                return None
            return value if saved['checkpoints'].get(key) == queries else None
        return wait(committed, 'the queries match the durable v5 window and tab positions')

    def filter_names(desk, slot, query):
        desk.send('key', 'ctrl+f')
        wait(lambda: state(slot).get('ui', {}).get('nameFilterInput', {}).get('focused'), 'filter editor focus')
        desk.send('type', '--clearmodifiers', '--', query)
        desk.send('key', 'Return')
        wait(lambda: state(slot).get('ui', {}).get('listingFocused'), 'the file list receives focus')

    flags = dict(demo=False, remote=remote_input, restore_apps=True, extra_args=('--profile', 'release'))
    run = base/'before'
    with launch(run, home, profile, **flags) as (process, session):
        with connected(run, session, remote_input) as desk:
            primary, secondary = visible(desk, alpha), visible(desk, gamma)
            if verify_runtime:
                verify_runtime(session, primary['pid'])
            APP.expect_tabs(run, [alpha,beta], 0)
            APP.expect_tabs(run, [gamma], 0, slot=2)
            view(1, alpha, '', ['Report 1.txt','Report 2.txt'])
            assert not filters.exists()
            record('a profile written in the existing v5 format restores both windows before a filter is saved')

            WINDOWS['activate'](desk, primary)
            filter_names(desk, 1, 'Report')
            desk.send('key', 'ctrl+a')
            wait(lambda: len(state(1)['selected_rows']) == 2, 'both matching files are selected')
            desk.send('key', 'ctrl+Tab')
            APP.expect_tabs(run, [alpha,beta], 1)
            filter_names(desk, 1, 'Missing')
            view(1, beta, 'Missing', [])
            filter_names(desk, 1, 'Still absent')
            view(1, beta, 'Still absent', [])
            WINDOWS['activate'](desk, secondary)
            filter_names(desk, 2, 'Note')
            view(2, gamma, 'Note', ['Note.txt'])
            saved = sync({'1':['Report','Still absent'],'2':['Note']})
            assert saved['version'] == 5 and all(set(tab) <= {'history','position','view'}
                                                for window in saved['windows'] for tab in window['tabs'])
            assert filters.stat().st_mode & 0o777 == 0o600
            record('distinct filters in two tabs and another window save privately, including an edit with no changed rows')
        APP.stop_core(process, session)

    replacement = base/'replacement.txt'
    replacement.write_text('different file identity\n')
    replacement.replace(alpha/'Report 2.txt')
    run = base/'restored'
    with launch(run, home, profile, **flags) as (process, session):
        with connected(run, session, remote_input) as desk:
            primary = visible(desk, beta)
            if verify_runtime:
                verify_runtime(session, primary['pid'])
            view(1, beta, 'Still absent', [])
            assert state(1)['ui']['nameFilterOpen']
            view(2, gamma, 'Note', ['Note.txt'])
            WINDOWS['activate'](desk, primary)
            desk.send('key', 'ctrl+shift+Tab')
            snap = view(1, alpha, 'Report', ['Report 1.txt','Report 2.txt'])
            assert [snap['rows'][i]['name'] for i in snap['selected_rows']] == ['Report 1.txt']
            record('Core restart restores the correct filters and reconciles the saved selection with actual file identities')
            desk.send('key', 'Escape')
            view(1, alpha, '', ['Report 1.txt','Report 2.txt'])
            sync({'1':['','Still absent'],'2':['Note']})
            restored = tab_session.TabSession(tabs, restore=True)
            assert not restored.windows[1][0][0].name_filter and restored.windows[1][0][1].name_filter == 'Still absent'
            record('clearing one query writes the empty value without erasing another tab or window filter')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-filter-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    fault_sources = ('files/tab_session.py', 'scripts/application_content.py', 'scripts/profile_record.py')
    paths = ('files/main.py', 'files/Files.qml', *fault_sources)
    verifier = 'scripts/verify-files-filter-recovery.py'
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

    reference = lambda: [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1','/tmp/.X1-lock')]
    before = reference()
    results = dict(passed=False, checks=[], sources=hashes(), remote_input=args.remote_input)
    if manifest is not None:
        results['bundle'] = manifest

    def record(name):
        print(name, flush=True)
        results['checks'].append(name)

    try:
        # The injected write failure uses the verifier's import of TabSession.
        for path in fault_sources:
            assert sha256((ROOT/path).read_bytes()).hexdigest() == results['sources'][path], path
        checkpoint_fault(base/'checkpoint', record)
        exercise(base, args.remote_input, record, launch, verify_runtime)
        assert reference() == before and results['sources'] == hashes()
        if manifest is not None:
            assert Releases(Path(store)).validate(name) == (product, manifest)
            results['sealed_after_run'] = True
        results['passed'] = True
    except Exception:
        results['error'] = traceback.format_exc()
        print(results['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')
    return 0 if results['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
