#!/usr/bin/env python3
"""Check that the normal launcher scopes Orca and its audio to one session."""
import argparse
from array import array
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
from tempfile import TemporaryDirectory
import time

from control_client import ControlClient
from remote_audio import AudioRuntime
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def environment(pid):
    raw = Path(f'/proc/{pid}/environ').read_bytes()
    return dict(os.fsdecode(pair).split('=', 1) for pair in raw.split(b'\0') if b'=' in pair)


def amplitude(fd):
    samples = array('h')
    try:
        data = os.read(fd, 192_000)
    except BlockingIOError:
        return 0
    samples.frombytes(data)
    return max(map(abs, samples), default=0)


def quiet(fd):
    last_speech = time.monotonic()

    def settled():
        nonlocal last_speech
        if amplitude(fd) > 100:
            last_speech = time.monotonic()
        return time.monotonic() - last_speech >= 0.75

    wait(settled, 'private audio settles before the next focus gesture')


def resize_primary(desktop, width, height):
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desktop.session['host_window']),
                    str(width * 2), str(height)], env=desktop.env, check=True, timeout=5)
    wait(lambda: len(outputs := desktop.state()['outputs']) == 2
         and (outputs[0]['width'], outputs[0]['height']) == (width, height),
         'the private dual-output session presents the requested primary size')


@contextmanager
def native_audio(log_path):
    def spawn(argv, _, env):
        return subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT)

    with TemporaryDirectory(prefix='luma-orca-audio-') as directory, log_path.open('wb') as log:
        audio = AudioRuntime(directory)
        process = audio.start(spawn)
        try:
            wait(lambda: audio.socket.is_socket() and process.poll() is None, 'private test audio socket')
            yield audio
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def open_reader_control(desktop, *, compact=False):
    settings = desktop.open_app('System Settings', 'org.luma.Settings')
    report = desktop.run / 'display-settings.json'

    def ui():
        return SESSION['read'](report).get('ui', {})

    wait(lambda: ui().get('native_focused'), 'Settings receives keyboard focus')
    if compact:
        resize_primary(desktop, 320, 480)
        wait(lambda: ui().get('compact_width'), 'the original Settings window becomes compact')
        assert desktop.window('org.luma.Settings')['id'] == settings['id']
    desktop.send('key', 'ctrl+f')
    wait(lambda: ui().get('finder', {}).get('field', {}).get('focused'), 'Settings search receives keyboard focus')
    desktop.send('type', '--clearmodifiers', '--', 'orca')
    wait(lambda: ui()['finder']['names'] == ['Screen Reader'], 'search returns the Screen Reader control')
    desktop.send('key', 'Return')

    def control(status, checked):
        state = ui().get('accessibility', {})
        return (ui().get('section') == 'accessibility' and state.get('status') == status
                and state['checked'] is checked and state['toggle']['focused'])

    return settings, control


def set_from_settings(desktop, snapshot, speech_socket, result):
    assert snapshot()['screen_reader']['status'] == 'off' and not speech_socket.exists()
    compact = desktop.remote is not None
    settings, control = open_reader_control(desktop, compact=compact)
    if compact:
        result['compact_settings'] = True
    wait(lambda: control('off', False), 'Screen Reader is unchecked and focused')
    desktop.send('key', 'space')
    wait(lambda: control('running', True), 'Space turns on Screen Reader and retains focus')
    first = wait(lambda: (state if (state := snapshot()['screen_reader'])['status'] == 'running' else None),
                 'running state reaches the session manifest')
    assert speech_socket.is_socket()
    accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessible(desktop.session, desktop.run)
    try:
        wait(lambda: actor.request('retarget', pid=settings['pid']), 'AT-SPI finds System Settings')
        assert 'checked' in actor.node('Screen Reader', 'check box', focused=True)['states']
        if desktop.remote:
            actor.press('Screen Reader', 'check box')
        else:
            desktop.send('key', 'space')
        wait(lambda: control('off', False), 'turning off Screen Reader retains focus')
        assert 'checked' not in actor.node('Screen Reader', 'check box', focused=True)['states']
    finally:
        actor.close()
    result['atspi_checkbox'] = True
    assert not speech_socket.exists()
    for pid in (first['orca_pid'], first['speech_dispatcher_pid']):
        assert not Path(f'/proc/{pid}').exists()
    desktop.send('key', 'space')
    wait(lambda: control('running', True), 'the same control can turn the reader back on')
    wait(lambda: snapshot()['screen_reader']['status'] == 'running'
         and snapshot()['screen_reader']['orca_pid'] != first['orca_pid'], 'a fresh Orca process runs')
    result['settings_on_off_on'] = True


def exercise(base, product, launch, flags, runtime, *, remote, audio, via_settings, result):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700, parents=True)
    env = {'LC_ALL': 'C.UTF-8'}
    if remote:
        flags += ('--with-remote-audio',)
        if via_settings:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    else:
        flags += ('--audio-socket', str(audio.socket))
        env.update(audio.client_environment())
    with launch(run, home, base/'profile', remote=remote, demo=False, extra_args=flags,
                extra_env=env) as (process, session):
        snapshot = lambda: SESSION['read'](run/'session.json')
        speech_socket = Path(session['runtime'])/'speech.sock'
        if remote:
            audio = AudioRuntime(session['runtime'])
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            remote_input = RemoteInput(session, run, control) if remote else None
            if remote_input:
                stack.callback(remote_input.close, control)
            desktop = SESSION['Desktop'](run, session, control, remote_input)
            if via_settings:
                if remote_input:
                    resize_primary(desktop, 640, 800)
                set_from_settings(desktop, snapshot, speech_socket, result)
                if remote_input:
                    resize_primary(desktop, 640, 800)
            state = wait(lambda: (state if (state := snapshot()['screen_reader'])['status'] == 'running' else None),
                         'session screen reader running')
            assert state['runtime'] == str(runtime) and state['audio_output'] == 'pulse'
            reader, dispatcher = state['orca_pid'], state['speech_dispatcher_pid']
            children = Path(f'/proc/{dispatcher}/task/{dispatcher}/children')
            module_pids = wait(lambda: children.read_text().split(), 'speech output module started')
            assert speech_socket.is_socket()
            assert environment(reader)['DISPLAY'] == session['display']
            assert environment(reader)['DBUS_SESSION_BUS_ADDRESS'] == session['dbus_address']
            assert environment(reader)['SPEECHD_ADDRESS'] == f'unix_socket:{speech_socket}'
            assert environment(dispatcher)['PULSE_SERVER'] == audio.client_environment()['PULSE_SERVER']
            result['private_session'] = True
            files = desktop.open_app('Files', 'org.luma.Files')
            wait(lambda: desktop.window('org.luma.Files')['active'], 'Files accepts keyboard focus')
            fd = stack.enter_context(audio.capture())
            os.set_blocking(fd, False)
            quiet(fd)
            desktop.send('key', 'Tab')
            result['files_focus_peak'] = wait(lambda: (peak if (peak := amplitude(fd)) > 100 else None),
                                            'Files focus produces audio from the private sink', 12)
            if remote:
                replaced = SESSION['command'](run, 'restart-shell', session_root=product)
                assert replaced.returncode == 0, replaced.stderr
                wait(lambda: (current := snapshot())['shell_pid'] != session['shell_pid']
                     and current['shell_status'] == 'running', 'replacement Shell is ready', 20)
                assert snapshot()['screen_reader'] == state
                assert desktop.window('org.luma.Files')['id'] == files['id']
                quiet(fd)
                desktop.send('key', 'Shift_L+Tab')
                result['after_shell_restart_peak'] = wait(
                    lambda: (peak if (peak := amplitude(fd)) > 100 else None),
                    'Files returns audible focus after Shell replacement', 12)
                result['shell_restarts'] = snapshot()['shell_restarts']
                os.kill(dispatcher, signal.SIGTERM)
                wait(lambda: snapshot()['screen_reader']['status'] == 'failed', 'screen reader failure published')
                assert snapshot()['screen_reader']['failed_component'] == 'speech-dispatcher'
                assert desktop.window('org.luma.Files')['id'] == files['id']
                assert snapshot()['shell_status'] == 'running'
                wait(lambda: not Path(f'/proc/{reader}').exists(), 'reader exits after speech service stops')
                result['reader_failure_preserves_desktop'] = True
    assert process.returncode == 0
    for pid in (reader, dispatcher, *module_pids):
        assert not Path(f'/proc/{pid}').exists()
    assert not speech_socket.exists()
    assert snapshot()['screen_reader']['status'] == ('failed' if remote else 'stopped')
    result['retired'] = True


def exercise_core_recovery(base, launch, flags, *, remote, audio, result):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700, parents=True)
    initial_enabled = not remote
    flags += ('--recover-core',)
    env = {'LC_ALL': 'C.UTF-8'}
    if remote:
        flags += ('--with-remote-audio',)
    else:
        flags += ('--audio-socket', str(audio.socket))
        env.update(audio.client_environment())

    def snapshot():
        return SESSION['read'](run/'session.json')

    def status_name(enabled):
        return 'running' if enabled else 'off'

    def read_enabled(enabled):
        state = snapshot().get('screen_reader', {})
        return state if state.get('status') == status_name(enabled) else None

    def update_choice(desktop, before, enabled):
        _, control = open_reader_control(desktop)
        wait(lambda: control(status_name(before), before), 'Settings shows the current reader choice')
        desktop.send('key', 'space')
        wait(lambda: control(status_name(enabled), enabled), 'Settings shows the new reader choice')
        return wait(lambda: read_enabled(enabled), 'the supervisor publishes the new reader choice')

    @contextmanager
    def desktop_for(session):
        directory = Path(session['run_directory'])
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            peer = RemoteInput(session, directory, control) if remote else None
            if peer:
                stack.callback(peer.close, control)
            yield SESSION['Desktop'](directory, session, control, peer)

    def replace_core(process, current, generation):
        fd = os.pidfd_open(current['compositor_pid'])
        try:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)

        def ready():
            assert process.poll() is None, 'the supervisor exited without recovering'
            state = snapshot()
            return state if (state.get('shell_status') == 'running' and state['session_status'] == 'running'
                             and state['core_recovery']['generation'] == generation) else None

        replacement = wait(ready, f'Core generation {generation} ready', 45)
        failed = SESSION['read'](Path(current['run_directory']) / 'session.json')['session_failure']
        assert failed['component'] == 'compositor' and failed['exit_code'] == -signal.SIGKILL
        assert replacement['session_pid'] == current['session_pid']
        assert replacement['runtime'] != current['runtime'] and not Path(current['runtime']).exists()
        return replacement

    def verify_audio(desktop, session):
        source = AudioRuntime(session['runtime']) if remote else audio
        desktop.open_app('Files', 'org.luma.Files')
        wait(lambda: desktop.window('org.luma.Files')['active'], 'Files accepts focus after recovery')
        with source.capture() as fd:
            os.set_blocking(fd, False)
            quiet(fd)
            desktop.send('key', 'Tab')
            return wait(lambda: (peak if (peak := amplitude(fd)) > 100 else None),
                        'the recovered reader produces audio after a Files focus change', 12)

    with launch(run, home, base/'profile', remote=remote, demo=False, extra_args=flags,
                extra_env=env) as (process, current):
        result['initial_enabled'] = initial_enabled
        result['recoveries'] = []
        enabled = initial_enabled
        for generation in (2, 3):
            before = wait(lambda: read_enabled(enabled), 'the original generation reports its reader choice')
            with desktop_for(current) as desktop:
                reader = update_choice(desktop, enabled, not enabled)
            enabled = not enabled
            current = replace_core(process, current, generation)
            published = current['screen_reader']
            if not enabled:
                assert published['status'] == 'off', published
            fresh = wait(lambda: read_enabled(enabled), 'the replacement uses the last Settings choice')
            assert fresh['requested_enabled'] is enabled
            for field in ('orca_pid', 'speech_dispatcher_pid'):
                for prior in (before[field], reader[field]):
                    if prior is not None:
                        assert fresh[field] != prior and not Path(f'/proc/{prior}').exists()
            socket = Path(current['runtime']) / 'speech.sock'
            assert socket.is_socket() is enabled
            result['recoveries'].append(dict(generation=generation, enabled=enabled))
            if enabled:
                with desktop_for(current) as desktop:
                    result['files_focus_peak'] = verify_audio(desktop, current)
    assert process.returncode == 0 and not Path(current['runtime']).exists()
    for field in ('orca_pid', 'speech_dispatcher_pid'):
        if fresh[field] is not None:
            assert not Path(f'/proc/{fresh[field]}').exists()
    result['retired'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('report', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--settings', action='store_true', help='toggle the prepared reader in System Settings')
    mode.add_argument('--core-recovery', action='store_true', help='recover Core after changing the Settings switch')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    runtime, report = args.runtime.resolve(), args.report.resolve()
    report.mkdir(mode=0o700, parents=True)
    product, launch, profile = ROOT, SESSION['launch'], 'release'
    result = {'runtime': str(runtime), 'native': {}, 'authenticated_rfb': {}}
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        profile = bundle['profile']
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    try:
        flags = ('--profile', profile)
        home = report/'disabled-home'
        home.mkdir(mode=0o700)
        with launch(report/'disabled', home, None, extra_args=flags) as (_, session):
            assert session['screen_reader'] == {'status': 'disabled'}
            assert not (Path(session['runtime'])/'speech.sock').exists()
            result['off_by_default'] = True
        flags += ('--orca-runtime' if args.settings else '--with-orca-runtime', str(runtime))
        if args.core_recovery:
            with native_audio(report/'native-audio.log') as audio:
                exercise_core_recovery(report/'native', launch, flags, remote=False, audio=audio, result=result['native'])
            remote_flags = ('--profile', profile, '--orca-runtime', str(runtime))
            exercise_core_recovery(report/'remote', launch, remote_flags, remote=True, audio=None,
                                   result=result['authenticated_rfb'])
            result['passed'] = True
            return
        with native_audio(report/'native-audio.log') as audio:
            exercise(report/'native', product, launch, flags, runtime, remote=False, audio=audio, via_settings=args.settings,
                     result=result['native'])
        exercise(report/'remote', product, launch, flags, runtime, remote=True, audio=None, via_settings=args.settings,
                 result=result['authenticated_rfb'])
        result['passed'] = True
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
