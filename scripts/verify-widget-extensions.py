#!/usr/bin/env python3
"""Run authored widgets through real namespace, syscall and desktop boundaries."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput
from widget_sandbox import checked_tool


ROOT = Path(__file__).resolve().parents[1]
SHARED = runpy.run_path(str(ROOT/'scripts/verify-widget-host.py'))
HELPERS = SHARED['HELPERS']
BUILTIN = dict(id='native', type='clock', label='Local time', permissions=['read_clock'])
SANDBOX_CHECK = '''import ctypes
import errno
import os


def denied(call, *args):
    try:
        call(*args)
    except PermissionError as error:
        assert error.errno == errno.EPERM
    else:
        raise AssertionError('sandbox unexpectedly permitted a syscall')


def read_checks():
    denied(os.open, '/runner.py', os.O_RDONLY)
    denied(os.open, CANARY, os.O_RDONLY)
    denied(os.open, CANARY, os.O_WRONLY | os.O_TRUNC)
    denied(os.listdir, '/')


read_checks()
denied(os.fork)
denied(os.execve, '/usr/bin/true', ['true'], {})
libc = ctypes.CDLL(None, use_errno=True)
assert libc.socket(2, 1, 0) == -1 and ctypes.get_errno() == errno.EPERM
assert 'DISPLAY' not in os.environ and 'DBUS_SESSION_BUS_ADDRESS' not in os.environ


def render(inputs):
    assert list(inputs) == ['uptime']
    return 'Isolated • ' + str(inputs['uptime'])
'''
CLOCK = '''def render(inputs):
    assert list(inputs) == ['clock']
    return 'Clock ' + str(inputs['clock'])
'''
STALL = '''import time


def render(inputs):
    assert not inputs
    time.sleep(0.03)
    return 'Alive'
'''


def read(path):
    return HELPERS['read'](path)


def widget(identifier, label, *permissions):
    return dict(id=identifier, type='extension', label=label,
                program=identifier+'.py', permissions=list(permissions))


def write_manifest(path, widgets):
    path.write_text(json.dumps(dict(version=1, widgets=widgets)), encoding='utf-8')


def reject(base, flags, response):
    run = base/'rejected'
    process = subprocess.run([ROOT/'scripts/run-session.sh', '--output-dir', run, *flags],
                             text=True, capture_output=True, timeout=6)
    assert process.returncode == 2 and response in process.stderr, process.stderr
    assert not run.exists()


def widget_state(desk):
    return SHARED['widget_state'](desk)


def extension(desk, identifier, *, status='running', previous=None):
    def ready():
        value = widget_state(desk)['extensions'][identifier]
        return value if value['status'] == status and (previous is None or value['pid'] != previous) else None
    return wait(ready, identifier+' reaches '+status, 11)


def task_tree(root):
    descendants = [root]
    for pid in descendants:
        children = Path(f'/proc/{pid}/task/{pid}/children')
        try:
            descendants.extend(map(int, children.read_text().split()))
        except FileNotFoundError:
            continue
    return descendants


def active_process(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1][0] != 'Z'
    except FileNotFoundError:
        return False


def runner_of(provider):
    def from_tree():
        for pid in task_tree(provider):
            try:
                name = Path(f'/proc/{pid}/comm').read_text().strip()
            except FileNotFoundError:
                continue
            if name.startswith('python'):
                return pid
        return None
    return wait(from_tree, 'widget interpreter is alive in the sandbox')


def inspect_runner(pid):
    status = {key: value.strip() for key, value in
              (line.split(':', 1) for line in Path(f'/proc/{pid}/status').read_text().splitlines())}
    assert status['NoNewPrivs'] == '1' and status['Seccomp'] == '2'
    assert len(status['NSpid'].split()) > len(next(
        line.split()[1:] for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('NSpid:')))
    return {name: status[name] for name in ('NoNewPrivs', 'Seccomp', 'NSpid')}


def native(desk, canary, record):
    live = extension(desk, 'probe')
    clock = extension(desk, 'clock')
    slow = extension(desk, 'stall')
    builtin = wait(lambda: state if (state := widget_state(desk))['status'] == 'running' else None,
                   'built-in provider is also healthy')
    assert len({live['pid'], clock['pid'], slow['pid'], builtin['pid']}) == 4
    runner = runner_of(live['pid'])
    seccomp = inspect_runner(runner)
    values = SHARED['snapshot'](desk)['rows']
    assert [row['id'] for row in values] == ['probe', 'native', 'clock', 'stall']
    assert values[0]['value'].startswith('Isolated • ') and values[2]['value'].startswith('Clock ')
    assert canary.read_text() == 'original host canary'
    record('distinct providers receive only their declared data and reject file, process and network syscalls',
           kernel=seccomp)

    shot = SHARED['painted']
    show = SHARED['desktop']
    note = wait(lambda: desk.window('org.luma.Probe'), 'original Notes mapped')
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    assert SHARED['active_note'](desk)['id'] == note['id']
    show(desk, True)
    shot(desk, 'with-extensions')
    shot(desk, 'four-cards', 130)
    show(desk, False)
    assert SHARED['active_note'](desk)['id'] == note['id']
    record('the desktop paints text and built-in cards together in the declared order')

    stalled_runner = runner_of(slow['pid'])
    os.kill(stalled_runner, signal.SIGSTOP)
    new = extension(desk, 'stall', previous=slow['pid'])
    assert new['last_failure'] == 'no_snapshot' and new['restarts'] == 1
    wait(lambda: not active_process(stalled_runner), 'timed-out sandbox interpreter exits')
    last_runner = runner_of(new['pid'])
    os.kill(new['pid'], signal.SIGKILL)
    last = extension(desk, 'stall', previous=new['pid'])
    assert last['restarts'] == 2
    wait(lambda: not active_process(last_runner), 'crashed sandbox interpreter exits')
    os.kill(last['pid'], signal.SIGKILL)
    extension(desk, 'stall', status='restart_limited')
    wait(lambda: len(SHARED['snapshot'](desk).get('rows', [])) == 3, 'only failed extension is withdrawn')
    assert widget_state(desk)['pid'] == builtin['pid']
    assert extension(desk, 'probe')['pid'] == live['pid'] and extension(desk, 'clock')['pid'] == clock['pid']
    assert SHARED['active_note'](desk)['id'] == note['id']
    desk.send('key', 'x')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'x', 'Notes still accepts input')
    show(desk, True)
    shot(desk, 'other-extension-remains', 130, columns=(130,))
    shot(desk, 'failed-extension-withdrawn', 130, columns=(258,), color=SHARED['BACKDROP'])
    record('timeout and repeated crashes retire only the offending extension and leave Notes interactive')

    assert HELPERS['command'](desk.run, 'restart-shell').returncode == 0
    wait(lambda: (state := SHARED['state'](desk))['shell_pid'] != desk.session['shell_pid']
         and state['shell_status'] == 'running', 'new Shell is ready')
    assert extension(desk, 'probe')['pid'] == live['pid']
    shot(desk, 'after-shell-replacement')
    record('a replacement Shell redraws the surviving extension')
    return tuple(task_tree(live['pid']) + task_tree(clock['pid']))


def remote(desk, record):
    extension(desk, 'probe')
    note = wait(lambda: desk.window('org.luma.Probe'), 'remote Notes mapped')
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    assert SHARED['active_note'](desk)['id'] == note['id']
    SHARED['desktop'](desk, True)
    SHARED['painted'](desk, 'extension-through-rfb')
    SHARED['desktop'](desk, False)
    assert SHARED['active_note'](desk)['id'] == note['id']
    desk.send('key', 'r')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'r', 'Notes accepts RFB input')
    record('authenticated RFB can show the extension desktop and return to its original app')


def main():
    verification = ROOT/'.local/verification'
    verification.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='widget-extensions-', dir=verification))
    home = base/'home'
    home.mkdir(mode=0o700)
    canary = home/'canary.txt'
    canary.write_text('original host canary')
    (base/'probe.py').write_text('CANARY = '+repr(str(canary))+'\n'+SANDBOX_CHECK)
    (base/'clock.py').write_text(CLOCK)
    (base/'stall.py').write_text(STALL)
    manifest = base/'widgets.json'
    probe = widget('probe', 'Sandbox checks', 'read_uptime')
    write_manifest(manifest, [probe, BUILTIN, widget('clock', 'Granted time', 'read_clock'), widget('stall', 'Slow')])
    flags = ['--widget-manifest', manifest, '--allow-widget-extensions']
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in reference]
    sources = [Path(__file__), *(ROOT/'scripts'/name for name in (
        'run-session.py', 'widget_host.py', 'widget_sandbox.py', 'widget_extension_runner.py',
        'portal_sandbox.py', 'verify-widget-host.py')), ROOT/'shell/desktop_widgets.py']
    result = dict(passed=False, checks=[], bubblewrap_sha256=hashlib.sha256(checked_tool().read_bytes()).hexdigest(),
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        reject(base, flags[:2], 'Executable widgets require --allow-widget-extensions')
        reject(base, flags[2:], '--allow-widget-extensions requires --widget-manifest')
        invalid = base/'invalid.json'
        bad = ['--widget-manifest', invalid, '--allow-widget-extensions']
        write_manifest(invalid, [dict(probe, permissions=['network'])])
        reject(base, bad, 'Extension permissions')
        write_manifest(invalid, [dict(probe, program='../file.py')])
        reject(base, bad, 'Python filename')
        (base/'link.py').symlink_to(base/'probe.py')
        write_manifest(invalid, [dict(probe, program='link.py')])
        reject(base, bad, 'Too many levels of symbolic links')
        record('explicit opt-in, path and capability checks reject unauthorized manifests before startup', cases=5)
        run = base/'native'
        with HELPERS['launch'](run, home, base/'native-profile', extra_args=flags) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                children = native(HELPERS['Desktop'](run, session, control), canary, record)
        wait(lambda: all(not active_process(pid) for pid in children), 'all sandbox descendants are retired')
        assert all(value['status'] == 'stopped' for value in read(run/'session.json')['widgets']['extensions'].values())
        record('normal session teardown retires every sandbox and its interpreter')

        write_manifest(manifest, [probe, BUILTIN])
        run = base/'remote'
        with HELPERS['launch'](run, home, base/'remote-profile', remote=True, extra_args=flags) as (_, session):
            assert result['compositor_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control)
                try:
                    remote(HELPERS['Desktop'](run, session, control, client), record)
                finally:
                    client.close(control)
        assert [path_identity(path) for path in reference] == identity
        assert canary.read_text() == 'original host canary'
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
