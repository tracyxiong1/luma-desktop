#!/usr/bin/env python3
"""Verify direct headless RFB with Chromium, session locking and gateway replacement."""
import argparse
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import socket
import tempfile
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from control_client import ControlClient
from validation import wait, path_identity
from validation_remote import RemoteInput, wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
HEADLESS = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))
SESSION = HEADLESS['SESSION']
LOCK = HEADLESS['PORTAL']['LOCK']


def private_exporter(session):
    source = session['remote_exporter']
    assert Path(source['binary']).name == 'headless-capture'
    assert len(source['loaded_libraries']) == 1
    assert Path(next(iter(source['loaded_libraries']))).name.startswith('libvncserver.so.')
    assert session['remote_status'] == 'running'
    with closing(socket.socket(socket.AF_UNIX)) as peer:
        peer.settimeout(3)
        peer.connect(source['rfb_socket'])
        assert peer.recv(12) == b'', 'a non-gateway peer received the RFB banner'


def check_browser(base, run, control, result):
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ.get('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                         chromium_sandbox=True,
                                         args=['--disable-gpu', '--disable-background-networking'])
        try:
            result['chromium'] = browser.version
            page = browser.new_page(viewport={'width': 1440, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            try:
                page.goto((run/'remote-url').read_text().strip())
            except PlaywrightError:
                # Playwright includes the credential-bearing navigation URL in the call log.
                raise RuntimeError('Unable to load the private desktop viewer') from None
            page.locator('body[data-state="connected"]').wait_for()
            wait_for_frame_encoding(run/'remote-exporter-1.log', 'hextile')
            lease = control.request('remote_input_status')['remote_input']
            assert lease['delivery'] == 'control' and lease['phase'] == 'active'
            for width, height in ((1440, 1000), (1024, 768), (1512, 982)):
                page.set_viewport_size({'width': width, 'height': height})
                page.wait_for_function("""() => {
                    const canvas = document.querySelector('#desktop canvas');
                    const box = document.querySelector('#desktop').getBoundingClientRect();
                    return document.body.dataset.state === 'connected'
                      && canvas.width === Math.floor(box.width/4)*4
                      && canvas.height === Math.floor(box.height/4)*4
                      && canvas.getContext('2d').getImageData(200, 300, 1, 1).data[3] === 255;
                }""", timeout=15000)
                canvas = page.locator('#desktop canvas')
                pixels = canvas.evaluate('el => [el.width, el.height]')
                output = control.state()['state']['outputs'][0]
                assert output['presented_configuration_id'] == output['configuration_id']
                assert pixels == [output['physical_width'], output['physical_height']]
                result['resizes'].append(dict(viewport=[width, height], pixels=pixels))
            assert not errors and '#' not in page.url and not page.evaluate('document.cookie')
            result['checks'].append('Chromium canvas follows the viewport through three physical modes')
            box = canvas.bounding_box()
            notes = HEADLESS['visible'](control, 'org.luma.Probe')
            page.mouse.click(box['x']+(notes['x']+100)*box['width']/pixels[0],
                             box['y']+(notes['y']+180)*box['height']/pixels[1])
            page.keyboard.type('headless')
            wait(lambda: (run/'input.txt').is_file() and (run/'input.txt').read_text() == 'headless',
                 'Notes input from browser')
            page.wait_for_function("""([x, y]) => {
                const canvas = document.querySelector('#desktop canvas');
                const [r, g, b] = canvas.getContext('2d').getImageData(x, y, 1, 1).data;
                return r > g+70 && r > b+70;
            }""", arg=[notes['x']+22, notes['y']+20], timeout=8000)
            page.screenshot(path=base/'chromium.png')
            result['checks'].append('real mouse focus, keyboard input and updated window pixels')
        finally:
            browser.close()
    wait(lambda: (s := control.request('remote_input_status')['remote_input'])['phase'] == 'fenced'
         and s['terminal_count'] > lease['terminal_count'], 'browser retirement')


def solid(client, color):
    w, h = client.handshake['width'], client.handshake['height']
    return LOCK['REMOTE_STRIP'](client, 0, w, h).getextrema() == tuple((v, v) for v in color)


def check_lock(control, run, commands, session, result, product):
    remote = RemoteInput(session, run, control)

    def metrics():
        return control.request('metrics')

    try:
        remote.input('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: (commands/'locked').is_file() and metrics()['session_lock'] == 'locked', 'screen lock')
        assert not metrics()['presented_windows']
        wait(lambda: solid(remote, LOCK['BLACK']), 'entire RFB output black before locker draws')
        (commands/'draw').touch()
        wait(lambda: solid(remote, LOCK['LOCK_COLOR']), 'locker replaces black on RFB')
        result['checks'].append('protected output replaces every pixel with black then the lock screen')
    finally:
        remote.close(control)

    assert SESSION['command'](run, 'restart-remote', session_root=product).returncode == 0

    def restarted():
        current = SESSION['read'](run/'session.json')
        return current if (current.get('remote_status') == 'running' and current.get('remote')
                           and current['remote']['pid'] != session['remote']['pid']) else None

    current = wait(restarted, 'replacement gateway', 25)
    assert current['compositor_pid'] == session['compositor_pid']
    assert current['remote_exporter']['pid'] == session['remote_exporter']['pid']
    private_exporter(current)
    remote = RemoteInput(current, run, control)
    try:
        assert solid(remote, LOCK['LOCK_COLOR']), 'the first frame after reconnect must still be protected'
        remote.input('key', 'a', 'Return')
        wait(lambda: metrics()['session_lock'] == 'unlocked' and metrics()['presented_windows'], 'unlock')
        remote.input('key', 'x')
        wait(lambda: (run/'input.txt').read_text() == 'headlessx', 'same Notes after gateway restart')
        result['checks'].append('new gateway starts locked and the original editor resumes after unlock')
    finally:
        remote.close(control)


def check_recovery(process, run, commands, first, result):
    def type_in_editor(client, control, directory, key):
        notes = wait(lambda: HEADLESS['visible'](control, 'org.luma.Probe'), 'editor visible')
        client.input('mousemove', str(notes['x']+100), str(notes['y']+180), 'click', '1', 'key', key)
        log = directory/'input.txt'
        wait(lambda: log.is_file() and log.read_text() == key, 'editor input')

    recovery = runpy.run_path(str(ROOT/'scripts/verify-core-recovery.py'))
    first_dir = Path(first['run_directory'])
    assert first_dir == run/'generation-001' and first['session_pid'] == process.pid
    with ExitStack() as stack:
        owned = [recovery['pidfd'](stack, pid) for pid in (
            first['compositor_pid'], first['shell_pid'], first['dbus_pid'],
            first['remote_exporter']['pid'], first['remote']['pid'])]
        with ControlClient(first['runtime']) as control:
            epoch = control.epoch
            old = RemoteInput(first, first_dir, control)
            stack.callback(old.socket.close)
            token = parse_qs(urlsplit((run/'remote-url').read_text().strip()).fragment)['token'][0]
            type_in_editor(old, control, first_dir, 'q')
            assert process.poll() is None and recovery['ready'](process, run, 1)['compositor_pid'] == first['compositor_pid']
            signal.pidfd_send_signal(owned[0], signal.SIGKILL)

        second = recovery['ready'](process, run, 2)
        second_dir = Path(second['run_directory'])
        assert second_dir == run/'generation-002' and second['session_pid'] == process.pid
        assert second['runtime'] != first['runtime'] and not Path(first['runtime']).exists()
        failed = SESSION['read'](first_dir/'session.json')
        assert failed['session_status'] == 'failed' and failed['session_failure']['component'] == 'compositor'
        assert failed['session_failure']['exit_code'] == -signal.SIGKILL
        for fd in owned:
            wait(lambda: select.select([fd], [], [], 0)[0], 'old generation process exit')
        wait(lambda: not old.socket.thread.is_alive(), 'retired RFB connection')
        assert second['remote_input_source'] != first['remote_input_source']
        assert recovery['EXIT']['session_code'](second['remote']['url'], cookie=old.cookie) == 401
        assert recovery['EXIT']['session_code'](second['remote']['url'], token=token) == 403
        assert (run/'remote-url').read_bytes() == (second_dir/'remote-url').read_bytes()
        result['checks'].append('Core loss retires the old desktop, frame exporter, gateway and credentials')

    private_exporter(second)
    with ControlClient(second['runtime']) as control:
        assert control.epoch != epoch
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'replacement starts locked')
        assert not control.request('metrics')['presented_windows']
        assert HEADLESS['check_backend'](second_dir, second, control) == result['backend']
        remote = RemoteInput(second, second_dir, control)
        try:
            assert solid(remote, LOCK['BLACK']), 'replacement must protect its first frame'
            (commands/'draw').touch()
            wait(lambda: solid(remote, LOCK['LOCK_COLOR']), 'replacement lock pixels')
            remote.input('key', 'z', 'Return')
            wait(lambda: (commands/'rejected').is_file(), 'locker rejection')
            assert not control.request('metrics')['presented_windows'] and solid(remote, LOCK['LOCK_COLOR'])
            result['checks'].append('first recovered frame is black and rejected unlock keeps the locker visible')
            remote.input('key', 'a', 'Return')
            wait(lambda: control.request('metrics')['session_lock'] == 'unlocked'
                 and HEADLESS['visible'](control, 'org.luma.Probe'), 'second desktop unlock')
            type_in_editor(remote, control, second_dir, 'x')
            assert (first_dir/'input.txt').read_text() == 'q'
            result['checks'].append('unlock routes input to a fresh editor on the replacement desktop')
        finally:
            remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--recover-core', action='store_true', help='exercise Core loss instead of browser resizing')
    args = parser.parse_args()
    if args.profile and args.installed_bundle:
        parser.error('installed bundles select their own build profile')
    base = Path(tempfile.mkdtemp(prefix='headless-remote-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], resizes=[], gpu_validation=False)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = list(map(path_identity, refs))
    product, launch = ROOT, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['commit'] = manifest['commit']
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    wrapper = base/'test-locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    wrapper.chmod(0o700)
    try:
        flags = ['--headless', '--session-locker', str(wrapper)]
        if args.profile:
            flags.extend(['--profile', args.profile])
        if args.recover_core:
            flags.append('--recover-core')
        with launch(run, home, base/'profile' if args.recover_core else None, remote=True,
                    extra_args=flags) as (process, session):
            with ControlClient(session['runtime']) as control:
                directory = Path(session['run_directory']) if args.recover_core else run
                result['backend'] = HEADLESS['check_backend'](directory, session, control)
                result['core'] = session['compositor_build']
                result['exporter_sha256'] = session['remote_exporter']['binary_sha256']
                if args.installed_bundle:
                    assert result['exporter_sha256'] == manifest['remote']['headless_capture_sha256']
                private_exporter(session)
                result['checks'].append('no host display and only the supervised gateway can read frames')
                if not args.recover_core:
                    check_browser(base, run, control, result)
                    check_lock(control, run, commands, session, result, product)
            if args.recover_core:
                check_recovery(process, run, commands, session, result)
        assert process.returncode == 0 and before == list(map(path_identity, refs))
        result['checks'].append('launcher retired its resources, preserving the reference desktop')
        result['passed'] = True
    finally:
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(*result['checks'], sep='\n')


if __name__ == '__main__':
    main()
