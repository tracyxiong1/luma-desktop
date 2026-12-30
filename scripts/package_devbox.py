#!/usr/bin/env python3
"""Seal a clean Debian 12 headless CI build for per-user installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipapp

from font_profile import validate as validate_fonts
from novnc_assets import verify as verify_novnc
from release_channels import parse
from release_deb import LAUNCHER_MODULES as DEB_LAUNCHER_MODULES
from remote_exporter import HeadlessCapture
from releasectl import (BUNDLE_SCHEMA, BundleWork, Releases, archive_revision, compile_applications,
                        fingerprint, remove_worktree)
from terminal_session import verify_vte_terminal


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = 'luma-linux-x86_64.tar.gz'
LAUNCHER = 'luma.pyz'
LAUNCHER_MODULES = (*DEB_LAUNCHER_MODULES, 'transfer_options.py')
INSTALLER = 'install.sh'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_installer(output, version):
    parse(version)
    packages = (ROOT/'.github/ci/devbox-runtime.txt').read_text().splitlines()
    # The release embeds this list in shell source and passes names to APT.
    if not packages or any(not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*[a-z0-9]', p) for p in packages):
        raise ValueError('Expected plain Debian package names in devbox-runtime.txt')
    script = (ROOT/'scripts/install-devbox.sh').read_text()
    for key, value in (('VERSION', version), ('RUNTIME_PACKAGES', ' '.join(packages)),
                       ('LAUNCHER_SHA256', digest(output/LAUNCHER)),
                       ('ARCHIVE_SHA256', digest(output/ARCHIVE))):
        script = script.replace(f'@{key}@', value)
    (output/INSTALLER).write_text(script)


def write_launcher(output):
    with tempfile.TemporaryDirectory() as directory:
        for module in LAUNCHER_MODULES:
            shutil.copyfile(ROOT/'scripts'/module, Path(directory)/module)
        shutil.copyfile(ROOT/'scripts/devbox_launcher.py', Path(directory)/'__main__.py')
        zipapp.create_archive(directory, output/LAUNCHER, interpreter='/usr/bin/python3 -I', compressed=True)


def extract_packages(destination, cache, group, wanted):
    for line in (ROOT/f'dependencies/{group}-packages.sha256').read_text().splitlines():
        checksum, name = line.split()
        package = name.partition('_')[0]
        if package not in wanted:
            continue
        source = ROOT/'.local'/cache/name
        if digest(source) != checksum:
            raise ValueError(f'Changed {group} dependency: {package}')
        subprocess.run(['dpkg-deb', '-x', source, destination], check=True)
        wanted.remove(package)
    if wanted:
        raise ValueError(f'Missing {group} locks: {wanted}')


def copy_remote(local):
    # The normal development tree can also contain X11 capture, audio, build
    # tools and test data. Extract only the locked packages used by direct mode.
    capture = HeadlessCapture()
    remote = local/'remote'
    extract_packages(remote, 'remote-debs', 'remote', {'libvncserver1', 'novnc', 'python3-websockify'})
    extract_packages(remote, 'remote-debs', 'ci-desktop', {'libjpeg62-turbo'})
    for name in ('headless-capture', 'headless-capture.json'):
        shutil.copy2(ROOT/'.local/remote'/name, remote/name)
    return dict(capture='headless', headless_capture_sha256=capture.binary_sha256,
                novnc_assets=verify_novnc(local.parent))


def stage(candidate, version, commit):
    work = BundleWork()
    archive_revision(commit, candidate, work)
    local = candidate/'.local'
    local.mkdir()
    # Re-create the runtime with hashed binary wheels. Never ship the build
    # venv, credentials, browser profiles, CI reports or a maintainer's HOME.
    python = local/'venv/bin/python'
    subprocess.run(['/usr/bin/python3', '-m', 'venv', '--without-pip', local/'venv'], check=True)
    subprocess.run(['/usr/bin/python3', '-m', 'pip', '--python', python, 'install',
                    '--no-compile', '--require-hashes', '--only-binary=:all:', '--no-deps',
                    '--no-index', '--find-links', ROOT/'.local/devbox-wheels',
                    '-r', candidate/'dependencies/devbox-wheels.txt',
                    '-r', candidate/'shell/search-requirements.txt'], check=True)
    # venv's activation scripts, console scripts and creator metadata use
    # absolute build paths. The session only invokes the interpreter itself.
    for script in python.parent.iterdir():
        if not script.is_symlink():
            script.unlink()
    config = local/'venv/pyvenv.cfg'
    config.write_text(''.join(line for line in config.read_text().splitlines(keepends=True)
                              if line.startswith(('home = ', 'include-system-site-packages = ', 'version = '))))
    compat = (candidate/'dependencies/devbox-compat.txt').read_text().splitlines()
    extract_packages(local/'compat', 'compat-debs', 'compat', set(compat))
    for name in ('qt-wayland', 'terminal-vte', 'preview-runtimes', 'portal-runtimes', 'fonts-current'):
        source = (ROOT/'.local'/name).resolve(strict=True)
        shutil.copytree(source, local/name, symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
    validate_fonts(local/'fonts-current')
    for path in ('target/release/luma-compositor', '.local/files-placement/libfiles-placement.so',
                 '.local/session-lock/luma-lock'):
        (candidate/path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT/path, candidate/path)
    remote = copy_remote(local)
    subprocess.run(['/usr/bin/python3', '-EBs', 'scripts/qt_runtime.py'], check=True,
                   cwd=candidate, stdout=subprocess.DEVNULL)
    compile_applications(candidate, 'release', work)
    manifest = dict(schema=BUNDLE_SCHEMA, name=version, commit=commit, profile='release',
                    remote=remote, terminal=verify_vte_terminal(candidate),
                    payload=fingerprint(candidate, seal=True))
    (candidate/'bundle.json').write_text(json.dumps(manifest, indent=2)+'\n')
    (candidate/'bundle.json').chmod(0o444)


def package(output, version):
    parse(version)
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    if (os.getenv('GITHUB_SHA', commit) != commit or
            subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)):
        raise ValueError('Build the requested revision in a clean Git checkout')
    output.mkdir(parents=True, exist_ok=False)
    scratch = Path(tempfile.mkdtemp(dir=ROOT/'.local'))
    try:
        releases = Releases(scratch)
        candidate = Path(tempfile.mkdtemp(prefix='.build-stage-', dir=releases.versions))
        stage(candidate, version, commit)
        releases.publish(candidate, version)
        releases.export(version, output/ARCHIVE)
    finally:
        remove_worktree(scratch)
    write_launcher(output)
    write_installer(output, version)
    print(f'Packaged {version} from {commit}')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('version')
    cli.add_argument('output', type=Path)
    args = cli.parse_args()
    package(args.output.resolve(), args.version)
