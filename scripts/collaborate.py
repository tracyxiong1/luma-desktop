"""Inspect one authorized desktop. All input goes through the ordinary browser viewer."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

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

    def close(self):
        if self.page:
            page, self.page = self.page, None
            self.lease = None
            page.context.close()

    def socket(self, ws):
        url = urlsplit(ws.url)
        if url.path == '/websocket':
            self.lease = parse_qs(url.query).get('lease', [None])[0]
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
            return result;
        }""", ACTIONS)
        if session:
            owner = status(session, self.lease)
            view.update(locked=owner['locked'], input=view['state'] == 'connected' and owner['input'])
            if view['state'] in ('failed', 'lost', 'unauthorized'):
                view['error'] = 'entry_unavailable' if view['state'] == 'unauthorized' else 'network'
        return view

    def inspect(self, session, view):
        if view['state'] != 'connected' or not self.lease:
            raise Unavailable('no_control')
        with ControlClient(session['runtime']) as client:
            state = client.state()['state']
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
        model['controls'] = controls(directory, visible, active, rects)
        # App projections can involve asynchronous IPC. Do not publish a
        # snapshot if the controller was revoked while collecting it.
        if active and not status(session, self.lease)['input']:
            raise Unavailable('no_control')
        model['target'] = self.targets.bind(self.generation, state, metrics, model)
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
            # The first frame after a focus change can still contain the old
            # button layout. Require a stable target for a nonzero state wait.
            if timeout and result == 'observed' and previous != current['target']:
                previous = current['target']
                result = None
            elif not result:
                previous = None
            if result or time.monotonic() >= deadline:
                if before is not None and result in ('success', 'failed'):
                    app = current['app']
                    receipt = request_result(app, before['app'])
                    if receipt is not app.get('result'):
                        # Only change this reply. A fresh inspect reports the latest submission.
                        current = dict(current, app=dict(app, result=receipt))
                return dict(current, outcome=result or 'timeout', sent=before is not None,
                            input=True, state='connected')
            time.sleep(min(.075, max(0, deadline - time.monotonic())))

    def capture(self, session, view):
        if view['state'] == 'watching' and view.get('frame'):
            element = self.page.locator('#shared-frame')
        elif view['state'] == 'connected':
            self.inspect(session, view)
            element = self.page.locator('#desktop canvas')
        else:
            raise Unavailable('no_frame')
        image = element.screenshot(timeout=2200, scale='css')
        if self.view()['state'] != view['state'] or status(session)['locked'] or not element.is_visible():
            raise Unavailable('no_frame')
        fd, path = tempfile.mkstemp(prefix='collaboration-', suffix='.png', dir=self.directory)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(image)
        return path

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
        if action == 'status':
            return view
        if action == 'capture':
            return dict(view, path=self.capture(session, view))
        if action == 'wait':
            return self.wait_until(request, conditions(request))
        if action == 'inspect' or action in INPUT:
            inspected = self.inspect(session, view)
            if action == 'inspect':
                return dict(view, **inspected, input=True)
            condition = conditions(request, inspected)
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
    with tempfile.TemporaryDirectory(prefix='luma-viewer-') as home, sync_playwright() as driver:
        path = os.environ.get('LUMA_TEST_CHROMIUM') or shutil.which('chromium') or shutil.which('google-chrome')
        env = dict(os.environ, HOME=home, XDG_CONFIG_HOME=home+'/config', XDG_CACHE_HOME=home+'/cache')
        with driver.chromium.launch(executable_path=path, env=env) as browser:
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
