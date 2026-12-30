"""Local viewer access password provisioning and gateway policy."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from harness import cli
from scripts import remote_password as login


class RemotePasswordTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.path = self.home / 'access.json'
        self.password = secrets.token_urlsafe(20) + '私有'

    def save(self):
        with patch('getpass.getpass', return_value=self.password):
            login.set_password(self.path)

    def test_private_verifier_rotation_and_explicit_opt_in(self):
        output = StringIO()
        with (patch.dict(os.environ, HOME=str(self.home)), redirect_stdout(output),
              patch('getpass.getpass', return_value=self.password)):
            self.assertEqual(cli.main(['password', 'set']), 0)
            self.path = login.default_path()
            self.assertEqual(cli.main(['desktop', '--password', '--remote-port', '18442', '--dry-run']), 0)
        self.assertIn('--remote-password-file ' + str(self.path), output.getvalue())
        self.assertIn('--remote-port 18442', output.getvalue())
        self.assertNotIn(self.password, output.getvalue())
        self.assertNotIn(self.password, self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        now = 0
        gate = login.PasswordLogin(self.path, lambda: now)
        self.assertEqual(gate.verify(self.password), 200)
        self.assertEqual(gate.verify(self.password[:-1]), 403)
        now += 2
        self.assertFalse(gate.changed())
        self.save()
        now += 2
        self.assertTrue(gate.changed())

    def test_no_replacement_after_errors(self):
        for prompts in (['short'], [' ' * 15], [self.password, 'different']):
            with patch('getpass.getpass', side_effect=prompts), self.assertRaises(ValueError):
                login.set_password(self.path)
            self.assertFalse(self.path.exists())
        self.path.write_text('other data')
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(self.path.read_text(), 'other data')

    def test_cli_never_falls_back_to_reading_visible_input(self):
        cli_path = Path(__file__).resolve().parents[1] / 'luma'
        result = subprocess.run([cli_path, 'password', 'set', '--file', self.path],
                                input=(self.password + '\n') * 2, capture_output=True, text=True,
                                start_new_session=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('interactive terminal', result.stderr)
        self.assertNotIn(self.password, result.stdout + result.stderr)
        self.assertFalse(self.path.exists())

    def test_password_stays_opt_in_even_with_a_configured_default(self):
        output = StringIO()
        with patch.dict(os.environ, HOME=str(self.home)), redirect_stdout(output):
            self.path = login.default_path()
            self.save()
            self.assertEqual(cli.main(['desktop', '--dry-run']), 0)
            self.assertNotIn('--remote-password-file', output.getvalue())
            self.assertNotIn(str(self.path), output.getvalue())
            for options in (['--password', '--password-file', str(self.path)],
                            ['--password', '--installed-bundle', 'store', 'name'],
                            ['--remote-port', '0'], ['--remote-port', '65536']):
                with self.subTest(options=options), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    cli.main(['desktop', '--dry-run', *options])

    def test_forbid_public_or_linked_records(self):
        self.save()
        gate = login.PasswordLogin(self.path, lambda: 0)
        link = self.home/'link'
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            login.read_record(link)
        self.path.chmod(0o644)
        gate.next_check = 0
        self.assertTrue(gate.changed())
        with self.assertRaises(ValueError):
            login.read_record(self.path)

    def test_throttle_and_single_verification_slot(self):
        now = 0
        with patch.object(login, 'read_record', return_value=(b'salt', b'ok')):
            gate = login.PasswordLogin(self.path, lambda: now)
        with patch.object(login, 'derive', return_value=b'no') as derive:
            with gate.lock:
                self.assertEqual(gate.verify(self.password), 429)
            for invalid in (None, True, {}, [], '', 'x'*129):
                self.assertEqual(gate.verify(invalid), 403)
            derive.assert_not_called()
            for _ in range(3):
                self.assertEqual(gate.verify(self.password), 403)
            self.assertEqual(gate.verify(self.password), 429)
            self.assertEqual(derive.call_count, 3)
            now += 2
            derive.return_value = b'ok'
            self.assertEqual(gate.verify(self.password), 200)
            self.assertEqual(gate.failures, 0)
