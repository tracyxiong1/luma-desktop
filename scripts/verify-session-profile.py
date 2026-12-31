#!/usr/bin/env python3
"""Use actual Settings and Files across a failed session and a fresh Core."""
from contextlib import contextmanager
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from control_client import ControlClient
from validation import path_identity, verifier_session_env, wait
from validation_dock import activate_window_menu
from validation_files import invoke_file_action
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = str(ROOT/'scripts/run-session.sh')


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def command(run, action, *, session_root=ROOT):
    return subprocess.run(['/usr/bin/python3', str(session_root/'scripts/sessionctl.py'), str(run), action],
                          text=True, capture_output=True, timeout=5)


def installed_launch(store, name, *, use_active=False, launcher_prefix=()):
    from releasectl import Releases

    releases = Releases(Path(store))
    product, manifest = releases.validate(name)
    command = [*launcher_prefix, '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
               '--store', str(releases.store), 'launch']
    if not use_active:
        command += ['--bundle', name]
    command.append('--')
    return product, manifest, partial(launch, session_root=product, launcher=command)


def profile_rejected(profile, run, expected):
    proc = subprocess.run([SESSION, '--session-profile', str(profile), '--output-dir', str(run)],
                          cwd=ROOT, text=True, capture_output=True, timeout=12)
    assert proc.returncode == 2 and expected in proc.stderr, proc.stderr
    assert not (run/'session.json').exists() and not (run/'backend-display.json').exists()


def sources():
    paths = [Path(__file__).resolve()]
    paths += sorted((ROOT/'scripts').glob('session_*.py'))
    paths += [ROOT/'scripts'/f for f in ('run-session.py', 'run-session.sh', 'sessionctl.py',
                                       'validation.py', 'validation_remote.py', 'validation_dock.py',
                                       'application_model.py', 'appearance.py', 'appearance_preferences.py')]
    paths += [ROOT/'files'/f for f in ('Files.qml', 'main.py', 'tasks.py', 'task_worker.py', 'recovery.py')]
    paths += [ROOT/'ui/tokens.json']
    paths += sorted((ROOT/'settings').glob('*.qml'))
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


@contextmanager
def launch(run, home, profile, *, remote=False, restore_apps=False, restore_documents=False,
           demo=True, extra_env=None, extra_args=(), session_root=ROOT, launcher=None, exporter_fd=None):
    args = ['--output-dir', str(run)]
    if demo:
        args.append('--with-demo')
    if profile is not None:
        args += ['--session-profile', str(profile)]
    if remote:
        args.append('--with-remote')
    if restore_apps:
        args.append('--restore-apps')
    if restore_documents:
        args.append('--restore-documents')
    environment = dict(os.environ, HOME=str(home), LUMA_FILES_STATE_LOG=str(run/'files-state.json'))
    environment.update(extra_env or {})
    # Both the direct script and releasectl exec the session in place.
    # Arbitrary launcher prefixes may fork, changing the session's parent.
    if (launcher is None or list(launcher[:2]) == [str(ROOT/'luma'), 'desktop']
            or (len(launcher) > 1 and launcher[1] == str(ROOT/'scripts/releasectl.py'))):
        environment = verifier_session_env(environment)
    launch_command = launcher or [str(session_root/'scripts/run-session.sh')]
    if exporter_fd is not None:
        environment['LUMA_VERIFIER_EXPORTER_FD'] = str(exporter_fd)
    process = subprocess.Popen([*launch_command, *args, *extra_args],
                               cwd=session_root, env=environment,
                               pass_fds=() if exporter_fd is None else (exporter_fd,),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    session = None
    primary_failure = None
    try:
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate()[1].decode(errors='replace'))
            state = read(run/'session.json')
            return state if state.get('shell_status') == 'running' else None
        session = wait(ready, 'Shell ready', 35)
        yield process, session
    except BaseException as error:
        primary_failure = error
        raise
    finally:
        stop_error = None
        try:
            if process.poll() is None:
                stopped = None
                if session:
                    try:
                        stopped = command(run, 'stop', session_root=session_root)
                    except (OSError, subprocess.TimeoutExpired) as error:
                        stop_error = error
                if (stopped is None or stopped.returncode != 0) and process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            stdout, stderr = process.communicate(timeout=18)
            if stop_error:
                stderr += f'\nSession stop command failed. Used the launcher process group: {stop_error}\n'.encode()
            if run.is_dir():
                (run/'launcher-stdout.log').write_bytes(stdout)
                (run/'launcher-stderr.log').write_bytes(stderr)
            if session:
                assert not Path(session['runtime']).exists()
        except Exception as error:
            if primary_failure is None:
                raise
            primary_failure.add_note(f'Session cleanup also failed: {error!r}')


class Desktop:
    def __init__(self, run, session, control, remote=None):
        self.run, self.session, self.control = run, session, control
        self.remote = remote
        self.env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
        if remote is None:
            self.send('windowfocus', '--sync', session['host_window'])

    def send(self, *args):
        if self.remote:
            self.remote.input(*args)
        else:
            subprocess.run(['xdotool', *map(str, args)], env=self.env, check=True, timeout=5)

    def state(self):
        return self.control.state()['state']

    def window(self, app_id):
        return next((w for w in self.state()['windows']
                     if w['app_id'] == app_id and w['mapped'] and w['visible'] and w['buffer']), None)

    def hit_point(self, window, box):
        scale = self.state()['outputs'][0]['scale']
        offset = window['geometry_offset']
        displayed = window.get('presentation', window)
        fit = displayed.get('scale', 1)
        x = displayed['x'] + (box['x'] + box['width']/2 - offset['x']) * fit
        y = displayed['y'] + (box['y'] + box['height']/2 - offset['y']) * fit
        return round(x*scale), round(y*scale)

    def click(self, window, box):
        self.send('mousemove', *self.hit_point(window, box), 'click', 1)

    def click_settled(self, app_id, read_box, description):
        # A new page can be visible before Qt finishes placing its controls.
        # Wait for two observations of the same target in output coordinates.
        previous = None

        def target():
            nonlocal previous
            window = self.window(app_id)
            box = read_box()
            if not (window and box and box.get('visible', True) and box.get('enabled', True)
                    and box['width'] > 0 and box['height'] > 0):
                previous = None
                return None
            point = self.hit_point(window, box)
            sample = (window['id'], point)
            if previous == sample:
                return point
            previous = sample
            return None

        self.send('mousemove', *wait(target, description), 'click', 1)

    def open_app(self, name, app_id, *, desktop_id=None):
        self.request_app(desktop_id or app_id+'.desktop')
        try:
            return wait(lambda: self.window(app_id), name+' mapped')
        except AssertionError:
            # Shutdown disconnects the application service and overwrites
            # shell-state.json. Preserve the live state before teardown.
            self.record_launch_state('mapping_timeout', read(self.run/'shell-state.json'))
            raise

    def click_panel_control(self, panel, read_box, description, *, popup=False, hovered=None):
        # Hover can change the layout. Only press after Core and the Shell
        # agree on the mapped control location with the pointer over it.
        previous = None

        def positioned():
            nonlocal previous
            owner = next((w for w in self.state()['windows'] if w.get('shell_panel') == panel
                          and w['visible'] and w['buffer'] and not w.get('layout_pending')), None)
            box = read_box()
            if not (owner and box and box.get('visible', True) and box.get('enabled', True)):
                previous = None
                return None
            if popup:
                bounds = self.control.request('metrics')['shell_popup_geometry']
                x = owner['x'] - owner['geometry_offset']['x'] + box['x']
                y = owner['y'] - owner['geometry_offset']['y'] + box['y']
                if not bounds or not (bounds['x'] <= x < x + box['width'] <= bounds['x'] + bounds['width']
                                      and bounds['y'] <= y < y + box['height'] <= bounds['y'] + bounds['height']):
                    previous = None
                    return None
            point = self.hit_point(owner, box)
            if previous != point:
                self.send('mousemove', *point)
                previous = point
                return None
            return point

        wait(lambda: positioned() and (hovered is None or hovered()), description)
        self.send('click', 1)

    def record_launch_state(self, phase, state):
        ui = state.get('switcher_ui', {})
        actions = ui.get('catalog_actions', {})
        launch = state.get('launch_actions', {})
        last = launch.get('last') or {}
        sample = dict(phase=phase, monotonic_ns=time.monotonic_ns(),
                      ready=state.get('application_service_ready'),
                      popup_focus=ui.get('catalog_popup_native_focused'),
                      search_focus=actions.get('search_focused'),
                      confirmation_stage=actions.get('confirmation_stage'),
                      enabled=(actions.get('result') or {}).get('enabled'),
                      selected=actions.get('result_desktop_id'),
                      pending={k: launch.get(k) for k in ('presses', 'preparing', 'inflight', 'committing')},
                      last={k: last.get(k) for k in ('desktop_id', 'event', 'status')})
        with (self.run/'launcher-input.jsonl').open('a') as log:
            log.write(json.dumps(sample)+'\n')

    def open_launcher(self):
        """Open the settled Launcher without requiring Core diagnostics."""
        def shell():
            return read(self.run/'shell-state.json')
        last_point = None
        def launch_target():
            nonlocal last_point
            dock = next((w for w in self.state()['windows']
                         if w.get('shell_panel') == 'dock' and w['visible'] and w['buffer']
                         and not w.get('layout_pending')), None)
            if not dock:
                return None
            ui = shell().get('switcher_ui', {})
            button = ui.get('buttons', {}).get('launcher')
            if not button or not button.get('visible') or not button.get('enabled') or ui.get('active'):
                return None
            # Startup publishes a provisional row before the first Dock resize.
            # A stale launcher center can hit the application switcher instead.
            if 'dock_width' in ui:
                if (ui['dock_width'], ui['dock_height']) != (dock['width'], dock['height']):
                    return None
                point = self.hit_point(dock, button)
                if point != last_point:
                    self.send('mousemove', *point)
                    last_point = point
                    return None
                if not ui['launcher_hovered']:
                    return None
            return dock, button
        dock, ui = wait(launch_target, 'Launcher geometry on the mapped Dock')
        self.click(dock, ui)
        def search_ready():
            state = shell()
            ui = state.get('switcher_ui', {})
            if ui.get('catalog_popup_native_focused') and ui.get('catalog_actions', {}).get('search_focused'):
                return state
        return wait(search_ready, 'Launcher search focus')

    def request_app(self, desktop_id, *, query=None):
        def shell():
            return read(self.run/'shell-state.json')
        current = self.open_launcher()
        text = desktop_id if query is None else query
        if current.get('catalog_query') != text:
            self.send('key', 'ctrl+a')
            self.send('type', '--clearmodifiers', '--', text)

        def selected():
            state = shell()
            ui = state.get('switcher_ui', {})
            actions = ui.get('catalog_actions', {})
            # A prefix may already select the target while the rest of the
            # keystrokes are still replacing the result delegate.
            if (state.get('catalog_query') == text and actions.get('result_desktop_id') == desktop_id
                    and ui.get('catalog_popup_native_focused') and actions.get('search_focused')
                    and (actions.get('result') or {}).get('enabled', True)
                    and state.get('application_service_ready', True)):
                return state
        try:
            target = wait(selected, 'the Launcher selects the requested catalog entry')
        except AssertionError:
            self.record_launch_state('selection_timeout', shell())
            raise
        self.record_launch_state('before_enter', target)
        self.send('key', 'Return')

    def appearance_click(self, app_id, name):
        if name == 'appearance':
            self.control_click('display-settings.json', app_id, name)
            return

        def ready():
            view = read(self.run/'display-settings.json').get('ui', {})
            window = self.window(app_id)
            if (window and view.get('section') == 'appearance' and view.get('native_focused')
                    and not view.get('scrolling') and view.get(name, {}).get('enabled')):
                return window, view

        for _ in range(24):
            window, view = wait(ready, 'Settings control geometry settles')
            box, viewport = view[name], view['viewport']
            x = box['x'] + box['width']/2
            if viewport['x'] <= x < viewport['x'] + viewport['width']:
                if (viewport['y'] <= box['y'] and
                        box['y'] + box['height'] <= viewport['y'] + viewport['height']):
                    self.click(window, box)
                    return
            offset = window['geometry_offset']
            scale = self.state()['outputs'][0]['scale']
            self.send('mousemove', round((window['x'] - offset['x'] + viewport['x'] + viewport['width']/2)*scale),
                      round((window['y'] - offset['y'] + viewport['y'] + viewport['height']/2)*scale),
                      'click', 4 if box['y'] < viewport['y'] else 5)
            wait(lambda: read(self.run/'display-settings.json')['ui']['content_y'] != view['content_y'],
                 'the recorded wheel input scrolls the Appearance viewport')
        raise AssertionError(f'Settings control is outside the viewport: {name}')

    def control_click(self, path, app_id, name):
        def target():
            w = self.window(app_id)
            box = read(self.run/path).get('ui', {}).get(name, {})
            return (w, box) if w and box.get('width', 0) > 0 and box.get('enabled', True) else None
        w, box = wait(target, 'real button '+name)
        self.click(w, box)


def no_old_cookie(remote, cookie):
    request = Request(remote['url']+'session', headers={'Origin': remote['url'].rstrip('/'), 'Cookie': cookie})
    try:
        with urlopen(request, timeout=3):
            return False
    except HTTPError as error:
        with error:
            return error.code == 401


def profile_paths(pid):
    raw = Path(f'/proc/{pid}/environ').read_bytes()
    variables = ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'XDG_CACHE_HOME')
    pairs = dict(part.split(b'=', 1) for part in raw.split(b'\0') if b'=' in part)
    return {key: Path(os.fsdecode(pairs[key.encode()])) for key in variables}


def main():
    base = ROOT/'.local/verification'/f'session-profile-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True, mode=0o700)
    profile, home = base/'profile', base/'home'
    home.mkdir(mode=0o700)
    source = home/'keep.txt'
    source.write_bytes(b'keep original bytes\n')
    original_inode = source.stat().st_ino
    contents = sources()
    result = dict(passed=False, source_sha256=contents, checks=[])
    reference = [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    def check_paths(paths, run, session, profile_root):
        expected = dict(XDG_CONFIG_HOME=profile_root/'config', XDG_DATA_HOME=profile_root/'data',
                        XDG_STATE_HOME=profile_root/'state', XDG_CACHE_HOME=run/'cache',
                        XDG_RUNTIME_DIR=Path(session['runtime']))
        assert paths == expected

    try:
        wrong = base/'unrelated'
        wrong.mkdir(mode=0o700)
        unrelated = wrong/'unrelated.txt'
        unrelated.write_text('untouched')
        profile_rejected(wrong, base/'unrelated-run', 'Use an empty directory')
        assert list(wrong.iterdir()) == [unrelated]
        alias = base/'alias'
        alias.symlink_to(wrong, target_is_directory=True)
        profile_rejected(alias, base/'alias-run', 'Cannot use session profile')
        record('unrelated populated and symlink profile roots are rejected without adopting their files')

        first = base/'first'
        with launch(first, home, profile, remote=True) as (process, old):
            assert old['session_profile'] == str(profile)
            check_paths(profile_paths(old['shell_pid']), first, old, profile)
            profile_rejected(profile, base/'duplicate', 'Session profile is already in use')
            backend = read(first/'backend-display.json')['server_pid']
            lock = path_identity(profile/'.luma-session-profile')
            assert any(path_identity(fd.resolve()) == lock for fd in Path(f'/proc/{backend}/fd').iterdir()
                       if fd.is_symlink() and fd.readlink().is_absolute() and not str(fd.readlink()).endswith(' (deleted)'))
            record('active profile rejects a second real launcher and the original display holds the same lock')
            with ControlClient(old['runtime']) as control:
                old_epoch = control.epoch
                remote = RemoteInput(old, first, control)
                old_cookie = remote.cookie
                try:
                    desk = Desktop(first, old, control, remote)
                    settings_name = 'display-settings.json'
                    desk.open_app('System Settings', 'org.luma.Settings')
                    desk.control_click(settings_name, 'org.luma.Settings', 'appearance')
                    wait(lambda: read(first/settings_name).get('ui', {}).get('section') == 'appearance',
                         'Settings Appearance page')
                    desk.control_click(settings_name, 'org.luma.Settings', 'dark')
                    preference = profile/'config/luma/appearance.json'
                    wait(lambda: read(preference).get('scheme') == 'dark', 'actual dark choice saved in profile')
                    record('real Settings commits appearance to the selected profile')

                    files_name = 'files-state.json'
                    files = desk.open_app('Files', 'org.luma.Files')
                    check_paths(profile_paths(files['pid']), first, old, profile)
                    def listing():
                        state = read(first/files_name)
                        rows = state.get('rows', [])
                        if (not state.get('busy', True) and rows and rows[0]['name'] == source.name
                                and state.get('ui', {}).get('listing', {}).get('width')):
                            return state
                    state = wait(listing, 'Files original private home lists the disposable file')
                    desk.click(files, state['ui']['listing'])
                    desk.send('key', 'Home')
                    wait(lambda: read(first/files_name).get('selected') == 0, 'actual file selection')
                    invoke_file_action(
                        'trashTask', lambda: read(first/files_name)['ui'],
                        lambda box: desk.click(desk.window('org.luma.Files'), box),
                        lambda key: desk.send('key', key),
                    )
                    wait(lambda: read(first/files_name).get('ui', {}).get('operationKind') == 'trash'
                         and read(first/files_name)['ui']['operationVisible'], 'real Trash confirmation')
                    desk.control_click(files_name, 'org.luma.Files', 'operationAccept')
                    def trashed():
                        state = read(first/files_name)
                        task = state.get('task', {})
                        return task if not state.get('task_busy', True) and task.get('state') == 'completed' else None
                    task_id = wait(trashed, 'actual Trash worker completed')['id']
                    assert not source.exists()
                    assert any(p.read_bytes() == b'keep original bytes\n' for p in (profile/'data/Trash/files').iterdir())
                    record('real Files Trash publishes its receipt and preserved data inside the profile')

                    fd = os.pidfd_open(old['compositor_pid'])
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                        assert process.wait(timeout=15) == 1
                    finally:
                        os.close(fd)
                finally:
                    remote.socket.close()
            assert json.loads(command(first, 'status').stdout)['session_status'] == 'failed'
            assert not (first/'remote-url').exists()
            record('actual Core loss cleans the first session and leaves the profile available')

        second = base/'second'
        with launch(second, home, profile, remote=True) as (_, renewed):
            check_paths(profile_paths(renewed['shell_pid']), second, renewed, profile)
            assert renewed['runtime'] != old['runtime'] and renewed['session_profile'] == str(profile)
            assert renewed['remote_input_source'] != old['remote_input_source'] and no_old_cookie(renewed['remote'], old_cookie)
            with ControlClient(renewed['runtime']) as control:
                assert control.epoch != old_epoch
                remote = RemoteInput(renewed, second, control)
                try:
                    desk = Desktop(second, renewed, control, remote)
                    appearance = second/'appearance'/f"{renewed['shell_pid']}.json"
                    wait(lambda: read(appearance).get('scheme') == 'dark', 'new Shell starts with committed Dark')
                    desk.open_app('System Settings', 'org.luma.Settings')
                    desk.control_click('display-settings.json', 'org.luma.Settings', 'appearance')
                    wait(lambda: read(second/'display-settings.json').get('ui', {}).get('scheme') == 'dark',
                         'new Settings shows committed Dark')
                    record('fresh RFB session rejects the old cookie and applies saved appearance to new clients')
                    desk.open_app('Files', 'org.luma.Files')
                    desk.control_click('files-state.json', 'org.luma.Files', 'taskHistory')
                    def item(expected):
                        diag = read(second/'files-state.json')
                        if not diag.get('task_busy', True):
                            return next((t for t in diag['task_history'] if t['id'] == task_id and t['state'] == expected), None)
                    wait(lambda: read(second/'files-state.json').get('ui', {}).get('historyVisible')
                         and item('completed'), 'new Files presents the original completed receipt in History')
                    assert not source.exists()
                    desk.send('key', 'Escape')
                    wait(lambda: not read(second/'files-state.json')['ui']['historyVisible'], 'History closes')
                    desk.control_click('files-state.json', 'org.luma.Files', 'undoTask')
                    wait(lambda: item('undone'), 'new Files completes the original Undo')
                    assert source.read_bytes() == b'keep original bytes\n' and source.stat().st_ino == original_inode
                    record('new Files finds the original receipt and restores the original inode and bytes via Undo')
                finally:
                    remote.close(control)

        default = base/'default'
        with launch(default, home, None) as (_, isolated):
            assert isolated['session_profile'] is None
            check_paths(profile_paths(isolated['shell_pid']), default, isolated, default)
            appearance = default/'appearance'/f"{isolated['shell_pid']}.json"
            wait(lambda: read(appearance).get('scheme') == 'light', 'default independent session starts in Light')
        record('standard launch keeps independent profile-free per-run storage')
        assert reference == [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
        result['reference_unchanged'] = True
        assert sources() == contents
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
