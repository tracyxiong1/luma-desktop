"""Exercise the worktree boundary without needing a desktop or network on the runner."""
from contextlib import redirect_stderr, redirect_stdout, suppress
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    import dev
    import dev_runtime
    import dev_session
    from dev_workspace import Workspace, lock, private, write_json


class DevWorkspace(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix='worktree test '))
        self.base = Path(folder).resolve()
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.base/'cache'),
                                     XDG_STATE_HOME=str(self.base/'state')))
        self.root = self.base/'main'
        self.root.mkdir()
        self.git('init', '-q')
        (self.root/'shell').mkdir()
        (self.root/'shell/Desktop.qml').write_text('committed')
        (self.root/'.gitignore').write_text('.local/\ntarget/\n.env\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false',
                 '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'Fixture')
        self.work = Workspace(self.root)
        self.preview = self.work.work/'preview'
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def git(self, *args):
        subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True)

    def execute(self, *argv):
        return dev.execute(self.work, dev.parser().parse_args(argv))

    def test_codex_environment_uses_source_only_setup_and_the_same_cli(self):
        config = tomllib.loads((ROOT/'.codex/environments/environment.toml').read_text())
        commands = [config['setup']['script'], *(item['command'] for item in config['actions']),
                    config['cleanup']['script']]
        actions = []
        for command in commands:
            entry, sub, *args = shlex.split(command)
            self.assertEqual((entry, sub), ('./luma', 'dev'))
            actions.append(dev.parser().parse_args(args))
        self.assertTrue(actions[0].if_available)
        self.assertEqual([a.action for a in actions], ['setup', 'start', 'status', 'test', 'stop', 'clean'])
        self.assertFalse(actions[-1].shared or actions[-1].tests)

    def test_separate_checkouts_share_only_the_clone_cache(self):
        linked = self.base/'linked'
        self.git('worktree', 'add', '-q', '--detach', linked, 'HEAD')
        other = Workspace(linked)
        self.assertEqual(other.primary(), self.root)
        self.assertEqual(other.shared, self.work.shared)
        self.assertNotEqual(other.work, self.work.work)
        self.assertNotEqual(other.state, self.work.state)
        first = self.work.checkout(self.base/'original')
        (linked/'shell/Desktop.qml').write_text('edited')
        (linked/'shell/New.qml').write_text('added')
        (linked/'.env').write_text('ignored')
        (linked/'target').mkdir()
        (linked/'.local').symlink_to(self.work.work)
        dest = self.base/'changed'
        second = other.checkout(dest)
        self.assertEqual(first['head'], second['head'])
        self.assertNotEqual(first['source_sha256'], second['source_sha256'])
        self.assertEqual((dest/'shell/Desktop.qml').read_text(), 'edited')
        self.assertEqual((dest/'shell/New.qml').read_text(), 'added')
        for name in ('.git', '.env', '.local', 'target'):
            self.assertFalse(os.path.lexists(dest/name))
        (linked/'shell/Desktop.qml').unlink()
        other.checkout(self.base/'deleted')
        self.assertFalse((self.base/'deleted/shell/Desktop.qml').exists())

    def test_source_and_cleanup_do_not_follow_links(self):
        (self.root/'link').symlink_to(self.root/'shell/Desktop.qml')
        with self.assertRaises(ValueError):
            self.work.checkout(self.base/'snapshot')
        self.preview.symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.execute('clean')
        self.assertTrue((self.root/'shell/Desktop.qml').exists())

    def test_reused_path_does_not_adopt_an_old_preview_or_profile(self):
        linked = self.base/'another checkout'
        self.git('worktree', 'add', '-q', '--detach', linked, 'HEAD')
        before = Workspace(linked)
        self.assertEqual(Workspace(linked).work, before.work)
        self.git('worktree', 'remove', linked)
        self.git('worktree', 'add', '-q', '--detach', linked, 'HEAD')
        after = Workspace(linked)
        self.assertEqual(after.shared, before.shared)
        self.assertNotEqual(after.state, before.state)
        self.assertNotEqual(after.work, before.work)

    def test_clean_refuses_nested_mounts_and_competing_builds_before_deleting(self):
        private(self.preview)
        build = private(self.work.shared/'builds/release')
        with lock(build/'.lock'), self.assertRaisesRegex(RuntimeError, 'Busy'):
            self.execute('clean', '--shared')
        with lock(self.work.work/'tests.lock'), self.assertRaisesRegex(RuntimeError, 'Busy'):
            self.execute('clean', '--tests')
        point = os.fsencode(self.preview/'nested mount').replace(b' ', br'\040')
        with patch.object(Path, 'read_bytes', return_value=b'0 0 0 / '+point+b' rw\n'):
            with self.assertRaisesRegex(ValueError, 'Unmount'):
                self.execute('clean')
        self.assertTrue(self.preview.exists())
        self.assertTrue(build.exists())
        self.execute('clean', '--shared')
        self.assertFalse(self.preview.exists())
        self.assertFalse(build.exists())

    def test_rejects_nested_state_and_in_checkout_caches(self):
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.work.shared/'runtimes')):
            with self.assertRaisesRegex(ValueError, 'outside the development cache'):
                Workspace(self.root)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.root/'cache')):
            with self.assertRaisesRegex(ValueError, 'outside the worktree'):
                Workspace(self.root)

    def test_preview_and_cache_leases_survive_launcher_exit(self):
        private(self.preview)
        (self.preview/'metadata').touch()
        with (lock(self.work.shared/'cache.lock', shared=True) as cache,
              lock(self.work.work/'preview.lock') as lease):
            child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],
                                     stdin=subprocess.PIPE, pass_fds=(cache, lease))
        try:
            for args in (('start',), ('clean',), ('clean', '--shared')):
                with self.assertRaisesRegex(RuntimeError, 'Busy'):
                    self.execute(*args)
            self.assertTrue((self.preview/'metadata').is_file())
        finally:
            child.communicate(timeout=10)
        self.execute('clean')
        self.assertFalse(self.preview.exists())

    def test_clean_preserves_transfers_profile_reports_and_shared_dependencies(self):
        transfers = self.preview/'session-test/remote-files/Inbox'
        transfers.mkdir(parents=True)
        upload = transfers/'draft'
        upload.write_text('preserve')
        for path in (self.work.state/'profile', self.work.work/'reports', self.work.shared/'runtimes'):
            private(path)
        with self.assertRaisesRegex(RuntimeError, 'transfer files'):
            self.execute('clean')
        self.assertEqual(upload.read_text(), 'preserve')
        upload.unlink()
        self.execute('clean')
        self.assertFalse(self.preview.exists())
        for path in (self.work.state/'profile', self.work.work/'reports', self.work.shared/'runtimes'):
            self.assertTrue(path.is_dir())

    def test_stale_owner_cannot_stop_another_session(self):
        directory = self.preview/'session-a'
        directory.mkdir(parents=True)
        write_json(directory/'session.json', dict(session_pid=os.getpid(), session_start_ticks='0',
                                                  session_status='running'))
        with patch.object(dev_session.signal, 'pidfd_send_signal') as send:
            with self.assertRaisesRegex(RuntimeError, 'owner has changed'):
                self.execute('stop')
            send.assert_not_called()
        for invalid in ([], {}, {'session_pid': True, 'session_status': 'running'}):
            write_json(directory/'session.json', invalid)
            with patch.object(os, 'pidfd_open') as acquire, self.assertRaises(ValueError):
                self.execute('stop')
            acquire.assert_not_called()

    def test_start_and_stop_validate_real_relative_launcher_and_rotate_session(self):
        def fixture(_, preview, profile, args, record):
            scripts = preview/'source/scripts'
            scripts.mkdir(parents=True)
            script = scripts/'run-session.sh'
            (scripts/'session_entry.py').write_bytes((ROOT/'scripts/session_entry.py').read_bytes())
            script.write_text(f'#!/bin/sh\nexec /usr/bin/python3 {command} "$@"\n')
            script.chmod(0o700)
            (scripts/'run-session.py').write_text("""
import json, os, signal, sys
from pathlib import Path
directory = Path(sys.argv[sys.argv.index('--output-dir')+1])
directory.mkdir()
(directory/'remote-url').write_text('private-value')
info = dict(session_pid=os.getpid(), session_status='running', remote_status='running',
            shell_status='running', session_start_ticks=Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19])
(directory/'temp').write_text(json.dumps(info))
(directory/'temp').rename(directory/'session.json')
signal.alarm(15)
signal.pause()
""")
        with patch.object(dev, 'prepare', fixture):
            paths = []
            for command in ('scripts/run-session.py', 'scripts/session_entry.py scripts/run-session.py'):
                self.execute('start')
                try:
                    paths.append(dev_session.session_dir(self.preview))
                    self.execute('status')
                    self.assertNotIn('private-value', self.output.getvalue())
                finally:
                    self.execute('stop')
            self.assertNotEqual(*paths)
            self.assertFalse(paths[0].exists())

    def test_no_success_for_stale_missing_or_failing_results(self):
        def fixture(workspace, job, profile, options, record):
            root = job/'source'
            (root/'.local/venv/bin').mkdir(parents=True)
            (root/'.local/venv/bin/python').symlink_to(sys.executable)
            (root/'scripts').mkdir()
            (root/'scripts/verify-headless-remote.py').write_text(self.check_script)
            return root
        with patch.object(dev, 'prepare', fixture):
            statement = ("from pathlib import Path\np=Path('.local/verification/headless-remote-test')\n"
                         "p.mkdir()\n(p/'result.json').write_text('{\"passed\": true}')\n")
            self.check_script = statement
            self.execute('test')
            self.assertFalse(list((self.work.work/'tests').iterdir()))
            self.execute('test', '--keep')
            for code in ('pass', statement+'raise SystemExit(1)', statement.replace('true', 'false')):
                self.check_script = code
                with self.assertRaises(RuntimeError):
                    self.execute('test')
        self.assertEqual(len(list((self.work.work/'tests').iterdir())), 4)
        reports = [json.loads(p.read_text()) for p in (self.work.work/'reports').glob('*.json')]
        self.assertCountEqual([r['status'] for r in reports], ['passed']*2+['failed']*3)
        self.execute('clean', '--tests')
        self.assertFalse((self.work.work/'tests').exists())
        self.assertEqual(len(list((self.work.work/'reports').iterdir())), 5)

    def test_stale_artifact_and_interrupted_suite_are_never_success(self):
        stale = self.root/'.local/verification/headless-remote-old'
        stale.mkdir(parents=True)
        write_json(stale/'result.json', {'passed': True})
        with self.assertRaisesRegex(RuntimeError, 'already has'):
            dev.check(self.root, 'headless-remote', [], ())
        with (patch.object(dev, 'prepare', return_value=self.root),
              patch.object(dev, 'check', side_effect=[None, KeyboardInterrupt]),
              self.assertRaises(KeyboardInterrupt)):
            self.execute('test', '--suite', 'all')
        report, = (self.work.work/'reports').glob('*.json')
        record = json.loads(report.read_text())
        self.assertEqual(record['status'], 'interrupted')
        self.assertEqual(record['checks'], ['desktop-startup'])
        self.assertEqual(record['current_check'], 'headless-remote')
        self.assertTrue((self.work.work/'tests'/report.stem).exists())

    def test_live_report_identifies_the_build_and_only_finished_checks(self):
        observations = []

        def check(root, name, flags, leases):
            path = self.work.work/'reports'/(root.parent.name+'.json')
            item = json.loads(path.read_text())
            self.assertEqual(item['status'], 'running')
            self.assertEqual(item['current_check'], name)
            self.assertEqual(item['checks'], observations)
            self.assertEqual(item['compositor_sha256'], 'built')
            self.assertTrue(item['head'] and item['source_sha256'])
            observations.append(name)

        with (patch.object(dev, 'provision'), patch.object(dev, 'build', return_value='built'),
              patch.object(dev, 'check', side_effect=check)):
            self.execute('test', '--suite', 'collaboration')
        path, = (self.work.work/'reports').glob('*.json')
        item = json.loads(path.read_text())
        self.assertEqual(item['status'], 'passed')
        self.assertEqual(item['checks'], ['desktop-handoff', 'viewer-tools', 'codex-collaboration', 'agent-desktop'])
        self.assertNotIn('current_check', item)

    def test_application_checks_keep_separate_logs_and_require_all_paste_results(self):
        cases = list(dev.cases('applications', self.base))
        self.assertEqual([name for name, _ in cases], ['gtk3-runtime', 'editor-mousepad',
                                                       'editor-featherpad', 'editor-code', 'shell-frame'])
        self.assertIn('--headless', cases[0][1])
        (self.root/'.local/venv/bin').mkdir(parents=True)
        (self.root/'.local/venv/bin/python').symlink_to(sys.executable)
        (self.root/'scripts').mkdir()
        script = self.root/'scripts/verify-editor-paste.py'
        self.assertEqual(cases[-1][1], [])
        for name, flags in cases[1:-1]:
            editor = name.removeprefix('editor-')
            self.assertEqual(flags, ['--editor', editor])
            log = self.root.parent/f'{name}.log'
            for result in ('text empty marked-empty', 'text empty marked-empty marked-text'):
                script.write_text(f"import sys\nprint('CI_EDITOR', sys.argv[2], '{result}')\n")
                if result == 'text empty marked-empty':
                    with self.assertRaises(RuntimeError):
                        dev.check(self.root, name, flags, ())
                    log.unlink()
                else:
                    dev.check(self.root, name, flags, ())
                    self.assertTrue(log.exists())

    def test_all_covers_hosted_scenarios_and_checks_success_markers(self):
        cases = list(dev.cases('all', self.base))
        self.assertEqual([name for name, _ in cases], ['desktop-startup', 'headless-remote',
                         'viewer-selection', 'launch-proxy', 'launch-token', 'chromium-paste-menu',
                         'desktop-handoff', 'viewer-tools', 'codex-collaboration', 'agent-desktop'])
        self.assertEqual(cases[-1][1], ['--hosted'])
        self.assertEqual(cases[4][1], ['--remote-input', '--headless', '--profile', 'release'])
        self.assertIn('--shortcut-smoke', cases[5][1])
        self.assertIn('--scale', cases[2][1])
        self.assertEqual(cases[2][1][cases[2][1].index('--scale')+1], '2')
        with patch.object(dev, 'scenarios', return_value=[]), self.assertRaises(RuntimeError):
            list(dev.cases('all', self.base))
        for name, marker in dev.COMPLETION.items():
            root = self.base/name/'source'
            (root/'.local/venv/bin').mkdir(parents=True)
            (root/'.local/venv/bin/python').symlink_to(sys.executable)
            (root/'scripts').mkdir()
            script = root/f'scripts/verify-{name}.py'
            for code in ('pass', f'print({marker.decode()!r}); raise SystemExit(1)'):
                script.write_text(code)
                with self.assertRaises(RuntimeError):
                    dev.check(root, name, [], ())
                (root.parent/f'{name}.log').unlink()
            script.write_text(f'print({marker.decode()!r})')
            dev.check(root, name, [], ())

    def test_agent_desktop_uses_the_same_final_marker_as_hosted_ci(self):
        root = self.base/'verification'/'source'
        (root/'.local/venv/bin').mkdir(parents=True)
        (root/'.local/venv/bin/python').symlink_to(sys.executable)
        (root/'scripts').mkdir()
        script = root/'scripts/verify-agent-desktop.py'
        marker = 'CI_AGENT_DESKTOP sessions windows handoff browser grants hosted'
        for line in (marker.removesuffix(' grants hosted'), marker + ' extra'):
            script.write_text(f'print({line!r})')
            with self.assertRaisesRegex(RuntimeError, 'no complete application result'):
                dev.check(root, 'agent-desktop', ['--hosted'], ())
            (root.parent/'agent-desktop.log').unlink()
        script.write_text(f'print({marker!r})')
        dev.check(root, 'agent-desktop', ['--hosted'], ())

    def test_lock_change_invalidates_runtime_and_donor_failure_never_publishes(self):
        with patch.object(dev_runtime, 'SDK_INPUTS', ('shell/Desktop.qml',)):
            before = dev_runtime.runtime_key(self.root)
            (self.root/'shell/Desktop.qml').write_text('changed')
            self.assertNotEqual(before, dev_runtime.runtime_key(self.root))
            with self.assertRaisesRegex(ValueError, '--bootstrap'):
                self.execute('setup')
            (self.root/'.local/venv/bin').mkdir(parents=True)
            (self.root/'.local/venv/bin/python').touch()
            self.execute('setup', '--if-available')
            self.assertIn('Source only', self.output.getvalue())
            self.assertFalse(any(p.is_dir() for p in (self.work.shared/'runtimes').iterdir()))
            self.assertEqual(list((self.root/'.local').iterdir()), [self.root/'.local/venv'])

    def test_package_lock_rejects_changed_archive_before_unpacking(self):
        (self.root/'dependencies').mkdir()
        (self.root/'dependencies/native-packages.sha256').write_text('0'*64 + '  ./lib.deb\n')
        (self.root/'lib.deb').write_text('not the original package')
        with self.assertRaisesRegex(ValueError, 'differs from lock'), patch.object(dev_runtime, 'run') as run:
            dev_runtime.packages(self.root, self.root, 'native', self.base/'out')
        run.assert_not_called()

    def test_interrupted_bootstrap_waits_for_workers_under_cache_lease(self):
        (private(self.root/'dependencies')/'qt-wayland-sources.sha256').touch()
        script = private(self.root/'scripts')/'bootstrap.sh'
        script.write_text('#!/bin/sh\n/usr/bin/python3 worker.py &\nwait\n')
        script.chmod(0o700)
        (self.root/'worker.py').write_text("""
import os, signal, time
from pathlib import Path
folder = Path(os.environ['TEST_MARKERS'])
if folder.name == 'compiler':
    os.setpgrp()  # Ninja runs each compiler in its own process group.
def stop(*_):
    (folder/'stopping').touch()
    while not (folder/'release').exists():
        time.sleep(.01)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop if folder.name == 'graceful' else signal.SIG_IGN)
(folder/'pid').write_text(str(os.getpid()))
(folder/'ready').touch()
signal.pause()
""")
        launch = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import dev, dev_runtime
dev.ROOT = Path.cwd()
dev_runtime.SDK_INPUTS = ('shell/Desktop.qml',)
raise SystemExit(dev.main())
"""
        for mode in ('graceful', 'stubborn', 'compiler'):
            with self.subTest(mode=mode):
                folder = private(self.base/mode)
                process = subprocess.Popen(
                    [sys.executable, '-B', '-c', launch, ROOT/'scripts', 'setup', '--bootstrap'],
                    cwd=self.root, stdout=subprocess.DEVNULL, env=dict(os.environ, TEST_MARKERS=str(folder)))
                worker = None
                try:
                    deadline = time.monotonic() + 10
                    while not (folder/'ready').exists() and time.monotonic() < deadline:
                        self.assertIsNone(process.poll())
                        time.sleep(.01)
                    self.assertTrue((folder/'ready').exists())
                    pid = int((folder/'pid').read_text())
                    worker = os.pidfd_open(pid)
                    exited = select.poll()
                    exited.register(worker, select.POLLIN)
                    process.terminate()
                    if mode == 'graceful':
                        while not (folder/'stopping').exists() and time.monotonic() < deadline:
                            self.assertIsNone(process.poll())
                            time.sleep(.01)
                        self.assertTrue((folder/'stopping').exists())
                        self.assertTrue(Path(f'/proc/{pid}/cwd').resolve(strict=True).is_dir())
                        with self.assertRaisesRegex(RuntimeError, 'Busy: cache.lock'):
                            self.execute('clean', '--shared')
                        process.send_signal(signal.SIGINT)
                        (folder/'release').touch()
                    self.assertEqual(process.wait(timeout=10), 130)
                    self.assertTrue(exited.poll(0), 'bootstrap worker outlived setup')
                    self.assertFalse(list(self.work.work.glob('setup-*')))
                    self.execute('clean', '--shared')
                finally:
                    if worker is not None:
                        with suppress(ProcessLookupError):
                            signal.pidfd_send_signal(worker, signal.SIGKILL)
                        os.close(worker)
                    if process.poll() is None:
                        process.kill()
                        process.wait()

    def test_build_command_preserves_exit_status_and_unrelated_children(self):
        other = subprocess.Popen(['sleep', '30'], start_new_session=True)
        try:
            dev_runtime.run(self.root, 'true')
            self.assertEqual(dev_runtime.run(self.root, 'false', check=False), 1)
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                dev_runtime.run(self.root, 'sh', '-c', 'exit 19')
            self.assertEqual(failure.exception.returncode, 19)
            self.assertIsNone(other.poll())
        finally:
            other.terminate()
            other.wait(timeout=5)

    def test_build_does_not_require_optional_procfs_children_files(self):
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError):
            self.assertEqual(dev_runtime.run(self.root, 'true'), 0)
            with subprocess.Popen(['sh', '-c', 'exit 7']) as other:
                os.waitid(os.P_PID, other.pid, os.WEXITED | os.WNOWAIT)
                self.assertEqual(dev_runtime.run(self.root, 'true'), 0)
                self.assertEqual(other.wait(), 7)

    def test_bootstrap_keeps_only_verified_qt_sources_even_on_failure(self):
        source = private(self.base/'donor')
        donor = private(source/'downloads')/'qt.tar'
        runtimes = private(self.work.shared/'runtimes')
        sha = hashlib.sha256(b'original').hexdigest()
        cached = runtimes/'qt-archives'/sha

        def attempt(name, data):
            root = private(self.base/name/'source')
            (private(root/'dependencies')/'qt-wayland-sources.sha256').write_text(f'{sha}  qt.tar\n')

            def fail(checkout, *args, env):
                self.assertIn('LUMA_QT_BUILD_JOBS', env)
                download = checkout/'.local/downloads/qt.tar'
                if data is None:
                    self.assertEqual(download.read_bytes(), b'original')
                else:
                    self.assertFalse(download.exists())
                    download.write_bytes(data)
                raise RuntimeError('interrupted')

            with patch.object(dev_runtime, 'run', fail), self.assertRaisesRegex(RuntimeError, 'interrupted'):
                dev_runtime.bootstrap_runtime(root, source, runtimes)

        donor.write_bytes(b'invalid')
        attempt('partial', b'partial')
        self.assertFalse(cached.exists())
        attempt('download', b'original')
        self.assertEqual(cached.read_bytes(), b'original')
        attempt('reuse', None)
        self.assertEqual(donor.read_bytes(), b'invalid')
        cached.write_bytes(b'invalid')
        donor.write_bytes(b'original')
        attempt('restore', None)
        self.assertEqual(cached.read_bytes(), b'original')

    def test_build_jobs_respect_cpu_affinity_and_smaller_local_limits(self):
        with patch.dict(os.environ, CARGO_BUILD_JOBS='8', LUMA_QT_BUILD_JOBS='6'):
            for cpus, expected in [(1, (1, 1)), (2, (1, 1)), (4, (3, 3)), (32, (8, 6))]:
                with patch.object(os, 'sched_getaffinity', return_value=set(range(cpus))):
                    env = dev_runtime.build_environment()
                    self.assertEqual((int(env['CARGO_BUILD_JOBS']), int(env['LUMA_QT_BUILD_JOBS'])), expected)
        with (patch.dict(os.environ, CARGO_BUILD_JOBS='1', LUMA_QT_BUILD_JOBS='2'),
              patch.object(os, 'sched_getaffinity', return_value=set(range(8)))):
            env = dev_runtime.build_environment()
            self.assertEqual((env['CARGO_BUILD_JOBS'], env['LUMA_QT_BUILD_JOBS']), ('1', '2'))
            self.assertNotIn('CARGO_BUILD_JOBS', dev_runtime.environment())
            self.assertNotIn('LUMA_QT_BUILD_JOBS', dev_runtime.environment())

    def test_environment_does_not_follow_another_checkout(self):
        with patch.dict(os.environ, LUMA_ENV_ROOT='/other', LUMA_ROOT='/other',
                        PATH='/other/.local/venv/bin:/usr/bin', CARGO_TARGET_DIR='/other/target',
                        PYTHONOPTIMIZE='2', LUMA_RELEASE_CARGO_CACHE='/other/cache', LUMA_VERIFIER_PID='123'):
            env = dev_runtime.environment()
        self.assertEqual(env['PATH'], '/usr/bin')
        for name in ('CARGO_TARGET_DIR', 'PYTHONOPTIMIZE', 'LUMA_RELEASE_CARGO_CACHE', 'LUMA_VERIFIER_PID'):
            self.assertNotIn(name, env)
