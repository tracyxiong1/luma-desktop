#!/usr/bin/env python3
"""Verify bundled browser assets and real remote input across a release switch."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
from urllib.request import urlopen

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
BUNDLE = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
SESSION = BUNDLE['SESSION']
SETTINGS = 'org.luma.Settings'


@contextmanager
def connection(session, run, control):
    client = RemoteInput(session, run, control)
    try:
        yield client
    finally:
        client.close(control)


def check_browser(run, control, root):
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True,
                                         args=['--disable-gpu', '--disable-background-networking'])
        try:
            page = browser.new_page(locale='en-US')
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            # Only the candidate is required to ship the new viewer module.
            # The original bundle must still work before and after rollback.
            with page.expect_response('**/i18n.js') as translation:
                page.goto((run/'remote-url').read_text().strip())
            assert translation.value.status == 200
            assert translation.value.body() == (root/'remote/i18n.js').read_bytes()
            page.locator('body[data-state="connected"]').wait_for()
            assert page.locator('html').get_attribute('lang') == 'en'
            assert page.locator('#logout').text_content() == 'Sign out'
            page.locator('canvas').wait_for()
            page.wait_for_function("""() => {
                const canvas = document.querySelector('canvas');
                return canvas && canvas.width > 0 && canvas.height > 0
                    && canvas.getContext('2d').getImageData(0, 0, 1, 1).data[3] === 255;
            }""")
            active = wait(lambda: state if (state := control.request('remote_input_status')['remote_input'])
                          ['phase'] == 'active' else None, 'Chromium owns the isolated RFB connection')
            assert not errors and '#' not in page.url and page.evaluate('document.cookie') == ''
            page.screenshot(path=str(run/'chromium-bundle.png'))
            version = browser.version
        finally:
            browser.close()
    wait(lambda: (r := control.request('remote_input_status')['remote_input'])['phase'] == 'fenced'
         and r['terminal_count'] > active['terminal_count'], 'Chromium disconnect retires its input owner')
    return version


def check_release(session, root, manifest):
    BUNDLE['verify_compositor'](session, root, manifest)
    BUNDLE['verify_qt'](session['shell_pid'], root, 'shell/main.py')
    identity = session['remote_exporter']
    remote_manifest = manifest['remote']
    process = Path('/proc', str(identity['pid']))
    if session.get('host_backend') == 'headless':
        target = root/'.local/remote'
        executable = target/'headless-capture'
        build_bytes = (target/'headless-capture.json').read_bytes()
        build = json.loads(build_bytes)
        assert hashlib.sha256(build_bytes).hexdigest() == identity['build_manifest_sha256']
        assert identity['binary_sha256'] == build['binary_sha256'] == remote_manifest['headless_capture_sha256']
        lock = json.loads((root/'dependencies/remote-exporter/source.json').read_text())
        server = next(row for row in lock['runtime_packages'] if row['file'].startswith('libvncserver1_'))
        assert identity['loaded_libraries'] == {
            str(target/server['member'].removeprefix('./')): server['member_sha256']
        }
    elif remote_manifest.get('capture') == 'stock':
        target = root/'.local/remote'
        package_lock = (root/'dependencies/remote-exporter/source.json').read_bytes()
        binary, *libraries = json.loads(package_lock)['runtime_packages']
        executable = target/binary['member'].removeprefix('./')
        assert remote_manifest['exporter_sha256'] == binary['member_sha256']
        assert remote_manifest['build_manifest_sha256'] == hashlib.sha256(package_lock).hexdigest()
        assert identity['loaded_libraries'] == {
            str(target/library['member'].removeprefix('./')): library['member_sha256']
            for library in libraries
        }
        assert b'-viewonly' in (process/'cmdline').read_bytes().split(b'\0')
    else:
        target = root/'.local/remote-exporter'
        executable = target/'bin/x11vnc'
        build = json.loads((target/'build.json').read_bytes())
        assert build['output'] != str(target)
    assert Path(identity['binary']).resolve() == (process/'exe').resolve() == executable
    if session.get('host_backend') != 'headless':
        assert identity['binary_sha256'] == remote_manifest['exporter_sha256']
        assert identity['build_manifest_sha256'] == remote_manifest['build_manifest_sha256']
        assert len(identity['loaded_libraries']) == 2
    for path, expected in identity['loaded_libraries'].items():
        library = Path(path)
        assert library.is_relative_to(target)
        assert hashlib.sha256(library.read_bytes()).hexdigest() == expected

    remote = session['remote']
    environment = Path('/proc', str(remote['pid']))
    assert (environment/'cwd').resolve() == root/'remote'
    assert b'remote/gateway.py' in (environment/'cmdline').read_bytes().split(b'\0')
    base = remote['url'].rstrip('/')
    for url, path in (
        ('/', 'remote/index.html'),
        ('/viewer.js', 'remote/viewer.js'),
        ('/novnc/core/rfb.js', '.local/remote/usr/share/novnc/core/rfb.js'),
    ):
        with urlopen(base+url, timeout=5) as response:
            assert response.status == 200 and response.read() == (root/path).read_bytes(), url
    return dict(exporter_pid=identity['pid'], exporter_sha256=identity['binary_sha256'],
                source_epoch=identity['source_epoch'], gateway_pid=remote['pid'],
                loaded_libraries=identity['loaded_libraries'])


def appearance(client, control, run, session, root, scheme, *, change=False):
    desk = SESSION['Desktop'](run, session, control, client)
    window = desk.window(SETTINGS) or desk.open_app('System Settings', SETTINGS)
    BUNDLE['verify_qt'](window['pid'], root, 'settings/main.py')
    desk.control_click('display-settings.json', SETTINGS, 'appearance')

    def ui():
        return SESSION['read'](run/'display-settings.json').get('ui', {})

    wait(lambda: ui().get('section') == 'appearance', 'actual remote Settings Appearance page')
    if change:
        desk.control_click('display-settings.json', SETTINGS, scheme)
    wait(lambda: ui().get('scheme') == scheme, f'the {scheme} preference appears through the remote bundle')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, required=True)
    args = parser.parse_args()
    store = args.store.resolve(strict=True)
    cli, launch = BUNDLE['cli'], BUNDLE['launch']
    assert cli(store, 'status')['active'] is None, 'Use an unselected test store'
    old, new = (store/'versions'/version for version in ('before', 'after'))
    manifests = {root.name: json.loads((root/'bundle.json').read_bytes()) for root in (old, new)}
    assert manifests['before']['commit'] != manifests['after']['commit']
    assert manifests['before']['remote'] == manifests['after']['remote']
    base = Path(tempfile.mkdtemp(prefix='remote-release-bundle-', dir=ROOT/'.local/verification'))
    home, profile, candidate_profile = (base/name for name in ('home', 'profile', 'candidate-profile'))
    home.mkdir(mode=0o700)
    files = ('scripts/verify-remote-release-bundle.py', 'scripts/verify-release-bundle.py',
             'scripts/releasectl.py', 'scripts/remote_exporter.py', 'scripts/validation_remote.py',
             'scripts/verify-remote-input-integration.py', 'scripts/verify-session-profile.py',
             'scripts/control_client.py', 'scripts/validation.py')
    reference = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    before = [path_identity(path) for path in reference]
    result = dict(passed=False, bundles=manifests, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in files})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        assert cli(store, 'activate', 'before')['active'] == 'before'
        run = base/'original'
        with launch(store, run, home, profile, remote=True) as original:
            identity = check_release(original, old, manifests['before'])
            with ControlClient(original['runtime']) as control:
                with connection(original, run, control) as client:
                    appearance(client, control, run, original, old, 'dark', change=True)
                    cookie = client.cookie
                    switched = cli(store, 'activate', 'after')
                    assert switched['active'] == 'after' and switched['previous'] == 'before'
                    appearance(client, control, run, original, old, 'light', change=True)
                record('after activation, the original authenticated connection still changes the original Settings',
                       identity=identity)

                assert SESSION['command'](run, 'restart-remote').returncode == 0
                def restarted():
                    live = SESSION['read'](run/'session.json')
                    endpoint = live.get('remote') or {}
                    return live if endpoint.get('pid') and endpoint['pid'] != identity['gateway_pid'] else None
                replaced = wait(restarted, 'original bundle restarts its own gateway')
                unchanged = check_release(replaced, old, manifests['before'])
                assert unchanged == dict(identity, gateway_pid=unchanged['gateway_pid'])
                assert SESSION['no_old_cookie'](replaced['remote'], cookie)
                with connection(replaced, run, control) as client:
                    appearance(client, control, run, replaced, old, 'dark', change=True)
                record('gateway replacement keeps the original exporter and rejects the retired browser cookie',
                       identity=unchanged)

                run_after = base/'updated'
                with launch(store, run_after, home, candidate_profile, remote=True) as updated:
                    upgraded = check_release(updated, new, manifests['after'])
                    assert upgraded['exporter_pid'] != identity['exporter_pid']
                    assert upgraded['source_epoch'] != identity['source_epoch']
                    assert SESSION['no_old_cookie'](updated['remote'], cookie)
                    record('the new remote session uses the new bundle and an independent exporter and lease source',
                           identity=upgraded)
                    with ControlClient(updated['runtime']) as new_control:
                        version = check_browser(run_after, new_control, new)
                        record('an isolated sandboxed Chromium loads the packaged noVNC client and receives a frame',
                               chromium_version=version)
                        with connection(updated, run_after, new_control) as client:
                            rolled = cli(store, 'rollback')
                            assert rolled['active'] == 'before' and rolled['previous'] == 'after'
                            appearance(client, new_control, run_after, updated, new, 'dark', change=True)
                        assert SESSION['read'](profile/'config/luma/appearance.json')['scheme'] == 'dark'
                        record('rolling back the default does not interrupt the current new-bundle RFB connection')

        run = base/'restored'
        with launch(store, run, home, profile, remote=True) as restored:
            restored_identity = check_release(restored, old, manifests['before'])
            assert restored_identity['source_epoch'] != identity['source_epoch']
            with ControlClient(restored['runtime']) as control:
                with connection(restored, run, control) as client:
                    appearance(client, control, run, restored, old, 'dark')
        assert [path_identity(path) for path in reference] == before
        record('the next remote launch uses the rolled-back bundle and restores the original profile',
               identity=restored_identity)
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
