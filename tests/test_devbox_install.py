"""Exercise the real release store and the publisher without uploading anything."""
import hashlib
import io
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


class RuntimeTest(unittest.TestCase):
    """Run the published shell flow with a private terminal and package manager."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root/'events'
        self.tools = self.root/'bin'
        self.tools.mkdir()
        for name in (package.LAUNCHER, package.ARCHIVE):
            (self.root/name).write_text(name)
        package.write_installer(self.root, NEXT)
        self.script = (self.root/package.INSTALLER).read_text()
        self.tool('id', 'echo 1000')
        self.tool('dpkg', 'echo amd64')
        self.tool('dpkg-query', 'test "$3" != libegl1 && echo installed')
        self.tool('apt-cache', 'echo "  Candidate: $CANDIDATE"')
        self.tool('sudo', """
            test "$1" = -- && test "$2" = "$TOOLS/apt-get" || exit 10
            shift
            echo "sudo $2" >> "$LOG"
            exec "$@"
        """)
        self.tool('apt-get', """
            echo "$*" >> "$LOG"
            test "$FAIL" != "$1" || exit 11
            if [ "$1" = install ]; then touch "$HOME/installed"; fi
        """)
        self.tool('python3', """
            if [ "$2" != -S ]; then
                test "$3" = --install
                echo launcher >> "$LOG"
            elif [ "$3" = - ]; then
                cat >/dev/null
                echo probe >> "$LOG"
                if [ ! -f "$HOME/installed" ] || [ "$FAIL" = recheck ]; then echo "$NEED"; fi
            elif [ "$FAIL" = version ]; then
                exit 1
            elif [ "$FAIL" = minimal ] && [ ! -f "$HOME/installed" ]; then
                case "$4" in *ctypes*) exit 1 ;; esac
            fi
        """)
        self.tool('curl', """
            case " $* " in
                *" --http1.1 "*" --retry 3 --retry-all-errors "*" --speed-limit 1024 --speed-time 120 --max-time 7200 "*) ;;
                *) exit 12 ;;
            esac
            for arg in "$@"; do
                case "$arg" in https://*) name=${arg##*/} ;; esac
            done
            echo "$name" >> "$LOG"
            cp "$HOME/$name" "$arg"
        """)

    def tool(self, name, content):
        path = self.tools/name
        path.write_text('#!/bin/sh\nset -eu\n'+textwrap.dedent(content))
        path.chmod(0o755)

    def run_script(self, *args, answer='y', need='libegl1', fail='', candidate='3.11.2-1', success=False):
        self.log.write_text('')
        tty = self.root/'tty'
        if answer is not None:
            tty.write_text(answer+'\n')
        else:
            tty.unlink(missing_ok=True)
        env = dict(PATH=f'{self.tools}:/usr/bin:/bin', HOME=str(self.root), TOOLS=str(self.tools),
                   LOG=str(self.log), TTY=str(tty), NEED=need, FAIL=fail, CANDIDATE=candidate)
        # Preserve stdin for the script, exactly as in curl | sh. Never use
        # the calling user's terminal, sudo, Python environment or APT.
        source = self.script.replace('/usr/bin/', '"$TOOLS"/').replace('/dev/tty', '"$TTY"')
        result = subprocess.run(['sh', '-s', '--', *args], input=source, cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=8, start_new_session=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return self.log.read_text().splitlines(), result.stderr

    def test_confirm_recheck_then_download_and_skip_apt_on_repeat(self):
        events, err = self.run_script(need='libegl1 xkb-data', success=True)
        self.assertIn('Missing Debian runtime packages: libegl1 xkb-data', err)
        self.assertEqual(events, ['probe', 'sudo update', 'update', 'sudo install',
                                  'install --no-install-recommends --no-remove --no-upgrade -y libegl1 xkb-data',
                                  'probe', package.LAUNCHER, package.ARCHIVE, 'launcher'])
        events, err = self.run_script(answer=None, success=True)
        self.assertEqual(events, ['probe', package.LAUNCHER, package.ARCHIVE, 'launcher'])
        self.assertNotIn('[y/N]', err)

    def test_probes_cover_the_image_manifest_and_skip_network_tools_offline(self):
        probe = self.script.split("<<'PYTHON'\n")[1].split('\nPYTHON\n')[0]
        packages = set((ROOT/'.github/ci/devbox-runtime.txt').read_text().split())
        for offline in ('', '/assets'):
            with patch.object(sys, 'argv', ['-', offline]), patch('ctypes.CDLL', side_effect=OSError), \
                    patch('shutil.which', return_value=None), patch.object(Path, 'is_file', return_value=False), \
                    patch.object(sys, 'stdout', io.StringIO()) as output:
                exec(probe, {})
            expected = packages - {'python3'}
            if offline:
                expected -= {'curl', 'ca-certificates'}
            self.assertCountEqual(output.getvalue().split(), expected)

    def test_package_list_rejects_shell_syntax_and_apt_options_at_build_time(self):
        manifest = self.root/'.github/ci/devbox-runtime.txt'
        manifest.parent.mkdir(parents=True)
        for invalid in ('', '--allow-downgrades', 'libegl1-', "a'b", 'curl python3'):
            manifest.write_text(invalid+'\n')
            with patch.object(package, 'ROOT', self.root), self.assertRaises(ValueError):
                package.write_installer(self.root, NEXT)

    def test_cancel_no_terminal_offline_and_no_sudo_never_modify_or_download(self):
        for answer in ('', 'n', None):
            with self.subTest(answer=answer):
                events, err = self.run_script(answer=answer)
                self.assertEqual(events, ['probe'])
                self.assertIn('apt-get install', err)
        events, err = self.run_script('--offline', str(self.root))
        self.assertEqual(events, ['probe'])
        self.assertNotIn('[y/N]', err)
        self.assertEqual(self.run_script('--offline', str(self.root), need='', success=True)[0], ['probe', 'launcher'])
        (self.tools/'sudo').unlink()
        events, err = self.run_script()
        self.assertEqual(events, ['probe'])
        self.assertIn('administrator', err)

    def test_failed_apt_or_incomplete_install_stops_before_downloading(self):
        for failure, last in [('update', 'update'), ('install', 'install '), ('recheck', 'probe')]:
            with self.subTest(failure=failure):
                events, err = self.run_script(fail=failure)
                self.assertTrue(events[-1].startswith(last), events)
                if failure == 'recheck':
                    self.assertIn('Still missing', err)
                self.assertNotIn(package.LAUNCHER, events)

    def test_invalid_arguments_and_unknown_packages_never_reach_apt(self):
        self.assertEqual(self.run_script('--bad')[0], [])
        for invalid in ('--allow-downgrades', 'libegl1-', 'another-package'):
            self.assertEqual(self.run_script(need=invalid)[0], ['probe'])

    def test_incompatible_interpreter_or_wrong_apt_candidate(self):
        self.assertEqual(self.run_script(fail='version')[0], [])
        events, err = self.run_script(fail='minimal', candidate='3.12.0')
        self.assertEqual(events, ['sudo update', 'update'])
        self.assertIn('Python 3.11', err)
        events, _ = self.run_script(fail='minimal', success=True)
        self.assertTrue(events[3].endswith(' python3 libegl1'), events)
        self.assertEqual(events[-1], 'launcher')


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
