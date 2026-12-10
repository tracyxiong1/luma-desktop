"""Prepare a locked user-local standard portal frontend without system install."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT=Path(__file__).resolve().parents[1]
LOCK=ROOT/'dependencies/portal/frontend.json'


def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def lock():
    data=json.loads(LOCK.read_text())
    if data['schema']!='luma.portal-frontend.v1':raise ValueError('Unsupported portal frontend lock')
    return data
def location():return ROOT/'.local/portal-builds'/digest(LOCK)


def bundled_version(root=ROOT):
    try:
        value = json.loads((root/'bundle.json').read_text())
    except FileNotFoundError:
        return None
    return value.get('portal', {}).get('version')


def default_version(root=ROOT):
    try:
        version = (root/'dependencies/portal/default-version').read_text().strip()
    except FileNotFoundError:
        return None
    if version != '1.22.1':
        raise ValueError(f'Unsupported default Portal version: {version!r}')
    return version


def verify(directory=None):
    directory=Path(directory)if directory else location()
    for name,expected in lock()['files'].items():
        path=directory/name
        if 'link'in expected:
            if not path.is_symlink()or os.readlink(path)!=expected['link']:raise ValueError('Portal frontend link mismatch: '+name)
        elif path.is_symlink()or not path.is_file()or digest(path)!=expected['sha256']or bool(path.stat().st_mode&0o111)!=expected['executable']:
            raise ValueError('Portal frontend file mismatch: '+name)
    return directory


def prepare():
    target=location()
    if target.exists():return verify(target)
    data=lock();cache=ROOT/'.local/portal-debs';cache.mkdir(parents=True,exist_ok=True)
    for package in data['packages']:
        path=cache/package['archive']
        if not path.exists():subprocess.run(['apt-get','download',package['name']+'='+package['version']],cwd=cache,check=True)
        if digest(path)!=package['sha256']:raise ValueError('Portal package checksum mismatch: '+path.name)
    target.parent.mkdir(parents=True,exist_ok=True);stage=Path(tempfile.mkdtemp(prefix='prepare-',dir=target.parent))
    try:
        for package in data['packages']:subprocess.run(['dpkg-deb','-x',str(cache/package['archive']),str(stage)],check=True)
        verify(stage)
        for parent,dirs,files in os.walk(stage,topdown=False):
            for name in files:
                path=Path(parent)/name
                if not path.is_symlink():path.chmod(0o555 if path.stat().st_mode&0o111 else 0o444)
            Path(parent).chmod(0o555)
        try:stage.rename(target)
        except FileExistsError:verify(target)
    finally:
        if stage.exists():
            for parent,dirs,files in os.walk(stage):Path(parent).chmod(0o700)
            shutil.rmtree(stage)
    return target


def environment(base):
    directory=verify();result=dict(base)
    result['LD_LIBRARY_PATH']=str(directory/'usr/lib/x86_64-linux-gnu')+':'+result.get('LD_LIBRARY_PATH','')
    result['PATH']=str(directory/'bin')+':'+str(directory/'usr/bin')+':'+result.get('PATH',os.defpath)
    result['XDG_DESKTOP_PORTAL_DIR']=str(ROOT/'portal')
    return result,directory


def main():
    from portal_frontend_build import load, prepare as build_frontend, verify as verify_frontend
    from portal_sandbox import prepare as prepare_sandbox

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    upstream = parser.add_mutually_exclusive_group()
    upstream.add_argument('--upstream', action='store_true', help='use the locked 1.18.4 upstream release')
    upstream.add_argument('--upstream-version', choices=('1.22.1',),
                          help='use the selected newer upstream release')
    args = parser.parse_args()
    if not args.upstream and args.upstream_version is None:
        args.upstream_version = bundled_version() or default_version()
    directory=verify()if args.check else prepare()
    if args.upstream_version:
        import portal_upstream_runtime as modern

        runtime = modern.verify() if args.check else modern.prepare(prepare_sandbox())
        source = modern.load()
        binary = runtime/'libexec/xdg-desktop-portal'
        print(json.dumps(dict(directory=str(runtime), version=source['version'], glib=source['glib_version'],
                              files=len(source['files']), lock_sha256=digest(modern.LOCK), frontend=str(binary),
                              frontend_sha256=digest(binary), source_sha256=source['upstream_archive']['sha256'])))
        return
    binary = (verify_frontend(upstream=args.upstream) if args.check
              else build_frontend(directory, prepare_sandbox(), upstream=args.upstream))
    data = lock()
    result = dict(directory=str(directory), version=data['version'], files=len(data['files']),
                  lock_sha256=digest(LOCK), frontend=str(binary), frontend_sha256=digest(binary))
    if args.upstream:
        source, _ = load(upstream=True)
        result.update(version=source['version'], runtime_version=data['version'],
                      source_sha256=source['upstream_archive']['sha256'])
    print(json.dumps(result))


if __name__=='__main__':main()
