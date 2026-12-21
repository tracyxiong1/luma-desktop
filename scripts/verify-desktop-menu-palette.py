#!/usr/bin/env python3
"""Check real Launcher and workspace menu colors across live appearance changes."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PALETTE = runpy.run_path(str(ROOT/'scripts/verify-dock-menu-palette.py'))
HELPERS, NOTES = PALETTE['HELPERS'], PALETTE['NOTES']
rgb = PALETTE['rgb']


def exercise(desk, preference, source, base, result, section, keyboard_top=False):
    scale = result['scale']
    position = result['position']

    def sample(image, box, panel, ink, **kwargs):
        physical = {k: box[k]*scale for k in ('x', 'y', 'width', 'height')}
        origin = {k: (panel[k]-panel['geometry_offset'][k])*scale for k in ('x', 'y')}
        return PALETTE['sample'](image, physical, dict(origin, geometry_offset=dict(x=0, y=0)), ink, **kwargs)

    if desk.remote:
        desk.remote.configure_output(1120, 760, scale)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 1120 and out['scale'] == scale, 'RFB presents the test viewport')

    def shell():
        return HELPERS.read(desk.run/'shell-state.json')

    def window(role):
        return next(w for w in desk.state()['windows'] if w.get('shell_panel') == role and w['visible'])

    dock = wait(lambda: window('dock') if shell().get('switcher_ui', {}).get('buttons') else None, 'Dock ready')
    desk.send('key', 'Super_L+F6')
    wait(lambda: shell().get('shell_root_focused')
         and shell()['switcher_ui']['dock_focus'] == 'launcher', 'keyboard focuses the Dock Launcher')
    desk.send('key', 'space')
    wait(lambda: shell().get('switcher_ui', {}).get('catalog_actions', {}).get('search_focused'),
         'Launcher search has focus')
    desk.send('type', '--clearmodifiers', '--', NOTES.DESKTOP)
    wait(lambda: (view := shell()['switcher_ui']['catalog_actions'])['result_desktop_id'] == NOTES.DESKTOP
         and view['result']['enabled'], 'real Notes catalog result is ready')
    if section == 'workspace':
        desk.send('key', 'Return')
        note = wait(lambda: (editor := desk.window(NOTES.APP)) and editor['active'] and editor,
                    'the original Notes has focus')
        desk.click(window('dock'), shell()['switcher_ui']['buttons']['desktops'])

    if section == 'launcher':
        def menu():
            ui = shell().get('switcher_ui', {})
            view = ui.get('catalog_actions', {})
            if ui.get('catalog_popup_native_focused') and view.get('result_in_view'):
                return view

        desk.send('key', 'Down')
        initial = wait(lambda: (view := menu()) and not view['search_focused'] and view, 'original Notes result has focus')

        def measure(image, view, colors):
            details = view['result_title']
            title = details.get('geometry') or dict(view['result'], x=view['result']['x']+55, width=160)
            measured = {'result': sample(image, title, dock, colors['text'])}
            for key, ink in (('detail', 'muted'), ('action', 'text')):
                if key in details and details[key]['visible']:
                    measured[key] = sample(image, details[key], dock, colors[ink])
            if view.get('search', {}).get('visible'):
                measured['search'] = sample(image, view['search'], dock, colors['text'])
            return measured, (measured['result']['background'] == rgb(colors['selection'])
                              and measured.get('search', {}).get('background') == rgb(colors['surface']))
    else:
        def menu():
            view = shell().get('switcher_ui', {}).get('workspace_menu', {})
            if view.get('native_focused') and view.get('focused_action') == 'New Desktop':
                return view

        initial = wait(menu, 'New Desktop is focused in the native Dock menu')
        dock = window('dock')
        if 'bundle' not in result:
            def placed():
                popup = desk.control.request('metrics').get('shell_popup_geometry')
                if not popup:
                    return None
                button = shell()['switcher_ui']['buttons']['desktops']
                if position == 'bottom':
                    center = dock['x'] + button['x'] + button['width']/2
                    if abs(popup['x'] + popup['width']/2 - center) > 1:
                        return None
                    gap = dock['y'] - popup['y'] - popup['height']
                elif position == 'left':
                    gap = popup['x'] - dock['x'] - dock['width']
                else:
                    gap = dock['x'] - popup['x'] - popup['width']
                return popup if gap == 8 else None
            result['placement'] = wait(placed, 'Spaces aligns with its Dock anchor and 8px gap')
            result['checks'].append('Spaces placement matches '+position)

        def measure(image, view, colors):
            actions = {row['name']: row for row in view['actions']}
            first, disabled = actions['New Desktop'], actions['Send current window to Desktop 1']
            assert first['visible'] and first['enabled'] and disabled['visible'] and not disabled['enabled']
            secondary = source['material']['glassMenuInk'][scheme] if glass else colors
            measured = {
                'create': sample(image, first['geometry'], dock, colors['text'], border=colors['focus']),
                'disabled': sample(image, disabled['geometry'], dock, secondary['disabled']),
            }
            if 'bundle' not in result:
                selection = source['highContrastColors']['dark'] if contrast else source['colors']['light']
                measured['create'] = sample(image, first['geometry'], dock, selection['onAccent'])
                for label, key in [('Show Desktop', 'D'), ('Window Overview', 'F9'), ('Application Overview', 'F10')]:
                    row = actions[label]
                    assert row['shortcut'] == 'Super+' + key and row['shortcut_text'] == '⌘ ' + key
                    box = row['geometry']
                    measured[label] = sample(image, dict(box, x=box['x']+box['width']-68, width=64),
                                             dock, secondary['muted'])
                if glass:
                    # The disabled row must share the same material as its outer margin.
                    box = disabled['geometry']
                    x = dock['x'] - dock['geometry_offset']['x'] + box['x'] + box['width']
                    y = dock['y'] - dock['geometry_offset']['y'] + box['y'] + box['height']/2
                    line = [image.getpixel((round((x+i)*scale), round(y*scale)))[:3] for i in range(-4, 5)]
                    jump = max(abs(a-b) for left, right in zip(line, line[1:]) for a, b in zip(left, right))
                    result.setdefault('glass_edges', {})[name] = dict(line=line, jump=jump)
                    background_ok = (jump <= 3 and measured['disabled']['background'] != rgb(colors['panel'])
                                     and measured['disabled']['contrast'] >= 3)
                else:
                    background_ok = measured['disabled']['background'] == rgb(colors['panel'])
                return measured, measured['create']['background'] == rgb(selection['accent']) and background_ok
            return measured, (measured['create']['focus_edge_pixels'] >= 12
                              and measured['disabled']['background'] == rgb(colors['panel']))

    appearance = desk.run/'appearance'/f"{desk.session['shell_pid']}.json"
    modes = [('dark', 'dark', False), ('light', 'light', False)]
    if section == 'workspace' and 'bundle' not in result:
        modes.extend([('glass-light', 'light', False), ('glass-dark', 'dark', False)])
    for name, scheme, contrast in modes + [('high-contrast', 'dark', True)]:
        glass = name.startswith('glass-')
        if name != 'dark':
            write_private_json(preference, dict(version=1, scheme=scheme, high_contrast=contrast,
                                                translucent_popups=glass, dock_position=result['position']))
        colors = source['highContrastColors' if contrast else 'colors'][scheme]
        wait(lambda: (state := HELPERS.read(appearance)).get('scheme') == scheme
             and state.get('high_contrast') == contrast, 'Shell applies '+name)

        def present():
            view = menu()
            if not view or view.get('opening') != initial.get('opening'):
                return None
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            measurements, matches = measure(image, view, colors)
            result['samples'][name] = measurements
            if (matches and all(row['intended_ink_pixels'] >= 3 for row in measurements.values())
                    and all(row['contrast'] >= 4.5 for key,row in measurements.items() if key != 'disabled')):
                image.save(base/(name+'.png'))
                return measurements
        wait(present, f'the same {section} popup paints {name} text and controls')
        result['checks'].append(name)
        print(name, flush=True)

    if section == 'launcher':
        desk.send('key', 'Return')
        wait(lambda: (editor := desk.window(NOTES.APP)) and editor['active'] and menu() is None,
             'the same result launches Notes')
    else:
        def workspace_menu():
            return shell()['switcher_ui']['workspace_menu']

        if 'bundle' not in result:
            target = next(a for a in workspace_menu()['actions'] if a['name'] == 'Window Overview')
            box = target['geometry']
            x = round((dock['x'] - dock['geometry_offset']['x'] + box['x'] + box['width']/2)*scale)
            y = round((dock['y'] - dock['geometry_offset']['y'] + box['y'] + box['height']/2)*scale)
            first = next(a['geometry'] for a in workspace_menu()['actions'] if a['name'] == 'New Desktop')
            def selected(name, filename):
                if workspace_menu()['focused_action'] != name:
                    return False
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                for label, rect in [('New Desktop', first), ('Window Overview', box)]:
                    fill = sample(frame, rect, dock, colors['onAccent'])['background']
                    if (fill == rgb(colors['accent'])) != (label == name):
                        return False
                frame.save(base/filename)
                return True

            # One crossing only. A second move would mask a missed Enter event.
            desk.send('mousemove', x, y)
            wait(lambda: selected('Window Overview', 'first-entry.png'), 'first pointer entry selects Window Overview')
            desk.send('key', 'Home')
            wait(lambda: selected('New Desktop', 'keyboard-return.png'), 'Home takes focus from the stationary pointer')
            result['checks'].append('one pointer crossing and Home each paint a single selection')
        revision = desk.state()['workspaces']['revision']
        desk.send('keydown', 'Return')
        try:
            desk.send('key', 'Tab')
            wait(lambda: workspace_menu()['focused_action'] == 'Rename Current Desktop…',
                 'Tab reaches the rename action without submitting the held confirmation')
            desk.send('key', 'Tab')
            wait(lambda: workspace_menu()['focused_action'] == 'Show Desktop',
                 'Tab moves focus away from the held New Desktop confirmation')
            assert desk.state()['workspaces']['revision'] == revision
        finally:
            desk.send('keyup', 'Return')
        desk.send('key', 'shift+Tab')
        wait(lambda: workspace_menu()['focused_action'] == 'Rename Current Desktop…',
             'reverse navigation returns through Rename')
        desk.send('key', 'shift+Tab')
        wait(menu, 'the original New Desktop control regains focus')
        assert desk.state()['workspaces']['revision'] == revision
        result['checks'].append('moving focus cancels the held Return without changing desktops')
        desk.send('key', 'Return')
        wait(lambda: [row['id'] for row in desk.state()['workspaces']['entries']] == ['1', '2']
             and desk.state()['workspaces']['active'] == '2' and not workspace_menu()['visible'],
             'Return creates exactly one desktop and closes the original menu')
        result['checks'].append('a fresh Return creates exactly one desktop')

        def top_menu():
            return shell().get('top_panel', {}).get('menu', {})

        def top_header_focused():
            panel = shell().get('top_panel', {})
            return panel.get('native_focused') and panel.get('desktop_focused')

        def focused_top_menu():
            popup = top_menu()
            if popup.get('opening') and popup.get('native_focused') and popup.get('focused_action') == 'New Desktop':
                return popup

        if 'bundle' not in result:
            keys = desk.state()['shortcuts']
            custom = dict(keys['bindings'], show_desktop='j', workspace_overview='F5', application_overview='u')
            desk.control.request('set_shortcuts', revision=keys['revision'], bindings=custom)
            wait(lambda: desk.state()['shortcuts']['bindings'] == custom, 'remapped overview shortcuts')
        if keyboard_top:
            desk.send('key', 'Super_L+F2')
            wait(top_header_focused, 'the Desktops header has actual keyboard focus')
            desk.send('key', 'Return')
        else:
            # File and Go appear when the new empty desktop replaces Notes.
            header = wait(lambda: p['desktop_button'] if (p := shell().get('top_panel', {}))
                          and not p.get('window') and ('bundle' in result or p.get('go_button', {}).get('visible'))
                          else None, 'the top bar reflects the new empty desktop')
            desk.click(window('menu_bar'), header)
        try:
            popup = wait(focused_top_menu, 'the native top bar Desktops menu has keyboard focus')
        except AssertionError:
            result['failed_top_opening'] = {
                'panel': shell().get('top_panel', {}),
                'shell_popup_authority': shell().get('popup_authority', {}),
                'core_popup_authority': desk.control.request('metrics')['shell_input']['popup_authority'],
                'workspace': desk.state()['workspaces']['active'],
            }
            raise
        if 'bundle' not in result:
            def remapped():
                actions = {a['name']: a.get('shortcut') for a in top_menu()['actions']}
                return (actions.get('Show Desktop') == 'Super+J' and actions.get('Window Overview') == 'Super+F5'
                        and actions.get('Application Overview') == 'Super+U')
            wait(remapped, 'Spaces shows all three remapped shortcuts')
            capture(desk.session['display'], desk.session['xauthority'], base/'remapped.png', desk.session['host_window'])
            result['checks'].append('Spaces follows three remapped bindings')
            if not keyboard_top:
                panel = shell()['top_panel']
                strip = [panel[key] for key in ('file_button', 'view_button', 'go_button',
                                                 'desktop_button', 'window_button')
                         if key != 'view_button' or panel[key]['visible']]
                assert all(a['x'] + a['width'] == b['x'] for a, b in zip(strip, strip[1:])), strip
                seam = round(strip[-1]['x'] * scale)
                for dx, page in ((1, 'window'), (-1, 'desktops')):
                    desk.send('mousemove', seam + dx, 0)
                    wait(lambda: top_menu()['page'] == page and top_menu()['native_focused'],
                         'crossing the top edge selects '+page)
                    assert top_menu()['opening'] == popup['opening']
                result['checks'].append('Spaces and Window share a continuous top edge and the original popup')
        if keyboard_top:
            revision = desk.state()['workspaces']['revision']
            desk.send('key', 'Escape')
            wait(lambda: not top_menu()['visible'] and top_header_focused(),
                 'Escape returns focus to the actual Desktops header')
            desk.send('keydown', 'KP_Enter')
            try:
                reopened = wait(focused_top_menu, 'held keypad Enter opens the menu from the original header')
                assert reopened['opening'] != popup['opening']
                assert desk.state()['workspaces']['revision'] == revision
            finally:
                desk.send('keyup', 'KP_Enter')
            result['checks'].append('Escape returns to the header and keypad Enter starts a distinct menu opening')
        for _ in top_menu()['actions']:
            focused = top_menu()['focused_action']
            if focused == 'Switch to Desktop 1':
                break
            desk.send('key', 'Tab')
            wait(lambda: (action := top_menu()['focused_action']) and action != focused,
                 'keyboard focus moves to the next workspace action')
        assert top_menu()['focused_action'] == 'Switch to Desktop 1'
        if keyboard_top:
            assert top_menu()['opening'] == reopened['opening']
            assert desk.state()['workspaces']['revision'] == revision
            result['checks'].append('releasing the opening keystroke leaves the same menu available for navigation')
        desk.send('key', 'KP_Enter')
        wait(lambda: desk.state()['workspaces']['active'] == '1' and not top_menu()['visible'],
             'keypad Enter switches from the top bar to the first desktop')

        def note_focused():
            editor = desk.window(NOTES.APP)
            return editor and editor['active'] and editor['id'] == note['id']

        if keyboard_top:
            wait(lambda: top_header_focused() or note_focused(),
                 'the closed popup gives focus back to its header or the original Notes')
            if top_header_focused():
                desk.send('key', 'Escape')
        wait(note_focused, 'the original Notes window receives focus')
    result['checks'].append('original menu action works')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('section', choices=('launcher', 'workspace'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--position', choices=('bottom', 'left', 'right'), default='right')
    parser.add_argument('--scale', type=float, choices=(1, 1.25, 1.5, 2), default=1)
    parser.add_argument('--keyboard-top', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.scale != 1 and not args.remote_input:
        parser.error('--scale requires --remote-input')
    if args.keyboard_top and args.section != 'workspace':
        parser.error('--keyboard-top exercises the workspace menu')
    base = Path(tempfile.mkdtemp(prefix='desktop-menu-palette-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, section=args.section, remote=args.remote_input,
                  keyboard_top=args.keyboard_top, position=args.position, scale=args.scale, checks=[], samples={})
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    source = json.loads((product/'ui/tokens.json').read_text())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-desktop-menu-palette-') as directory:
            home, profile = (Path(directory)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            preference = profile/'config/luma/appearance.json'
            preference.parent.mkdir(mode=0o700)
            write_private_json(preference, dict(version=1, scheme='dark', dock_position=result['position']))
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=('--profile', bundle['profile'] if bundle else 'release')) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['core'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote),
                             preference, source, base, result, args.section, args.keyboard_top)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
