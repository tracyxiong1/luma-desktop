"""Launch a prebuilt, user-local Luma Desktop from the release zipapp."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

from releasectl import BundleCancelled, BundleWork, Releases, sync_directory, version_name


def install(releases, command, launcher, archive, checksum, version):
    # The entry point is a symlink we own. Never replace a different user's
    # command, or a file that happens to have the same name.
    target = releases.store/'launcher.pyz'
    command.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with releases.locked('.devbox.lock'):
        existing = os.path.lexists(command)
        if existing and (not command.is_symlink() or command.readlink() != target):
            raise FileExistsError(f'{command} already exists. Move it aside before installing Luma.')
        work = BundleWork()
        with work.signals():
            manifest = releases.install(archive, checksum, work=work)
        if (manifest['name'] != version or manifest['profile'] != 'release'
                or manifest.get('remote', {}).get('capture') != 'headless'
                or not manifest['remote'].get('headless_capture_sha256')):
            raise ValueError('Expected the selected prebuilt browser desktop')
        with tempfile.TemporaryDirectory(dir=releases.store) as temporary:
            staged = Path(temporary)/'launcher.pyz'
            shutil.copyfile(launcher, staged)
            staged.chmod(0o700)
            with staged.open('rb') as stream:
                os.fsync(stream.fileno())
            previous = staged.with_name('previous.pyz')
            if target.exists():
                if target.is_symlink() or not target.is_file():
                    raise ValueError('Invalid installed launcher')
                os.link(target, previous)
            if not existing:
                command.symlink_to(target)
            try:
                staged.replace(target)
                sync_directory(releases.store)
                # Selection is atomic. Existing sessions keep their original
                # bundle lease and a repeat install keeps the rollback slot.
                releases.select(version)
            except BaseException:
                if not staged.exists():
                    if previous.exists():
                        previous.replace(target)
                    else:
                        target.unlink()
                if not existing and command.is_symlink() and command.readlink() == target:
                    command.unlink()
                raise
    print(f'Installed Luma Desktop {version} in {releases.store}')
    print(f'Run {shlex.quote(str(command))} start to open a desktop.')
    if shutil.which('luma') != str(command):
        print('To use "luma start" in this shell, run export PATH="$HOME/.local/bin:$PATH"')


def start(releases, args):
    options = ['--direct-desktop', '--session-profile', str(releases.store/'profile')]
    for enabled, flag in ((args.clipboard, '--with-remote-clipboard'), (args.files, '--with-remote-files'),
                          (args.low_bandwidth, '--low-bandwidth'), (args.restore_apps, '--restore-apps'),
                          (args.restore_documents, '--restore-documents')):
        if enabled:
            options.append(flag)
    print('Keep this terminal open. Press Ctrl+C to stop. The session directory follows.\n'
          'Open the private link in its remote-url file. From another computer, forward the port over SSH.',
          flush=True)
    releases.launch(None, options)


def main(argv):
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('Use the Debian 12 system Python 3.11 interpreter.')
    home = Path.home()
    location = home/'.local/share/luma-desktop/devbox'
    if argv[:1] == ['--install'] and len(argv) == 4:
        install(Releases(location), home/'.local/bin/luma', Path(sys.argv[0]),
                Path(argv[1]), argv[2], version_name(argv[3]))
        return
    cli = argparse.ArgumentParser(prog='luma', description=__doc__)
    cli.add_argument('--version', action='store_true', help='show the active desktop version')
    commands = cli.add_subparsers(dest='command')
    launch = commands.add_parser('start', help='run a browser desktop in this terminal')
    launch.add_argument('--clipboard', action='store_true', help='enable manual clipboard transfers')
    launch.add_argument('--files', action='store_true', help='enable file transfers')
    launch.add_argument('--low-bandwidth', action='store_true', help='start with HD off')
    launch.add_argument('--restore-apps', action='store_true', help='restore supported apps')
    launch.add_argument('--restore-documents', action='store_true', help='restore supported documents')
    commands.add_parser('status', help='show the active and previous versions')
    commands.add_parser('rollback', help='select the previous desktop for the next start')
    args = cli.parse_args(argv)
    releases = Releases(location)
    if args.version:
        print(releases.state()['active'] or 'No desktop installed')
    elif args.command == 'start':
        start(releases, args)
    elif args.command == 'status':
        print(json.dumps(releases.state()))
    elif args.command == 'rollback':
        with releases.locked('.devbox.lock'):
            print('Selected', releases.select(None)['active'])
    else:
        cli.print_help()


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except BundleCancelled as error:
        sys.exit(128 + error.signum)
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f'luma: {error}')
