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


def exercise(base, product, launch, flags, runtime, *, remote, audio, result):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700, parents=True)
    env = {'LC_ALL': 'C.UTF-8'}
    if remote:
        flags += ('--with-remote-audio',)
    else:
        flags += ('--audio-socket', str(audio.socket))
        env.update(audio.client_environment())
    with launch(run, home, base/'profile', remote=remote, demo=False, extra_args=flags,
                extra_env=env) as (process, session):
        snapshot = lambda: SESSION['read'](run/'session.json')
        state = session['screen_reader']
        assert state['status'] == 'running' and state['runtime'] == str(runtime)
        assert state['audio_output'] == 'pulse'
        reader, dispatcher = state['orca_pid'], state['speech_dispatcher_pid']
        children = Path(f'/proc/{dispatcher}/task/{dispatcher}/children')
        module_pids = wait(lambda: children.read_text().split(), 'speech output module started')
        speech_socket = Path(session['runtime'])/'speech.sock'
        assert speech_socket.is_socket()
        assert environment(reader)['DISPLAY'] == session['display']
        assert environment(reader)['DBUS_SESSION_BUS_ADDRESS'] == session['dbus_address']
        assert environment(reader)['SPEECHD_ADDRESS'] == f'unix_socket:{speech_socket}'
        result['private_session'] = True
        if remote:
            audio = AudioRuntime(session['runtime'])
        assert environment(dispatcher)['PULSE_SERVER'] == audio.client_environment()['PULSE_SERVER']
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            remote_input = RemoteInput(session, run, control) if remote else None
            if remote_input:
                stack.callback(remote_input.close, control)
            desktop = SESSION['Desktop'](run, session, control, remote_input)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('report', type=Path)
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
        flags += ('--with-orca-runtime', str(runtime))
        with native_audio(report/'native-audio.log') as audio:
            exercise(report/'native', product, launch, flags, runtime, remote=False, audio=audio,
                     result=result['native'])
        exercise(report/'remote', product, launch, flags, runtime, remote=True, audio=None,
                 result=result['authenticated_rfb'])
        result['passed'] = True
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
