#!/usr/bin/env python3
"""Exercise an isolated active release, X11 fallback, offline rollback and upgrade in Chromium."""
import argparse
from contextlib import closing
import fcntl
import hashlib
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

import validation_profile_roundtrip as profiles
from appearance_rollback import APPEARANCE, merge, prepare
from control_client import ControlClient
from profile_record import write_private_json
from profilectl import checkpoint
from releasectl import Releases, bundle_lock, remove_worktree, version_name
from session_profile import SessionProfile
from validation import wait
from validation_browser import browser_driver, browser_sources, headless_browser
from validation_remote import ViewerInput


ROOT = Path(__file__).resolve().parents[1]
REMOTE = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))
SESSION = REMOTE['SESSION']
SETTINGS = 'org.luma.Settings'


class SettingsInput(ViewerInput):
    def input(self, *args):
        # Desktop.appearance_click uses X11 button numbers for wheel steps.
        if args[-2:] in (('click', 4), ('click', 5)):
            super().input(*args[:-2])
            self.page.mouse.wheel(0, -100 if args[-1] == 4 else 100)
        else:
            super().input(*args)


def check_settings(run, desk, profile, product, expected, toggle):
    window = desk.open_app('Settings', SETTINGS)
    REMOTE['BUNDLE']['verify_qt'](window['pid'], product, 'settings/main.py')
    desk.appearance_click(SETTINGS, 'appearance')

    def ui():
        return SESSION['read'](run/'display-settings.json').get('ui', {})

    wait(lambda: ui().get('section') == 'appearance', 'Appearance visible')
    assert all(ui().get(key) is value for key, value in expected.items())
    if toggle:
        setting = {'dock_indicators': 'dock_indicators_control', 'reduce_motion': 'motion_control'}
        desk.appearance_click(SETTINGS, setting[toggle])
        after = not expected[toggle]
        wait(lambda: ui().get(toggle) is after and SESSION['read'](profile/APPEARANCE).get(toggle) is after,
             f'Settings saved {toggle} in the selected profile')
    assert not ui()['theme_error']
    return {key: ui()[key] for key in expected}


def exercise(releases, browser, root, proof, phase, name, profile, direct, *, motion=False, toggle=None,
             baseline=None):
    print(phase, flush=True)
    run = root/phase
    state = releases.state()
    assert state['active'] == name
    product = releases.versions/name
    manifest = proof['bundles'][name]
    # No --bundle. The stored selection must resolve to the observed process.
    command = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store), 'launch', '--']
    mode = '--direct-desktop' if direct else '--with-remote'
    flags = [mode] if baseline is None else [mode, '--with-ime']
    with SESSION['launch'](run, root/'home', profile, demo=False, session_root=product,
                           launcher=command, extra_args=flags) as (process, session):
        assert session['session_profile'] == str(profile)
        assert session['host_backend'] == ('headless' if direct else 'x11')
        assert (run/'backend-display.json').exists() == (not direct)
        if direct:
            assert session['display'] is None and not (run/'xvfb.log').exists()
        identity = REMOTE['check_release'](session, product, manifest)
        scale = 2 if direct else 1
        with ControlClient(session['runtime']) as control, closing(browser.new_page(
                viewport=dict(width=1280, height=900), device_scale_factor=scale)) as page:
            page.goto((run/'remote-url').read_text().strip())
            page.locator('body[data-state=connected]').wait_for()
            if direct:
                assert urlsplit(page.url).query == 'lite=1&hd=1'
                assert page.locator('#preview-hd').is_checked()
                assert control.request('metrics')['render_backend']['kind'] == 'headless'
                page.wait_for_function("""() => {
                    const desktop = document.querySelector('#desktop');
                    return desktop.querySelector('canvas')?.width ===
                        Math.floor(desktop.getBoundingClientRect().width / 4) * 4 * 2;
                }""")
            page.wait_for_function("""() => {
                const c = document.querySelector('#desktop canvas');
                return c && c.width && c.height && c.getContext('2d').getImageData(20,20,1,1).data[3] === 255;
            }""")
            desk = SESSION['Desktop'](run, session, control, SettingsInput(page))
            if phase == 'legacy':
                profiles.save_shortcuts(desk)
            expected = dict(reduce_motion=motion)
            if direct:
                expected['dock_indicators'] = toggle == 'dock_indicators'
            ui = check_settings(run, desk, profile, product, expected, toggle)
            if baseline is not None:
                checks = profiles.check_live(desk, SESSION['read'], scale)
    assert process.returncode == 0 and state == releases.state()
    with closing(SessionProfile(profile, existing=True)):
        saved = SESSION['read'](profile/APPEARANCE)
        if baseline is not None:
            assert saved['scheme'] == 'dark'
            proof['profile_checks'][phase] = checks
            profiles.saved_config(profile, baseline, first=phase == 'legacy', evidence=checks)
    proof['sessions'].append(dict(phase=phase, active=name, previous=state['previous'], mode=mode, dpr=scale,
                                  backend=session['host_backend'], hd=True if direct else None, ui=ui, saved=saved,
                                  exporter_sha256=identity['exporter_sha256'], profile_released=True))


def copy_bundle(releases, installed):
    store, name = installed
    directory = Path(store).resolve(strict=True)/'versions'/version_name(name)
    with bundle_lock(directory, fcntl.LOCK_SH):
        subprocess.run(['cp', '-a', '--reflink=auto', '--', directory, releases.versions/name], check=True)
    return releases.validate(name)[1]


def verify(args, root, proof):
    releases = Releases(root/'store')
    candidate, old = args.installed_bundle[1], args.rollback_bundle[1]
    if candidate == old:
        raise ValueError('Two distinct releases are required')
    bundles = proof['bundles'] = {pair[1]: copy_bundle(releases, pair)
                                  for pair in (args.installed_bundle, args.rollback_bundle)}
    assert bundles[old]['commit'] == 'bc8400fdf3e3f2d24f989c766018c9d00955f9b3'
    assert 'headless_capture_sha256' in bundles[candidate]['remote']
    home, current = root/'home', root/'current'
    home.mkdir(mode=0o700)
    document = home/'keep.txt'
    document.write_text('original content\n')
    inode = document.stat().st_ino

    with browser_driver(sync_playwright) as (driver, driver_pid), headless_browser(
            driver, driver_pid, root/'browser-home', 'chromium', '/usr/bin/chromium') as (browser, digest):
        proof['browser_sha256'] = digest
        proof['chromium'] = browser.version
        releases.select(old)
        baseline = None
        if args.profile_roundtrip:
            legacy = root/'legacy-source'
            proof['profile_checks'] = {}
            seeded = profiles.seed(legacy, home)
            original_legacy = (legacy/APPEARANCE).read_bytes()
            exercise(releases, browser, root, proof, 'legacy', old, legacy, False, baseline=seeded)
            assert (legacy/APPEARANCE).read_bytes() == original_legacy
            baseline = proof['profile_checks']['legacy']['files']
            checkpoint(legacy, current)
            with closing(SessionProfile(current, existing=True)):
                legacy_config = profiles.saved_config(current, baseline)
                assert legacy_config['ime_sha256'] == proof['profile_checks']['legacy']['ime_sha256']
                assert original_legacy == (current/APPEARANCE).read_bytes()
                assert all(not list((current/key).iterdir()) for key in ('data', 'state'))
        releases.select(candidate)
        exercise(releases, browser, root, proof, 'compatibility', candidate, root/'compat', False)
        exercise(releases, browser, root, proof, 'first', candidate, current, True, toggle='dock_indicators',
                 baseline=baseline)
        original = (current/APPEARANCE).read_bytes()
        initial = SESSION['read'](current/APPEARANCE)
        assert initial['dock_indicators'] is False
        for case, edit in (('readonly', False), ('edited', True)):
            branch = root/('copy-' + case)
            prepare(current, branch)
            assert (branch/APPEARANCE).read_bytes() == original
            assert not (current/APPEARANCE).samefile(branch/APPEARANCE)
            rollback = releases.select(None)
            assert rollback['active'] == old and rollback['previous'] == candidate
            exercise(releases, browser, root, proof, case, old, branch, False,
                     toggle='reduce_motion' if edit else None, baseline=baseline)
            assert (current/APPEARANCE).read_bytes() == original
            if edit:
                assert 'dock_indicators' not in SESSION['read'](branch/APPEARANCE)
                document.write_text('updated during rollback\n')
            else:
                assert (branch/APPEARANCE).read_bytes() == original
            changes = merge(current, branch)
            assert changes == (['reduce_motion'] if edit else [])
            upgrade = releases.select(candidate)
            assert upgrade['previous'] == old
            exercise(releases, browser, root, proof, 'return-' + case, candidate, current, True, motion=edit,
                     baseline=baseline)
            expected = dict(initial, reduce_motion=edit)
            assert SESSION['read'](current/APPEARANCE) == expected
            assert document.stat().st_ino == inode
            assert document.read_text() == ('updated during rollback\n' if edit else 'original content\n')
            proof['roundtrips'][case] = dict(merged=changes, document_preserved=True, appearance=expected)
        if baseline is not None:
            with closing(SessionProfile(legacy, existing=True)):
                assert profiles.saved_config(legacy, baseline) == legacy_config
                assert (legacy/APPEARANCE).read_bytes() == original_legacy
            proof['legacy_settings_preserved'] = True
    for name, manifest in bundles.items():
        assert releases.validate(name)[1] == manifest
    proof['sealed_after_run'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for role in ('installed', 'rollback'):
        parser.add_argument(f'--{role}-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile-roundtrip', action='store_true',
                        help='start the old release first and upgrade a copy of its synthetic profile')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Verification requires Python assertions')
    base = ROOT/'.local/verification'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    # SessionProfile records the canonical path of the locked directory.
    report = Path(tempfile.mkdtemp(prefix='t14-appearance-', dir=base)).resolve(strict=True)
    print(report, flush=True)
    sources = ('appearance_rollback.py', 'appearance_preferences.py', 'profilectl.py', 'releasectl.py',
               'validation_profile_roundtrip.py', 'session_profile.py', 'profile_record.py',
               'verify-session-profile.py', 'verify-remote-release-bundle.py', 'verify-release-bundle.py')
    proof = dict(passed=False, sessions=[], roundtrips={}, profile_roundtrip=args.profile_roundtrip,
                 verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                 source_sha256={name: hashlib.sha256((ROOT/'scripts'/name).read_bytes()).hexdigest()
                                for name in sources})
    proof['source_sha256'].update(browser_sources(ROOT))
    try:
        with tempfile.TemporaryDirectory(dir=report) as tmp:
            root = Path(tmp)
            try:
                verify(args, root, proof)
            finally:
                remove_worktree(root/'store')
        proof['passed'] = True
    except Exception as error:
        # Browser exception strings and run directories can contain credentials.
        proof['error'] = type(error).__name__
        proof['stack'] = [f'{Path(f.filename).name}:{f.lineno} {f.name}' for f in traceback.extract_tb(error.__traceback__)]
        print(proof['error'], *proof['stack'], sep='\n')
    finally:
        write_private_json(report/'result.json', proof)
    return 0 if proof['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
