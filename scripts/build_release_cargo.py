"""Build the archived compositor and native helpers in a stable producer workspace."""
import argparse
import fcntl
import filecmp
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess


ROOT = Path(__file__).resolve().parents[1]
PATCHED = ('smithay', 'smithay-client-toolkit', 'winit')
INPUTS = ('Cargo.toml', 'Cargo.lock', 'rust-toolchain.toml', '.cargo', 'crates', 'protocols',
          'scripts/build_native_helpers.py', 'files/window_placement_client.c', 'session-lock',
          'dependencies/native-packages.sha256', 'dependencies/locker-build-packages.sha256',
          '.local/sysroot', *(f'.local/{name}-patched' for name in PATCHED))
HELPERS = {
    'files-placement': '.local/files-placement/libfiles-placement.so',
    'session-lock': '.local/session-lock/luma-lock',
}


def discard(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def mirror(source, destination):
    if source.is_symlink():
        target = source.readlink()
        if destination.is_symlink() and destination.readlink() == target:
            return
        discard(destination)
        destination.symlink_to(target)
    elif source.is_dir():
        if destination.is_symlink() or not destination.is_dir():
            discard(destination)
            destination.mkdir(parents=True)
        names = {item.name for item in source.iterdir()}
        for item in destination.iterdir():
            if item.name not in names:
                discard(item)
        for name in names:
            mirror(source/name, destination/name)
    else:
        if (not destination.is_symlink() and destination.is_file()
                and filecmp.cmp(source, destination, shallow=False)):
            if source.stat().st_mode != destination.stat().st_mode:
                shutil.copymode(source, destination)
            return
        discard(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Keep unchanged file times. A changed archived input must be newer
        # than Cargo's last build even when staging an older Git revision.
        shutil.copyfile(source, destination)
        shutil.copymode(source, destination)


def environment(workspace):
    env = dict(os.environ)
    for key in ('CARGO_HOME', 'RUSTUP_HOME'):
        env[key] = str(Path(env[key]).resolve(strict=True))
    local = ROOT/'.local'
    path = [item for item in env['PATH'].split(os.pathsep) if not Path(item).is_relative_to(local)]
    env['PATH'] = os.pathsep.join([str(Path(env['CARGO_HOME'])/'bin'), *path])
    sysroot = local/'sysroot'
    for key in ('PKG_CONFIG_PATH', 'PKG_CONFIG_SYSROOT_DIR', 'LIBRARY_PATH', 'LD_LIBRARY_PATH'):
        paths = [Path(item) if item else None for item in env[key].split(os.pathsep)]
        env[key] = os.pathsep.join(
            str(workspace/'.local/sysroot'/path.relative_to(sysroot)) if path and path.is_relative_to(sysroot)
            else str(path) if path else '' for path in paths)
    env['CARGO_TARGET_DIR'] = str(workspace/'target')
    return env


def configuration(workspace, env, profile):
    # Keep one profile and dependency graph on disk. Source-only edits use
    # Cargo's own dependency tracking within this stable workspace.
    digest = hashlib.sha256(profile.encode())
    digest.update(Path(__file__).read_bytes())
    digest.update(subprocess.check_output(['rustc', '-vV'], cwd=workspace, env=env))
    paths = [workspace/'Cargo.lock', workspace/'rust-toolchain.toml', workspace/'Cargo.toml']
    for relative in ('.cargo', '.local/sysroot'):
        paths.extend(path for path in (workspace/relative).rglob('*') if path.is_file() or path.is_symlink())
    paths.extend((workspace/'crates').rglob('Cargo.toml'))
    paths.extend(workspace/f'.local/{name}-patched/Cargo.toml' for name in PATCHED)
    for path in sorted(paths):
        digest.update(os.fsencode(path.relative_to(workspace)) + b'\0')
        if path.is_symlink():
            digest.update(os.fsencode(path.readlink()))
        if path.is_file():
            with path.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
    return digest.hexdigest()


def build_helpers(workspace, env, lock):
    # Reuse the same locked package downloads without copying them into each
    # build workspace. The native builder checks each archive it consumes.
    downloads = workspace/'.local/downloads'
    depot = (ROOT/'.local/downloads').resolve(strict=True)
    if not downloads.is_symlink() or downloads.readlink() != depot:
        discard(downloads)
        downloads.symlink_to(depot, target_is_directory=True)
    for component, relative in HELPERS.items():
        subprocess.run(['/usr/bin/python3', '-B', 'scripts/build_native_helpers.py', component],
                       cwd=workspace, env=env, check=True, pass_fds=(lock,))
        output = ROOT/relative
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(workspace/relative, output)


def build(cache, profile):
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Use a private, user-owned Cargo release cache')
    lock = os.open(cache/'.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, 'wb') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        workspace = cache/'workspace'
        for relative in INPUTS:
            source, destination = ROOT/relative, workspace/relative
            if source.exists() or source.is_symlink():
                mirror(source, destination)
            else:
                discard(destination)
        env = environment(workspace)
        build_helpers(workspace, env, guard.fileno())
        stamp = cache/'configuration'
        key = configuration(workspace, env, profile)
        if not stamp.is_file() or stamp.read_text() != key:
            discard(workspace/'target')
            stamp.write_text(key)

        cargo = ['cargo', 'build', '--locked']
        if profile == 'release':
            cargo.append('--release')
        # Keep the lock through Cargo's own lifetime if the Python parent
        # is interrupted while a compiler is still using this workspace.
        subprocess.run(cargo, cwd=workspace, env=env, check=True, pass_fds=(guard.fileno(),))
        # Copy while holding the cache lock so another stage cannot replace
        # the selected binary. No mutable cache path or hard link is shipped.
        output = Path(os.environ['CARGO_TARGET_DIR'])/profile/'luma-compositor'
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(workspace/'target'/profile/output.name, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--release', action='store_true')
    args = parser.parse_args()
    build(args.cache, 'release' if args.release else 'debug')


if __name__ == '__main__':
    main()
