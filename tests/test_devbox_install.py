"""Exercise the real release store and the publisher without uploading anything."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))

import devbox_launcher as launcher
import package_devbox as package
from releasectl import BUNDLE_SCHEMA, Releases, fingerprint, remove_worktree

VERSION = 'v0.1.0-preview.1'
NEXT = 'v0.1.0-beta.1'


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='luma user '))
        self.addCleanup(remove_worktree, self.root)
        self.releases = Releases(self.root/'desktop')
        self.command = self.root/'bin/luma'

    def build(self, name):
        assets = self.root/name
        assets.mkdir()
        builder = Releases(self.root/'builder')
        candidate = builder.versions/name
        for filename in ('target/release/luma-compositor', '.local/remote/headless-capture'):
            path = candidate/filename
            path.parent.mkdir(parents=True)
            path.write_text(name)
            path.chmod(0o755)
        remote = dict(capture='headless', headless_capture_sha256=package.digest(path))
        (candidate/'bundle.json').write_text(json.dumps(dict(
            schema=BUNDLE_SCHEMA, name=name, commit='a'*40, profile='release',
            remote=remote, payload=fingerprint(candidate, seal=True))))
        (candidate/'bundle.json').chmod(0o444)
        builder.export(name, assets/package.ARCHIVE)
        package.write_launcher(assets)
        package.write_installer(assets, name)
        return assets

    def install(self, assets):
        archive = assets/package.ARCHIVE
        launcher.install(self.releases, self.command, assets/package.LAUNCHER,
                         archive, package.digest(archive), assets.name)

    def test_launcher_pins_assets_and_preserves_active_session_on_upgrade_and_rollback(self):
        first = self.build(VERSION)
        with ZipFile(first/package.LAUNCHER) as archive:
            self.assertEqual(set(archive.namelist()), {'__main__.py', *package.LAUNCHER_MODULES})
        script = (first/package.INSTALLER).read_text()
        self.assertIn(VERSION, script)
        for asset in (package.LAUNCHER, package.ARCHIVE):
            self.assertIn(package.digest(first/asset), script)
        self.install(first)
        with self.releases.use_bundle(None) as (selected, root, manifest, lease):
            self.assertEqual(selected, VERSION)
            before = root.stat().st_ino
            second = self.build(NEXT)
            self.install(second)
            self.install(second)
            self.assertEqual(self.releases.state()['active'], NEXT)
            self.assertEqual(self.releases.state()['previous'], VERSION)
            self.assertEqual(root.stat().st_ino, before)
            self.assertTrue(os.fstat(lease))
            self.assertEqual(self.releases.select(None)['active'], VERSION)
            self.assertEqual(self.releases.validate(VERSION)[1], manifest)
        self.assertTrue(self.command.is_symlink())
        self.assertEqual(self.command.read_bytes(), (second/package.LAUNCHER).read_bytes())

    def test_protect_unrelated_command_and_previous_launcher_on_failure(self):
        first = self.build(VERSION)
        self.command.parent.mkdir()
        self.command.write_text('unrelated')
        with self.assertRaises(FileExistsError):
            self.install(first)
        self.assertEqual(self.command.read_text(), 'unrelated')
        self.command.unlink()
        self.install(first)
        previous = self.command.stat().st_ino
        second = self.build(NEXT)
        with patch.object(self.releases, 'select', side_effect=OSError('selection failed')):
            with self.assertRaisesRegex(OSError, 'selection failed'):
                self.install(second)
        self.assertEqual(self.command.stat().st_ino, previous)
        self.assertEqual(self.releases.state()['active'], VERSION)

    def test_invalid_version_or_changed_payload_cannot_be_selected(self):
        assets = self.build(VERSION)
        with self.assertRaises(ValueError):
            package.write_installer(assets, 'v01.0.0')
        payload = assets/package.ARCHIVE
        expected = package.digest(payload)
        with payload.open('ab') as destination:
            destination.write(b'corruption')
        with self.assertRaises(ValueError):
            launcher.install(self.releases, self.command, assets/package.LAUNCHER, payload, expected, VERSION)
        self.assertFalse(os.path.lexists(self.command))
        self.assertIsNone(self.releases.state()['active'])


class PublisherTest(unittest.TestCase):
    def test_write_access_only_after_successful_upstream_tag_gate(self):
        ci = (ROOT/'.github/workflows/ci.yml').read_text()
        before, publisher = ci.split('\n  publish-devbox:\n')
        self.assertNotIn('contents: write', before)
        self.assertIn('needs: [source, devbox, baseline]', publisher)
        for check in ("github.repository == 'tracyxiong1/luma-desktop'", "github.event_name == 'push'",
                      "github.ref_type == 'tag'", "needs.source.outputs.suite == 'full'",
                      "needs.devbox.result == 'success'", "needs.baseline.result == 'success'"):
            self.assertIn(check, publisher)
        workflow = (ROOT/'.github/workflows/publish-devbox.yml').read_text()
        self.assertNotIn('checkout@', workflow)
        self.assertNotIn('secrets.', workflow)
        script = textwrap.dedent(workflow.split('run: |\n')[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = root/'gh'
            stub.write_text("""#!/bin/bash
set -eu
case "$1 $2" in
  api*/git/ref/tags/v0.1.0-preview.1) echo "$OLD_SHA" ;;
  api*/git/ref/tags/*) echo "$TAG_SHA" ;;
  api*/releases/tags/*) echo "$PRERELEASE" ;;
  api*/releases[?]*) echo "$LAST" ;;
  api*/compare/*) echo "$MERGE_BASE" ;;
  'run download') test "$3" = "$GITHUB_RUN_ID" ;;
  'release create') printf '%s\\n' "$@" >published ;;
  *) exit 1 ;;
esac
""")
            stub.chmod(0o755)
            assets = ['install.sh', 'luma.pyz', 'luma-linux-x86_64.tar.gz', 'luma-sources.tar']
            files = root/'assets'
            files.mkdir()
            for path in assets:
                (files/path).write_text(path)
            sums = files/'SHA256SUMS'
            sums.write_text(''.join(f'{hashlib.sha256(p.encode()).hexdigest()}  {p}\n' for p in assets))
            notes = root/'changes.md'
            notes.write_text('### 新增\n\n- Keep $(touch unexpected) literal.\n')
            sha = 'a'*40
            env = dict(PATH=f'{root}:/usr/bin:/bin', TAG_SHA=sha, MERGE_BASE=sha,
                       OLD_SHA='3bb88b6b43526d34dd11ce7ad65a4c2b958b1c95',
                       GITHUB_SHA=sha, GITHUB_REF_NAME=NEXT, GITHUB_REPOSITORY='owner/project',
                       PREVIOUS=VERSION, LAST=VERSION, PRERELEASE='true', NOTES=package.digest(notes),
                       RUNNER_TEMP=directory, GITHUB_RUN_ID='79', ASSET_NAME='devbox-79-1',
                       CHECKSUMS=package.digest(sums))

            def publish(**changes):
                result = subprocess.run(['bash', '-c', script], cwd=root, env=env | changes,
                                        capture_output=True, timeout=5)
                return result.returncode == 0

            for change in (dict(TAG_SHA='b'*40), dict(MERGE_BASE='b'*40), dict(CHECKSUMS='0'*64),
                           dict(GITHUB_REF_NAME='v1.0.0'), dict(ASSET_NAME='devbox-78-1'),
                           dict(LAST='no releases', OLD_SHA='b'*40), dict(LAST='no releases', GITHUB_REF_NAME='v0.1.0-beta.2'),
                           dict(LAST='no releases', PREVIOUS=NEXT, GITHUB_REF_NAME='v0.1.0-rc.1'),
                           dict(LAST='no releases', PREVIOUS='v0.1.0-rc.1', GITHUB_REF_NAME='v0.1.0'), dict(LAST=''),
                           dict(NOTES='0'*64), dict(LAST='v0.1.0-rc.1'), dict(GITHUB_REF_NAME=VERSION),
                           dict(GITHUB_REF_NAME='v0.1.0-beta.0'), dict(GITHUB_REF_NAME='v0.1.0-rc.01'),
                           dict(GITHUB_REF_NAME='v0.1.0', PREVIOUS='v0.1.0-rc.2', LAST='v0.1.0-rc.2',
                                PRERELEASE='false')):
                self.assertFalse(publish(**change))
                self.assertFalse((files/'published').exists())
            for tag, previous, stable in [(NEXT, VERSION, False), ('v0.1.0-rc.1', NEXT, False),
                                          ('v0.1.0', 'v0.1.0-rc.1', True)]:
                self.assertTrue(publish(GITHUB_REF_NAME=tag, PREVIOUS=previous, LAST=previous))
                args = (files/'published').read_text().splitlines()
                self.assertEqual('--prerelease' in args, not stable)
                self.assertEqual('--latest' in args, stable)
                self.assertIn('--verify-tag', args)
                self.assertEqual(args[-5:], [*assets, 'SHA256SUMS'])
                body = (root/'notes.md').read_text()
                self.assertTrue(body.startswith(notes.read_text() + '\n'))
                self.assertIn(f'releases/download/{tag}/install.sh', body)
                self.assertFalse((files/'unexpected').exists())
                (files/'published').unlink()
            self.assertTrue(publish(LAST='no releases'))
            self.assertIn('--prerelease', (files/'published').read_text().splitlines())
            (files/'published').unlink()
            (files/'install.sh').write_text('changed')
            self.assertFalse(publish())
            self.assertFalse((files/'published').exists())
