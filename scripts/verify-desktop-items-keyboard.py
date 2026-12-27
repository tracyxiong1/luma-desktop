#!/usr/bin/env python3
"""Verify keyboard and assistive input against the real native desktop grid."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import record_bundle_seal, wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts'/filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


desktop_items = load('desktop_items_validation', 'verify-desktop-items.py')
accessibility = load('accessibility_validation', 'verify-shell-accessibility.py')
helpers = desktop_items.helpers
documents = desktop_items.documents


def grid(desk):
    return desktop_items.shell(desk).get('desktop_items_ui', {})


def focused(desk, name):
    view = grid(desk)
    return view.get('native_focused') and any(row['focused'] and row['name'] == name for row in view['rows'])


def pane(desk):
    return desk.state()['dock_keyboard']


def focus_open(desk, actor, label='Open'):
    wait(lambda: (window := desktop_items.presented_chooser(desk)) and window['active'],
         'the confirmation window has native keyboard focus')
    button = actor.node(label, 'push button')['path']

    def visible_focus():
        return {node['path'] for node in actor.snapshot()
                if {'focused', 'showing', 'visible'}.issubset(node.get('states', ()))}

    focus = visible_focus()
    for _ in range(8):
        if button in focus:
            break
        desk.send('key', 'Tab')
        focus = wait(lambda: new if (new := visible_focus()) and new != focus else None,
                     'the next confirmation control receives Tab focus')
    if button not in focus:
        raise AssertionError(f'The actual {label} button could not be reached by Tab')


def reveal_entry_state(desk):
    shell = desktop_items.shell(desk)
    return dict(content=shell.get('content_open'), actions=shell.get('launch_actions'),
                chooser=desktop_items.presented_chooser(desk), files=desk.window('org.luma.Files'))


def activation_sample(desk, trace):
    started = time.monotonic_ns()
    window = desk.window('org.luma.Files')
    # ControlClient.state returns this exact snapshot to Desktop.window.
    # No additional request or disk I/O in the polling loop.
    received = time.monotonic_ns()
    frame = desk.control.snapshot
    state = frame['state']
    intents = state['launch_intents']
    recent = intents['recent']
    newest = recent[0] if recent else {}
    def flags(row):
        return dict(mapped=row['mapped'], visible=row['visible'], active=row['active'],
                    buffered=bool(row['buffer']), pending=row['layout_pending'],
                    instance=row['launch_instance_generation'])
    sample = dict(
        accepted=intents['total_accepted'], choice=intents['focus_choice_generation'],
        pending=intents['pending_foreground'], newest={key: newest.get(key) for key in
            ('instance_generation', 'focus_choice_generation', 'foreground_state', 'execution_state')},
        chooser=[flags(row) for row in state['windows'] if row['shell_panel'] == 'content_dialog'],
        files=[flags(row) for row in state['windows'] if row['app_id'] == 'org.luma.Files'],
        settings_active=any(row['active'] and row['app_id'] == 'org.luma.Settings' for row in state['windows']),
        dock_active=state.get('dock_keyboard', {}).get('active'))
    samples = trace['samples']
    if not samples or sample != samples[-1]['state']:
        samples.append(dict(first_ns=started, received_ns=received, revision=frame['revision'], state=sample))
    samples[-1].update(last_received_ns=received, last_revision=frame['revision'])
    return window and window['active']


def exercise_reveal_entry(desk, actor, folder, document, record, result):
    def label(english, chinese):
        return chinese if result['chinese'] else english

    width, height = 640, 480
    if desk.remote:
        desk.remote.configure_output(width, height, 1)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
    wait(lambda: (surface := desktop_items.panel(desk, 'desktop_items'))
         and not surface['layout_pending'] and (surface['width'], surface['height']) == (width, height),
         'the desktop grid is presented at the minimum output size')

    def menu(path):
        desk.send('key', 'Super_L+F3')
        wait(lambda: pane(desk)['panel'] == 'desktop_items' and grid(desk)['native_focused'],
             'desktop icons receive keyboard focus')
        desk.send('key', 'Home')
        if path == document:
            desk.send('key', 'Tab')
        wait(lambda: focused(desk, path.name), 'the original desktop item has focus')
        desk.send('key', 'shift+F10')
        actor.node(label('Open…', '打开…'), 'menu item', focused=True)
        if path == document and not result.get('menu_hover'):
            popup = desk.control.request('metrics')['shell_popup_geometry']
            item = desktop_items.row(desk, document.name)
            dock = desktop_items.panel(desk, 'dock')
            assert popup['x'] + popup['width'] <= item['x'], (popup, item)
            assert popup['y'] + popup['height'] <= dock['y'], (popup, dock)
            x, y = popup['x'], popup['y']
            desk.send('mousemove', x + 65, y + 54)
            actor.node(label('Copy Path', '拷贝路径'), 'menu item', focused=True)

            def painted():
                image = capture(desk.session['display'], desk.session['xauthority'],
                                desk.run/'desktop-context.png', desk.session['host_window'])
                # The highlighted row has a light symbol and shortcut on blue.
                def bright(left, right):
                    area = image.crop((x+left, y+44, x+right, y+64))
                    return sum(area.convert('L').histogram()[210:])
                r, g, b = image.getpixel((x+145, y+54))[:3]
                return b-r > 100 and bright(15, 35) > 12 and bright(195, 244) > 12

            wait(painted, 'hover paints the Copy Path symbol and key binding')
            desk.send('key', 'Up')
            actor.node(label('Open…', '打开…'), 'menu item', focused=True)
            result['menu_hover'] = True
            record('desktop menu hover and keyboard navigation share the same highlighted command')
        desk.send('key', 'Up')
        actor.node(label('Cut Item', '剪切项目'), 'menu item', focused=True)
        desk.send('key', 'Up')
        actor.node(label('Show in Files…', '在文件管理器中显示…'), 'menu item', focused=True)
        desk.send('key', 'Return')
        desktop_items.chooser(desk, path, desktop_items.FOLDER_HANDLER)

    def ready():
        state = reveal_entry_state(desk)
        content, chooser = state['content'], state['chooser']
        ui = content.get('ui', {}) if content else {}
        return (chooser and chooser['active'] and content['request'] == ui.get('request')
                and ui.get('open', {}).get('focused') and state)

    try:
        menu(document)
        first = wait(ready, 'Show in Files receives focus automatically on the original confirmation', 4)
        actor.node(label('Show in Files', '在文件管理器中显示'), 'push button', focused=True)
        assert first['files'] is None
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'reveal-confirm.png',
                desk.session['host_window'])
        record('opening the menu confirmation focuses its action without reusing the menu Return')

        visible = {(item['name'], item['role']) for item in actor.snapshot()
                   if {'showing', 'visible'}.issubset(item.get('states', ()))}
        assert (label('Set as Default', '设为默认'), 'push button') not in visible, visible
        assert (label('Applications that can open the selection', '可打开所选项目的应用'), 'list') not in visible, visible
        assert any(name == label('Selected item', '所选项目') for name, _ in visible), visible
        window = first['chooser']
        assert 0 <= window['x'] <= width - window['width'], window
        assert 0 <= window['y'] <= height - window['height'] and window['height'] <= 260, window
        for key in ('cancel', 'open'):
            button = first['content']['ui'][key]
            assert 4 <= button['x'] and button['x'] + button['width'] <= window['width'] - 4, button
            assert 4 <= button['y'] and button['y'] + button['height'] <= window['height'] - 4, button
        record('the compact confirmation fits the minimum desktop and shows only the selected item and actions',
               output=[width, height], dialog=[window['width'], window['height']])

        desk.send('keydown', 'Return')
        try:
            wait(lambda: reveal_entry_state(desk)['actions']['presses'] == 1,
                 'the primary action is armed before leaving it')
            desk.send('key', 'shift+Tab')
            actor.node(label('Cancel', '取消'), 'push button', focused=True)
            wait(lambda: reveal_entry_state(desk)['actions']['presses'] == 0,
                 'moving to Cancel clears the held primary action')
        finally:
            desk.send('keyup', 'Return')
        actor.node(label('Cancel', '取消'), 'push button', focused=True)
        assert desk.window('org.luma.Files') is None and desktop_items.presented_chooser(desk)
        record('moving to Cancel while holding Return withdraws the primary action')

        desk.send('key', 'Escape')
        wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, document.name),
             'Escape returns to the original desktop item without launching Files')
        assert desk.window('org.luma.Files') is None
        record('Escape cancels the initial confirmation and restores the exact original icon')
        desk.send('key', 'Return')
        desktop_items.chooser(desk, document, documents.DESKTOP)
        actor.node(label('Open', '打开'), 'push button')
        actor.node(label('Set as Default', '设为默认'), 'push button')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'open-with.png',
                desk.session['host_window'])
        if not desk.remote:
            desk.send('windowsize', '--sync', desk.session['host_window'], 320, 320)
            def compact_actions():
                state = reveal_entry_state(desk)
                dialog = state['chooser']
                if not dialog or dialog['width'] != 288 or dialog['layout_pending']:
                    return None
                ui = state['content']['ui']
                dock = desktop_items.panel(desk, 'dock')
                if not dock or dialog['y'] + dialog['height'] > dock['y'] - 4:
                    return None
                if any(not row['in_view'] for row in ui['handlers'] if row['index'] < 2):
                    return None
                if not ui.get('pathEndVisible'):
                    return None
                buttons = [ui[key] for key in ('defaults', 'cancel', 'open')]
                if all(4 <= b['x'] and b['x'] + b['width'] <= dialog['width'] - 4 and
                       4 <= b['y'] and b['y'] + b['height'] <= dialog['height'] - 4 for b in buttons):
                    return buttons
            buttons = wait(compact_actions, 'all three actions fit inside the resized chooser')
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'open-with-320.png',
                    desk.session['host_window'])
            record('the file chooser stays clear of the Dock on a 320px output', buttons=buttons)
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
            wait(lambda: (dialog := desktop_items.presented_chooser(desk)) and dialog['width'] == 600,
                 'the chooser returns to its original width')
        desk.send('key', 'Escape')
        wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, document.name),
             'closing Open With returns to the same document')
        assert desk.window(documents.APP) is None
        record('Open With exposes the localized actions and cancels without launching a reader')
        desk.send('key', 'Escape')
        wait(lambda: not pane(desk)['active'], 'keyboard navigation returns to the original app')

        for path in (document, folder):
            menu(path)
            before = wait(ready, 'the current confirmation has actual window and button focus', 4)
            actor.node(label('Show in Files', '在文件管理器中显示'), 'push button', focused=True)
            assert before['files'] is None
            desk.send('keydown', 'Return')
            try:
                wait(lambda: reveal_entry_state(desk)['actions']['presses'] == 1,
                     'the real Return press captures its launch intent')
                assert desk.window('org.luma.Files') is None
            finally:
                desk.send('keyup', 'Return')
            trace = dict(samples=[])
            result.setdefault('files_activation', []).append(trace)
            wait(lambda: activation_sample(desk, trace),
                 'the fresh confirmed action activates Files')
            def selected():
                state = helpers.read(desk.run/'files-state.json')
                rows = state.get('selected_rows', [])
                return (state.get('path') == str(path.parent) and not state.get('busy', True)
                        and len(rows) == 1 and state['rows'][rows[0]]['name'] == path.name and state)
            wait(selected, 'Files selects the original item in its containing directory')
            record('one new Enter confirms Show in Files and selects the original item', path=path.name)
            desk.send('key', 'ctrl+q')
            wait(lambda: not desk.window('org.luma.Files'), 'the original Files window closes')

        desk.send('key', 'Super_L+F3')
        wait(lambda: grid(desk)['native_focused'], 'desktop receives pointer test focus')
        item = desktop_items.row(desk, document.name)
        desk.send('mousemove', round(item['x'] + item['width']/2), round(item['y'] + 32), 'click', 3)
        actor.node(label('Open…', '打开…'), 'menu item', focused=True)
        popup = desk.control.request('metrics')['shell_popup_geometry']
        x, y = popup['x'] + 65, popup['y'] + 54
        desk.send('mousemove', x, y)
        actor.node(label('Copy Path', '拷贝路径'), 'menu item', focused=True)
        before = desk.control.request('metrics')['clipboard_generation']
        desk.send('click', 1)
        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'] and
             desk.control.request('metrics')['clipboard_generation'] != before, 'Copy Path publishes a clipboard offer')
        if result['chinese']:
            actor.node('已拷贝路径。', 'label')
            record('the desktop announces the copied path in Chinese')
            return
        if grid(desk)['native_focused']:
            desk.send('key', 'Escape')
        note = wait(lambda: desk.window('org.luma.Probe'), 'the original Notes window')
        activate_window_menu(desk.control, desk.run, note['id'], desk.send)
        desk.send('key', 'ctrl+a', 'key', 'ctrl+v')
        wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == str(document),
             'Notes receives the exact path of the right-clicked document')
        record('a right click and pointer activation copy the highlighted desktop path into Notes')
    except BaseException:
        result['reveal_entry_failure'] = reveal_entry_state(desk)
        result['reveal_entry_failure']['active_windows'] = [
            {key: row.get(key) for key in ('id', 'app_id', 'shell_panel', 'visible')}
            for row in desk.state()['windows'] if row.get('active')]
        raise


def exercise_dual(desk, actor, base, profile, folder, document, record, product):
    dual = load('dual_desktop_output_validation', 'verify-dual-output.py')
    close_marker = base/'close-output-probe'
    probe_report = dual.install_probe(base, profile, desk.run, close_marker=close_marker, session_root=product)
    primary, secondary = desk.state()['outputs']
    assert primary['primary'] and not secondary['primary'] and secondary['scale'] == 1.5
    seam = primary['physical_width']
    notes_id = next(w['id'] for w in desk.state()['windows'] if w['pid'] == desk.session['demo_pid'])
    items_id = desktop_items.panel(desk, 'desktop_items')['id']

    def probe():
        return desk.window(dual.APP)

    def notes():
        return next(w for w in desk.state()['windows'] if w['id'] == notes_id)

    def editable(text):
        wait(lambda: notes()['active'] and helpers.read(desk.run/'qt-ime.json').get('text') == text,
             'the surviving Notes window is active and holds the expected text')

    activate_window_menu(desk.control, desk.run, notes_id, desk.send)
    desk.click(notes(), dict(x=100, y=205, width=0, height=0))
    desk.send('type', '--clearmodifiers', '--', 'surviving note')
    editable('surviving note')

    opened = desk.open_app('Output Probe', dual.APP)
    probe_id = opened['id']
    wait(lambda: probe_id in desk.control.request("metrics")["presented_windows"], "probe painted")
    dual.drag(desk, probe(), seam + 160, 220)
    wait(lambda: helpers.read(probe_report).get('window', {}).get('name') == secondary['name'],
         'real probe is on the secondary Wayland output')
    desk.send('key', 'F11')

    def fullscreen():
        w = probe()
        return w and w['id'] == probe_id and w['fullscreen'] and not w['layout_pending'] and dual.rect(w) == dual.rect(secondary)

    wait(lambda: fullscreen() and probe()['active'], 'secondary probe is fullscreen and focused')
    point = (seam + secondary['physical_width'] // 2, secondary['physical_height'] // 2)

    def right_pixel(filename):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/filename,
                       desk.session['host_window']).getpixel(point)

    wait(lambda: right_pixel('right-before-focus.png') == dual.COLOR, 'actual secondary fullscreen is painted')
    assert notes_id in desk.control.request('metrics')['presented_windows']

    def enter(name):
        desk.send('key', 'Super_L+F3')
        wait(lambda: pane(desk)['panel'] == 'desktop_items' and focused(desk, name),
             'primary icon grid has native focus')
        actor.node(name, 'push button', focused=True)

    enter(folder.name)
    assert pane(desk)['return_window'] == probe_id
    wait(lambda: (shown := desk.control.request('metrics')['presented_windows'])
         and items_id in shown and notes_id not in shown, 'primary grid is presented instead of Notes')
    actual = right_pixel('right-during-focus.png')
    assert actual == dual.COLOR and fullscreen(), (actual, probe())
    record('the primary keyboard grid opens from the secondary fullscreen app and retains the secondary pixels',
           position=point, pixel=actual, return_window=probe_id)

    desk.send('key', 'Tab')
    wait(lambda: focused(desk, document.name), 'Tab reaches the desktop document')
    desk.send('key', 'shift+F10')
    actor.node('Open…', 'menu item', focused=True)
    popup = wait(lambda: desk.control.request('metrics')['shell_popup_geometry'], 'primary desktop menu')
    assert 0 <= popup['x'] and popup['x'] + popup['width'] <= primary['width'], popup
    assert fullscreen() and right_pixel('right-during-menu.png') == dual.COLOR
    desk.send('key', 'Escape')
    wait(lambda: focused(desk, document.name) and not desk.control.request('metrics')['shell_popup_geometry'],
         'closing the primary menu returns to the document')
    record('the desktop menu stays on the primary output while the secondary remains fullscreen', popup=popup)
    desk.send('key', 'Return')
    desktop_items.chooser(desk, document, documents.DESKTOP)
    assert fullscreen() and right_pixel('right-during-chooser.png') == dual.COLOR
    desk.send('key', 'Escape')
    wait(lambda: focused(desk, document.name) and not desktop_items.presented_chooser(desk), 'Escape returns to the item')
    desk.send('key', 'Escape')
    wait(lambda: not pane(desk)['active'] and fullscreen() and probe()['active'],
         'leaving the grid returns to the original secondary fullscreen window')
    wait(lambda: notes_id in desk.control.request('metrics')['presented_windows'], 'primary Notes is presented again')
    record('the chooser returns to its item and then to the same secondary fullscreen window')

    enter(document.name)
    clicked = helpers.read(probe_report).get('click')
    desk.send('mousemove', *point, 'click', 1)
    wait(lambda: not pane(desk)['active'] and fullscreen() and probe()['active'],
         'a real secondary click exits primary keyboard navigation')
    wait(lambda: helpers.read(probe_report).get('click') != clicked, 'secondary application receives the click')
    wait(lambda: notes_id in desk.control.request('metrics')['presented_windows'], 'click restores the primary window')
    record('clicking the still visible secondary app delivers input and returns focus to it')

    desktop_items.wallpaper.key(desk, 'd')
    wait(lambda: desk.state()['workspaces']['desktop_shown'] and not probe(), 'explicit Show Desktop hides the secondary app')
    wait(lambda: right_pixel('right-explicitly-hidden.png') != dual.COLOR, 'explicit Show Desktop removes secondary pixels')
    desk.send('key', 'Super_L+F3')
    wait(lambda: focused(desk, document.name), 'the selected item is reachable during explicit Show Desktop')
    desk.send('key', 'Escape')
    wait(lambda: not pane(desk)['active'] and desk.state()['workspaces']['desktop_shown'] and not probe(),
         'the explicit desktop remains shown on both outputs')
    desktop_items.wallpaper.key(desk, 'd')
    wait(lambda: fullscreen() and probe()['active'], 'explicit desktop toggle restores the fullscreen app')
    record('explicit Show Desktop still affects both outputs and survives leaving the grid')

    def close_probe(origin):
        close_marker.touch()
        wait(lambda: not any(w['id'] == origin['id'] for w in desk.state()['windows']),
             'the real foreground origin has withdrawn itself')
        wait(lambda: not Path(f"/proc/{origin['pid']}").exists(), 'the probe process has exited')
        close_marker.unlink()

    enter(document.name)
    original = pane(desk)
    assert original['return_window'] == probe_id
    close_probe(opened)
    after_close = pane(desk)
    assert after_close['active'] and after_close['generation'] == original['generation'], after_close
    assert after_close['return_window'] is None and not notes()['visible']
    actor.node(document.name, 'push button', focused=True)
    desk.send('keydown', 'Return')
    try:
        wait(lambda: desk.control.request('metrics')['keyboard_forwarded_pressed_count'] == 1,
             'the held key belongs to the grid')
        desk.send('key', 'Escape')
        editable('surviving note')
        assert not pane(desk)['active'] and not desk.control.request('metrics')['keyboard_forwarded_pressed_count']
    finally:
        desk.send('keyup', 'Return')
    assert not desktop_items.presented_chooser(desk)
    desk.send('key', 'a')
    editable('surviving notea')
    record('closing the origin leaves the grid usable and Escape gives clean input to surviving Notes',
           old_origin=probe_id, return_window=notes_id, preserved_generation=after_close['generation'])

    replacement = desk.open_app('Output Probe', dual.APP)
    assert replacement['id'] != probe_id
    wait(lambda: (window := probe()) and window['active'], 'a fresh output probe becomes the origin')
    enter(document.name)
    original = pane(desk)
    assert original['return_window'] == replacement['id']
    desk.send('key', 'Return')
    chooser, _ = desktop_items.chooser(desk, document, documents.DESKTOP)
    close_probe(replacement)
    assert any(w['id'] == chooser['id'] and w['active'] for w in desk.state()['windows'])
    assert pane(desk)['generation'] == original['generation'] and pane(desk)['active']
    desk.send('key', 'Escape')
    wait(lambda: focused(desk, document.name) and not desktop_items.presented_chooser(desk),
         'Escape from the chooser returns to the same item after its original app is gone')
    actor.node(document.name, 'push button', focused=True)
    desk.send('key', 'Super_L+F6')
    wait(lambda: pane(desk)['panel'] == 'dock', 'the Dock inherits the focus return after its origin exited')
    desk.send('key', 'Escape', 'key', 'b')
    editable('surviving noteab')
    assert not pane(desk)['active']
    record('the chooser returns to its item after origin exit and a Dock handoff preserves the final return',
           old_origin=replacement['id'], return_window=notes_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--chinese', action='store_true', help='exercise localized desktop confirmations with --reveal-entry-only')
    parser.add_argument('--reveal-entry-only', action='store_true')
    parser.add_argument('--orca-runtime', type=Path)
    args = parser.parse_args()
    if args.chinese and not args.reveal_entry_only:
        parser.error('--chinese requires --reveal-entry-only')
    if (args.remote_input or args.dual_output) and args.orca_runtime:
        parser.error('the Orca exercise uses a native single-output session')
    if args.reveal_entry_only and (args.dual_output or args.orca_runtime):
        parser.error('--reveal-entry-only uses a single output and the AT-SPI probe')

    base = ROOT/'.local/verification'/f'desktop-items-keyboard-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    directory = home/'Desktop'
    folder = directory/'Album Folder'
    folder.mkdir(parents=True)
    document = directory/'Travel Notes.txt'
    document.write_text('opened using the desktop keyboard', encoding='utf-8')

    sources = desktop_items.workspace.sources()
    files = list((ROOT/'shell').glob('*.py')) + list((ROOT/'shell').glob('*.qml'))
    files += [Path(__file__), ROOT/'tests/clients/atspi_probe.py']
    files += [ROOT/'scripts'/name for name in ('verify-desktop-items.py', 'verify-shell-accessibility.py',
              'verify-document-recovery.py', 'verify-wallpaper.py', 'validation_orca.py', 'desktop_items_scan.py',
              'desktop_preferences.py', 'application_content.py', 'content_open_worker.py', 'filename_jump.py',
              'file_locations.py')]
    files += [ROOT/name for name in ('scripts/verify-dual-output.py', 'scripts/capture.py',
              'scripts/application_service.py', 'scripts/application_exec_gate.py', 'files/main.py',
              'files/Files.qml', 'files/scan.py', 'files/tab_session.py')]
    sources.update({str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files})
    result = dict(passed=False, chinese=args.chinese, remote=args.remote_input, dual_output=args.dual_output, checks=[], source_sha256=sources)
    if args.reveal_entry_only:
        result['reveal_entry_only'] = True

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    environment = dict(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
    if args.chinese:
        environment['LC_ALL'] = 'zh_CN.UTF-8'
        SessionProfile(profile).close()
        (profile/'config/show-desktop-items').write_text('1\n')
    product, bundle, launch = ROOT, None, helpers.launch
    try:
        run = base/'desktop'
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
            result['installed_sources'] = {
                path: hashlib.sha256((product/path).read_bytes()).hexdigest()
                for path in ('shell/DesktopItemsWindow.qml', 'shell/popup_authority.py', 'shell/content_open.py',
                             'shell/launch_actions.py', 'files/main.py', 'scripts/application_service.py')
            }
        flags = ['--profile', bundle['profile'] if bundle else args.profile]
        if args.dual_output:
            flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
        with launch(run, home, profile, demo=not args.chinese, remote=args.remote_input, extra_env=environment,
                    extra_args=flags) as (_, session):
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == (
                    product/'target'/bundle['profile']/'luma-compositor')
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
            result['running_core_sha256'] = session['compositor_build']['sha256']
            documents.install_reader(base, profile, 'wayland', product=product)
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control) if args.remote_input else None
                orca = actor = None
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    if args.chinese:
                        desk.open_app('Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
                    else:
                        desktop_items.toggled(desk, True)
                    wait(lambda: desktop_items.panel(desk, 'desktop_items'), 'real nonempty desktop items')
                    if args.reveal_entry_only:
                        actor = accessibility.Accessibility(session, run)
                        wait(lambda: actor.request('locate'), 'actual Shell accessibility bus')
                        exercise_reveal_entry(desk, actor, folder, document, record, result)
                        result['passed'] = True
                        return
                    if args.dual_output:
                        actor = accessibility.Accessibility(session, run)
                        wait(lambda: actor.request('locate'), 'actual Shell accessibility bus')
                        exercise_dual(desk, actor, base, profile, folder, document, record, product)
                        result['passed'] = True
                        return
                    note_id = next(w['id'] for w in desk.state()['windows'] if w['pid'] == session['demo_pid'])

                    def note():
                        return next(w for w in desk.state()['windows'] if w['id'] == note_id)

                    activate_window_menu(control, run, note_id, desk.send)
                    desk.click(note(), dict(x=100, y=205, width=0, height=0))
                    desk.send('type', '--clearmodifiers', '--', 'original text')
                    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'original text', 'real Notes editing')
                    activate_window_menu(control, run, note_id, desk.send, operation='fullscreen')
                    wait(lambda: note()['fullscreen'] and not note()['layout_pending'], 'actual Notes fullscreen')
                    items_id = next(w['id'] for w in desk.state()['windows'] if w['shell_panel'] == 'desktop_items')
                    assert items_id not in control.request('metrics')['presented_windows']

                    if args.orca_runtime:
                        orca = OrcaSpeech(args.orca_runtime, session, run)
                        result['orca_start'] = orca.start()
                    actor = accessibility.Accessibility(session, run)
                    result['atspi_registration'] = wait(lambda: actor.request('locate'), 'actual Shell accessibility bus')

                    def enter(name):
                        desk.send('key', 'Super_L+F3')
                        wait(lambda: pane(desk)['panel'] == 'desktop_items' and focused(desk, name),
                             'native desktop item receives focus: '+name)

                    speech = orca.checkpoint() if orca else None
                    enter(folder.name)
                    assert pane(desk)['return_window'] == note_id and not note()['visible']
                    wait(lambda: items_id in control.request('metrics')['presented_windows'], 'desktop grid is presented')
                    details = dict(panel=pane(desk))
                    if orca:
                        details['speech'] = orca.hear(speech, 'Album Folder push button')
                    record('Super+F3 enters the actual grid above the previously fullscreen Notes', **details)

                    speech = orca.checkpoint() if orca else None
                    desk.send('key', 'Down')
                    wait(lambda: focused(desk, document.name), 'Down reaches the document')
                    details = dict()
                    if orca:
                        details['speech'] = orca.hear(speech, 'Travel Notes.txt push button')
                    desk.send('key', 'Home')
                    wait(lambda: focused(desk, folder.name), 'Home reselects the first item')
                    desk.send('key', 'Tab')
                    wait(lambda: focused(desk, document.name) and grid(desk)['selected'] == document.as_uri(),
                         'Tab focuses and selects the document')
                    desk.send('key', 'shift+Tab')
                    wait(lambda: focused(desk, folder.name) and grid(desk)['selected'] == folder.as_uri(),
                         'Shift+Tab focuses and selects the folder')
                    desk.send('key', 'Tab')
                    wait(lambda: focused(desk, document.name) and grid(desk)['selected'] == document.as_uri(),
                         'Tab returns the selection to the document')
                    generation = pane(desk)['generation']
                    enter(document.name)
                    assert pane(desk)['generation'] == generation
                    record('arrow, Home and Tab navigate real item focus and repeat entry keeps selection', **details)

                    renamed = directory/'Holiday Notes.txt'
                    desk.send('keydown', 'Return')
                    try:
                        document.rename(renamed)
                        document.write_text('replacement at the previous path', encoding='utf-8')
                        wait(lambda: desktop_items.row(desk, document.name) and focused(desk, renamed.name)
                             and grid(desk)['selection'] == [renamed.as_uri()],
                             'focus and selection follow the renamed entry even when its old path is replaced')
                    finally:
                        desk.send('keyup', 'Return')
                    assert not desktop_items.presented_chooser(desk)
                    renamed_node = actor.node(renamed.name, 'push button', focused=True)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, renamed, documents.DESKTOP)
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, renamed.name),
                         'closing the chooser restores the renamed item')
                    document.unlink()
                    renamed.rename(document)
                    wait(lambda: focused(desk, document.name), 'focus follows the restored file name')
                    record('focus follows a renamed file and only a fresh Enter opens the renamed path',
                           focused_item=renamed_node['name'], role=renamed_node['role'])

                    successor = directory/'Zebra.txt'
                    successor.write_text('next desktop file', encoding='utf-8')
                    alias = directory/'Zzzz Alias.txt'
                    alias.hardlink_to(document)
                    wait(lambda: desktop_items.row(desk, alias.name) and focused(desk, document.name),
                         'adding another file and a hard link leaves the selected path focused')
                    saved = home/'saved.txt'
                    document.rename(saved)
                    wait(lambda: focused(desk, successor.name) and grid(desk)['selection'] == [successor.as_uri()],
                         'removing a hard-linked path selects the nearest slot instead of its alias')
                    saved.rename(document)
                    wait(lambda: desktop_items.row(desk, document.name) and focused(desk, successor.name),
                         'reinserting a file preserves focus on the surviving item')
                    desk.send('key', 'Up')
                    wait(lambda: focused(desk, document.name), 'Up follows the refreshed grid order')
                    successor.unlink()
                    alias.unlink()
                    wait(lambda: grid(desk)['count'] == 2 and focused(desk, document.name),
                         'removing an unfocused item preserves the selected document')
                    record('removal selects the nearest surviving slot and later updates keep the focused file')

                    desk.send('keydown', 'Return', 'key', 'Escape', 'keyup', 'Return')
                    wait(lambda: not pane(desk)['active'] and note()['active'] and note()['fullscreen'],
                         'Escape returns to the original fullscreen editor')
                    assert not desktop_items.presented_chooser(desk)
                    assert helpers.read(run/'qt-ime.json')['text'] == 'original text'
                    assert not desktop_items.workspace.model(desk)['desktop_shown']
                    record('Escape restores the original fullscreen focus and drops the held activation')

                    enter(document.name)
                    actor.node(document.name, 'push button', focused=True)
                    displaced = [(item, home/item.name) for item in (folder, document)]

                    def move_entries(away):
                        for item, parked in displaced:
                            if away:
                                item.rename(parked)
                            else:
                                parked.rename(item)

                    def seat():
                        metrics = control.request('metrics')
                        return dict(
                            physical=metrics['system_keys']['physical_keys'],
                            consumed=metrics['system_keys']['consumed_keys'],
                            pressed=metrics['keyboard_pressed_count'],
                            forwarded=metrics['keyboard_forwarded_pressed_count'],
                        )

                    desk.send('keydown', 'Return')
                    try:
                        before = wait(lambda: (keys if (keys := seat())['forwarded'] == 1 else None),
                                      'the live desktop seat has forwarded the held Return')
                        move_entries(away=True)
                        wait(lambda: not desktop_items.panel(desk, 'desktop_items') and not pane(desk)['active']
                             and note()['active'] and note()['fullscreen'],
                             'an empty desktop withdraws its grid and restores the previous fullscreen window')
                        after = seat()
                        result['empty_grid_held_return'] = dict(before=before, after=after)
                        move_entries(away=False)
                        wait(lambda: desktop_items.row(desk, document.name), 'reinserted entries publish a fresh desktop grid')
                        assert note()['active'] and not pane(desk)['active']
                    finally:
                        desk.send('keyup', 'Return')
                    assert after == dict(physical=1, consumed=1, pressed=0, forwarded=0), after
                    wait(lambda: not any(seat().values()), 'the real release drains only the physical key')
                    assert not desktop_items.presented_chooser(desk)
                    assert helpers.read(run/'qt-ime.json')['text'] == 'original text'
                    desk.send('key', 'q')
                    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'original textq',
                         'fresh text reaches the original editor without clicking it again')
                    desk.send('key', 'BackSpace')
                    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'original text', 'editor content is reset')
                    record('withdrawing the last desktop item returns original focus and isolates an outstanding key')

                    enter(document.name)
                    original = pane(desk)
                    desk.send('key', 'Return')
                    dialog, _ = desktop_items.chooser(desk, document, documents.DESKTOP)
                    move_entries(away=True)
                    wait(lambda: not desktop_items.panel(desk, 'desktop_items'), 'the grid withdraws while its chooser is open')
                    withdrawn = pane(desk)
                    assert any(w['id'] == dialog['id'] and w['active'] for w in desk.state()['windows'])
                    move_entries(away=False)
                    wait(lambda: desktop_items.row(desk, document.name), 'the grid remaps while the original chooser is still open')
                    assert desktop_items.presented_chooser(desk)['id'] == dialog['id']
                    desk.send('keydown', 'Return')
                    try:
                        wait(lambda: seat()['forwarded'] == 1, 'Return is held in the original chooser')
                        desk.send('key', 'Escape')
                        wait(lambda: not desktop_items.presented_chooser(desk) and note()['active'] and note()['fullscreen'],
                             'Escape from the detached chooser restores the original fullscreen editor')
                        after = wait(lambda: (keys if (keys := seat())['physical'] == 1 else None),
                                     'only the physically held Return remains after Escape is released')
                        result['chooser_after_grid_withdrawal'] = dict(context=withdrawn, generation=original['generation'], seat=after)
                    finally:
                        desk.send('keyup', 'Return')
                    assert withdrawn['active'] and withdrawn['generation'] == original['generation'], withdrawn
                    assert withdrawn['return_window'] == note_id and withdrawn['shell_window'] is None
                    assert after == dict(physical=1, consumed=1, pressed=0, forwarded=0), after
                    wait(lambda: not any(seat().values()), 'the released chooser key leaves the seat idle')
                    assert not pane(desk)['active'] and not grid(desk)['native_focused']
                    assert desk.window(documents.APP) is None
                    desk.send('key', 'q')
                    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'original textq', 'fresh app input follows chooser cancellation')
                    desk.send('key', 'BackSpace')
                    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'original text', 'editor content is reset again')
                    record('the original chooser stays usable when its grid remaps and returns input directly to Notes')

                    activate_window_menu(control, run, note_id, desk.send, operation='unfullscreen')
                    wait(lambda: not note()['fullscreen'] and not note()['layout_pending'], 'Notes restores before item open')
                    enter(document.name)
                    node = actor.node(document.name, 'push button', focused=True)
                    assert actor.request('press', path=node['path'])
                    desktop_items.chooser(desk, document, documents.DESKTOP)
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, document.name),
                         'chooser Escape returns to the original desktop item')
                    assert desk.window(documents.APP) is None
                    desk.send('key', 'Escape')
                    wait(lambda: note()['active'] and not pane(desk)['active'], 'second Escape restores Notes')
                    record('AT-SPI Press opens the chooser and Escape returns through the item to the original app')

                    desktop_items.wallpaper.key(desk, 'd')
                    wait(lambda: desktop_items.workspace.model(desk)['desktop_shown'], 'explicit Show Desktop')
                    enter(document.name)
                    desk.send('key', 'Escape')
                    wait(lambda: not pane(desk)['active'] and not grid(desk)['native_focused'], 'explicit desktop focus leaves')
                    assert desktop_items.workspace.model(desk)['desktop_shown']
                    enter(document.name)
                    assert pane(desk)['return_window'] is None
                    desk.send('keydown', 'Return')
                    try:
                        wait(lambda: seat()['forwarded'] == 1, 'Return is forwarded to the desktop icon')
                        move_entries(away=True)
                        wait(lambda: not desktop_items.panel(desk, 'desktop_items') and not pane(desk)['active'],
                             'the explicitly shown desktop becomes empty')
                        assert seat() == dict(physical=1, consumed=1, pressed=0, forwarded=0)
                        assert desktop_items.workspace.model(desk)['desktop_shown'] and not note()['visible']
                    finally:
                        desk.send('keyup', 'Return')
                    wait(lambda: not any(seat().values()), 'releasing the old key leaves the seat idle')
                    move_entries(away=False)
                    wait(lambda: desktop_items.row(desk, document.name), 'items return on the explicit desktop')
                    assert desktop_items.workspace.model(desk)['desktop_shown'] and not pane(desk)['active']
                    enter(document.name)
                    desk.send('key', 'Escape')
                    wait(lambda: not pane(desk)['active'], 'a new desktop focus session ends normally')
                    enter(document.name)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, document, documents.DESKTOP)
                    move_entries(away=True)
                    wait(lambda: not desktop_items.panel(desk, 'desktop_items'), 'the explicit desktop grid withdraws beneath the chooser')
                    assert pane(desk)['active'] and pane(desk)['return_window'] is None
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and not pane(desk)['active'],
                         'cancelling the chooser on the empty desktop ends navigation')
                    assert desktop_items.workspace.model(desk)['desktop_shown'] and not note()['visible']
                    move_entries(away=False)
                    wait(lambda: desktop_items.row(desk, document.name), 'desktop entries return without taking focus')
                    desktop_items.wallpaper.key(desk, 'd')
                    wait(lambda: note()['active'], 'Show Desktop restores the original application')
                    record('Escape, an empty grid and its chooser all preserve an explicitly shown desktop')

                    def resize(width, height, scale):
                        if client:
                            client.configure_output(width, height, scale)
                        else:
                            desk.send('windowsize', '--sync', session['host_window'], width, height)

                        def committed():
                            output = desk.state()['outputs'][0]
                            surface = desktop_items.panel(desk, 'desktop_items')
                            return (output['width'], output['height'], output['scale']) == (width, height, scale) and (
                                surface and surface['id'] == items_id and not surface['layout_pending']
                                and (surface['width'], surface['height']) == (width, height))

                        wait(committed, 'the desktop grid surface has the new output size')

                    enter(document.name)
                    items_id = wait(lambda: desktop_items.panel(desk, 'desktop_items'),
                                    'the remapped grid is presented before the resize')['id']
                    resize(1280, 800, 1)
                    names = [f'Work File {i:02d}.txt' for i in range(11)]
                    for name in names:
                        (directory/name).write_text(name, encoding='utf-8')
                    wait(lambda: grid(desk)['count'] == len(names) + 2, 'all extra desktop items are present')
                    desk.send('key', 'End')
                    wait(lambda: focused(desk, names[-1]), 'End selects the last desktop item')
                    generation = pane(desk)['generation']
                    scale = 1.5 if client else 1
                    resize(640, 480, scale)
                    wait(lambda: focused(desk, names[-1]), 'focused desktop item remains fully inside the smaller grid')
                    assert pane(desk)['generation'] == generation
                    actor.node(names[-1], 'push button', focused=True)
                    current = desktop_items.row(desk, names[-1])
                    assert 0 <= current['x'] and current['x'] + current['width'] <= 640
                    surface = desktop_items.panel(desk, 'desktop_items')
                    offset = surface['geometry_offset']
                    desk.send('mousemove', round((surface['x'] - offset['x'] + current['x'] + current['width']/2)*scale),
                              round((surface['y'] - offset['y'] + current['y'] + current['height']/2)*scale))
                    wait(lambda: control.request('metrics')['pointer_window'] == items_id,
                         'the revealed row is inside the desktop pointer region')
                    desk.send('mousemove', 10, 10)
                    wait(lambda: control.request('metrics')['pointer_window'] != items_id,
                         'the empty area stays outside the desktop pointer region')
                    desk.send('key', 'Up')
                    wait(lambda: focused(desk, names[-4]), 'Up uses the three columns of the resized grid')
                    desk.send('key', 'Left')
                    wait(lambda: focused(desk, names[-3]), 'Left moves across the resized right-to-left row')
                    resize(1280, 800, 1)

                    def restored_row():
                        row = desktop_items.row(desk, names[-3])
                        return row if row and row['focused'] and row['x'] >= 640 else None

                    restored = wait(restored_row, 'growing the grid keeps the same item visible at its new position')
                    assert pane(desk)['generation'] == generation
                    record('shrinking and growing the output keep keyboard focus visible and navigation follows the new columns',
                           grid_generation=generation, narrow_scale=scale, narrow_selected_row=current,
                           restored_selected_row=restored)
                    desk.send('key', 'Home', 'Tab')
                    wait(lambda: focused(desk, document.name), 'the original document is selected after resizing')
                    for name in names:
                        (directory/name).unlink()
                    wait(lambda: grid(desk)['count'] == 2 and focused(desk, document.name),
                         'removing the resize fixtures retains the original document focus')

                    names = ['Amber.txt', 'apricot.txt', 'Azalea.txt', 'Straße.txt', 'Zebra-final.txt']
                    names += [f'Middle-{i:02d}.txt' for i in range(20)]
                    for name in names:
                        (directory/name).write_text(name, encoding='utf-8')
                    resize(640, 480, scale)
                    wait(lambda: grid(desk)['count'] == len(names) + 2, 'the narrow grid contains the filename fixtures')

                    desk.send('key', 'Home', 'Tab')
                    wait(lambda: focused(desk, 'Amber.txt'), 'paging starts from the second column')
                    first_column_x = desktop_items.row(desk, 'Amber.txt')['x']
                    assert desktop_items.row(desk, 'Middle-06.txt') is None
                    desk.send('key', 'Page_Down')
                    wait(lambda: focused(desk, 'Middle-06.txt'),
                         'Page Down advances one three-row page in the narrow grid', 5)
                    assert desktop_items.row(desk, 'Middle-06.txt')['x'] == first_column_x
                    actor.node('Middle-06.txt', 'push button', focused=True)
                    desk.send('key', 'Page_Up')
                    wait(lambda: focused(desk, 'Amber.txt'), 'Page Up restores the original column and icon')
                    desk.send('key', 'Page_Up')
                    wait(lambda: focused(desk, folder.name), 'Page Up at the first page selects the first icon')
                    record('paging moves by visible rows, preserves the column and clamps at the first icon')

                    desk.send('keydown', 'Return')
                    try:
                        desk.send('key', 'Page_Down')
                        wait(lambda: focused(desk, 'Middle-05.txt'), 'paging moves focus away from the held Enter')
                    finally:
                        desk.send('keyup', 'Return')
                    assert not desktop_items.presented_chooser(desk)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, directory/'Middle-05.txt', documents.DESKTOP)
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, 'Middle-05.txt'),
                         'only a fresh Enter opens the item reached by paging')
                    record('paging cancels a held activation and a fresh Enter opens the new icon')

                    desk.send('key', 'Home')
                    wait(lambda: focused(desk, folder.name), 'the first icon starts the tall grid comparison')
                    resize(1280, 800, 1)
                    desk.send('key', 'Page_Down')
                    wait(lambda: focused(desk, 'Middle-14.txt'), 'the taller grid advances by six two-line rows')
                    desk.send('key', 'Page_Down')
                    wait(lambda: focused(desk, 'Zebra-final.txt'), 'paging clamps at the last icon of a partial page')
                    actor.node('Zebra-final.txt', 'push button', focused=True)
                    record('paging uses the resized viewport and clamps at its final partial page')
                    resize(640, 480, scale)

                    desk.send('key', 'Home', 'ctrl+a')
                    wait(lambda: focused(desk, folder.name), 'the modified letter leaves the first icon focused')
                    desk.send('key', 'a')
                    wait(lambda: focused(desk, 'Amber.txt'), 'the first letter selects the first matching filename', 5)
                    desk.send('key', 'p')
                    wait(lambda: focused(desk, 'apricot.txt'), 'successive text narrows the filename prefix', 5)
                    actor.node('apricot.txt', 'push button', focused=True)
                    desk.send('key', 'Home', 'a', 'a')
                    wait(lambda: focused(desk, 'apricot.txt'), 'repeating a single letter advances to the next match')
                    desk.send('key', 'a')
                    wait(lambda: focused(desk, 'Azalea.txt'), 'the next matching icon is selected')
                    desk.send('key', 'a')
                    wait(lambda: focused(desk, folder.name), 'repeating a single letter wraps to the matching folder')
                    desk.send('key', 'a')
                    wait(lambda: focused(desk, 'Amber.txt'), 'cycling advances through folders and files')
                    time.sleep(1.15)
                    desk.send('type', '--clearmodifiers', '--', 'STRASSE')
                    wait(lambda: focused(desk, 'Straße.txt'), 'the expired prefix is replaced and Unicode case folding matches')
                    actor.node('Straße.txt', 'push button', focused=True)
                    record('desktop typing narrows, cycles and expires a case-insensitive filename prefix', narrow_scale=scale)

                    desk.send('key', 'Home')
                    wait(lambda: focused(desk, folder.name), 'Home returns to the first icon before jumping out of view')
                    assert desktop_items.row(desk, 'Zebra-final.txt') is None
                    desk.send('keydown', 'Return')
                    try:
                        desk.send('key', 'z')
                        wait(lambda: focused(desk, 'Zebra-final.txt'), 'typing reveals the last icon while Enter is held', 5)
                    finally:
                        desk.send('keyup', 'Return')
                    actor.node('Zebra-final.txt', 'push button', focused=True)
                    assert not desktop_items.presented_chooser(desk)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, directory/'Zebra-final.txt', documents.DESKTOP)
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, 'Zebra-final.txt'),
                         'closing the chooser returns to the item found by typing')
                    record('typing scrolls to an offscreen icon and its exact path opens only on a fresh Enter')
                    for name in names:
                        (directory/name).unlink()
                    resize(1280, 800, 1)
                    wait(lambda: grid(desk)['count'] == 2, 'filename fixtures are removed before the final open')
                    desk.send('key', 'Home', 'Tab')

                    ordinary = directory/'Copied 中文 <test>.txt'
                    newline = directory/'Line\nbreak.txt'
                    raw = Path(os.fsdecode(os.fsencode(directory) + b'/Raw-\xff.txt'))
                    for entry in (ordinary, newline, raw):
                        entry.touch()
                    ordinary.write_text('opened from the desktop menu', encoding='utf-8')
                    wait(lambda: grid(desk)['count'] == 5, 'the desktop renders the three clipboard fixtures')

                    def pick_by_name(name, prefix):
                        desk.send('key', 'Super_L+F3')
                        wait(lambda: pane(desk)['active'] and grid(desk)['native_focused'], 'desktop clipboard shortcuts have grid focus')
                        desk.send('key', 'Home', 'type', '--clearmodifiers', '--', prefix)
                        wait(lambda: focused(desk, name), 'the requested clipboard fixture has keyboard focus')

                    def paste(expected):
                        desk.send('key', 'Escape')
                        wait(lambda: note()['active'] and not pane(desk)['active'], 'the original Notes receives clipboard input')
                        desk.send('key', 'ctrl+a', 'key', 'BackSpace', 'key', 'ctrl+v')
                        wait(lambda: helpers.read(run/'qt-ime.json').get('text') == expected, 'Notes contains the exact copied location', 5)

                    def clipboard_generation():
                        return control.request('metrics')['clipboard_generation']

                    def copy(shortcut, notice, *, changed=True):
                        before = clipboard_generation()
                        desk.send('key', shortcut)
                        actor.node(notice, 'label')
                        if changed:
                            wait(lambda: clipboard_generation() != before, 'the compositor receives the new clipboard offer')
                        else:
                            assert clipboard_generation() == before

                    # RFB sends the logical keysym; XTEST drives the physical key under Shift.
                    shifted_c = 'C' if client else 'c'
                    copy_path = 'ctrl+shift+' + shifted_c
                    pick_by_name(ordinary.name, 'copied')
                    copy(copy_path, 'Copied path.')
                    paste(str(ordinary))
                    pick_by_name(ordinary.name, 'copied')
                    copy('ctrl+alt+c', 'Copied URL.')
                    paste(ordinary.as_uri())
                    record('desktop keyboard shortcuts paste the exact Unicode path and escaped file URL into Notes')

                    special = ((newline, 'Line\\nbreak.txt', 'line'), (raw, 'Raw-�.txt', 'raw'))
                    for _, name, prefix in special:
                        pick_by_name(name, prefix)
                        copy(copy_path, 'Copy the URL for paths with line breaks or non-UTF-8 bytes.', changed=False)
                        paste(ordinary.as_uri())
                    for entry, name, prefix in special:
                        pick_by_name(name, prefix)
                        copy('ctrl+alt+c', 'Copied URL.')
                        paste(entry.as_uri())
                    record('file URLs preserve newlines and non-UTF-8 bytes while an unrepresentable path keeps the prior clipboard')

                    pick_by_name(ordinary.name, 'copied')
                    desk.send('keydown', 'Control_L', 'keydown', 'Shift_L', 'keydown', shifted_c,
                              'keyup', 'Shift_L', 'keyup', 'Control_L')
                    try:
                        desk.send('key', 'Home')
                        wait(lambda: focused(desk, folder.name), 'selection changes while C is held')
                    finally:
                        desk.send('keyup', shifted_c)
                    paste(raw.as_uri())
                    record('a held clipboard shortcut cannot copy from a changed desktop selection after release')

                    def icon_point(name=ordinary.name):
                        surface = desktop_items.panel(desk, 'desktop_items')
                        row = wait(lambda: desktop_items.row(desk, name), 'the menu fixture is visible')
                        assert surface
                        offset = surface['geometry_offset']
                        return (round(surface['x'] - offset['x'] + row['x'] + row['width']/2),
                                round(surface['y'] - offset['y'] + row['y'] + row['height']/2))

                    def open_pointer_menu(name=ordinary.name):
                        desk.send('mousemove', *icon_point(name), 'click', 3)

                        def menu_geometry():
                            geometry = control.request('metrics')['shell_popup_geometry']
                            return geometry if geometry and geometry['width'] > 1 and geometry['height'] > 1 else None

                        return wait(menu_geometry, 'a right click lays out the native icon menu', 5)

                    def menu_action_point(geometry, index):
                        return (round(geometry['x'] + geometry['width']/2),
                                round(geometry['y'] + geometry['height']*(index + .5)/6))

                    def click_menu_action(geometry, index, button='click'):
                        desk.send('mousemove', *menu_action_point(geometry, index), button, 1)

                    def paste_from_menu(expected):
                        wait(lambda: not control.request('metrics')['shell_popup_geometry'], 'the icon menu closed')
                        wait(lambda: note()['active'], 'the pointer menu returns to the original Notes')
                        desk.send('key', 'ctrl+a', 'key', 'BackSpace', 'key', 'ctrl+v')
                        wait(lambda: helpers.read(run/'qt-ime.json').get('text') == expected,
                             'menu clipboard text pastes into the original Notes')

                    geometry = open_pointer_menu()
                    actor.node('Open…', 'menu item')
                    click_menu_action(geometry, 0)
                    chooser, _ = desktop_items.chooser(desk, ordinary, documents.DESKTOP)
                    wait(lambda: not control.request('metrics')['shell_popup_geometry']
                         and any(w['id'] == chooser['id'] and w['active'] for w in desk.state()['windows']),
                         'the pointer menu hands focus to the exact file confirmation')
                    assert desk.window(documents.APP) is None
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and note()['active'],
                         'cancelling the pointer confirmation returns to the original Notes')
                    record('right-click Open reaches the same confirmation and Cancel returns to the original app')

                    pick_by_name(ordinary.name, 'copied')
                    context = pane(desk)
                    desk.send('key', 'Menu')
                    actor.node('Open…', 'menu item', focused=True)
                    desk.send('key', 'Return')
                    chooser, _ = desktop_items.chooser(desk, ordinary, documents.DESKTOP)
                    wait(lambda: not control.request('metrics')['shell_popup_geometry']
                         and any(w['id'] == chooser['id'] and w['active'] for w in desk.state()['windows']),
                         'the keyboard menu hands focus to the exact confirmation')
                    assert pane(desk)['generation'] == context['generation'] and pane(desk)['return_window'] == note_id
                    desk.send('key', 'Escape')
                    wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, ordinary.name),
                         'cancelling the keyboard confirmation returns to the same desktop icon')
                    actor.node(ordinary.name, 'push button', focused=True)
                    assert pane(desk)['generation'] == context['generation'] and desk.window(documents.APP) is None
                    desk.send('key', 'Escape')
                    wait(lambda: note()['active'] and not pane(desk)['active'], 'second Escape restores the keyboard origin')
                    record('keyboard Open preserves the selected icon and the original two-stage focus return',
                           generation=context['generation'], return_window=note_id)

                    pick_by_name(ordinary.name, 'copied')
                    context = pane(desk)
                    accepted = control.request('metrics')['shell_input']['popup_authority']['accepted']
                    desk.send('key', 'F10', 'key', 'ctrl+shift+F10', 'key', 'Home')
                    wait(lambda: focused(desk, folder.name), 'Home after the other F10 combinations reaches the grid')
                    metrics = control.request('metrics')
                    assert not metrics['shell_popup_geometry']
                    assert metrics['shell_input']['popup_authority']['accepted'] == accepted
                    desk.send('key', 'c')
                    wait(lambda: focused(desk, ordinary.name), 'the file is selected for Shift+F10')
                    desk.send('keydown', 'Shift_L', 'keydown', 'F10')
                    try:
                        wait(lambda: control.request('metrics')['shell_popup_geometry'],
                             'Shift+F10 opens the native icon menu', 5)
                        actor.node('Open…', 'menu item', focused=True)
                    finally:
                        desk.send('keyup', 'F10', 'keyup', 'Shift_L')
                    desk.send('key', 'Escape')
                    wait(lambda: not control.request('metrics')['shell_popup_geometry']
                         and focused(desk, ordinary.name), 'Shift+F10 menu Escape returns to the same icon')
                    actor.node(ordinary.name, 'push button', focused=True)
                    desk.send('key', 'shift+F10')
                    wait(lambda: control.request('metrics')['shell_popup_geometry'],
                         'a quick Shift+F10 press and release also opens the menu', 5)
                    desk.send('key', 'Escape')
                    wait(lambda: not control.request('metrics')['shell_popup_geometry']
                         and focused(desk, ordinary.name), 'the quick chord also restores the same icon')
                    assert pane(desk)['generation'] == context['generation']
                    metrics = control.request('metrics')
                    assert metrics['shell_input']['popup_authority']['accepted'] == accepted + 2
                    assert metrics['system_keys']['physical_keys'] == 0
                    desk.send('key', 'Escape')
                    wait(lambda: note()['active'] and not pane(desk)['active'], 'second Escape restores Notes')
                    record('only Shift+F10 opens the native icon menu and preserves both focus returns',
                           generation=context['generation'], return_window=note_id)

                    before = clipboard_generation()
                    geometry = open_pointer_menu()
                    actor.node('Copy Path', 'menu item')
                    click_menu_action(geometry, 1)
                    wait(lambda: clipboard_generation() != before, 'pointer menu publishes a new clipboard offer')
                    paste_from_menu(str(ordinary))
                    record('right-click opens the native menu on the visible icon and copies its exact path')

                    pick_by_name(ordinary.name, 'copied')
                    before = clipboard_generation()
                    desk.send('key', 'Menu')
                    wait(lambda: control.request('metrics')['shell_popup_geometry'], 'the Menu key opens the same icon menu')
                    actor.node('Open…', 'menu item', focused=True)
                    desk.send('key', 'Down')
                    actor.node('Copy Path', 'menu item', focused=True)
                    desk.send('key', 'Down')
                    actor.node('Copy File URL', 'menu item', focused=True)
                    desk.send('key', 'Return')
                    wait(lambda: clipboard_generation() != before, 'keyboard menu publishes the URL')
                    wait(lambda: focused(desk, ordinary.name), 'the same icon regains keyboard focus after the menu closes')
                    paste(ordinary.as_uri())
                    record('the Menu key, arrows and Enter copy the URL and return focus to the same icon')

                    before = clipboard_generation()
                    geometry = open_pointer_menu()
                    actor.node('Copy Path', 'menu item')
                    click_menu_action(geometry, 1, 'mousedown')
                    parked = home/ordinary.name
                    try:
                        ordinary.rename(parked)
                        wait(lambda: not desktop_items.row(desk, ordinary.name)
                             and not control.request('metrics')['shell_popup_geometry'],
                             'desktop refresh closes the menu before the held click is released')
                    finally:
                        desk.send('mouseup', 1)
                    assert clipboard_generation() == before
                    paste_from_menu(ordinary.as_uri())
                    parked.rename(ordinary)
                    record('directory refresh retires the original pointer menu and its held activation')

                    overlap = load('desktop_menu_overlap', 'verify-dual-output.py')
                    overlap.install_probe(base, profile, run, session_root=product)
                    probe = desk.open_app('Output Probe', overlap.APP)
                    x, y = icon_point()
                    desk.send('mousemove', probe['x'] + 30, probe['y'] + 15)
                    wait(lambda: control.request('metrics')['pointer_window'] == probe['id'],
                         'the pointer reaches the red client before pressing')
                    desk.send('mousedown', 1)
                    try:
                        wait(lambda: control.request('metrics')['pointer_move_window'] == probe['id'],
                             'the compositor accepts the red client move request')
                        desk.send('mousemove', x - probe['width'] + 10, y + 15)
                        placed = wait(lambda: window if (window := desk.window(overlap.APP))
                                      and window['id'] == probe['id'] and window['active']
                                      and x - 55 < window['x'] + window['width'] < x else None,
                                      'the red client moves beneath the future menu and leaves the icon uncovered')
                    finally:
                        desk.send('mouseup', 1)
                    wait(lambda: not (metrics := control.request('metrics'))['pointer_grabbed']
                         and metrics['pointer_buttons_pressed'] == 0 and metrics['pointer_move_window'] is None,
                         'the completed probe move releases the pointer')

                    def frame(name):
                        return capture(session['display'], session['xauthority'], run/name, session['host_window'])

                    original_frame = wait(
                        lambda: image if (image := frame('before-menu-overlap.png')).getpixel((x - 100, y + 35))
                        == overlap.COLOR else None, 'the relocated red client is painted before opening the menu')
                    geometry = open_pointer_menu()
                    point = (geometry['x'] + 32, menu_action_point(geometry, 1)[1])
                    assert original_frame.getpixel(point) == overlap.COLOR, (point, geometry)
                    pixel = wait(lambda: color if (color := frame('menu-overlap.png').getpixel(point)) != overlap.COLOR else None,
                                 'the visible menu is painted above the red client')
                    before = clipboard_generation()
                    desk.send('mousemove', *point, 'click', 1)
                    wait(lambda: clipboard_generation() != before and not control.request('metrics')['shell_popup_geometry'],
                         'the visible overlapping menu receives the real click')
                    assert desk.window(overlap.APP)['active']
                    activate_window_menu(control, run, note_id, desk.send)
                    paste_from_menu(str(ordinary))
                    record('a native menu paints and receives clicks above another application while its icon stays visible',
                           point=point, app_pixel=overlap.COLOR, menu_pixel=pixel,
                           probe_window=probe['id'], probe_before=overlap.rect(probe), probe_after=overlap.rect(placed))

                    def confirm_reveal(path):
                        desktop_items.chooser(desk, path, desktop_items.FOLDER_HANDLER)
                        assert desk.window('org.luma.Files') is None
                        focus_open(desk, actor, 'Show in Files')
                        desk.send('key', 'Return')

                    def revealed(path, *, readable=True, scroll=False):
                        try:
                            window = wait(lambda: w if (w := desk.window('org.luma.Files')) and w['active']
                                          and not desktop_items.presented_chooser(desk) else None,
                                          'the real Files window receives focus from the reveal confirmation')
                        except AssertionError:
                            result['reveal_entry_failure'] = reveal_entry_state(desk)
                            raise

                        def selection():
                            state = helpers.read(run/'files-state.json')
                            if state.get('path') != str(path.parent) or state.get('busy') or state.get('error'):
                                return None
                            selected = state['selected_rows']
                            if len(selected) != 1 or state['rows'][selected[0]]['name'] != path.name:
                                return None
                            ui = state.get('ui', {})
                            viewport = ui.get('listing', {})
                            row = next((row['geometry'] for row in ui.get('visibleRows', [])
                                        if row['index'] == selected[0] and row['name'] == path.name), None)
                            if row and viewport and viewport['y'] <= row['y'] and (
                                    row['y'] + row['height'] <= viewport['y'] + viewport['height']):
                                return state

                        try:
                            state = wait(selection, 'the exact original item is the visible Files selection')
                        except AssertionError:
                            state = helpers.read(run/'files-state.json')
                            ui = state.get('ui', {})
                            result['files_reveal_failure'] = dict(expected=path.name, path=state.get('path'),
                                error=state.get('error'), busy=state.get('busy'), selected=state.get('selected_rows'),
                                selected_names=[state['rows'][i]['name'] for i in state.get('selected_rows', [])],
                                viewport=ui.get('listing'), scroll=ui.get('contentY'), visible=ui.get('visibleRows'))
                            raise
                        resized = {}
                        if scroll:
                            before_height = state['ui']['listing']['height']
                            assert state['ui']['contentY'] > before_height
                            frame = state['ui']['resizeFrame']
                            bottom = next(handle for handle in frame['handles'] if handle['name'] == 'bottom')
                            offset = window['geometry_offset']
                            x = round(window['x'] - offset['x'] + frame['origin']['x'] + bottom['x'] + bottom['w']/2)
                            y = round(window['y'] - offset['y'] + frame['origin']['y'] + bottom['y'] + bottom['h']/2)
                            desk.send('mousemove', x, y, 'mousedown', 1)
                            try:
                                wait(lambda: helpers.read(run/'files-state.json')['ui']['resizeFrame']['lastRequest']
                                     == {'edges': bottom['edges'], 'sent': True}, 'the actual Files resize starts')
                                desk.send('mousemove', x, y - 64)
                                wait(lambda: helpers.read(run/'files-state.json')['ui']['listing']['height'] < before_height - 32,
                                     'the real resize shrinks the Files viewport')
                            finally:
                                desk.send('mouseup', 1)
                            state = wait(selection, 'the same Files selection stays fully visible after shrinking')
                            resized = dict(viewport_before=before_height, viewport_after=state['ui']['listing']['height'])
                        detail = state['rows'][state['selected_rows'][0]]
                        assert detail['readable'] == readable
                        desk.click(window, state['ui']['chrome']['close'])
                        wait(lambda: not desk.window('org.luma.Files'), 'the revealed Files window closes')
                        return dict(folder=state['path'], selected=path.name, window=window['id'],
                                    readable=detail['readable'], directory=detail['directory'],
                                    link=detail['link'], scroll_y=state['ui']['contentY'], **resized)

                    def choose_reveal_with_keys():
                        desk.send('key', 'shift+F10')
                        actor.node('Open…', 'menu item', focused=True)
                        desk.send('key', 'Up')
                        actor.node('Cut Item', 'menu item', focused=True)
                        desk.send('key', 'Up')
                        actor.node('Show in Files…', 'menu item', focused=True)
                        desk.send('key', 'Return')

                    geometry = open_pointer_menu(ordinary.name)
                    actor.node('Show in Files…', 'menu item')
                    click_menu_action(geometry, 4)
                    confirm_reveal(ordinary)
                    record('pointer Show in Files opens the desktop folder with the exact Unicode file selected',
                           **revealed(ordinary))

                    pick_by_name(folder.name, 'album')
                    choose_reveal_with_keys()
                    confirm_reveal(folder)
                    record('Shift+F10 Show in Files selects the folder row without entering that folder', **revealed(folder))

                    geometry = open_pointer_menu(ordinary.name)
                    click_menu_action(geometry, 4)
                    desktop_items.chooser(desk, ordinary, desktop_items.FOLDER_HANDLER)
                    focus_open(desk, actor, 'Show in Files')
                    parked = home/'original reveal file'
                    ordinary.rename(parked)
                    try:
                        ordinary.write_text('same name, different item', encoding='utf-8')
                        desk.send('key', 'Return')
                        wait(lambda: 'changed' in desktop_items.shell(desk)['content_open']['message'].lower(),
                             'the execution gate rejects the same-name replacement before Files opens')
                        assert desk.window('org.luma.Files') is None
                        desk.send('key', 'Escape')
                        wait(lambda: not desktop_items.presented_chooser(desk), 'the stale reveal can be dismissed')
                    finally:
                        parked.replace(ordinary)
                    record('replacing a file after selecting Show in Files cannot select or launch the replacement')

                    locked = directory/'Zulu 只供定位.txt'
                    restricted = home/'restricted directory'
                    alias = directory/'Restricted directory link'
                    fillers = [directory/f'Entry {n:02}.txt' for n in range(40)]
                    for filler in fillers:
                        filler.touch()
                    locked.write_text('the selected file cannot be read', encoding='utf-8')
                    locked.chmod(0)
                    restricted.mkdir(mode=0)
                    alias.symlink_to(restricted, target_is_directory=True)
                    assert not os.access(locked, os.R_OK) and not os.access(restricted, os.R_OK | os.X_OK)
                    try:
                        wait(lambda: grid(desk)['count'] == 47, 'desktop publishes the large directory and restricted rows')
                        pick_by_name(locked.name, 'zulu')
                        choose_reveal_with_keys()
                        try:
                            confirm_reveal(locked)
                        except AssertionError:
                            result['restricted_reveal_error'] = desktop_items.shell(desk)['content_open']['message']
                            raise
                        record('Show in Files scrolls to an unreadable file and selects only its visible row',
                               **revealed(locked, readable=False, scroll=True))

                        pick_by_name(alias.name, 'restricted')
                        choose_reveal_with_keys()
                        confirm_reveal(alias)
                        alias_result = revealed(alias, readable=False)
                        assert alias_result['link'] and alias_result['directory']
                        record('Show in Files selects the link in Desktop with a non-traversable directory target',
                               **alias_result)

                        pick_by_name(locked.name, 'zulu')
                        desk.send('key', 'Menu')
                        actor.node('Open…', 'menu item', focused=True)
                        desk.send('key', 'Return')

                        def open_was_denied():
                            content = desktop_items.shell(desk)['content_open']
                            ui = content['ui']
                            return (bool(content['request']) and ui.get('request') == content['request']
                                    and 'Permission denied' in content['message'] and not ui['open']['enabled'])

                        wait(open_was_denied, 'opening the unreadable file disables this confirmation')
                        assert desk.window(documents.APP) is None and desk.window('org.luma.Files') is None
                        desk.send('key', 'Escape')
                        wait(lambda: not desktop_items.presented_chooser(desk) and focused(desk, locked.name),
                             'cancelling the failed Open hands back to the original icon')
                        record('ordinary Open still refuses the unreadable file and restores the selected desktop icon')
                    finally:
                        alias.unlink()
                        restricted.chmod(0o700)
                        restricted.rmdir()
                        locked.unlink()
                        for filler in fillers:
                            filler.unlink()
                    wait(lambda: grid(desk)['count'] == 5, 'only the original desktop fixtures remain')

                    desk.send('key', 'Super_L+F3', 'key', 'Home')
                    wait(lambda: pane(desk)['active'] and focused(desk, folder.name), 'the folder has keyboard focus')
                    desk.send('key', 'Menu')
                    actor.node('Open…', 'menu item', focused=True)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, folder, desktop_items.FOLDER_HANDLER)
                    assert desk.window('org.luma.Files') is None
                    focus_open(desk, actor)
                    desk.send('key', 'Return')
                    files_window = wait(lambda: desk.window('org.luma.Files'), 'confirming the folder opens real Files')
                    wait(lambda: helpers.read(run/'files-state.json').get('path') == str(folder),
                         'Files opens the exact desktop folder chosen from the menu')
                    assert files_window['app_id'] == 'org.luma.Files'
                    record('confirming Open on a desktop folder starts Files at the original path')

                    pick_by_name(ordinary.name, 'copied')
                    desk.send('key', 'Menu')
                    actor.node('Open…', 'menu item', focused=True)
                    desk.send('key', 'Return')
                    desktop_items.chooser(desk, ordinary, documents.DESKTOP)
                    focus_open(desk, actor)
                    desk.send('key', 'Return')
                    reader = wait(lambda: w if (w := desk.window(documents.APP)) and w['active']
                                  and not desktop_items.presented_chooser(desk) else None,
                                  'the original file becomes the active managed reader')
                    assert reader['title'] == ordinary.read_text()
                    desk.send('key', 'ctrl+q')
                    wait(lambda: not any(w['id'] == reader['id'] for w in desk.state()['windows']),
                         'the menu-launched reader exits before the existing Space open regression')
                    record('confirming Open on a desktop file loads its exact content in the selected handler')

                    for entry in (ordinary, newline, raw):
                        entry.unlink()
                    wait(lambda: grid(desk)['count'] == 2, 'clipboard fixtures are removed')

                    desk.send('key', 'Super_L+F3')
                    wait(lambda: pane(desk)['active'] and grid(desk)['native_focused'], 'the clean grid is focused')
                    desk.send('key', 'Home', 'Tab')
                    enter(document.name)
                    desk.send('key', 'space')
                    desktop_items.chooser(desk, document, documents.DESKTOP)
                    focus_open(desk, actor)
                    desk.send('key', 'Return')
                    target = wait(lambda: desk.window(documents.APP), 'managed reader opens from keyboard confirmation')
                    assert target['title'] == document.read_text()
                    record('Space and keyboard confirmation open the original document through the normal launch path')
                finally:
                    if actor:
                        actor.close()
                    if orca:
                        assert orca.close()
                    if client:
                        client.close(control)
        result['passed'] = True
    except BaseException:
        result['passed'] = False
        raise
    finally:
        passed = result['passed']
        if bundle is not None:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
        if passed and not result['passed']:
            raise AssertionError('the installed bundle changed during verification')


if __name__ == '__main__':
    main()
