#!/usr/bin/env python3
"""Verify version inventory and removal using real, isolated release sessions."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import time

from control_client import ControlClient
from releasectl import MANIFEST, REMOVE_PREFIX, Releases, bundle_lock
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
SESSION = BUNDLE['SESSION']


def exercise_candidate_prune(base, home, source, manifest, record):
    store = base/'candidate-store'
    versions = Releases(store).versions
    commit = manifest['commit']
    active, rollback, stale, fresh, held, pinned, legacy, invalid, symlink = (
        f'candidate-{commit[:length]}' for length in range(7, 16))
    mismatch = 'candidate-0000000' if not commit.startswith('0000000') else 'candidate-1111111'
    cli = BUNDLE['cli']

    def prune(*args, failure=''):
        return cli(store, 'prune-candidates', *args, failure=failure, timeout=120)

    def manifest_for(name, fields):
        path = versions/name
        path.chmod(0o755)
        (path/MANIFEST).unlink()
        (path/MANIFEST).write_text(json.dumps(dict(fields, name=name), indent=2)+'\n')
        (path/MANIFEST).chmod(0o444)
        path.chmod(0o555)

    for name in (active, rollback, stale, fresh, held, pinned, legacy, invalid, mismatch, 'manual-archive'):
        path = versions/name
        subprocess.run(['cp', '-al', '--', str(source), str(path)], check=True, timeout=30)
        manifest_for(name, manifest if name != invalid else dict(manifest, payload={}))
        timestamp = time.time() - (2 if name == fresh else 96) * 3600
        os.utime(path, (timestamp, timestamp))
    path = versions/symlink
    path.symlink_to('manual-archive')
    old = time.time() - 96 * 3600
    os.utime(path, (old, old), follow_symlinks=False)

    prune('--older-than-hours', '0', failure='at least one hour')
    unselected = prune('--apply')
    assert unselected['kept'][stale] == 'no_active' and not unselected['removed']
    assert (versions/stale).is_dir()
    cli(store, 'activate', rollback)
    selected = cli(store, 'activate', active)
    manifest_for(active, dict(manifest, payload={}))
    broken = prune('--apply')
    assert not broken['removed'] and broken['kept'][stale] == 'invalid_active'
    manifest_for(active, manifest)
    record('pruning requires a valid default selection before retiring a candidate')

    checked = base/'prune-checking'
    resume = base/'prune-resume'
    runner = base/'prune-gate.py'
    runner.write_text(f"""
from pathlib import Path
import runpy
import sys
import time

script = {str(ROOT/'scripts/releasectl.py')!r}
sys.path.insert(0, str(Path(script).parent))
main = runpy.run_path(script)['main']
releases = main.__globals__['Releases']
validate = releases.validate_directory
checked, resume = Path({str(checked)!r}), Path({str(resume)!r})
def delayed(self, directory, name=None, *, seal=False):
    if directory.name == {stale!r} and not checked.exists():
        checked.touch()
        while not resume.exists():
            time.sleep(0.05)
    return validate(self, directory, name, seal=seal)
releases.validate_directory = delayed
main()
""")
    command = ['/usr/bin/python3', '-B', str(runner), '--store', str(store), 'prune-candidates', '--apply']
    for name in (rollback, held, legacy, pinned):
        command += ['--keep', name]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            wait(lambda: checked.exists() and process.poll() is None, 'prune validates the old candidate', 20)
            with (store/'.lock').open('rb') as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with BUNDLE['launch'](store, base/'prune-concurrent', home, base/'prune-concurrent-profile') as session:
                BUNDLE['verify_compositor'](session, versions/active, manifest)
                changed = cli(store, 'activate', stale)
                resume.touch()
                output, error = process.communicate(timeout=30)
                assert process.returncode == 0, error
                reapplied = json.loads(output)
                assert reapplied['selection'] == changed and reapplied['kept'][stale] == 'active'
                assert not reapplied['removed'] and (versions/stale).is_dir()
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
    cli(store, 'activate', rollback)
    assert cli(store, 'activate', active) == selected
    record('a default desktop starts during pruning and a newly selected candidate survives the resumed apply',
           applied=reapplied)

    with BUNDLE['launch'](store, base/'prune-session', home, base/'prune-profile', bundle=held) as session:
        BUNDLE['verify_compositor'](session, versions/held, manifest)
        with subprocess.Popen(['/usr/bin/sleep', 'infinity'], cwd=versions/legacy) as old_client:
            try:
                assert old_client.poll() is None
                preview = prune('--keep', pinned)
                assert preview['mode'] == 'preview' and preview['selection'] == selected
                assert preview['candidates'] == [stale] and not preview['removed']
                assert preview['kept'] == {
                    active: 'active', rollback: 'previous', fresh: 'recent', held: 'in_use',
                    pinned: 'explicit', legacy: 'in_use', invalid: 'invalid', mismatch: 'invalid',
                    symlink: 'invalid', 'manual-archive': 'named',
                }
                assert all((versions/name).is_dir() for name in (held, stale, fresh, legacy))
                shorter = prune('--older-than-hours', '1', '--keep', pinned)
                assert set(shorter['candidates']) == {stale, fresh} and not shorter['removed']
                applied = prune('--apply', '--keep', pinned)
                assert applied['removed'] == [stale] and applied['kept'] == preview['kept']
                assert not (versions/stale).exists() and cli(store, 'status') == selected
                with ControlClient(session['runtime']) as control:
                    desk = SESSION['Desktop'](base/'prune-session', session, control)
                    assert desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')['visible']
                record('pruning preserves the real desktop lease, legacy process, recent candidate, explicit hold and named bundle',
                       preview=preview, shorter=shorter, applied=applied)
            finally:
                old_client.terminate()

    applied = prune('--apply', '--keep', pinned)
    assert set(applied['removed']) == {held, legacy}
    assert prune('--apply', '--keep', pinned)['removed'] == []
    assert cli(store, 'status') == selected
    assert set(item.name for item in versions.iterdir()) == {
        active, rollback, fresh, pinned, invalid, mismatch, symlink, 'manual-archive'}
    assert not list(versions.glob(REMOVE_PREFIX+'*'))
    with BUNDLE['launch'](store, base/'prune-default', home, base/'prune-default-profile') as session:
        BUNDLE['verify_compositor'](session, versions/active, manifest)
    record('a later prune retires the exited versions and the default bundle still launches', applied=applied)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-store', type=Path, required=True)
    parser.add_argument('--source-bundle', required=True)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='release-removal-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    store = base/'store'
    home = base/'home'
    home.mkdir()
    versions = Releases(store).versions
    cli = BUNDLE['cli']
    name = args.source_bundle
    producer = Releases(args.source_store)
    paths = ('scripts/releasectl.py', 'scripts/profile_record.py', 'scripts/verify-release-removal.py',
             'scripts/verify-release-bundle.py', 'scripts/verify-session-profile.py')
    result = dict(passed=False, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})

    def record(message, **details):
        result['checks'].append(dict(name=message, **details))
        print(message, flush=True)

    def inventory():
        value = cli(store, 'list')
        return {row['name']: row for row in value['versions']}

    def check_validation_lease():
        class ObservedReleases(Releases):
            def validate_directory(self, directory, name=None, *, seal=False):
                with (self.store/'.lock').open('rb') as selection_lock:
                    fcntl.flock(selection_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with bundle_lock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB):
                        raise AssertionError('validation must hold the shared bundle lease')
                except BlockingIOError:
                    pass
                return super().validate_directory(directory, name, seal=seal)

        observed = ObservedReleases(store)
        with observed.use_bundle('unused') as (name, directory, manifest, _):
            assert name == manifest['name'] == 'unused' and directory == versions/name
        listing = {row['name']: row for row in observed.inventory()['versions']}
        assert listing['unused']['removable'] and listing['current']['protection'] == ['active']
        record('launch and inventory hash the pinned version while the store lock stays available')

    def run_export_check():
        output = base/'busy-export.tar.gz'
        with subprocess.Popen(['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'),
                               '--store', str(store), 'export', 'unused', str(output)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                def leased():
                    if process.poll() is not None:
                        raise AssertionError(process.communicate())
                    try:
                        with (store/'.lock').open('rb') as selection_lock:
                            fcntl.flock(selection_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            try:
                                with bundle_lock(versions/'unused', fcntl.LOCK_EX | fcntl.LOCK_NB):
                                    return False
                            except BlockingIOError:
                                return True
                    except BlockingIOError:
                        return False

                wait(leased, 'the real exporter acquires a shared version lock', 25)
                process.send_signal(signal.SIGSTOP)
                cli(store, 'remove', 'unused', failure='Bundle is in use')
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.send_signal(signal.SIGCONT)
                _, error = process.communicate(timeout=15)
            assert process.returncode == 143 and 'export cancelled' in error and not output.exists(), error
        record('an active exporter prevents removal until its read lease is released')

    try:
        original, manifest = producer.validate(name)
        result['source_bundle'] = manifest
        # Copy the real release once, then hard-link the fixture payloads
        # within the independent store. Each has its own name and manifest.
        actual = versions/'preview'
        subprocess.run(['cp', '-a', '--', str(original), str(actual)], check=True, timeout=120)
        for version in ('preview', 'previous', 'current', 'unused'):
            slot = versions/version
            if version != 'preview':
                subprocess.run(['cp', '-al', '--', str(actual), str(slot)], check=True, timeout=45)
            slot.chmod(0o755)
            (slot/MANIFEST).unlink()
            (slot/MANIFEST).write_text(json.dumps(dict(manifest, name=version), indent=2)+'\n')
            (slot/MANIFEST).chmod(0o444)
            slot.chmod(0o555)
        unknown = versions/'manual-note'
        unknown.mkdir()
        (unknown/'note.txt').write_text('independent directory')

        cli(store, 'activate', 'previous')
        selection = cli(store, 'activate', 'current')
        check_validation_lease()
        initial = inventory()
        assert initial['current']['protection'] == ['active'] and not initial['current']['removable']
        assert initial['previous']['protection'] == ['previous'] and not initial['previous']['removable']
        assert initial['unused']['removable'] and initial['preview']['removable']
        assert initial['manual-note']['protection'] == ['invalid']
        for selected in ('current', 'previous'):
            cli(store, 'remove', selected, failure='selected or retained for rollback')
        cli(store, 'remove', 'manual-note', failure='Invalid bundle manifest')
        assert cli(store, 'status') == selection and (unknown/'note.txt').is_file()
        record('inventory identifies active, rollback, unused and unmanaged versions and protects the required paths')

        preview_run = base/'preview-session'
        profile = base/'preview-profile'
        with BUNDLE['launch'](store, preview_run, home, profile, bundle='preview') as session:
            BUNDLE['verify_compositor'](session, actual, manifest)
            try:
                with bundle_lock(actual, fcntl.LOCK_EX | fcntl.LOCK_NB):
                    raise AssertionError('the real exec chain lost its shared lock')
            except BlockingIOError:
                pass
            assert inventory()['preview']['protection'] == ['in_use']
            cli(store, 'remove', 'preview', failure='Bundle is in use')
            with ControlClient(session['runtime']) as control:
                desk = SESSION['Desktop'](preview_run, session, control)
                notes = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
                assert notes['buffer'] and notes['visible']
            record('a real named preview holds its version across exec and opens Notes after refused removal')

        legacy_run = base/'legacy-session'
        with SESSION['launch'](legacy_run, home, None, session_root=actual,
                               extra_args=('--profile', manifest['profile'])) as (_, session):
            BUNDLE['verify_compositor'](session, actual, manifest)
            with bundle_lock(actual, fcntl.LOCK_EX | fcntl.LOCK_NB):
                pass
            cli(store, 'remove', 'preview', failure='Bundle is in use')
            record('an existing session started directly from its release path is recognized without a lock')

        run_export_check()

        ready = base/'retired.json'
        runner = base/'retire-gate.py'
        runner.write_text(f"""
import json
from pathlib import Path
import runpy
import signal
import sys

script = {str(ROOT/'scripts/releasectl.py')!r}
sys.path.insert(0, str(Path(script).parent))
main = runpy.run_path(script)['main']
remove = main.__globals__['remove_worktree']
def blocked(path):
    if path.is_dir() and path.name.startswith({REMOVE_PREFIX!r}):
        Path({str(ready)!r}).write_text(json.dumps(str(path)))
        while True:
            signal.pause()
    remove(path)
main.__globals__['remove_worktree'] = blocked
main()
""")
        process = subprocess.Popen(['/usr/bin/python3', '-B', str(runner), '--store', str(store), 'remove', 'unused'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            def retired_path():
                if process.poll() is not None:
                    raise AssertionError(process.communicate())
                try:
                    return Path(json.loads(ready.read_text()))
                except (FileNotFoundError, json.JSONDecodeError):
                    return None

            retired = wait(retired_path, 'the actual remove command renames the unused version', 25)
            assert retired.parent == versions and retired.is_dir() and not (versions/'unused').exists()
            assert retired.with_suffix('.lease').is_file()
            with (store/'.lock').open('rb') as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with BUNDLE['launch'](store, base/'delete-concurrent', home, base/'delete-concurrent-profile') as session:
                BUNDLE['verify_compositor'](session, versions/'current', manifest)
                assert process.poll() is None and retired.is_dir()
            record('the default desktop starts while a detached version is still being deleted')
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
        assert process.returncode == -signal.SIGKILL
        assert cli(store, 'remove', 'unused') == {'name': 'unused', 'removed': False}
        assert not retired.exists() and not retired.with_suffix('.lease').exists()
        assert cli(store, 'remove', 'preview')['removed']
        assert not actual.exists()
        assert cli(store, 'status') == selection
        record('retrying the same removal reclaims the orphan, and a former preview can be removed after exit')

        final = cli(store, 'rollback')
        assert final['active'] == 'previous' and final['previous'] == 'current'
        with BUNDLE['launch'](store, base/'rollback-session', home, base/'rollback-profile') as session:
            BUNDLE['verify_compositor'](session, versions/'previous', manifest)
        assert producer.validate(name)[1] == manifest
        assert set(inventory()) == {'current', 'previous', 'manual-note'}
        record('rollback launches from the retained version with the original source bundle intact')

        cli(store, 'forget-rollback', 'previous', failure='Bundle is not the rollback selection')
        assert cli(store, 'status') == final
        record('forgetting an unexpected rollback name leaves the current and previous selections intact')

        retiring_run = base/'retiring-session'
        with BUNDLE['launch'](store, retiring_run, home, base/'retiring-profile', bundle='current') as session:
            released = cli(store, 'forget-rollback', 'current')
            assert released == dict(final, previous=None)
            cli(store, 'rollback', failure='No previous desktop bundle is selected')
            assert inventory()['current']['protection'] == ['in_use']
            cli(store, 'remove', 'current', failure='Bundle is in use')
            with ControlClient(session['runtime']) as control:
                desk = SESSION['Desktop'](retiring_run, session, control)
                assert desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')['visible']
            record('forgetting the rollback keeps a running version protected and its session usable')
        assert cli(store, 'remove', 'current')['removed']
        cli(store, 'remove', 'previous', failure='selected or retained for rollback')
        assert cli(store, 'status') == released
        assert set(inventory()) == {'previous', 'manual-note'}
        assert producer.validate(name)[1] == manifest
        record('once the rollback session exits, its bundle can be removed while the current selection stays protected')
        exercise_candidate_prune(base, home, versions/'previous', manifest, record)
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
