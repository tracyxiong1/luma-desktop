"""Discover and validate desktop commands against the observed Luma scene."""
from dataclasses import dataclass
import secrets
import time

from collaboration_wait import Unavailable


WINDOWS = {
    'window.activate': ('window',), 'window.close': ('window',),
    'window.minimize': ('window',), 'window.maximize': ('window',), 'window.unmaximize': ('window',),
    'window.move': ('window', 'workspace'), 'window.position': ('window', 'x', 'y'),
    'workspace.activate': ('workspace',), 'workspace.create': (),
}
QUERIES = ('capabilities', 'windows.list', 'apps.list', 'files.selection', 'notes.status')


class Scene:
    """Background windows matter to window intents, but not to typing in a focused editor."""
    def __init__(self):
        self.binding = self.ref = None
        self.guard = None

    def bind(self, snapshot, metrics, model):
        self.guard = dict(revision=snapshot['revision'], lock=metrics['session_lock_generation'],
                          configuration=snapshot['state']['outputs'][0]['configuration_id'],
                          active=(model['window'] or {}).get('id'))
        binding = (model['target'], self.guard['lock'], model['windows'], model['workspaces'])
        if self.binding != binding:
            self.binding = binding
            self.ref = secrets.token_urlsafe(18)
        return self.ref

    def perform(self, viewer, request, model):
        action = request['action']
        timeout = request.get('timeout_ms', 5000)
        if type(timeout) is not int or not 0 <= timeout <= 15000:
            raise Unavailable('invalid_timeout')
        if not model.get('scene') or model['scene'] != request.get('scene'):
            raise Unavailable('inspect_again')
        if set(request) - {'action', 'scene', 'timeout_ms'} != set(WINDOWS[action]):
            raise Unavailable('invalid_request')
        window = find_window(model, request) if 'window' in request else None
        if action not in window_actions(model, window):
            raise Unavailable('action_unavailable')
        operation = dict(action=action, **{key: request[key] for key in WINDOWS[action]})
        if 'workspace' in operation:
            space = operation['workspace']
            if not any(s['id'] == space for s in model['workspaces']):
                raise Unavailable('unknown_workspace')
            operation['workspace'] = int(space)
        if 'x' in operation and not all(type(operation[k]) is int and 0 <= operation[k] < bound
                                        for k, bound in zip(('x', 'y'), model['size'])):
            raise Unavailable('invalid_point')
        intent = dict(self.guard, operation=operation)
        self.binding = None
        viewer.targets.invalidate()
        try:
            response = viewer.post('/agent', dict(lease=viewer.lease, intent=intent))
            if response.get('error'):
                return response
            if response.get('sent') is not True:
                raise Unavailable('check_result')
            deadline = time.monotonic() + timeout / 1000
            previous = None
            while True:
                after = viewer.observe()
                outcome = window_result(action, request, model, after)
                # Focus and the adapter's new layout can arrive in separate frames.
                # Wait for the same scene twice without ever resending the intent.
                # A newly shown decision sheet also changes focus and controls.
                observation = (outcome, after.get('scene'))
                if timeout and outcome in ('observed', 'needs_decision') and previous != observation:
                    previous = observation
                    outcome = None
                elif not outcome:
                    previous = None
                if outcome or time.monotonic() >= deadline:
                    return dict(after, input=True, state='connected', outcome=outcome or 'timeout', sent=True)
                time.sleep(.055)
        except Unavailable as error:
            return dict(error=str(error), input=False, sent=True, outcome='unknown')


def window_result(action, request, before, after):
    if action == 'workspace.create':
        if any(s['id'] == after['workspace'] and s['id'] not in {p['id'] for p in before['workspaces']}
               for s in after['workspaces']):
            return 'observed'
    elif action == 'workspace.activate':
        if after['workspace'] == request['workspace']:
            return 'observed'
    else:
        window = next((w for w in after['windows'] if w['id'] == request['window']), None)
        if not window:
            return 'observed' if action == 'window.close' else 'target_lost'
        if window.get('blocked_by') or after['mode'] == 'modal':
            return 'needs_decision'
        if action == 'window.activate' and window.get('active') and window.get('visible'):
            return 'observed'
        if action == 'window.move' and window.get('workspace') == request['workspace']:
            return 'observed'
        if action == 'window.position' and all(window[k] == request[k] for k in ('x', 'y')):
            return 'observed'
        if action == 'window.minimize' and window.get('minimized'):
            return 'observed'
        if action in ('window.maximize', 'window.unmaximize') and window.get('maximized') == (action == 'window.maximize'):
            return 'observed'
    return None


def find_window(model, request):
    value = request.get('window')
    if type(value) is not int:
        raise Unavailable('invalid_window')
    for row in model['windows']:
        if row['id'] == value:
            return row
    raise Unavailable('unknown_window')


def window_actions(model, window):
    if model['mode'] != 'normal' or not model.get('scene') or model.get('input_reserved'):
        return []
    if not window:
        return ['workspace.activate', 'workspace.create']
    if window.get('blocked_by') or window.get('modal_hint') or window.get('restoring'):
        return []
    actions = ['window.activate']
    if window.get('can_close'):
        actions.append('window.close')
    if len(model['workspaces']) > 1:
        actions.append('window.move')
    if not window.get('minimized') and not window.get('fullscreen') and not window.get('layout_pending'):
        actions.extend('window.' + name for name in ('minimize', 'maximize', 'unmaximize') if window.get('can_' + name))
        if not window.get('maximized') and not window.get('tile') and window.get('visible') and not window.get('parent'):
            actions.append('window.position')
    return actions


@dataclass(frozen=True)
class Command:
    key: str = ''
    control: str = ''
    focus: str = ''
    wait: dict | None = None

    def fields(self):
        if self.control == 'dock:':
            return ['target', 'desktop_id']
        return ['target'] if self.key or self.control else ['target', 'text']

    def translate(self, request, model):
        if set(request) - {'action', 'timeout_ms', 'wait'} != set(self.fields()):
            raise Unavailable('invalid_request')
        if request.get('target') != model['target']:
            raise Unavailable('inspect_again')
        result = dict(target=model['target'])
        if self.key:
            result.update(action='key', key=self.key)
        elif self.control:
            control = self.control
            if control == 'dock:':
                desktop = request['desktop_id']
                if not isinstance(desktop, str) or control + desktop not in model['controls']:
                    raise Unavailable('unknown_application')
                control += desktop
                result['wait'] = dict(desktop_id=desktop)
            result.update(action='click', control=control)
        else:
            result.update(action='type', focus=self.focus, text=request['text'])
        if self.wait:
            result.update(wait=self.wait)
        for field in ('wait', 'timeout_ms'):
            if field in request:
                result[field] = request[field]
        return result


def document_actions(model):
    app = model['app']
    if app.get('modal') or app.get('busy'):
        return []
    if app.get('kind') == 'notes' and app.get('focus') == 'editor':
        return ['notes.read']
    if app.get('kind') == 'files' and app.get('focus') == 'listing':
        return ['files.list']
    return []


def commands(model):
    if model.get('input_reserved'):
        return {}
    app = model['app']
    controls = model['controls']
    focus = app.get('focus')
    modal = app.get('modal')
    result = {}
    text = model.get('text_input', True)
    if 'launcher' in controls:
        result['launcher.open'] = Command(control='launcher', wait=dict(app='launcher', focus='search' if text else 'popup'))
    if any(k.startswith('dock:') for k in controls):
        result['app.launch'] = Command(control='dock:')
    if app.get('kind') == 'launcher':
        result.update({'launcher.confirm': Command('Enter'),
                       'launcher.dismiss': Command('Escape', wait=dict(mode='normal'))})
        if focus == 'search':
            result['launcher.search'] = Command(focus='search')
    if app.get('kind') == 'notes' and not modal:
        if focus == 'editor':
            result['notes.type'] = Command(focus='editor')
        if focus == 'find':
            result['notes.query'] = Command(focus='find')
            result['notes.dismiss'] = Command('Escape', wait=dict(focus='editor'))
        if focus != 'find' and 'notes:findNote' in controls:
            result['notes.find'] = Command(control='notes:findNote', wait=dict(focus='find'))
        if 'notes:noteEditor' in controls:
            result['notes.edit'] = Command(control='notes:noteEditor', wait=dict(focus='editor'))
        if 'notes:saveNote' in controls and app.get('dirty'):
            result['notes.save'] = Command('Control+s')
        if 'notes:newNoteWindow' in controls:
            result['notes.new'] = Command(control='notes:newNoteWindow')
        if 'notes:saveAsNote' in controls:
            result['notes.save_as'] = Command(control='notes:saveAsNote', wait=dict(modal='save'))
        if 'notes:openNote' in controls and not app.get('dirty'):
            result['notes.open'] = Command(control='notes:openNote', wait=dict(modal='open'))
    if app.get('kind') == 'notes' and modal == 'discard':
        if 'notes:cancelDiscard' in controls:
            result['notes.cancel'] = Command(control='notes:cancelDiscard', wait=dict(modal=None))
        if 'notes:saveBeforeClose' in controls:
            result['notes.save_before_close'] = Command(control='notes:saveBeforeClose')
    if app.get('kind') == 'files' and not app.get('busy'):
        if not modal and focus == 'listing' and not app.get('preview'):
            result['files.mkdir'] = Command('Control+Shift+n', wait=dict(modal='mkdir', focus='destination'))
            result['files.paste'] = Command('Control+v')
            result['files.location'] = Command('Control+l', wait=dict(focus='address'))
            result['files.first'] = Command('Home')
            result['files.next'] = Command('ArrowDown')
            result['files.previous'] = Command('ArrowUp')
            result['files.parent'] = Command('Alt+ArrowUp')
            if app.get('can_open'):
                result['files.open'] = Command('Control+o')
            if app.get('selection_count'):
                result.update({'files.copy': Command('Control+c'), 'files.cut': Command('Control+x'),
                               'files.preview': Command('Space', wait=dict(modal='preview'))})
                if app['selection_count'] == 1:
                    result['files.rename'] = Command('F2', wait=dict(modal='rename', focus='destination'))
        if not modal and focus == 'address':
            if app.get('can_replace'):
                result['files.address'] = Command(focus='address')
            result['files.visit'] = Command('Enter', wait=dict(focus='listing', busy=False))
        if modal == 'preview':
            result['files.dismiss'] = Command('Escape', wait=dict(modal=None))
        if modal in ('mkdir', 'rename') and focus == 'destination':
            if app.get('can_replace'):
                result['files.name'] = Command(focus='destination')
            result['files.cancel'] = Command('Escape', wait=dict(modal=None))
            if not app.get('name_error'):
                result['files.confirm'] = Command('Enter')
    return {k: v for k, v in result.items() if text or v.key or v.control}


def viewer_commands(view):
    result = {'status': [], 'disconnect': [], 'capabilities': []}
    for action in view.get('actions', []):
        if action == 'annotate':
            if (view.get('frame') or view.get('input')) and not view.get('locked'):
                result[action] = ['target', 'tool']
        elif action != 'connect' or not view.get('locked'):
            result[action] = ['number'] if action in ('allow', 'decline') else []
    if view.get('frame') and not view.get('locked'):
        result['capture'] = []
    return result


def describe(request, model):
    action = request['action']
    if set(request) - ({'action', 'window'} if action == 'capabilities' else {'action'}):
        raise Unavailable('invalid_request')
    window = find_window(model, request) if 'window' in request else None
    foreground = not window or window['id'] == (model['window'] or {}).get('id')
    dock = [k[5:] for k in model['controls'] if k.startswith('dock:') and not model.get('input_reserved')]
    context = dict(input=True, state='connected', target=model['target'], scene=model.get('scene'))
    if action == 'windows.list':
        return dict(context, windows=model['windows'], workspace=model['workspace'], workspaces=model['workspaces'])
    if action == 'apps.list':
        return dict(context, applications=model['applications'], launchable=dock)
    if action in ('notes.status', 'files.selection'):
        if model['app'].get('kind') != action.split('.')[0]:
            raise Unavailable('action_unavailable')
        return dict(context, app=model['app'], window=model['window']['id'])
    available = {k: [] for k in ('inspect', 'capture', 'windows.list', 'apps.list', 'capabilities')}
    available['wait'] = ['until']
    alternatives = {}
    windows = [window] if window else [None, *model['windows']]
    for row in windows:
        for name in window_actions(model, row):
            available[name] = ['scene', *WINDOWS[name]]
    if foreground:
        if not model.get('input_reserved'):
            available.update(key=['target', 'key'], click=['target'], scroll=['target', 'delta'])
            alternatives = {name: [['control'], ['x', 'y']] for name in ('click', 'scroll')}
            if (model.get('text_input') and model['mode'] not in ('overview', 'switcher')
                    and model['app'].get('focus') != 'replace'
                    and (model['mode'] != 'popup' or model['app'].get('focus') == 'search')):
                available['type'] = ['target', 'text']
        available.update({name: cmd.fields() for name, cmd in commands(model).items()})
        for kind, command in [('notes', 'notes.status'), ('files', 'files.selection')]:
            if model['app'].get('kind') == kind:
                available[command] = []
    return dict(context, version=1, mode=model['mode'], foreground=foreground,
                window=(window or model['window'] or {}).get('id'), capabilities=available,
                alternatives=alternatives, input_reserved=bool(model.get('input_reserved')),
                launchable=dock if foreground else [])
