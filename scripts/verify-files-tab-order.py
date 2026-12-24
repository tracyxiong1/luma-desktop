#!/usr/bin/env python3
"""Reorder live Files tabs, then restore the same order from the session profile."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
ACCESSIBILITY = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']


def exercise(base, remote_input, report, record, launch, product, bundle):
    home, profile, run = (base/name for name in ('home', 'profile', 'session'))
    home.mkdir(mode=0o700)
    folders = [home/f'Page {number:02}' for number in range(10)]
    for folder in folders:
        folder.mkdir()
        (folder/'Chosen.txt').write_text(folder.name)
    helpers, app_id = APP['helpers'], APP['FILES']
    args = ('--profile', 'release')
    checkpoint = profile/'state/files-tabs.json'

    def snapshot():
        return APP['files_state'](run)

    def ui():
        return snapshot().get('ui', {})

    def geometry(index, *, focused=False):
        current = ui()
        viewport = current['tabs']
        box = next((tab['geometry'] for tab in current['tabTargets'] if tab['index'] == index), None)
        if (box and (not focused or box['focused']) and box['x'] >= viewport['x'] - .5
                and box['x'] + box['width'] <= viewport['x'] + viewport['width'] + .5):
            return box

    def edge_button(index):
        current = ui()
        strip = current['tabs']
        tab = next((t['geometry'] for t in current['tabTargets'] if t['index'] == index), None)
        if not tab or not tab['focused']:
            return None
        # A model move can publish the new index before the new row positions.
        edge = strip['x'] + (strip['width'] - tab['width'] if index else 0)
        return tab if abs(tab['x'] - edge) <= .5 else None

    def point(box, fraction):
        window = desk.window(app_id)
        offset = window['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((window['x'] - offset['x'] + box['x'] + box['width'] * fraction) * scale),
                round((window['y'] - offset['y'] + box['y'] + box['height'] / 2) * scale))

    def start_drag(box, direction):
        x, y = point(box, .5)
        desk.send('mousemove', x, y, 'mousedown', 1, 'sleep', .06, 'mousemove', x + 30*direction, y)
        wait(lambda: ui().get('tabReorderActive'), 'the actual tab starts a Wayland drag')

    def expect_state(order, active, initial):
        state = APP['expect_tabs'](run, order, active)
        for name in ('worker_pid', 'generation', 'selected_rows', 'selected', 'rows'):
            assert state[name] == initial[name], name
        return state

    def tab_nodes(order=None):
        nodes = {item['path']: item for item in actor.snapshot() if not item.get('error')}
        parent = next(item for item in nodes.values() if item['role'] == 'page tab list')
        tabs = [nodes[path] for _, path in parent['children'] if nodes.get(path, {}).get('role') == 'page tab']
        if order is None or [item['name'] for item in tabs] == [folder.name for folder in order]:
            return tabs

    verify_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    with launch(run, home, profile, demo=False, remote=remote_input, extra_args=args,
                extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (proc, session):
        if bundle:
            verify_core(session, product, bundle)
        report['core_sha256'] = session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            actor = None
            try:
                desk = helpers.Desktop(run, session, control, remote)
                window = desk.open_app('Files', app_id)
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: ui().get('scale') == 1.5 and not desk.window(app_id)['layout_pending'],
                         'the Files strip fits a 640 by 480 output')
                APP['expect_tabs'](run, [home], 0)
                for index, folder in enumerate(folders):
                    if index:
                        desk.send('key', 'ctrl+t')
                        wait(lambda: len(snapshot()['tabs']) == index + 1, 'new tab')
                    APP['navigate'](desk, folder)
                    APP['expect_tabs'](run, folders[:index+1], index)
                    if index in (1, 9):
                        for number in ((1, 9, 1, 2) if index == 1 else (1, 8, 9)):
                            target = index if number == 9 else number - 1
                            desk.send('key', f'alt+{number}')
                            APP['expect_tabs'](run, folders[:index+1], target)
                            wait(lambda: geometry(target) and ui()['listingFocused'],
                                 f'Alt+{number} reveals the target tab with focus in the listing')
                record('number shortcuts reach clipped tabs and Alt+9 follows the last tab as the strip grows')

                actor = ACCESSIBILITY(session, run)
                wait(lambda: actor.request('retarget', pid=window['pid']), 'Files AT-SPI root')
                original_nodes = tab_nodes()
                node_by_name = {item['name']: item['path'] for item in original_nodes}
                assert list(node_by_name) == [folder.name for folder in folders]
                wait(lambda: ui().get('listingFocused') and ui().get('visibleRows'), 'file list focus')
                desk.send('key', 'Home')
                initial = wait(lambda: (state := snapshot())['selected_rows'] == [0] and state, 'a selected file')
                assert actor.request('focus', path=actor.node('Refresh folder')['path'])
                wait(lambda: ui()['refresh']['focused'], 'refresh button focused before stepping into the tab strip')
                desk.send('key', 'Tab')
                wait(lambda: ui()['nameFilterButton']['focused'], 'name filter follows refresh')
                desk.send('key', 'Tab')
                wait(lambda: geometry(9, focused=True), 'last tab focused')
                desk.send('key', 'shift+Tab')
                wait(lambda: ui()['nameFilterButton']['focused'], 'backtab returns to the name filter')
                desk.send('key', 'Tab')
                wait(lambda: geometry(9, focused=True), 'return to the active tab')
                desk.send('key', 'ctrl+shift+Left')
                expect_state(folders[:8]+[folders[9], folders[8]], 8, initial)
                assert actor.node(folders[9].name, 'page tab', focused=True)['path'] == node_by_name[folders[9].name]
                desk.send('key', 'ctrl+shift+Right')
                expect_state(folders, 9, initial)
                desk.send('key', 'Home')
                wait(lambda: geometry(0, focused=True), 'the inactive first tab has focus')
                desk.send('key', 'ctrl+shift+Right')
                expect_state([folders[1], folders[0], *folders[2:]], 9, initial)
                wait(lambda: geometry(1, focused=True), 'focus remains on the moved background tab')
                desk.send('key', 'ctrl+shift+Left')
                expect_state(folders, 9, initial)
                record('keyboard reorders active and inactive tabs while retaining the reader, selection and focus')

                to_end = [*folders[1:], folders[0]]
                for key, order, active, target in [('End', to_end, 8, 9), ('Home', folders, 9, 0)]:
                    desk.send('key', 'ctrl+shift+' + key)
                    expect_state(order, active, initial)
                    wait(lambda: edge_button(target), 'keyboard reveals moved tab at ' + key)
                for index, action, disabled, order, active, target in [
                        (0, 'last', 'first', to_end, 8, 9), (9, 'first', 'last', folders, 9, 0)]:
                    button = wait(lambda: edge_button(index), 'visible background tab')
                    desk.send('mousemove', *point(button, .5), 'click', 3)
                    menu = wait(lambda: (m := ui().get('tabContext', {})).get('opened') and m['others']['focused'] and m,
                                'tab context menu opens')
                    assert menu['target'] == initial['tabs'][0]['id'], menu
                    assert menu[action + 'Enabled'] and not menu[disabled + 'Enabled']
                    desk.click(desk.window(app_id), menu[action])
                    expect_state(order, active, initial)
                    wait(lambda: not ui()['tabContext']['opened'] and edge_button(target),
                         'tab menu restores focus at the new edge')
                record('keyboard and context menu move a background tab across the strip without changing selection')

                desk.send('key', 'End')
                source = wait(lambda: geometry(9, focused=True), 'last tab is revealed')
                viewport = ui()['tabs']
                assert geometry(0) is None
                start_drag(source, -1)
                desk.send('mousemove', *point(viewport, 0.02))
                wait(lambda: ui().get('tabInsertionIndex') == 0 and geometry(0),
                     'edge scrolling reaches the first insertion boundary')
                desk.send('mouseup', 1)
                moved = [folders[-1], *folders[:-1]]
                expect_state(moved, 0, initial)
                wait(lambda: not ui().get('tabReorderActive'), 'completed tab drag retires')
                current = wait(lambda: tab_nodes(moved), 'accessibility follows the visually reordered tabs')
                assert {item['name']: item['path'] for item in current} == node_by_name
                assert [item['name'] for item in current if 'selected' in item['states']] == [moved[0].name]
                record('dragging across a clipped strip scrolls to the first boundary and keeps the original AT-SPI objects')

                assert actor.request('focus', path=node_by_name[moved[0].name])
                source = wait(lambda: geometry(0, focused=True), 'first tab is in view')
                def drag_to_end(source):
                    # Narrow strips need edge scrolling even to reach the second tab.
                    start_drag(source, 1)
                    desk.send('mousemove', *point(ui()['tabs'], .98))
                    wait(lambda: ui().get('tabInsertionIndex') == len(moved) and geometry(len(moved) - 1),
                         'the final insertion boundary is visible before cancellation')

                drag_to_end(source)
                desk.send('key', 'Escape')
                wait(lambda: not ui().get('tabReorderActive'), 'Escape cancels the Wayland tab drag')
                desk.send('mouseup', 1)
                expect_state(moved, 0, initial)
                record('Escape cancels the pending move even when a different insertion position is shown')

                if remote:
                    desk.send('key', 'End')
                    wait(lambda: geometry(9, focused=True), 'focus at the end after cancelling')
                    desk.send('key', 'Home')
                    drag_to_end(wait(lambda: geometry(0, focused=True), 'return to the original first tab'))
                    report['retired_input'] = remote.close(control)['phase']
                    wait(lambda: not ui().get('tabReorderActive'), 'retiring the lease cancels the drag')
                    remote = RemoteInput(session, run, control)
                    desk.remote = remote
                    expect_state(moved, 0, initial)
                    record('disconnecting with the button held cancels the drag before the next authenticated lease')

                desk.control_click('files-state.json', app_id, 'tabPicker')
                wait(lambda: ui().get('tabMenuOpened') and len(ui()['tabChoices']) == len(moved), 'the actual Tabs menu')
                assert [item['name'] for item in ui()['tabChoices']] == [folder.name for folder in moved]
                desk.send('key', 'Escape')
                wait(lambda: not ui().get('tabMenuOpened'), 'the Tabs menu closes')
                record('the Tabs menu presents the new order')

                saved = helpers.read(checkpoint)['windows'][0]
                assert saved['active'] == 0
                assert [tab['history'][tab['position']] for tab in saved['tabs']] == list(map(str, moved))
                assert saved['tabs'][0]['view']['selection']['items'][0]['name'] == 'Chosen.txt'
                wait(lambda: APP['saved'](profile/'state/applications.json', {APP['FILES_ID']}), 'saved Files session')
                actor.close()
                actor = None
                if remote:
                    remote.close(control)
                    remote = None
                APP['stop_core'](proc, session)
            except Exception:
                state = snapshot()
                report['before_cleanup'] = dict(active=state.get('active'), tabs=state.get('tabs'), ui=state.get('ui'))
                raise
            finally:
                if actor:
                    actor.close()
                if remote:
                    remote.close(control)

    restored = base/'restored'
    with launch(restored, home, profile, demo=False, restore_apps=True, extra_args=args) as (_, session):
        if bundle:
            verify_core(session, product, bundle)
        assert session['compositor_build']['sha256'] == report['core_sha256']
        state = APP['expect_tabs'](restored, moved, 0)
        assert [state['rows'][index]['name'] for index in state['selected_rows']] == ['Chosen.txt']
        record('session recovery restores the new order, the same active folder and its file selection')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, APP['helpers'].launch
    if args.installed_bundle:
        product, bundle, launch = APP['helpers'].installed_launch(*args.installed_bundle)
    base = ROOT/'.local/verification'/f'files-tab-order-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(mode=0o700, parents=True)
    sources = ('files/menu_translations.py', 'files/main.py', 'files/Files.qml', 'files/tab_session.py', 'files/scan.py',
               'scripts/verify-files-tab-order.py', 'scripts/verify-session-profile.py',
               'scripts/verify-shell-accessibility.py', 'scripts/validation_remote.py')
    def hashes():
        return {name: hashlib.sha256(((product if name.startswith('files/') else ROOT)/name).read_bytes()).hexdigest()
                for name in sources}
    report = dict(passed=False, remote_input=args.remote_input, checks=[], sources=hashes())
    refs = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    before = list(map(path_identity, refs))

    def record(name):
        report['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        if bundle:
            report['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        exercise(base, args.remote_input, report, record, launch, product, bundle)
        if bundle:
            store, name = args.installed_bundle
            assert Releases(Path(store)).validate(name) == (product, bundle)
            report['sealed_after_run'] = True
        assert before == list(map(path_identity, refs))
        assert report['sources'] == hashes()
        record('both isolated sessions close and the reference display retains its identity')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        print(base, flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
