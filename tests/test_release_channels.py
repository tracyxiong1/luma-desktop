"""Test release decisions with a disposable repository, synthetic assets and no network."""
from contextlib import redirect_stdout
from hashlib import sha256
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))

import release
import release_channels as policy
from release_channels import Changelog, heading, next_version, parse, unreleased, URL

PREVIEW = 'v0.1.0-preview.1'
BETA = 'v0.1.0-beta.1'
RC = 'v0.1.0-rc.1'
STABLE = 'v0.1.0'
CHANGES = '### 新增\n\n- 支持升级。'


def changelog(tag=PREVIEW, changes=CHANGES):
    return (f'# Changelog\n\n{unreleased(tag)}\n\n{changes}\n\n'
            f'{heading(tag, "2026-12-30")}\n\n- Earlier release.\n')


class ChannelsTest(unittest.TestCase):
    def test_progression_and_numbering(self):
        for old, channel, version, new in [
                (PREVIEW, 'beta', None, BETA), ('v0.1.0-beta.9', 'beta', None, 'v0.1.0-beta.10'),
                (BETA, 'rc', None, RC), (RC, 'rc', None, 'v0.1.0-rc.2'), (RC, 'stable', None, STABLE),
                (STABLE, 'beta', None, 'v0.1.1-beta.1'), (STABLE, 'beta', '1.0.0', 'v1.0.0-beta.1')]:
            self.assertEqual(str(next_version(parse(old), channel, version)), new)
        for old, channel, version in [(PREVIEW, 'rc', None), (BETA, 'stable', None), (RC, 'beta', None),
                                      (STABLE, 'stable', None), (BETA, 'beta', '0.0.1'),
                                      (STABLE, 'beta', '0.1.0'), (STABLE, 'beta', '0.1.1-rc.1')]:
            with self.assertRaises(ValueError):
                next_version(parse(old), channel, version)

    def test_exact_versions_only(self):
        for tag in ('v0.1', '1.0.0', 'v01.0.0', 'v1.02.0', 'v1.0.0-rc.0', 'v0.1.0-preview.00',
                    'v0.1.0-beta.01', 'v0.1.0-beta.١', 'v1.0.0-beta.1\n', 'v1.0.0-rc.1/extra',
                    'v1.0.0-rc.1234567', 'v999999.0.0', 'v1.2.3-stable', 'v1.2.3+build.1'):
            with self.assertRaises(ValueError, msg=tag):
                parse(tag)
        self.assertFalse(policy.publishable(PREVIEW))
        self.assertTrue(policy.publishable(STABLE))

    def test_archive_keeps_links_and_does_not_repeat_old_notes(self):
        log = Changelog(changelog())
        notes = log.notes(parse(BETA), True)
        self.assertEqual(notes, CHANGES)
        archived = log.archive(parse(BETA), '2026-12-31', notes)
        self.assertTrue(archived.endswith(log.history))
        following = Changelog(archived)
        self.assertEqual(following.previous, parse(BETA))
        self.assertEqual(following.changes, '')
        self.assertIn(BETA, following.notes(parse(RC), False))
        self.assertNotIn('Earlier release', following.notes(parse(RC), False))
        for target, changed in [('v0.1.0-beta.2', False), (RC, True), ('v0.1.0-rc.2', False)]:
            with self.assertRaises(ValueError):
                following.notes(parse(target), changed)

    def test_invalid_history(self):
        valid = changelog()
        for text in ('# Changelog\n', valid.replace('Unreleased', 'Changes'), valid.replace('12-30', '02-30'),
                     valid.replace('/compare/v', '/compare/wrong-v'), valid.replace('releases/tag/', ''),
                     valid + Changelog(valid).history, valid + Changelog(changelog(RC)).history,
                     changelog(changes='### Title only')):
            with self.assertRaises(ValueError):
                Changelog(text)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module in (policy, release):
            self.enterContext(patch.object(module, 'ROOT', self.root))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.git('init', '--quiet')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Tester')
        self.git('config', 'commit.gpgsign', 'false')
        (self.root/'desktop').write_text('first')
        self.commit()
        self.old = self.git('rev-parse', 'HEAD')
        self.git('tag', PREVIEW)
        self.log = self.root/'CHANGELOG.md'
        self.log.write_text(changelog())
        for name in policy.INSTALL_DOCS:
            path = self.root/name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f'{URL}/releases/download/{PREVIEW}/install.sh\n'
                            + (f'[Version]({URL}/releases/tag/{PREVIEW})\n' if name.startswith('docs/') else ''))
        self.commit()
        self.sha = self.git('rev-parse', 'HEAD')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, text=True).strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'example')

    def test_read_only_plan_never_calls_github_or_pushes(self):
        with patch.object(release, 'github', side_effect=AssertionError):
            for args in (['status'], ['beta'], ['beta', '--version', '0.2.0']):
                release.main(args)
            with self.assertRaisesRegex(ValueError, 'RC'):
                release.main(['stable'])
            self.assertEqual(self.git('tag'), PREVIEW)
            self.assertEqual(self.git('status', '--porcelain'), '')
            self.git('tag', BETA)
            with self.assertRaisesRegex(ValueError, 'already exists'):
                release.main(['beta'])

    def test_preflight_rejects_stale_installation_links(self):
        path = self.root/'README.md'
        path.write_text(path.read_text().replace(PREVIEW, PREVIEW + '0'))
        with self.assertRaisesRegex(ValueError, 'download link'):
            release.main(['beta'])

    def test_stable_blocks_code_changes_even_when_the_changelog_has_entries(self):
        self.git('tag', RC)
        for doc in policy.INSTALL_DOCS:
            path = self.root/doc
            path.write_text(path.read_text().replace(PREVIEW, RC))
        self.log.write_text(changelog(RC, ''))
        self.commit()
        release.main(['stable'])
        self.log.write_text(changelog(RC))
        (self.root/'desktop').write_text('second')
        self.commit()
        with self.assertRaisesRegex(ValueError, 'another RC'):
            release.main(['stable'])
        release.main(['rc'])

    def test_sync_verifies_exact_release_and_does_not_touch_files_on_failure(self):
        public = dict(tag_name=BETA, draft=False, prerelease=True, published_at='2027-01-01T00:01:00Z',
                      body=f'{CHANGES}\n\nBuilt and tested from {self.sha}.')
        api = {'releases?per_page=100': [public], f'git/ref/tags/{BETA}': {'object': {'sha': self.sha}}}
        log = Changelog(self.log.read_text())

        def sync():
            release.sync(api.__getitem__, self.sha, log, parse(BETA), CHANGES)

        with patch.object(release, 'verify_install') as install:
            public['prerelease'] = False
            with self.assertRaises(ValueError):
                sync()
            install.assert_not_called()
            public['prerelease'] = True
            install.side_effect = ValueError('bad archive')
            with self.assertRaisesRegex(ValueError, 'bad archive'):
                sync()
            self.assertEqual(self.git('status', '--porcelain'), '')
            install.side_effect = None
            sync()
            install.assert_called_with(public, self.sha)
        self.assertIn(heading(BETA, '2027-01-01'), self.log.read_text())
        self.assertEqual(Changelog(self.log.read_text()).changes, '')
        for name in policy.INSTALL_DOCS:
            text = (self.root/name).read_text()
            self.assertIn(f'{BETA}/install.sh', text)
            self.assertNotIn(PREVIEW, text)
        with self.assertRaisesRegex(ValueError, 'clean checkout'):
            sync()

    def test_main_tag_and_workflow_guards(self):
        with self.assertRaisesRegex(ValueError, 'official origin'):
            self.git('remote', 'add', 'origin', str(self.root))
            release.upstream(self.sha, PREVIEW, BETA)
        refs = f'{self.sha}\trefs/heads/main\n{self.old}\trefs/tags/{PREVIEW}'
        self.git('remote', 'set-url', 'origin', URL)

        def git(*args):
            return refs if args[0] == 'ls-remote' else policy.git(*args)

        with patch.object(release, 'git', git):
            release.upstream(self.sha, PREVIEW, BETA)
            refs += f'\n{self.sha}\trefs/tags/{BETA}'
            with self.assertRaisesRegex(ValueError, 'already exists'):
                release.upstream(self.sha, PREVIEW, BETA)
            refs = refs.replace(self.sha, 'f'*40)
            with self.assertRaisesRegex(ValueError, 'upstream main'):
                release.upstream(self.sha, PREVIEW, BETA)

    def test_publisher_rechecks_after_gates_and_pushes_only_the_expected_tag(self):
        commands = []

        def git(*args):
            if args[0] == 'push':
                commands.append(args)
                return '*\tnew tag'
            return policy.git(*args)

        api = lambda _: [dict(tag_name=PREVIEW, draft=False, prerelease=True, published_at='2026-12-30')]
        with (patch.object(release, 'upstream') as origin, patch.object(release, 'verify_workflow') as workflow,
              patch.object(release, 'git', git), patch.object(subprocess, 'run') as run):
            # Do not run any external commands, including git rev-parse, in this simulation.
            run.return_value.stdout = self.old
            origin.side_effect = [None, ValueError('main advanced')]
            with self.assertRaisesRegex(ValueError, 'main advanced'):
                release.publish(api, self.sha, parse(PREVIEW), parse(BETA))
            self.assertEqual(commands, [])
            origin.side_effect = None
            release.publish(api, self.sha, parse(PREVIEW), parse(BETA))
            self.assertEqual(commands, [('push', '--porcelain', '--no-follow-tags', 'origin',
                                         f'{self.sha}:refs/tags/{BETA}')])
            self.assertEqual(run.call_args.args[0], ['scripts/check-desktop-release.sh', self.old])
            self.assertEqual(run.call_args_list[-2].kwargs['env']['LUMA_CI_BASE'], self.old)
            workflow.assert_called_with(api, self.sha, BETA, wait=True)


class HostedTest(unittest.TestCase):
    def test_only_the_first_beta_can_follow_the_withdrawn_preview(self):
        lookup = {'releases?per_page=100': [],
                  f'git/ref/tags/{PREVIEW}': {'object': {'sha': '3bb88b6b43526d34dd11ce7ad65a4c2b958b1c95'}}}
        api = lookup.__getitem__
        release.check_previous(api, parse(PREVIEW), parse(BETA))
        with self.assertRaises(ValueError):
            release.latest(api)
        for previous, target in [(PREVIEW, 'v0.1.0-beta.2'), (BETA, RC), (RC, STABLE)]:
            with self.assertRaises(ValueError):
                release.check_previous(api, parse(previous), parse(target))
        with patch.dict(lookup, {'releases?per_page=100': [dict(draft=True)]}), self.assertRaises(ValueError):
            release.check_previous(api, parse(PREVIEW), parse(BETA))
        lookup[f'git/ref/tags/{PREVIEW}']['object']['sha'] = 'b'*40
        with self.assertRaises(ValueError):
            release.check_previous(api, parse(PREVIEW), parse(BETA))

    def test_only_full_checks_for_the_matching_branch_and_commit_count(self):
        steps = [dict(name=name, conclusion='success') for name in (release.EXTENDED, release.CROSS_BROWSER)]
        jobs = [dict(name=name, conclusion='success', steps=steps)
                for name in ('source', 'portable', 'desktop', 'baseline')]
        run = dict(id=1, head_branch='main', head_sha='a'*40, event='push', status='completed', conclusion='success')

        def api(path):
            return dict(jobs=jobs) if '/jobs?' in path else dict(workflow_runs=[run])

        release.verify_workflow(api, 'a'*40, 'main')
        for key, value in [('head_sha', 'b'*40), ('head_branch', 'other'), ('event', 'pull_request'),
                           ('conclusion', 'failure'), ('status', 'in_progress')]:
            with patch.dict(run, {key: value}), self.assertRaises(ValueError):
                release.verify_workflow(api, 'a'*40, 'main')
        steps[0]['conclusion'] = 'skipped'
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            release.verify_workflow(api, 'a'*40, 'main')
        steps[0]['conclusion'] = 'success'
        run['head_branch'] = BETA
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            release.verify_workflow(api, 'a'*40, BETA)
        jobs.extend(dict(name=name, conclusion='success') for name in ('devbox', 'publish-devbox / publish'))
        release.verify_workflow(api, 'a'*40, BETA)

    def test_downloaded_assets_must_match_github_and_the_published_manifest(self):
        files = {name: name.encode() for name in release.ASSETS}
        files['SHA256SUMS'] = ''.join(f'{sha256(data).hexdigest()}  {name}\n' for name, data in files.items()).encode()
        assets = [dict(name=name, state='uploaded', digest='sha256:' + sha256(data).hexdigest())
                  for name, data in files.items()]
        checksum = sha256(files['SHA256SUMS']).hexdigest()
        public = dict(assets=assets, tag_name=BETA, body=f'SHA-256 of SHA256SUMS is `{checksum}`.')

        def download(args, **kwargs):
            path = args[-1]
            self.assertIn('--http1.1', args)
            self.assertEqual(args[args.index('--retry')+1], '3')
            self.assertIn('--retry-all-errors', args)
            self.assertEqual(args[args.index('--speed-limit')+1], '1024')
            self.assertEqual(args[args.index('--speed-time')+1], '120')
            self.assertEqual(args[args.index('--max-time')+1], '7200')
            self.assertEqual(args[-3], f'{URL}/releases/download/{BETA}/{path.name}')
            path.write_bytes(files[path.name])

        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess, 'run', download):
            release.verify_assets(public, Path(tmp))
            files['luma.pyz'] += b'unexpected change'
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                release.verify_assets(public, Path(tmp))
            assets[1]['digest'] = 'sha256:' + sha256(files['luma.pyz']).hexdigest()
            with self.assertRaisesRegex(ValueError, 'SHA256SUMS'):
                release.verify_assets(public, Path(tmp))
