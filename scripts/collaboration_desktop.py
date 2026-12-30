"""Project an authorized compositor snapshot into a small, read-only desktop model."""
import secrets

import collaboration_browser
import collaboration_files
import collaboration_notes


def fields(obj, *names):
    return {key: obj[key] for key in names if key in obj}


def window_row(window):
    if not window:
        return None
    row = fields(window, 'id', 'app_id', 'workspace', 'active', 'visible', 'minimized', 'fullscreen',
                 'maximized', 'parent', 'modal_hint', 'blocked_by', 'x', 'y', 'width', 'height')
    row['title'] = window.get('title', '')[:256]
    return row


def activation_window(overlay, source, windows):
    """Project the focus destination of confirming the selected entry."""
    if source is None:
        return None
    source = int(source)
    if overlay.get('keyboard_workspace') is not None:
        # Enter selects a workspace while the previous card remains highlighted.
        overlay['source_window'] = source
        return None
    # The compositor resolves nested and group modals to the final blocker.
    blocker = next((w.get('blocked_by') for w in windows if w['id'] == source), None)
    if blocker is not None:
        overlay['source_window'] = source
        return blocker
    return source


def application(directory, active):
    if not active:
        return {}, {}
    app_id = active.get('app_id', '')
    if app_id == 'org.luma.Probe':
        return collaboration_notes.context(directory, active)
    if app_id == 'org.luma.Files':
        return collaboration_files.context(directory, active), {}
    if app_id in ('chromium', 'chromium-browser', 'google-chrome', 'org.chromium.Chromium'):
        return collaboration_browser.context(directory, active), {}
    return {}, {}


def desktop(directory, state, metrics):
    """Only advertise application controls while they own the input plane."""
    visible = [w for w in state['windows'] if w['visible'] and w['mapped']]
    active = next((w for w in visible if w['active']), None)
    overview = state.get('overview')
    switcher = state.get('switcher', {})
    spaces = state['workspaces']
    # Hovering the launcher after Escape maps a tooltip without a grab.
    # Older compositors cannot distinguish it from a menu, so stay conservative.
    popup = any(w.get('role') == 'popup' or w.get('popup_count', 0) > len(w.get('input_popups', []))
                for w in visible if not (w.get('role') == 'shell' and w.get('shell_panel') == 'dock'
                                         and metrics.get('shell_popup_grab') is False))
    if overview is not None:
        mode = 'overview'
    elif switcher.get('active'):
        mode = 'switcher'
    elif metrics.get('shell_popup_grab') or metrics.get('shell_popup_geometry') or popup:
        mode = 'popup'
    elif active and (active.get('modal_hint') or active.get('blocked_by')):
        mode = 'modal'
    elif spaces['desktop_shown']:
        mode = 'show_desktop'
    else:
        mode = 'normal'
    if mode in ('overview', 'switcher', 'popup') or (active and active.get('blocked_by')):
        visible, app, rects = [], {}, {}
        if mode == 'popup' and metrics.get('launcher_search'):
            # Only the compositor knows the current grab and text context.
            # Never expose the opening ID or search text to the client.
            app = dict(kind='launcher', focus='search')
        elif mode == 'popup' and metrics.get('launcher_popup'):
            app = dict(kind='launcher', focus='popup')
    else:
        app, rects = application(directory, active)
        if app.get('modal'):
            mode = 'modal'
    if mode == 'modal':
        visible = []  # No Dock controls behind a sheet. The adapter may offer sheet buttons.
    applications = [fields(a, 'id', 'desktop_id', 'name', 'window_ids', 'active', 'minimized')
                    for a in state['applications']]
    windows = [dict(window_row(w), **fields(w, 'can_close', 'can_minimize', 'can_maximize', 'can_unmaximize',
                                             'layout_pending', 'tile', 'restoring')) for w in state['windows']
               if w['role'] == 'application' and (w['mapped'] or w['minimized'])]
    output = state['outputs'][0]
    model = dict(size=[output['width'], output['height']], mode=mode, window=window_row(active),
                 windows=windows, applications=applications, workspace=spaces['active'],
                 workspaces=[fields(w, 'id', 'name', 'active') for w in spaces['entries']], app=app)
    if overview:
        model['overview'] = fields(overview, 'scope', 'windows', 'keyboard_workspace')
        selected = (overview.get('selection') or {}).get('window')
        model['overview']['selected'] = activation_window(model['overview'], selected, windows)
    if mode == 'switcher':
        # An application entry can keep its ID while falling back to another window.
        model['switcher'] = fields(switcher, 'mode', 'selected', 'generation', 'selection_revision')
        selected = next((entry['window'] for entry in switcher.get('entries', [])
                         if entry['id'] == switcher['selected']), None)
        model['switcher']['window'] = activation_window(model['switcher'], selected, windows)
    return model, visible, active, rects


class Targets:
    """Issue opaque per-client references. Never encode a lease or user data in one."""
    def __init__(self):
        self.invalidate()

    def invalidate(self):
        self._binding = self._target = None

    def bind(self, generation, state, metrics, model):
        app = model['app']
        # Ignore changing text, result messages, caret position and background
        # applications. A changed input context, including an overlay, expires the reference.
        binding = (generation, metrics.get('session_lock_generation'), state['outputs'][0]['configuration_id'], model['size'],
                   model['workspace'], state['workspaces'].get('overview_revision'),
                   model['mode'], model.get('overview'), model.get('switcher'), model['window'], model.get('input_reserved'),
                   metrics.get('launcher_search'), metrics.get('launcher_popup'),
                   metrics.get('ime_gate', {}).get('required_grab_generation'),
                   fields(app, 'kind', 'slot', 'document', 'focus', 'modal', 'path', 'selection',
                          'selection_count', 'selection_revision', 'selected_row', 'selected_name',
                          'conflict_item', 'name_error', 'preview', 'tab', 'field'), model['controls'])
        if self._binding != binding:
            self._binding = binding
            self._target = secrets.token_urlsafe(18)
        return self._target
