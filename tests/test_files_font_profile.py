"""Only a managed, unmodified Files command inherits the session font record."""
from dataclasses import replace
import fcntl
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_service import ApplicationService, LaunchSlot, FOLDER_HANDLER
    from font_profile import (FILES_FONTS_ENV, files_profile_hint, read_verified_profile,
                              take_files_profile, verified_profile_fd)


class FilesFontProfile(unittest.TestCase):
    def setUp(self):
        self.slot = LaunchSlot(FOLDER_HANDLER, 'instance', 'Files', argv=('/usr/bin/env', 'python', 'files/main.py'))
        self.worker = ApplicationService.__new__(ApplicationService)
        self.fd = os.memfd_create('test-font-profile', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, self.fd)
        self.worker.files_fonts = self.slot.argv, b'{"test": 1}'

    def test_match_the_command_not_only_the_id(self):
        env = {}
        for change in (dict(desktop_id='other.desktop'), dict(argv=('/usr/bin/false',)),
                       dict(argv=(*self.slot.argv, '--new-window')), dict(desktop_action='NewWindow'),
                       dict(content=object()), dict(portal_sequence=1)):
            record = self.worker.files_font_record(replace(self.slot, **change))
            with verified_profile_fd(record, files_environment=env) as fd:
                self.assertIsNone(fd)
                self.assertNotIn(FILES_FONTS_ENV, env)
        with verified_profile_fd(self.worker.files_font_record(self.slot), files_environment=env) as fd:
            self.assertEqual(env[FILES_FONTS_ENV], files_profile_hint(fd))
        self.worker.files_fonts = None
        self.assertIsNone(self.worker.files_font_record(self.slot))

    def test_launch_failure_and_environment_reuse_leave_no_stale_hint(self):
        env = {FILES_FONTS_ENV: 'stale'}
        with verified_profile_fd(None, files_environment=env) as fd:
            self.assertIsNone(fd)
            self.assertNotIn(FILES_FONTS_ENV, env)
        with self.assertRaisesRegex(RuntimeError, 'launch failed'):
            with verified_profile_fd(self.worker.files_font_record(self.slot), files_environment=env) as fd:
                self.assertEqual(env[FILES_FONTS_ENV], files_profile_hint(fd))
                raise RuntimeError('launch failed')
        self.assertNotIn(FILES_FONTS_ENV, env)
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_overlapping_launches_close_only_their_own_descriptors(self):
        record = self.worker.files_font_record(self.slot)
        with verified_profile_fd(record) as first:
            self.assertFalse(os.get_inheritable(first))
            with self.assertRaisesRegex(OSError, 'exec failed'):
                with verified_profile_fd(record) as second:
                    self.assertNotEqual(first, second)
                    self.assertNotEqual(os.fstat(first).st_ino, os.fstat(second).st_ino)
                    raise OSError('exec failed')
            with self.assertRaises(OSError):
                os.fstat(second)
            child = os.dup(first)
        with self.assertRaises(OSError):
            os.fstat(first)
        self.assertEqual(read_verified_profile(child), {'test': 1})

    def test_sealing_failure_falls_back_and_does_not_leak(self):
        pending = os.dup(self.fd)
        with patch('os.memfd_create', return_value=pending), patch('fcntl.fcntl', side_effect=OSError):
            with verified_profile_fd(self.worker.files_font_record(self.slot)) as fd:
                self.assertIsNone(fd)
                with self.assertRaises(OSError):
                    os.fstat(pending)
        os.fstat(self.fd)

    def test_invalid_hint_does_not_close_unrelated_fds(self):
        env = {'LUMA_APPLICATION_INSTANCE': self.slot.instance}
        env[FILES_FONTS_ENV] = files_profile_hint(self.fd)
        value = env[FILES_FONTS_ENV]
        with patch.dict(os.environ, env, clear=True):
            # A newly opened, non-inheritable descriptor is not ours.
            self.assertIsNone(take_files_profile())
            os.set_inheritable(self.fd, True)
            for invalid in ('', '3', '2:0:0', 'a:b:c', '99999999999999999999:0:0', value + '0'):
                os.environ[FILES_FONTS_ENV] = invalid
                self.assertIsNone(take_files_profile())
                self.assertNotIn(FILES_FONTS_ENV, os.environ)
                os.fstat(self.fd)
            del os.environ['LUMA_APPLICATION_INSTANCE']
            os.environ[FILES_FONTS_ENV] = value
            self.assertIsNone(take_files_profile())
            os.fstat(self.fd)

    def test_only_sealed_records_are_used_and_each_child_closes_its_copy(self):
        os.write(self.fd, b'{"test": 1}')
        for index in range(3):
            if index == 1:
                fcntl.fcntl(self.fd, fcntl.F_ADD_SEALS,
                            fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
            env = {'LUMA_APPLICATION_INSTANCE': self.slot.instance}
            child = os.dup(self.fd)
            os.set_inheritable(child, True)
            env[FILES_FONTS_ENV] = files_profile_hint(child)
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(take_files_profile(), {'test': 1} if index else None)
                self.assertNotIn(FILES_FONTS_ENV, os.environ)
            with self.assertRaises(OSError):
                os.fstat(child)
            os.fstat(self.fd)
