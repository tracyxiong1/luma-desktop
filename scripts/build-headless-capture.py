#!/usr/bin/env python3
"""Build only Luma's RFB adapter against the pinned Debian LibVNCServer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
    parser.add_argument('--check-scroll-copy', action='store_true',
                        help='exercise RFB copies, damage and refinement before publishing the adapter')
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

        def build(source, output):
            subprocess.run(['/usr/bin/cc', '-std=c11', '-pthread', '-Wall', '-Wextra', '-Werror', '-O2',
                            '-fstack-protector-strong', '-D_FORTIFY_SOURCE=2', '-Wl,-z,relro,-z,now',
                            '-I', work/'usr/include', source, binary, '-ldl', '-o', output], check=True)

        output = work/'headless-capture'
        build(SOURCE, output)
        if args.check_scroll_copy:
            test = ROOT/'scripts/verify-scroll-copy.c'
            before = sha(test)
            runner = work/'verify-scroll-copy'
            build(test, runner)
            subprocess.run([runner], check=True, cwd=work, stdout=sys.stderr, timeout=120,
                           env=dict(os.environ, LD_LIBRARY_PATH=str(binary.parent)))
            if sha(test) != before or sha(binary) != library['member_sha256']:
                raise RuntimeError('RFB verification inputs changed during the check')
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
