"""Activate an unambiguous application through actual native Dock input."""
import json

from validation import wait


def activate_window(control, run, window_id, send_input):
    """Use observed Dock geometry or keyboard navigation for the original target.

    This helper never submits an activation RPC. Multiple roots need a real
    window-menu selection and are deliberately outside this helper's scope.
    """
    def ready():
        state = control.state()['state']
        target = next((w for w in state['windows'] if w['id'] == window_id), None)
        shell = next((w for w in state['windows'] if w['role'] == 'shell' and w['mapped']), None)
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
        button = next((r['geometry'] for r in ui.get('dock_buttons', [])
                       if r['application'] == target['application']), None)
        area = ui.get('dock_area')
        if not button or not area or not button['visible'] or not button['enabled']:
            return None
        left = max(button['x'], area['x'])
        right = min(button['x'] + button['width'], area['x'] + area['width'])
        scale = state['outputs'][0]['scale']
        return dict(shell=shell, button=button, area=area, scale=scale, ui=ui,
                    left=left, right=right)

    view = wait(ready, 'current unambiguous Dock application button')
    if view['right'] - view['left'] <= 16:
        # Use the existing visible keyboard route for overflow, without poking
        # contentX or manufacturing a Shell receipt. Pointer dragging is a
        # separate interaction and is not claimed by this check.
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
                return dict(window=window_id, input='native XTEST', method='Super+F6/Right/Space',
                            visited=visited, clicks=0)
            previous = ui.get('dock_focus')
            visited.append(previous)
            send_input('key', 'Right')
            wait(lambda: ready()['ui'].get('dock_focus') != previous, 'actual Dock focus advances')
        raise AssertionError('Original target not reachable by Dock keyboard navigation')
    shell, button, scale = (view[k] for k in ('shell', 'button', 'scale'))
    x = round((shell['x'] + (view['left'] + view['right']) / 2) * scale)
    y = round((shell['y'] + button['y'] + button['height'] / 2) * scale)
    send_input('mousemove', x, y, 'click', 1)
    wait(lambda: any(w['id'] == window_id and w['active']
                     for w in control.state()['state']['windows']),
         'single real Dock click activates the original window')
    return dict(window=window_id, x=x, y=y, clicks=1, method='pointer', input='native XTEST')
