"""Activate an unambiguous application through actual native Dock input."""
import json
import os
import re
import subprocess
import time

from validation import wait


def open_dock_options(desk, menu, opened):
    """Navigate the same native popup. Older installed bundles expose pins directly."""
    if 'options_action' not in opened:
        return opened
    opening = opened['opening']
    assert opened['options_action']['visible'] and not opened['pin_action']['visible']
    current = opened
    for _ in range(len(opened['items']) + len(opened['desktop_actions']) + 8):
        if current['options_action']['focused'] and current['options_action']['in_view']:
            break
        desk.send('key', 'Tab' if current.get('awaiting_command') else 'Down')
        current = wait(lambda: m if (m := menu()) and m['opening'] == opening
                       and m['native_focused'] and m != current else None, 'advance in the original menu')
    assert current['options_action']['focused'] and current['options_action']['in_view']
    desk.send('key', 'Right')
    return wait(lambda: m if (m := menu()) and m['opening'] == opening
                and m['native_focused'] and m.get('page') == 'options'
                and m['pin_action']['focused'] and m['pin_action']['in_view'] else None,
                'Options focuses the pin command without replacing the popup')


def move_to_verified_edge(desk, x, y):
    """Check the receiving pointer for the active input route in canvas pixels."""
    if desk.remote and desk.remote.active['delivery'] == 'control':
        desk.send('mousemove', x, y)
        wait(lambda: desk.control.request('metrics').get('remote_pointer_position') == [x, y],
             f'the active remote seat reaches the secondary edge at {(x, y)}')
        return

    def point(*command):
        report = subprocess.check_output(['xdotool', *command], env=desk.env, text=True, timeout=5)
        fields = dict(line.split('=', 1) for line in report.splitlines() if '=' in line)
        return int(fields['X']), int(fields['Y'])

    origin = point('getwindowgeometry', '--shell', str(desk.session['host_window']))
    desk.send('mousemove', x, y)
    wait(lambda: point('getmouselocation', '--shell') == (origin[0] + x, origin[1] + y),
         f'the isolated X11 pointer reaches the secondary edge at {(x, y)}')


def dock_drop_timeout(desk, desktop_id, dock, requested, dock_button, previous, x11_state):
    """Snapshot the held offer before querying the private XWayland server."""
    details = dict(monotonic_ns=time.monotonic_ns(), desktop_id=desktop_id, dock=dock, requested=requested, x11=None)

    def probe(name, read):
        try:
            return read()
        except Exception as error:
            details.setdefault('errors', {})[name] = type(error).__name__

    def counters(state):
        return {key: state.get(key) for key in ('file_drags_started', 'file_drags_finished',
                                                'file_drag_reads', 'file_drag_accepted')}

    if previous is not None:
        details['x11'] = dict(previous=counters(previous), source=probe('source', lambda: counters(x11_state())))
    details['observed'] = probe('dock', lambda: dock_button(desktop_id))
    metrics = probe('metrics', lambda: desk.control.request('metrics')) or {}
    details.update(pointer=metrics.get('pointer_window'), grabbed=metrics.get('pointer_grabbed'),
                   buttons=metrics.get('pointer_buttons_pressed'), pressed=metrics.get('pointer_internal_pressed_count'))
    if previous is not None:
        def query(*args):
            env = os.environ | {'DISPLAY': desk.session['xwayland_display'],
                                'XAUTHORITY': desk.session['xwayland_authority']}
            return subprocess.run(args, env=env, capture_output=True, check=True, text=True, timeout=2).stdout

        server = {}
        details['x11']['server'] = server
        server['pointer'] = probe('pointer', lambda: query('xdotool', 'getmouselocation'))
        # A hit on the Dock does not prove the X11 window beneath the pointer
        # advertised XDND. Resolve the live XID, not the Wayland window id.
        match = re.search(r'\bwindow:([1-9][0-9]*)\b', server['pointer'] or '')
        if match:
            server['xdnd'] = probe('xdnd', lambda: query('xprop', '-id', match[1],
                                                       '32c', 'XdndAware', '32x', 'XdndProxy'))
        server['windows'] = probe('windows', lambda: query('xwininfo', '-root', '-tree', '-int'))
        details['x11']['after_queries_ns'] = time.monotonic_ns()
        details['x11']['after_queries'] = probe('after_queries', lambda: counters(x11_state()))
    return details


def side_dock_height(state, output_height, size='medium'):
    limit, thickness = {'small': (448, 76), 'medium': (520, 88), 'large': (616, 104)}[size]
    if state.get('dock_fits_side_items') and state['dock_items'] < 3:
        rows = state['dock_items']
        length = 342 + rows * 54 + max(0, rows - 1) * 8
        limit = (length * thickness + 44) // 88
    if state.get('dock_side_grows') and state['dock_items'] > 3:
        pitch = (54 * thickness + 44) // 88 + (8 * thickness + 44) // 88
        limit += (state['dock_items'] - 3) * pitch
    return min(limit, output_height - 60)


def bottom_dock_width(state, output_width, size='medium'):
    """Expected logical width, including the fixed layout of earlier bundles."""
    base, step = {'small': (448, 74), 'medium': (520, 86), 'large': (616, 102)}[size]
    if 'dock_icon_pitch' in state and (state.get('dock_fits_unpinned') or state['dock_items'] >= 3):
        pitch, trim = {'small': (54, 19), 'medium': (62, 22), 'large': (73, 25)}[size]
        floor = {'small': 345, 'medium': 400, 'large': 473}[size]
        if state.get("dock_reserves_first_app"):
            floor = 7 * pitch + trim - {'small': 4, 'medium': 5, 'large': 6}[size]
        return min(max(floor, (6 + state['dock_items']) * pitch + trim), output_width - 32)
    return min(base + max(0, state.get('dock_items', 0) - 3) * step, output_width - 32)


def drag_bottom_thumb(desk, dock, view, *, to_end):
    """Scroll using the live thumb without changing application focus."""
    before = view()
    area, scroll = before['dock_area'], before['dock_scroll']
    track, thumb = scroll['track'], scroll['thumb']
    assert track['visible'] and thumb['visible'] and 0 < thumb['width'] < track['width']
    assert area['y'] + area['height'] <= track['y']
    assert track['y'] + track['height'] <= dock['height']
    destination = scroll['content_width'] - scroll['viewport_width'] if to_end else 0
    scale = desk.state()['outputs'][0]['scale']
    x = round((dock['x'] + thumb['x'] + thumb['width']/2)*scale)
    y = round((dock['y'] + thumb['y'] + thumb['height']/2)*scale)
    end = round((dock['x'] + track['x'] + (track['width'] - 1 if to_end else 1))*scale)

    def active():
        return [w['id'] for w in desk.state()['windows'] if w['role'] == 'application' and w['active']]

    original = active()
    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        wait(lambda: view()['dock_scroll']['thumb_pressed'], 'real press grabs the scroll thumb')
        desk.send('mousemove', end, y)
        wait(lambda: abs(view()['dock_scroll']['position'] - destination) < .01,
             'the thumb moves the application strip to the selected edge')
    finally:
        desk.send('mouseup', 1)
    wait(lambda: not view()['dock_scroll']['thumb_pressed'], 'release ends the thumb drag')
    current = view()
    assert abs(current['dock_scroll']['position'] - destination) < .01
    assert active() == original
    return current


def activate_window(control, run, window_id, send_input, *, overflow='drag', settle=False):
    """Use observed Dock geometry or keyboard navigation for the original target.

    This helper never submits an activation RPC. Multiple roots need a real
    window-menu selection and are deliberately outside this helper's scope.
    """
    def ready():
        state = control.state()['state']
        target = next((w for w in state['windows'] if w['id'] == window_id), None)
        shell = next((w for w in state['windows'] if w.get('shell_panel') == 'dock'
                      and w['mapped'] and w['visible'] and w['buffer']), None)
        path = run / 'shell-state.json'
        if not target or not shell or not path.exists():
            return None
        diagnostic = json.loads(path.read_text())
        if not any(w['role'] == 'shell' and w['pid'] == shell['pid']
                   for w in diagnostic.get('state', {}).get('windows', [])):
            return None
        roots = [w for w in state['windows'] if w['application'] == target['application']
                 and w['role'] == 'application' and not w.get('parent')]
        assert len(roots) == 1, 'Use actual window-menu selection for multiple roots'
        ui = diagnostic.get('switcher_ui', {})
        row = next((r for r in ui.get('dock_buttons', [])
                    if r['application'] == target['application']), None)
        area = ui.get('dock_area')
        if not row or not area:
            return None
        button = next((control['geometry'] for control in ui.get('dock_controls', [])
                       if control['key'] == row.get('key')), row['geometry'])
        if not button['visible'] or not button['enabled']:
            return None
        left = max(button['x'], area['x'])
        right = min(button['x'] + button['width'], area['x'] + area['width'])
        top = max(button['y'], area['y'])
        bottom = min(button['y'] + button['height'], area['y'] + area['height'])
        vertical = ui.get('dock_scroll', {}).get('vertical', False)
        if top >= bottom and not (vertical and overflow == 'keyboard'):
            return None
        y = (top + bottom) / 2
        grip = row.get('pin_grip')
        # The pin handle is a separate pointer target even though the
        # activation control can occupy the full width of the same row.
        if (grip and grip['visible'] and grip['enabled']
                and grip['y'] <= y < grip['y'] + grip['height']
                and left < grip['x'] + grip['width'] and right > grip['x']):
            left, right = max(((left, min(right, grip['x'])),
                               (max(left, grip['x'] + grip['width']), right)),
                              key=lambda span: span[1] - span[0])
        scale = state['outputs'][0]['scale']
        return dict(shell=shell, button=button, area=area, scale=scale, ui=ui,
                    left=left, right=right, y=y, pin_grip=grip, visible_height=bottom-top)

    assert overflow in ('drag', 'keyboard')
    # Mapping another client can recenter the surface while the Shell
    # publishes its new button positions. Compare consecutive observations
    # before dispatching a click in tests that activate right after mapping.
    previous = None

    def settled_button():
        nonlocal previous
        current = ready()
        if current is None:
            previous = None
            return None
        shell, ui = current['shell'], current['ui']
        if (shell['width'], shell['height']) != (ui['dock_width'], ui['dock_height']):
            previous = None
            return None
        position = (shell['x'], shell['y'], current['left'], current['right'], current['y'])
        stable = previous == position
        previous = position
        return current if stable else None

    view = wait(settled_button if settle else ready, 'current unambiguous Dock application button')
    drags = []
    if overflow == 'drag':
        for _ in range(12):
            if view['right'] - view['left'] > 16:
                break
            shell, area, scale = (view[k] for k in ('shell', 'area', 'scale'))
            # A button near the right edge can begin inside the viewport and
            # still need a leftward drag to bring enough of it into view.
            direction = 1 if view['button']['x'] < area['x'] else -1
            visible_width = max(0, view['right'] - view['left'])
            local_y = area['y'] + area['height'] / 2
            center = area['x'] + area['width'] / 2
            # A pin handle's mouse area prevents Flickable from taking the drag.
            # Keep the origin clear of its bounds after scaling and rounding.
            handles = [(grip['x'] - 2, grip['x'] + grip['width'] + 2)
                       for row in view['ui']['dock_buttons'] if (grip := row.get('pin_grip'))
                       and grip['enabled'] and grip['y'] <= local_y < grip['y'] + grip['height']]
            origins = [center, *(edge for bounds in handles for edge in bounds)]
            safe = [x for x in origins if area['x'] + 2 <= x <= area['x'] + area['width'] - 2
                    and not any(left < x < right for left, right in handles)]
            assert safe, 'No scroll origin outside the Dock pin handles'
            local_x = min(safe, key=lambda x: abs(x - center))
            x = round((shell['x'] + local_x) * scale)
            y = round((shell['y'] + local_y) * scale)
            distance = min(130, area['width'] / 3) * scale
            before = view['ui']['dock_scroll']['position']
            send_input('mousemove', x, y, 'mousedown', 1)
            try:
                time.sleep(.1)
                # Continue beyond the threshold and grab handoff. Two isolated
                # motion events can end before Flickable moves its content.
                for step in range(1, 13):
                    send_input('mousemove', x + round(direction * distance * step / 12), y)
                    time.sleep(.03)
            finally:
                send_input('mouseup', 1)
            def settled():
                current = ready()
                if current:
                    scroll = current['ui']['dock_scroll']
                    if not scroll['dragging'] and not scroll['moving'] and abs(scroll['position'] - before) > 1:
                        return current
                return None

            view = wait(settled, 'the original Dock drag moves and settles')
            after = view['ui']['dock_scroll']['position']
            drags.append(dict(start=[x, y], direction=direction, motions=12,
                              visible_width_before=visible_width, position_before=before, position_after=after))
        else:
            raise AssertionError('Original target not exposed by real Dock dragging')
    elif view['right'] - view['left'] <= 16 or view['visible_height'] <= 16:
        # Use the existing visible keyboard route for overflow, without poking
        # contentX or manufacturing a Shell receipt. Pointer dragging is a
        # separate interaction and is not claimed by this check.
        advance = 'Down' if view['ui']['dock_scroll'].get('vertical') else 'Right'
        send_input('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: ready()['ui'].get('root_focused'), 'actual Dock keyboard entry')
        visited = []
        for _ in range(64):
            view = wait(ready, 'current Dock keyboard geometry')
            button, ui = view['button'], view['ui']
            focused = next((c for c in ui.get('dock_controls', []) if c['focused']), None)
            if focused and all(abs(focused['geometry'][k] - button[k]) < 1
                               for k in ('x', 'y', 'width', 'height')):
                send_input('key', 'space')
                wait(lambda: any(w['id'] == window_id and w['active']
                                 for w in control.state()['state']['windows']),
                     'actual Dock keyboard activates original window')
                return dict(window=window_id, input='native XTEST', method=f'Super+F6/{advance}/Space',
                            visited=visited, clicks=0)
            previous = ui.get('dock_focus')
            visited.append(previous)
            send_input('key', advance)
            wait(lambda: ready()['ui'].get('dock_focus') != previous, 'actual Dock focus advances')
        raise AssertionError('Original target not reachable by Dock keyboard navigation')
    shell, scale = (view[k] for k in ('shell', 'scale'))
    x = round((shell['x'] + (view['left'] + view['right']) / 2) * scale)
    y = round((shell['y'] + view['y']) * scale)
    send_input('mousemove', x, y, 'click', 1)
    wait(lambda: any(w['id'] == window_id and w['active']
                     for w in control.state()['state']['windows']),
         'single real Dock click activates the original window')
    return dict(window=window_id, x=x, y=y, clicks=1, drags=drags,
                activation_span=[view['left'], view['right']], pin_grip=view['pin_grip'],
                method='pointer', input='native XTEST')


def focus_dock(control, shell_state, send_input, target_key, *, reuse_entry=False, limit=128):
    """Walk actual Qt focus one handled key at a time within one Dock entry."""
    def dock_focus(diagnostic, generation):
        observed = diagnostic.get('state', {}).get('dock_keyboard', {})
        if (not diagnostic.get('shell_root_focused') or not observed.get('active')
                or observed.get('panel', 'dock') != 'dock' or observed.get('generation') != generation):
            return None
        focus = diagnostic.get('dock_keyboard_focus')
        if focus is None:
            # Older installed bundles only publish focus with the UI snapshot.
            key = diagnostic.get('switcher_ui', {}).get('dock_focus')
            return dict(key=key, navigation=None) if key else None
        if focus['entry_generation'] == generation and focus['key']:
            return focus

    def entered():
        diagnostic = shell_state()
        current = control.state()['state']['dock_keyboard']
        notice = diagnostic.get('dock_entry', {}).get('last') or {}
        # An unchanged focused control need not render another frame. Use the
        # live Qt focus and the subscribed Core state, not a previous layout.
        generation = current['generation']
        if (current['active'] and current.get('panel', 'dock') == 'dock'
                and notice.get('entry_generation') == generation and dock_focus(diagnostic, generation)):
            return generation

    # A headless launch can leave the original Dock entry active. In that
    # case another Super+F6 need not generate a new entry notice.
    generation = entered() if reuse_entry else None
    if generation is None:
        send_input('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        generation = wait(entered, 'actual current Dock entry consumed and focused')
    visited = []
    for _ in range(limit):
        key = target_key()
        focus = wait(lambda: dock_focus(shell_state(), generation), 'live Dock control has focus')
        if focus['key'] == key:
            return focus, visited
        visited.append(focus['key'])
        send_input('key', 'Right')

        def advanced():
            current = dock_focus(shell_state(), generation)
            if not current:
                return False
            if focus['navigation'] is None:
                return current['key'] != focus['key']
            return current['navigation'] > focus['navigation']

        wait(advanced, 'Qt handles the actual Dock navigation key')
    raise AssertionError('Dock control is not reachable: ' + key)


def open_window_menu(control, run, window_id, send_input, *, via_chooser=False):
    """Open the live window's original Dock menu using keyboard navigation."""
    def shell_state():
        return json.loads((run/'shell-state.json').read_text())

    def ui():
        return shell_state()['switcher_ui']

    def current_row():
        # Startup metadata can replace an application's catalog association.
        # Follow only the same original window, never a title or another root.
        target = next((w for w in control.state()['state']['windows'] if w['id']==window_id), None)
        assert target is not None, 'Original window was withdrawn'
        return next((r for r in ui()['dock_buttons'] if r['application']==target['application']), None)

    def can_open_dock():
        state = control.state()['state']
        windows = state['windows']
        assert any(w['id']==window_id for w in windows), 'Original window was withdrawn'
        return state['shell_connected'] and any(w['shell_panel']=='dock' and w['mapped'] and w['buffer']
                                                for w in windows)

    # A restored fullscreen window can keep the Dock unpainted until entry.
    wait(can_open_dock, 'original Dock surface is mapped')
    application = None

    def target_key():
        nonlocal application
        row = wait(current_row, 'current original window application Dock entry')
        application = row['application']
        return 'chooser:' + row['key'].split(':', 1)[1] if via_chooser else row['key']

    focus, visited = focus_dock(control, shell_state, send_input, target_key)
    key = focus['key']
    previous_openings = {m['opening'] for m in ui().get('window_menus', []) if m['opening']}
    position = shell_state()['state'].get('dock_position', 'bottom')
    send_input('key', 'space' if via_chooser else ('Down' if position == 'bottom' else 'Menu'))

    def menu():
        # The application association can change while Qt opens the popup.
        # Match the original window and a new opening for this key press.
        menus = [m for m in ui().get('window_menus', [])
                 if m['visible'] and m['opening'] and m['opening'] not in previous_openings
                 and any(item['window'] == str(window_id) for item in m['items'])]
        return menus[0] if len(menus) == 1 else None
    try:
        opened = wait(menu, 'actual original window menu opens')
        opening = opened['opening']
        wait(lambda: (current := menu()) and current['opening']==opening and current['native_focused'],
             'original popup QWindow receives native keyboard focus')
    except AssertionError as error:
        try:
            diagnostic = shell_state()
            metrics = control.request('metrics')
            selected = diagnostic['switcher_ui']
            details = dict(window=window_id, application=application, key=key, visited=visited,
                           before_down=focus, after_down=selected['dock_focus'],
                           menus=selected.get('window_menus'), dock_entry=diagnostic.get('dock_entry'),
                           shell_root_focused=diagnostic.get('shell_root_focused'),
                           dock_keyboard=diagnostic['state']['dock_keyboard'],
                           shell_popup=diagnostic.get('popup_authority'),
                           core_popup=metrics['shell_input']['popup_authority'],
                           last_input_receipt=metrics['shell_input'].get('last'))
            (run/'dock-menu-failure.json').write_text(json.dumps(details, indent=2)+'\n')
            error.add_note(f"Core popup authority {details['core_popup']}")
        except Exception as diagnostic_error:
            error.add_note(f'Could not capture live Dock diagnostics: {diagnostic_error}')
        raise
    return menu, opened, visited


def _action_target(control):
    return control['operation'], control.get('workspace') or None


def window_control_point(button, shell, popup, scale, *, below_preview=None):
    """Return physical coordinates inside the presented popup, including older Dock-relative UI."""
    if not popup:
        return None
    if rect := button.get('popup_geometry'):
        x, y = popup['x'] + rect['x'], popup['y'] + rect['y']
    else:
        rect = button['geometry']
        offset = shell['geometry_offset']
        x = shell['x'] - offset['x'] + rect['x']
        y = shell['y'] - offset['y'] + rect['y']
    if not (rect['width'] > 0 and rect['height'] > 0
            and popup['x'] <= x <= popup['x'] + popup['width'] - rect['width']
            and popup['y'] <= y <= popup['y'] + popup['height'] - rect['height']):
        return None
    # Before the thumbnail occupies its slot, both rows can fit the
    # final popup but still point into the preview instead of the list.
    if below_preview is not None and y < below_preview['y'] + below_preview['height']:
        return None
    return round((x + rect['width']/2)*scale), round((y + rect['height']/2)*scale)


def hover_window_control(control, menu, opening, window_id, send_input, operation, workspace=None, *, run=None):
    """Aim at the original window button and wait for its hover before click or hold."""
    requested_control = (operation, workspace)
    current_menu = None
    stage = 'menu'

    def presented_pointer_target():
        nonlocal current_menu, stage
        stage = 'menu'
        current_menu = menu()
        if (not current_menu or current_menu['opening'] != opening
                or not current_menu['native_focused']):
            return None
        stage = 'button'
        button = next((item for item in current_menu['state_controls']
                       if _action_target(item) == requested_control
                       and item['window'] == str(window_id)
                       and item['focused'] and item['in_view']
                       and item['geometry']['enabled']), None)
        if not button:
            return None
        stage = 'dock'
        state = control.state()['state']
        shell = next((w for w in state['windows'] if w['shell_panel'] == 'dock'
                      and w['mapped'] and w['visible'] and w['buffer']), None)
        metrics = control.request('metrics')
        popup = metrics.get('shell_popup_geometry')
        if not shell:
            return None
        stage = 'geometry'
        scale = state['outputs'][0]['scale']
        point = window_control_point(button, shell, popup, scale)
        if point is None:
            return None
        hovered = button.get('hovered', metrics.get('pointer_window') == shell['id'])
        return dict(x=point[0], y=point[1], scale=scale, dock=shell['id'], control=button, popup=popup,
                    hovered=hovered, pointer_window=metrics.get('pointer_window'),
                    pointer_buttons_pressed=metrics.get('pointer_buttons_pressed'))

    last_layout = aimed_layout = aimed_at = None
    aim_count = 0

    def hovered_pointer_target():
        nonlocal last_layout, aimed_layout, aimed_at, aim_count, stage
        target = presented_pointer_target()
        if target is None:
            last_layout = None
            return None
        position = (target['x'], target['y'])
        popup = target['popup']
        layout = (position, target['dock'], popup['x'], popup['y'], popup['width'], popup['height'])
        page_height = (current_menu.get('desktop_action_toggle') or {}).get('pageHeight')
        if page_height is not None:
            # Changing the selected window can shrink the menu. The new Qt
            # button can fit inside the old, taller popup at the wrong y.
            # Wait for matching heights and the same placement on both reads.
            if round(page_height) != popup['height']:
                last_layout = None
                return None
            if last_layout != layout:
                last_layout = layout
                return None
        if layout != aimed_layout:
            stage = 'move'
            aimed_layout = layout
            aimed_at = position
            aim_count += 1
            # Reopening at the last click position leaves X11
            # stationary. Approach from within the same button.
            if target['control']['geometry']['width'] >= 6:
                send_input('mousemove', position[0] - 1, position[1])
            send_input('mousemove', *position)
            return None
        stage = 'hover'
        return target if target['hovered'] else None

    try:
        return wait(hovered_pointer_target, 'the original state button receives pointer hover')
    except AssertionError as error:
        if run is not None:
            try:
                # Teardown removes the probe windows. Keep the final Qt sample
                # and query Core while the original session is still alive.
                last = current_menu or {}
                fields = ('window', 'operation', 'workspace', 'focused', 'visible', 'hovered',
                          'in_view', 'geometry', 'popup_geometry')
                buttons = [{key: item.get(key) for key in fields} for item in last.get('state_controls', ())
                           if item.get('focused') or item.get('hovered') or _action_target(item) == requested_control]
                state = control.state()['state']
                metrics = control.request('metrics')
                dock = next((w for w in state['windows'] if w.get('shell_panel') == 'dock'), {})
                details = dict(stage=stage, window=window_id, operation=operation, workspace=workspace,
                               aimed_at=aimed_at, aim_count=aim_count, menu_found=bool(last),
                               menu_height=(last.get('desktop_action_toggle') or {}).get('pageHeight'),
                               same_opening=last.get('opening') == opening, native_focused=last.get('native_focused'),
                               buttons=buttons, scale=state['outputs'][0]['scale'],
                               target_present=any(w['id'] == window_id for w in state['windows']),
                               dock={key: dock.get(key) for key in ('id', 'x', 'y', 'width', 'height',
                                     'geometry_offset', 'mapped', 'visible', 'layout_pending', 'buffer')},
                               core={key: metrics.get(key) for key in ('shell_popup_geometry', 'pointer_window',
                                     'pointer_grabbed', 'pointer_buttons_pressed', 'pointer_internal_pressed_count')})
                (run/'dock-hover-failure.json').write_text(json.dumps(details, indent=2)+'\n')
            except Exception as diagnostic_error:
                error.add_note(f'Could not capture Dock hover diagnostics: {type(diagnostic_error).__name__}')
        raise


def activate_window_menu(control, run, window_id, send_input, *, expected_window_id=None,
                         operation='activate', pointer=False, inspect_action=None, wait_for_focus=True,
                         after_submit=None, workspace=None):
    """Select the exact live window in the actual keyboard-driven Dock menu.

    The selected root can legitimately resolve to its modal descendant; callers
    supply that expected focus identity rather than replacing the selected root.
    A caller testing deferred activation can inspect the accepted action before it focuses.
    """
    assert operation in ('activate', 'minimize', 'maximize', 'unmaximize', 'fullscreen', 'unfullscreen',
                         'center', 'move_to_other_display', 'close', 'application_overview', 'minimize_application',
                         'restore_application', 'move_window_here', 'move_window_to_workspace', 'move_application_here',
                         'new_files_window', 'open_files_trash',
                         'tile_left', 'tile_right', 'tile_top', 'tile_bottom', 'tile_top_left', 'tile_top_right',
                         'tile_bottom_left', 'tile_bottom_right', 'untile',
                         'arrange_left_right', 'arrange_right_left', 'arrange_top_bottom', 'arrange_bottom_top')
    assert (workspace is not None) == (operation == 'move_window_to_workspace')

    requested_control = (operation, workspace)
    expected = window_id if expected_window_id is None else expected_window_id
    menu, opened, visited = open_window_menu(control, run, window_id, send_input)
    application, opening = opened['application'], opened['opening']
    selected = []
    pointer_attempt = None
    for _ in range(len(opened['items'])+1):
        current = wait(menu, 'original menu remains open')
        assert current['opening']==opening, 'Original menu opening changed'
        focused = next((item for item in current['items'] if item['focused']), None)
        if not focused:
            wait(lambda: any(item['focused'] for item in menu()['items']), 'menu item receives actual focus')
            continue
        selected.append(focused['window'])
        if focused['window']==str(window_id):
            if operation=='activate':
                send_input('key', 'Return')
            else:
                send_input('key', 'Right')
                for _ in range(len(opened.get('state_controls', [])) + 1):
                    current = wait(menu, 'original window menu with state controls')
                    assert current['opening']==opening
                    controls = current.get('state_controls',[])
                    chosen = next((c for c in controls if c['focused']),None)
                    if not chosen:
                        wait(lambda: any(c['focused'] for c in menu()['state_controls']), 'state control focus')
                        continue
                    assert chosen['window']==str(window_id)
                    if _action_target(chosen) == requested_control:
                        if pointer:
                            pointer_attempt = hover_window_control(
                                control, menu, opening, window_id, send_input, operation, workspace, run=run)
                            chosen = pointer_attempt['control']
                        if inspect_action is not None:
                            inspect_action(chosen)
                        if pointer:
                            send_input('click', 1)
                        else:
                            send_input('key','Return')
                        break
                    previous = _action_target(chosen)
                    send_input('key','Right')
                    wait(lambda: any(c['focused'] and _action_target(c) != previous for c in menu()['state_controls']), 'state control advances')
                else:
                    raise AssertionError('Original window operation not reachable')
            if after_submit:
                after_submit()

            def completed():
                diagnostic = json.loads((run/'shell-state.json').read_text())
                last = diagnostic.get('window_actions',{}).get('last') or {}
                parts = opening.split(':')
                accepted = (last.get('event')=='reply' and last.get('window')==str(window_id)
                    and last.get('operation','activate')==operation and last.get('popup')==parts[0]
                    and (workspace is None or last.get('workspace') == workspace)
                    and last.get('opening')==parts[-1] and last.get('status')=='accepted'
                    and last.get('consumed') is True and not last.get('replayed'))
                focus = not wait_for_focus or operation!='activate' or any(w['id']==expected and w['active']
                            for w in control.state()['state']['windows'])
                return diagnostic if menu() is None and accepted and focus else None
            try:
                diagnostic = wait(completed, 'original menu action accepted and popup closed')
            except AssertionError as error:
                if pointer_attempt is not None or operation == "activate":
                    try:
                        metrics = control.request('metrics')
                        shell_state = json.loads((run/'shell-state.json').read_text())
                        details = dict(opening=opening, window=window_id, operation=operation,
                            pointer=pointer_attempt, menu=menu(), actions=shell_state.get('window_actions'),
                            popup=metrics.get('shell_popup_geometry'), pointer_window=metrics.get('pointer_window'),
                            pointer_grabbed=metrics.get('pointer_grabbed'),
                            last_receipt=metrics.get('shell_input', {}).get('last'))
                        (run/'dock-window-action-failure.json').write_text(json.dumps(details, indent=2)+'\n')
                    except Exception as diagnostic_error:
                        error.add_note(f'Could not capture live window action diagnostics: {diagnostic_error}')
                raise
            return dict(window=window_id, expected_focus=expected, application=application,
                        opening=opening, dock_visited=visited, menu_visited=selected,
                        operation=operation, pointer=pointer, pointer_target=pointer_attempt,
                        method='Dock keyboard Super+F6 and native window menu',
                        window_action=diagnostic.get('window_actions',{}).get('last'))
        previous = focused['window']
        send_input('key', 'Down')
        wait(lambda: any(item['focused'] and item['window']!=previous for item in menu()['items']),
             'actual keyboard advances window selection')
    raise AssertionError('Exact original window was not reachable in its menu')


def activate_top_window_menu(desk, identity, operation, label, *, before_release=None, expected='submitted'):
    """Invoke a window state action in the real menu bar with the keyboard."""
    def ui():
        return json.loads((desk.run / 'shell-state.json').read_text())

    def panel():
        return ui()['top_panel']

    def menu():
        return panel()['menu']

    desk.send('keydown', 'Super_L', 'key', 'F2', 'keyup', 'Super_L')
    wait(lambda: panel()['desktop_focused'], 'real top panel keyboard entry')
    desk.send('key', 'Right')
    wait(lambda: panel()['window_focused'], 'Window menu header keyboard focus')
    desk.send('key', 'space')
    opened = wait(lambda: (m := menu())['visible'] and m['native_focused']
                  and m['page'] == 'window' and m['focused_action'] and m,
                  'the actual Window menu opens')
    assert opened['window'] == str(identity), opened
    for _ in opened['actions']:
        current = menu()
        assert current['opening'] == opened['opening']
        if current['focused_action'] == label:
            if before_release is None:
                desk.send('key', 'space')
            else:
                desk.send('keydown', 'space')
                before_release()
                desk.send('keyup', 'space')
            break
        desk.send('key', 'Tab')
        wait(lambda: menu()['focused_action'] != current['focused_action'], 'Window menu advances')
    else:
        raise AssertionError(f'{label} is unreachable from the keyboard')

    def consumed():
        reply = ui()['window_actions'].get('last') or {}
        return (reply if (not menu()['visible'] or expected == 'failed') and reply.get('event') == 'reply'
                and reply.get('operation') == operation
                and reply.get('opening') == opened['opening'].split(':')[-1] else None)

    reply = wait(consumed, 'the original Window action is consumed')
    assert reply['window'] == str(identity) and reply['consumed'] and not reply['replayed'], reply
    assert reply['status'] == 'accepted' and reply['action_state'] == expected, reply
    return reply
