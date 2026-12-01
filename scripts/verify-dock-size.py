#!/usr/bin/env python3
"""Exercise Dock size or position through Settings and check live geometry and pointer input."""
import argparse
import json
from pathlib import Path
import runpy
import sys
import tempfile

from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SIZES = {'small': (448, 76), 'medium': (520, 88), 'large': (616, 104)}
POSITIONS = ('left', 'bottom', 'right')
NOTES = 'org.luma.Probe'
SETTINGS = 'org.luma.Settings'
RECT = ('x', 'y', 'width', 'height')
PINS = [entry+'.desktop' for entry in ('org.luma.Notes', SETTINGS, 'org.luma.Files', 'org.luma.Terminal')]


def exercise(desk, profile, phase, record, *, position=False):
    def output():
        return desk.state()['outputs'][0]

    def dock():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), {})

    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def move(x, y):
        scale = output()['scale']
        desk.send('mousemove', round(x * scale), round(y * scale))

    def edge(side='bottom'):
        out = output()
        if side == 'bottom':
            move(out['width']/2, out['height']-2)
        else:
            move(2 if side == 'left' else out['width']-2, (out['height']+28)/2)

    def hidden():
        return wait(lambda: d if (d := dock()).get('visible') is False else None, 'the Dock is hidden')

    def layout(size, *, side='bottom', auto_hide=False, shown=True, note=None):
        def check():
            state = desk.state()
            out = state['outputs'][0]
            panel = dock()
            out_width, out_height = out['width'], out['height']
            length, thickness = SIZES[size]
            reserved = 0 if auto_hide else thickness+32
            if side == 'bottom':
                length = min(length, out_width-32)
                dock_rect = ((out_width-length)//2, out_height-thickness-16, length, thickness)
                work = dict(x=0, y=28, width=out_width, height=out_height-28-reserved)
            else:
                length = min(length, out_height-60)
                x = 16 if side == 'left' else out_width-thickness-16
                dock_rect = (x, 28+(out_height-28-length)//2, thickness, length)
                work = dict(x=reserved if side == 'left' else 0, y=28,
                            width=out_width-reserved, height=out_height-28)
            if not panel or panel['visible'] is not shown:
                return None
            if (state['dock_size'] != size or state['dock_auto_hide'] is not auto_hide
                    or tuple(panel[key] for key in RECT) != dock_rect
                    or state['dock_position'] != side or out['work_area'] != work):
                return None
            if shown:
                buffer = panel['buffer']
                if (buffer['width'], buffer['height']) != tuple(round(d*out['scale']) for d in dock_rect[2:]):
                    return None
                if panel['id'] not in desk.control.request('metrics')['presented_windows']:
                    return None
            if note:
                client = desk.window(NOTES) or {}
                if (client.get('id') != note or client['layout_pending'] or not client['maximized']
                        or {key: client[key] for key in RECT} != out['work_area']):
                    return None
            return panel
        return wait(check, f'{size} {side} Dock and its actual work area settle')

    def native_popup(panel, side):
        def committed():
            frame = desk.control.request('metrics')['shell_popup_geometry']
            return frame if frame and frame['width'] > 0 and frame['height'] > 0 else None

        frame = wait(committed, 'the actual focused popup has presented geometry')
        out = output()
        assert frame['x'] >= 0 and frame['x']+frame['width'] <= out['width'], frame
        assert frame['y'] >= 0 and frame['y']+frame['height'] <= out['height'], frame
        if side == 'left':
            assert frame['x'] >= panel['x']+panel['width'], frame
        if side == 'right':
            assert frame['x']+frame['width'] <= panel['x'], frame

    def real_launcher(panel, size, side='bottom'):
        expected = round(54*SIZES[size][1]/88)
        height = 38 if side != 'bottom' and panel['height'] < 280 else expected
        def ready():
            ui = shell().get('switcher_ui', {})
            button = ui.get('buttons', {}).get('launcher', {})
            if button.get('visible') and button['width'] == expected and button['height'] == height:
                return button
        box = wait(ready, 'Launcher button size follows the new committed Dock height')
        desk.click(panel, box)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'),
             'the actual new Launcher hitbox opens a focused popup')
        if side != 'bottom':
            native_popup(panel, side)
        desk.send('key', 'Escape')
        wait(lambda: not shell().get('catalog_popup_visible'), 'the new Launcher closes normally')

    def keyboard_panel(expanded):
        def positioned():
            state = desk.state()
            model, out = state['screen_keyboard'], state['outputs'][0]
            panel = next((w for w in state['windows'] if w['shell_panel'] == 'screen_keyboard'
                          and w['visible'] and w['buffer']), None)
            if (panel and model['expanded'] is expanded and [panel['width'],panel['height']] == model['size']
                    and panel['y']+panel['height'] == out['height']-104-32):
                return panel, model
        return wait(positioned, 'screen keyboard fits above the actual Large Dock')

    def settings_hit(name):
        for _ in range(18):
            wait(lambda: not settings()['scrolling'], 'Settings scrolling settles before hit testing')
            view = settings()
            box, viewport = view[name], view['viewport']
            window = desk.window(SETTINGS)
            if box['y'] >= viewport['y'] and box['y']+box['height'] <= view['window_height']:
                desk.click(window, box)
                return
            offset = window['geometry_offset']
            move(window['x']-offset['x']+viewport['x']+viewport['width']/2,
                 window['y']-offset['y']+viewport['y']+viewport['height']/2)
            previous = view['content_y']
            desk.send('click', 5 if box['y']+box['height'] > view['window_height'] else 4)
            wait(lambda: settings()['content_y'] != previous, 'scroll to the actual Settings control')
        raise AssertionError(f'Settings control is outside the viewport: {name}')

    def choose(preference, values, value):
        settings_hit(preference+'_control')
        wait(lambda: settings()[preference+'_popup'], f'the real {preference} list opens')
        target = values.index(value)
        for _ in values:
            highlighted = settings()[preference+'_highlighted']
            if highlighted == target:
                break
            desk.send('key', 'Down' if highlighted < target else 'Up')
            wait(lambda: settings()[preference+'_highlighted'] != highlighted,
                 f'the {preference} list highlights the next option')
        assert settings()[preference+'_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: settings()[preference] == value, f'Settings saves {value}')

    def ui():
        return shell()['switcher_ui']

    def focus(target):
        def ready():
            view = ui()
            return view['dock_focus'] == target and any(
                row['key'] == target and row['focused'] and row['in_view'] for row in view['dock_controls'])
        wait(ready, f'{target} has actual focus and is visible')

    def step(key, target):
        desk.send('key', key)
        focus(target)
        assert not any(menu['visible'] for menu in ui()['window_menus'])

    def pin_keys():
        keys = {item['pin_id']: item['key'] for item in ui()['dock_buttons']}
        return [keys[pin] for pin in PINS]

    def saved_pins(expected, description):
        wait(lambda: [item['pin_id'] for item in shell()['dock_applications'] if item['pinned']] == expected,
             description)
        assert read_private_json(profile/'config/luma/dock-pins.json', 4096) == dict(version=1, entries=expected)

    def dock_boundaries(side):
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        last = pin_keys()[-1]
        step('End', last)
        step('Home', 'launcher')
        assert ui()['dock_scroll']['position'] == 0
        desk.send('key', 'space')
        wait(lambda: ui()['catalog_popup_native_focused'], 'Space opens the Launcher reached with Home')
        desk.send('key', 'Escape')
        focus('launcher')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave the real Dock navigation')
        record(f'{side} Dock Home and End jump to the first and last controls and Space opens Launcher')

    def side_navigation(panel, note):
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        first, second, third, last = pin_keys()
        assert ui()['dock_scroll']['position'] == 0
        assert not next(row['in_view'] for row in ui()['dock_controls'] if row['key'] == last)
        step('End', last)
        assert ui()['dock_scroll']['position'] > 0
        step('Home', 'launcher')
        assert ui()['dock_scroll']['position'] == 0
        record('compact sidebar Home and End reveal the first and last rows without opening a menu')
        rows = ('apps', 'windows', 'desktops', 'top-menus', first)
        for target in rows:
            step('Down', target)
        step('Tab', first.replace('application:', 'chooser:'))
        step('Down', second)
        step('Down', third)
        step('Down', last)
        assert ui()['dock_scroll']['position'] > 0
        for target in (third, second, first):
            step('Up', target)
        assert ui()['dock_scroll']['position'] == 0
        record('vertical arrows visit clipped rows while Tab can enter the inline chooser')

        def active_menu():
            return next((menu for menu in ui()['window_menus'] if menu['visible'] and menu['native_focused']
                         and any(item['window'] == str(note) for item in menu['items'])), None)

        before = desk.control.request('metrics')['shell_input']['popup_authority']['accepted']
        for key in ('F10', 'ctrl+shift+F10'):
            desk.send('key', key)
        step('Down', second)
        step('Up', first)
        assert desk.control.request('metrics')['shell_input']['popup_authority']['accepted'] == before
        openings = []
        for key in ('shift+F10', 'Menu'):
            desk.send('key', key)
            menu = wait(active_menu, f'{key} opens a native menu for the original window')
            assert menu['opening'] and menu['opening'] not in openings
            openings.append(menu['opening'])
            native_popup(panel, 'right')
            desk.send('key', 'Escape')
            focus(first)
            assert not any(menu['visible'] for menu in ui()['window_menus'])
        record('only the menu shortcuts open native window menus and Escape returns to the selected row')

        def move_pin(action, label, key, expected):
            def focus_flags(menu):
                footer = ['desktop_action_toggle', 'pin_action', 'pin_move_left', 'pin_move_right']
                return tuple(row['focused'] for row in menu['items'] + menu['state_controls'] +
                             [menu[control] for control in footer])

            desk.send('key', 'shift+F10')
            menu = wait(active_menu, f'the same sidebar row opens {label}')
            assert menu[action]['visible'] and menu[action]['name'] == label
            original = menu['opening']
            for _ in range(len(focus_flags(menu))):
                if menu[action]['focused']:
                    break
                before = focus_flags(menu)
                desk.send('key', 'Tab')
                menu = wait(lambda: current if (current := active_menu()) and focus_flags(current) != before else None,
                            f'Tab progresses toward {label}')
            assert menu[action]['focused'] and menu[action]['in_view'] and menu['opening'] == original
            desk.send('key', key)
            saved_pins(expected, f'{label} saves the expected order')
            focus(first)
            assert not any(menu['visible'] for menu in ui()['window_menus'])

        move_pin('pin_move_right', 'Move Down', 'space', [PINS[1], PINS[0], *PINS[2:]])
        move_pin('pin_move_left', 'Move Up', 'KP_Enter', PINS)
        desk.send('key', 'space')
        wait(lambda: (window := desk.window(NOTES)) and window['id'] == note and window['active'],
             'the same Notes window is activated from the moved pin')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'activation leaves Dock navigation')
        record('Space and keypad Enter reorder the compact sidebar and the original Notes remains activatable')
        settings_window = desk.window(SETTINGS)
        activate_window_menu(desk.control, desk.run, settings_window['id'], desk.send)
        wait(lambda: desk.window(SETTINGS)['active'], 'the original Settings window regains focus for later checks')

    def vertical_reorder(panel):
        def ui():
            return shell()['switcher_ui']

        def pointer(x, y):
            offset = panel['geometry_offset']
            move(panel['x']-offset['x']+x, panel['y']-offset['y']+y)

        view = ui()
        area, scroll = view['dock_area'], view['dock_scroll']
        assert scroll['vertical'] and scroll['content_height'] > scroll['viewport_height'], scroll
        x = area['x']+area['width']/2
        pointer(x, area['y']+area['height']/2)
        desk.send('click', 5)
        wait(lambda: ui()['dock_scroll']['position'] > 0, 'the wheel scrolls vertically')
        desk.send('click', 4)
        wait(lambda: ui()['dock_scroll']['position'] == 0, 'the wheel returns to the first pin')
        record('the actual wheel scrolls the clipped sidebar on its vertical axis')

        grip = next(item['pin_grip'] for item in ui()['dock_buttons'] if item['pin_id'] == PINS[0])
        assert grip['visible'] and area['y'] <= grip['y'] < area['y']+area['height'], grip
        pointer(grip['x']+grip['width']/2, grip['y']+grip['height']/2)
        desk.send('mousedown', 1)
        try:
            pointer(x, area['y']+area['height']-8)
            wait(lambda: (drag := ui()['dock_pin_drag'])['active'] and drag['source'] == PINS[0]
                 and drag['anchor'] == PINS[-1] and drag['after'], 'dragging down scrolls to the last insertion point')
            assert ui()['dock_scroll']['position'] > 0
        finally:
            desk.send('mouseup', 1)
        expected = PINS[1:]+PINS[:1]
        saved_pins(expected, 'the actual drag moves the first pin to the end')
        record('dragging to the bottom of the sidebar auto-scrolls and saves the new pin order')

    if phase == 'reopen':
        size, side = ('medium', 'right') if position else ('large', 'bottom')
        layout(size, side=side, auto_hide=True, shown=False)
        hidden()
        edge(side)
        real_launcher(layout(size, side=side, auto_hide=True), size, side)
        if position:
            saved_pins(PINS[1:]+PINS[:1], 'the reopened sidebar reloads the saved pin order')
        record(f'reopening the profile keeps the {size} {side} Dock and auto-hide')
        return

    original = layout('medium')
    assert desk.control.request('set_dock_layout', auto_hide=False, size='small')['reason'] == 'shell_registration_required'
    note = desk.open_app('Luma Notes', NOTES, desktop_id='org.luma.Notes.desktop')['id']
    activate_window_menu(desk.control, desk.run, note, desk.send, operation='maximize')
    layout('medium', note=note)
    desk.open_app('System Settings', SETTINGS)
    wait(lambda: settings().get('appearance'), 'the actual Appearance navigation is ready')
    settings_hit('appearance')
    wait(lambda: settings()['section'] == 'appearance', 'Settings opens the Appearance page')

    if position:
        for side in ('left', 'right', 'bottom', 'right'):
            choose('dock_position', POSITIONS, side)
            panel = layout('medium', side=side, note=note)
            assert (panel['id'], panel['pid']) == (original['id'], original['pid'])
            real_launcher(panel, 'medium', side)
            if side != 'bottom':
                desk.click(panel, shell()['switcher_ui']['buttons']['desktops'])
                wait(lambda: shell()['switcher_ui']['workspace_menu']['native_focused'],
                     'the side Dock opens the real Workspaces menu')
                native_popup(panel, side)
                desk.send('key', 'Escape')
                wait(lambda: not shell()['switcher_ui']['workspace_menu']['visible'],
                     'the Workspaces menu closes normally')
            record(f'{side} updates the reserved space, same Dock and real popup hitboxes')
            if side != 'right':
                dock_boundaries(side)

        if desk.remote:
            desk.remote.configure_output(640, 480, 1.5)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
        wait(lambda: (output()['width'], output()['height']) == (640, 480), 'compact desktop applies')
        panel = layout('medium', side='right', note=note)
        assert panel['height'] == 420
        real_launcher(panel, 'medium', 'right')
        side_navigation(panel, note)
        vertical_reorder(panel)

        if not desk.remote:
            desk.send('windowsize', '--sync', desk.session['host_window'], 320, 280)
            wait(lambda: (output()['width'], output()['height']) == (320, 280), 'the short desktop applies')
            short = layout('medium', side='right')
            assert short['height'] == 220
            real_launcher(short, 'medium', 'right')
            wait(lambda: shell()['switcher_ui']['dock_scroll']['viewport_height'] >= 54,
                 'the compact sidebar still fits at least one application button')
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
            wait(lambda: (output()['width'], output()['height']) == (640, 480), 'compact desktop restored')
            layout('medium', side='right', note=note)
            record('the 320×280 desktop keeps one whole application button and a usable Launcher')

        settings_hit('dock_auto_hide_control')
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        edge('bottom')
        edge('left')
        hidden()
        edge('right')
        real_launcher(layout('medium', side='right', auto_hide=True, note=note), 'medium', 'right')
        move(320, 190)
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        choose('dock_position', POSITIONS, 'left')
        layout('medium', side='left', auto_hide=True, shown=False, note=note)
        edge('right')
        hidden()
        edge('left')
        real_launcher(layout('medium', side='left', auto_hide=True, note=note), 'medium', 'left')
        move(320, 190)
        layout('medium', side='left', auto_hide=True, shown=False, note=note)
        choose('dock_position', POSITIONS, 'right')
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        configuration = SESSION['read'](profile/'config/luma/appearance.json')
        assert configuration['dock_position'] == 'right' and configuration['dock_auto_hide'] is True
        record('only the configured edge reveals the sidebar while maximized apps retain the full width')
        return

    for size in ('small', 'large', 'medium', 'large'):
        choose('dock_size', tuple(SIZES), size)
        panel = layout(size, note=note)
        assert (panel['id'], panel['pid']) == (original['id'], original['pid'])
        real_launcher(panel, size)
        record(f'live {size} size preserves the Dock identity, app geometry and Launcher click')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
    wait(lambda: (output()['width'], output()['height']) == (640, 480), 'narrow desktop is actually applied')
    clipped = layout('large', note=note)
    assert clipped['width'] == 608
    real_launcher(clipped, 'large')
    record('the narrow output limits width while preserving the chosen height and real pointer target')

    pill, _ = keyboard_panel(False)
    desk.click(pill, dict(x=0, y=0, width=pill['width'], height=pill['height']))
    keyboard, model = keyboard_panel(True)
    hide = next(key for key in model['keys'] if key['label'] == 'Hide')
    cell = dict(x=hide['x']*keyboard['width']/model['columns'],
                y=hide['row']*keyboard['height']/model['rows'],
                width=hide['span']*keyboard['width']/model['columns'],
                height=keyboard['height']/model['rows'])
    desk.click(keyboard, cell)
    keyboard_panel(False)
    record('the screen keyboard opens and closes at its new hitboxes above the Large Dock')

    settings_hit('dock_auto_hide_control')
    layout('large', auto_hide=True, shown=False, note=note)
    edge()
    real_launcher(layout('large', auto_hide=True, note=note), 'large')
    move(600, 190)
    layout('large', auto_hide=True, shown=False, note=note)
    configuration = SESSION['read'](profile/'config/luma/appearance.json')
    assert configuration['dock_size'] == 'large' and configuration['dock_auto_hide'] is True
    record('auto-hide keeps the full work area and reveals the chosen size from the bottom edge')

    if desk.remote:
        reply = desk.remote.configure_output(640, 480, 2)
        wait(lambda: output()['presented_configuration_id'] == reply['configuration_id']
             and output()['scale'] == 2, 'the 2x output is actually presented')
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 320, 480)
        wait(lambda: output()['width'] == 320, 'the narrow native output really reaches 320 px')
    hidden()
    edge()
    real_launcher(layout('large', auto_hide=True), 'large')
    record('Large auto-hide stays reachable at 2x RFB scale or on a 320 px native output')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--position', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    prefix = 'dock-position-' if args.position else 'dock-size-'
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
    print(root, flush=True)
    result = dict(passed=False, remote_input=args.remote_input, checks=[], compositor={})
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='profile-', dir=root) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            if args.position:
                config = profile/'config/luma'
                config.mkdir(mode=0o700)
                write_private_json(config/'dock-pins.json', dict(version=1, entries=PINS))
            for phase in ('create', 'reopen'):
                run = root/phase
                with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                       launcher=launcher, session_root=product,
                                       extra_args=('--profile', 'release', '--with-screen-keyboard')) as (_, session):
                    result['compositor'][phase] = session['compositor_build']
                    if args.installed_bundle:
                        core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                        assert core.is_relative_to(product), core
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            exercise(SESSION['Desktop'](run, session, control, remote), profile, phase,
                                     record, position=args.position)
                        finally:
                            if remote:
                                remote.close(control)
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
