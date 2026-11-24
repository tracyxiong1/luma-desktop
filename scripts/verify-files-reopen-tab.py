#!/usr/bin/env python3
"""Reopen closed tabs through the Files toolbar and keyboard in an isolated session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
ACCESSIBILITY = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']


def exercise(base, remote_input, record, report):
    home, profile, run = (base/name for name in ('home', 'profile', 'session'))
    home.mkdir(mode=0o700)
    saved, other = home/'Saved', home/'Other'
    branch = saved/'Branch'
    branch.mkdir(parents=True)
    other.mkdir()
    chosen = saved/'.selected.txt'
    chosen.write_text('original contents')
    automatic = other/'First.txt'
    automatic.write_text('initial automatic selection')
    (saved/'Shown.txt').write_text('another file')
    helpers, app_id = APP['helpers'], APP['FILES']
    reopen_key = 'ctrl+shift+T' if remote_input else 'ctrl+shift+t'

    def snapshot(slot=1):
        return APP['files_state'](run, slot)

    def expect(paths, active, *, slot=1):
        return APP['expect_tabs'](run, paths, active, slot=slot)

    def ui():
        return snapshot()['ui']

    def tab_focused(index):
        return any(item['index'] == index and item['geometry']['focused'] for item in ui()['tabTargets'])

    def navigate(path, paths, active):
        APP['navigate'](desk, path)
        return expect(paths, active)

    def click(box):
        mapped = next(w for w in desk.state()['windows'] if w['id'] == window['id'])
        desk.click(mapped, box)

    def control_button(name):
        def current_geometry():
            state = snapshot()
            layout = state['ui']
            box = layout.get(name)
            if not state['busy'] and layout.get('generation') == state['generation'] and box and box['enabled']:
                return box

        box = wait(current_geometry, f'actual {name} control')
        click(box)
        return box

    def selected(state):
        return [state['rows'][index]['name'] for index in state['selected_rows']]

    def select_saved_file():
        def first_row():
            state = snapshot()
            layout = state['ui']
            if state['busy'] or layout.get('generation') != state['generation']:
                return None
            return next((row['geometry'] for row in layout['visibleRows'] if row['index'] == 0), None)

        click(wait(first_row, 'a visible row in the current directory rendering'))
        wait(lambda: ui()['listingFocused'], 'the original file list has keyboard focus')
        index = next(i for i, row in enumerate(snapshot()['rows']) if row['name'] == chosen.name)
        desk.send('key', 'Home', *(['Down'] * index))
        return wait(lambda: (state := snapshot()) and selected(state) == [chosen.name] and state,
                    'identity-backed file selection')

    def nodes():
        scan = [node for node in actor.snapshot() if not node.get('error')]
        return {item['description']: item['path'] for item in scan if item['role'] == 'page tab'}

    with helpers.launch(run, home, profile, demo=False, remote=remote_input,
                        extra_args=('--profile', 'release'),
                        extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
        report['core_sha256'] = session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            actor = None
            try:
                desk = helpers.Desktop(run, session, control, remote)
                window = desk.open_app('Files', app_id)
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: snapshot().get('ui', {}).get('scale') == 1.5
                         and not desk.window(app_id)['layout_pending'], 'narrow scaled Files window')
                expect([home], 0)
                wait(lambda: 'reopenTab' in ui(), 'the first live Files UI snapshot')
                assert not ui()['reopenTab']
                desk.send('key', 'ctrl+t')
                expect([home, home], 1)
                navigate(saved, [home, saved], 1)
                desk.send('key', 'ctrl+t')
                expect([home, saved, saved], 2)
                navigate(other, [home, saved, other], 2)
                desk.send('key', 'ctrl+shift+Tab')
                expect([home, saved, other], 1)
                navigate(branch, [home, branch, other], 1)
                desk.send('key', 'alt+Left')
                expect([home, saved, other], 1)
                desk.send('key', 'ctrl+h')
                wait(lambda: snapshot()['hidden'] and not snapshot()['busy'], 'hidden files selected')
                control_button('sort')
                wait(lambda: ui()['sortPopupVisible'], 'actual sorts menu')
                desk.send('key', 'Down', 'Return')
                wait(lambda: snapshot()['sort'] == 1 and not snapshot()['busy']
                     and not ui()['sortPopupVisible'], 'size sort selected')
                control_button('descending')
                wait(lambda: snapshot()['descending'] and not snapshot()['busy'], 'descending order selected')
                before = select_saved_file()

                actor = ACCESSIBILITY(session, run)
                wait(lambda: actor.request('retarget', pid=window['pid']), 'Files AT-SPI root')
                original_nodes = nodes()
                assert set(original_nodes) == {str(home), str(saved), str(other)}
                assert actor.request('focus', path=actor.node('Refresh folder')['path'])
                wait(lambda: ui()['refresh']['focused'], 'focus Refresh before entering the tab strip')
                desk.send('key', 'Tab')
                wait(lambda: tab_focused(1), 'the second tab is focused')
                desk.send('key', 'ctrl+w')
                expect([home, other], 1)
                assert str(saved) not in nodes()
                desk.send('key', reopen_key)
                restored = expect([home, saved, other], 1)
                wait(lambda: tab_focused(1), 'the reopened middle tab receives keyboard focus')
                after = nodes()
                assert after[str(home)] == original_nodes[str(home)] and after[str(other)] == original_nodes[str(other)]
                assert after[str(saved)] != original_nodes[str(saved)]
                assert [restored['tabs'][i]['id'] for i in (0, 2)] == [before['tabs'][i]['id'] for i in (0, 2)]
                assert restored['tabs'][1]['id'] != before['tabs'][1]['id']
                assert selected(restored) == [chosen.name]
                assert (restored['hidden'], restored['sort'], restored['descending']) == (True, 1, True)
                wait(lambda: ui()['back']['enabled'] and ui()['forward']['enabled'], 'both saved history directions are available')
                desk.send('key', 'alt+Right')
                expect([home, branch, other], 1)
                desk.send('key', 'alt+Left')
                expect([home, saved, other], 1)
                record('keyboard reopens the middle tab with history, view, selection, focus and surviving accessibility objects')

                # Find the original name again after the actual Back operation.
                select_saved_file()
                first_close = control_button('closeTab')
                assert selected(expect([home, other], 1)) == [automatic.name]
                replacement = home/'replacement'
                replacement.write_text('replacement contents, at the same name')
                replacement.replace(chosen)
                second_close = control_button('closeTab')
                assert first_close['x'] == second_close['x'] and first_close['y'] == second_close['y']
                expect([home], 0)
                replacement.write_text('another replacement for an automatic selection')
                replacement.replace(automatic)
                saved_profile = (profile/'state/files-tabs.json').read_text()
                assert str(saved) not in saved_profile and str(other) not in saved_profile
                record('closed tabs remain outside the persisted profile checkpoint')

                desk.send('key', 'ctrl+n')
                expect([home], 0, slot=2)
                secondary = wait(lambda: next((w for w in desk.state()['windows']
                                  if w['app_id'] == app_id and w['id'] != window['id'] and w['active']), None),
                                 'independent Files window')
                wait(lambda: snapshot(2).get('ui', {}).get('nativeFocused'), 'independent Files window has focus')
                assert not snapshot(2)['ui']['reopenTab']
                desk.send('key', reopen_key)
                expect([home], 0, slot=2)
                desk.send('key', 'ctrl+w')
                wait(lambda: all(w['id'] != secondary['id'] for w in desk.state()['windows'])
                     and ui()['nativeFocused'], 'last tab closes only the secondary window')
                record('a second Files window has independent undo history and closes with its last tab')

                control_button('reopenTab')
                assert selected(expect([home, other], 1)) == []
                wait(lambda: tab_focused(1), 'toolbar action moves focus to the restored tab')
                control_button('reopenTab')
                restored = expect([home, saved, other], 1)
                wait(lambda: tab_focused(1) and not ui()['reopenTab'], 'empty undo history hides the button and retains focus')
                assert selected(restored) == []
                assert restored['hidden'] and restored['sort'] == 1
                assert next(row for row in restored['rows'] if row['name'] == chosen.name)['size'] == chosen.stat().st_size
                record('toolbar restores two tabs in reverse closing order and skips a same-name replacement selection')

                # Fill the strip, then create pending undo history without taking a tab slot.
                for count in range(4, 17):
                    desk.send('key', 'ctrl+t')
                    wait(lambda: len(snapshot()['tabs']) == count and not snapshot()['busy'], f'open tab {count}')
                desk.send('key', 'ctrl+w')
                wait(lambda: len(snapshot()['tabs']) == 15 and not snapshot()['busy'], 'one tab closed')
                desk.send('key', 'ctrl+t')
                wait(lambda: len(snapshot()['tabs']) == 16 and not snapshot()['busy']
                     and ui().get('reopenTab') and not ui()['reopenTab']['enabled'], 'restore is disabled with a full strip')
                full = snapshot()['tabs']
                desk.send('key', reopen_key)
                desk.send('key', 'ctrl+Tab')
                wait(lambda: snapshot()['active'] == 0 and not snapshot()['busy'], 'keyboard cycles without reopening at capacity')
                assert snapshot()['tabs'] == full and not snapshot()['error'] and not ui()['reopenTab']['enabled']
                desk.send('key', 'ctrl+w')
                wait(lambda: len(snapshot()['tabs']) == 15 and ui()['reopenTab']['enabled'], 'closed history is available once a slot opens')
                desk.send('key', reopen_key)
                wait(lambda: len(snapshot()['tabs']) == 16 and snapshot()['active'] == 0 and not snapshot()['busy'],
                     'the most recent tab reopens in the available slot')
                record('the sixteen-tab limit keeps closed history available until a slot opens')
            except Exception:
                state = snapshot()
                report['before_cleanup'] = dict(tabs=state.get('tabs'), path=state.get('path'), ui=state.get('ui'))
                raise
            finally:
                if actor:
                    actor.close()
                if remote:
                    remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-reopen-tab-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    names = ('files/main.py', 'files/Files.qml', 'files/tab_session.py', 'files/scan.py',
             'scripts/verify-application-recovery.py', 'scripts/verify-session-profile.py',
             'scripts/verify-files-reopen-tab.py', 'scripts/verify-shell-accessibility.py')

    def sources():
        return {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in names}

    paths = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = list(map(path_identity, paths))
    report = dict(passed=False, remote_input=args.remote_input, checks=[], sources=sources())

    def record(name):
        report['checks'].append(name)
        print(name, flush=True)

    try:
        exercise(base, args.remote_input, record, report)
        assert before == list(map(path_identity, paths)) and report['sources'] == sources()
        record('the isolated session closes and preserves the reference display')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
