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

    def test_whole_change_checks_patches_and_tracked_local_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)
            git('init', '-q')
            (root/'.gitignore').write_bytes((Path(__file__).resolve().parents[1]/'.gitignore').read_bytes())
            patch = root/'old.patch'
            patch.write_text('previous')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                'commit', '--no-gpg-sign', '-m', 'base')
            patch.rename(root/'new.patch')
            git('add', '-A')
            self.assertIn('new.patch', str(list(check(root, 'HEAD'))))
            (root/'new.patch').unlink()
            for name in ('.local/session/remote-url', 'target/debug/app', '.env.local',
                         'docs/verification/raw/samples.jsonl', 'docs/progress/status.md'):
                with self.subTest(path=name):
                    local = root/name
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_text('test')
                    git('add', '-A')
                    self.assertEqual(list(check(root, 'HEAD')), [])
                    git('add', '-f', name)
                    issues = list(check(root, 'HEAD'))
                    self.assertEqual(len(issues), 1)
                    self.assertIn(name, issues[0])
                    git('rm', '--cached', name)
            for name in ('.env.example', 'docs/images/desktop.png', 'docs/guide.md'):
                public = root/name
                public.parent.mkdir(parents=True, exist_ok=True)
                public.write_text('test')
                git('add', name)
            self.assertEqual(list(check(root, 'HEAD')), [])
