#!/usr/bin/env python3
"""Use real dpkg and the installed launcher in an isolated package-manager root."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile

from control_client import ControlClient
from releasectl import BUNDLE_SCHEMA, fingerprint
from validation import path_identity


ROOT = Path(__file__).resolve().parents[1]
REMOTE = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))
LAUNCH = REMOTE['BUNDLE']['launch']


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packages', required=True, type=Path)
    args = parser.parse_args()
    package_dir = args.packages.resolve(strict=True)
    packages = {name: json.loads((package_dir/(name+'.json')).read_bytes())
                for name in ('launcher-final', 'before', 'after')}
    assert packages['before']['package'] != packages['after']['package']
    for metadata in packages.values():
        path = Path(metadata['archive'])
        assert sha(path) == metadata['sha256']
        observed = subprocess.check_output(['/usr/bin/dpkg-deb', '-f', str(path), 'Package'], text=True)
        assert observed.strip() == metadata['package']

    base = Path(tempfile.mkdtemp(prefix='system-release-', dir=ROOT/'.local/verification'))
    layout, home = base/'root', base/'home'
    home.mkdir(mode=0o700)
    state = base/'state'
    store = state/'luma-desktop/releases'
    admin = layout/'var/lib/dpkg'
    admin.mkdir(parents=True)
    host_status = Path('/var/lib/dpkg/status')
    system_status = sha(host_status)
    shutil.copyfile(host_status, admin/'status')
    references = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    before = [path_identity(path) for path in references]
    library = layout/'usr/lib/luma-desktop'
    launcher = layout/'usr/bin/luma-desktop'
    sources = ('scripts/releasectl.py', 'scripts/release_deb.py', 'scripts/release_archive.py',
               'scripts/verify-system-release-bundles.py', 'scripts/verify-release-bundle.py',
               'scripts/verify-remote-release-bundle.py', 'scripts/validation_remote.py')
    result = dict(passed=False, checks=[], packages=packages,
                  source_sha256={name: sha(ROOT/name) for name in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def dpkg(operation, *values):
        with (base/'dpkg-output.log').open('ab') as output:
            subprocess.run(['/usr/bin/unshare', '--user', '--map-root-user', '/usr/bin/dpkg', '--root='+str(layout),
                            '--log='+str(base/'dpkg.log'), operation, *values],
                           check=True, stdout=output, stderr=subprocess.STDOUT, timeout=180)

    def installed(name):
        query = subprocess.run(['/usr/bin/dpkg-query', '--admindir='+str(admin), '-W', '-f=${Status}',
                                packages[name]['package']], capture_output=True, text=True, timeout=5)
        return query.returncode == 0 and query.stdout == 'install ok installed'

    def cli(*values, failure=''):
        environment = dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(state))
        output = subprocess.run([str(launcher), *values], env=environment, capture_output=True, text=True, timeout=20)
        if failure:
            assert output.returncode == 1 and failure in output.stderr, output
            return {}
        assert output.returncode == 0, output
        return json.loads(output.stdout)

    def release(name):
        ref = packages[name]['bundle']
        assert ref.startswith('system:')
        path = library/'versions'/ref.removeprefix('system:')
        return ref, path, json.loads((path/'bundle.json').read_bytes())

    try:
        rejected_store = base/'rejected'
        risky = rejected_store/'versions/guard'
        executable = risky/'target/debug/luma-compositor'
        executable.parent.mkdir(parents=True)
        executable.write_text('inert test fixture\n')
        executable.chmod(0o555)
        runtime = risky/'.local/venv'
        runtime.mkdir(parents=True)
        (runtime/'pyvenv.cfg').write_text('version = 3.11.2\n')
        marker = risky/'unexpected-mode'
        marker.write_text('not executable\n')
        marker.chmod(0o4444)
        (risky/'bundle.json').write_text(json.dumps(dict(schema=BUNDLE_SCHEMA, name='guard', profile='debug',
                                                      commit='0'*40, payload=fingerprint(risky))))
        refused = base/'refused.deb'
        packaging = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store',
                                    str(rejected_store), 'deb', 'guard', str(refused)],
                                   capture_output=True, text=True, timeout=20)
        assert packaging.returncode == 1 and 'Privileged file mode' in packaging.stderr and not refused.exists()
        record('the Debian producer refuses a privileged file mode before publishing a package')

        dpkg('--install', packages['launcher-final']['archive'], packages['before']['archive'])
        assert installed('launcher-final') and installed('before') and not installed('after')
        assert cli('status')['active'] is None and (store/'versions').is_dir()
        for name in ('releasectl.py', 'release_archive.py', 'release_deb.py'):
            assert sha(library/'launcher'/name) == sha(ROOT/'scripts'/name)
        old_ref, old, old_manifest = release('before')
        assert cli('activate', old_ref)['active'] == old_ref
        record('dpkg installs the shared launcher and a sealed version into a separate system root')

        run = base/'first-session'
        profile = base/'profile'
        with LAUNCH(store, run, home, profile, remote=True, launcher=launcher) as first:
            old_identity = REMOTE['check_release'](first, old, old_manifest)
            with ControlClient(first['runtime']) as control:
                with REMOTE['connection'](first, run, control) as client:
                    REMOTE['appearance'](client, control, run, first, old, 'dark', change=True)
                    dpkg('--install', packages['after']['archive'])
                    assert installed('before') and installed('after')
                    assert cli('status')['active'] == old_ref
                    new_ref, new, new_manifest = release('after')
                    assert old != new and old_manifest['commit'] != new_manifest['commit']
                    assert cli('activate', new_ref)['previous'] == old_ref
                    REMOTE['appearance'](client, control, run, first, old, 'light', change=True)
                record('installing another payload co-installs both versions and leaves the old live session usable',
                       identity=old_identity)

        run = base/'updated-session'
        with LAUNCH(store, run, home, profile, remote=True, launcher=launcher) as updated:
            new_identity = REMOTE['check_release'](updated, new, new_manifest)
            with ControlClient(updated['runtime']) as control:
                version = REMOTE['check_browser'](run, control)
                with REMOTE['connection'](updated, run, control) as client:
                    rolled = cli('rollback')
                    assert rolled['active'] == old_ref and rolled['previous'] == new_ref
                    REMOTE['appearance'](client, control, run, updated, new, 'dark', change=True)
            record('the new installed version presents a Chromium framebuffer and keeps its remote input across rollback',
                   identity=new_identity, chromium_version=version)

        dpkg('--remove', packages['after']['package'])
        assert installed('before') and not installed('after')
        assert not new.exists()
        cli('rollback', failure='Bundle directory is missing or invalid')
        assert cli('status') == rolled
        run = base/'restored-session'
        with LAUNCH(store, run, home, profile, remote=True, launcher=launcher) as restored:
            old_again = REMOTE['check_release'](restored, old, old_manifest)
            assert old_again['source_epoch'] != old_identity['source_epoch']
            with ControlClient(restored['runtime']) as control:
                with REMOTE['connection'](restored, run, control) as client:
                    REMOTE['appearance'](client, control, run, restored, old, 'dark')
        record('dpkg removes only the newer version and the previous installed version restores the saved profile',
               identity=old_again)
        assert [path_identity(path) for path in references] == before and sha(host_status) == system_status
        record('the host package database and reference display retain their original identities')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
