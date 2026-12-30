"""Shared Devbox version policy and release notes for the maintainer CLI and read-only CI."""
from datetime import date
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple


REPO = 'tracyxiong1/luma-desktop'
URL = f'https://github.com/{REPO}'
ROOT = Path(__file__).resolve().parents[1]
NUMBER = r'(?:0|[1-9][0-9]{0,4})'
TAG = re.compile(rf'v({NUMBER}\.{NUMBER}\.{NUMBER})(?:-(preview|beta|rc)\.([1-9][0-9]{{0,5}}))?')
CHANNELS = ('preview', 'beta', 'rc', 'stable')
INSTALL_DOCS = ('README.md', 'README.zh-CN.md', 'docs/devbox.md')


def git(*args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=ROOT, text=True).rstrip('\n')


class Version(NamedTuple):
    core: tuple
    stage: int
    serial: int

    @property
    def channel(self):
        return CHANNELS[self.stage]

    def __str__(self):
        base = 'v' + '.'.join(map(str, self.core))
        return base if self.channel == 'stable' else f'{base}-{self.channel}.{self.serial}'


def parse(tag):
    match = TAG.fullmatch(tag)
    if not match:
        raise ValueError(f'Invalid version {tag!r}. Expected vX.Y.Z-beta.N, vX.Y.Z-rc.N or vX.Y.Z.')
    core, channel, serial = match.groups()
    return Version(tuple(map(int, core.split('.'))), CHANNELS.index(channel or 'stable'), int(serial or 0))


def publishable(tag):
    return TAG.fullmatch(tag) is not None and parse(tag).channel != 'preview'


def next_version(previous, channel, version=None):
    core = previous.core
    if channel == 'beta':
        if version is not None:
            target = parse('v' + version)
            if target.channel != 'stable' or target.core <= core:
                raise ValueError('Use --version X.Y.Z to start a higher Beta series.')
            core = target.core
        elif previous.channel == 'stable':
            core = (*core[:2], core[2] + 1)
        elif previous.channel == 'rc':
            raise ValueError('Use rc for fixes to an existing RC, or start a higher Beta series with --version.')
    elif channel == 'rc':
        if previous.channel not in ('beta', 'rc'):
            raise ValueError('An RC needs a published Beta or RC of this version.')
    elif channel != 'stable' or previous.channel != 'rc':
        raise ValueError('Stable needs a published RC of this version.')
    serial = previous.serial + 1 if previous.channel == channel and core == previous.core else 1
    return parse(str(Version(core, CHANNELS.index(channel), 0 if channel == 'stable' else serial)))


def unreleased(tag):
    return f'## [Unreleased]({URL}/compare/{tag}...main)'


def heading(tag, day):
    return f'## [{tag}]({URL}/releases/tag/{tag}) - {date.fromisoformat(day).isoformat()}'


class Changelog:
    def __init__(self, text):
        self.intro, *sections = re.split('^## ', text, flags=re.MULTILINE)
        if len(sections) < 2:
            raise ValueError('CHANGELOG.md needs Unreleased followed by published versions.')
        title, _, changes = sections[0].partition('\n')
        self.changes = changes.strip()
        self.history = '## ' + '## '.join(sections[1:])
        versions = []
        for section in sections[1:]:
            line = section.split('\n', 1)[0]
            match = re.fullmatch(r'\[([^]]+)\].+ - (\d{4}-\d{2}-\d{2})', line)
            if not match or '## ' + line != heading(*match.groups()):
                raise ValueError(f'Invalid CHANGELOG.md heading: {line}')
            versions.append(parse(match[1]))
        if versions != sorted(set(versions), reverse=True):
            raise ValueError('List published versions once, newest first.')
        self.previous = versions[0]
        if '## ' + title != unreleased(self.previous):
            raise ValueError(f'Expected {unreleased(self.previous)}')
        if self.changes and not re.search(r'^- \S', self.changes, flags=re.MULTILINE):
            raise ValueError('Add a bullet under Unreleased or leave the section empty.')

    def notes(self, target, changed):
        old = self.previous
        version = '.'.join(map(str, target.core)) if target.core > old.core else None
        if target != next_version(old, target.channel, version if target.channel == 'beta' else None):
            raise ValueError(f'Unexpected release {target} after {old}. Check the release status.')
        if target.channel == 'stable' and changed:
            raise ValueError('The code changed since the last RC. Publish and verify another RC first.')
        if self.changes:
            return self.changes
        if changed or target.channel == 'beta' or target.channel == old.channel:
            raise ValueError('Write the user-visible changes under Unreleased before publishing.')
        return f'- 基于 [{old}]({URL}/releases/tag/{old}) 发布，桌面功能保持不变。'

    def archive(self, target, day, notes):
        return (f'{self.intro}{unreleased(target)}\n\n{heading(target, day)}\n\n'
                f'{notes}\n\n{self.history}')


def release_notes(log, target, revision='HEAD'):
    previous = f'refs/tags/{log.previous}'
    if git('merge-base', previous, revision) != git('rev-parse', previous + '^{commit}'):
        raise ValueError(f'{log.previous} must be an ancestor of the candidate.')
    changes = git('diff', '--name-only', '--no-renames', '-z', previous, revision, '--')
    changed = any(path and path not in (*INSTALL_DOCS, 'CHANGELOG.md') for path in changes.split('\0'))
    return log.notes(target, changed)


if __name__ == '__main__':
    log = Changelog((ROOT/'CHANGELOG.md').read_text())
    if len(sys.argv) > 1:
        tag, output = sys.argv[1:]
        Path(output).write_text(release_notes(log, parse(tag)) + '\n')
        print(f'previous={log.previous}')
