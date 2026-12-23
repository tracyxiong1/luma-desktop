#!/usr/bin/env python3
"""Build only Luma's RFB adapter against the pinned Debian LibVNCServer."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT/'.local/remote'
SOURCE = ROOT/'remote/headless_capture.c'
LOCK = ROOT/'dependencies/remote-exporter/source.json'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--depot', type=Path, default=ROOT/'.local/remote-debs')
    args = parser.parse_args()
    lock = json.loads(LOCK.read_text())
    headers = next(row for row in lock['archives'] if row.get('package') == 'libvncserver-dev')
    library = next(row for row in lock['runtime_packages'] if row['file'].startswith('libvncserver1_'))
    binary = ROOT/library['installed']
    if sha(binary) != library['member_sha256']:
        raise RuntimeError('Prepare the locked Debian remote runtime first')
    inputs = {str(path.relative_to(ROOT)): sha(path) for path in (SOURCE, LOCK, Path(__file__).resolve())}
    with tempfile.TemporaryDirectory(dir=REMOTE, prefix='.capture-') as temp:
        work = Path(temp)
        package = work/headers['file']
        shutil.copyfile(args.depot/package.name, package)
        if sha(package) != headers['sha256']:
            raise RuntimeError('LibVNCServer headers differ from the lock')
        subprocess.run(['/usr/bin/dpkg-deb', '-x', package, work], check=True)
        output = work/'headless-capture'
        subprocess.run(['/usr/bin/cc', '-std=c11', '-pthread', '-Wall', '-Wextra', '-Werror', '-O2',
                        '-fstack-protector-strong', '-D_FORTIFY_SOURCE=2', '-Wl,-z,relro,-z,now',
                        '-I', work/'usr/include', SOURCE, binary, '-ldl', '-o', output], check=True)
        if any(sha(ROOT/name) != expected for name, expected in inputs.items()):
            raise RuntimeError('Luma capture sources changed during build')
        result = dict(inputs=inputs, binary_sha256=sha(output), headers_sha256=headers['sha256'])
        manifest = work/'headless-capture.json'
        manifest.write_text(json.dumps(result, indent=2)+'\n')
        output.replace(REMOTE/output.name)
        manifest.replace(REMOTE/manifest.name)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
