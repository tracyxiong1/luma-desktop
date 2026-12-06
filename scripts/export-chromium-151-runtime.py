#!/usr/bin/env python3
"""Keep the verified Chromium 151 browser independently of its build tree."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path

from profile_record import write_private_json
from releasectl import (ROOT, BundleWork, bundle_lock, chromium_build_source,
                       copy_chromium_runtime, fingerprint, sync_directory)


LOCK = ROOT/'dependencies/chromium/compatibility-151.json'
STAGE_PREFIX = '.export-chromium-151-'
STAGE_LEASE = b'luma.chromium-151-export.v1\n'


def digest(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def export_runtime(build, destination):
    lock = json.loads(LOCK.read_text())
    patch = LOCK.with_name(lock['patch'])
    if digest(patch) != lock['patch_sha256']:
        raise ValueError('Chromium 151 patch differs from the compatibility lock')
    build = build.resolve(strict=True)
    destination = destination.parent.resolve(strict=True)/destination.name
    work = BundleWork()
    with work.signals(), bundle_lock(destination.parent, fcntl.LOCK_EX):
        work.recover(destination.parent, STAGE_PREFIX, STAGE_LEASE)
        if os.path.lexists(destination):
            raise FileExistsError(destination)
        source = chromium_build_source(build, lock['source_commit'], patch, work)
        if destination.is_relative_to(source):
            raise ValueError('The standalone runtime must be outside the Chromium checkout')
        for name, checksum in lock['binaries'].items():
            if digest(build/name) != checksum:
                raise ValueError(f'Build output differs from the verified Chromium 151 binary: {name}')
        with work.directory(destination.parent, STAGE_PREFIX, STAGE_LEASE) as staging:
            runtime = staging/'runtime'
            copy_chromium_runtime(source, build, runtime, work)
            for name, checksum in lock['binaries'].items():
                if digest(runtime/name) != checksum:
                    raise ValueError(f'Exported Chromium 151 binary differs from its source: {name}')
            version = work.output([str(runtime/'chrome'), '--version'], cwd=staging, text=True).strip()
            if version != f"Chromium {lock['version']}":
                raise ValueError(f'Unexpected exported browser version: {version}')
            manifest = {**lock, 'payload': fingerprint(runtime, seal=True)}
            runtime.chmod(0o555)
            write_private_json(staging/'runtime.json', manifest)
            sync_directory(runtime)
            sync_directory(staging)
            work.check()
            with work.defer_interrupt():
                staging.rename(destination)
                work.published = True
                sync_directory(destination.parent)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build', type=Path, help='verified Chromium 151 GN output directory')
    parser.add_argument('destination', type=Path, help='new directory for the standalone browser')
    args = parser.parse_args()
    print(json.dumps(export_runtime(args.build, args.destination), indent=2))


if __name__ == '__main__':
    main()
