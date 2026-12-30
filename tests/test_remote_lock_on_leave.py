"""Check lock-on-leave startup without a desktop or access to PAM."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import cli


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
POLICY = '--remote-lock-on-leave'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    launch = runpy.run_path(str(SCRIPTS / 'run-session.py'))['main']


class RemoteLockOnLeaveTests(unittest.TestCase):
    def desktop(self, *options):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(['desktop', '--dry-run', *options]), 0)
        return shlex.split(out.getvalue())

    def test_desktop_requires_explicit_policy_and_locker(self):
        self.assertNotIn(POLICY, self.desktop())
        self.assertNotIn(POLICY, self.desktop('--with-lock-screen'))
        self.assertEqual(self.desktop('--with-lock-screen', POLICY)[-2:], ['--with-lock-screen', POLICY])
        self.assertEqual(self.desktop('--session-locker', 'test locker', POLICY)[-3:],
                         ['--session-locker', str(Path('test locker').absolute()), POLICY])
        with redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit):
            self.desktop(POLICY)
        self.assertIn('requires --with-lock-screen or --session-locker', err.getvalue())

    def reject(self, reason, *options):
        with (patch.object(sys, 'argv', ['run-session.py', '--terminal-backend', 'foot', POLICY, *options]),
              patch.dict(os.environ, LUMA_SESSION_LOCKER='ignored'),
              redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit) as failure):
            launch()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn(reason, err.getvalue())

    def test_launcher_refuses_local_or_unconfigured_sessions(self):
        with TemporaryDirectory() as tmp, patch.dict(launch.__globals__, ROOT=Path(tmp)):
            self.reject('requires --with-remote or --direct-desktop', '--headless', '--with-lock-screen')
            for mode in ('--with-remote', '--direct-desktop'):
                self.reject('requires --with-lock-screen or --session-locker', mode)
            self.reject('--session-locker must be an executable file', '--direct-desktop', '--session-locker', tmp)

    def test_builtin_locker_must_pass_preflight(self):
        with TemporaryDirectory() as tmp, patch.dict(launch.__globals__, ROOT=Path(tmp)):
            locker = Path(tmp) / '.local/session-lock/luma-lock'
            locker.parent.mkdir(parents=True)
            locker.touch(mode=0o700)
            failed = subprocess.CompletedProcess([], 1, stderr='PAM configuration missing')
            with patch('subprocess.run', return_value=failed) as check:
                self.reject(failed.stderr, '--direct-desktop', '--with-lock-screen')
            check.assert_called_once_with([locker, '--check'], capture_output=True, text=True)
