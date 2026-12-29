"""Choose a hosted suite after checking the full change, including both sides of renames."""
import os
from pathlib import PurePosixPath
import subprocess
import sys


DESKTOP_CHECKS = {
    'scripts/check-ci.sh',
    'scripts/check-desktop-release.sh',
    'scripts/check_changes.py',
    'scripts/check_source.py',
    'scripts/ci_desktop.py',
    'scripts/releasectl.py',
    'scripts/verify-codex-collaboration.py',
    'scripts/verify-desktop-handoff.py',
    'scripts/verify-desktop-startup.py',
    'scripts/verify-headless-remote.py',
    'scripts/verify-launch-proxy.py',
    'scripts/verify-release-bundle.py',
    'scripts/verify-remote-input-integration.py',
    'scripts/verify-remote-release-bundle.py',
    'scripts/verify-viewer-selection.py',
    'scripts/selection_fixture.py',
    'scripts/validation_protocols.py',
    'scripts/validation_remote.py',
    'scripts/verify-chrome-text-roundtrip.py',
    'scripts/verify-chromium-paste-menu.py',
    'scripts/verify-gtk3-runtime.py',
    'scripts/verify-launch-token.py',
    'tests/clients/dbus_launcher_probe.py',
    'tests/clients/launch_token_probe.c',
}


def documentation(path):
    return (path in {'README.md', 'README.zh-CN.md', 'CONTRIBUTING.md', 'SECURITY.md'}
            or (path.startswith('docs/') and PurePosixPath(path).suffix == '.md'))


def select(event, ref, paths, forced=False):
    # A new/rewritten branch, manual run, schedule or tag needs the full baseline.
    if forced or not paths or event not in ('pull_request', 'push') or ref.startswith('refs/tags/'):
        return 'full'
    if all(map(documentation, paths)):
        return 'docs'
    if any(p.startswith('.github/') or p in DESKTOP_CHECKS for p in paths):
        return 'full'
    return 'smoke'


if __name__ == '__main__':
    changes = subprocess.check_output(['git', 'diff', '--name-only', '--no-renames', '-z', sys.argv[1], 'HEAD'])
    paths = [os.fsdecode(name) for name in changes.split(b'\0') if name]
    suite = select(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'], paths,
                   os.environ.get('FORCED') == 'true')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'suite={suite}', file=output)
    print(f'Checked {len(paths)} paths. Selected {suite}.')
