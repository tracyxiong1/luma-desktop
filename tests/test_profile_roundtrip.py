"""Isolated configuration handoff checks without a desktop or input method."""
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from appearance_rollback import APPEARANCE, merge, prepare
    from profile_record import read_private_json, write_private_json
    from profilectl import checkpoint
    from session_profile import SessionProfile
    import validation_profile_roundtrip as profiles


class ProfileRoundtripTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old, self.current = self.root/'old', self.root/'current'
        initial = profiles.seed(self.old, self.root)
        with closing(SessionProfile(self.old, existing=True)):
            write_private_json(self.old/'config/shortcuts.json', profiles.BINDINGS)
            self.saved = profiles.saved_config(self.old, initial, first=True)
        checkpoint(self.old, self.current)

    def inspect(self, directory):
        with closing(SessionProfile(directory, existing=True)):
            return profiles.saved_config(directory, self.saved['files'])

    def test_rollback_merges_only_appearance_and_preserves_the_old_source(self):
        self.assertEqual(self.saved, self.inspect(self.current))
        branch = self.root/'branch'
        original = (self.old/APPEARANCE).read_bytes()
        dark = read_private_json(self.old/APPEARANCE, 4096)
        write_private_json(self.current/APPEARANCE, dict(dark, dock_indicators=False))
        prepare(self.current, branch)
        self.assertEqual(self.saved, self.inspect(branch))
        write_private_json(branch/APPEARANCE, dict(dark, reduce_motion=True))
        other = dict(profiles.BINDINGS, show_desktop='k')
        write_private_json(branch/'config/shortcuts.json', other)
        self.assertEqual(merge(self.current, branch), ['reduce_motion'])
        self.assertEqual(read_private_json(self.current/APPEARANCE, 4096),
                         dict(dark, reduce_motion=True, dock_indicators=False))
        self.assertEqual(read_private_json(branch/'config/shortcuts.json', 512), other)
        self.assertEqual(self.saved, self.inspect(self.current))
        self.assertEqual(self.saved, self.inspect(self.old))
        self.assertEqual((self.old/APPEARANCE).read_bytes(), original)

    def test_rewrites_and_first_login_defaults_are_detected(self):
        for name in self.saved['files']:
            path = self.current/'config'/name
            original = path.read_bytes()
            path.write_bytes(original + b'\n')
            with self.subTest(name=name), self.assertRaises(AssertionError):
                self.inspect(self.current)
            path.write_bytes(original)
        write_private_json(self.current/'config/luma/qt-appmenu.json', dict(version=1, enabled=True))
        with self.assertRaises(AssertionError):
            self.inspect(self.current)
        with self.assertRaises(FileExistsError):
            profiles.seed(self.old, self.root)
        self.assertEqual(self.saved, self.inspect(self.old))

    def test_ime_formatting_and_reset_are_distinguished(self):
        path = self.current/'config/fcitx5/profile'
        path.write_text(profiles.IME.replace('\n[', '\n\n['))
        self.assertNotEqual(self.inspect(self.current)['ime_sha256'], self.saved['ime_sha256'])
        for key, value in [('T14', 'Default'), ('DefaultIM=pinyin', 'DefaultIM=keyboard-us'),
                           ('Name=keyboard-us', 'Name=keyboard-de'), ('Layout=\n', 'Layout=de\n')]:
            path.write_text(profiles.IME.replace(key, value))
            with self.subTest(key=key), self.assertRaises(AssertionError):
                self.inspect(self.current)
