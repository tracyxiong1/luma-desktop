from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import releasectl


class ReleaseSourceArchiveTests(unittest.TestCase):
    def test_stage_source_omits_machine_evidence_only_below_verification(self):
        included = (
            'docs/verification/guide.md',
            'docs/verification/images/preview.png',
            'docs/progress/status.json',
            'dependencies/runtime.json',
            'tests/fixtures/data.jsonl',
            'tests/fixtures/report.gz',
            'tests/fixtures/payload.xz',
        )
        excluded = (
            'docs/verification/run.json',
            'docs/verification/raw/samples.jsonl',
            'docs/verification/run.json.gz',
            'docs/verification/raw/runtime.xz',
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, destination = root/'repo', root/'staging'
            repo.mkdir()
            destination.mkdir()
            subprocess.run(['git', 'init', '--quiet'], cwd=repo, check=True)
            for name in included + excluded:
                path = repo/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            subprocess.run(['git', 'add', '--', '.'], cwd=repo, check=True)
            subprocess.run(
                ['git', '-c', 'user.name=Release Test', '-c', 'user.email=release@example.test',
                 '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                 'commit', '--quiet', '-m', 'Add release archive fixtures'], cwd=repo, check=True,
            )
            with patch.object(releasectl, 'ROOT', repo):
                releasectl.archive_revision('HEAD', destination, releasectl.BundleWork())
            archived = {str(path.relative_to(destination)) for path in destination.rglob('*') if path.is_file()}
            self.assertEqual(archived, set(included))
            for name in included + excluded:
                self.assertEqual((repo/name).read_text(), name)
