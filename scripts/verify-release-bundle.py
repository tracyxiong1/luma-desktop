#!/usr/bin/env python3
"""Activate and roll back staged bundles using real desktop sessions."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import stat
import subprocess
import tempfile

from control_client import ControlClient
from releasectl import PYTHON_EXCLUSIONS, QT_RUNTIME_ENV, STAGE_LEASE, STAGE_PREFIX, stage_identity
from validation import path_identity, supervised_shell_entry, upstream_qt_mappings, wait
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REGISTRAR = runpy.run_path(str(ROOT/'scripts/verify-registrar-application-menu.py'))


def cli(store, *args, failure='', timeout=20, qt_prefix=None):
    env = None if qt_prefix is None else {**os.environ, QT_RUNTIME_ENV: str(qt_prefix)}
    result = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(store),
                             *args], env=env, capture_output=True, text=True, timeout=timeout)
    if failure:
        assert result.returncode == 1 and failure in result.stderr, result
        return {}
    assert result.returncode == 0, result
    return json.loads(result.stdout)


def stage_options(manifest):
    options = ['--profile', manifest['profile']]
    if 'remote' in manifest:
        options.append('--with-remote')
        if manifest['remote'].get('capture') == 'stock':
            options.append('--with-stock-capture')
        if 'video' in manifest['remote']:
            options.append('--with-remote-video')
    if 'screencast' in manifest:
        options.append('--with-screen-cast')
    if 'portal' in manifest:
        options.extend(('--upstream-portal-version', manifest['portal']['version']))
    if 'gtk3' not in manifest:
        options.append('--without-gtk3')
    return options


@contextmanager
def launch(store, run, home, profile, *, with_registrar=False, bundle=None, remote=False,
           with_audio=False, launcher=None):
    flags = ['--with-x11', '--with-qt-appmenu'] if with_registrar else []
    if remote:
        flags.append('--with-remote')
    if with_audio:
        flags.append('--with-remote-audio')
    environment = dict(os.environ, HOME=str(home), LUMA_QT_RUNTIME_PREFIX=str(run/'foreign-qt-runtime'))
    command = [str(launcher)] if launcher else ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py')]
    command += ['--store', str(store), 'launch']
    if bundle:
        command += ['--bundle', bundle]
    command += ['--', '--output-dir', str(run), '--session-profile', str(profile), *flags]
    log = run.with_suffix('.log')
    session = None
    with log.open('wb') as stream:
        process = subprocess.Popen(command, env=environment, stdout=stream, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            def ready():
                if process.poll() is not None:
                    raise RuntimeError(log.read_text())
                selected = SESSION['read'](run/'session.json')
                if remote and selected.get('remote_status') in ('source_blocked', 'restart_limited'):
                    raise RuntimeError(log.read_text())
                return selected if selected.get('shell_status') == 'running' else None
            session = wait(ready, 'bundle Shell is ready', 35)
            yield session
        finally:
            if process.poll() is None:
                stopped = SESSION['command'](run, 'stop') if session else None
                if not stopped or stopped.returncode != 0:
                    os.killpg(process.pid, signal.SIGTERM)
            exit_code = process.wait(timeout=20)
            if session:
                assert exit_code == 0 and not Path(session['runtime']).exists(), log.read_text()


def executable_digest(path):
    with path.open('rb') as data:
        return hashlib.file_digest(data, 'sha256').hexdigest()


def verify_compositor(session, root, manifest):
    exe = Path('/proc', str(session['compositor_pid']), 'exe')
    compositor = root/'target'/manifest['profile']/'luma-compositor'
    assert exe.resolve() == compositor
    assert executable_digest(exe) == session['compositor_build']['sha256'] == executable_digest(compositor)


def portal_frontend_path(root):
    manifest = json.loads((root/'bundle.json').read_text())
    if portal := manifest.get('portal'):
        return (root/'.local/portal-upstream-builds'/portal['lock_sha256']/'libexec/xdg-desktop-portal',
                portal['frontend_sha256'])
    lock = root/'dependencies/portal/frontend-source.json'
    binary = root/'.local/portal-builds'/('source-'+executable_digest(lock))/'xdg-desktop-portal'
    return binary, json.loads(lock.read_text())['binaries'][binary.name]


def verify_portal_frontend(session, root):
    binary, checksum = portal_frontend_path(root)
    running = Path('/proc', str(session['portal_frontend_pid']), 'exe')
    assert running.resolve(strict=True) == binary
    actual = executable_digest(running)
    assert actual == checksum
    return actual


def verify_gui_notifier(root, command, args, environment, maps):
    prefix = root/'.local/qt-wayland'
    seal = json.loads((prefix/'build.json').read_text())
    selected = set()
    for line in maps.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6 or not Path(fields[5]).name.startswith('libluma-gui-notify.so'):
            continue
        device = tuple(int(part, 16) for part in fields[3].split(':'))
        selected.add((Path(fields[5]), device, int(fields[4])))
    receipt_client = command == 'files/main.py' or (command == 'shell/main.py' and b'--demo' not in args)
    if seal['schema'] not in ('luma.qt-wayland-build.v5', 'luma.qt-wayland-build.v6') or not receipt_client:
        assert not selected, (command, selected)
        return
    library = prefix/'lib/libluma-gui-notify.so.1'
    assert not library.is_symlink()
    info = library.stat()
    assert selected == {(library, (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino)}
    expected = seal['libraries']['GuiNotify']['sha256']
    assert executable_digest(library) == expected
    assert b'LUMA_GUI_NOTIFY_SHA256=' + expected.encode() in environment


def verify_qt(pid, root, command):
    directory = Path('/proc', str(pid))
    args = (directory/'cmdline').read_bytes().split(b'\0')
    assert args[0] == os.fsencode(root/'.local/venv/bin/python'), args[:2]
    assert (directory/'cwd').resolve() == root or Path(os.fsdecode(args[1])).is_absolute()
    entry = supervised_shell_entry(root) if command == 'shell/main.py' and b'--demo' not in args else command
    assert (root/Path(os.fsdecode(args[1]))).resolve() == root/entry
    environment = (directory/'environ').read_bytes().split(b'\0')
    maps = (directory/'maps').read_text()
    verify_gui_notifier(root, command, args, environment, maps)
    if command == 'settings/main.py' and not any(value.startswith(b'LUMA_QT_GUI_LIBRARY=') for value in environment):
        libraries, = root.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
        upstream_qt_mappings(pid, libraries)
        return
    assert any(str(root/'.local/qt-wayland/lib/libQt6Gui.so') in row for row in maps.splitlines())
    assert any(str(root/'.local/qt-wayland/lib/libQt6WaylandClient.so') in row for row in maps.splitlines())
    assert any(str(root/'.local/qt-wayland/plugins/wayland-shell-integration/libxdg-shell.so') in row
               for row in maps.splitlines())


def verify_python_runtime(root):
    venv = root/'.local/venv'
    exclusions = ('playwright', 'pyee', 'greenlet')
    probe = '''
from importlib.metadata import distributions
from importlib.util import find_spec
import json

names = ('PySide6', 'shiboken6', 'PIL', 'pypinyin', 'playwright', 'pyee', 'greenlet')
modules = {name: spec.origin if (spec := find_spec(name)) is not None else None for name in names}
print(json.dumps(dict(modules=modules, distributions=sorted(d.metadata['Name'].lower() for d in distributions()))))
'''
    result = json.loads(subprocess.check_output([str(venv/'bin/python'), '-IB', '-c', probe], timeout=10))
    for name, origin in result['modules'].items():
        if name in exclusions:
            assert origin is None and name not in result['distributions'], (name, origin)
        else:
            assert origin and Path(origin).is_relative_to(venv), (name, origin)
    assert not os.path.lexists(venv/'bin/playwright')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', required=True, type=Path)
    parser.add_argument('--before', default='before')
    parser.add_argument('--after', default='after')
    args = parser.parse_args()
    store = args.store.resolve(strict=True)
    selection = cli(store, 'status')
    assert selection['active'] is None and selection['previous'] is None, 'Use an unselected test store'
    roots = {name: store/'versions'/name for name in (args.before, args.after)}
    manifests = {name: SESSION['read'](root/'bundle.json') for name, root in roots.items()}
    assert manifests[args.before]['commit'] != manifests[args.after]['commit']
    files = ['scripts/releasectl.py', 'scripts/verify-release-bundle.py', 'scripts/verify-session-profile.py',
             'scripts/verify-registrar-application-menu.py', 'tests/clients/registrar_menu_probe.py',
             'tests/clients/x11_startup_probe.py', 'scripts/validation.py', 'scripts/validation_dock.py',
             'scripts/sessionctl.py']
    if (ROOT/PYTHON_EXCLUSIONS).is_file():
        files.append(PYTHON_EXCLUSIONS)
    base = Path(tempfile.mkdtemp(prefix='release-bundle-', dir=ROOT/'.local/verification'))
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    references = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    before = [path_identity(path) for path in references]
    result = dict(passed=False, checks=[], bundles=manifests,
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in files})

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **details))

    def settings(desk, root):
        window = desk.open_app('System Settings', 'org.luma.Settings')
        verify_qt(window['pid'], root, 'settings/main.py')
        desk.control_click('display-settings.json', 'org.luma.Settings', 'appearance')
        wait(lambda: SESSION['read'](desk.run/'display-settings.json').get('ui', {}).get('section') == 'appearance',
             'settings page from the selected bundle')
        return window

    try:
        for name, directory in roots.items():
            if (directory/PYTHON_EXCLUSIONS).is_file():
                record('the staged interpreter has its app modules and excludes browser verification dependencies',
                       name_of_bundle=name, **verify_python_runtime(directory))

        first = cli(store, 'activate', args.before)
        assert first['active'] == args.before and first['previous'] is None
        cli(store, 'stage', 'invalid-revision', '--revision', 'no-such-luma-release',
            failure='returned non-zero exit status')
        original = manifests[args.before]
        options = stage_options(original)
        slot = roots[args.before]
        identity = path_identity(slot)
        # A workspace may already select the new Qt build. Restaging the
        # previous release must request its own sealed build explicitly.
        previous_qt = slot/'.local/qt-wayland'
        next_qt = roots[args.after]/'.local/qt-wayland'
        retry = ('stage', args.before, '--revision', original['commit'], *options)
        assert cli(store, *retry, qt_prefix=previous_qt) == original
        if (previous_qt/'build.json').read_bytes() != (next_qt/'build.json').read_bytes():
            cli(store, *retry, qt_prefix=next_qt, failure='Bundle already exists with a different Qt runtime')
            assert cli(store, 'status') == first
            record('retrying a previous release with the new Qt build leaves the selection intact')
        assert path_identity(slot) == identity
        cli(store, 'stage', args.before, '--revision', manifests[args.after]['commit'], *options,
            failure='Bundle already exists with a different revision or configuration')
        assert not (store/'versions/invalid-revision').exists() and cli(store, 'status') == first
        assert not list((store/'versions').glob('.build-*'))
        record('an exact stage retry reuses the sealed bundle and a changed revision requires another name')
        record('a build that fails before publication leaves the active selection intact')

        stage_lock = store/'.stage.lock'
        with stage_lock.open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending = subprocess.Popen(['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(store),
                                        'stage', 'cancelled', '--revision', original['commit'], *options],
                                       stderr=subprocess.PIPE, text=True)
            try:
                descriptors = Path('/proc')/str(pending.pid)/'fd'
                wait(lambda: any(path.resolve() == stage_lock for path in descriptors.iterdir()),
                     'the new staging request has opened the held lock', 5)
                pending.terminate()
                _, error = pending.communicate(timeout=5)
                assert pending.returncode == 143 and 'Bundle staging cancelled' in error
            finally:
                if pending.poll() is None:
                    pending.kill()
                    pending.communicate(timeout=5)
        assert not (store/'versions/cancelled').exists() and not list((store/'versions').glob('.build-*'))
        assert cli(store, 'status') == first
        record('SIGTERM interrupts a queued stage while another operation still holds the staging lock')

        interrupted = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=store/'versions'))
        lease_path = interrupted.with_suffix('.lease')
        (interrupted/'sample').write_text('isolated interrupted build')
        interrupted.chmod(0o555)
        with lease_path.open('xb') as lease:
            lease.write(STAGE_LEASE + stage_identity(interrupted.lstat()))
            lease.flush()
            fcntl.flock(lease, fcntl.LOCK_EX)
            assert cli(store, *retry, qt_prefix=previous_qt) == original
            assert interrupted.is_dir() and lease_path.is_file()
        assert cli(store, *retry, qt_prefix=previous_qt) == original
        assert not interrupted.exists() and not lease_path.exists() and cli(store, 'status') == first
        record('stage preserves a live staging lease and reclaims the sealed worktree after it is released')

        future = roots[args.after]/'shell/TopPanel.qml'
        pristine, mode = future.read_bytes(), stat.S_IMODE(future.stat().st_mode)
        future.chmod(mode | 0o200)
        try:
            future.write_bytes(pristine + b'\n')
            future.chmod(mode)
            cli(store, 'activate', args.after, failure='Bundle files or manifest changed')
            next_release = manifests[args.after]
            cli(store, 'stage', args.after, '--revision', next_release['commit'], *stage_options(next_release),
                qt_prefix=next_qt, failure='Bundle files or manifest changed')
            assert cli(store, 'status') == first
        finally:
            future.chmod(mode | 0o200)
            future.write_bytes(pristine)
            future.chmod(mode)
        record('an altered candidate is refused without moving the active pointer')

        newer = roots[args.after]
        with launch(store, base/'preview-session', home, base/'preview-profile', bundle=args.after) as preview:
            verify_compositor(preview, newer, manifests[args.after])
            verify_qt(preview['shell_pid'], newer, 'shell/main.py')
        assert cli(store, 'status') == first
        record('a named preview starts the candidate without changing the next default launch')

        older = roots[args.before]
        run = base/'first-session'
        with launch(store, run, home, profile) as session:
            verify_compositor(session, older, manifests[args.before])
            verify_qt(session['shell_pid'], older, 'shell/main.py')
            switched = cli(store, 'activate', args.after)
            assert switched['active'] == args.after and switched['previous'] == args.before
            record('activation selects the whole next bundle while the existing compositor and Shell remain on the old one')

            assert SESSION['command'](run, 'restart-shell').returncode == 0
            def restarted():
                live = SESSION['read'](run/'session.json')
                return live if live.get('shell_status') == 'running' and live.get('shell_pid') != session['shell_pid'] else None
            running = wait(restarted, 'the previous bundle replaces its own Shell')
            verify_qt(running['shell_pid'], older, 'shell/main.py')
            verify_compositor(running, older, manifests[args.before])
            with ControlClient(session['runtime']) as control:
                desk = SESSION['Desktop'](run, running, control)
                settings(desk, older)
                files = desk.open_app('Files', 'org.luma.Files')
                verify_qt(files['pid'], older, 'files/main.py')
            record('a Shell restart and newly launched Settings and Files in the old session use the old bundle')

        run = base/'updated-session'
        with launch(store, run, home, profile, with_registrar=True) as session:
            verify_compositor(session, newer, manifests[args.after])
            verify_qt(session['shell_pid'], newer, 'shell/main.py')
            with ControlClient(session['runtime']) as control:
                desk = SESSION['Desktop'](run, session, control)
                settings_window = settings(desk, newer)
                desk.control_click('display-settings.json', 'org.luma.Settings', 'dark')
                wait(lambda: SESSION['read'](profile/'config/luma/appearance.json').get('scheme') == 'dark',
                     'real Settings writes the persistent profile')
                files = desk.open_app('Files', 'org.luma.Files')
                verify_qt(files['pid'], newer, 'files/main.py')
                # The raw X11 sample opens behind these desktop apps. Move
                # both out of the way through the real window menu.
                for window in (files, settings_window):
                    activate_window_menu(control, run, window['id'], desk.send, operation='minimize')
                    wait(lambda: any(w['id'] == window['id'] and w['minimized'] for w in desk.state()['windows']),
                         'the previously checked application is minimized')
                probe = base/'registrar-probe'
                probe.mkdir(mode=0o700)
                library = newer/'.local/compat/usr/lib'
                environment = dict(os.environ, HOME=str(home), DISPLAY=session['xwayland_display'],
                                   XAUTHORITY=session['xwayland_authority'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                                   PYTHONPATH=str(library/'python3/dist-packages'),
                                   GI_TYPELIB_PATH=str(library/'x86_64-linux-gnu/girepository-1.0'),
                                   LD_LIBRARY_PATH=str(library/'x86_64-linux-gnu'))
                REGISTRAR['exercise'](desk, probe, environment, record)
            record('a fresh session loads the new compositor, Shell, Qt, Settings and Files and exercises its Registrar menu')

        rolled = cli(store, 'rollback')
        assert rolled['active'] == args.before and rolled['previous'] == args.after
        run = base/'rolled-back-session'
        with launch(store, run, home, profile) as session:
            verify_compositor(session, older, manifests[args.before])
            verify_qt(session['shell_pid'], older, 'shell/main.py')
            with ControlClient(session['runtime']) as control:
                settings(SESSION['Desktop'](run, session, control), older)
                assert SESSION['read'](run/'display-settings.json')['ui']['scheme'] == 'dark'
        assert before == [path_identity(path) for path in references]
        assert cli(store, 'status') == rolled
        record('rollback restores the old bundle with the same v1 profile and leaves the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
