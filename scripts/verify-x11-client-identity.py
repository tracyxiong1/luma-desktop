#!/usr/bin/env python3
"""Non-GUI checks for the worker XRes helper's failure/correlation boundary."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import x11_client_identity as identity


class IdentityBoundaryChecks(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='luma-xres-helper-')
        self.authority = Path(self.directory.name) / 'Xauthority'
        self.authority.write_bytes(b'no-live-server-credentials')
        self.authority.chmod(0o600)
        self.arguments = dict(display=':65535', xauthority=str(self.authority), window_id=0x200001,
                              window_generation='17', xwayland_generation='2', challenge='23')

    def tearDown(self):
        self.directory.cleanup()

    def proof(self):
        return dict(ok=True, **{k: self.arguments[k] for k in identity._BINDING_FIELDS},
                    pid=os.getpid(), start_ticks=identity._process_start_ticks(os.getpid()),
                    client_resource_base=0x200000, connection_nonce='a' * 32,
                    xres_version=[1, 2], destroy_observed=False)

    def test_dead_or_zero_pid_never_produces_identity(self):
        child = subprocess.Popen(['/bin/true'])
        child.wait()
        for pid in (0, -1, True, child.pid):
            with self.subTest(pid=pid), self.assertRaises(identity.X11IdentityError):
                identity._process_start_ticks(pid)

    def test_live_process_start_identity(self):
        expected = Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19]
        self.assertEqual(identity._process_start_ticks(os.getpid()), expected)

    def test_requests_require_explicit_local_private_display_identity(self):
        invalid = [('display', ''), ('display', 'localhost:1'), ('display', 'unix:1'),
                   ('window_id', 0), ('window_id', True), ('window_id', 1 << 32),
                   ('window_generation', '01'), ('window_generation', '0'),
                   ('xwayland_generation', str(1 << 64)), ('challenge', ''),
                   ('challenge', 'a\nb')]
        with patch.object(identity.subprocess, 'run') as spawned:
            for field, value in invalid:
                with self.subTest(field=field, value=value), self.assertRaises(identity.X11IdentityError):
                    identity.query_x11_client_identity(**dict(self.arguments, **{field: value}))
            spawned.assert_not_called()

    def test_public_authority_is_rejected_before_connecting(self):
        self.authority.chmod(0o644)
        with patch.object(identity.subprocess, 'run') as spawned:
            with self.assertRaisesRegex(identity.X11IdentityError, 'nonprivate_xauthority'):
                identity.query_x11_client_identity(**self.arguments)
            spawned.assert_not_called()

    def test_late_other_generation_or_challenge_reply_is_rejected(self):
        for field in identity._BINDING_FIELDS:
            reply = self.proof()
            reply[field] = 0x400001 if field == 'window_id' else '99'
            with self.subTest(field=field), self.assertRaisesRegex(identity.X11IdentityError, 'helper_binding_mismatch'):
                identity._validate_reply(self.arguments, reply)

    def test_no_zero_pid_or_mismatched_start_fallback(self):
        for field, value in [('pid', 0), ('pid', -1), ('start_ticks', '1'), ('client_resource_base', 0)]:
            with self.subTest(field=field), self.assertRaises(identity.X11IdentityError):
                identity._validate_reply(self.arguments, dict(self.proof(), **{field: value}))

    def test_destroy_observation_rejects_otherwise_matching_reply(self):
        with self.assertRaisesRegex(identity.X11IdentityError, 'window_destroyed_during_query'):
            identity._validate_reply(self.arguments, dict(self.proof(), destroy_observed=True))

    def test_old_or_missing_xres_pid_capability_is_rejected(self):
        for version in (None, [1, 1], [0, 0], ['1', '2']):
            with self.subTest(version=version), self.assertRaises(identity.X11IdentityError):
                identity._validate_reply(self.arguments, dict(self.proof(), xres_version=version))

    def test_child_environment_does_not_mutate_worker_or_inherit_loader_hooks(self):
        before = dict(os.environ)
        result = subprocess.CompletedProcess([], 0, json.dumps(self.proof()), '')
        with patch.object(identity.subprocess, 'run', return_value=result) as spawned:
            identity.query_x11_client_identity(**self.arguments)
        args, kwargs = spawned.call_args
        self.assertIn('-I', args[0])
        self.assertEqual(kwargs['env'], {'XAUTHORITY': str(self.authority), 'LC_ALL': 'C', 'PATH': os.defpath})
        self.assertTrue(kwargs['close_fds'])
        self.assertEqual(dict(os.environ), before)

    def test_timeout_and_fatal_xlib_exit_are_failures(self):
        with patch.object(identity.subprocess, 'run', side_effect=subprocess.TimeoutExpired('helper', 2)):
            with self.assertRaisesRegex(identity.X11IdentityError, 'query_timeout'):
                identity.query_x11_client_identity(**self.arguments)
        with patch.object(identity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', '')):
            with self.assertRaisesRegex(identity.X11IdentityError, 'helper_process_failed'):
                identity.query_x11_client_identity(**self.arguments)

    def test_matching_reply_is_correlation_not_new_authority(self):
        original = self.proof()
        self.assertEqual(identity._validate_reply(self.arguments, original), original)


if __name__ == '__main__':
    unittest.main(verbosity=2)
