#!/usr/bin/env python3
"""Exercise Settings and locker recovery on isolated cores without optional diagnostics."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile
import traceback

from control_client import ControlClient
from control_frames import FRAME_BYTES
from validation import wait
from validation_launch import launch_fifo_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
Subscriber = runpy.run_path(str(ROOT/'scripts/verify-switcher-budget.py'))['Subscriber']


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def check_legacy_subscription(desktop, legacy, result):
    # Keep the original non-streaming subscription through growth and shrink.
    # Both paths use the Settings launcher's geometry and hover checks. Core
    # intentionally omits pointer, Shell registration and presentation probes.
    core, run = desktop.control, desktop.run
    fixture = launch_fifo_fixture(
        core, desktop.session, run, desktop.send, desktop_id='org.luma.SwitcherBudget.desktop',
        name='Budget Probe', open_launcher=desktop.open_launcher,
        argv=[ROOT/'.local/venv/bin/python', ROOT/'tests/clients/switcher_budget.py'],
        app_ids=['org.luma.SwitcherBudget'], environment={
            'LUMA_SWITCHER_BUDGET_LOG': run/'fixture.json', 'LUMA_SWITCHER_BUDGET_WINDOWS': 22})
    with closing(fixture):
        def windows(snapshot):
            return [w for w in snapshot['state']['windows'] if w['pid'] == fixture.pid and w['mapped'] and w['buffer']]

        large = wait(lambda: snapshot if len(windows(snapshot := core.state())) == 22 else None,
                     '22 mapped long-title windows')
        size = len(json.dumps(large, ensure_ascii=False, separators=(',', ':')).encode()) + 1
        assert size > FRAME_BYTES
        legacy.send(dict(command='snapshot', id=4, epoch=legacy.epoch))
        rejected = legacy.reply(4)
        assert rejected['status'] == 'rejected' and rejected['reason'] == 'snapshot_too_large'
        assert all(item['bytes'] <= FRAME_BYTES for item in legacy.messages)
        marked = len(legacy.messages)
        fixture.terminate()
        final = wait(lambda: snapshot if not windows(snapshot := core.state()) else None,
                     'fixture windows unmapped')

        def recovered():
            legacy.collect()
            assert not legacy.eof
            for item in legacy.messages[marked:]:
                event = item['value']
                if event['event'] == 'snapshot' and event['revision'] >= final['revision']:
                    assert event['epoch'] == legacy.epoch and not windows(event) and item['bytes'] <= FRAME_BYTES
                    return item['bytes']

        restored = wait(recovered, 'legacy subscription resumes without another request')
        result['continuous_legacy_subscription'] = dict(large_bytes=size, recovered_bytes=restored,
                                                        rejection=rejected['reason'])


def check_lock(desktop, commands, result):
    def status():
        return desktop.control.request('runtime_status')

    def mark(name):
        path = commands/name
        return path.read_text().strip() if path.is_file() else ''

    def retry():
        return SESSION['command'](desktop.run, 'restart-locker')

    desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: mark('locked') and status()['session_lock'] == 'locked', 'the test locker takes the seat')
    refused = retry()
    assert refused.returncode != 0 and 'not waiting for a retry' in refused.stderr
    result['healthy_retry_refused'] = True

    # The fixture voluntarily drops its private Wayland connection. Only the
    # supervisor can replace it. Avoid signalling any process by a bare PID.
    failed = set()
    for attempt in range(4):
        current = mark('locked')
        assert current and current not in failed
        failed.add(current)
        (commands/'disconnect').touch()
        if attempt < 3:
            wait(lambda: mark('locked') and mark('locked') not in failed
                 and status()['session_lock'] == 'locked', 'the next automatic locker')
    wait(lambda: status()['locker_retry_available'], 'automatic recovery budget exhausted')
    assert status()['session_lock'] == 'locker_unavailable'
    assert desktop.control.request('metrics')['locker_retry_available'] is True
    result['automatic_replacements'] = len(failed) - 1

    assert retry().returncode == 0
    wait(lambda: mark('locked') and mark('locked') not in failed
         and status()['session_lock'] == 'locked', 'the owner starts a fresh locker')
    assert status()['locker_retry_available'] is False
    result['manual_retry_locked'] = True
    (commands/'draw').touch()
    wait(lambda: mark('keyboard') == mark('locked'), 'keyboard focus on the replacement')
    assert mark('enter-keys') == '0'
    desktop.send('key', 'Return')
    wait(lambda: mark('rejected') == mark('locked'), 'replacement requires authentication')
    assert status()['session_lock'] == 'locked'
    desktop.send('key', 'a', 'Return')
    wait(lambda: status()['session_lock'] == 'unlocked', 'test authentication completes')
    result['fresh_authentication'] = True


def exercise(base, binary, profile, remote, result):
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(mode=0o700, parents=True)
    commands.mkdir(mode=0o700)
    wrapper = base/'test-locker'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([str(binary), str(commands)]) + '\n')
    wrapper.chmod(0o700)
    flags = ['--profile', profile, '--session-locker', str(wrapper)]
    if remote:
        flags.append('--headless')
    with SESSION['launch'](run, home, None, remote=remote, demo=False, extra_args=flags,
                           extra_env={'LUMA_CONTROL_DIAGNOSTICS': '0'}) as (_, session):
        assert session['host_backend'] == ('headless' if remote else 'x11')
        assert session['display'] != ':1' and session['locker_retry_supported']
        assert digest(Path('/proc', str(session['compositor_pid']), 'exe')) == result['compositor_sha256']
        with ControlClient(session['runtime']) as core, closing(Subscriber(session['runtime'])) as legacy:
            status = core.request('runtime_status')
            assert status['status'] == 'accepted' and status['remote_input']['enabled'] is remote
            assert status['locker_retry_available'] is False
            trace = core.request('trace_frames', enabled=True)
            assert trace['status'] == 'rejected' and trace['reason'] == 'diagnostics_disabled'
            legacy.send(dict(command='metrics', id=3, epoch=legacy.epoch))
            metrics = legacy.reply(3)
            assert metrics['status'] == 'accepted' and metrics['diagnostics_enabled'] is False
            assert metrics['remote_input']['enabled'] is remote and metrics['locker_retry_available'] is False
            assert not {'shell_input', 'frame_trace', 'keyboard_modifiers', 'presented_windows',
                        'native_host_keys', 'pointer_window', 'remote_pointer_position', 'shell_registration'} & metrics.keys()
            assert any(item['value']['event'] == 'snapshot' for item in legacy.messages)
            result['legacy_snapshot_and_status'] = result['optional_diagnostics_off'] = True
            gateway = RemoteInput(session, run, core) if remote else None
            try:
                desktop = SESSION['Desktop'](run, session, core, gateway)
                if gateway:
                    desktop.send('mousemove', 24, 28)
                    assert 'remote_pointer_position' not in core.request('metrics')
                original = desktop.open_app('System Settings', 'org.luma.Settings')

                def ready():
                    view = SESSION['read'](run/'display-settings.json')
                    model = view.get('model', {})
                    if model.get('ready') and view.get('ui', {}).get('apply'):
                        return model

                model = wait(ready, 'real display controls ready')
                assert model['remote'] is remote and model['can_edit'] is not remote
                assert model['output']['name'] == desktop.state()['outputs'][0]['name']
                result['settings'] = {key: model[key] for key in ('ready', 'remote', 'can_edit')}
                check_lock(desktop, commands, result)
                restored = wait(lambda: desktop.window('org.luma.Settings'), 'same Settings window after retry')
                assert restored['id'] == original['id'] and restored['pid'] == original['pid']
                result['settings_survived'] = True
                check_legacy_subscription(desktop, legacy, result)
            finally:
                if gateway:
                    gateway.close(core)
    result['cleanup'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='t8-status-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    sources = ['scripts/verify-control-status.py', 'scripts/verify-session-profile.py', 'scripts/verify-session-lock.py',
               'scripts/verify-switcher-budget.py', 'scripts/control_status.py', 'scripts/sessionctl.py',
               'scripts/run-session.py', 'settings/main.py', 'tests/clients/session-lock.c',
               'scripts/validation_launch.py', 'tests/clients/switcher_budget.py', 'Cargo.lock']
    build = digest(ROOT/'target'/args.profile/'luma-compositor')
    result = dict(passed=False, profile=args.profile, source_sha256={path: digest(ROOT/path) for path in sources},
                  gpu_validation=False, cases={})
    try:
        # Keep the test home, session files and gateway credentials private and transient.
        with tempfile.TemporaryDirectory(dir=base) as temporary:
            work = Path(temporary)
            binary, protocol = LOCK['build_fixture'](work)
            result['protocol_sha256'] = digest(protocol)
            for mode in ('native', 'headless_rfb'):
                entry = result['cases'][mode] = dict(compositor_sha256=build)
                exercise(work/mode, binary, args.profile, mode == 'headless_rfb', entry)
                print(mode, 'passed', flush=True)
        result['passed'] = True
    except Exception as error:
        # Never put URLs, credentials, environment variables or raw replies in the report.
        result['error_type'] = type(error).__name__
        result['location'] = [f'{Path(frame.filename).name}:{frame.lineno}' for frame in traceback.extract_tb(error.__traceback__)]
        print(result['error_type'], result['location'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
