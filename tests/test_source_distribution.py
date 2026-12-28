from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from check_source import MANIFEST, REQUIRED, check, materials


class SourceDistribution(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c',
                                        'user.email=test@example.invalid', *args], cwd=self.root)

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        self.git('add', '--force', name)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.git('init', '-q')
        names = REQUIRED | {'docs/images/desktop.png', '.env.example'}
        for name in names:
            self.write(name, b'example')
        self.write(MANIFEST, ''.join(materials(self.root, names)).encode())
        self.git('commit', '--no-gpg-sign', '-qm', 'initial')
        self.assertEqual(self.problems(), [])

    def problems(self):
        return list(check(self.root, set(self.git('ls-files').decode().splitlines())))

    def test_deleted_files_in_a_merged_branch(self):
        base = self.git('branch', '--show-current').decode().strip()
        self.git('checkout', '-qb', 'other')
        name = '.local/session/remote-url'
        self.write(name, b'example')
        self.git('commit', '--no-gpg-sign', '-qm', 'local file')
        self.git('rm', '-q', name)
        self.git('commit', '--no-gpg-sign', '-qm', 'remove local file')
        self.git('checkout', '-q', base)
        self.git('merge', '--no-ff', '--no-gpg-sign', '-qm', 'merge', 'other')
        self.assertIn(name, '\n'.join(self.problems()))

    def test_uncommitted_private_path(self):
        for name in ('docs/verification/sample.json', '.env.local', 'AGENTS.md'):
            self.write(name, b'example')
            self.assertIn(name, '\n'.join(self.problems()))

    def test_modified_artwork_new_font_and_removed_notice(self):
        self.write('docs/images/desktop.png', b'new screenshot')
        self.write('ui/typeface.ttf', b'test fixture')
        self.git('rm', '-q', 'licenses/Smithay-MIT.txt')
        result = '\n'.join(self.problems())
        for name in ('docs/images/desktop.png', 'ui/typeface.ttf', 'licenses/Smithay-MIT.txt'):
            self.assertIn(name, result)
