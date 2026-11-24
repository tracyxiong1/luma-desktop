#!/usr/bin/env python3
"""Exercise the shipped lock screen against a real PAM stack in a private mount namespace."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
LOCKER = ROOT/'.local/session-lock/luma-lock'
POLICY = Path('/etc/pam.d/luma-lock')
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), POLICY)
AT_ROOT = '/org/a11y/atspi/accessible/root'
ACCESSIBLE = 'org.a11y.atspi.Accessible'

PAM_HELPER = """#!/usr/bin/python3
from pathlib import Path
import os
import sys
import time

observations = Path(sys.argv[1])
kind = os.environ.get('PAM_TYPE')
if kind == 'auth':
    valid = sys.stdin.buffer.read(512) == b'Quartz7'
    if (observations/'block-auth').exists():
        (observations/'blocked-pam').write_text(str(os.getpid()) + '\\n')
        time.sleep(45)
    elif (observations/'slow-auth').exists():
        (observations/'auth-started').touch()
        time.sleep(6.5)
    else:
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


def kill_process(pid):
    fd = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def process_identity(pid):
    state, parent, group, session, *_ = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
    return dict(pid=pid, state=state, parent=int(parent), group=int(group), session=int(session))


class LockAccessibility:
    def __init__(self, orca, session):
        self.orca = orca
        self.speech = {'startup': orca.start()}
        self.address = self.call(session['dbus_address'], 'call', 'org.a11y.Bus', '/org/a11y/bus',
                                 'org.a11y.Bus', 'GetAddress')['data'][0]
        self.application = None

    @staticmethod
    def call(address, *args, reject=False):
        result = subprocess.run(['busctl', '--json=short', f'--address={address}', '--timeout=2', '--', *args],
                                capture_output=True, text=True, timeout=4)
        if reject:
            assert result.returncode != 0 and 'could not be found' in result.stderr, result.stderr
            return None
        result.check_returncode()
        return json.loads(result.stdout)

    def get(self, destination, path, name):
        return self.call(self.address, 'get-property', destination, path, ACCESSIBLE, name)['data']

    def method(self, destination, path, member):
        return self.call(self.address, 'call', destination, path, ACCESSIBLE, member)['data'][0]

    def find_lock(self):
        for owner, path in self.method('org.a11y.atspi.Registry', AT_ROOT, 'GetChildren'):
            try:
                if self.get(owner, path, 'Name') == 'Luma Lock Screen':
                    return owner, path
            except subprocess.CalledProcessError:
                continue  # Another application may have just left the registry.
        return None

    def inspect_password(self):
        password = AT_ROOT+'/password'
        assert self.get(self.application, password, 'Name') == 'Password'
        assert self.method(self.application, password, 'GetRole') == 40
        assert self.method(self.application, password, 'GetState')[0] & (1 << 12)
        assert self.method(self.application, password, 'GetInterfaces') == [ACCESSIBLE]
        for interface, member, args in [('Text', 'GetText', ['ii', '0', '-1']),
                                        ('EditableText', 'SetTextContents', ['s', 'Quartz7']),
                                        ('Action', 'DoAction', ['i', '0'])]:
            self.call(self.address, 'call', self.application, password,
                      'org.a11y.atspi.'+interface, member, *args, reject=True)

    def attach(self):
        self.application, path = wait(self.find_lock, 'real lock screen AT-SPI tree')
        assert path == AT_ROOT
        assert self.method(self.application, path, 'GetChildren') == [[self.application, AT_ROOT+'/frame']]
        assert self.method(self.application, AT_ROOT+'/frame', 'GetChildren') == [
            [self.application, AT_ROOT+'/password'], [self.application, AT_ROOT+'/status']]
        self.inspect_password()

    def publisher_pid(self):
        return self.call(self.address, 'call', 'org.freedesktop.DBus', '/org/freedesktop/DBus',
                         'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
                         's', self.application)['data'][0]

    def state(self, label):
        return self.get(self.application, AT_ROOT+'/status', 'Name') == label

    def hear(self, event, checkpoint, phrase):
        self.speech[event] = self.orca.hear(checkpoint, phrase)


def launch_rejected(base, message, options):
    run = base/'invalid'
    cmd = [*options.get('launcher', [ROOT/'scripts/run-session.sh']), '--output-dir', run, '--with-lock-screen']
    failed = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    assert failed.returncode == 2 and message in failed.stderr, failed.stderr
    assert not run.exists()


def open_controls(desktop, keyboard=False):
    def panel():
        return HELPERS['read'](desktop.run/'shell-state.json').get('top_panel', {})

    if keyboard:
        desktop.send('key', 'Super_L+F2')
        wait(lambda: panel().get('desktop_focused') and panel().get('native_focused'), 'menu bar keyboard focus')
        desktop.send('key', 'Right', 'Right')
        wait(lambda: panel().get('control_button', {}).get('focused'), 'selected Controls button')
        desktop.send('key', 'Down')
    else:
        control = wait(lambda: panel().get('control_button'), 'Controls button geometry')
        desktop.send('mousemove', round(control['x']+control['width']/2),
                     round(control['y']+control['height']/2), 'click', 1)
    wait(lambda: panel().get('control_center', {}).get('native_focused'), 'real Control Center popup')
    return lambda: panel().get('control_center', {}).get('visible')


def lock_from_controls(desktop, entry, a11y, record):
    keyboard = entry == 'keyboard'
    visible = open_controls(desktop, keyboard)
    control = desktop.control
    rejected = control.request('shell_action', shell_generation='1', actor='input', action_id='a'*32,
                               popup_context='1', trigger=dict(press='1', release='2'),
                               action=dict(type='lock_session'))
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'shell_peer_mismatch'
    assert control.request('metrics')['session_lock'] == 'unlocked'
    record('an ordinary control peer cannot activate Lock Screen while Control Center is open')

    a11y.node('Lock Screen', 'push button')
    capture(desktop.session['display'], desktop.session['xauthority'],
            desktop.run/'00-control-center.png', desktop.session['host_window'])
    if entry == 'pointer':
        def lock_point():
            def geometry():
                panel = HELPERS['read'](desktop.run/'shell-state.json').get('top_panel', {})
                return panel.get('control_center', {}).get('lock_button')
            box = wait(geometry, 'lock button geometry')
            return round(box['x']+box['width']/2), round(box['y']+box['height']/2)

        point = lock_point()
        desktop.send('mousemove', *point, 'mousedown', 1)
        wait(lambda: (node := a11y.find('Lock Screen', 'push button')) and 'pressed' in node['states'],
             'actual button press')
        desktop.send('mousemove', 15, 390, 'mouseup', 1)
        time.sleep(.20)
        assert control.request('metrics')['session_lock'] == 'unlocked'
        if visible():
            desktop.send('key', 'Escape')
            wait(lambda: not visible(), 'cancelled Control Center closed')
        open_controls(desktop)
        point = lock_point()
        record('pointer release outside Lock Screen cancels the press')
        desktop.send('mousemove', *point, 'mousedown', 1)
        wait(lambda: (node := a11y.find('Lock Screen', 'push button')) and 'pressed' in node['states'],
             'actual retry press')
        desktop.send('mouseup', 1)
    elif entry == 'keyboard':
        for _ in range(16):
            if a11y.find('Lock Screen', 'push button', focused=True):
                break
            desktop.send('key', 'Tab')
            time.sleep(.06)
        else:
            raise AssertionError('keyboard could not focus Lock Screen')
        desktop.send('key', 'space')
    else:
        a11y.press('Lock Screen', 'push button')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'Control Center starts real locker')
    record('Control Center locks through the original '+entry+' activation')


def exercise(desktop, run, observations, mode, record, entry, a11y, lock_a11y, stall, attempt_recovery):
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
    if lock_a11y:
        assert lock_a11y.find_lock() is None
        lock_checkpoint = lock_a11y.orca.checkpoint()
    if entry == 'shortcut':
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    else:
        lock_from_controls(desktop, entry, a11y, record)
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
    if lock_a11y:
        lock_a11y.attach()
        assert lock_a11y.state('Press Enter to unlock')
        lock_a11y.hear('focus', lock_checkpoint, 'Password')
        record('Orca synthesizes speech for the real focused password control')

    if remote:
        area = (center-100, y_middle+95)
        region = REMOTE_STRIP(remote, area[0], 200, 68, y=area[1])
        expected = ready.crop((area[0], area[1], area[0]+200, area[1]+68))
        pixels = expected.tobytes()
        if region.tobytes() != pixels:
            region.save(run/'initial-rfb-lock-strip.png')
            wait(lambda: REMOTE_STRIP(remote, area[0], 200, 68, y=area[1]).tobytes() == pixels,
                 'authenticated RFB presents the current lock-screen pixels')
        record('authenticated RFB decodes the same lock-screen pixels as the compositor')

    field = (center-130, y_middle+111, center+130, y_middle+151)
    prompt = ready.crop(field).tobytes()
    key('x')
    update('02-password-masked', lambda img: img.crop(field).tobytes() != prompt)
    if lock_a11y:
        lock_a11y.inspect_password()
        record('a nonempty password field exposes neither text nor editing or activation methods to AT-SPI')
    key('Escape')
    update('03-password-cleared', lambda img: img.crop(field).tobytes() == prompt)
    assert events() == []
    record('the masked password field clears on Escape before contacting PAM')

    # A separate status area observes the failure message and checking message on the real frames.
    status = (center-145, y_middle+161, center+145, y_middle+190)
    initial = ready.crop(status).tobytes()
    desktop.send('mousemove', x, y, 'click', 1)
    if lock_a11y:
        failure_checkpoint = lock_a11y.orca.checkpoint()
    key('x', 'Return')
    checking = update('04-authenticating', lambda img: img.crop(status).tobytes() != initial)
    if lock_a11y:
        wait(lambda: lock_a11y.state('Checking password…'), 'AT-SPI checking state')
    wait(lambda: events() == ['auth root password-denied'], 'PAM rejects wrong password')
    denied = update('05-password-denied', lambda img: img.crop(status).tobytes() not in
                    (initial, checking.crop(status).tobytes()))
    assert metric()['session_lock'] == 'locked' and not metric()['presented_windows'] and text() == 'before'
    record('the PAM auth stack rejects an incorrect password and Notes receives no locked input')
    if lock_a11y:
        wait(lambda: lock_a11y.state('Couldn’t unlock. Try again.'), 'AT-SPI authentication denied')
        lock_a11y.hear('checking', failure_checkpoint, 'Checking password')
        lock_a11y.hear('denied', failure_checkpoint, 'Try again.')
        record('Orca synthesizes both the in-progress check and the PAM denial')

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
    if lock_a11y:
        checkpoint = lock_a11y.orca.checkpoint()
        previous = events()
        POLICY.chmod(0o666)
        try:
            submit_correct()
            wait(lambda: lock_a11y.state('Authentication is unavailable.'), 'AT-SPI authentication unavailable')
            lock_a11y.hear('unavailable', checkpoint, 'Authentication is unavailable.')
            assert metric()['session_lock'] == 'locked' and events() == previous
        finally:
            POLICY.chmod(0o644)
        record('Orca synthesizes authentication unavailable while an invalid PAM policy keeps the screen locked')
    submit_correct()
    wait(lambda: events()[-2:] == ['auth root password-ok', 'account root account-ok'], 'PAM approves account')
    wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'], 'real unlock')
    if lock_a11y:
        wait(lambda: lock_a11y.find_lock() is None, 'lock accessibility application removed on unlock')
        record('successful unlock removes the lock screen application from the accessibility tree')
    if entry != 'shortcut':
        wait(lambda: not HELPERS['read'](run/'shell-state.json').get('top_panel', {}).get(
            'control_center', {}).get('visible'), 'Control Center closes on lock')
    key('c')
    wait(lambda: text() == 'beforec', 'Notes focus recovered')
    shot('07-desktop-restored')
    record('password and account approval are both required to restore Notes and its keyboard focus')

    def relock():
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: metric()['session_lock'] == 'locked', 'replacement lock screen')
        if lock_a11y:
            lock_a11y.attach()

    if lock_a11y:
        relock()
        publisher = lock_a11y.publisher_pid()
        kill_process(publisher)
        wait(lambda: lock_a11y.find_lock() is None, 'dead publisher application removed')
        assert metric()['session_lock'] == 'locked' and not metric()['presented_windows']
        submit_correct()
        wait(lambda: metric()['session_lock'] == 'unlocked', 'PAM unlocks after publisher failure')
        record('loss of the AT-SPI publisher preserves screen protection and the normal PAM unlock path')

    core = session['compositor_pid']

    def locker_child():
        for pid in Path(f'/proc/{core}/task/{core}/children').read_text().split():
            try:
                if Path(f'/proc/{pid}/comm').read_text().strip() == 'luma-lock':
                    return int(pid)
            except FileNotFoundError:
                continue
        return None

    relock()
    locker_pid = wait(locker_child, 'the shipped locker child is alive')
    update('08-pam-before-crash', lambda img: img.crop(field).tobytes() == prompt)
    if stall:
        os.kill(locker_pid, signal.SIGSTOP)
        try:
            time.sleep(1.25)
            assert locker_child() == locker_pid
        finally:
            os.kill(locker_pid, signal.SIGCONT)
        record('a brief pause preserves the same healthy authentication process')
    key('x')
    update('09-pam-partial-before-crash', lambda img: img.crop(field).tobytes() != prompt)
    old_application = lock_a11y.application if lock_a11y else None
    if stall:
        os.kill(locker_pid, signal.SIGSTOP)
    else:
        kill_process(locker_pid)
    try:
        wait(lambda: not Path(f'/proc/{locker_pid}').exists(), 'old locker is retired', timeout=9)
    except AssertionError:
        state = Path(f'/proc/{locker_pid}/status').read_text().split('State:')[1].split()[0]
        (run/'stall-observation.json').write_text(json.dumps(dict(
            old_pid=locker_pid, process_state=state, session_lock=metric()['session_lock'])))
        raise
    successor = wait(locker_child, 'the shipped locker was replaced')
    assert successor != locker_pid
    if stall:
        assert 'health_timeout' in (run/'compositor.log').read_text()
        record('the built-in locker’s stalled event loop is identified and replaced')
    wait(lambda: metric()['session_lock'] == 'locked', 'replacement lock is confirmed')
    update('10-pam-after-crash', lambda img: all(rgb == (17, 30, 51) for rgb in panel_colors(img))
           and img.crop(field).tobytes() == prompt)
    if lock_a11y:
        wait(lambda: (app := lock_a11y.find_lock()) and app[0] != old_application,
             'the replacement locker publishes a fresh AT-SPI application')
        lock_a11y.attach()
        record('locker failure replaces the AT-SPI application')
    assert not metric()['presented_windows'] and text() == 'beforec'
    if stall:
        (observations/'slow-auth').touch()
    submit_correct()
    if stall:
        wait(lambda: (observations/'auth-started').exists(), 'the actual PAM worker started waiting')
        time.sleep(5.3)
        assert locker_child() == successor and metric()['session_lock'] == 'locked'
        record('a slow PAM check does not retire a responsive lock screen')
    wait(lambda: metric()['session_lock'] == 'unlocked', 'fresh PAM authentication unlocks the same Core')
    assert desktop.window('org.luma.Probe')['id'] == notes['id']
    record('the shipped locker recovers with an empty field and requires fresh PAM authentication')

    if attempt_recovery:
        (observations/'slow-auth').unlink(missing_ok=True)
        for interruption in ('timeout', 'escape', 'locker-exit'):
            cancel = interruption == 'escape'
            locker_exit = interruption == 'locker-exit'
            relock()
            same_locker = wait(locker_child, 'the same locker will handle the next attempt')
            marker = observations/'block-auth'
            helper_file = observations/'blocked-pam'
            helper_file.unlink(missing_ok=True)
            marker.touch()
            previous = events()
            started = time.monotonic()
            checkpoint = lock_a11y.orca.checkpoint() if lock_a11y else None
            submit_correct()
            pid = wait(lambda: helper_file.exists() and helper_file.read_text().strip(), 'real PAM helper blocked')
            fd = os.pidfd_open(int(pid))
            helper = select.poll()
            helper.register(fd, select.POLLIN)
            prefix = 'pam-attempt-'+interruption
            try:
                checking_pixels = checking.crop(status).tobytes()
                wait(lambda: shot(prefix+'-checking').crop(status).tobytes() == checking_pixels,
                     'the actual lock screen is checking')
                if cancel:
                    key('Escape')
                if locker_exit:
                    kill_process(same_locker)
                    wait(lambda: (pid := locker_child()) and pid != same_locker
                         and metric()['session_lock'] == 'locked', 'a new locker is confirmed')
                    if lock_a11y:
                        lock_a11y.attach()
                expected = (lambda pixels: pixels == initial) if cancel or locker_exit else (
                    lambda pixels: pixels not in (initial, checking_pixels, denied.crop(status).tobytes()))
                image = wait(lambda: image if expected((image := shot(prefix)).crop(status).tobytes()) else None,
                             'the password prompt returns' if cancel or locker_exit else 'PAM timeout is visible',
                             timeout=3 if cancel or locker_exit else 18)
                elapsed = time.monotonic() - started
                if interruption == 'timeout':
                    assert 14.5 <= elapsed < 19, elapsed
                assert image.crop(field).tobytes() == prompt
                assert helper.poll(1000), 'the abandoned PAM helper is still running'
                if lock_a11y:
                    message = 'Press Enter to unlock' if cancel or locker_exit else 'Authentication timed out. Try again.'
                    wait(lambda: lock_a11y.state(message), 'AT-SPI announces the resulting authentication state')
                    if interruption == 'timeout':
                        lock_a11y.hear('timeout', checkpoint, 'Authentication timed out.')
                remains = locker_child() == same_locker
                assert remains != locker_exit and metric()['session_lock'] == 'locked'
                assert not metric()['presented_windows'] and events() == previous and text() == 'beforec'
                (run/(prefix+'-observation.json')).write_text(json.dumps(dict(
                    elapsed=elapsed, same_locker=remains, helper_running=False, locked='locked', still_checking=False)))
            except AssertionError:
                (run/(prefix+'-observation.json')).write_text(json.dumps(dict(
                    elapsed=time.monotonic()-started, same_locker=locker_child() == same_locker,
                    helper_running=not helper.poll(0), locked=metric()['session_lock'],
                    still_checking=shot(prefix+'-observed').crop(status).tobytes() == checking_pixels)))
                raise
            finally:
                marker.unlink()
                if not helper.poll(0):
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                os.close(fd)
            record({'escape': 'Escape retires a blocked PAM helper without unlocking',
                    'timeout': 'the authentication deadline retires the blocked helper and preserves the same locker',
                    'locker-exit': 'an abrupt locker exit also retires its in-progress PAM helper'}[interruption])
            if lock_a11y and interruption == 'timeout':
                record('Orca reads the authentication timeout on the lock screen')

            submit_correct()
            wait(lambda: metric()['session_lock'] == 'unlocked', 'a fresh PAM check unlocks the same session')
            assert events() == previous + ['auth root password-ok', 'account root account-ok']
            assert desktop.window('org.luma.Probe')['id'] == notes['id']
            record('a fresh credential can unlock the same session after '+interruption)


def stop_during_auth(process, desk, root, shutdown, observations, record, entry, a11y):
    run, session, control = desk.run, desk.session, desk.control
    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes is mapped before requesting the lock')
    desk.send('mousemove', notes['x']+100, notes['y']+180, 'click', 1,
              'type', '--clearmodifiers', '--', 'before')
    note_input = run/'input.txt'
    wait(lambda: note_input.exists() and note_input.read_text() == 'before', 'live keyboard input reaches Notes')
    if entry == 'shortcut':
        desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    else:
        lock_from_controls(desk, entry, a11y, record)
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the built-in locker confirms lock')

    def painted():
        frame = capture(session['display'], session['xauthority'], run/'before-stop.png', session['host_window'])
        width, height = frame.size
        center = width//4 if len(desk.state()['outputs']) == 2 else width//2
        return frame.getpixel((center+102, height//2+90)) == (17, 30, 51)

    wait(painted, 'the built-in locker presents its empty password card')
    (observations/'block-auth').touch()
    desk.send('type', '--clearmodifiers', '--', 'Quartz7')
    desk.send('key', 'Return')
    marker = observations/'blocked-pam'
    helper = int(wait(lambda: marker.exists() and marker.read_text().strip(), 'the PAM helper is blocked'))
    with ExitStack() as stack:
        descendants = [process_identity(helper)]
        while descendants[-1]['pid'] != session['compositor_pid']:
            assert len(descendants) < 6, descendants
            descendants.append(process_identity(descendants[-1]['parent']))
        descriptors = []
        for member in descendants:
            descriptor = os.pidfd_open(member['pid'])
            stack.callback(os.close, descriptor)
            descriptors.append(descriptor)
        helper_poll = select.poll()
        helper_poll.register(descriptors[0], select.POLLIN)
        info = dict(contract=shutdown, descendants=descendants)
        try:
            if shutdown == 'paused-core':
                signal.pidfd_send_signal(descriptors[-1], signal.SIGSTOP)
                wait(lambda: process_identity(session['compositor_pid'])['state'] == 'T', 'private Core is paused')
            start = time.monotonic()
            stop = HELPERS['command'](run, 'stop', session_root=root)
            stop.check_returncode()
            assert process.wait(timeout=24) == 0
            terminal = HELPERS['read'](run/'session.json')
            info.update(elapsed=time.monotonic()-start, status=terminal['session_status'],
                        helper_retired=bool(helper_poll.poll(1000)))
            assert terminal['session_status'] == 'stopped' and terminal['session_failure'] is None
            assert not Path(session['runtime']).exists()
            assert not (observations/'events').exists()
            assert note_input.read_text() == 'before'
            assert info['helper_retired'], 'a detached PAM helper survived the session stop'
            for descriptor in descriptors[1:]:
                retired = select.poll()
                retired.register(descriptor, select.POLLIN)
                assert retired.poll(1000), 'a PAM worker, supervisor, locker or Core survived the stop'
            if desk.remote:
                wait(lambda: not desk.remote.socket.thread.is_alive(), 'the authenticated RFB socket closed')
        finally:
            (run/'auth-shutdown-observation.json').write_text(json.dumps(info, indent=2)+'\n')
            if not helper_poll.poll(0):
                try:
                    signal.pidfd_send_signal(descriptors[0], signal.SIGKILL)
                except ProcessLookupError:
                    pass
    record('the actual supervisor stops the session and retires its detached PAM helper')
    if shutdown == 'paused-core':
        record('stop also retires PAM when the paused Core requires forced termination')


def fixture(base, mode, record, entry, orca_runtime, stall, attempt_recovery, auth_shutdown, session_options):
    launch_rejected(base, 'root-owned /etc/pam.d/luma-lock', session_options)
    record('launcher refuses a missing PAM policy before creating a display')
    observations = base/'pam-fixture'
    observations.mkdir(0o700)
    helper = observations/'gate'
    helper.write_text(PAM_HELPER)
    helper.chmod(0o700)
    module = Path('/usr/lib/x86_64-linux-gnu/security/pam_exec.so')
    deny = module.with_name('pam_deny.so')
    permit = module.with_name('pam_permit.so')
    assert all(path.is_file() for path in (module, deny, permit))
    path = shlex.join([str(helper), str(observations)])
    # pam_exec maps a failing child to a system error. Route that result to real
    # PAM denial modules so the test can distinguish denial from unavailability.
    POLICY.write_text(f'auth [success=1 default=ignore] {module} expose_authtok quiet quiet_log {path}\n'
                      f'auth requisite {deny}\nauth required {permit}\n'
                      f'account [success=1 default=ignore] {module} quiet quiet_log {path}\n'
                      f'account requisite {deny}\naccount required {permit}\n')
    POLICY.chmod(0o666)
    launch_rejected(base, 'root-owned /etc/pam.d/luma-lock', session_options)
    record('launcher refuses a policy writable by ordinary group or other users')
    POLICY.chmod(0o644)

    home, run = base/'home', base/'live'
    home.mkdir(0o700)
    remote_mode = mode == 'remote'
    options = ['--with-lock-screen']
    if mode == 'dual':
        options += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
    accessibility = (runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                     if entry != 'shortcut' else None)
    env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if accessibility else None
    with HELPERS['launch'](run, home, None, remote=remote_mode, extra_args=options, extra_env=env,
                           **session_options) as (process, session):
        assert session['display'] != ':1'
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_mode else None
            a11y = accessibility(session, run) if accessibility else None
            orca = OrcaSpeech(orca_runtime, session, run) if orca_runtime else None
            lock_a11y = None
            try:
                desktop = HELPERS['Desktop'](run, session, control, remote)
                lock_a11y = LockAccessibility(orca, session) if orca else None
                if auth_shutdown:
                    stop_during_auth(process, desktop, session_options.get('session_root', ROOT),
                                     auth_shutdown, observations, record, entry, a11y)
                else:
                    exercise(desktop, run, observations, mode, record, entry, a11y, lock_a11y, stall, attempt_recovery)
            finally:
                if lock_a11y:
                    (run/'orca-observations.json').write_text(json.dumps(lock_a11y.speech, indent=2)+'\n')
                if orca:
                    assert orca.close()
                if a11y:
                    a11y.close()
                if remote and auth_shutdown:
                    remote.socket.close()
                elif remote:
                    remote.close(control)
    if mode == 'native' and entry == 'pointer':
        disabled_run = base/'disabled'
        with HELPERS['launch'](disabled_run, home, None, **session_options) as (_, session):
            with ControlClient(session['runtime']) as control:
                assert not control.state()['state']['session_lock_available']
                desktop = HELPERS['Desktop'](disabled_run, session, control)
                assert open_controls(desktop)()
                panel = HELPERS['read'](disabled_run/'shell-state.json')['top_panel']
                assert panel['control_center']['lock_button'] is None
                capture(session['display'], session['xauthority'],
                        disabled_run/'00-control-center.png', session['host_window'])
                record('Control Center omits Lock Screen when the session has no locker')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('native', 'remote', 'dual'), default='native')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--entry', choices=('shortcut', 'pointer', 'keyboard', 'accessibility'), default='shortcut')
    parser.add_argument('--orca-runtime', type=Path)
    parser.add_argument('--stall', action='store_true')
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument('--attempt-recovery', action='store_true')
    cases.add_argument('--auth-shutdown', choices=('normal', 'paused-core'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--private-run', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    session_options = dict(launcher=[str(ROOT/'scripts/run-session.sh'), '--profile', args.profile])
    bundle = {}
    core, locker = ROOT/'target'/args.profile/'luma-compositor', LOCKER
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        session_options = dict(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
        core = product/'target'/bundle['profile']/'luma-compositor'
        locker = product/'.local/session-lock/luma-lock'
    if args.private_run:
        # The fixture only writes to the bind-mounted empty directory created by its parent.
        assert Path('/etc/pam.d').samefile(args.private_run/'private-pam')
        checks = []
        def record(name):
            checks.append(name)
            print(name, flush=True)
        fixture(args.private_run, args.mode, record, args.entry, args.orca_runtime, args.stall,
                args.attempt_recovery, args.auth_shutdown, session_options)
        (args.private_run/'checks.json').write_text(json.dumps(checks))
        return

    base = Path(tempfile.mkdtemp(prefix='built-in-lock-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    (base/'private-pam').mkdir(0o700)
    before = tuple(map(path_identity, REFERENCE))
    sources = [Path(__file__).resolve(), *sorted((ROOT/'session-lock').glob('*.[ch]')),
               ROOT/'scripts/build.sh', ROOT/'scripts/build-session-lock.sh', ROOT/'scripts/build_native_helpers.py',
               ROOT/'scripts/run-session.py',
               ROOT/'scripts/sessionctl.py',
               ROOT/'scripts/lock-accessibility.py', ROOT/'scripts/validation_orca.py',
               ROOT/'scripts/release_deb.py', ROOT/'dependencies/locker-build-packages.sha256',
               ROOT/'protocols/ext-session-lock-v1.xml', ROOT/'shell/ControlCenter.qml', ROOT/'shell/TopPanel.qml',
               ROOT/'shell/main.py',
               *(ROOT/'crates/luma-compositor/src'/name for name in ('control.rs', 'session_lock.rs',
                  'shell_actions.rs', 'shell_input/popup.rs'))]
    result = dict(mode=args.mode, profile=bundle.get('profile', args.profile), entry=args.entry,
                  orca=bool(args.orca_runtime), stall=args.stall,
                  attempt_recovery=args.attempt_recovery, auth_shutdown=args.auth_shutdown,
                  bundle_commit=bundle.get('commit'), passed=False, checks=[],
                  core_sha256=digest(core), locker_sha256=digest(locker),
                  source_sha256={str(src.relative_to(ROOT)): digest(src) for src in sources})
    try:
        subprocess.run(['unshare', '--user', '--map-root-user', '--mount', '--propagation', 'private', '--',
                        '/bin/sh', '-c', 'mount --bind "$1/private-pam" /etc/pam.d && shift && exec "$@"',
                        'isolated-pam', base, '/usr/bin/python3', __file__, '--private-run', base,
                        '--mode', args.mode, '--entry', args.entry, '--profile', args.profile,
                        *(['--stall'] if args.stall else []),
                        *(['--attempt-recovery'] if args.attempt_recovery else []),
                        *(['--auth-shutdown', args.auth_shutdown] if args.auth_shutdown else []),
                        *(['--installed-bundle', *args.installed_bundle] if args.installed_bundle else []),
                        *(['--orca-runtime', args.orca_runtime.resolve()] if args.orca_runtime else [])], check=True)
        if args.installed_bundle:
            assert releases.validate(name)[1] == bundle
        assert before == tuple(map(path_identity, REFERENCE))
        result['checks'] = json.loads((base/'checks.json').read_text()) + [
            'the host PAM policy and reference display paths retained their identities']
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
