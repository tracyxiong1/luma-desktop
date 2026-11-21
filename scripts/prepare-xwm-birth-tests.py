#!/usr/bin/env python3
"""Prepare a separate, locked Smithay test graph; never modify product sources."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    destination = args.output.resolve()
    subprocess.run([sys.executable, str(ROOT / 'scripts/bootstrap-smithay.py'), '--check'], check=True)
    destination.mkdir(parents=True, exist_ok=False)
    source = ROOT / '.local/smithay-patched'
    test_data = ROOT / 'dependencies/smithay/tests'
    shutil.copytree(source, destination / 'smithay',
                    ignore=shutil.ignore_patterns('target', '.git'))
    manifest = destination / 'smithay/Cargo.toml'
    text = manifest.read_text()
    for name in ['clap', 'criterion', 'image']:
        text, count = re.subn(r'\[dev-dependencies\.' + name + r'\]\n.*?(?=\n\[)',
                              '', text, flags=re.S)
        if count != 1:
            raise RuntimeError('expected one private-only dependency removal: ' + name)
    manifest.write_text(text)
    winit = str(ROOT / '.local/winit-patched')
    client_toolkit = str(ROOT / '.local/smithay-client-toolkit-patched')
    (destination / 'Cargo.toml').write_text(
        '[workspace]\nmembers = ["smithay"]\nresolver = "2"\n\n'
        '[patch.crates-io]\n'
        'winit = { path = ' + json.dumps(winit) + ' }\n'
        'smithay-client-toolkit = { path = ' + json.dumps(client_toolkit) + ' }\n')
    shutil.copyfile(test_data / 'Cargo.lock', destination / 'Cargo.lock')
    for name in ['initial-create-map.patch', 'late-serial.patch']:
        with (test_data / name).open('rb') as patch:
            subprocess.run(['patch', '--batch', '-p1'], cwd=destination / 'smithay',
                           stdin=patch, check=True)
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    record = dict(scope='private test dependency graph, not product graph',
                  product_lock_sha256=digest(ROOT / 'dependencies/smithay/source.json'),
                  private_lock_sha256=digest(destination / 'Cargo.lock'),
                  patches={name: digest(test_data / name)
                           for name in ['initial-create-map.patch', 'late-serial.patch']})
    (destination / 'preparation.json').write_text(json.dumps(record, indent=2) + '\n')
    print(json.dumps(record))


if __name__ == '__main__':
    main()
