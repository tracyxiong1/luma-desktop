#!/usr/bin/env python3
"""Exercise signed package ingestion with APT and an isolated dpkg database."""
import argparse
from contextlib import contextmanager
from functools import partial
import gzip
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import threading

from control_client import ControlClient
from validation import path_identity


ROOT = Path(__file__).resolve().parents[1]
REMOTE = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class AptRoot:
    def __init__(self, directory, repository, trusted):
        self.directory = directory
        self.root = directory/'root'
        self.database = self.root/'var/lib/dpkg'
        for path in (self.database, directory/'config', directory/'state/lists/partial',
                     directory/'cache/archives/partial', directory/'logs', directory/'downloads'):
            path.mkdir(parents=True, exist_ok=True)
        shutil.copyfile('/var/lib/dpkg/status', self.database/'status')
        config = directory/'config'
        for child in ('apt.conf.d', 'preferences.d', 'sources.list.d', 'trusted.gpg.d'):
            (config/child).mkdir()
        address = repository.as_uri() if isinstance(repository, Path) else repository
        (config/'sources.list').write_text(f'deb [signed-by={trusted}] {address} ./\n')
        self.config = directory/'apt.conf'
        self.config.write_text(
            f'Dir::Etc "{config}";\nDir::State "{directory/"state"}";\n'
            f'Dir::State::status "{self.database/"status"}";\nDir::Cache "{directory/"cache"}";\n'
            f'Dir::Log "{directory/"logs"}";\nDir::Log::Terminal "/dev/null";\nAPT::Sandbox::User "root";\n'
            'Acquire::http::Proxy "DIRECT";\n'
            f'DPkg::Options {{ "--root={self.root}"; "--log={directory/"dpkg.log"}"; }};\n')

    def execute(self, *args, failure=()):
        env = dict(os.environ, APT_CONFIG=str(self.config), LC_ALL='C', HOME=str(self.directory),
                   DEBIAN_FRONTEND='noninteractive')
        result = subprocess.run(['/usr/bin/unshare', '--user', '--map-root-user', '/usr/bin/apt-get', *args],
                                env=env, cwd=self.directory/'downloads', capture_output=True, text=True, timeout=180)
        with (self.directory/'apt-output.log').open('a') as output:
            output.write(result.stdout + result.stderr)
        if failure:
            assert result.returncode == 100 and any(text in result.stdout+result.stderr for text in failure), result
        else:
            assert result.returncode == 0, result

    def installed(self, name):
        output = subprocess.check_output(['/usr/bin/dpkg-query', '--admindir='+str(self.database),
                                          '-W', '-f=${Status}', name], text=True)
        return output == 'install ok installed'


@contextmanager
def serve_repository(directory, log):
    class RepositoryHandler(SimpleHTTPRequestHandler):
        def log_message(self, form, *args):
            with log.open('a') as output:
                output.write((form % args)+'\n')

    with ThreadingHTTPServer(('127.0.0.1', 0), partial(RepositoryHandler, directory=directory)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            worker.join()


def unrelated_key(directory):
    directory.mkdir(mode=0o700)
    command = ['/usr/bin/gpg', '--no-options', '--homedir', str(directory), '--batch']
    subprocess.run([*command, '--pinentry-mode', 'loopback', '--passphrase', '', '--quick-generate-key',
                    'Unrelated APT validation signer', 'ed25519', 'sign', '1d'],
                   check=True, capture_output=True, timeout=20)
    exported = directory/'unrelated.gpg'
    with exported.open('wb') as stream:
        subprocess.run([*command, '--export'], check=True, stdout=stream, timeout=10)
    return exported


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository-record', type=Path, required=True)
    args = parser.parse_args()
    publication = json.loads(args.repository_record.read_bytes())
    repository = Path(publication['repository'])
    trusted = Path(publication['keyring'])
    packages = {entry['package']: entry for entry in publication['packages']}
    launcher_name = 'luma-desktop-launcher'
    before_name = next(name for name in packages if name.startswith('luma-desktop-release-before-'))
    after_name = next(name for name in packages if name.startswith('luma-desktop-release-after-'))
    base = Path(tempfile.mkdtemp(prefix='apt-repository-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    reference = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    displays = [path_identity(path) for path in reference]
    dpkg_status = sha(Path('/var/lib/dpkg/status'))
    sources = ('scripts/apt_repository.py', 'scripts/verify-apt-repository.py',
               'scripts/verify-remote-release-bundle.py', 'scripts/verify-release-bundle.py', 'scripts/validation_remote.py')
    result = dict(passed=False, checks=[], publication=publication,
                  source_sha256={path: sha(ROOT/path) for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        wrong = AptRoot(base/'untrusted', repository, unrelated_key(base/'other-key'))
        wrong.execute('update', failure=('NO_PUBKEY',))
        record('APT refuses the repository when Signed-By contains an unrelated key')

        altered = base/'altered-index'
        shutil.copytree(repository, altered, copy_function=os.link)
        for name, data in (('Packages', b'changed index\n'), ('Packages.gz', gzip.compress(b'changed index\n'))):
            index = altered/name
            index.unlink()
            index.write_bytes(data)
        AptRoot(base/'index-client', altered, trusted).execute(
            'update', failure=('Hash Sum mismatch', 'File has unexpected size'))
        record('APT rejects index bytes that differ from the signed Release')

        corrupted = base/'altered-package'
        shutil.copytree(repository, corrupted, copy_function=os.link)
        package = corrupted/packages[launcher_name]['filename']
        data = package.read_bytes()
        package.unlink()
        package.write_bytes(data[:-1]+bytes([data[-1] ^ 1]))
        downloads = AptRoot(base/'package-client', corrupted, trusted)
        downloads.execute('update')
        downloads.execute('download', launcher_name, failure=('Hash Sum mismatch',))
        record('APT accepts the signed index and rejects a package with different bytes')

        log = base/'repository-http.log'
        with serve_repository(repository, log) as address:
            receiver = AptRoot(base/'receiver', address, trusted)
            receiver.execute('update')
            receiver.execute('--yes', '--no-install-recommends', 'install', launcher_name, before_name, after_name)
        assert all(receiver.installed(name) for name in (launcher_name, before_name, after_name))
        requests = log.read_text().replace('GET /./', 'GET /')
        assert 'GET /InRelease ' in requests and 'GET /Packages.gz ' in requests
        assert all(f'GET /{package["filename"]} ' in requests for package in packages.values())
        record('APT downloads the signed index and installs all three packages from loopback HTTP')

        home, store = base/'home', base/'user-release-state'
        home.mkdir(mode=0o700)
        launcher = receiver.root/'usr/bin/luma-desktop'
        library = receiver.root/'usr/lib/luma-desktop'
        profile = base/'profile'

        def cli(operation, *args):
            output = subprocess.check_output([launcher, '--store', store, operation, *args],
                                             env=dict(os.environ, HOME=str(home)), text=True, timeout=15)
            return json.loads(output)

        old = before_name.removeprefix('luma-desktop-release-')
        new = after_name.removeprefix('luma-desktop-release-')
        assert cli('status')['active'] is None
        cli('activate', 'system:'+old)
        assert cli('activate', 'system:'+new)['previous'] == 'system:'+old
        launch = REMOTE['BUNDLE']['launch']
        for name, folder in ((new, 'new-release'), (old, 'rolled-back')):
            run = base/folder
            root = library/'versions'/name
            manifest = json.loads((root/'bundle.json').read_bytes())
            with launch(store, run, home, profile, launcher=launcher, remote=True) as session:
                identity = REMOTE['check_release'](session, root, manifest)
                with ControlClient(session['runtime']) as control:
                    if name == new:
                        version = REMOTE['check_browser'](run, control)
                    with REMOTE['connection'](session, run, control) as client:
                        REMOTE['appearance'](client, control, run, session, root, 'dark', change=name == new)
            if name == new:
                assert cli('rollback')['active'] == 'system:'+old
                record('the APT-installed runtime serves an actual Chromium frame and accepts authenticated input',
                       identity=identity, chromium_version=version)
            else:
                record('the shared installed launcher rolls back to the old version and restores the saved profile',
                       identity=identity)

        assert sha(Path('/var/lib/dpkg/status')) == dpkg_status
        assert [path_identity(path) for path in reference] == displays
        record('the host package database and reference display are preserved')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
