"""Inspect one authorized desktop. All input goes through the ordinary browser viewer."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import collaboration_commands as commands
import agent_resources as resources
import collaboration_files
import collaboration_notes
from collaboration_ink import TOOLS, coordinates
from collaboration_desktop import Targets, desktop
from collaboration_wait import Unavailable, conditions, outcome, request_result
from control_client import ControlClient
from session_owner import matches_owner


def private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Unavailable('not_private')
    return path.read_text()


def read_session(directory):
    mode = directory.stat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise Unavailable('not_private')
    session = json.loads(private_file(directory/'session.json'))
    state = session['session_status']
    if state in ('stopped', 'stopping', 'failed') or not matches_owner(Path('/proc')/str(session['session_pid']), session):
        raise Unavailable('ended')
    if state != 'running':
        raise Unavailable('recovering')
    remote = session.get('remote')
    if session.get('remote_status') in ('source_blocked', 'restart_limited', 'disabled'):
        raise Unavailable(session['remote_status'])
    if not remote or session.get('remote_status') != 'running':
        raise Unavailable('recovering')
    if remote.get('collaboration') is not True:
        raise Unavailable('unsupported_viewer')
    try:
        url = private_file(directory/'remote-url').strip()
    except FileNotFoundError:
        raise Unavailable('recovering') from None
    port = remote['port']
    if type(port) is not int or not re.fullmatch(
            rf'http://127\.0\.0\.1:{port}/(?:\?lite=1&hd=[01])?#token=[A-Za-z0-9_-]{{43}}', url):
        raise Unavailable('entry_unavailable')
    return session, url


def status(session, lease=None):
    with ControlClient(session['runtime']) as client:
        owner = client.request('remote_input_status')['remote_input']
        locked = client.request('metrics')['session_lock'] != 'unlocked'
    phase = owner['phase']
    return dict(state={'active': 'busy', 'fenced': 'idle', 'draining': 'draining'}.get(phase, 'blocked'),
                locked=locked, input=bool(lease and phase == 'active' and not locked
                                          and owner.get('browser_lease') == lease))


def read_model(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def controls(directory, windows, active, rects=None):
    """Project only known, visible controls to logical output coordinates."""
    points = {}

    def add(window, name, rect):
        if not rect or rect.get('visible') is False or rect.get('enabled') is False:
            return
        offset = window['geometry_offset']
        display = window.get('presentation', window)
        point = [display[axis] + (rect[axis] + rect[size]/2 - offset[axis]) * display.get('scale', 1)
                 for axis, size in (('x', 'width'), ('y', 'height'))]
        if all(math.isfinite(v) for v in point):
            points[name] = [round(v, 1) for v in point]

    dock = next((w for w in windows if w.get('shell_panel') == 'dock'), None)
    if dock:
        ui = read_model(directory/'shell-state.json').get('switcher_ui', {})
        add(dock, 'launcher', ui.get('buttons', {}).get('launcher'))
        for button in ui.get('dock_buttons', []):
            if button.get('desktop_id'):
                add(dock, 'dock:' + button['desktop_id'], button.get('geometry'))
    for name, rect in (rects or {}).items():
        add(active, name, rect)
    return points


ACTIONS = {'watch': 'request-watch', 'request': 'request-control', 'withdraw': 'withdraw-request',
           'connect': 'reconnect', 'return': 'return-control', 'disconnect': 'disconnect',
           'reclaim': 'reclaim-control', 'stop': 'stop-watching', 'allow': 'allow-request',
           'decline': 'decline-request', 'stop-sharing': 'stop-sharing'}
INPUT = ('click', 'scroll', 'type', 'key')
READY = ('available', 'busy', 'watching', 'connected', 'failed', 'unauthorized', 'blocked', 'disconnected')


class Viewer:
    def __init__(self, directory, browser):
        self.directory = directory
        self.browser = browser
        self.page = self.identity = self.entry = self.lease = None
        self.generation = 0
        self.targets = Targets()
        self.ink_revision = self.ink_capture = None
        self.scene = commands.Scene()
        self.viewer = self.assistance = None
        self.lock_generation = None
        self.worker = None
        self.may_have_delegates = False

    def close(self):
        self.ink_revision = self.ink_capture = None
        if self.page:
            if self.assistance:
                try:
                    self.post('/collaboration', dict(viewer=self.viewer, lease=self.lease,
                              action='cancel_help', event=self.assistance))
                except Unavailable:
                    pass
            if self.worker:
                try:
                    self.post('/agent', dict(worker=self.worker, browser=dict(action='worker.release')))
                except Unavailable:
                    pass
                self.worker = None
            page, self.page = self.page, None
            self.lease = None
            self.viewer = self.assistance = None
            self.may_have_delegates = False
            self.targets.invalidate()
            page.context.close()

    def socket(self, ws):
        url = urlsplit(ws.url)
        if url.path == '/websocket':
            self.lease = parse_qs(url.query).get('lease', [None])[0]
            self.viewer = parse_qs(url.query).get('viewer', [None])[0]
            self.ink_revision = self.ink_capture = None
            self.generation += 1

    def resolve(self):
        try:
            session, url = read_session(self.directory)
        except (OSError, ValueError, TypeError, KeyError):
            raise Unavailable('session_unavailable') from None
        identity = (session['session_pid'], session['session_start_ticks'])
        if self.identity and identity != self.identity:
            raise Unavailable('session_changed')
        self.identity = identity
        entry = (session['remote']['pid'], url)
        changed = self.entry is not None and self.entry != entry
        if changed:
            self.close()
        if not self.page:
            self.page = self.browser.new_page(viewport=dict(width=1280, height=844))
            self.page.set_default_timeout(6000)
            self.page.on('websocket', self.socket)
            # Passive admission, even on an idle desktop. The viewer discards
            # the credential fragment as soon as it starts authenticating.
            root, fragment = url.split('#')
            try:
                self.page.goto(root + ('&' if '?' in root else '?') + 'join=1#' + fragment)
                self.wait_for(*READY)
            except Exception:
                self.close()
                raise Unavailable('network') from None
            self.entry = entry
        return session, changed

    def wait_for(self, *states):
        self.page.wait_for_function('states => states.includes(document.body.dataset.state)',
                                    arg=list(states), timeout=18000)

    def post(self, path, body):
        # Keep the HttpOnly session cookie inside the authenticated viewer.
        try:
            result = self.page.evaluate("""async ([path, body]) => {
                const response = await fetch(path, {method: 'POST', cache: 'no-store',
                    headers: {'Content-Type':'application/json'}, body: JSON.stringify(body),
                    signal: AbortSignal.timeout(18000)});
                return response.json();
            }""", [path, body])
        except Exception:
            raise Unavailable('check_result') from None
        if not isinstance(result, dict):
            raise Unavailable('check_result')
        return result

    def view(self, session=None):
        view = self.page.evaluate("""actions => {
            const visible = id => {
                const el = document.getElementById(id);
                return el && !el.disabled && el.getClientRects().length > 0;
            };
            const state = document.body.dataset.state;
            const available = Object.keys(actions).filter(key => visible(actions[key]) &&
                (key !== 'connect' || state === 'available'));
            const result = {state, actions: available, input: false};
            if (visible('withdraw-request'))
                result.number = document.getElementById('join-actions').dataset.number;
            if (visible('allow-request')) {
                const {number, mode} = document.getElementById('owner-panel').dataset;
                result.request = {number, mode};
            }
            if (state === 'watching') {
                const img = document.getElementById('shared-frame');
                result.frame = visible('shared-frame') && img.complete && img.naturalWidth > 0;
            }
            if (!document.hidden && (result.frame || state === 'connected'))
                result.revision = document.querySelector('.ink-layer')?.dataset.revision;
            return result;
        }""", ACTIONS)
        revision = view.pop('revision', None)
        if revision != self.ink_revision:
            self.ink_revision, self.ink_capture = revision, None
        if session:
            owner = status(session, self.lease)
            view.update(locked=owner['locked'], input=view['state'] == 'connected' and owner['input'])
            if (revision and not self.worker and not self.assistance and not view['locked']
                    and (view.get('frame') or view['input'])):
                view['actions'].append('annotate')
                view['annotation_tools'] = TOOLS
            else:
                self.ink_capture = None
            if view['state'] in ('failed', 'lost', 'unauthorized'):
                view['error'] = 'entry_unavailable' if view['state'] == 'unauthorized' else 'network'
        return view

    def inspect(self, session, view):
        if view['state'] != 'connected' or not self.lease:
            raise Unavailable('no_control')
        with ControlClient(session['runtime']) as client:
            snapshot = client.state()
            state = snapshot['state']
            metrics = client.request('metrics')
            if metrics['session_lock'] != 'unlocked':
                raise Unavailable('locked')
            owner = client.request('remote_input_status')['remote_input']
            if owner.get('phase') != 'active' or owner.get('browser_lease') != self.lease:
                raise Unavailable('no_control')
        if len(state['outputs']) != 1:
            raise Unavailable('multiple_outputs')
        output = state['outputs'][0]
        if output['configuration_id'] != output['presented_configuration_id']:
            raise Unavailable('resizing')
        directory = Path(session.get('run_directory', self.directory))
        model, visible, active, rects = desktop(directory, state, metrics)
        self.active = active
        model['controls'] = controls(directory, visible, active, rects)
        if self.may_have_delegates and session.get('agent_browser'):
            # Keyboard shortcuts and coordinates cannot be scoped to a single
            # browser context. The coordinator can still revoke or ask for help.
            grants = self.post('/agent', dict(lease=self.lease, browser=dict(action='workers.list')))
            self.may_have_delegates = grants.get('input_reserved') is not False
            if self.may_have_delegates:
                model.update(input_reserved=True, controls={})
        # App projections can involve asynchronous IPC. Do not publish a
        # snapshot if the controller was revoked while collecting it.
        if not status(session, self.lease)['input']:
            raise Unavailable('no_control')
        model['target'] = self.targets.bind(self.generation, state, metrics, model)
        self.lock_generation = metrics.get('session_lock_generation')
        if session['remote'].get('window_intents') and 'session_lock_generation' in metrics:
            model['scene'] = self.scene.bind(snapshot, metrics, model)
        model['text_input'] = session.get('ime_status') == 'running'
        model['commands'] = list(commands.commands(model))
        self.dock = next((w['id'] for w in visible if w.get('shell_panel') == 'dock'), None)
        self.pointer = metrics.get('pointer_window')
        return model

    def observe(self):
        session, changed = self.resolve()
        if changed:
            raise Unavailable('entry_changed')
        return self.inspect(session, self.view())

    def wait_until(self, request, condition, before=None):
        timeout = request.get('timeout_ms', 5000)
        deadline = time.monotonic() + timeout / 1000
        previous = None
        while True:
            current = self.observe()
            result = outcome(condition, current, before)
            # A Notes save can report success while the dialog is still
            # returning focus to its parent. Files batch receipts, however,
            # must be collected immediately before the next job replaces them.
            app = current['app']
            settle = result in ('observed', 'needs_decision') or (
                result in ('success', 'failed') and app.get('kind') == 'notes')
            identity = (result, current['target'], (app.get('result') or {}).get('id') if result != 'observed' else None)
            if timeout and settle and previous != identity:
                previous = identity
                result = None
            elif not result:
                previous = None
            if result or time.monotonic() >= deadline:
                if before is not None and result in ('success', 'failed'):
                    receipt = request_result(app, before['app'])
                    if receipt is not app.get('result'):
                        # Only change this reply. A fresh inspect reports the latest submission.
                        current = dict(current, app=dict(app, result=receipt))
                return dict(current, outcome=result or 'timeout', sent=before is not None,
                            input=True, state='connected')
            time.sleep(min(.075, max(0, deadline - time.monotonic())))

    def capture(self, session, view):
        generation = self.generation
        revision = self.ink_revision
        if view['state'] == 'watching' and view.get('frame'):
            # Match the annotation surface, excluding the preview's letterboxing.
            element = self.page.locator('#shared-view .ink-layer' if revision else '#shared-frame')
        elif view['state'] == 'connected':
            self.inspect(session, view)
            element = self.page.locator('#desktop canvas')
        else:
            raise Unavailable('no_frame')
        image = element.screenshot(timeout=2200, scale='css')
        current = self.view(session)
        if (self.generation != generation or self.ink_revision != revision
                or current['state'] != view['state'] or current['locked']
                or not element.is_visible() or not current.get('input' if view['state'] == 'connected' else 'frame')):
            raise Unavailable('no_frame')
        fd, path = tempfile.mkstemp(prefix='collaboration-', suffix='.png', dir=self.directory)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(image)
        result = dict(view, path=path, size=list(struct.unpack_from('>II', image, 16)))
        if 'annotate' in view['actions']:
            result['target'] = 'ink-' + secrets.token_urlsafe(18)
            self.ink_capture = result['target'], result['size']
        return result

    def annotate(self, request, session, view):
        if 'annotate' not in view['actions']:
            raise Unavailable('no_frame')
        target = request.get('target')
        revision = self.ink_revision
        controls = None
        if self.ink_capture and target == self.ink_capture[0]:
            size = self.ink_capture[1]
        elif view['input'] and isinstance(target, str) and not target.startswith('ink-'):
            # Only a controller can use logical coordinates or named controls.
            model = self.inspect(session, view)
            if target != model['target']:
                raise Unavailable('inspect_again')
            size, controls = model['size'], model['controls']
        else:
            raise Unavailable('capture_again')
        points = coordinates(request, size, controls)
        error = self.page.evaluate("async command => (await import('/viewer.js')).annotate(command)",
                                   dict(revision=revision, tool=request['tool'], points=points))
        if error:
            raise Unavailable(error)
        return dict(view, annotated=True, tool=request['tool'])

    def insert(self, text, target):
        if not isinstance(text, str) or not text or len(text.encode()) > 2048:
            raise Unavailable('invalid_text')
        page = self.page
        button = page.locator('#local-text-open')
        if not button.is_visible() and page.locator('#more-tools #local-text-open').count():
            page.locator('#more-options').click()
        if not button.is_visible() or not button.is_enabled():
            raise Unavailable('text_unavailable')
        button.click()
        try:
            try:
                page.locator('#local-text').fill(text, timeout=4000)
            except Exception:
                raise Unavailable('text_unavailable') from None
            if self.observe()['target'] != target:
                raise Unavailable('inspect_again')
            page.locator('#local-text-submit').click(timeout=1500)
            page.locator('#local-text-panel').wait_for(state='hidden', timeout=6000)
            if not page.locator('#local-text-result').text_content():
                raise Unavailable('check_result')
        finally:
            if page.locator('#local-text-panel').is_visible():
                page.keyboard.press('Escape')
                if page.locator('#discard-text-confirm').is_visible():
                    page.locator('#discard-text-confirm').click()

    def send(self, request, inspected):
        if request.get('target') != inspected['target']:
            raise Unavailable('inspect_again')
        action = request['action']
        app = inspected['app']
        for key in ('focus', 'field', 'tab'):
            if key in request and (type(request[key]) not in (str, int) or request[key] != app.get(key)):
                raise Unavailable('focus_changed')
        # A disabled submit button cannot produce a receipt. Leave other
        # controls (in particular the dialog's Cancel button) usable.
        if (action == 'key' and request.get('key') == 'Enter' and app.get('kind') == 'files'
                and app.get('modal') in ('mkdir', 'rename') and app.get('focus') == 'destination'
                and app.get('name_error') in ('invalid_name', 'unchanged')):
            raise Unavailable(app['name_error'])
        if action == 'type':
            # A resumed task must not silently append its document to a search field.
            if inspected['mode'] in ('overview', 'switcher'):
                raise Unavailable('focus_changed')
            if app.get('kind') == 'launcher' and app.get('focus') != 'search':
                raise Unavailable('text_unavailable')
            if app.get('kind') == 'notes' and app.get('focus') == 'replace':
                raise Unavailable('text_unavailable')
            window = inspected['window'] or {}
            if inspected['mode'] == 'popup' and window.get('app_id') == 'org.luma.Shell' and not app:
                raise Unavailable('text_unavailable')
            if not app and any(a.get('desktop_id') in ('org.luma.Notes.desktop', 'org.luma.Files.desktop')
                               and window.get('id') in a['window_ids'] for a in inspected['applications']):
                raise Unavailable('not_ready')
            if app.get('kind') == 'notes' and app['modal'] not in ('save', 'open') and (
                    app['focus'] == 'other' or app['focus'] != request.get('focus', 'editor')):
                raise Unavailable('focus_changed')
        page = self.page
        canvas = page.locator('#desktop canvas')
        if page.locator('dialog[open]').count() or not canvas.is_visible():
            raise Unavailable('not_ready')
        if action == 'type':
            self.insert(request.get('text'), inspected['target'])
        elif action == 'key':
            key = request.get('key')
            if not isinstance(key, str) or not 1 <= len(key) <= 64:
                raise Unavailable('invalid_key')
            canvas.press(key)
        else:
            if action == 'scroll':
                delta = request.get('delta')
                if type(delta) is not int or not -4000 <= delta <= 4000:
                    raise Unavailable('invalid_delta')
            if 'control' in request:
                name = request['control']
                if not isinstance(name, str):
                    raise Unavailable('unknown_control')
                point = inspected['controls'].get(name)
                if not point:
                    raise Unavailable('unknown_control')
                x, y = point
            else:
                x, y = request.get('x'), request.get('y')
            width, height = inspected['size']
            if (type(x) not in (float, int) or type(y) not in (float, int)
                    or not 0 <= x < width or not 0 <= y < height):
                raise Unavailable('invalid_point')
            box = canvas.bounding_box()
            px, py = box['x'] + x * box['width']/width, box['y'] + y * box['height']/height
            if not canvas.evaluate('(el, p) => document.elementFromPoint(...p) === el', [px, py]):
                raise Unavailable('obscured')
            if 'control' in request:
                # Moving can itself reveal a Dock or dismiss a popup. Check the
                # compositor hit after the move, before sending a button press.
                owner = inspected['window']['id'] if name.startswith('notes:') else self.dock
                page.mouse.move(px, py)
                deadline = time.monotonic() + .45
                while True:
                    latest = self.observe()
                    if latest['target'] != inspected['target'] or latest['controls'].get(name) != point:
                        raise Unavailable('inspect_again')
                    if owner is not None and self.pointer == owner:
                        break
                    if time.monotonic() >= deadline:
                        raise Unavailable('obscured')
                    time.sleep(.025)
            if action == 'click':
                page.mouse.click(px, py)
            else:
                page.mouse.move(px, py)
                page.mouse.wheel(0, delta)

    def pause(self, request, session, view):
        if (not self.viewer or not session['remote'].get('assistance') or
                set(request) != {'action', 'target', 'task', 'reason'}):
            raise Unavailable('invalid_assistance')
        observed = self.inspect(session, view)
        if request['target'] != observed['target']:
            raise Unavailable('inspect_again')
        result = self.post('/collaboration', dict(viewer=self.viewer, lease=self.lease, action='help',
                           reason=request['reason'], task=request['task'], lock=self.lock_generation,
                           window=(observed['window'] or {}).get('id')))
        if result.get('error') or result.get('stage') != 'requested' or not result.get('event'):
            raise Unavailable(result.get('error', 'assistance_unavailable'))
        self.assistance = result['event']
        self.targets.invalidate()
        return dict(state='needs_human', input=False, **{k: result[k] for k in ('event', 'reason', 'task', 'window')})

    def read_document(self, request, session, inspected):
        action = request['action']
        if set(request) != {'action', 'target'} or request['target'] != inspected['target']:
            raise Unavailable('inspect_again')
        if not session.get('agent_documents') or action not in commands.document_actions(inspected):
            raise Unavailable('action_unavailable')
        directory = Path(session.get('run_directory', self.directory))
        if action == 'notes.read':
            app, _ = collaboration_notes.context(directory, self.active, read=True)
            data = app.pop('content', None)
        else:
            app = collaboration_files.context(directory, self.active, listing=True)
            data = app.pop('listing', None)
        if not data or app != inspected['app']:
            raise Unavailable('not_ready')
        after = self.observe()
        if inspected['target'] != after['target'] or app != after['app']:
            raise Unavailable('inspect_again')
        return dict(input=True, target=after['target'], app=app, untrusted=True, **data)

    def replace_entry(self, session, request, before):
        text = request.get('text')
        if (not isinstance(text, str) or not text or len(text.encode()) > 2048
                or any(ord(c) < 32 for c in text)):
            raise Unavailable('invalid_text')
        if request['focus'] == 'destination' and ('/' in text or text in ('.', '..')):
            raise Unavailable('invalid_name')
        digest = hashlib.sha256(text.encode()).hexdigest()
        directory = Path(session.get('run_directory', self.directory))
        timeout = request.get('timeout_ms', 5000) / 1000

        def verify(selection):
            deadline = time.monotonic() + timeout
            while True:
                current = self.observe()
                app = current['app']
                if (current['window'] != before['window'] or app.get('kind') != 'files'
                        or any(app.get(k) != before['app'].get(k) for k in
                               ('slot', 'tab', 'path', 'focus', 'modal', 'selection_revision'))
                        or selection and current['target'] != before['target']):
                    raise Unavailable('inspect_again')
                live = collaboration_files.context(directory, self.active, entry=True)
                field = live.pop('entry', {})
                if live == app and (field.get('selected') if selection else field.get('digest') == digest):
                    return current
                if time.monotonic() >= deadline:
                    raise Unavailable('check_result')
                time.sleep(.04)

        self.send(dict(action='key', key='Control+a', focus=request['focus'], target=before['target']), before)
        verify(True)
        self.send(request, before)
        try:
            current = verify(False)
            return dict(current, input=True, state='connected', outcome='observed', sent=True)
        except Unavailable as error:
            return dict(input=False, error=str(error), sent=True, outcome='unknown')

    def browser_action(self, request, session, view):
        action = request['action']
        if not session.get('agent_browser'):
            raise Unavailable('browser_disabled')
        starting = action == 'worker.request'
        if starting and (self.worker or view['state'] != 'busy' or view.get('number') or view.get('locked')):
            raise Unavailable('passive_viewer_required')
        worker = secrets.token_hex(32) if starting else self.worker
        resources.validate(request, worker)
        if not worker and not view['input']:
            raise Unavailable('no_control')
        body = dict(worker=worker) if worker else dict(lease=self.lease)
        if action == 'worker.allow':
            self.may_have_delegates = True
            self.targets.invalidate()
        result = self.post('/agent', dict(body, browser=request))
        if not result.get('error'):
            if starting:
                self.worker = worker
            elif action == 'worker.release':
                self.worker = None
        return dict(result, input=bool(not worker and view['input']))

    def paused(self, request, session, view):
        event, action = self.assistance, request['action']
        pending = dict(state='needs_human', input=False, event=event, actions=['resume', 'cancel_help', 'disconnect'])
        if action == 'capabilities':
            return dict(pending, version=1, capabilities={'resume': ['event'], 'cancel_help': ['event'],
                                                          'disconnect': [], 'status': [], 'capabilities': []})
        if action == 'status':
            return pending
        if action not in ('resume', 'cancel_help'):
            raise Unavailable('human_in_control')
        if request.get('event') != event or set(request) != {'action', 'event'}:
            raise Unavailable('assistance_changed')
        result = self.post('/collaboration', dict(viewer=self.viewer, lease=self.lease, action=action, event=event))
        if action == 'cancel_help' or view['locked'] or result.get('locked') or result.get('error'):
            if result.get('cancelled'):
                self.assistance = None
            self.close()
            if result.get('cancelled'):
                return dict(state='disconnected', input=False, cancelled=True)
            raise Unavailable('assistance_ended')
        if result.get('waiting') == event or result.get('role') in ('yielding', 'paused'):
            return pending
        if result.get('resume') != event or not result.get('reserved') or not result.get('delegated'):
            self.close()
            raise Unavailable('assistance_ended')
        if result.get('role') != 'available' or 'connect' not in view['actions']:
            return pending
        # The server checks this offer again during the upgrade. A stale
        # reservation must never become a normal connection to an idle seat.
        previous = self.generation
        self.page.locator('#reconnect').evaluate('(button, event) => button.dataset.resume = event', event)
        self.page.locator('#reconnect').click()
        self.wait_for('connected', 'busy', 'failed', 'blocked', 'unauthorized')
        if self.generation == previous or not self.view(session)['input']:
            self.close()
            raise Unavailable('assistance_ended')
        lock = self.lock_generation
        current = self.observe()
        if self.lock_generation != lock:
            self.close()
            raise Unavailable('assistance_ended')
        self.assistance = None
        return dict(current, state='connected', input=True, resumed=True, event=event)

    def passive_capabilities(self, request, session, view):
        if set(request) != {'action'}:
            raise Unavailable('invalid_request')
        if not self.worker:
            available = commands.viewer_commands(view)
            if (session.get('agent_browser') and view['state'] == 'busy'
                    and not view.get('locked') and not view.get('number')):
                available['worker.request'] = ['label']
            return dict(view, version=1, capabilities=available)

        available = {'worker.status': [], 'worker.release': [], 'status': [], 'disconnect': [], 'capabilities': []}
        grant = self.browser_action(dict(action='worker.status'), session, view)
        if grant.get('tab') and not grant.get('paused'):
            allowed = resources.READS | (resources.WRITES if grant.get('access') == 'write' else set())
            available.update({k: v for k, v in resources.TABS.items() if k in allowed})
            available['worker.pause'] = ['reason']
        return dict(state='worker', input=False, version=1, actions=['disconnect'], capabilities=available)

    def describe(self, request, session, view, inspected):
        description = commands.describe(request, inspected)
        if request['action'] != 'capabilities':
            return description
        available = description['capabilities']
        if 'window' not in request:
            available.update(commands.viewer_commands(view))
            if 'annotate' in available:
                description['annotation_tools'] = TOOLS
            if session.get('agent_browser'):
                available.update(resources.TABS, **resources.OWNER)
        if description['foreground']:
            if session['remote'].get('assistance') and not view.get('request') and 'stop-sharing' not in view['actions']:
                available['needs_human'] = ['target', 'task', 'reason']
            if session.get('agent_documents'):
                available.update({k: ['target'] for k in commands.document_actions(inspected)})
        return description

    def desktop_action(self, request, session, view):
        action = request['action']
        inspected = self.inspect(session, view)
        if action == 'inspect':
            return dict(view, **inspected, input=True)
        if action in ('notes.read', 'files.list'):
            return self.read_document(request, session, inspected)
        if action in commands.QUERIES:
            return self.describe(request, session, view, inspected)
        if inspected.get('input_reserved'):
            raise Unavailable('resource_busy')
        if action in commands.WINDOWS:
            return self.scene.perform(self, request, inspected)
        if action not in INPUT:
            if request.get('target') != inspected['target']:
                raise Unavailable('inspect_again')
            command = commands.commands(inspected).get(action)
            if not command:
                raise Unavailable('action_unavailable')
            desktop_id = request.get('desktop_id')
            request = command.translate(request, inspected)
        condition = conditions(request, inspected)
        if action == 'app.launch' and any(a.get('desktop_id') == desktop_id and
                (inspected['window'] or {}).get('id') in a['window_ids'] for a in inspected['applications']):
            # Clicking an already active Dock icon may minimize its window.
            return self.wait_until(request, condition)
        if action in ('files.name', 'files.address'):
            if condition:
                raise Unavailable('invalid_condition')
            return self.replace_entry(session, request, inspected)
        self.send(request, inspected)
        # An opaque app can change fields/tabs without changing its window.
        if inspected['app'].get('kind') not in ('notes', 'files'):
            self.targets.invalidate()
        if condition:
            try:
                return self.wait_until(request, condition, inspected)
            except Unavailable as error:
                return dict(error=str(error), input=False, sent=True, outcome='unknown')
        return dict(self.view(session), sent=True, outcome='sent')

    def viewer_action(self, request, session, view):
        action = request['action']
        if action not in ACTIONS or action not in view['actions']:
            raise Unavailable('action_unavailable')
        if action == 'connect' and view['locked']:
            raise Unavailable('locked')
        selector = '#' + ACTIONS[action]
        if action in ('allow', 'decline'):
            number = view.get('request', {}).get('number')
            if not number or number != request.get('number'):
                raise Unavailable('request_changed')
            selector = f'#owner-panel[data-number="{number}"] ' + selector
        self.page.locator(selector).click()
        if action == 'connect':
            self.wait_for('connected', 'busy', 'failed', 'blocked', 'unauthorized')
        elif action in ('watch', 'request'):
            self.page.locator('#withdraw-request').wait_for(state='visible')
        else:
            self.page.locator(selector).wait_for(state='hidden')
        return self.view(session)

    def execute(self, request):
        action = request.get('action')
        if action == 'disconnect':
            self.close()
            return dict(state='disconnected', input=False)
        session, changed = self.resolve()
        view = self.view(session)
        if changed:
            view['entry_changed'] = True
            if action != 'status':
                return dict(view, error='entry_changed')
        if self.assistance:
            return self.paused(request, session, view)
        if action == 'status':
            return dict(state='worker', actions=['disconnect'], input=False) if self.worker else view
        if action.startswith(('browser.', 'worker.', 'workers.')):
            return self.browser_action(request, session, view)
        if action == 'capabilities' and (self.worker or not view.get('input')):
            return self.passive_capabilities(request, session, view)
        if self.worker:
            raise Unavailable('scope_denied')
        if action == 'needs_human':
            return self.pause(request, session, view)
        if action == 'capture':
            return self.capture(session, view)
        if action == 'annotate':
            return self.annotate(request, session, view)
        if action == 'wait':
            return self.wait_until(request, conditions(request))
        if (action == 'inspect' or action in INPUT or action in commands.QUERIES or action in commands.WINDOWS
                or action.startswith(('notes.', 'files.', 'launcher.', 'app.'))):
            return self.desktop_action(request, session, view)
        return self.viewer_action(request, session, view)


def respond(result):
    print(json.dumps(result, ensure_ascii=False, separators=(',', ':')), flush=True)


def serve(viewer):
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                if not isinstance(request, dict) or not isinstance(request.get('action'), str):
                    raise ValueError()
                if request['action'] == 'exit':
                    viewer.close()
                    respond(dict(state='closed', input=False))
                    return
                respond(viewer.execute(request))
            except Unavailable as error:
                if str(error) in ('ended', 'session_changed', 'recovering', 'source_blocked', 'not_private',
                                  'entry_unavailable', 'session_unavailable', 'disabled', 'unsupported_viewer'):
                    viewer.close()
                respond(dict(error=str(error), input=False))
            except (ValueError, UnicodeError):
                respond(dict(error='invalid_request', input=False))
            except Exception:
                # Playwright errors can include credential URLs and private
                # input. Never retry an input whose delivery is uncertain.
                respond(dict(error='check_result', input=False))
    finally:
        viewer.close()


def main():
    directory = Path(sys.argv[1])
    if '--stdio' not in sys.argv:
        session, _ = read_session(directory)
        respond(status(session))
        return
    from playwright.sync_api import sync_playwright
    # Chromium creates Unix sockets below TMPDIR. A worktree's temporary
    # directory can already exceed sockaddr_un.sun_path before Chromium starts.
    with tempfile.TemporaryDirectory(prefix='luma-viewer-', dir='/tmp') as home:
        os.environ['TMPDIR'] = home
        path = os.environ.get('LUMA_TEST_CHROMIUM') or shutil.which('chromium') or shutil.which('google-chrome')
        env = dict(os.environ, HOME=home, XDG_CONFIG_HOME=home+'/config', XDG_CACHE_HOME=home+'/cache')
        with sync_playwright() as driver, driver.chromium.launch(executable_path=path, env=env) as browser:
            serve(Viewer(directory, browser))


if __name__ == '__main__':
    try:
        main()
    except Unavailable as error:
        respond(dict(error=str(error), input=False))
        sys.exit(1)
    except Exception:
        respond(dict(error='session_unavailable', input=False))
        sys.exit(1)
