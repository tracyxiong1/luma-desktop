"""Only the verified launcher's own Fcitx can leave during another desktop test."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from validation_remote import _transport as transport


class VerificationInputMethodTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.run = self.root / 'verification' / 'synthetic'
        self.parent, self.child = self.root / '230', self.root / '481'
        for path in self.run, self.parent, self.child:
            path.mkdir(parents=True)
        (self.child/'stat').write_text('481 (fcitx5) S 230\n')
        (self.parent/'cmdline').write_bytes(b'python3\0scripts/run-session.py\0--output-dir\0'
                                           + bytes(self.run) + b'\0--with-ime\0')
        (self.parent/'status').write_text('Name:\tpython3\nNStgid:\t230\t6\n')
        (self.child/'status').write_text('NStgid:\t481\t98\n')
        self.record(6, 98)

    def record(self, parent, child):
        (self.run/'session.json').write_text(json.dumps(dict(session_pid=parent, ime_pid=child)))

    def private(self):
        return transport.verification_input_method(481, {self.run.parent}, proc=self.root)

    def test_native_and_nested_pid_pairs(self):
        self.assertTrue(self.private())
        (self.parent/'status').write_text('NStgid:\t230\t15\t6\n')
        (self.child/'status').write_text('NStgid:\t481\t33\t98\n')
        self.assertTrue(self.private())
        (self.child/'status').unlink()
        self.assertFalse(self.private())
        self.record(230, 481)
        self.assertTrue(self.private())

    def test_mixed_depth_or_unverified_ids_stay_protected(self):
        for status in ('NStgid: 481 34 98', 'NStgid: 44 98', 'NStgid: 481 bad', 'NSpid: 481 98'):
            (self.child/'status').write_text(status)
            self.assertFalse(self.private(), status)
        (self.child/'status').write_text('NStgid: 481 98')
        for parent, child in ((230, 98), (6, 481), (7, 98), (6, 99), (None, 98), (6, '98')):
            self.record(parent, child)
            self.assertFalse(self.private(), (parent, child))

    def test_matching_ids_do_not_exempt_a_host_service_or_another_parent(self):
        self.assertFalse(transport.verification_input_method(481, {self.root/'other'}, proc=self.root))
        (self.parent/'cmdline').write_bytes(b'python3\0other.py\0--output-dir\0' + bytes(self.run))
        self.assertFalse(self.private())

    def test_new_options_require_a_matching_manifest_during_startup(self):
        manifest = self.run/'session.json'
        (self.child/'cmdline').write_bytes(b'fcitx5\0-D\0--variant\0')
        for child in (98, 99):
            manifest.unlink()
            with patch.object(transport.time, 'sleep', side_effect=lambda _: self.record(6, child)):
                self.assertEqual(self.private(), child == 98)
        manifest.unlink()
        with patch.object(transport.time, 'monotonic', side_effect=[0, 3]):
            self.assertFalse(self.private())
