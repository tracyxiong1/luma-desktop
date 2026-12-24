#!/usr/bin/env python3
"""Exercise saved Files preferences and selection through a real session loss."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('window_recovery', ROOT/'scripts/verify-files-window-recovery.py')
windows = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows)
application, helpers = windows.application, windows.helpers


def view_state(run, slot, path, *, hidden, sort, descending, selected, focused):
    def check():
        state = application.files_state(run, slot)
        if (state.get('busy', True) or state.get('path') != str(path) or state['hidden'] is not hidden
                or state['sort'] != sort or state['descending'] is not descending or state['error']):
            return None
        names = [row['name'] for row in state['rows']]
        selection = {names[index] for index in state['selected_rows']}
        index = state['selected']
        return state if selection == set(selected) and index >= 0 and names[index] == focused else None
    return wait(check, f'Files slot {slot} has the expected directory, view, selection and focus')


def click_row(desk, window, slot, name):
    def target():
        state = application.files_state(desk.run, slot)
        if not state.get('busy', True):
            return next((row['geometry'] for row in state.get('ui', {}).get('visibleRows', [])
                         if row['name'] == name), None)
    desk.click(windows.by_id(desk.control, window['id']), wait(target, 'visible row '+name))


def saved_view(checkpoint, slot, tab):
    windows = helpers.read(checkpoint).get('windows', [])
    return next((item['tabs'][tab].get('view', {}) for item in windows
                 if item['slot'] == slot and len(item['tabs']) > tab), {})


def saved_items(view):
    return {entry['name'] for entry in (view.get('selection') or {}).get('items', [])}


def main():
    base = ROOT/'.local/verification'/f'files-view-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    other = home/'Other'
    other.mkdir(parents=True, mode=0o700)
    for name, size in (('.hidden.txt', 60), ('kept.txt', 40), ('replace.txt', 22), ('removed.txt', 10)):
        (home/name).write_bytes(b'x'*size)
    for name in ('a.txt', 'b.txt', '.there.txt'):
        (other/name).write_text(name)
    initial_set = {'.hidden.txt', 'kept.txt', 'replace.txt', 'removed.txt'}
    kept_set = {'.hidden.txt', 'kept.txt'}
    checkpoint = profile/'state/files-tabs.json'
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=windows.sources() | {
        str(Path(__file__).relative_to(ROOT)): hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    })

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                first = desk.open_app('Files', windows.FILES)
                windows.activate(desk, first)
                def hidden_rows(visible):
                    state = application.files_state(run)
                    return (not state.get('busy', True) and state.get('hidden') == visible
                            and any(row['name'] == '.hidden.txt' for row in state['rows']) == visible)

                desk.send('key', 'ctrl+shift+period')
                wait(lambda: hidden_rows(True), 'show dotfiles with Ctrl+Shift+.')
                desk.send('key', 'ctrl+shift+period')
                wait(lambda: hidden_rows(False), 'hide dotfiles with Ctrl+Shift+.')
                desk.send('key', 'ctrl+h')
                wait(lambda: application.files_state(run).get('hidden'), 'actual hidden setting')
                desk.control_click('files-state.json', windows.FILES, 'sort')
                wait(lambda: application.files_state(run).get('ui', {}).get('sortPopupVisible'), 'actual sort menu')
                desk.send('key', 'Down', 'Return')
                wait(lambda: application.files_state(run).get('sort') == 1, 'size sort from the real menu')
                desk.control_click('files-state.json', windows.FILES, 'descending')
                wait(lambda: (s := application.files_state(run)).get('descending') and not s['busy'], 'descending rows')
                click_row(desk, first, 1, 'Other')
                desk.send('key', 'Home', 'Down', 'Down', 'shift+End')
                desk.send('key', '--repeat', '4', 'ctrl+Up')
                desk.send('key', 'ctrl+shift+Down')
                view_state(run, 1, home, hidden=True, sort=1, descending=True, selected=initial_set, focused='.hidden.txt')
                active = wait(lambda: view if saved_items(view := saved_view(checkpoint, 1, 0)) == initial_set
                              and view['selection']['focus']['name'] == '.hidden.txt' else None,
                              'all four explicit selections have been saved')
                assert active['selection']['anchor']['name'] == 'kept.txt'
                assert active['selection']['focus']['name'] == '.hidden.txt'
                assert checkpoint.stat().st_mode & 0o777 == 0o600
                record('real sort, hidden toggle and multi-selection save separate keyboard focus and anchor')

                desk.send('key', 'ctrl+t')
                application.expect_tabs(run, [home, home], 1)
                application.navigate(desk, other)
                application.expect_tabs(run, [home, other], 1)
                click_row(desk, first, 1, 'b.txt')
                desk.send('key', 'Escape')
                view_state(run, 1, other, hidden=False, sort=0, descending=False, selected=(), focused='b.txt')
                second = windows.new_window(desk)
                windows.activate(desk, second)
                application.expect_tabs(run, [other], 0, slot=2)
                click_row(desk, second, 2, 'b.txt')
                geometry = wait(lambda: application.files_state(run, 2).get('ui', {}).get('descending'),
                                'real descending button in secondary window')
                desk.click(windows.by_id(control, second['id']), geometry)
                view_state(run, 2, other, hidden=False, sort=0, descending=True, selected=('b.txt',), focused='b.txt')
                windows.activate(desk, first)
                desk.send('key', 'ctrl+shift+Tab')
                application.expect_tabs(run, [home, other], 0)
                assert saved_view(checkpoint, 1, 1)['selection']['items'] == []
                assert saved_items(saved_view(checkpoint, 2, 0)) == {'b.txt'}
                wait(lambda: application.saved(profile/'state/applications.json', {windows.FILES_ID}), 'mapped Files intent')
                application.stop_core(process, session)
                record('the inactive tab and the other window store distinct view choices and explicit empty selection')

        replacement = base/'replacement.txt'
        replacement.write_text('new')
        replacement.replace(home/'replace.txt')
        (home/'removed.txt').unlink()

        run = base/'restored'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                first = wait(lambda: next((w for w in windows.windows(control) if w['title'] == 'home — Files'), None),
                             'primary window reopens Home')
                state = view_state(run, 1, home, hidden=True, sort=1, descending=True, selected=kept_set, focused='.hidden.txt')
                assert [row['name'] for row in state['rows'] if not row['directory']] == [
                    '.hidden.txt', 'kept.txt', 'replace.txt',
                ]
                view_state(run, 2, other, hidden=False, sort=0, descending=True, selected=('b.txt',), focused='b.txt')
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                wait(lambda: saved_items(saved_view(checkpoint, 1, 0)) == kept_set, 'reconciled selection reaches the record')
                record('authenticated RFB restores both windows before input and drops vanished or replaced entries')

                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    windows.activate(desk, first)
                    desk.send('key', 'shift+Down')
                    view_state(run, 1, home, hidden=True, sort=1, descending=True, selected=('kept.txt',), focused='kept.txt')
                    desk.send('key', 'ctrl+Tab')
                    previous = view_state(run, 1, other, hidden=False, sort=0, descending=False, selected=(), focused='b.txt')
                    desk.send('key', 'ctrl+r')
                    wait(lambda: application.files_state(run, 1).get('generation', 0) > previous['generation'],
                         'real refresh starts a new scan')
                    view_state(run, 1, other, hidden=False, sort=0, descending=False, selected=(), focused='b.txt')
                    record('remote range selection uses the restored anchor and refresh keeps the other tab selection empty')
                    view_state(run, 2, other, hidden=False, sort=0, descending=True, selected=('b.txt',), focused='b.txt')
                finally:
                    client.close(control)

        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
