#!/usr/bin/env python3
"""Transfer sealed releases to an independent store through the public CLI."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def command(store, *arguments, failure=''):
    result = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(store), *arguments],
                            capture_output=True, text=True, timeout=180)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-store', type=Path, required=True)
    args = parser.parse_args()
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
