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
from orca_compat import digest, find_recipe, mismatched_source
from orca_runtime import ORCA_RUNTIME
from profile_record import write_private_json
from releasectl import Releases
from remote_audio import AudioRuntime
from session_profile import SessionProfile
from validation import wait
from validation_orca import capture_speech, private_audio as native_audio
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def environment(pid):
    raw = Path(f'/proc/{pid}/environ').read_bytes()
    return dict(os.fsdecode(pair).split('=', 1) for pair in raw.split(b'\0') if b'=' in pair)


def verify_compatibility(session, state, recipe):
    runtime = Path(session['runtime'])/'orca-compat'
    assert state['runtime'] == str(runtime), state
    patched = {str(path): digest(runtime/path) for path in recipe.patched}
    assert patched == {str(path): sha for path, sha in recipe.patched.items()}
    if state['orca_pid'] is not None:
        reader_env = environment(state['orca_pid'])
        assert reader_env['PYTHONPATH'] == str(runtime/'usr/lib/python3/dist-packages')
        assert reader_env['DBUS_SESSION_BUS_ADDRESS'] == session['dbus_address']
        assert reader_env['SPEECHD_ADDRESS'] == f'unix_socket:{runtime.parent / "speech.sock"}'
    return dict(runtime=str(runtime), version=recipe.version, patched=patched)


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


class FilesSpeechProbe:
    def __init__(self, base, pcm):
        self.trace = base/'files-speech.jsonl'
        self.pcm = pcm
        prefs = base/'profile/config/luma/orca'
        prefs.mkdir(mode=0o700, parents=True, exist_ok=True)
        helper = (ROOT/'tests/clients/orca_files_speech.py').read_text()
        (prefs/'orca-customizations.py').write_text(
            f'{helper}\nfrom pathlib import Path\n'
            f'observe_files_speech(Path({str(self.trace)!r}), Path({str(pcm)!r}))\n')

    def checkpoint(self):
        return self.trace.stat().st_size if self.trace.exists() else 0

    def started(self, checkpoint, title, sample, deadline):
        utterances = {}
        if self.trace.exists():
            with self.trace.open() as trace:
                trace.seek(checkpoint)
                for line in trace:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # The notification may still be appended.
                    identifier = tuple(item['utterance'])
                    if 'text' in item:
                        utterances[identifier] = {'text': item['text']}
                    elif identifier in utterances:
                        utterance = utterances[identifier]
                        utterance[item['event']] = item['offset']
                        if item['event'] == 'begin':
                            utterance['began_at'] = item['at']

        sample['files_speech'] = list(utterances.values())
        descriptions = {title, f'{title} frame', 'Files in this folder'}
        return [utterance for utterance in utterances.values()
                if utterance['text'].strip().removesuffix('.') in descriptions
                and utterance.get('began_at', float('inf')) <= deadline and 'cancel' not in utterance]

    def hear(self, checkpoint, title, sample, deadline):
        for utterance in self.started(checkpoint, title, sample, deadline):
            if 'end' not in utterance:
                continue
            # Ignore 120 ms of monitor latency and any trailing audio from a
            # previous utterance. The sample ends at this synthesis notification.
            start = utterance['begin'] + 48_000 * 4 * 120 // 1000
            end = utterance['end']
            if end <= start:
                continue
            with self.pcm.open('rb') as pcm:
                pcm.seek(start)
                waveform = array('h', pcm.read(end-start))
            peak = max(map(abs, waveform), default=0)
            if peak > 100:
                sample['files_utterance'] = dict(utterance, peak=peak, pcm_bytes=end-start)
                return peak


def resize_primary(desktop, width, height):
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desktop.session['host_window']),
                    str(width * 2), str(height)], env=desktop.env, check=True, timeout=5)
    wait(lambda: len(outputs := desktop.state()['outputs']) == 2
         and (outputs[0]['width'], outputs[0]['height']) == (width, height),
         'the private dual-output session presents the requested primary size')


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


def exercise(base, product, launch, flags, runtime, *, remote, audio, via_settings, require_clean_stop,
             compatibility, result):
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
            expected_runtime = Path(session['runtime'])/'orca-compat' if compatibility else runtime
            assert state['runtime'] == str(expected_runtime) and state['audio_output'] == 'pulse'
            reader, dispatcher = state['orca_pid'], state['speech_dispatcher_pid']
            children = Path(f'/proc/{dispatcher}/task/{dispatcher}/children')
            module_pids = wait(lambda: children.read_text().split(), 'speech output module started')
            assert speech_socket.is_socket()
            reader_env = environment(reader)
            assert reader_env['DISPLAY'] == session['display']
            assert reader_env['DBUS_SESSION_BUS_ADDRESS'] == session['dbus_address']
            assert reader_env['SPEECHD_ADDRESS'] == f'unix_socket:{speech_socket}'
            assert reader_env['PYTHONPATH'] == str(expected_runtime/'usr/lib/python3/dist-packages')
            if compatibility:
                result['session_compatibility'] = verify_compatibility(session, state, compatibility)
            schemas = expected_runtime/'usr/share/glib-2.0/schemas'
            if (schemas/'org.gnome.Orca.gschema.xml').is_file():
                prefs = base/'profile/config/luma/orca'
                assert reader_env['GSETTINGS_SCHEMA_DIR'] == str(schemas)
                assert reader_env['GSETTINGS_BACKEND'] == 'keyfile'
                assert reader_env['XDG_CONFIG_HOME'] == str(prefs/'config')
                assert reader_env['XDG_DATA_HOME'] == str(prefs/'data')
                result['gsettings'] = {'schema_sha256': digest(schemas/'gschemas.compiled'),
                                       'private_config': str(prefs/'config')}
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
            service_fault = remote and not require_clean_stop
            if service_fault:
                os.kill(dispatcher, signal.SIGTERM)
                wait(lambda: snapshot()['screen_reader']['status'] == 'failed', 'screen reader failure published')
                assert snapshot()['screen_reader']['failed_component'] == 'speech-dispatcher'
                assert desktop.window('org.luma.Files')['id'] == files['id']
                assert snapshot()['shell_status'] == 'running'
                wait(lambda: not Path(f'/proc/{reader}').exists(), 'reader exits after speech service stops')
                result['reader_failure_preserves_desktop'] = True
            if require_clean_stop:
                quiet(fd)
                assert snapshot()['screen_reader'] == state and speech_socket.is_socket()
    assert process.returncode == 0
    for pid in (reader, dispatcher, *module_pids):
        assert not Path(f'/proc/{pid}').exists()
    assert not speech_socket.exists()
    if compatibility:
        assert not expected_runtime.exists() and mismatched_source(runtime, compatibility) is None
        result['session_compatibility']['cleaned'] = True
    state = snapshot()['screen_reader']
    assert state['status'] == ('failed' if service_fault else 'stopped')
    if 'last_shutdown' in state:
        result['last_shutdown'] = state['last_shutdown']
    result['retired'] = True


def exercise_core_recovery(base, launch, flags, runtime, *, remote, audio, compatibility, result):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700, parents=True)
    profile = base/'profile'
    SessionProfile(profile).close()
    config = profile/'config/luma'
    config.mkdir(mode=0o700)
    files_entry = 'org.luma.Files.desktop'
    write_private_json(config/'dock-pins.json', dict(version=1, entries=[files_entry]))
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

        def files_button():
            state = SESSION['read'](desktop.run/'shell-state.json')
            row = next((app for app in state.get('dock_applications', []) if app['desktop_id'] == files_entry), None)
            if not row:
                return None
            controls = state.get('switcher_ui', {}).get('dock_controls', [])
            button = next((item['geometry'] for item in controls
                           if item['key'] == f'application:{row["id"]}' and item['in_view']), None)
            dock = next((window for window in desktop.state()['windows'] if window.get('shell_panel') == 'dock'
                         and window['visible'] and window['buffer']), None)
            return (dock, button) if dock and button else None

        desktop.click(*wait(files_button, 'the pinned Files Dock button is ready'))
        wait(lambda: (window := desktop.window('org.luma.Files')) and window['active'],
             'Files accepts focus after recovery')
        with source.capture() as fd:
            os.set_blocking(fd, False)
            quiet(fd)
            desktop.send('key', 'Tab')
            return wait(lambda: (peak if (peak := amplitude(fd)) > 100 else None),
                        'the recovered reader produces audio after a Files focus change', 12)

    with launch(run, home, profile, remote=remote, demo=False, extra_args=flags,
                extra_env=env) as (process, current):
        result['initial_enabled'] = initial_enabled
        result['recoveries'] = []
        enabled = initial_enabled
        if compatibility:
            initial = wait(lambda: read_enabled(enabled), 'the original generation reports its reader choice')
            result['initial_compatibility'] = verify_compatibility(current, initial, compatibility)
        for generation in (2, 3):
            before = wait(lambda: read_enabled(enabled), 'the original generation reports its reader choice')
            with desktop_for(current) as desktop:
                reader = update_choice(desktop, enabled, not enabled)
            if compatibility:
                previous = Path(verify_compatibility(current, reader, compatibility)['runtime'])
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
            recovery = dict(generation=generation, enabled=enabled)
            result['recoveries'].append(recovery)
            if compatibility:
                assert not previous.exists()
                recovery['compatibility'] = verify_compatibility(current, fresh, compatibility)
                recovery['previous_runtime_removed'] = True
            if enabled:
                with desktop_for(current) as desktop:
                    result['files_focus_peak'] = verify_audio(desktop, current)
    assert process.returncode == 0 and not Path(current['runtime']).exists()
    for field in ('orca_pid', 'speech_dispatcher_pid'):
        if fresh[field] is not None:
            assert not Path(f'/proc/{fresh[field]}').exists()
    if compatibility:
        assert not Path(recovery['compatibility']['runtime']).exists()
        assert mismatched_source(runtime, compatibility) is None
        result['compatibility_retired'] = True
    result['retired'] = True


def exercise_shutdown_order(base, product, launch, flags, *, remote, audio, result):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700, parents=True)
    env = {'LC_ALL': 'C.UTF-8'}
    if remote:
        flags += ('--with-remote-audio',)
    else:
        flags += ('--audio-socket', str(audio.socket))
        env.update(audio.client_environment())

    def snapshot():
        return SESSION['read'](run/'session.json')

    def reader_state(status):
        state = snapshot().get('screen_reader', {})
        return state if state.get('status') == status else None

    def choose(desktop, focus, enabled):
        desktop.send('key', 'space')
        status = 'running' if enabled else 'off'
        wait(lambda: focus(status, enabled), f'Settings shows the reader is {status}')
        return wait(lambda: reader_state(status), f'the session reports {status}')

    def still_serving(dispatcher, speech_socket):
        # Allow an ordinary signal-driven service exit time to be observed.
        time.sleep(.3)
        try:
            state = Path(f'/proc/{dispatcher}/stat').read_text().rsplit(') ', 1)[1].split()[0]
        except FileNotFoundError:
            state = 'gone'
        assert state not in ('gone', 'Z', 'X') and speech_socket.is_socket(), (
            'Speech Dispatcher stopped while the reader was still suspended'
        )

    def paused(pid):
        return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].startswith('T ')

    def termination_pending(pid):
        mask = 1 << (signal.SIGTERM - 1)
        status = Path(f'/proc/{pid}/status').read_text()
        return any(int(line.split()[1], 16) & mask for line in status.splitlines()
                   if line.startswith(('SigPnd:', 'ShdPnd:')))

    with launch(run, home, base/'profile', remote=remote, demo=False, extra_args=flags, extra_env=env) as (process, session):
        speech_socket = Path(session['runtime'])/'speech.sock'
        if remote:
            audio = AudioRuntime(session['runtime'])
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            remote_input = RemoteInput(session, run, control) if remote else None
            if remote_input:
                stack.callback(remote_input.close, control)
            desktop = SESSION['Desktop'](run, session, control, remote_input)
            settings, focus = open_reader_control(desktop)
            wait(lambda: focus('off', False), 'the original screen reader checkbox starts off')
            fd = stack.enter_context(audio.capture())
            os.set_blocking(fd, False)
            first = choose(desktop, focus, True)
            wait(lambda: amplitude(fd) > 100, 'the first Orca process is producing audio', 12)
            reader, dispatcher = first['orca_pid'], first['speech_dispatcher_pid']
            descriptor = os.pidfd_open(reader)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: paused(reader), 'Orca is suspended before Settings turns it off')
                desktop.send('key', 'space')
                wait(lambda: reader_state('stopping'), 'the desktop publishes an in-progress reader stop')
                wait(lambda: termination_pending(reader), 'the suspended Orca has received SIGTERM')
                still_serving(dispatcher, speech_socket)
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                os.close(descriptor)
            wait(lambda: focus('off', False), 'the reader exits and the original checkbox stays focused')
            shutdown = wait(lambda: reader_state('off'), 'the first reader pair is reaped')['last_shutdown']
            assert shutdown == dict(orca_exit_code=0, speech_dispatcher_exit_code=0, forced=[]), shutdown
            assert not speech_socket.exists()
            assert not Path(f'/proc/{reader}').exists() and not Path(f'/proc/{dispatcher}').exists()
            result['ordered_settings_stop'] = shutdown
            quiet(fd)
            second = choose(desktop, focus, True)
            wait(lambda: amplitude(fd) > 100, 'the replacement Orca process is producing audio', 12)
            reader, dispatcher = second['orca_pid'], second['speech_dispatcher_pid']
            descriptor = os.pidfd_open(reader)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: paused(reader), 'the replacement Orca is suspended before closing')
                if remote_input:
                    desktop.send('key', 'space')
                    wait(lambda: reader_state('stopping'), 'the suspended reader enters shutdown')
                    wait(lambda: termination_pending(reader), 'the suspended reader has received SIGTERM')
                    still_serving(dispatcher, speech_socket)
                    wait(lambda: focus('off', False), 'Settings finishes stopping a hung Orca', 8)
                    shutdown = wait(lambda: reader_state('off'), 'the forced shutdown is recorded')['last_shutdown']
                    assert shutdown == dict(orca_exit_code=-signal.SIGKILL, speech_dispatcher_exit_code=0,
                                            forced=['orca']), shutdown
                    assert desktop.window('org.luma.Settings')['id'] == settings['id']
                    result['forced_settings_stop'] = shutdown
                else:
                    SESSION['command'](run, 'stop', session_root=product).check_returncode()
                    wait(lambda: snapshot().get('session_status') == 'stopping', 'the desktop begins session shutdown')
                    wait(lambda: termination_pending(reader), 'session shutdown has signalled Orca', 8)
                    still_serving(dispatcher, speech_socket)
                    assert desktop.window('org.luma.Settings')['id'] == settings['id']
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                os.close(descriptor)
    assert process.returncode == 0
    assert not speech_socket.exists()
    assert not Path(f'/proc/{reader}').exists() and not Path(f'/proc/{dispatcher}').exists()
    if not remote:
        shutdown = snapshot()['screen_reader']['last_shutdown']
        assert shutdown == dict(orca_exit_code=0, speech_dispatcher_exit_code=0, forced=[]), shutdown
        result['ordered_session_stop'] = shutdown
    result['retired'] = True


def exercise_parallel(report, launch, flags, *, compatibility, pause_reader, result):
    with TemporaryDirectory(prefix='luma-files-speech-') as captures, \
            native_audio(report/'native-audio.log') as native, ExitStack() as sessions:
        def start_desktop(name, *, remote):
            base = report/name
            run = base/'session'
            home = base/'home'
            home.mkdir(mode=0o700, parents=True)
            audio_flags = ('--with-remote-audio',) if remote else ('--audio-socket', str(native.socket))
            env = {'LC_ALL': 'C.UTF-8'}
            if not remote:
                env.update(native.client_environment())
            _, session = sessions.enter_context(launch(run, home, base/'profile', remote=remote, demo=False,
                                                        extra_args=flags + audio_flags, extra_env=env))
            control = sessions.enter_context(ControlClient(session['runtime']))
            remote_input = RemoteInput(session, run, control) if remote else None
            if remote_input:
                sessions.callback(remote_input.close, control)
            desktop = SESSION['Desktop'](run, session, control, remote_input)
            settings, focus = open_reader_control(desktop)
            wait(lambda: focus('off', False), 'the original Screen Reader control starts off')
            audio = AudioRuntime(session['runtime']) if remote else native
            probe = None
            if compatibility:
                pcm = Path(captures)/f'{name}.pcm'
                probe = FilesSpeechProbe(base, pcm)
                sessions.enter_context(capture_speech(audio, pcm))
                fd = sessions.enter_context(pcm.open('rb')).fileno()
            else:
                fd = sessions.enter_context(audio.capture())
                os.set_blocking(fd, False)
            return desktop, settings['id'], focus, fd, probe

        def reader(desktop):
            return SESSION['read'](desktop.run/'session.json')['screen_reader']

        def start_reader(desktop, focus, fd, sample):
            desktop.send('key', 'space')

            def speaks():
                state = reader(desktop)
                if state['status'] == 'failed':
                    sample['startup_failure'] = state
                    raise AssertionError(f"{desktop.run.parent.name} Orca failed to start")
                peak = amplitude(fd)
                if state['status'] == 'running' and peak > 100:
                    sample.update(orca_pid=state['orca_pid'], first_audio_peak=peak)
                    return state

            state = wait(speaks, 'the selected desktop has audible speech', 15)
            wait(lambda: focus('running', True), 'the selected Screen Reader control remains focused')
            if compatibility:
                sample['session_compatibility'] = verify_compatibility(desktop.session, state, compatibility)
            return state

        def stop_reader(desktop, focus, state):
            desktop.send('key', 'space')
            wait(lambda: focus('off', False), 'the original Screen Reader control turns off')
            stopped = wait(lambda: (current if (current := reader(desktop))['status'] == 'off' else None),
                           'the stopped reader is reaped')
            assert stopped['last_shutdown'] == dict(orca_exit_code=0, speech_dispatcher_exit_code=0, forced=[])
            for key in ('orca_pid', 'speech_dispatcher_pid'):
                assert not Path(f'/proc/{state[key]}').exists()

        def open_and_hear_files(desktop, fd, probe, sample):
            quiet(fd)
            checkpoint = probe.checkpoint() if probe else None
            if pause_reader:
                pid = reader(desktop)['orca_pid']
                descriptor = os.pidfd_open(pid)
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                    status = Path(f'/proc/{pid}/status')
                    wait(lambda: '\nState:\tT' in status.read_text(), 'the owned Orca is suspended')
                    started = time.monotonic()
                    original = desktop.open_app('Files', 'org.luma.Files')
                    assert '\nState:\tT' in status.read_text()
                finally:
                    try:
                        signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                    os.close(descriptor)
                sample['reader_pause_seconds'] = time.monotonic() - started
            else:
                original = desktop.open_app('Files', 'org.luma.Files')
            try:
                if probe:
                    sample['files_window_title'] = original['title']
                    sample['files_mapped_at'] = time.monotonic()
                    deadline = sample['files_mapped_at'] + 12
                    wait(lambda: probe.started(checkpoint, original['title'], sample, deadline),
                         'the remaining reader starts synthesizing Files', 12)
                    return wait(lambda: probe.hear(checkpoint, original['title'], sample, deadline),
                                'the Files utterance finishes with audible PCM', 4)
                return wait(lambda: (peak if (peak := amplitude(fd)) > 100 else None),
                            'the remaining reader announces Files', 12)
            except AssertionError:
                failure = sample['files_announcement_failure'] = {'original_window_id': original['id']}
                try:
                    active = [window['id'] for window in desktop.state()['windows'] if window['active']]
                    ui = SESSION['read'](desktop.run/'files-state.json').get('ui', {})
                    focus = {key: ui.get(key) for key in ('nativeFocused', 'focusItem', 'listingFocused')}
                    failure.update(active_windows=active, files_focus=focus, reader=reader(desktop))
                    # Preserve the missing announcement and probe an independent, real focus change.
                    if original['id'] in active:
                        quiet(fd)
                        desktop.send('key', 'Tab')
                        failure['after_tab_peak'] = None
                        failure['after_tab_peak'] = wait(
                            lambda: (peak if (peak := amplitude(fd)) > 100 else None), 'Files Tab speech', 3)
                except Exception as diagnostic_error:
                    failure['diagnostic_error'] = str(diagnostic_error)
                raise

        native_desktop, native_settings, native_focus, native_fd, native_probe = start_desktop('native', remote=False)
        first = start_reader(native_desktop, native_focus, native_fd, result['native'])
        remote_desktop, remote_settings, remote_focus, remote_fd, remote_probe = start_desktop('remote', remote=True)
        second = start_reader(remote_desktop, remote_focus, remote_fd, result['authenticated_rfb'])
        pids = [state[key] for state in (first, second) for key in ('orca_pid', 'speech_dispatcher_pid')]
        assert len(set(pids)) == len(pids)
        first_env, second_env = (environment(state['orca_pid']) for state in (first, second))
        separate = ('DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'SPEECHD_ADDRESS', 'PULSE_SERVER')
        assert all(first_env[key] != second_env[key] for key in separate)
        result['isolated_services'] = list(separate)
        if compatibility:
            for desktop, state, env in ((native_desktop, first, first_env), (remote_desktop, second, second_env)):
                runtime = Path(desktop.session['runtime'])
                assert env['LUMA_ORCA_LOCK'] == str(runtime/'orca/reader.lock')
                assert Path(f"/proc/{state['orca_pid']}/comm").read_text().strip() == 'luma-orca'
                duplicate = subprocess.run([str(runtime/'orca-compat/usr/bin/orca'), '--replace'],
                                           env=env, capture_output=True, text=True, timeout=8)
                assert duplicate.returncode == 1 and 'already has a screen reader' in duplicate.stderr, duplicate
                assert reader(desktop) == state
            result['session_locks_reject_replace'] = True

        stop_reader(native_desktop, native_focus, first)
        assert native_desktop.window('org.luma.Settings')['id'] == native_settings
        assert reader(remote_desktop) == second and remote_focus('running', True)
        assert remote_desktop.window('org.luma.Settings')['id'] == remote_settings
        result['authenticated_rfb']['after_native_stop_peak'] = open_and_hear_files(
            remote_desktop, remote_fd, remote_probe, result['authenticated_rfb'])
        assert reader(remote_desktop) == second
        quiet(native_fd)
        restarted = start_reader(native_desktop, native_focus, native_fd, result['native'].setdefault('restarted', {}))
        pids.extend(restarted[key] for key in ('orca_pid', 'speech_dispatcher_pid'))
        assert len(set(pids)) == len(pids)
        assert reader(remote_desktop) == second
        settings, remote_focus = open_reader_control(remote_desktop)
        assert settings['id'] == remote_settings
        wait(lambda: remote_focus('running', True), 'the original remote control still reports running')
        stop_reader(remote_desktop, remote_focus, second)
        assert reader(native_desktop) == restarted
        result['native']['after_remote_stop_peak'] = open_and_hear_files(
            native_desktop, native_fd, native_probe, result['native'])
        assert reader(native_desktop) == restarted
    assert all(not Path(f'/proc/{pid}').exists() for pid in pids)
    result['retired'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path, nargs='?', help='external Orca runtime (defaults to the prepared runtime)')
    parser.add_argument('report', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--settings', action='store_true', help='toggle the prepared reader in System Settings')
    mode.add_argument('--core-recovery', action='store_true', help='recover Core after changing the Settings switch')
    mode.add_argument('--shutdown-order', action='store_true', help='verify which process exits first on stop')
    mode.add_argument('--parallel-sessions', action='store_true', help='enable private readers on two desktops')
    parser.add_argument('--pause-reader-during-files-launch', action='store_true',
                        help='pause each owned Orca until Files maps to reproduce delayed launcher keys')
    parser.add_argument('--require-clean-stop', action='store_true',
                        help='verify ordinary session shutdown over both inputs with live speech services')
    parser.add_argument('--expect-session-compat', action='store_true',
                        help='verify that the session applies its compatibility patches to the supplied stock runtime')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.pause_reader_during_files_launch and not (args.parallel_sessions and args.expect_session_compat):
        parser.error('--pause-reader-during-files-launch requires --parallel-sessions and --expect-session-compat')
    if args.require_clean_stop and (args.core_recovery or args.shutdown_order or args.parallel_sessions):
        parser.error('--require-clean-stop applies to the standard and --settings checks')
    report = args.report.resolve()
    product, launch, profile = ROOT, SESSION['launch'], 'release'
    bundle = None
    result = {'native': {}, 'authenticated_rfb': {}, 'verifier_sha256': digest(Path(__file__))}
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        profile = bundle['profile']
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['bundle']['payload_sha256'] = bundle['payload']['sha256']
    prepared = product/ORCA_RUNTIME
    use_prepared = args.runtime is None
    prepared_available = os.path.lexists(prepared)
    if use_prepared and not prepared_available:
        parser.error('The selected session has no prepared Debian Orca runtime')
    runtime = prepared.resolve() if use_prepared else args.runtime.resolve()
    result.update(runtime=str(runtime), prepared_runtime=use_prepared)
    offer_reader = () if use_prepared else ('--orca-runtime', str(runtime))
    start_reader = ('--with-orca',) if use_prepared else ('--with-orca-runtime', str(runtime))
    compatibility = None
    if args.expect_session_compat:
        if args.shutdown_order:
            parser.error('--expect-session-compat is unavailable with --shutdown-order')
        recipe_for = find_recipe
        if args.installed_bundle:
            recipe_for = runpy.run_path(str(product/'scripts/orca_compat.py'))['find_recipe']
        compatibility = recipe_for(runtime)
        if compatibility is None or mismatched_source(runtime, compatibility):
            parser.error('--expect-session-compat requires a matching stock runtime')
    report.mkdir(mode=0o700, parents=True)
    try:
        flags = ('--profile', profile)
        home = report/'disabled-home'
        home.mkdir(mode=0o700)
        with launch(report/'disabled', home, None, extra_args=flags) as (_, session):
            reader = session['screen_reader']
            if prepared_available:
                assert reader['status'] == 'off' and not reader['requested_enabled']
                assert reader['runtime'] == str(prepared.resolve())
                assert reader['orca_pid'] is None and reader['speech_dispatcher_pid'] is None
            else:
                assert reader == {'status': 'disabled'}
            assert not (Path(session['runtime'])/'speech.sock').exists()
            result['off_by_default'] = True
        flags += offer_reader if args.settings else start_reader
        if args.parallel_sessions:
            exercise_parallel(report, launch, ('--profile', profile, *offer_reader),
                              compatibility=compatibility, pause_reader=args.pause_reader_during_files_launch,
                              result=result)
            result['passed'] = True
            return
        if args.shutdown_order:
            flags = ('--profile', profile, *offer_reader)
            with native_audio(report/'native-audio.log') as audio:
                exercise_shutdown_order(report/'native', product, launch, flags, remote=False, audio=audio,
                                        result=result['native'])
            exercise_shutdown_order(report/'remote', product, launch, flags, remote=True, audio=None,
                                    result=result['authenticated_rfb'])
            result['passed'] = True
            return
        if args.core_recovery:
            with native_audio(report/'native-audio.log') as audio:
                exercise_core_recovery(report/'native', launch, flags, runtime, remote=False, audio=audio,
                                       compatibility=compatibility, result=result['native'])
            remote_flags = ('--profile', profile, *offer_reader)
            exercise_core_recovery(report/'remote', launch, remote_flags, runtime, remote=True, audio=None,
                                   compatibility=compatibility, result=result['authenticated_rfb'])
            result['passed'] = True
            return
        with native_audio(report/'native-audio.log') as audio:
            exercise(report/'native', product, launch, flags, runtime, remote=False, audio=audio, via_settings=args.settings,
                     require_clean_stop=args.require_clean_stop, compatibility=compatibility, result=result['native'])
        exercise(report/'remote', product, launch, flags, runtime, remote=True, audio=None, via_settings=args.settings,
                 require_clean_stop=args.require_clean_stop, compatibility=compatibility, result=result['authenticated_rfb'])
        if args.require_clean_stop:
            expected = dict(orca_exit_code=0, speech_dispatcher_exit_code=0, forced=[])
            for path in ('native', 'authenticated_rfb'):
                shutdown = result[path].get('last_shutdown')
                assert shutdown == expected, f'{path} clean shutdown: {shutdown}'
        result['passed'] = True
    except Exception as error:
        result['error'] = f'{type(error).__name__}: {error}'
        raise
    finally:
        seal_failed = False
        if bundle:
            try:
                result['sealed_after_run'] = Releases(Path(args.installed_bundle[0])).validate(bundle['name']) == (product, bundle)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
            seal_failed = result.get('passed', False) and not result['sealed_after_run']
            if seal_failed:
                result['passed'] = False
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        if seal_failed:
            raise RuntimeError('The installed bundle failed validation after the Orca checks')


if __name__ == '__main__':
    main()
