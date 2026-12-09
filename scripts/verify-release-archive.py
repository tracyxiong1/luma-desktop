#!/usr/bin/env python3
"""Transfer sealed releases to an independent store through the public CLI."""
import argparse
from contextlib import ExitStack
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import tarfile
import tempfile
from unittest.mock import patch

from release_archive import pack, unpack
from releasectl import copy_sealed_chromium_file, fingerprint, remove_worktree, reuse_sealed_runtime
from validation import wait


ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def argv(store, *arguments):
    return ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(store), *arguments]


def command(store, *arguments, failure=''):
    result = subprocess.run(argv(store, *arguments), capture_output=True, text=True, timeout=180)
    if failure:
        assert result.returncode == 1 and failure in result.stderr, result
        return {}
    assert result.returncode == 0, result
    return json.loads(result.stdout)


def fixture(path, entries):
    with tarfile.open(path, 'w:gz') as archive:
        for name, kind, value in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.mode = 0o555 if member.isdir() else 0o444
            if member.isfile():
                member.size = len(value)
                archive.addfile(member, io.BytesIO(value))
            else:
                member.linkname = value
                archive.addfile(member)
    return sha(path)


def verify_shared_chromium_files(base):
    source, target, restored = (base/name for name in ('chromium-source', 'chromium-target', 'chromium-restored'))
    source.mkdir()
    chrome = source/'chrome'
    chrome.write_bytes(b'locked executable')
    chrome.chmod(0o755)
    (source/'helper').symlink_to('chrome')
    expected = fingerprint(source, seal=True)
    shutil.copytree(source, target, symlinks=True, copy_function=copy_sealed_chromium_file)
    assert (target/'chrome').samefile(chrome) and (target/'helper').is_symlink()
    assert fingerprint(target, seal=True) == fingerprint(source) == expected

    with patch('releasectl.os.link', side_effect=OSError(errno.EXDEV, 'different device')):
        copied = Path(copy_sealed_chromium_file(chrome, base/'cross-device'))
    assert not copied.samefile(chrome) and sha(copied) == sha(chrome)
    assert copied.stat().st_mode == chrome.stat().st_mode

    archive = base/'linked-chromium.tar.gz'
    with archive.open('wb') as output:
        pack(target, output)
    remove_worktree(source)
    assert fingerprint(target) == expected and os.access(target/'chrome', os.X_OK)
    restored.mkdir()
    unpack(archive, sha(archive), restored)
    assert fingerprint(restored) == expected and not (restored/'chrome').samefile(target/'chrome')


def verify_matching_runtime_files(base):
    source, target = base/'runtime-source', base/'runtime-target'
    for bundle in (source, target):
        local = bundle/'.local'
        local.mkdir(parents=True)
        for name in ('matching', 'changed', 'mode', 'fallback'):
            (local/name).write_bytes(b'abc')
        (local/'alias').symlink_to('matching')
    original, runtime = source/'.local', target/'.local'
    (runtime/'changed').write_bytes(b'xyz')
    (runtime/'mode').chmod(0o755)
    expected = fingerprint(target, seal=True)
    old_payload = fingerprint(source, seal=True)
    runtime.chmod(0o755)
    with patch('releasectl.os.link', side_effect=OSError(errno.EXDEV, 'different device')):
        reuse_sealed_runtime(target, source)
    assert not (runtime/'fallback').samefile(original/'fallback')
    reuse_sealed_runtime(target, source)
    assert (runtime/'matching').samefile(original/'matching')
    assert (runtime/'alias').is_symlink() and (runtime/'alias').readlink() == Path('matching')
    for name in ('changed', 'mode'):
        assert not (runtime/name).samefile(original/name)
    assert fingerprint(target, seal=True) == expected and fingerprint(source) == old_payload
    remove_worktree(source)
    assert fingerprint(target) == expected


def verify_install_recovery(archive):
    base = Path(tempfile.mkdtemp(prefix='release-install-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    target = base/'installed'
    checksum = sha(archive)
    files = ('scripts/releasectl.py', 'scripts/release_archive.py', 'scripts/verify-release-archive.py')
    result = dict(passed=False, checks=[], signals=[], archive_sha256=checksum,
                  source_sha256={name: sha(ROOT/name) for name in files})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    def interrupt(signum, *, sealed=False):
        installer = None
        try:
            with ExitStack() as blockers:
                if sealed:
                    guard = blockers.enter_context((target/'.lock').open('ab'))
                    fcntl.flock(guard, fcntl.LOCK_EX)
                installer = subprocess.Popen(argv(target, 'install', str(archive), '--sha256', checksum),
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

                def unpacking():
                    if installer.poll() is not None:
                        raise AssertionError(f'installer exited before {signum.name}: {installer.communicate()}')
                    for path in (target/'versions').glob('.install-*'):
                        if not path.is_dir() or path == legacy:
                            continue
                        if sealed:
                            if path.stat().st_mode & 0o222 == 0:
                                return path
                        elif any(item.is_file() for item in path.rglob('*')):
                            return path
                    return None

                candidate = wait(unpacking, 'the actual installer reaches the interruption point', 160)
                installer.send_signal(signum)
            stdout, stderr = installer.communicate(timeout=60)
            receipt = dict(signal=signum.name, sealed=sealed, exit=installer.returncode,
                           stdout=stdout, stderr=stderr, payload_left=candidate.exists(),
                           lease_left=candidate.with_suffix('.lease').exists())
            result['signals'].append(receipt)
            return candidate, receipt
        finally:
            if installer is not None and installer.poll() is None:
                installer.kill()
                installer.communicate(timeout=10)

    try:
        selection = command(target, 'status')
        legacy = target/'versions/.install-legacy'
        legacy.mkdir()
        (legacy/'note').write_text('old unowned content')

        for signum in (signal.SIGTERM, signal.SIGINT):
            _, receipt = interrupt(signum)
            assert receipt['exit'] == 128 + signum and 'installation cancelled' in receipt['stderr'], receipt
            assert not receipt['payload_left'] and not receipt['lease_left'], receipt
            assert command(target, 'status') == selection
            assert set((target/'versions').iterdir()) == {legacy}
            record(f'{signum.name} during real extraction removes the unfinished payload and leaves selection unchanged')

        _, receipt = interrupt(signal.SIGTERM, sealed=True)
        assert receipt['exit'] == 128 + signal.SIGTERM and 'installation cancelled' in receipt['stderr'], receipt
        assert not receipt['payload_left'] and not receipt['lease_left'], receipt
        assert set((target/'versions').iterdir()) == {legacy} and command(target, 'status') == selection
        record('SIGTERM while waiting to publish removes the read-only candidate without selecting it')

        abandoned, receipt = interrupt(signal.SIGKILL, sealed=True)
        assert receipt['exit'] == -signal.SIGKILL and receipt['payload_left'] and receipt['lease_left'], receipt
        assert command(target, 'status') == selection
        assert set((target/'versions').iterdir()) == {legacy, abandoned, abandoned.with_suffix('.lease')}
        record('SIGKILL after sealing leaves only the identified unpublished payload and its lease')

        command(target, 'install', str(base/'missing.tar.gz'), '--sha256', checksum, failure='No such file')
        assert set((target/'versions').iterdir()) == {legacy} and (legacy/'note').read_text() == 'old unowned content'
        assert command(target, 'status') == selection
        record('the next install reclaims the sealed orphan before archive I/O and preserves unowned directories')

        manifest = command(target, 'install', str(archive), '--sha256', checksum)
        name = manifest['name']
        installed = target/'versions'/name
        identity = installed.stat().st_ino
        assert command(target, 'status') == selection
        selected = command(target, 'activate', name)
        assert command(target, 'install', str(archive), '--sha256', checksum) == manifest
        assert installed.stat().st_ino == identity and command(target, 'status') == selected
        assert set((target/'versions').iterdir()) == {legacy, installed}
        result.update(passed=True, manifest=manifest, target=str(target))
        record('the real archive installs and activates, and a retry reuses its sealed version without surplus payloads')
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


def verify_export_recovery(source, name):
    base = Path(tempfile.mkdtemp(prefix='release-export-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    destination = base/'desktop.tar.gz'
    files = ('scripts/releasectl.py', 'scripts/release_archive.py', 'scripts/verify-release-archive.py')
    result = dict(passed=False, checks=[], signals=[], source_sha256={path: sha(ROOT/path) for path in files})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    def interrupt(signum, *, named_fallback=False):
        args = argv(source, 'export', name, str(destination))
        if named_fallback:
            # Exercise the compatibility path in this owned child only.
            args[2:2] = ['-c', 'import os, runpy, sys; del os.O_TMPFILE; '
                         'sys.argv = sys.argv[1:]; '
                         'sys.path.insert(0, os.path.dirname(sys.argv[0])); '
                         'runpy.run_path(sys.argv[0], run_name="__main__")']
        exporter = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            def writing():
                if exporter.poll() is not None:
                    raise AssertionError(f'exporter exited before {signum.name}: {exporter.communicate()}')
                for fd in (Path('/proc')/str(exporter.pid)/'fd').iterdir():
                    try:
                        opened = Path(os.readlink(fd))
                        info = fd.stat()
                    except FileNotFoundError:
                        continue
                    if opened.parent == base and stat.S_ISREG(info.st_mode) and info.st_size >= 4 * 1024 * 1024:
                        return info.st_size
                return None

            written = wait(writing, 'the real exporter writes compressed archive data', 90)
            names_during = sorted(path.name for path in base.iterdir())
            exporter.send_signal(signum)
            stdout, stderr = exporter.communicate(timeout=15)
        finally:
            if exporter.poll() is None:
                exporter.kill()
                exporter.communicate(timeout=10)
        attempt = dict(signal=signum.name, named_fallback=named_fallback, exit=exporter.returncode,
                       bytes_written=written, names_during=names_during, residue=sorted(path.name for path in base.iterdir()),
                       stdout=stdout, stderr=stderr)
        result['signals'].append(attempt)
        return attempt

    try:
        original = command(source, 'status')
        for signum in (signal.SIGTERM, signal.SIGKILL):
            attempt = interrupt(signum)
            expected_exit = -signum if signum == signal.SIGKILL else 128 + signum
            assert attempt['exit'] == expected_exit and not attempt['residue'], attempt
            assert not attempt['names_during'], attempt
            record(f'{signum.name} leaves no partial archive in the actual export directory')

        if hasattr(os, 'O_TMPFILE'):
            attempt = interrupt(signal.SIGTERM, named_fallback=True)
            assert attempt['exit'] == 143 and len(attempt['names_during']) == 1 and not attempt['residue'], attempt
            record('SIGTERM cleans the compatibility temporary file when anonymous output is unavailable')

        output = command(source, 'export', name, str(destination))
        assert output['sha256'] == sha(destination) and destination.stat().st_mode & 0o777 == 0o600
        command(source, 'export', name, str(destination), failure='Archive already exists')
        assert output['sha256'] == sha(destination) and command(source, 'status') == original
        assert sorted(path.name for path in base.iterdir()) == [destination.name]
        result.update(passed=True, archive=output, archive_bytes=destination.stat().st_size)
        record('the completed archive has the reported digest and a second export preserves its bytes')
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--source-store', type=Path)
    modes.add_argument('--interrupt-install', type=Path, metavar='ARCHIVE', help='check cancel and retry using a real sealed archive')
    parser.add_argument('--interrupt-export', metavar='BUNDLE', help='check export interruption in a new destination')
    args = parser.parse_args()
    if args.interrupt_export:
        if not args.source_store:
            parser.error('--interrupt-export requires --source-store')
        verify_export_recovery(args.source_store.resolve(strict=True), args.interrupt_export)
        return
    if args.interrupt_install:
        verify_install_recovery(args.interrupt_install.resolve(strict=True))
        return
    source = args.source_store.resolve(strict=True)
    base = Path(tempfile.mkdtemp(prefix='release-archive-', dir=ROOT/'.local/verification'))
    target = base/'installed'
    print(f'Install store: {target}', flush=True)
    test_source = ('scripts/releasectl.py', 'scripts/release_archive.py', 'scripts/verify-release-archive.py')
    result = dict(passed=False, checks=[], destination=str(target),
                  source_sha256={name: sha(ROOT/name) for name in test_source})

    def record(name, **detail):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **detail))

    try:
        verify_shared_chromium_files(base)
        record('readonly runtime files share storage, survive source removal and unpack as independent files')
        verify_matching_runtime_files(base)
        record('runtime sharing requires equal sealed modes and contents and leaves symlinks intact')
        prior = command(source, 'status')
        blank = command(target, 'status')
        packages = {}
        for name in ('before', 'after'):
            archive = base/(name+'.tar.gz')
            info = command(source, 'export', name, str(archive))
            assert info['sha256'] == sha(archive)
            packages[name] = archive, info['sha256']
        record('both sealed release payloads export as separate archives with matching digests',
               archives={k: dict(path=str(path), sha256=digest, bytes=path.stat().st_size)
                         for k, (path, digest) in packages.items()})

        archive, checksum = packages['before']
        command(source, 'export', 'before', str(archive), failure='Archive already exists')
        assert sha(archive) == checksum
        command(target, 'install', str(archive), '--sha256', '0'*64, failure='SHA-256 mismatch')
        assert not list((target/'versions').iterdir()) and command(target, 'status') == blank
        record('export preserves an existing archive and a checksum mismatch publishes no version')

        malicious = base/'unsafe-entries.tar.gz'
        sentinel = base/'unchanged'
        sentinel.write_bytes(b'original data')
        for entries, refusal in [
            ([('../unchanged', tarfile.REGTYPE, b'changed')], 'Unsafe, duplicate or out-of-order'),
            ([('linked', tarfile.SYMTYPE, '.'), ('linked/file', tarfile.REGTYPE, b'changed')],
             'Unsafe, duplicate or out-of-order'),
            ([('linked', tarfile.SYMTYPE, str(sentinel))], 'outside the allowed host runtime'),
            ([('relative', tarfile.SYMTYPE, '..')], 'escapes its directory'),
            ([('hard', tarfile.LNKTYPE, 'unchanged')], 'Unsupported bundle archive entry'),
            ([('same', tarfile.REGTYPE, b'a'), ('same', tarfile.REGTYPE, b'b')],
             'Unsafe, duplicate or out-of-order'),
        ]:
            digest = fixture(malicious, entries)
            command(target, 'install', str(malicious), '--sha256', digest, failure=refusal)
            assert not list((target/'versions').iterdir()) and sentinel.read_bytes() == b'original data'
        record('six unsafe archive layouts leave the destination store and external files intact')

        manifest = source/'versions/before/bundle.json'
        digest = fixture(malicious, [('bundle.json', tarfile.REGTYPE, manifest.read_bytes())])
        command(target, 'install', str(malicious), '--sha256', digest, failure='Bundle files or manifest changed')
        assert not list((target/'versions').iterdir())
        record('an archive matching its supplied transport checksum still needs the complete sealed payload')

        for name, (archive, checksum) in packages.items():
            original = source/'versions'/name
            installed = target/'versions'/name
            release = command(target, 'install', str(archive), '--sha256', checksum)
            assert release == json.loads((original/'bundle.json').read_bytes())
            assert (installed/'bundle.json').read_bytes() == (original/'bundle.json').read_bytes()
            for relative in ('target/release/luma-compositor', '.local/remote-exporter/bin/x11vnc',
                             '.local/qt-wayland/lib/libQt6WaylandClient.so.6', 'remote/viewer.js'):
                assert not (installed/relative).samefile(original/relative)
                assert sha(installed/relative) == sha(original/relative)
        assert command(target, 'status') == blank and command(source, 'status') == prior
        record('both archives install exactly the sealed manifests and use independent files with no selection change')

        archive, checksum = packages['before']
        installed = target/'versions/before'
        identity = installed.stat().st_ino
        expected = json.loads((installed/'bundle.json').read_bytes())
        receipt = target/'.archive-receipts/before.json'
        previous_receipt = receipt.read_bytes(), receipt.stat().st_ino
        assert command(target, 'install', str(archive), '--sha256', checksum) == expected
        assert (receipt.read_bytes(), receipt.stat().st_ino) == previous_receipt
        command(target, 'install', str(packages['after'][0]), '--sha256', checksum, failure='SHA-256 mismatch')
        assert installed.stat().st_ino == identity and command(target, 'status') == blank
        record('reinstall verifies the archive and reuses the same installed directory and receipt')

        receipt.unlink()
        assert command(target, 'install', str(archive), '--sha256', checksum) == expected
        assert receipt.read_bytes() == previous_receipt[0]
        assert installed.stat().st_ino == identity and command(target, 'status') == blank
        assert sorted(path.name for path in (target/'versions').iterdir()) == ['after', 'before']
        record('reinstall verifies an older installation without a receipt and records it without replacement')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
