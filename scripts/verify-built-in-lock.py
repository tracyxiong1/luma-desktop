#!/usr/bin/env python3
"""Exercise the shipped lock screen against a real PAM stack in a private mount namespace."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
LOCKER = ROOT/'.local/session-lock/luma-lock'
POLICY = Path('/etc/pam.d/luma-lock')
CORE = ROOT/'target/debug/luma-compositor'
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), POLICY)

PAM_HELPER = """#!/usr/bin/python3
from pathlib import Path
import os
import sys
import time

observations = Path(sys.argv[1])
kind = os.environ.get('PAM_TYPE')
if kind == 'auth':
    valid = sys.stdin.buffer.read(512) == b'Quartz7'
    time.sleep(.70)
    result = 'password-ok' if valid else 'password-denied'
elif kind == 'account':
    valid = not (observations/'account-disabled').exists()
    result = 'account-ok' if valid else 'account-denied'
else:
    raise SystemExit(1)
with (observations/'events').open('a') as events:
    events.write(f'{kind} {os.environ["PAM_USER"]} {result}\\n')
raise SystemExit(0 if valid else 1)
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def launch_rejected(base, message):
    run = base/'invalid'
    cmd = [ROOT/'scripts/run-session.sh', '--output-dir', run, '--with-lock-screen']
    failed = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    assert failed.returncode == 2 and message in failed.stderr, failed.stderr
    assert not run.exists()


def exercise(desktop, run, observations, mode, record):
    session, control, remote = desktop.session, desktop.control, desktop.remote
    assert session['display'] != ':1' and session['session_lock'] == 'pam'
    outputs = desktop.state()['outputs']
    assert len(outputs) == (2 if mode == 'dual' else 1)
    notes = wait(lambda: desktop.window('org.luma.Probe'), 'Notes mapped')
    text_path = run/'input.txt'
    log = observations/'events'

    def text():
        return text_path.read_text() if text_path.exists() else ''

    def events():
        return log.read_text().splitlines() if log.exists() else []

    def metric():
        return control.request('metrics')

    def shot(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def update(name, check):
        return wait(lambda: image if check(image := shot(name)) else None, name)

    def key(*keys):
        desktop.send('key', *keys)

    x, y = notes['x']+100, notes['y']+180
    desktop.send('mousemove', x, y, 'click', 1, 'type', '--clearmodifiers', '--', 'before')
    wait(lambda: text() == 'before', 'initial Notes text')
    desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: metric()['session_lock'] == 'locked', 'built-in client requested ext-session-lock')
    def panel_colors(image):
        width, height = image.size
        centers = (width//4, 3*width//4) if mode == 'dual' else (width//2,)
        return [image.getpixel((center+102, height//2+90)) for center in centers]

    ready = update('01-lock', lambda img: all(rgb == (17, 30, 51) for rgb in panel_colors(img)))
    width, height = ready.size
    centers = (width//4, 3*width//4) if mode == 'dual' else (width//2,)
    center = centers[0]
    y_middle = height//2
    assert not metric()['presented_windows']
    record('the built-in lock screen renders a credential card on each output')

    if remote:
        area = (center-100, y_middle+95)
        region = REMOTE_STRIP(remote, area[0], 200, 68, y=area[1])
        expected = ready.crop((area[0], area[1], area[0]+200, area[1]+68))
        assert region.tobytes() == expected.tobytes()
        record('authenticated RFB decodes the same lock-screen pixels as the compositor')

    field = (center-130, y_middle+111, center+130, y_middle+151)
    prompt = ready.crop(field).tobytes()
    key('x')
    update('02-password-masked', lambda img: img.crop(field).tobytes() != prompt)
    key('Escape')
    update('03-password-cleared', lambda img: img.crop(field).tobytes() == prompt)
    assert events() == []
    record('the masked password field clears on Escape before contacting PAM')

    # A separate status area observes the failure message and checking message on the real frames.
    status = (center-145, y_middle+161, center+145, y_middle+190)
    initial = ready.crop(status).tobytes()
    desktop.send('mousemove', x, y, 'click', 1)
    key('x', 'Return')
    checking = update('04-authenticating', lambda img: img.crop(status).tobytes() != initial)
    wait(lambda: events() == ['auth root password-denied'], 'PAM rejects wrong password')
    denied = update('05-password-denied', lambda img: img.crop(status).tobytes() not in
                    (initial, checking.crop(status).tobytes()))
    assert metric()['session_lock'] == 'locked' and not metric()['presented_windows'] and text() == 'before'
    record('the PAM auth stack rejects an incorrect password and Notes receives no locked input')

    def submit_correct():
        # Exercise modifier decoding and editing before submitting to the actual PAM conversation.
        desktop.send('type', '--clearmodifiers', '--', 'Quartzx')
        key('BackSpace', '7', 'Return')

    (observations/'account-disabled').touch()
    submit_correct()
    wait(lambda: events()[-2:] == ['auth root password-ok', 'account root account-denied'],
         'PAM account stack rejects correct credential')
    update('06-account-denied', lambda img: img.crop(status).tobytes() == denied.crop(status).tobytes())
    assert metric()['session_lock'] == 'locked' and text() == 'before'
    record('account policy denial keeps the desktop locked even after password approval')

    (observations/'account-disabled').unlink()
    submit_correct()
    wait(lambda: events()[-2:] == ['auth root password-ok', 'account root account-ok'], 'PAM approves account')
    wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'], 'real unlock')
    key('c')
    wait(lambda: text() == 'beforec', 'Notes focus recovered')
    shot('07-desktop-restored')
    record('password and account approval are both required to restore Notes and its keyboard focus')


def fixture(base, mode, record):
    launch_rejected(base, 'root-owned /etc/pam.d/luma-lock')
    record('launcher refuses a missing PAM policy before creating a display')
    observations = base/'pam-fixture'
    observations.mkdir(0o700)
    helper = observations/'gate'
    helper.write_text(PAM_HELPER)
    helper.chmod(0o700)
    module = Path('/usr/lib/x86_64-linux-gnu/security/pam_exec.so')
    assert module.is_file()
    path = shlex.join([str(helper), str(observations)])
    POLICY.write_text(f'auth required {module} expose_authtok quiet quiet_log {path}\n'
                      f'account required {module} quiet quiet_log {path}\n')
    POLICY.chmod(0o666)
    launch_rejected(base, 'root-owned /etc/pam.d/luma-lock')
    record('launcher refuses a policy writable by ordinary group or other users')
    POLICY.chmod(0o644)

    home, run = base/'home', base/'live'
    home.mkdir(0o700)
    remote_mode = mode == 'remote'
    options = ['--with-lock-screen']
    if mode == 'dual':
        options += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
    with HELPERS['launch'](run, home, None, remote=remote_mode, extra_args=options) as (_, session):
        assert session['display'] != ':1'
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_mode else None
            try:
                desktop = HELPERS['Desktop'](run, session, control, remote)
                exercise(desktop, run, observations, mode, record)
            finally:
                if remote:
                    remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('native', 'remote', 'dual'), default='native')
    parser.add_argument('--private-run', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.private_run:
        # The fixture only writes to the bind-mounted empty directory created by its parent.
        assert Path('/etc/pam.d').samefile(args.private_run/'private-pam')
        checks = []
        def record(name):
            checks.append(name)
            print(name, flush=True)
        fixture(args.private_run, args.mode, record)
        (args.private_run/'checks.json').write_text(json.dumps(checks))
        return

    base = Path(tempfile.mkdtemp(prefix='built-in-lock-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    (base/'private-pam').mkdir(0o700)
    before = tuple(map(path_identity, REFERENCE))
    sources = [Path(__file__).resolve(), *sorted((ROOT/'session-lock').glob('*.[ch]')),
               ROOT/'scripts/build.sh', ROOT/'scripts/build-session-lock.sh', ROOT/'scripts/run-session.py',
               ROOT/'scripts/release_deb.py', ROOT/'dependencies/locker-build-packages.sha256',
               ROOT/'protocols/ext-session-lock-v1.xml']
    result = dict(mode=args.mode, passed=False, checks=[], core_sha256=digest(CORE), locker_sha256=digest(LOCKER),
                  source_sha256={str(src.relative_to(ROOT)): digest(src) for src in sources})
    try:
        subprocess.run(['unshare', '--user', '--map-root-user', '--mount', '--propagation', 'private', '--',
                        '/bin/sh', '-c', 'mount --bind "$1/private-pam" /etc/pam.d && shift && exec "$@"',
                        'isolated-pam', base, '/usr/bin/python3', __file__, '--private-run', base,
                        '--mode', args.mode], check=True)
        assert before == tuple(map(path_identity, REFERENCE))
        result['checks'] = json.loads((base/'checks.json').read_text()) + [
            'the host PAM policy and reference display paths retained their identities']
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
