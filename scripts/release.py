"""Plan or publish a Devbox release from a trusted source checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from release_channels import (Changelog, INSTALL_DOCS, REPO, ROOT, TAG, URL, git, next_version,
                              parse, release_notes)


ASSETS = ('install.sh', 'luma.pyz', 'luma-linux-x86_64.tar.gz', 'luma-sources.tar')
EXTENDED = 'Verify browser and editor input, scaling and core recovery'
CROSS_BROWSER = 'Verify cross-browser handoff independently of extended failures'


def github(cli):
    if not subprocess.check_output([cli, '--version'], text=True, timeout=15).startswith('gh version '):
        raise ValueError('Select the official GitHub CLI with --gh /path/to/gh.')

    def api(path):
        raw = subprocess.check_output([cli, 'api', '--hostname', 'github.com', f'repos/{REPO}/{path}'],
                                      text=True, timeout=60)
        return json.loads(raw)

    return api


def check_checkout(sha):
    if git('status', '--porcelain') or git('rev-parse', 'HEAD') != sha:
        raise ValueError(f'Use a clean checkout at {sha}.')


def upstream(sha, previous, target):
    check_checkout(sha)
    allowed = {f'git@github.com:{REPO}', URL, f'ssh://git@github.com/{REPO}'}
    for flags in ([], ['--push']):
        if git('remote', 'get-url', '--all', *flags, 'origin').removesuffix('.git') not in allowed:
            raise ValueError(f'Expected only the official origin {URL}.')
    refs = {ref: commit for commit, ref in (line.split() for line in
            git('ls-remote', '--refs', 'origin', 'refs/heads/main', 'refs/tags/v*').splitlines())}
    if refs.get('refs/heads/main') != sha:
        raise ValueError('Fetch and check out the current upstream main commit.')
    if refs.get(f'refs/tags/{previous}') != git('rev-parse', f'refs/tags/{previous}'):
        raise ValueError('Previous tag missing or changed. Check your local tags against origin.')
    if f'refs/tags/{target}' in refs:
        raise ValueError(f'{target} already exists. Inspect its workflow or run ./luma release sync {target}.')


def latest(api, *, allow_empty=False):
    releases = api('releases?per_page=100')
    if allow_empty and releases == []:
        return None
    published = [r for r in releases if not r['draft'] and r['published_at']]
    if not published:
        raise ValueError('No published GitHub release found.')
    return max(published, key=lambda r: r['published_at'])


def workflow(api, sha, branch):
    runs = api(f'actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100')['workflow_runs']
    events = ('push', 'schedule', 'workflow_dispatch') if branch == 'main' else ('push',)
    return max((r for r in runs if r['head_sha'] == sha and r['head_branch'] == branch
                and r['event'] in events), key=lambda r: r['id'], default=None)


def verify_workflow(api, sha, branch, wait=False):
    deadline = time.monotonic() + (110 * 60 if wait else 0)
    run = workflow(api, sha, branch)
    while not run or run['status'] != 'completed':
        if time.monotonic() >= deadline:
            raise ValueError(f'No completed Desktop checks for {branch} at {sha}. Check {URL}/actions.')
        time.sleep(20)
        run = workflow(api, sha, branch)
    link = f"{URL}/actions/runs/{run['id']}"
    if run['conclusion'] != 'success':
        raise ValueError(f'Desktop checks did not pass. Inspect {link}.')
    jobs = {j['name']: j for j in api(f"actions/runs/{run['id']}/jobs?per_page=100")['jobs']
            if j['conclusion'] == 'success'}
    expected = {'source', 'baseline', 'desktop', 'portable'}
    if branch != 'main':
        expected.update({'devbox', 'publish-devbox / publish'})
    passed = {s['name'] for s in jobs.get('desktop', {}).get('steps', []) if s['conclusion'] == 'success'}
    if not expected <= jobs.keys() or not {EXTENDED, CROSS_BROWSER} <= passed:
        raise ValueError(f'Incomplete regression at {link}. Run full Desktop checks on {branch}.')
    print(f'Full checks passed  {link}')


def check_previous(api, previous, target):
    release = latest(api, allow_empty=True)
    if release is None:
        # The preview was withdrawn before the first Beta. Its original
        # lightweight tag is still required for ancestry and upgrade tests.
        if (str(previous) == 'v0.1.0-preview.1' and str(target) == 'v0.1.0-beta.1'
                and api(f'git/ref/tags/{previous}')['object']['sha'] == '3bb88b6b43526d34dd11ce7ad65a4c2b958b1c95'):
            return
        raise ValueError('Cannot verify the previous release against the empty release list.')
    if release['tag_name'] != str(previous) or release['prerelease'] != (previous.channel != 'stable'):
        raise ValueError('The latest published version does not match CHANGELOG.md. Sync it first.')


def publish(api, sha, previous, target):
    upstream(sha, previous, target)
    check_previous(api, previous, target)
    verify_workflow(api, sha, 'main')
    old = git('rev-parse', f'refs/tags/{previous}^{{commit}}')
    subprocess.run(['scripts/check-ci.sh', '--devbox'], cwd=ROOT, check=True,
                   env={**os.environ, 'LUMA_CI_BASE': old})
    subprocess.run(['scripts/check-desktop-release.sh', old], cwd=ROOT, check=True)
    check_previous(api, previous, target)
    verify_workflow(api, sha, 'main')
    upstream(sha, previous, target)
    result = git('push', '--porcelain', '--no-follow-tags', 'origin', f'{sha}:refs/tags/{target}')
    if not any(line.startswith('*\t') for line in result.splitlines()):
        raise ValueError(f'Expected one new tag {target}. Inspect origin before continuing.')
    print(f'Pushed {target}. Waiting for {URL}/actions. To resume, run ./luma release sync {target}.', flush=True)
    verify_workflow(api, sha, str(target), wait=True)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_assets(release, directory):
    tag = release['tag_name']
    assets = {a['name']: a for a in release['assets'] if a['state'] == 'uploaded'}
    if set(assets) != {*ASSETS, 'SHA256SUMS'}:
        raise ValueError('Expected all five release assets.')
    for name in ('SHA256SUMS', *ASSETS):
        path = directory/name
        subprocess.run(['curl', '-q', '--proto', '=https', '--http1.1', '-fsSL', '--retry', '3', '--retry-all-errors',
                        '--connect-timeout', '20', '--speed-limit', '1024', '--speed-time', '120', '--max-time', '7200',
                        f'{URL}/releases/download/{tag}/{name}', '-o', path], check=True)
        if assets[name]['digest'] != 'sha256:' + digest(path):
            raise ValueError(f'GitHub digest mismatch for {name}.')
    manifest = directory/'SHA256SUMS'
    if f'SHA-256 of SHA256SUMS is `{digest(manifest)}`.' not in release['body']:
        raise ValueError('Checksum list differs from the published notes.')
    if manifest.read_text() != ''.join(f'{assets[name]["digest"][7:]}  {name}\n' for name in ASSETS):
        raise ValueError('Published files differ from SHA256SUMS.')


def verify_install(release, sha):
    with tempfile.TemporaryDirectory(prefix='luma-release-') as temp:
        path = Path(temp)
        home = path/'home'
        home.mkdir(mode=0o700)
        verify_assets(release, path)
        subprocess.run(['/usr/bin/python3', '-I', ROOT/'.github/ci/verify-devbox.py', path,
                        release['tag_name'], sha, '--host'], cwd=home, check=True,
                       env=dict(PATH='/usr/bin:/bin', HOME=str(home), LANG='C.UTF-8', SHELL='/bin/bash'))


def installation_links(log, target):
    files = {}
    for name in INSTALL_DOCS:
        path = ROOT/name
        text = path.read_text()
        for route in (['download', 'tag'] if name == 'docs/devbox.md' else ['download']):
            base = f'{URL}/releases/{route}/'
            suffix = '/install.sh' if route == 'download' else ')'
            previous = f'{base}{log.previous}{suffix}'
            if text.count(previous) != 1:
                raise ValueError(f'Check the previous {route} link in {name}.')
            text = text.replace(previous, f'{base}{target}{suffix}')
        files[path] = text
    return files


def sync(api, sha, log, target, notes):
    check_checkout(sha)
    release = latest(api)
    tag = str(target)
    if (release['tag_name'] != tag or release['prerelease'] != (target.channel != 'stable')
            or api(f'git/ref/tags/{tag}')['object']['sha'] != sha):
        raise ValueError(f'Check out the exact commit of the latest published tag {target}.')
    body = release['body'].replace('\r\n', '\n')
    if not body.startswith(notes + '\n\n') or f'Built and tested from {sha}.' not in body:
        raise ValueError('Published notes do not match this checkout.')
    files = installation_links(log, target)
    files[ROOT/'CHANGELOG.md'] = log.archive(target, release['published_at'][:10], notes)
    verify_install(release, sha)
    check_checkout(sha)
    if latest(api)['tag_name'] != tag:
        raise ValueError('A newer release appeared. Review the installation links before syncing.')
    for path, text in files.items():
        path.write_text(text)
    print(f'Verified {URL}/releases/tag/{tag}. Review git diff and submit the documentation via PR.')


def status(log, sha, cli):
    print(f'Last archived  {log.previous}  {URL}/releases/tag/{log.previous}')
    print(f"Checkout       {sha}  {'modified' if git('status', '--porcelain') else 'clean'}")
    print(f'Unreleased     {len(re.findall("^- ", log.changes, re.MULTILINE))} entries')
    for tag in git('tag', '--list', 'v*').splitlines():
        if TAG.fullmatch(tag) and parse(tag) > log.previous:
            print(f'Unarchived tag {tag}  Check its release before publishing.')
    for channel in ('beta', 'rc', 'stable'):
        try:
            candidate = next_version(log.previous, channel)
        except ValueError:
            continue
        print(f'Candidate      {candidate}  ./luma release {channel}')
    if cli:
        api = github(cli)
        public = latest(api, allow_empty=True)
        print('GitHub        ', public['tag_name'] if public else 'no published releases')
        run = workflow(api, sha, 'main')
        print('Desktop checks', (run['conclusion'] or run['status']) if run else 'no run on main')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='./luma release', description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='action', required=True)
    actions = {
        'status': 'show archived releases, pending changes and candidate versions',
        'beta': 'preview the next Beta, or publish it with --publish',
        'rc': 'preview the next release candidate, or publish it with --publish',
        'stable': 'preview the promotion of a verified RC, or publish it with --publish',
        'sync': 'verify a public release and update local documentation without tagging',
    }
    for action, help_text in actions.items():
        sub = commands.add_parser(action, allow_abbrev=False, help=help_text)
        sub.add_argument('--gh', help='official GitHub CLI path (enables online status or preflight)')
        if action == 'sync':
            sub.add_argument('tag', help='verify the published tag and update local documentation')
        elif action != 'status':
            sub.add_argument('--publish', action='store_true', help='run the gates, push a new tag and verify it')
            if action == 'beta':
                sub.add_argument('--version', help='start a higher version series, e.g. 0.2.0')
    args = parser.parse_args(argv)
    log = Changelog((ROOT/'CHANGELOG.md').read_text())
    sha = git('rev-parse', 'HEAD')
    if args.action == 'status':
        return status(log, sha, args.gh)
    if args.action == 'sync':
        target = parse(args.tag)
        notes = release_notes(log, target)
        api = github(args.gh or 'gh')
        verify_workflow(api, sha, str(target))
        return sync(api, sha, log, target, notes)
    target = next_version(log.previous, args.action, getattr(args, 'version', None))
    if git('tag', '--list', str(target)):
        raise ValueError(f'{target} already exists. Check its workflow or run ./luma release sync {target}.')
    notes = release_notes(log, target)
    print(f'{log.previous} -> {target} at {sha}\n\n{notes}\n', flush=True)
    installation_links(log, target)
    if not args.publish:
        if args.gh:
            api = github(args.gh)
            upstream(sha, log.previous, target)
            check_previous(api, log.previous, target)
            verify_workflow(api, sha, 'main')
        print('Dry run only. Use --publish on a trusted, clean main checkout to run release checks and tag.')
        return
    api = github(args.gh or 'gh')
    publish(api, sha, log.previous, target)
    sync(api, sha, log, target, notes)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f'Release stopped: {error}')
