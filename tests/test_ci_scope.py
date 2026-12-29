from pathlib import Path
import runpy
import unittest

select = runpy.run_path(str(Path(__file__).resolve().parents[1] / '.github/ci/select-suite.py'))['select']
MAIN = 'refs/heads/main'


class ScopeTest(unittest.TestCase):
    def test_docs_only(self):
        for event in ('push', 'pull_request'):
            self.assertEqual(select(event, MAIN, ['README.md', 'docs/decisions/test.md']), 'docs')
            for code in ('docs/images/desktop.png', 'docs/tool.py', 'scripts/old.py', 'other.md',
                         'shell/new\nfile.py', 'tests/fixtures/control-v1.json', 'remote/viewer.js'):
                self.assertEqual(select(event, MAIN, ['docs/new.md', code]), 'smoke')

    def test_workflow_changes(self):
        for path in ('.github/workflows/ci.yml', 'scripts/ci_desktop.py', 'scripts/verify-viewer-selection.py'):
            self.assertEqual(select('push', MAIN, [path]), 'full')
            self.assertEqual(select('pull_request', 'refs/pull/42/merge', [path]), 'smoke')

    def test_full_coverage_without_a_normal_diff(self):
        docs = ['docs/guide.md']
        for event in ('workflow_dispatch', 'schedule'):
            self.assertEqual(select(event, MAIN, docs), 'full')
        self.assertEqual(select('push', 'refs/tags/v1.0', docs), 'full')
        self.assertEqual(select('push', MAIN, docs, forced=True), 'full')
        self.assertEqual(select('push', MAIN, []), 'full')
