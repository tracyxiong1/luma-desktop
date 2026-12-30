import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import fcitx_qt5
import fcitx_xim
import releasectl
import stock_ime_runtime as ime
from novnc_assets import ASSETS as NOVNC_ASSETS, PACKAGES as REMOTE_PACKAGES, fingerprint as novnc_fingerprint
from release_deb import LAUNCHER_VERSION, SYSTEM_ROOT, launcher_deb, system_slot


class ReleaseSourceArchiveTests(unittest.TestCase):
    def test_staging_compiles_the_gateway_and_apps_without_running_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)/'private bundle'
            python = stage/'.local/venv/bin/python'
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            package = stage/'.local/venv/site-packages/luma'
            shipped = [stage/'remote/transport.py', stage/'files/preview.py', stage/'settings/main.py',
                       stage/'shell/main.py', stage/'scripts/run-session.py', package/'__init__.py']
            for source in shipped:
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text('raise RuntimeError("must never import")\n')
            for excluded in ('dependencies/upstream.py', 'scripts/verify-test.py', 'tests/fixture.py'):
                source = stage/excluded
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text('invalid python fixture\n')
            work = releasectl.BundleWork()
            releasectl.compile_runtime_python(stage, work, package)
            for source in shipped:
                cache, = (source.parent/'__pycache__').glob(source.stem+'.*.pyc')
                self.assertNotIn(os.fsencode(stage), cache.read_bytes())
            (stage/'remote/transport.py').write_text('def proxy():\n')
            with tempfile.TemporaryFile() as log, patch.object(sys, 'stderr', log):
                with self.assertRaises(subprocess.CalledProcessError):
                    releasectl.compile_runtime_python(stage, work, package)
                log.seek(0)
                self.assertIn(b'transport.py', log.read())

    def test_extracted_launcher_upgrades_and_rolls_back_across_input_frontends(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)

            def populate(_output, _version, _description, _dependencies, payload):
                return payload(stage)

            with patch('release_deb.build_deb', side_effect=populate):
                launcher_deb(stage/'launcher.deb', LAUNCHER_VERSION)
            environment = dict(HOME=temporary, PATH='/usr/bin:/bin', XDG_STATE_HOME=str(stage/'state'))

            def run(*args):
                result = subprocess.check_output([stage/'usr/bin/luma-desktop', *args],
                                                 cwd=stage, env=environment, text=True)
                return json.loads(result)

            self.assertIsNone(run('status')['active'])
            # A status query alone never imports the Backports validators.
            # Use sealed fixtures, without loading a module or launching a desktop.
            versions = stage/SYSTEM_ROOT.relative_to('/')/'versions'
            versions.mkdir()
            slots = []
            for name in ('legacy', 'xim', 'current'):
                bundle = stage/name
                compositor = bundle/'target/release/luma-compositor'
                compositor.parent.mkdir(parents=True)
                compositor.touch(mode=0o755)
                gtk = bundle/'.local/compat'/ime.GTK4_MODULE
                gtk.parent.mkdir(parents=True)
                gtk.write_bytes(b'gtk')
                (bundle/'dependencies').mkdir()
                (bundle/ime.FILE_LOCK).write_text(f'{ime.digest(gtk)}  {ime.GTK4_MODULE}\n')
                (bundle/ime.PACKAGE_LOCK).touch()
                (bundle/ime.BACKPORTS_PACKAGES).touch()
                (bundle/ime.BACKPORTS).mkdir()
                (bundle/ime.BACKPORTS_RECEIPT).write_text(ime.runtime_digest(bundle/ime.BACKPORTS))
                if name != 'legacy':
                    for source in fcitx_xim.INPUTS:
                        (bundle/source).parent.mkdir(parents=True, exist_ok=True)
                        (bundle/source).touch()
                    frontend = fcitx_xim.destination(bundle)
                    (frontend/'addon').mkdir(parents=True)
                    (frontend/'addon/lumaxim.conf').touch()
                    (frontend/fcitx_xim.MODULE).write_bytes(b'xim')
                    (frontend/'module.sha256').write_text(ime.digest(frontend/fcitx_xim.MODULE))
                if name == 'current':
                    for source in fcitx_qt5.INPUTS:
                        (bundle/source).parent.mkdir(parents=True, exist_ok=True)
                        (bundle/source).touch()
                    plugin = fcitx_qt5.destination(bundle)
                    module = plugin/fcitx_qt5.MODULE
                    module.parent.mkdir(parents=True)
                    module.write_bytes(b'qt5')
                    (plugin/'module.sha256').write_text(ime.digest(module))
                    module.write_bytes(b'changed')
                    with self.assertRaisesRegex(ValueError, 'Qt 5 frontend'):
                        ime.bundle_metadata(bundle, runtime='backports')
                    module.write_bytes(b'qt5')
                metadata = ime.bundle_metadata(bundle, runtime='backports')
                self.assertEqual('xim_sha256' in metadata, name != 'legacy')
                self.assertEqual('qt5_sha256' in metadata, name == 'current')
                manifest = dict(schema=releasectl.BUNDLE_SCHEMA, name=name, commit='1'*40, profile='release',
                                ime=metadata, payload=releasectl.fingerprint(bundle, seal=True))
                (bundle/releasectl.MANIFEST).write_text(json.dumps(manifest))
                slot = system_slot(manifest)
                bundle.rename(versions/slot)
                slots.append('system:' + slot)
                self.assertEqual(run('activate', slots[-1])['active'], slots[-1])
            self.assertEqual(run('rollback')['active'], slots[1])
            self.assertEqual(run('activate', slots[0])['active'], slots[0])

    def test_stock_bundle_rejects_resealed_novnc_asset_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            releases = releasectl.Releases(Path(temporary)/'releases')
            directory = releases.versions/'stock'
            executable = directory/'target/release/luma-compositor'
            executable.parent.mkdir(parents=True)
            executable.touch(mode=0o755)
            asset = directory/NOVNC_ASSETS/'core/rfb.js'
            asset.parent.mkdir(parents=True)
            asset.write_text('original viewer')
            package, package_digest = 'novnc_fixture.deb', '2'*64
            (directory/'dependencies').mkdir()
            (directory/REMOTE_PACKAGES).write_text(f'{package_digest}  {package}\n')
            assets = novnc_fingerprint(directory/NOVNC_ASSETS)
            (directory/releasectl.NOVNC_LOCK).write_text(json.dumps(
                dict(package=package, package_sha256=package_digest, assets=assets)))
            manifest = dict(schema=releasectl.BUNDLE_SCHEMA, name='stock', commit='1'*40, profile='release',
                            remote=dict(capture='stock', novnc_assets=assets))
            manifest_path = directory/releasectl.MANIFEST
            manifest['payload'] = releasectl.fingerprint(directory)
            manifest_path.write_text(json.dumps(manifest))
            self.assertEqual(releases.validate('stock')[1], manifest)

            asset.write_text('changed viewer')
            manifest['payload'] = releasectl.fingerprint(directory)
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'noVNC assets differ'):
                releases.validate('stock')

    def test_remote_staging_rejects_a_bundled_browser_before_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            releases = releasectl.Releases(Path(temporary)/'releases')
            for kind in ('directory', 'dangling-link'):
                def build(candidate, *args):
                    runtime = candidate/releasectl.CHROMIUM_RUNTIME
                    runtime.parent.mkdir()
                    if kind == 'directory':
                        runtime.mkdir()
                        (runtime/'chrome').touch(mode=0o755)
                    else:
                        runtime.symlink_to('missing-browser')

                with (self.subTest(kind=kind),
                      patch.object(releasectl, 'resolve_revision', return_value='1'*40),
                      patch.object(releasectl, 'archive_revision'),
                      patch.object(releasectl, 'prepare_runtime'),
                      patch.object(releasectl, 'prepare_remote', return_value={}),
                      patch.object(releasectl, 'build', side_effect=build),
                      patch.object(releases, '_reuse_local_runtime') as reuse):
                    with self.assertRaisesRegex(ValueError, 'system browser'):
                        releases.stage('desktop', 'HEAD', 'release', with_remote=True, without_gtk3=True)
                    reuse.assert_not_called()
                    self.assertFalse((releases.versions/'desktop').exists())

    def test_bundled_chromium_requires_an_explicit_historical_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            releases = releasectl.Releases(Path(temporary)/'releases')
            for name in ('system-browser', 'historical-browser'):
                directory = releases.versions/name
                executable = directory/'target/release/luma-compositor'
                executable.parent.mkdir(parents=True)
                executable.touch(mode=0o755)
                manifest = dict(schema=releasectl.BUNDLE_SCHEMA, name=name, commit='1'*40, profile='release')
                if name == 'historical-browser':
                    browser = directory/releasectl.CHROMIUM_RUNTIME/'chrome'
                    browser.parent.mkdir(parents=True)
                    browser.touch(mode=0o755)
                    lock = directory/releasectl.CHROMIUM_LOCK
                    lock.parent.mkdir(parents=True)
                    manifest['chromium'] = {'revision': 'historical'}
                    lock.write_text(json.dumps(manifest['chromium']))
                manifest['payload'] = releasectl.fingerprint(directory)
                (directory/releasectl.MANIFEST).write_text(json.dumps(manifest))

            active = releases.select('system-browser')
            with self.assertRaisesRegex(ValueError, 'historical Chromium runtime'):
                releases.select('historical-browser')
            self.assertEqual(releases.state(), active)

            # A selection file written by a previous launcher can still refer to this bundle.
            previous = dict(active, previous='historical-browser')
            releasectl.write_private_json(releases.selection, previous)
            with self.assertRaisesRegex(ValueError, 'historical Chromium runtime'):
                releases.select(None)
            self.assertEqual(releases.state(), previous)

            with patch.object(releases, 'exec_session') as launch:
                releases.launch(None, [])
                self.assertEqual(launch.call_args.args[0], 'system-browser')
                launch.reset_mock()
                releasectl.write_private_json(releases.selection, dict(active, active='historical-browser'))
                with self.assertRaisesRegex(ValueError, 'historical Chromium runtime'):
                    releases.launch(None, [])
                launch.assert_not_called()
                releases.launch('historical-browser', ['--with-chromium'])
                self.assertEqual(launch.call_args.args[0], 'historical-browser')

    @patch.dict(os.environ, {releasectl.QT_RUNTIME_ENV: ''})
    def test_stage_and_install_reuse_only_a_valid_sealed_runtime(self):
        core = 'target/release/luma-compositor'

        def prepare(candidate, work, **options):
            runtime = candidate/'.local'
            runtime.mkdir()
            (runtime/'library').write_bytes(b'same library')
            (runtime/'alias').symlink_to('library')
            (runtime/'qt-wayland').mkdir()
            (runtime/'qt-wayland/build.json').write_text('{"schema": "test"}')

        def build(candidate, profile, work, upstream_portal_version):
            executable = candidate/'target'/profile/'luma-compositor'
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b'compositor')
            executable.chmod(0o755)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            releases = releasectl.Releases(root/'releases')
            with (patch.object(releasectl, 'resolve_revision', return_value='1'*40),
                  patch.object(releasectl, 'archive_revision'),
                  patch.object(releasectl, 'prepare_runtime', side_effect=prepare),
                  patch.object(releasectl, 'build', side_effect=build)):
                first = releases.stage('first', 'HEAD', 'release', without_gtk3=True)
                first_path, _ = releases.validate('first')
                broken = releases.versions/'invalid'
                broken.mkdir()
                (broken/'.local').mkdir()
                (broken/'.local/library').write_bytes(b'same library')
                (broken/'.local/library').chmod(0o444)
                newer = first_path.stat().st_mtime_ns + 1_000_000_000
                os.utime(broken, ns=(newer, newer))

                second = releases.stage('second', 'HEAD', 'release', without_gtk3=True)
                second_path, _ = releases.validate('second')
                self.assertNotIn('chromium', second)
                self.assertEqual(first['payload'], second['payload'])
                self.assertTrue((second_path/'.local/library').samefile(first_path/'.local/library'))
                self.assertTrue((second_path/'.local/alias').is_symlink())
                self.assertTrue((second_path/core).samefile(first_path/core))
                self.assertEqual(releases.stage('second', 'HEAD', 'release', without_gtk3=True), second)
                qt = root/'requested'
                qt.mkdir()
                with patch.dict(os.environ, {releasectl.QT_RUNTIME_ENV: str(qt)}):
                    (qt/'build.json').write_text('{"schema": "test"}')
                    self.assertEqual(releases.stage('second', 'HEAD', 'release', without_gtk3=True), second)
                    (qt/'build.json').write_text('{"schema": "different"}')
                    with self.assertRaisesRegex(FileExistsError, 'different Qt runtime'):
                        releases.stage('second', 'HEAD', 'release', without_gtk3=True)

            before = releases.export('first', root/'before.tar.gz')
            after = releases.export('second', root/'after.tar.gz')
            imported = releasectl.Releases(root/'imported')
            self.assertEqual(imported.install(Path(before['archive']), before['sha256']), first)
            self.assertEqual(imported.install(Path(after['archive']), after['sha256']), second)
            imported_first, _ = imported.validate('first')
            imported_second, _ = imported.validate('second')
            shared = imported_second/'.local/library'
            self.assertTrue(shared.samefile(imported_first/'.local/library'))
            self.assertFalse(shared.samefile(second_path/'.local/library'))
            self.assertTrue((imported_second/'.local/alias').is_symlink())
            self.assertTrue((imported_second/core).samefile(imported_first/core))
            self.assertFalse((imported_second/core).samefile(second_path/core))
            self.assertTrue(imported.remove('first')['removed'])
            self.assertEqual(imported.install(Path(after['archive']), after['sha256']), second)
            self.assertEqual(imported.validate('second')[1], second)

            self.assertTrue(releases.remove('first')['removed'])
            self.assertEqual(releases.validate('second')[1], second)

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
