"""Content-addressed portal D-Bus dependency; separate from the pinned Qt build."""
import hashlib
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
LOCK=ROOT/'dependencies/portal/source.json'


def digest(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_lock():
    lock=json.loads(LOCK.read_text())
    if lock['schema']!='luma.portal-runtime.v1':raise ValueError('Unsupported preview dependency lock')
    return lock


def location(lock):return ROOT/'.local/portal-runtimes'/lock['sha256']


def verify(directory=None):
    lock=load_lock();directory=Path(directory)if directory else location(lock)
    if not directory.is_dir():raise RuntimeError('Portal D-Bus support is not prepared.')
    for name,expected in lock['files'].items():
        path=directory/name
        if path.is_symlink()or not path.is_file()or digest(path)!=expected:
            raise RuntimeError('Portal D-Bus support does not match the dependency lock: '+name)
    return directory


def prepare():
    lock=load_lock();target=location(lock)
    if target.exists():return verify(target)
    # Online setup is separate from per-session dependency verification.
    import os
    import shutil
    import tempfile
    import urllib.request
    import zipfile
    target.parent.mkdir(parents=True,exist_ok=True)
    wheel=ROOT/'.local/downloads'/lock['wheel'];wheel.parent.mkdir(parents=True,exist_ok=True)
    if not wheel.exists():
        download=wheel.with_suffix('.download')
        try:
            with urllib.request.urlopen(lock['url'],timeout=60)as response,download.open('wb')as output:shutil.copyfileobj(response,output)
            if digest(download)!=lock['sha256']:raise ValueError('Portal wheel checksum mismatch')
            os.replace(download,wheel)
        finally:download.unlink(missing_ok=True)
    if digest(wheel)!=lock['sha256']:raise ValueError('Portal wheel checksum mismatch')
    stage=Path(tempfile.mkdtemp(prefix='prepare-',dir=target.parent))
    try:
        with zipfile.ZipFile(wheel)as archive:
            for name in lock['files']:
                path=Path(name)
                if path.is_absolute()or '..'in path.parts:raise ValueError('Unsafe wheel member')
                destination=stage/path;destination.parent.mkdir(parents=True,exist_ok=True);destination.write_bytes(archive.read(name))
        verify(stage)
        for parent,dirs,files in os.walk(stage,topdown=False):
            for name in files:(Path(parent)/name).chmod(0o444)
            Path(parent).chmod(0o555)
        try:stage.rename(target)
        except FileExistsError:verify(target)
    finally:
        if stage.exists():
            for parent,dirs,files in os.walk(stage):Path(parent).chmod(0o700)
            shutil.rmtree(stage)
    return target


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--check',action='store_true');args=parser.parse_args()
    target=verify()if args.check else prepare();lock=load_lock()
    print(json.dumps(dict(directory=str(target),version=lock['version'],sha256=lock['sha256'],files=len(lock['files']))))


if __name__=='__main__':main()
