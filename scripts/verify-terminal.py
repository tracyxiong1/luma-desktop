#!/usr/bin/env python3
"""Exercise the built-in Luma Terminal using the real Launcher, PTY and Fcitx."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import time

from PIL import Image, ImageDraw

from application_model import process_start
from capture import capture
from control_client import ControlClient
from releasectl import Releases
from terminal_session import APP_ID, VTE_LIBRARY, default_terminal_backend
from validation import path_identity, wait
from validation_dock import activate_window_menu, open_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DESKTOP_ID = APP_ID + '.desktop'
BASH_RC = """PS1='luma$ '
{ printf '%s\\n' "$$" "$PPID" "$PWD" "$TERM"; tty; } > "$HOME/terminal-init.tmp"
mv -- "$HOME/terminal-init.tmp" "$HOME/terminal-init"
"""


def exercise(desk, home, product, backend, artifact, record, *, files_folder=False, selected_folder=False,
             open_terminal_label='Open in Terminal',
             ime_cursor_rounds=None, check_titlebar=False, dock_rounds=1):
    run, send = desk.run, desk.send
    init = home/'terminal-init'
    terminal_type = 'xterm-256color' if backend == 'vte' else 'foot'

    def launch_state(pid=None):
        launches = helpers['read'](run/'application-service-state.json').get('launches', [])
        return next((row for row in reversed(launches) if row['desktop_id'] == DESKTOP_ID
                     and (pid is None or row['pid'] == pid)), None)

    def active():
        window = desk.window(APP_ID)
        return window if window and window['active'] else None

    def enter(line):
        send('type', '--clearmodifiers', '--', line)
        send('key', 'Return')

    def dimensions(filename, directory=home):
        enter(f'stty size > {filename}')
        path = directory/filename
        return wait(lambda: path.read_text().strip() if path.exists() else None, 'live PTY dimensions')

    def open_terminal():
        desk.open_app('Luma Terminal', APP_ID)

        def owned():
            state = desk.state()
            owners = {app['id'] for app in state['applications'] if app['identity_source'] == 'session_launch'
                      and app['desktop_id'] == DESKTOP_ID}
            return next((w for w in state['windows'] if w['app_id'] == APP_ID and w['application'] in owners
                         and w['active'] and w['mapped'] and w['buffer']), None)

        window = wait(owned, 'native terminal is owned and focused')
        slot = wait(lambda: (row := launch_state()) and row['state'] == 'running'
                    and row['pid'] == window['pid'] and window['id'] in row['window_ids'] and row,
                    'terminal is owned by its original desktop ID')
        pid, parent, cwd, term, tty = wait(lambda: init.read_text().splitlines() if init.exists() else None,
                                           'the interactive shell reports its PTY and starting directory')
        assert int(pid) != int(parent) and int(parent) == slot['pid']
        assert cwd == str(home) and term == terminal_type and tty.startswith('/dev/pts/')
        return window, slot, int(pid)

    window, slot, shell_pid = open_terminal()
    initial_size = dimensions('initial-size.txt')
    assert initial_size == '26 88', initial_size
    assert window['title'] == 'Luma Terminal'
    if check_titlebar:
        tokens = json.loads((product/'ui/tokens.json').read_text())
        colors = tokens['colors']['light']
        centers = [(window['x']+x, window['y']+22) for x in (22, 42, 62)]
        def screen():
            return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        idle = screen()
        idle.save(run/'terminal-idle.png')
        for center, key in zip(centers, ('chromeClose', 'chromeMinimize', 'chromeFullscreen')):
            assert idle.getpixel(center) == tuple(bytes.fromhex(colors[key][1:])), (center, idle.getpixel(center))
            x, y = center
            def span(dx, dy):
                return sum(max(pixel)-min(pixel) > 70 for step in range(-9, 10)
                           for pixel in [idle.getpixel((x+step*dx, y+step*dy))[:3]])
            assert span(1, 0) == span(0, 1) == 12, (key, span(1, 0), span(0, 1))
        record('all three terminal controls have equal 12px horizontal and vertical diameters')
        send('mousemove', centers[1][0]-8, centers[1][1]+9)
        def highlighted():
            frame = screen()
            for x, y in centers:
                region = frame.crop((x-4, y-4, x+4, y+4))
                if not any(max(rgb) < 155 for _, rgb in region.getcolors()):
                    return None
            return frame
        try:
            wait(highlighted, 'hover reveals all three terminal symbols').save(run/'terminal-hover.png')
        except AssertionError:
            screen().save(run/'terminal-hover.png')
            raise
        send('mousemove', window['x']+160, window['y']+80)
        preference = run/'config/luma/appearance.json'
        assert not preference.exists()
        def appearance(scheme, **options):
            temporary = preference.with_suffix('.next')
            temporary.write_text(json.dumps(dict(version=1, scheme=scheme, **options)))
            temporary.chmod(0o600)
            temporary.replace(preference)

        def palette(name, key, scheme, target_window=window):
            target = tokens[key][scheme]['header']
            def painted():
                frame = screen()
                return frame if frame.getpixel((target_window['x']+120, target_window['y']+16)) == tuple(bytes.fromhex(target[1:])) else None
            wait(painted, name).save(run/(name+'.png'))
        for contrast in (False, True):
            appearance('dark', high_contrast=contrast)
            palette('terminal-contrast' if contrast else 'terminal-dark',
                    'highContrastColors' if contrast else 'colors', 'dark')
        preference.unlink()
        palette('terminal-light', 'colors', 'light')
        wallpaper = run/'config/wallpaper.png'
        assert not wallpaper.exists()
        mid = window['x'] + window['width']//2
        row = window['y']+8
        appearance('light', application_blur=True)
        def natural_tint():
            frame = screen()
            pixel = frame.getpixel((window['x']+120, window['y']+16))
            return frame if pixel != tuple(bytes.fromhex(colors['header'][1:])) else None
        wait(natural_tint, 'live header tint').save(run/'terminal-glass.png')
        for flip in (False, True):
            left, right = (25, 65, 245), (245, 65, 25)
            if flip:
                left, right = right, left
            split = Image.new('RGB', idle.size, left)
            ImageDraw.Draw(split).rectangle((mid, 0, split.width, split.height), fill=right)
            temporary = wallpaper.with_suffix('.next')
            split.save(temporary, format='PNG')
            temporary.chmod(0o600)
            temporary.replace(wallpaper)
            name = 'terminal-blur-flipped' if flip else 'terminal-blur'
            def blurred():
                frame = screen()
                values = [frame.getpixel((mid+dx, row))[0] for dx in (-60, -3, 3, 60)]
                a, b, c, d = reversed(values) if flip else values
                return frame if a < b < c < d and d-a > 30 else None
            try:
                frame = wait(blurred, name)
            except AssertionError:
                screen().save(run/(name+'.png'))
                raise
            frame.save(run/(name+'.png'))
            assert frame.getpixel((mid, row+90)) == idle.getpixel((mid, row+90))
            bottom = window['y'] + window['height'] - 2
            for side, tint in ((1, left), (-1, right)):
                edge = window['x'] if side == 1 else window['x'] + window['width'] - 1
                corner = frame.getpixel((edge + side, bottom))
                assert (corner[0] - corner[2]) * (tint[0] - tint[2]) > 0, corner
                assert frame.getpixel((edge + 15*side, bottom)) == idle.getpixel((mid, row+90))
        record('both bottom corners reveal changing wallpaper outside the opaque terminal body')
        appearance('light', application_blur=True, high_contrast=True)
        palette('terminal-blur-contrast', 'highContrastColors', 'light')
        preference.unlink()
        wallpaper.unlink()
        palette('terminal-solid', 'colors', 'light')
        appearance('light', application_blur=True)
        wait(natural_tint, 'terminal regains blur after the preference is restored')
        record('the live terminal blurs a moving wallpaper boundary only in its header')

        def diagram_pixels(image, w):
            x, y = w['x']+8, w['y']+44
            patch = image.crop((x+8, y+22, x+170, y+89))
            accent = tuple(bytes.fromhex(colors['accent'][1:]))
            return sum(n for n, rgb in patch.getcolors(patch.width*patch.height) if rgb == accent)

        def wait_closed(description):
            # The shell prompt and cursor can change while the menu is open.
            baseline = diagram_pixels(idle, window)
            assert baseline < 400
            try:
                wait(lambda: diagram_pixels(screen(), window) <= baseline, description)
            except AssertionError:
                screen().save(run/'terminal-layout-dismiss-failure.png')
                raise

        def open_layout(w, name):
            send('mousemove', w['x']+62, w['y']+22)
            def painted():
                image = screen()
                return image if diagram_pixels(image, w) >= 400 else None
            wait(painted, 'green hover shows the tile diagrams').save(run/(name+'.png'))

        open_layout(window, 'terminal-layout')
        if product == ROOT:
            x, y = window['x'], window['y']
            heading = (x+20, y+52, x+168, y+69)
            frame = screen()
            initial = frame.crop(heading).tobytes()
            accent = tuple(bytes.fromhex(colors['accent'][1:]))
            panel = tuple(bytes.fromhex(colors['panel'][1:]))
            # Read each miniature in row-major quadrant order, including the
            # unselected panes so missing dividers cannot pass as blank space.
            targets = ('1010', '0101', '1100', '0011', '1000', '0100', '0010', '0001')
            for index, mask in enumerate(targets):
                cx, cy = x+35+42*(index%4), y+86+32*(index//4)
                pixels = [frame.getpixel((cx+dx, cy+dy))[:3] for dy in (-4, 4) for dx in (-6, 6)]
                assert ''.join('1' if p == accent else '0' for p in pixels) == mask, (index, pixels)
                assert all(p == accent or 12 < panel[0]-p[0] < 50 for p in pixels), (index, pixels)
            record('eight layout diagrams distinguish target and remaining screen regions')
            def command_icons(frame, palette):
                ink = tuple(bytes.fromhex(palette['text'][1:]))
                def count(top):
                    icon = frame.crop((x+20, y+top, x+43, y+top+24))
                    return sum(n for n, rgb in icon.getcolors(23*24) if rgb[:3] == ink)
                return count(137) >= 80 and count(169) >= 36

            def binding_ink(image, owner, row):
                left, center = owner['x']+135, owner['y']+row
                patch = image.crop((left, center-8, left+38, center+8)).convert('L')
                return sum(patch.histogram()[:190])

            assert command_icons(frame, colors)
            assert binding_ink(frame, window, 149) > 20, 'Fill shortcut missing'
            assert binding_ink(frame, window, 59) < 10, 'resting heading has a direction'
            contrast = tokens['highContrastColors']['dark']
            appearance('dark', high_contrast=True)
            def contrast_layout():
                image = screen()
                if not command_icons(image, contrast):
                    return None
                for index, mask in enumerate(targets):
                    cx, cy = x+35+42*(index%4), y+86+32*(index//4)
                    pixels = [image.getpixel((cx+dx, cy+dy))[:3] for dy in (-4, 4) for dx in (-6, 6)]
                    for pixel, target in zip(pixels, mask):
                        color = contrast['accent' if target == '1' else 'panel']
                        if pixel != tuple(bytes.fromhex(color[1:])):
                            return None
                return image
            wait(contrast_layout, 'contrast keeps the selected regions and action icons').save(
                run/'terminal-layout-contrast.png')
            appearance('light', application_blur=True)
            wait(lambda: command_icons(screen(), colors), 'open layout menu returns to light colors')
            record('Fill and Full Screen icons track the live high-contrast layout menu')
            send('mousemove', x+33, y+86)
            def changed_heading():
                frame = screen()
                return frame if (frame.crop(heading).tobytes() != initial
                                 and binding_ink(frame, window, 59) > 20) else None
            wait(changed_heading, 'tile hover changes the heading').save(run/'terminal-layout-left.png')
        send('key', 'Escape')
        wait_closed('Escape dismisses the layout menu over the shell')
        send('mousemove', window['x']+210, window['y']+100)
        open_layout(window, 'terminal-layout')
        send('mousemove', window['x']+210, window['y']+100)
        wait_closed('moving away dismisses the layout menu')
        assert dimensions('after-dismiss.txt') == initial_size
        area = desk.state()['outputs'][0]['work_area']
        def rectangle(w):
            return tuple(w[k] for k in ('x', 'y', 'width', 'height'))
        x0, y0, width, height = rectangle(area)
        directions = ('left', 'right', 'top', 'bottom', 'top_left', 'top_right', 'bottom_left', 'bottom_right')
        for index, direction in enumerate(directions):
            open_layout(window, 'terminal-layout')
            send('mousemove', window['x']+33+42*(index%4), window['y']+86+32*(index//4), 'sleep', .32, 'click', 1)
            tiled = wait(lambda: w if (w := active()) and w['tile'] == direction and not w['layout_pending']
                         else None, 'terminal tiles '+direction)
            x = width//2 if 'right' in direction else 0
            y = height//2 if 'bottom' in direction else 0
            assert rectangle(tiled) == (x0+x, y0+y, width//2 if 'left' in direction else width-x,
                                        height//2 if 'top' in direction else height-y), rectangle(tiled)
            open_layout(tiled, 'terminal-tiled')
            if product == ROOT and index == 0:
                assert binding_ink(screen(), tiled, 149) > 20, 'Restore shortcut missing'
                record('Fill and Restore have bindings and hovering left reveals the direction shortcut')
            send('mousemove', tiled['x']+88, tiled['y']+149, 'sleep', .32, 'click', 1)
            wait(lambda: (w := active()) and not w['tile'] and not w['layout_pending']
                 and rectangle(w) == rectangle(window), 'restore terminal after '+direction)
        record('all eight terminal tiles use the work area and restore the original floating rectangle')
        send('mousemove', *centers[2], 'click', 1)
        wait(lambda: (w := active()) and w['fullscreen'], 'green button enters fullscreen')
        def square_bottom():
            frame = screen()
            bg = idle.getpixel((mid, row+90))
            return frame if all(frame.getpixel((x, frame.height-2)) == bg
                                for x in (1, frame.width-2)) else None
        wait(square_bottom, 'fullscreen covers both bottom corners').save(run/'terminal-fullscreen.png')
        send('key', 'F11')
        wait(lambda: (w := active()) and not w['fullscreen'] and w['width'] == window['width'],
             'F11 restores the terminal')
        send('mousemove', *centers[1], 'click', 1)
        wait(lambda: any(w['id'] == window['id'] and w['minimized'] for w in desk.state()['windows']),
             'yellow button minimizes the terminal')
        activate_window_menu(desk.control, run, window['id'], send)
        assert dimensions('restored-size.txt') == initial_size
        record('terminal titlebar hover, fullscreen, minimize and Dock restore preserve the original PTY size')

    mappings = Path(f'/proc/{slot["pid"]}/maps').read_text()
    assert any(line.endswith(' '+str(artifact.resolve())) and 'r-xp' in line for line in mappings.splitlines())
    log = run/'applications'/slot['instance']/'output.log'
    pinned = Path(desk.session['font_profile']).resolve()
    bundled_font = pinned/'fonts-noto-cjk/NotoSansCJK-Regular.ttc'
    accessible = None
    if backend == 'foot':
        assert str(bundled_font) in mappings or str(bundled_font) in log.read_text(), log.read_text()
        assert str(product/'ui/foot/foot.ini') in log.read_text()
    elif selected_folder:
        accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        probe = accessibility(dict(desk.session, shell_pid=slot['pid']), run)
        try:
            accessible = wait(lambda: any(node.get('role') == 'terminal' and 'showing' in node.get('states', [])
                                          for node in probe.snapshot()), 'the terminal exposes its AT-SPI role')
        finally:
            probe.close()
    record('the normal Launcher opens the selected terminal with the user shell on a PTY in HOME',
           initial_size=initial_size, backend=backend, runtime_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
           font_sha256=hashlib.sha256(bundled_font.read_bytes()).hexdigest(), accessible_terminal=accessible)

    enter('printf "%s\\n" input-ok > typed.txt')
    wait(lambda: (home/'typed.txt').exists() and (home/'typed.txt').read_text() == 'input-ok\n',
         'actual input executes in the interactive shell')
    record('the original interactive shell executes commands typed through real input')

    enter('cat > ime.txt')
    wait((home/'ime.txt').exists, 'the original PTY is reading in cat')
    send('key', 'ctrl+space')
    send('type', '--clearmodifiers', '--', 'nihao')
    wait(lambda: (current := active()) and current['input_popups'], 'Fcitx publishes a terminal candidate popup')
    send('key', 'space', 'Return', 'ctrl+d')
    wait(lambda: (home/'ime.txt').read_text() == '你好\n', 'the real Fcitx commit reaches the PTY')
    if backend == 'vte':
        wait(lambda: str(bundled_font) in Path(f'/proc/{slot["pid"]}/maps').read_text(),
             'the terminal renders the committed text with its bundled CJK fallback')
    send('key', 'ctrl+space')
    capture(desk.session['display'], desk.session['xauthority'], run/'terminal.png', desk.session['host_window'])
    record('Fcitx composes and commits UTF-8 text into the real terminal PTY')

    if ime_cursor_rounds is not None:
        enter(r"(while [ ! -e cursor-done ]; do printf '\033[2;1H'; sleep .02; "
              r"printf '\033[3;1H'; sleep .02; done) & cat > ime-moving.txt; "
              "touch cursor-done; wait")
        moving = home/'ime-moving.txt'
        wait(moving.exists, 'the PTY reads input while the terminal cursor changes')
        send('key', 'ctrl+space')
        for cycle in range(1, ime_cursor_rounds + 1):
            send('type', '--clearmodifiers', '--', 'nihao')
            wait(lambda: (current := active()) and current['input_popups'],
                 'Fcitx displays the candidate with a moving terminal cursor')
            send('key', 'space')
            wait(lambda: (current := active()) and not current['input_popups'],
                 'Fcitx finishes the active terminal candidate')
            send('key', 'Return')
            wait(lambda: moving.read_text().count('\n') >= cycle,
                 f'the terminal PTY returns line {cycle} after candidate confirmation')
        send('key', 'ctrl+d', 'ctrl+space')
        wait((home/'cursor-done').exists, 'the cursor-motion helper exits with the real reader')
        observed = moving.read_text().splitlines()
        mismatches = [cycle for cycle, text in enumerate(observed, start=1) if text != '你好']
        passed = len(observed) == ime_cursor_rounds and not mismatches
        record('the moving terminal cursor preserves consecutive Fcitx commits', passed=passed,
               rounds=ime_cursor_rounds, observed_lines=len(observed), mismatched_rounds=mismatches)
        assert passed, f'Moving-cursor IME expected {ime_cursor_rounds} lines, got {len(observed)}, mismatches {mismatches}'

    activate_window_menu(desk.control, run, window['id'], send, operation='maximize')
    wait(lambda: any(w['id'] == window['id'] and w['maximized'] for w in desk.state()['windows']),
         'Fill configures the original terminal window')
    if not active():
        activate_window_menu(desk.control, run, window['id'], send)
    resized = dimensions('resized.txt')
    assert resized != initial_size and int(resized.split()[1]) > int(initial_size.split()[1]), (initial_size, resized)
    if check_titlebar:
        palette('terminal-filled', 'colors', 'light', desk.window(APP_ID))
    record('a real window Fill changes the kernel PTY size without replacing its process', resized=resized)

    again, current, same_pid = open_terminal()
    assert (again['id'], current['instance'], same_pid) == (window['id'], slot['instance'], shell_pid)
    record('launching Terminal again focuses the same window and shell')

    def shell_state():
        return helpers['read'](run/'shell-state.json')

    def action_from_launcher():
        send('key', 'Super_L+F6')
        wait(lambda: shell_state().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'Launcher receives focus')
        send('key', 'space')
        wait(lambda: shell_state().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'Launcher popup opens')
        send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', DESKTOP_ID)
        wait(lambda: [row['desktop_id'] for row in shell_state().get('filtered_catalog', [])] == [DESKTOP_ID],
             'the original Terminal entry is selected')
        send('key', 'Down', 'Right')
        wait(lambda: [(row.get('desktop_action'), row['name']) for row in shell_state().get('filtered_catalog', [])]
             == [('new-window', 'New Window')],
             'the actual Launcher exposes the Terminal New Window action')
        send('key', 'Return')

    def action_from_dock():
        menu, _opened, _visited = open_window_menu(desk.control, run, window['id'], send)
        send('key', 'Down')
        wait(lambda: menu()['desktop_action_toggle']['focused'], 'the original Dock menu focuses Actions')
        send('key', 'Return')
        wait(lambda: any(row['action'] == 'new-window' and row['name'] == 'New Window' and row['focused']
                         for row in menu()['desktop_actions']), 'the original Dock menu focuses Terminal New Window')
        send('key', 'Return')

    project = home/'Project folder'
    project.mkdir()
    enter('cd -- "Project folder"; pwd > "$HOME/original-dir.txt"')
    wait(lambda: (home/'original-dir.txt').exists() and (home/'original-dir.txt').read_text().strip() == str(project),
         'the first interactive shell enters its project folder')
    original_pty = init.read_text().splitlines()[-1]
    def new_terminal():
        return next((w for w in desk.state()['windows'] if w['app_id'] == APP_ID and w['id'] != window['id']
                     and w['active'] and w['mapped'] and w['buffer']), None)

    openings = set()
    for cycle in range(dock_rounds * 2):
        label, start = ('Launcher', action_from_launcher) if cycle % 2 == 0 else ('Dock', action_from_dock)
        start()
        second = wait(new_terminal, 'an independent Terminal window takes keyboard focus')
        assert second['pid'] != window['pid']
        owner = wait(lambda: row if (row := launch_state(second['pid'])) and row['state'] == 'running'
                     and second['id'] in row['window_ids'] else None, 'the new Terminal has its own managed launch')
        assert owner['instance'] != slot['instance']

        def new_shell():
            state = init.read_text().splitlines()
            return state if len(state) == 5 and int(state[1]) == second['pid'] else None
        child, _parent, cwd, term, tty = wait(new_shell, 'the new shell reports its own PTY')
        assert int(child) != shell_pid and tty.startswith('/dev/pts/') and tty != original_pty
        assert cwd == str(home) and term == terminal_type
        child_ticks = process_start(int(child))
        assert child_ticks
        (home/f'{label}-dir.txt').unlink(missing_ok=True)
        enter(f'pwd > "$HOME/{label}-dir.txt"')
        path = home/f'{label}-dir.txt'
        wait(lambda: path.exists() and path.read_text().strip() == str(home), 'keyboard input reaches the new PTY')
        enter('exit 0')
        wait(lambda: (row := launch_state(second['pid'])) and row['exit_code'] == 0
             and not any(w['id'] == second['id'] for w in desk.state()['windows']),
             'closing the new shell retires only its window')
        wait(lambda: process_start(int(child)) != child_ticks, 'the new shell process is reaped')
        activation = activate_window_menu(desk.control, run, window['id'], send)
        assert activation['opening'] not in openings
        openings.add(activation['opening'])
        (home/f'after-{label}.txt').unlink(missing_ok=True)
        enter(f'pwd > "$HOME/after-{label}.txt"')
        path = home/f'after-{label}.txt'
        wait(lambda: path.exists() and path.read_text().strip() == str(project), 'the original PTY and folder are retained')
        record(f'{label} New Window opens an independent PTY and leaves the original shell in its project folder',
               original_window=window['id'], new_window=second['id'], original_pty=original_pty, new_pty=tty,
               activation=activation['window_action'])

    if check_titlebar:
        action_from_launcher()
        extra = wait(new_terminal, 'an extra Terminal opens for the close control')
        wait(lambda: init.read_text().splitlines()[1] == str(extra['pid']),
             'the extra shell is ready')
        send('mousemove', extra['x']+22, extra['y']+22, 'click', 1)
        wait(lambda: not any(w['id'] == extra['id'] for w in desk.state()['windows']),
             'red button closes only the extra Terminal')
        wait(lambda: (row := launch_state(extra['pid'])) and row['exit_code'] == 0,
             'deliberate window close does not leave a failed launch in the Dock')
        activate_window_menu(desk.control, run, window['id'], send)
        assert dimensions('after-close.txt', project) == resized
        record('red button closes a new terminal successfully while the original remains interactive')

    if files_folder:
        files_id = 'org.luma.Files'
        menu_parent = home/'Files terminal folders'
        destination = menu_parent/"--literal 中文 $HOME; 100%"
        destination.mkdir(parents=True)
        if selected_folder:
            readonly = project/'read-only target'
            readonly.mkdir(mode=0o555)
            link = menu_parent/'Terminal folder link'
            link.symlink_to(readonly)
        files = desk.open_app('Files', files_id)

        def files_state():
            return helpers['read'](run/'files-state.json')

        def files_ui():
            return files_state().get('ui', {})

        def folder_row(path):
            return wait(lambda: next((item for item in files_ui().get('visibleRows', [])
                                     if item['name'] == path.name), None),
                        'Files presents the original folder row')

        def open_folder(path):
            row = folder_row(path)
            desk.click(desk.window(files_id), row['geometry'])

            def selected():
                state = files_state()
                ui = state.get('ui', {})
                return (not state.get('busy') and ui.get('generation') == state.get('generation')
                        and ui.get('selectedRows') == [row['index']]
                        and ui.get('nativeFocused') and ui.get('listingFocused'))

            wait(selected, 'Files focuses the selected folder before the shortcut')
            send('key', 'ctrl+Down')  # Return renames the selected row.
            wait(lambda: (state := files_state()).get('path') == str(path) and not state.get('busy'),
                 'Files displays the selected folder '+path.name)

        def terminal_item():
            return wait(lambda: next((item['geometry'] for item in files_ui().get('contextEntries', [])
                                     if item['text'] == open_terminal_label and item['geometry']['enabled']), None),
                        'the Files menu offers Open in Terminal')

        def show_context(box):
            scale = desk.state()['outputs'][0]['scale']
            offset = files['geometry_offset']
            send('mousemove', round((files['x'] - offset['x'] + box['x'] + box['width']/2)*scale),
                 round((files['y'] - offset['y'] + box['y'] + box['height']/2)*scale), 'click', 3)
            return terminal_item()

        open_folder(menu_parent)

        def opened_terminal(expected):
            terminal = wait(lambda: next((w for w in desk.state()['windows'] if w['app_id'] == APP_ID
                                         and w['id'] != window['id'] and w['active'] and w['buffer']), None),
                            'Files opens an independent visible Terminal')
            child, parent, directory, term, tty = wait(
                lambda: state if (state := init.read_text().splitlines())[1] == str(terminal['pid']) else None,
                'the Terminal child reports the directory inherited from Files')
            assert directory == str(expected) and term == terminal_type and tty != original_pty
            assert Path(f'/proc/{child}/cwd').resolve() == expected
            owner = wait(lambda: row if (row := launch_state(terminal['pid'])) and row['state'] == 'running'
                         and terminal['id'] in row['window_ids'] else None, 'the Terminal belongs to the application service')
            assert int(parent) == owner['pid'] and terminal['pid'] != files['pid']
            wait(lambda: not shell_state().get('content_open', {}).get('request'), 'the launch settles after the window maps')
            return terminal, directory, tty

        def exit_new_terminal(terminal):
            enter('exit 0')
            wait(lambda: (row := launch_state(terminal['pid'])) and row['exit_code'] == 0
                 and not any(w['id'] == terminal['id'] for w in desk.state()['windows']),
                 'closing the new Terminal leaves the previous window running')

        if selected_folder:
            desk.click(files, show_context(folder_row(destination)['geometry']))
            terminal, directory, tty = opened_terminal(destination)
            assert files_state()['path'] == str(menu_parent)
            exit_new_terminal(terminal)
            record('the folder row opens an independent Terminal without navigating Files',
                   directory=directory, terminal=terminal['id'], pty=tty)
            activate_window_menu(desk.control, run, files['id'], send)

            accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            actor = accessibility(desk.session, run)
            try:
                wait(lambda: actor.request('retarget', pid=files['pid']), 'Files becomes available in AT-SPI')
                show_context(folder_row(link)['geometry'])
                actor.press(open_terminal_label, 'menu item')
                def confirmation():
                    chooser = shell_state().get('content_open', {})
                    dialog = next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'content_dialog'
                                   and w['visible'] and w['buffer']), None)
                    button = chooser.get('ui', {}).get('open', {})
                    return (chooser, dialog, button) if dialog and button.get('enabled') else None
                chooser, dialog, button = wait(confirmation, 'AT-SPI opens the visible Terminal confirmation')
                assert chooser['files'] == str(link)
                assert all(w['app_id'] != APP_ID or w['id'] == window['id'] for w in desk.state()['windows'])
                desk.click(dialog, button)
                terminal, directory, tty = opened_terminal(readonly)
                enter('pwd > "$HOME/readonly-terminal-dir.txt"')
                result = home/'readonly-terminal-dir.txt'
                wait(lambda: result.exists() and result.read_text().strip() == str(readonly),
                     'the PTY reads the original linked folder without requiring write access')
                exit_new_terminal(terminal)
                record('the AT-SPI action confirms and opens the read-only target of the selected folder link',
                       directory=directory, terminal=terminal['id'], pty=tty)
                activate_window_menu(desk.control, run, files['id'], send)
                # Restoring the link target's permissions refreshes the parent listing.
                # Leave it first so the shortcut cannot straddle that refresh.
                open_folder(destination)
            finally:
                actor.close()
                readonly.chmod(0o700)
        else:
            open_folder(destination)

        def from_background():
            desk.click(files, show_context(files_ui()['listing']))

        def from_actions():
            desk.click(files, files_ui()['fileActionsButton'])
            wait(lambda: files_ui().get('compactActionsOpen'), 'Files opens the Actions menu')
            send('key', 'End')
            wait(lambda: next((item for item in files_ui().get('compactActions', [])
                              if item['name'] == 'openFolderInTerminal' and item['geometry']['focused']
                              and item['inView']), None), 'End focuses and reveals the Terminal action')
            send('key', 'Return')

        for label, start in (('Background menu', from_background), ('Actions keyboard', from_actions)):
            wait(lambda: (current := desk.window(files_id)) and current['active'], 'Files is the active application')
            files = desk.window(files_id)
            start()
            terminal, directory, tty = opened_terminal(destination)
            if label == 'Actions keyboard':
                activate_window_menu(desk.control, run, files['id'], send)
                desk.click(files, files_ui()['chrome']['close'])
                wait(lambda: not desk.window(files_id), 'closing Files withdraws the source window')
                activate_window_menu(desk.control, run, terminal['id'], send)
            enter('echo "independent PTY" > terminal-output.txt')
            output = destination/'terminal-output.txt'
            wait(lambda: output.exists() and output.read_text() == 'independent PTY\n',
                 'the focused Terminal runs a real command relative to the Files folder')
            output.unlink()
            exit_new_terminal(terminal)
            record(f'{label} opens a managed Terminal in the literal Files directory',
                   directory=directory, files=files['id'], terminal=terminal['id'], pty=tty,
                   files_closed=label == 'Actions keyboard')
        activate_window_menu(desk.control, run, window['id'], send)

    shell_ticks = process_start(shell_pid)
    enter('exit 23')
    wait(lambda: (row := launch_state(window['pid'])) and row['instance'] == slot['instance'] and row['exit_code'] == 23
         and row['state'] == 'failed' and not desk.window(APP_ID), 'the original shell failure closes the terminal')
    assert shell_ticks and process_start(shell_pid) != shell_ticks
    record('shell exit status reaches the Launcher and the original shell is reaped')

    config = run/'config/foot/foot.ini'
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[main]\ninitial-window-size-chars=64x20\n')
    init.unlink()
    second_window, second, fresh_shell = open_terminal()
    size = dimensions('custom-size.txt')
    assert second_window['id'] != window['id'] and second['instance'] != slot['instance']
    assert size == '20 64', size
    if backend == 'foot':
        assert str(config) in (run/'applications'/second['instance']/'output.log').read_text()
    enter('printf "%s\\n" retry-ok > retry.txt')
    wait(lambda: (home/'retry.txt').exists() and (home/'retry.txt').read_text() == 'retry-ok\n', 'fresh shell input')
    record('retry starts a fresh shell and reads a terminal configuration written after launch')
    return {pid: process_start(pid) for pid in (second['pid'], fresh_shell)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--terminal-backend', choices=('foot', 'vte'))
    parser.add_argument('--dock-rounds', type=int, default=1, help='Repeat Launcher and Dock new-window roundtrips')
    parser.add_argument('--files-folder', action='store_true', help='Exercise the Files folder actions too')
    parser.add_argument('--selected-folder', action='store_true', help='Also exercise the Files folder row and AT-SPI')
    parser.add_argument('--ime-cursor-stress', nargs='?', const=8, type=int, metavar='ROUNDS',
                        help='verify consecutive Fcitx commits while the PTY moves the terminal cursor (default: 8)')
    args = parser.parse_args()
    if args.dock_rounds < 1:
        parser.error('--dock-rounds must be positive')
    if args.ime_cursor_stress is not None and args.ime_cursor_stress < 1:
        parser.error('--ime-cursor-stress requires a positive number of rounds')
    files_folder = args.files_folder or args.selected_folder
    product, launcher = ROOT, None
    bundle = {}
    flags = ('--with-ime', '--profile', args.profile)
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        flags = ('--with-ime',)
    selected_backend = (bundle.get('terminal', {}).get('backend') if bundle else default_terminal_backend()) or 'foot'
    backend = args.terminal_backend or selected_backend
    if bundle and backend != selected_backend:
        parser.error('--terminal-backend must match the installed bundle')
    if not bundle and args.terminal_backend:
        flags += ('--terminal-backend', args.terminal_backend)
    if backend == 'vte':
        artifact = product/VTE_LIBRARY
    else:
        artifact = product/('.local/terminal/usr/bin/foot' if 'terminal' in bundle else '.local/terminal-ime/foot')
    base = ROOT/'.local/verification'/f'terminal-application-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    (home/'.bashrc').write_text(BASH_RC)
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    paths = [ROOT/'ui/foot/foot.ini', ROOT/'dependencies/fonts/source.json',
             ROOT/'dependencies/terminal-packages.sha256', ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/terminal').iterdir()),
             ROOT/'dependencies/smithay/0022-text-input-keep-ime-serial-on-cursor-only.patch',
             *[ROOT/'scripts'/name for name in ('terminal_session.py', 'bootstrap-terminal.sh',
                'bootstrap-terminal-ime.sh', 'run-session.py',
                'desktop_catalog.py', 'application_service.py', 'application_model.py', 'application_process.py',
                'verify-session-profile.py', 'validation_remote.py', 'validation_dock.py', 'launch-ime.py')],
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    source_files = {str(path.relative_to(ROOT)): product/path.relative_to(ROOT) for path in paths}
    if backend == 'vte':
        for relative in ('ui/tokens.json', 'scripts/appearance_preferences.py', 'scripts/luma-terminal.py', 'scripts/bootstrap-vte-terminal.sh',
                         'dependencies/terminal-vte-packages.sha256'):
            source_files[relative] = product/relative
    fixtures = (Path(__file__), *[ROOT/'scripts'/name for name in
                                 ('verify-session-profile.py', 'validation_remote.py', 'validation_dock.py')])
    source_files.update((str(path.relative_to(ROOT)), path) for path in fixtures)
    if files_folder:
        for relative in ('files/Files.qml', 'files/main.py', 'files/open_content.py', 'shell/content_open.py',
                         'shell/ContentOpenWindow.qml', 'scripts/content_open_worker.py',
                         'scripts/application_content.py', 'scripts/application_exec_gate.py'):
            source_files[relative] = product/relative
    if args.selected_folder:
        for relative in ('scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py'):
            source_files[relative] = ROOT/relative
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in source_files.items()})
    if args.installed_bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}

    def record(name, *, passed=True, **details):
        result['checks'].append(dict(name=name, passed=passed, **details))
        print(name if passed else f'FAIL: {name}', flush=True)

    try:
        assert artifact.is_file(), f'Missing the selected terminal runtime at {artifact}'
        environment = {'SHELL': '/bin/bash', 'XDG_DATA_DIRS': str(base/'empty')}
        if args.chinese:
            environment['LC_ALL'] = 'zh_CN.UTF-8'
        if args.selected_folder:
            environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
            environment['GSETTINGS_SCHEMA_DIR'] = os.environ.get(
                'GSETTINGS_SCHEMA_DIR', '/usr/share/glib-2.0/schemas')
        with helpers['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=flags, session_root=product, launcher=launcher,
                               extra_env=environment) as (proc, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    running = exercise(helpers['Desktop'](run, session, control, remote), home, product,
                                       backend, artifact, record,
                                       files_folder=files_folder, selected_folder=args.selected_folder,
                                       open_terminal_label='在终端中打开' if args.chinese else 'Open in Terminal',
                                       ime_cursor_rounds=args.ime_cursor_stress, dock_rounds=args.dock_rounds,
                                       check_titlebar=backend == 'vte' and not bundle)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0
        assert all(ticks and process_start(pid) != ticks for pid, ticks in running.items()), running
        assert [path_identity(path) for path in references] == before
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
        record('stopping the isolated session reaps its terminal and shell and preserves the reference display')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
