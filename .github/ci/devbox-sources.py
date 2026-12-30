"""Supply matching upstream archives and the exact Luma sources next to the binary."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT/'.local'


def verify(path, sha):
    with path.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != sha:
            raise ValueError(f'Source archive mismatch: {path.name}')
    return path


def fetch(line):
    sha, url = line.split()
    cache = LOCAL/'devbox-sources'
    cache.mkdir(exist_ok=True)
    target = cache/Path(url).name
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=cache) as temp:
            download = Path(temp)/target.name
            subprocess.run(['curl', '-q', '-fsSL', '--proto', '=https', '--retry', '3',
                            '--max-time', '300', url, '-o', download], check=True)
            verify(download, sha).replace(target)
    return verify(target, sha)


def crates():
    # Package only archives matched to the dependency graph of this build.
    # Never copy the producer's Cargo home, configuration or credentials.
    lock = tomllib.loads((ROOT/'Cargo.lock').read_text())
    versions = {(p['name'], p['version']): p for p in lock['package']}
    tree = subprocess.check_output(['cargo', 'tree', '--locked', '--offline', '--prefix', 'none',
                                    '--edges', 'normal,build', '--format', '{p}'], cwd=ROOT, text=True)
    for name, version in sorted({tuple(line.split()[:2]) for line in tree.splitlines()}):
        if name == 'luma-compositor':
            continue
        item = versions[name, version.removeprefix('v')]
        if 'checksum' in item:
            archive, = (LOCAL/'cargo/registry/cache').glob(f"*/{name}-{item['version']}.crate")
            yield verify(archive, item['checksum'])
        else:
            source = json.loads((ROOT/f'dependencies/{name}/source.json').read_text())
            yield verify(LOCAL/'downloads'/source['archive'], source['sha256'])


def collect(output):
    sources = (ROOT/'dependencies/devbox-sources.sha256').read_text().splitlines()
    with tarfile.open(output/'luma-sources.tar', 'x') as archive, tempfile.TemporaryDirectory() as temp:
        project = Path(temp)/'luma.tar.gz'
        subprocess.run(['git', 'archive', '-o', project, 'HEAD'], cwd=ROOT, check=True)
        archive.add(project, arcname=project.name)
        for crate in crates():
            archive.add(crate, arcname='crates/'+crate.name)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for path in pool.map(fetch, sources):
                archive.add(path, arcname='upstream/'+path.name)
    print('Collected Luma, Rust, Qt, PySide and Debian sources.')


if __name__ == '__main__':
    collect(Path(sys.argv[1]))
