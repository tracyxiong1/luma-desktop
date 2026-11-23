#!/usr/bin/env python3
"""Restore desktop settings from a checkpoint made by the real profile CLI."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from PIL import Image

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
WALLPAPER = runpy.run_path(str(ROOT/'scripts/verify-wallpaper.py'))
SESSION = WALLPAPER['helpers']
SETTINGS = 'org.luma.Settings'
PIXEL = (49, 118, 155)
CONFIG = 'config/luma/appearance.json'
IMAGE = 'config/wallpaper.png'


def checkpoint(source, destination, *, failure=''):
    result = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/profilectl.py'), 'checkpoint',
                             str(source), str(destination)], check=False, text=True,
                            capture_output=True, timeout=12)
    if failure:
        assert result.returncode == 1 and failure in result.stderr, result
    else:
        assert result.returncode == 0 and result.stdout.strip() == str(destination), result
    return result.stderr.strip()


def appearance(desk, scheme, *, change=False):
    name = 'display-settings.json'
    if not desk.window(SETTINGS):
        desk.open_app('System Settings', SETTINGS)
    desk.control_click(name, SETTINGS, 'appearance')
    wait(lambda: WALLPAPER['ui'](desk).get('section') == 'appearance', 'real Settings Appearance page')
    if change:
        desk.control_click(name, SETTINGS, scheme)
    wait(lambda: WALLPAPER['ui'](desk).get('scheme') == scheme, 'Settings applies '+scheme)


def main():
    base = Path(tempfile.mkdtemp(prefix='profile-checkpoint-', dir=ROOT/'.local/verification'))
    home, profile, branch = (base/name for name in ('home', 'desktop', 'checkpoint'))
    home.mkdir(mode=0o700)
    original = home/'01-background.png'
    Image.new('RGB', (320, 180), PIXEL).save(original)
    evidence = SESSION.sources()
    for source in (
        Path(__file__), ROOT/'scripts/profilectl.py', ROOT/'scripts/verify-wallpaper.py',
        ROOT/'scripts/wallpaper.py', ROOT/'scripts/wallpaper_import.py', ROOT/'scripts/raster_image.py',
        ROOT/'scripts/capture.py', ROOT/'shell/WallpaperWindow.qml',
    ):
        evidence[str(source.relative_to(ROOT))] = hashlib.sha256(source.read_bytes()).hexdigest()
    result = dict(passed=False, checks=[], source_sha256=evidence, compositor_sha256=[])
    reference = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    before = [path_identity(path) for path in reference]

    def record(name, **related):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **related))

    try:
        run = base/'original'
        with SESSION.launch(run, home, profile, demo=False) as (launcher, session):
            result['compositor_sha256'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as ctl:
                desk = SESSION.Desktop(run, session, ctl)
                appearance(desk, 'dark', change=True)
                WALLPAPER['settings_page'](desk)
                WALLPAPER['choose_first_image'](desk)
                wait(lambda: (profile/IMAGE).is_file() and WALLPAPER['background'](desk),
                     'the selected wallpaper is saved and its surface is rendered')
                unavailable = base/'busy-checkpoint'
                error = checkpoint(profile, unavailable, failure='already in use')
                assert not unavailable.exists()
                record('an actual active profile refuses to publish a configuration checkpoint', error=error)
        assert launcher.returncode == 0
        original.unlink()
        stable = {name: (profile/name).read_bytes() for name in (CONFIG, IMAGE)}
        assert json.loads(stable[CONFIG])['scheme'] == 'dark'
        (profile/'state/local-state').write_text('independent runtime state')
        (profile/'data/local-data').write_text('independent application data')

        existing = base/'already-exists'
        existing.mkdir()
        existing_identity = path_identity(existing)
        checkpoint(profile, existing, failure='File exists')
        assert path_identity(existing) == existing_identity and not list(existing.iterdir())
        checkpoint(profile, profile/'under-source', failure='outside the source profile')
        assert not (profile/'under-source').exists()
        record('an existing empty destination and a destination inside the source are left intact')

        reference_file = home/'unrelated.txt'
        reference_file.write_text('outside configuration')
        alias = profile/'config/z-external-link'
        alias.symlink_to(reference_file)
        withheld = base/'withheld'
        error = checkpoint(profile, withheld, failure='neither a regular file nor a directory')
        assert not withheld.exists() and not list(base.glob('.luma-checkpoint-*'))
        assert alias.is_symlink() and reference_file.read_text() == 'outside configuration'
        alias.unlink()
        fifo = profile/'config/z-test-fifo'
        os.mkfifo(fifo)
        checkpoint(profile, withheld, failure='neither a regular file nor a directory')
        assert not withheld.exists() and not list(base.glob('.luma-checkpoint-*'))
        fifo.unlink()
        record('a late symlink or FIFO error publishes no partial profile and leaves the source intact', error=error)

        unknown = base/'unknown-version'
        unknown.mkdir(mode=0o700)
        marker = unknown/'.luma-session-profile'
        marker.write_bytes(b'luma-session-profile-v999\n')
        marker.chmod(0o600)
        checkpoint(unknown, withheld, failure='Unsupported session profile version')
        assert list(unknown.iterdir()) == [marker] and marker.read_bytes() == b'luma-session-profile-v999\n'
        assert not withheld.exists()
        record('an unknown profile version is rejected with its marker bytes preserved')

        checkpoint(profile, branch)
        for name, content in stable.items():
            first, copy = profile/name, branch/name
            assert copy.read_bytes() == content and path_identity(first) != path_identity(copy), name
            assert copy.stat().st_mtime_ns == first.stat().st_mtime_ns
            assert copy.stat().st_mode == first.stat().st_mode
        assert (branch.stat().st_mode & 0o777) == 0o700
        assert not list((branch/'state').iterdir()) and not list((branch/'data').iterdir())
        assert not list(base.glob('.luma-checkpoint-*'))
        record('the published profile restores identical configuration bytes with independent inodes and empty state and data')

        run = base/'branch-session'
        with SESSION.launch(run, home, branch, demo=False, remote=True) as (launcher, session):
            assert session['session_profile'] == str(branch)
            result['compositor_sha256'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as ctl:
                client = RemoteInput(session, run, ctl)
                try:
                    desk = SESSION.Desktop(run, session, ctl, client)
                    sample = WALLPAPER['pixels'](desk, 'checkpoint-wallpaper', PIXEL)
                    appearance(desk, 'dark')
                    record('a normal authenticated RFB launch loads Dark and renders the saved wallpaper',
                           displayed_color=sample)
                    appearance(desk, 'light', change=True)
                    WALLPAPER['settings_page'](desk)
                    WALLPAPER['click'](desk, 'clear')
                    wait(lambda: not (branch/IMAGE).exists()
                         and WALLPAPER['ui'](desk)['wallpaper']['using_default'],
                         'the restored session selects the bundled wallpaper')
                    WALLPAPER['key'](desk, 'd')
                    wait(lambda: desk.state()['workspaces']['desktop_shown'], 'expose the restored default wallpaper')
                    WALLPAPER['default_pixels'](desk, 'checkpoint-default-wallpaper')
                finally:
                    client.close(ctl)
        assert launcher.returncode == 0
        assert json.loads((branch/CONFIG).read_bytes())['scheme'] == 'light'
        assert all((profile/name).read_bytes() == content for name, content in stable.items())
        assert (profile/'state/local-state').read_text() == 'independent runtime state'
        assert (profile/'data/local-data').read_text() == 'independent application data'
        record('real Settings changes on the checkpoint do not change the original profile or its data')

        run = base/'original-again'
        with SESSION.launch(run, home, profile, demo=False) as (launcher, session):
            result['compositor_sha256'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as ctl:
                desk = SESSION.Desktop(run, session, ctl)
                sample = WALLPAPER['pixels'](desk, 'original-wallpaper', PIXEL)
                appearance(desk, 'dark')
        assert launcher.returncode == 0 and before == [path_identity(path) for path in reference]
        record('the original profile still starts in Dark, renders the original wallpaper and preserves the reference display',
               displayed_color=sample)
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
