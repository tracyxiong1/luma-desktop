from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from check_changes import check, errors, protocol_errors


PROTOCOL = b"""<protocol name="desktop">
  <interface name="panel" version="2">
    <enum name="status"><entry name="pending" value="1"/></enum>
    <request name="open"><arg name="window" type="uint"/></request>
    <event name="ready"/>
    <request name="close" since="2"/>
  </interface>
</protocol>"""


class ArchitectureChecks(unittest.TestCase):
    def test_accept_documentation_and_versioned_additions(self):
        after = PROTOCOL.replace(b'version="2"', b'version="3"').replace(
            b'</interface>', b'<event name="removed" since="3"/></interface>').replace(
            b'<enum ', b'<description summary="Overview"/> <enum ')
        self.assertEqual(list(protocol_errors(PROTOCOL, after)), [])

    def test_reject_wire_drift(self):
        for old, new in [(b'type="uint"', b'type="int"'), (b'value="1"', b'value="2"'),
                         (b'<event name="ready"/>', b''), (b'version="2"', b'version="1"'),
                         (b'name="panel"', b'name="other"'),
                         (b'<request name="open">', b'<request name="hide"/><request name="open">'),
                         (b'</interface>', b'<event name="removed"/></interface>')]:
            with self.subTest(old=old, new=new):
                self.assertTrue(list(protocol_errors(PROTOCOL, PROTOCOL.replace(old, new))))

    def test_runtime_import_paths_can_shrink(self):
        path = Path('shell/main.py')
        old = b'sys.path.insert(0, scripts)\n'
        self.assertFalse(list(errors(path, old, b'# old setup\n' + old)))
        self.assertFalse(list(errors(path, old, b'print(sys.path[0])')))
        for addition in (old, b'sys.path.append(root)', b'sys.path += [root]', b'sys.path[:] = [root]'):
            self.assertTrue(list(errors(path, old, old + addition)))
        self.assertFalse(list(errors(Path('scripts/verify-shell.py'), None, old)))

    def test_whole_change_checks_patch_and_evidence_from_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)
            git('init', '-q')
            patch = root/'old.patch'
            patch.write_text('previous')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                'commit', '--no-gpg-sign', '-m', 'base')
            patch.rename(root/'new.patch')
            note = root/'docs/verification/browser.md'
            note.parent.mkdir(parents=True)
            note.write_text('verification')
            index = root/'HANDOFF.md'
            index.write_text('[unrelated](docs/verification/old-browser.md)')
            git('add', '-A')
            issues = list(check(root, 'HEAD'))
            self.assertEqual(len(issues), 2)
            self.assertIn('new.patch', str(issues))
            self.assertIn('browser.md', str(issues))
            (root/'new.patch').unlink()
            index.write_text('[report](docs/verification/browser.md#details)')
            self.assertEqual(list(check(root, 'HEAD')), [])
            history = root/'docs/progress/handoff-through-2026-12-25.md'
            history.parent.mkdir()
            history.write_text('[report](../verification/browser.md)')
            git('add', str(history.relative_to(root)))
            index.write_text('No link to the archive')
            self.assertEqual(len(list(check(root, 'HEAD'))), 1)
            index.write_text(f'[history](docs/progress/{history.name})')
            self.assertEqual(list(check(root, 'HEAD')), [])
            history.write_text('[other](../verification/old-browser.md)')
            self.assertEqual(len(list(check(root, 'HEAD'))), 1)
