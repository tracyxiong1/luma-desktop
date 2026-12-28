#!/usr/bin/env python3
"""Real Qt Quick fill/fullscreen controls, buffer/geometry transactions and recovery."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input',action='store_true')
    parser.add_argument('--legacy-controls', action='store_true', help='expect the current Qt title to run against a pre-v6 Core')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--rapid-restore', action='store_true', help='click Restore immediately after the Window menu gains focus')
    parser.add_argument('--resize-cancel', action='store_true')
    parser.add_argument('--title-keyboard-menu', action='store_true',
                        help='exercise the shared title menu through real keyboard navigation')
    args=parser.parse_args()
    run = ROOT/'.local/verification'/f"window-layout-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope':'native Qt Quick fill/fullscreen, software winit; no GPU acceptance','checks':[]}
    files=[Path(__file__),ROOT/'shell/Probe.qml',*sorted((ROOT/'shell').glob('*.py')),ROOT/'shell/Shell.qml',
           ROOT/'scripts/appearance.py', ROOT/'scripts/window_material.py', ROOT/'files/window_placement_client.c',
           ROOT/'protocols/luma-window-placement-v1.xml', ROOT/'ui/tokens.json', *sorted((ROOT/'ui/Luma').glob('*')),
           ROOT/'scripts/validation_dock.py',ROOT/'scripts/validation_remote.py',ROOT/'scripts/verify-remote-input-integration.py',
           ROOT/'scripts/run-session.py',ROOT/'scripts/run-session.sh',ROOT/'scripts/control_client.py',ROOT/'scripts/validation.py',
           ROOT/'scripts/x11_test_client.py',
           *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256']={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    result['input_mode']='RFB' if args.remote_input else 'native XTEST'
    process = session = remote = None
    shells = set()
    try:
        product = ROOT
        launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        if args.installed_bundle:
            store, name = args.installed_bundle
            release = Releases(Path(store))
            product, result['installed_bundle'] = release.validate(name)
            launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                        'launch', '--bundle', name, '--']
        title_bar = (product/'ui/Luma/WindowTitleBar.qml').read_text()
        title_center = not args.installed_bundle or 'kind: "center"' in title_bar
        # Older bundles used unshaded controls without optical offsets.
        optical_discs = not args.installed_bundle or (
            'opticalOffset:' in title_bar and 'reflectionStrength' in (product/'ui/Luma/ChromeButton.qml').read_text())
        flags=['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        process = subprocess.Popen([*launcher,'--with-demo',*flags,'--output-dir',str(run)],
            cwd=product,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'session',40)
        manifest=lambda:json.loads((run/'session.json').read_text())
        session=manifest(); shells.add(session['shell_pid']); result['compositor_build']=session['compositor_build']
        core = Path('/proc',str(session['compositor_pid']),'exe').resolve()
        result['running_core_sha256']=hashlib.sha256(core.read_bytes()).hexdigest()
        assert result['running_core_sha256']==session['compositor_build']['sha256']
        if args.installed_bundle:
            assert core.is_relative_to(product)
            assert Path('/proc',str(session['shell_pid']),'cwd').resolve()==product
        def ev(*args):
            with (run/'input.jsonl').open('a') as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=args))+'\n')
            if remote:remote.input(*args)
            else:subprocess.run(['xdotool',*map(str,args)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
        def record(name,**details):
            result['checks'].append(dict(name=name,passed=True,**details));print(name,flush=True)
        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote=RemoteInput(session,run,control)
                result['remote_handshake'],result['remote_active']=remote.handshake,remote.active
            def windows(): return control.state()['state']['windows']
            def note(): return next((w for w in windows() if w['title']=='Luma Notes' and w['mapped']),None)
            def shell(): return next((w for w in windows() if w['role']=='shell' and w['mapped']),None)
            def output(): return control.state()['state']['outputs'][0]
            def rect(w): return [w[k] for k in ['x','y','width','height']]
            def mode(maximized,fullscreen,expected=None):
                def matches():
                    w=note()
                    return w and w['maximized']==maximized and w['fullscreen']==fullscreen and not w['layout_pending'] and (expected is None or rect(w)==expected) and w
                return wait(matches,'committed window layout')
            def command(name,pointer=False):
                action=activate_window_menu(control,run,note()['id'],ev,operation=name,pointer=pointer)
                assert action['window_action']['action_state']==('applied' if name=='minimize' else 'submitted')
                result.setdefault('window_actions',[]).append(action)
                return action
            def text(value,expected,scale=1):
                w=note();ev('mousemove',round((w['x']+100)*scale),round((w['y']+180)*scale),'click',1)
                ev('key','ctrl+End');ev('type','--clearmodifiers','--',value)
                wait(lambda: (run/'input.txt').exists() and (run/'input.txt').read_text() == expected, 'Notes input')
            def chrome():
                path = run / 'qt-ime.json'
                return json.loads(path.read_text()).get('chrome', {}) if path.exists() else {}
            def position(box, scale=1):
                window = note()
                return (round((window['x'] + box['x'] + box['width'] / 2) * scale),
                        round((window['y'] + box['y'] + box['height'] / 2) * scale))
            def click_title(scale=1, button=1):
                # The compositor can commit the restored geometry before Qt
                # publishes the drag zone outside its hidden fullscreen state.
                def visible_drag():
                    drag = chrome().get('chrome', {}).get('drag')
                    return drag if drag and drag['y'] >= 0 and drag['height'] > 0 else None
                drag = wait(visible_drag, 'visible title area inside the client')
                ev('mousemove', *position(drag, scale), 'click', button)
                if button == 1:
                    ev('sleep', .08, 'click', 1)
            def click_chrome(name):
                target = wait(lambda: chrome().get('chrome', {}).get(name), 'actual titlebar button ' + name)
                assert target['enabled'], target
                ev('mousemove', *position(target), 'click', 1)
            def presented(ids): return set(control.request('metrics')['presented_windows'])==set(ids)
            wait(lambda:note() and note()['visible'] and shell(),'mapped Qt windows')
            if not remote:ev('windowfocus','--sync',session['host_window'])
            text('geometry','geometry');original=note(); original_rect=rect(original)
            # v6 keeps the pre-fullscreen fill in Core, independent of the exit route.
            keeps_fill = not args.installed_bundle or 'allowedControls:' in title_bar
            if args.legacy_controls:
                assert 'can_minimize' not in original and chrome()['chrome']['allowedControls'] == -1
                keeps_fill = False
                record('v6 title uses its local compatibility path on a pre-v6 Core')
            elif keeps_fill:
                wait(lambda: chrome().get('chrome', {}).get('allowedControls') == 7,
                     'mapped title receives minimize, maximize and fullscreen from Core')
                assert all(original['can_' + action] for action in ('minimize', 'maximize', 'fullscreen'))
                record('Core and the Qt title agree on floating window controls')
            initial_output = output()
            light = json.loads((product/'ui/tokens.json').read_text())['colors']['light']
            if args.title_keyboard_menu:
                def title_state():
                    return chrome().get('chrome', {})

                def editor_focused():
                    return json.loads((run/'qt-ime.json').read_text()).get('focused')

                def open_keyboard_menu(expected='Fill work area'):
                    ev('key', 'alt+space')
                    opening = wait(lambda: row if (row := title_state())['menuOpened'] else None,
                                   'the keyboard opens the visible shared title menu', 4)
                    result['last_keyboard_menu_opening'] = opening
                    return wait(lambda: row if (row := title_state()).get('menuSelection') == expected
                                and row.get('menuSelectionFocused') else None,
                                'opening focuses the first enabled title menu action', 4)

                def choose_menu(label):
                    for _ in range(6):
                        if title_state().get('menuSelection') == label:
                            ev('key', 'Return')
                            wait(lambda: not title_state()['menuOpened'], 'the selected menu action runs')
                            return
                        ev('key', 'Down')
                        ev('sleep', .08)
                    raise AssertionError('the window menu did not focus ' + label)

                assert editor_focused()
                opening = open_keyboard_menu()
                def painted_selection(label):
                    state = title_state()
                    if state['menuSelection'] != label or not state['menuSelectionFocused']:
                        return None
                    box = state['menuSelectionRect']
                    x, y = position(box)
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    for sign in (-1, 1):
                        edge = x + sign * (round(box['width']/2) - (sign > 0))
                        for dy in (-12, 11):
                            corner, face = [frame.getpixel((edge - sign*dx, y + dy)) for dx in (2, 9)]
                            if corner[2] - corner[0] > 45 or face[2] - face[0] < 140:
                                return None
                    return frame

                if args.installed_bundle:
                    capture(session['display'], session['xauthority'], run/'title-keyboard-menu.png', session['host_window'])
                else:
                    for key, label, name in [('End', 'Close', 'title-menu-end'), ('Home', 'Fill work area', 'title-keyboard-menu')]:
                        ev('key', key)
                        wait(lambda: painted_selection(label), key + ' paints the rounded selection on ' + label).save(run/(name+'.png'))
                ev('key', 'Escape')
                wait(lambda: not title_state()['menuOpened'] and editor_focused(),
                     'Escape returns to the original editor')
                ev('type', '--clearmodifiers', '--', '!')
                wait(lambda: (run/'input.txt').read_text() == 'geometry!', 'typing returns directly to the draft')
                ev('key', 'BackSpace')
                wait(lambda: (run/'input.txt').read_text() == 'geometry', 'the original draft is unchanged')
                record('Alt+Space opens the window menu and Escape lets the original editor resume typing', opening=opening)

                open_keyboard_menu()
                ev('key', 'Down')
                if title_center:
                    wait(lambda: painted_selection('Center'), 'Down selects Center').save(run/'title-center.png')
                    ev('key', 'Down')
                wait(lambda: title_state().get('menuSelection') == 'Enter fullscreen', 'Down selects fullscreen')
                if title_center:
                    ev('key', 'Up')
                    wait(lambda: title_state().get('menuSelection') == 'Center', 'Up selects Center')
                ev('key', 'Up')
                wait(lambda: title_state().get('menuSelection') == 'Fill work area', 'Up returns to the first action')
                choose_menu('Fill work area')
                mode(True, False, rect(output()['work_area']))
                open_keyboard_menu('Restore size')
                choose_menu('Restore size')
                mode(False, False, original_rect)
                assert note()['id'] == original['id'] and note()['pid'] == original['pid']
                assert (run/'input.txt').read_text() == 'geometry'
                text('!', 'geometry!')
                ev('key', 'BackSpace')
                wait(lambda: (run/'input.txt').read_text() == 'geometry', 'the same restored editor accepts input')
                record('opening selects Fill or Restore, and arrow keys still navigate without activating')

                ev('key', 'F11')
                mode(False, True)
                open_keyboard_menu('Exit fullscreen')
                ev('key', 'End')
                wait(lambda: title_state()['menuSelectionFocused'] and title_state()['menuSelection'] == 'Close',
                     'End reaches Close in fullscreen')
                ev('key', 'Home')
                wait(lambda: title_state()['menuSelectionFocused'] and title_state()['menuSelection'] == 'Exit fullscreen',
                     'Home skips the disabled fill action in fullscreen')
                choose_menu('Exit fullscreen')
                mode(False, False, original_rect)
                record('opening and Home skip the disabled first row, and End reaches Close in fullscreen')
            active_colors = {'close': light['chromeClose'], 'minimize': light['chromeMinimize'],
                             'fullscreen': light['chromeFullscreen']}
            def rendered_buttons(menu_owner=False):
                title = chrome().get('chrome', {})
                if menu_owner:
                    if title.get('active') or not title.get('menuBarOwner'):
                        return None
                elif not title.get('active'):
                    return None
                image = capture(session['display'], session['xauthority'],
                                run/('menu-owner.png' if menu_owner else 'notes-chrome.png'), session['host_window'])
                return all(image.getpixel(position(title[name])) == tuple(bytes.fromhex(color[1:]))
                           for name, color in active_colors.items())
            wait(rendered_buttons, 'actual active window button colors')
            record('active titlebar buttons render the shared color tokens', colors=active_colors)
            if optical_discs:
                from PIL import Image
                title = chrome()['chrome']
                centers = []
                with Image.open(run/'notes-chrome.png') as image:
                    for name in active_colors:
                        box = title[name]
                        assert (box['width'], box['height']) == (21, 28), box
                        x, y = position(box)
                        # Count the colored rim as well as the solid interior.
                        span = []
                        for i in range(x-9, x+10):
                            rgb = image.getpixel((i, y))
                            if max(rgb) - min(rgb) > 90:
                                span.append(i)
                        assert len(span) == 12 and span[-1]-span[0] == 11, (name, span)
                        centers.append(span[0]+6)
                        # Sample inside the 1px border, clear of the antialiased arc.
                        levels = [sum(image.getpixel((centers[-1], y+dy))) for dy in (-4, 0, 3)]
                        assert levels[0] > levels[1] > levels[2], (name, levels)
                assert [b-a for a, b in zip(centers, centers[1:])] == [20, 20], centers
                record('active discs have a lighter upper and darker lower edge')
                record('12px discs share a 20px pitch inside unchanged 21x28 targets', centers=centers)
            ev('mousemove', *position(chrome()['chrome']['drag']), 'key', 'Super_L+F2')
            # A menu-bar owner keeps the title colors after losing keyboard
            # focus. Move focus to the Dock for the inactive-control checks.
            if not args.installed_bundle or 'menuBarOwner' in chrome()['chrome']:
                wait(lambda: rendered_buttons(menu_owner=True), 'menu ownership retains all three colors without keyboard focus')
                ev('key', 'Escape')
                wait(lambda: chrome()['chrome']['active'], 'leave menu bar before entering the Dock')
                record('Menu bar focus preserves the original window decoration')
                ev('key', 'Super_L+F6')
            def inactive_group(hover):
                title = chrome()['chrome']
                if title['active'] or title['minimize']['hovered'] != hover:
                    return False
                if any(title[key]['symbol']['progress'] != int(hover) for key in active_colors):
                    return False
                image = capture(session['display'], session['xauthority'],
                                run/('hover-group.png' if hover else 'inactive-group.png'), session['host_window'])
                # Optical centers differ from the 21px click targets. Use
                # the painted centers measured above for the current theme.
                marks = {'close': [(-2,-2), (1,-2), (-2,1), (1,1)],
                         'minimize': [(-2,-1), (1,-1), (-2,0), (1,0)],
                         'fullscreen': [(-2,-2), (1,1)]}
                for index, (key, color) in enumerate(active_colors.items()):
                    x, y = position(title[key])
                    if optical_discs:
                        x = centers[index]
                    pixels = [image.getpixel((i, j)) for i in range(x-5, x+5) for j in range(y-5, y+5)]
                    expected = tuple(bytes.fromhex((color if hover else light['chromeInactive'])[1:]))
                    # A composited fill can round a channel by one level.
                    if sum(all(abs(a-b) <= 1 for a, b in zip(rgb, expected)) for rgb in pixels) < 25:
                        return False
                    if hover and not optical_discs:
                        if not any(max(rgb) < 125 for rgb in pixels):
                            return False
                    elif hover:
                        # At 1x the 1.45px minus straddles two rows. Check
                        # contrast against the disc at each expected stroke.
                        if any(max(image.getpixel((x+dx, y+dy))) > max(expected)-70
                               for dx, dy in marks[key]):
                            return False
                return True
            wait(lambda: inactive_group(False), 'three inactive neutral controls')
            ev('mousemove', *position(chrome()['chrome']['minimize']))
            wait(lambda: inactive_group(True), 'three colored controls with dark symbols on inactive hover')
            ev('mousemove', *position(chrome()['chrome']['drag']))
            wait(lambda: inactive_group(False), 'leaving restores all neutral controls without activation')
            ev('key', 'Escape')
            wait(rendered_buttons, 'keyboard focus returns to Notes')
            record('hovering one inactive control reveals all three colors and symbols without activation')
            def actions():
                return chrome()['chrome']['layoutActions']

            def open_layout(names, scale=1):
                ev('mousemove', *position(chrome()['chrome']['fullscreen'], scale))
                return wait(lambda: rows if (rows := actions()) and [r['name'] for r in rows] == names else None,
                            'hover shows the available layout actions')

            def choose_layout(names, index):
                rows = open_layout(names)
                if not args.installed_bundle and names == ['Exit fullscreen']:
                    ev('mousemove', *position(rows[index]))
                    x, y = position(dict(rows[index], width=35))

                    def exit_highlight():
                        frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                        # Inward tips are white. Both outer corners and the gap
                        # stay blue, unlike the outward Enter fullscreen pair.
                        def red(dx, dy):
                            return frame.getpixel((x + dx, y + dy))[0]
                        if (min(red(-2, -3), red(2, 2)) > 210 and
                                max(red(-6, -6), red(6, 6), red(0, 0)) < 70 and
                                frame.getpixel((x, y))[2] > 180):
                            return frame

                    wait(exit_highlight, 'inward fullscreen triangles on blue').save(run/'exit-highlight.png')
                ev('mousemove', *position(rows[index]), 'sleep', .32, 'click', 1)
                wait(lambda: not actions(), 'choosing an action closes the layout panel')

            center = ['Center']
            if args.installed_bundle and 'id: centerRow' not in title_bar:
                center = []
            floating_actions = ['Fill work area', *center, 'Enter fullscreen']
            restore_actions = ['Restore size', *center, 'Enter fullscreen']
            open_layout(floating_actions)
            if args.installed_bundle:
                capture(session['display'], session['xauthority'], run/'green-layout.png', session['host_window'])
            else:
                tile = chrome()['chrome']['tileActions'][0]
                tx, ty = position(tile)
                left = tx - round(tile['width']/2)
                top = ty - round(tile['height']/2)
                fx, fy = position(actions()[-1])
                _, fill_y = position(actions()[0])
                def painted_layout():
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    gray = frame.convert('L')
                    heading = gray.crop((left+6, top-21, left+100, top-1))
                    shortcut = gray.crop((fx+60, fy-9, fx+89, fy+9))
                    fill_key = gray.crop((fx+48, fill_y-9, fx+89, fill_y+9))
                    # Compare the shadow to the same flat area of the editor.
                    if (sum(heading.histogram()[:170]) > 90 and sum(shortcut.histogram()[:170]) > 15
                            and sum(fill_key.histogram()[:170]) > 15
                            and gray.getpixel((left-15, ty)) - gray.getpixel((left-8, ty)) > 10):
                        return frame
                wait(painted_layout, 'layout heading, shortcuts and shadow in one frame').save(run/'green-layout.png')
                record('Move & Resize heading, Fill and F11 shortcuts and menu shadow are painted')
                ev('mousemove', tx, ty)
                def layout_owner():
                    title = chrome()['chrome']
                    if not title['layoutActions'] or any(title[name]['hovered'] for name in active_colors):
                        return None
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    if any(frame.getpixel(position(title[name])) != tuple(bytes.fromhex(active_colors[name][1:]))
                           for name in ('close', 'minimize')):
                        return None
                    # The two expand triangles are darker than the green disc.
                    x, y = centers[2], position(title['fullscreen'])[1]
                    ink = frame.crop((x-3, y-3, x+3, y+3)).getchannel('G')
                    return frame if sum(ink.histogram()[:150]) >= 8 else None
                wait(layout_owner, 'only green keeps its glyph over the layout menu', 4).save(run/'layout-owner.png')
            ev('key', 'Escape')
            wait(lambda: not actions(), 'Escape dismisses the hover menu')
            if not args.installed_bundle:
                wait(lambda: chrome()['chrome']['fullscreen']['symbol']['progress'] == 0 and rendered_buttons(),
                     'Escape clears the layout owner glyph')
                record('green alone retains its symbol while choosing a layout and releases it on Escape')
            ev('mousemove', *position(chrome()['chrome']['drag']))
            wait(lambda: not chrome()['chrome']['fullscreen']['hovered'], 'pointer leaves the green control')
            open_layout(floating_actions)
            ev('mousemove', *position(chrome()['chrome']['drag']))
            wait(lambda: not actions(), 'leaving the menu cancels without selecting')
            mode(False, False, original_rect)
            if not args.installed_bundle:
                for neighbor in ('minimize', 'close'):
                    open_layout(floating_actions)
                    wait(painted_layout, 'menu shadow visible before moving to '+neighbor)
                    ev('mousemove', *position(chrome()['chrome'][neighbor]), 'sleep', .12)
                    frame = capture(session['display'], session['xauthority'], run/('green-to-'+neighbor+'.png'),
                                    session['host_window']).convert('L')
                    assert abs(frame.getpixel((left-15, ty)) - frame.getpixel((left-8, ty))) < 5, neighbor
                    first = wait(lambda: title if (title := chrome()['chrome'])[neighbor]['hovered'] else None,
                                 'pointer reaches '+neighbor)
                    assert not first['layoutActions'], (neighbor, first['layoutActions'])
                record('moving onto yellow or red dismisses the green menu before the pointer travel delay')
                alt = 'alt' if remote else 'Alt_L'
                for fill in (True, False):
                    ev('mousemove', *position(chrome()['chrome']['fullscreen']), 'keydown', alt)
                    try:
                        ev('sleep', .65)
                        green = chrome()['chrome']['fullscreen']
                        assert green['symbol']['shape'] == 'zoom' and not actions(), green
                        # The green disc sits one pixel left of the floored hit target center.
                        cx = int(note()['x'] + green['x'] + green['width']//2 - 1)
                        cy = position(green)[1]
                        def zoom_hint():
                            image = capture(session['display'], session['xauthority'], None, session['host_window'])
                            ink = image.crop((cx-30, cy+21, cx+75, cy+43)).convert('L')
                            return image if sum(ink.histogram()[:120]) > 45 else None
                        frame = wait(zoom_hint, 'Alt action hint painted below green')
                        frame.save(run/('alt-fill.png' if fill else 'alt-restore.png'))
                        arms = [(0, -3), (0, 2), (-3, 0), (2, 0)]
                        corners = [(x, y) for x in (-3, 2) for y in (-3, 2)]
                        assert all(frame.getpixel((cx+x, cy+y))[1] < 135 for x, y in arms)
                        assert all(frame.getpixel((cx+x, cy+y))[1] > 165 for x, y in corners)
                        ev('click', 1)
                        mode(fill, False, None if fill else original_rect)
                    finally:
                        ev('keyup', alt)
                    ev('mousemove', *position(chrome()['chrome']['drag']))
                    wait(lambda: chrome()['chrome']['fullscreen']['symbol']['shape'] == 'expand',
                         'Alt release restores the fullscreen icon')
                record('Alt-click on green fills and restores Notes without opening the hover menu')
                # Changing the action while the mouse is held must not
                # dispatch a different command when the button is released.
                for initial, final in [('zoom', 'expand'), ('expand', 'zoom')]:
                    ev('mousemove', *position(chrome()['chrome']['fullscreen']))
                    if initial == 'zoom':
                        ev('keydown', alt)
                    try:
                        def held(shape):
                            button = chrome()['chrome']['fullscreen']
                            return button['symbol']['shape'] == shape and button['down']
                        ev('mousedown', 1)
                        try:
                            wait(lambda: held(initial), 'green captures the initial action')
                            ev('keyup' if initial == 'zoom' else 'keydown', alt)
                            wait(lambda: held(final), 'the held green control changes action')
                            capture(session['display'], session['xauthority'], run/f'held-{final}.png',
                                    session['host_window'])
                        finally:
                            ev('mouseup', 1)
                        wait(lambda: not chrome()['chrome']['fullscreen']['down'], 'green release reaches Notes')
                    finally:
                        if final == 'zoom':
                            ev('keyup', alt)
                    wait(lambda: [row['name'] for row in actions()] == floating_actions,
                         'the stationary pointer recovers the floating layout menu')
                    mode(False, False, original_rect)
                    ev('key', 'Escape')
                    wait(lambda: not actions(), 'dismiss layout after canceled press')
                    ev('mousemove', *position(chrome()['chrome']['drag']))
                record('switching Alt during a green press cancels activation and restores the hover menu')
                open_layout(floating_actions)
                ev('mousemove', *position(chrome()['chrome']['tileActions'][0]))
                wait(lambda: chrome()['chrome']['layoutShortcut'] == '⌃⌘ ←', 'left tile shortcut appears')
                ev('key', 'ctrl+Super_L+Left')
                tiled = wait(lambda: w if (w := note())['tile'] == 'left' and not w['layout_pending'] else None,
                             'tile via displayed shortcut')
                wait(lambda: not actions(), 'tiling dismisses the floating layout menu', 2)

                def tiled_editor():
                    # The compositor can commit geometry before X11 presents the new frame.
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    x, y = tiled['x'], tiled['y']
                    # This blank editor strip crosses the old menu's fullscreen command.
                    strip = frame.crop((x+32, y+203, x+185, y+215))
                    return frame if strip.convert('L').getextrema() == (255, 255) else None

                wait(tiled_editor, 'tiled editor visible without the old menu').save(run/'shortcut-tile.png')
                ev('key', 'ctrl+Super_L+r')
                mode(False, False, original_rect)
                record('the advertised tile shortcut closes the stale layout menu and restore returns to floating')
            directions = ('left', 'right', 'top', 'bottom', 'top_left', 'top_right', 'bottom_left', 'bottom_right')
            x0, y0, width, height = rect(output()['work_area'])
            for index, direction in enumerate(directions):
                open_layout(floating_actions)
                tile = chrome()['chrome']['tileActions'][index]
                assert tile['enabled'], (direction, tile, note()['tile_refusals'])
                if args.installed_bundle:
                    ev('mousemove', *position(tile))
                else:
                    # Traverse each internal seam, then click the tile at its edge.
                    tiles = chrome()['chrome']['tileActions']
                    if index % 4:
                        previous = tiles[index-1]
                        assert previous['x'] + previous['width'] == tile['x'], tiles
                        edge = round(note()['x'] + tile['x'])
                        ev('mousemove', edge-1, position(tile)[1])
                        prior = 'Tile ' + directions[index-1].replace('_', ' ')
                        wait(lambda: chrome()['chrome']['layoutHeading'] == prior, prior + ' at last pixel')
                    else:
                        edge = round(note()['x'] + tile['x'] + tile['width']) - 1
                    ev('mousemove', edge, position(tile)[1])
                    label = 'Tile ' + direction.replace('_', ' ')
                    wait(lambda: chrome()['chrome']['layoutHeading'] == label, label + ' replaces the group heading')
                    if index in (0, 7):
                        capture(session['display'], session['xauthority'], run/f'green-{direction}.png',
                                session['host_window'])
                ev('sleep', .32, 'click', 1)
                tiled = wait(lambda: w if (w := note())['tile'] == direction and not w['layout_pending']
                             else None, 'green button tiles ' + direction)
                assert tiled['id'] == original['id']
                assert tiled['buffer']['width'] == tiled['width'] and tiled['buffer']['height'] == tiled['height']
                x = width // 2 if 'right' in direction else 0
                y = height // 2 if 'bottom' in direction else 0
                w = width // 2 if 'left' in direction else width - x
                h = height // 2 if 'top' in direction else height - y
                assert rect(tiled) == [x0+x, y0+y, w, h], (direction, tiled)
                rows = open_layout(restore_actions)
                assert not chrome()['chrome']['tileActions'][index]['enabled']
                ev('mousemove', *position(rows[0]), 'sleep', .32, 'click', 1)
                mode(False, False, original_rect)
                assert note()['tile'] is None
            record('all eight green menu tiles commit exact geometry and matching buffers and restore the original floating rectangle')
            choose_layout(floating_actions, 0)
            mode(True, False)
            choose_layout(restore_actions, 0)
            mode(False, False, original_rect)
            choose_layout(floating_actions, -1)
            mode(False, True)
            # Reveal the immersive header below the system menu hot edge.
            ev('mousemove', 140, 34)
            wait(lambda: chrome()['chrome']['fullscreen']['y'] >= 0, 'fullscreen traffic lights slide into view')
            choose_layout(['Exit fullscreen'], 0)
            mode(False, False, original_rect)
            record('green control hover supports cancellation, fill, restore and a fullscreen roundtrip')
            click_title()
            work=output()['work_area'];fill_rect=[work[k] for k in ['x','y','width','height']]
            mode(True,False,fill_rect)
            assert shell()['visible'] and note()['height'] < shell()['y']
            wait(lambda:note()['buffer']['width']==fill_rect[2],'fill buffer')
            text('-fill','geometry-fill')
            capture(session['display'],session['xauthority'],run/'filled.png',session['host_window'])
            record('real title double-click fills the work area, keeps Dock visible and accepts input',floating=original_rect,filled=fill_rect)

            wait(lambda: not chrome().get('resizeFrame', {}).get('visible', True), 'resize handles hidden in filled mode')
            x, y = position(chrome()['chrome']['drag'])
            ev('mousemove', x, y, 'mousedown', 1, 'mousemove', x + 24, y + 10)
            try:
                wait(lambda: control.request('metrics')['pointer_move_window'] == original['id'],
                     'the filled title acquires a move grab')
                ev('mousemove', x + 150, y + 166)
                wait(lambda: not note()['maximized'] and not note()['layout_pending']
                     and rect(note())[2:] == original_rect[2:], 'held drag restores the floating size')
                ev('key', 'Escape')
                mode(True, False, fill_rect)
            finally:
                ev('mouseup', 1)
            wait(lambda: not control.request('metrics')['pointer_grabbed']
                 and control.request('metrics')['pointer_buttons_pressed'] == 0, 'cancelled move releases input')
            mode(True, False, fill_rect)
            click_chrome('fullscreen'); mode(keeps_fill,True,[0,0,output()['width'],output()['height']])
            wait(lambda: not chrome().get('resizeFrame', {}).get('visible', True)
                 and not chrome()['chrome']['minimize']['enabled'], 'fullscreen chrome restricts resize and minimize')
            wait(lambda:presented([original['id']]),'fullscreen scene excludes Dock')
            assert not shell()['visible'] and shell()['mapped']
            def full_pixel():
                image = capture(session['display'], session['xauthority'], run/'fullscreen.png', session['host_window'])
                expected = tuple(bytes.fromhex(light['surface'].lstrip('#')))
                if args.installed_bundle and 'property bool immersive:' not in (product/'shell/Probe.qml').read_text():
                    expected = (245,245,247)
                return image.getpixel((5,795)) == expected
            wait(full_pixel, 'fullscreen background renders through the lower edge')
            text('-full','geometry-fill-full')
            if keeps_fill:
                def return_from_dock():
                    # Super+F6 borrows focus for navigation beyond a single menu.
                    if control.state()['state']['dock_keyboard']['active']:
                        ev('key', 'Escape')
                    wait(lambda: note()['active'] and note()['id'] == original['id'],
                         'Dock keyboard navigation returns focus to the same application window')
                command('unfullscreen')
                mode(True, False, fill_rect)
                return_from_dock()
                command('fullscreen')
                mode(True, True)
                return_from_dock()
                wait(lambda: chrome()['chrome']['allowedControls'] & 16,
                     'title receives Exit fullscreen after Dock entry')
            ev('key','F11');mode(True,False,fill_rect)
            if keeps_fill:
                assert note()['active'] and note()['id'] == original['id']
                record('Qt green to Dock exit and Dock entry to Qt F11 both restore the original filled window')
            click_title();mode(False,False,original_rect)
            record('Escape cancels dragging out of fill; fullscreen covers output and exits through fill to the original rectangle')

            def move_or_resize(x, y, dx, dy):
                ev('mousemove', x, y, 'mousedown', 1)
                try:
                    for step in (1, 2, 3):
                        ev('sleep', .05, 'mousemove', x + round(dx * step / 3), y + round(dy * step / 3))
                    ev('sleep', .15)
                finally:
                    ev('mouseup', 1)

            drag = chrome()['chrome']['drag']
            x, y = position(drag)
            move_or_resize(x, y, 48, 30)
            moved = [original_rect[0] + 48, original_rect[1] + 30, *original_rect[2:]]
            mode(False, False, moved)
            x, y = position(drag)
            move_or_resize(x, y, -48, -30)
            mode(False, False, original_rect)
            record('dragging the shared title moves the actual window without changing its size', moved=moved)

            # Use the actual handle geometry and verify all four boundaries after
            # release. Each gesture is undone with the same handle.
            edges = [('topLeft', 12, 12), ('top', 0, 12), ('topRight', -12, 12),
                     ('left', 12, 0), ('right', -12, 0), ('bottomLeft', 12, -12),
                     ('bottom', 0, -12), ('bottomRight', -12, -12)]
            def resize_handle(handle_name, expected_before):
                start_x, start_y, width, height = expected_before
                def handle():
                    frame = chrome().get('resizeFrame', {})
                    if not frame.get('visible') or (frame['width'], frame['height']) != (width, height):
                        return None
                    assert frame['origin'] == {'x': 0, 'y': 0}, frame['origin']
                    return next(h for h in frame['handles'] if h['name'] == handle_name)
                origin = wait(handle, 'rendered resize handle ' + handle_name)
                x = start_x + origin['x'] + origin['w'] // 2
                y = start_y + origin['y'] + origin['h'] // 2
                return x, y, origin['edges']

            def resize(handle_name, expected_before, expected_after, dx, dy):
                x, y, edges = resize_handle(handle_name, expected_before)
                move_or_resize(x, y, dx, dy)
                mode(False, False, expected_after)
                request = wait(lambda: chrome()['resizeFrame'].get('lastRequest'), 'Wayland resize request')
                assert request == {'edges':edges, 'sent':True}, request

            def paused(action):
                pid=session['demo_pid'];os.kill(pid,signal.SIGSTOP)
                resumed=threading.Event()
                def watchdog():resumed.set();os.kill(pid,signal.SIGCONT)
                timer=threading.Timer(15,watchdog);timer.start()
                try:
                    wait(lambda:'\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),'owned client actually stopped')
                    action()
                    assert not resumed.is_set() and '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),'client resumed before pending observations'
                finally: os.kill(pid,signal.SIGCONT);timer.cancel();timer.join()

            def cancel_resize(trigger, action, *, drain_release=True):
                x, y, _ = resize_handle('topLeft', original_rect)
                ox, oy, w, h = original_rect
                preview = [ox+32, oy+24, w-32, h-24]
                ev('mousemove', x, y, 'mousedown', 1)
                try:
                    wait(lambda: control.request('metrics')['pointer_grabbed'], 'a native resize grab starts')
                    ev('mousemove', x+32, y+24)
                    before = mode(False, False, preview)
                    if trigger == 'Escape':
                        result['resize_before_escape'] = before
                    result['last_resize_check'] = f'{trigger} restores the original Wayland rectangle'
                    action(before)
                    restored = mode(False, False, original_rect)
                    assert restored['buffer'] == original['buffer']
                    assert (restored['id'], restored['pid']) == (original['id'], original['pid'])
                    if drain_release:
                        ev('mousemove', x+48, y+36, 'sleep', .15)
                        mode(False, False, original_rect)
                finally:
                    if trigger == 'Escape':
                        result['resize_after_escape'] = note()
                    if drain_release:
                        ev('mouseup', 1)
                wait(lambda: (m := control.request('metrics'))['pointer_buttons_pressed'] == 0
                     and m['pointer_internal_pressed_count'] == 0 and not m['pointer_grabbed'],
                     'the cancelled resize drains the pointer sequence')
                record(result['last_resize_check'], restored=rect(note()), buffer=note()['buffer'])

            if args.resize_cancel:
                def paused_escape(preview):
                    def issue():
                        ev('key', 'Escape', 'sleep', .15)
                        before = note()
                        assert rect(before) == rect(preview) and before['buffer'] == preview['buffer']
                        result['resize_paused_after_escape'] = before
                    paused(issue)

                cancel_resize('Escape', paused_escape)
                if remote:
                    cancel_resize('browser pointer cancellation', lambda _: remote.cancel_pointer())
                    def disconnect(_):
                        retired = remote.close(control)
                        assert retired['phase'] == 'fenced'
                        result['resize_disconnect_terminal'] = retired['terminal_count']
                    cancel_resize('remote disconnect', disconnect, drain_release=False)
                    remote = RemoteInput(session, run, control)
                else:
                    peer = X11Windows(session['display'], session['xauthority'])
                    try:
                        other = peer.create('Luma isolated Notes resize focus target')
                        ev('windowmove', other, output()['physical_width'] - 310, 32)
                        peer.map(other)
                        cancel_resize('host focus loss', lambda _: ev('windowfocus', '--sync', other))
                    finally:
                        ev('windowfocus', '--sync', session['host_window'])
                        peer.close()

                text('!', 'geometry-fill-full!')
                ev('key', 'BackSpace')
                wait(lambda: (run/'input.txt').read_text() == 'geometry-fill-full', 'same Notes still accepts input')

            for name, dx, dy in edges:
                x, y, width, height = original_rect
                expected = [x + max(0, dx), y + max(0, dy), width - abs(dx), height - abs(dy)]
                resize(name, original_rect, expected, dx, dy)
                resize(name, expected, original_rect, -dx, -dy)
                record('resize and restore use the actual ' + name + ' handle', shrunk=expected)

            click_title(button=3)
            wait(lambda: chrome()['chrome']['menuOpened'], 'shared title context menu opens')
            if args.title_keyboard_menu:
                ev('key', 'KP_End')
                wait(lambda: title_state()['menuSelectionFocused'] and title_state()['menuSelection'] == 'Close',
                     'keypad End reaches Close in the pointer-opened menu')
                ev('key', 'KP_Home')
                wait(lambda: title_state()['menuSelectionFocused'] and title_state()['menuSelection'] == 'Fill work area',
                     'keypad Home reaches Fill in the pointer-opened menu')
            ev('key', 'Escape')
            wait(lambda: not chrome()['chrome']['menuOpened'], 'Escape closes the shared title menu')
            mode(False, False, original_rect)
            record('right click opens the shared title menu and Escape cancels without changing layout')

            def pending_fill():
                command('maximize',pointer=True);w=note()
                assert w['layout_pending'] and not w['maximized'] and rect(w)==original_rect,w
                result['paused_fill_observation']=w
            paused(pending_fill);mode(True,False,fill_rect)
            command('unmaximize');mode(False,False,original_rect)
            def superseded():
                requests = [
                    ('maximize', (True, True, False)),
                    ('fullscreen', (True, True, True)),
                    ('unmaximize', (False, False, True)),
                    ('unfullscreen', None),
                ]
                for name, target in requests:
                    command(name)
                    window = note()
                    assert window['layout_pending'] and rect(window)==original_rect, window
                    assert not window['fullscreen'] and not window['maximized'], window
                    requested = window.get('requested_mode')
                    result.setdefault('superseded_requests', []).append(dict(operation=name, requested_mode=requested))
                    expected = (dict(zip(('maximized_horizontal', 'maximized_vertical', 'fullscreen'), target))
                                if target is not None else None)
                    assert requested==expected, (name, requested, expected)
                assert note()['layout_pending'] and rect(note())==original_rect
                result['paused_superseded_observation']=note()
            paused(superseded);mode(False,False,original_rect)

            def undo_from_bar():
                def diagnostic():
                    return json.loads((run/'shell-state.json').read_bytes())

                def menu():
                    return diagnostic()['top_panel']['menu']

                def click_box(box):
                    scale = output()['scale']
                    ev('mousemove', round((box['x']+box['width']/2)*scale),
                       round((box['y']+box['height']/2)*scale), 'click', 1)

                command('maximize',pointer=True)
                click_box(diagnostic()['top_panel']['window_button'])
                opened = wait(lambda: panel if (panel:=menu())['visible'] and panel['native_focused']
                              and panel['page']=='window' and panel['window']==str(original['id']) else None,
                              'the top Window menu opens on the original paused window')
                enabled = {item['name'] for item in opened['actions'] if item['enabled']}
                modes = {'Fill', 'Restore from Fill', 'Full Screen', 'Exit Full Screen', 'Minimize'}
                assert enabled.intersection(modes)=={'Restore from Fill', 'Full Screen'}, enabled
                restore = next(item for item in opened['actions'] if item['name']=='Restore from Fill')
                if not restore['visible']:
                    result['unplaced_menu'] = opened
                assert restore['visible'] and restore['window']==str(original['id']), restore
                if args.rapid_restore:
                    # A pending full Fill hides its forward command. Check
                    # both neighbouring rows before clicking without a delay.
                    rows = {item['name']: item['geometry'] for item in opened['actions']}
                    assert 'Fill' not in rows, rows
                    above, target, below = rows['Minimize'], restore['geometry'], rows['Full Screen']
                    result.setdefault('rapid_targets', []).append(dict(minimize=above, restore=target, fullscreen=below))
                    assert above['y'] + above['height'] <= target['y'], (above, target)
                    assert target['y'] + target['height'] <= below['y'], (target, below)
                    assert target['width'] > 0 and target['height'] > 0, target
                    click_box(target)
                else:
                    # A popup may own keyboard focus before its first frame is presented.
                    def ready_menu():
                        metrics = control.request('metrics')
                        popup = metrics.get('shell_popup_geometry')
                        current = menu()
                        if not popup or current['opening'] != opened['opening'] or current['pointer_gesture']:
                            return None
                        # Native focus may precede layout. An implicit-size row
                        # also passes the containment check, so re-read its bounds.
                        box = next((item['geometry'] for item in current['actions']
                                    if item['name'] == restore['name'] and item['window'] == restore['window']
                                    and item['visible'] and item['enabled']), None)
                        if (box and box['width'] > popup['width']/2 and box['height'] > 0
                                and popup['x'] <= box['x'] and popup['y'] <= box['y']
                                and box['x'] + box['width'] <= popup['x'] + popup['width']
                                and box['y'] + box['height'] <= popup['y'] + popup['height']):
                            return box
                    box = wait(ready_menu, 'the original menu covers the complete restore action after header release')
                    scale = output()['scale']
                    ev('mousemove', round((box['x'] + box['width']/2)*scale),
                       round((box['y'] + box['height']/2)*scale))
                    wait(lambda: (panel := menu())['opening'] == opened['opening'] and any(
                        row['name'] == 'Restore from Fill' and row['hovered'] and row['enabled']
                        for row in panel['actions']), 'the same popup receives the pointer over Restore from Fill')
                    ev('click', 1)

                def submitted():
                    current = diagnostic()
                    reply = current['window_actions'].get('last') or {}
                    return reply if (not current['top_panel']['menu']['visible'] and reply.get('event')=='reply'
                                     and reply.get('operation')=='unmaximize'
                                     and reply.get('window')==str(original['id']) and reply.get('consumed')
                                     and reply.get('action_state')=='submitted') else None

                try:
                    reply = wait(submitted, 'the top Window menu submits the inverse request', 5)
                    assert reply['opening'] == opened['opening'].split(':')[-1], reply
                    result['top_panel_pending_restore'] = reply
                except AssertionError:
                    current = diagnostic()
                    metrics = control.request('metrics')
                    result['miss'] = dict(opened=opened, menu=menu(), actions=current['window_actions'],
                        popup=metrics.get('shell_popup_geometry'), pointer=metrics.get('pointer_window'),
                        arm=current.get('pointer_menu_arm'), press=current['popup_authority'].get('pointer_press_last'))
                    raise
                window = note()
                assert window['layout_pending'] and 'requested_mode' not in window and rect(window)==original_rect, window

            for cycle in range(8 if args.rapid_restore else 1):
                paused(undo_from_bar)
                mode(False, False, original_rect)
                record('the top Window menu cancels a pending Dock Fill on the original paused window',
                       cycle=cycle, reply=result['top_panel_pending_restore'])
            cycle_started=time.monotonic_ns()
            for _ in range(5):
                for name in ['maximize','fullscreen','unfullscreen','unmaximize']:command(name)
                mode(False,False,original_rect)
            text('-serial','geometry-fill-full-serial')
            result['five_ui_cycles_elapsed_ns']=time.monotonic_ns()-cycle_started
            record('paused-client configure waits for commit; superseded requests and five consecutive UI cycles preserve floating geometry')

            click_title();mode(True,False,fill_rect)
            click_chrome('minimize');wait(lambda:note()['minimized'],'filled window minimized through its window button')
            result.setdefault('restores',[]).append(activate_window_menu(control,run,note()['id'],ev))
            mode(True,False,fill_rect);assert note()['active'] and not note()['minimized']
            ev('key','F11');mode(keeps_fill,True)
            old_shell=session['shell_pid'];os.kill(old_shell,signal.SIGKILL)
            wait(lambda:manifest()['shell_pid']!=old_shell and shell() and shell()['pid']==manifest()['shell_pid'],'Shell restarts behind fullscreen')
            wait(lambda:manifest()['shell_status']=='running' and manifest()['shell_ready_ns'],
                 'supervisor acknowledges mapped Shell panels even while fullscreen keeps them hidden')
            shells.add(manifest()['shell_pid'])
            assert not shell()['visible'];wait(lambda:presented([original['id']]),'restarted Dock stays outside fullscreen scene')
            command('minimize');wait(lambda:note()['minimized'] and shell()['visible'],'fullscreen minimize reveals Dock')
            result.setdefault('restores',[]).append(activate_window_menu(control,run,note()['id'],ev))
            wait(lambda:note()['active'] and not note()['minimized'],'Dock restore fullscreen')
            mode(keeps_fill,True);wait(lambda:presented([original['id']]),'restored fullscreen scene')
            record('filled/fullscreen minimization and Shell crash retain layout; actual Dock restores fullscreen')

            change=remote.configure_output(640,480,2) if remote else control.request('configure_output',width=640,height=480,scale=2)
            wait(lambda:output()['configuration_id']==change['configuration_id'],'2x smaller output')
            mode(keeps_fill,True,[0,0,640,480]);wait(lambda:note()['buffer']['width']==1280 and note()['buffer']['height']==960,'fullscreen native 2x buffer')
            text('-2x','geometry-fill-full-serial-2x',2)
            narrow_work = output()['work_area']
            narrow_fill = rect(narrow_work)
            ev('key','F11');mode(True,False,narrow_fill)
            click_title(2)
            work_x, work_y, work_width, work_height = narrow_fill
            width, height = min(original_rect[2], work_width), min(original_rect[3], work_height)
            restored = [max(work_x, min(original_rect[0], work_x + work_width - width)),
                        max(work_y, min(original_rect[1], work_y + work_height - height)),
                        width, height]
            mode(False,False,restored)
            capture(session['display'],session['xauthority'],run/'restored-2x.png',session['host_window'])
            assert note()['id']==original['id'] and note()['pid']==original['pid']
            record('output shrink reconfigures fullscreen/fill at 2x and restores a fitted floating window with editable content',restored=restored)
            open_layout(floating_actions, 2)
            corner = chrome()['chrome']['tileActions'][7]
            assert corner['enabled'] and corner['visible']
            ev('mousemove', *position(corner, 2), 'click', 1)
            tiled = wait(lambda: w if (w := note())['tile'] == 'bottom_right' and not w['layout_pending']
                         else None, '2x bottom right corner commits')
            assert rect(tiled) == [work_x + work_width//2, work_y + work_height//2,
                                   work_width - work_width//2, work_height - work_height//2]
            rows = open_layout(['Restore size', 'Enter fullscreen'], 2)
            assert all(0 <= row['y'] and row['y'] + row['height'] <= tiled['height'] for row in rows), rows
            assert not chrome()['chrome']['tileActions'][7]['enabled']
            if not args.installed_bundle:
                left_tile = chrome()['chrome']['tileActions'][0]
                ev('mousemove', *position(left_tile, 2))
                wait(lambda: chrome()['chrome']['layoutHeading'] == 'Tile left'
                     and chrome()['chrome']['layoutShortcut'].endswith('←'), 'compact tile heading and shortcut')
                tx, ty = position(left_tile, 2)
                left, top = tx - round(left_tile['width']), ty - round(left_tile['height'])
                def compact_heading():
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    gray = frame.convert('L')
                    label = gray.crop((left+10, top-38, left+130, top-2))
                    keys = gray.crop((left+275, top-38, left+370, top-2))
                    if sum(label.histogram()[:170]) > 100 and sum(keys.histogram()[:170]) > 45:
                        return frame
                wait(compact_heading, '2x label and shortcut are painted above the grid').save(run/'green-compact-2x.png')
                record('the short 2x layout menu shows the hovered tile name and shortcut')
            else:
                capture(session['display'], session['xauthority'], run/'green-compact-2x.png', session['host_window'])
            ev('mousemove', *position(rows[0], 2), 'click', 1)
            mode(False, False, restored)
            record('the 2x corner menu fits the short tile and restores its fitted floating rectangle')
            if args.title_keyboard_menu:
                text('!', 'geometry-fill-full-serial-2x!', 2)
                ev('key', 'BackSpace')
                wait(lambda: (run/'input.txt').read_text() == 'geometry-fill-full-serial-2x',
                     'the editor is focused on the compact output')
                opening = open_keyboard_menu()
                capture(session['display'], session['xauthority'], run/'title-keyboard-menu-2x.png', session['host_window'])
                choose_menu('Fill work area')
                mode(True, False, narrow_fill)
                open_keyboard_menu('Restore size')
                choose_menu('Restore size')
                mode(False, False, restored)
                assert (run/'input.txt').read_text() == 'geometry-fill-full-serial-2x'
                record('the shared keyboard menu fills and restores the same original window at 2x', opening=opening)
            command('maximize',pointer=True);mode(True,False,narrow_fill)
            command('unmaximize',pointer=True);mode(False,False,restored)
            text('-menu2x','geometry-fill-full-serial-2x-menu2x',2)
            record('scaled Shell state buttons apply exact original window actions through real 2x pointer input')
            for name in ['maximize','fullscreen']:
                assert control.request(name,window=shell()['id'])['status']=='rejected'
            denied=control.request('shell_action',action_id='f'*32,shell_generation='1',actor='input',
                trigger=dict(press='1',release='2'),action=dict(type='set_window_state',window=str(shell()['id']),operation='maximize'))
            assert denied['status']=='rejected' and denied['reason']=='shell_peer_mismatch',denied
            result['ordinary_peer_rejection']=denied
            record('Shell cannot be filled or fullscreened through the application control API')
            dimensions = {name: initial_output[name] for name in ('width', 'height', 'scale')}
            change = (remote.configure_output(**dimensions) if remote else
                      control.request('configure_output', **dimensions))
            assert change['status'] == 'accepted', change
            wait(lambda: output()['presented_configuration_id'] == change['configuration_id'],
                 'the original wide output is presented again')
            expanded = wait(lambda: (w := note()) and not w['layout_pending'] and
                            rect(w)[2:] == original_rect[2:] and w, 'the original floating size returns')
            result['expanded_floating_origin'] = dict(expected=original_rect, observed=rect(expanded))
            mode(False, False, original_rect)
            assert (note()['id'], note()['pid']) == (original['id'], original['pid'])
            record('the original floating position returns after leaving fullscreen and fill on a smaller output')
            if center:
                work = output()['work_area']
                width, height = original_rect[2:]
                centered = [work['x'] + (work['width'] - width)//2, work['y'] + (work['height'] - height)//2,
                            width, height]
                assert centered != original_rect
                choose_layout(floating_actions, 1)
                mode(False, False, centered)
                assert note()['id'] == original['id']
                capture(session['display'], session['xauthority'], run/'green-centered.png', session['host_window'])
                record('Center keeps the floating size and centers Notes inside the work area', centered=centered)
                if args.title_keyboard_menu and title_center:
                    for action in ('Restore size', 'Center'):
                        ev('key', 'ctrl+Super_L+Left')
                        wait(lambda: note()['tile'] == 'left' and not note()['layout_pending'], 'tile before '+action)
                        open_keyboard_menu('Restore size')
                        choose_menu(action)
                        mode(False, False, centered)
                        assert note()['tile'] is None and note()['id'] == original['id']
                    record('Alt+Space restores or centers a tiled window and preserves the same Notes document')
            result['final_note']=note()
        result['passed']=True
    except Exception as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:result['failure_windows']=control.state()['state']['windows']
                capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as secondary:result['capture_error']=str(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as cleanup_control:result['remote_terminal']=remote.close(cleanup_control)
            except Exception as error:result.update(passed=False,remote_cleanup_error=str(error))
        current=manifest() if session else None
        if process:
            if process.poll() is None:os.kill(session['session_pid'] if session else process.pid,signal.SIGTERM)
            process.communicate(timeout=20)
            result['supervisor_exit']=process.returncode
        if current:
            pids=[value for key,value in current.items() if key.endswith('_pid') and isinstance(value,int)]
            result['cleanup']=not Path(current['runtime']).exists() and all(not Path(f'/proc/{pid}').exists() for pid in [*pids,*shells,*current.get('remote_pids',[])])
            result['passed']=result.get('passed',False) and result['cleanup']
        result['sources_unchanged']=all(hashlib.sha256(p.read_bytes()).hexdigest()==result['source_sha256'][str(p.relative_to(ROOT))] for p in files)
        result['passed']=result.get('passed',False) and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    if not result.get('passed'):raise SystemExit(result.get('error','layout validation or cleanup failed'))


if __name__=='__main__':main()
