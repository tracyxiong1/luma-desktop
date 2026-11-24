#!/usr/bin/env python3
"""Verify an ordinary-size control model remains usable with large W09 labels.

The old implementation closes subscribers when the switcher pushes a valid
baseline snapshot over 64 KiB. Fixed implementations must retain the selected
entry, publish truncated=true within their total budget, and preserve focus on
preview/cancel. The fixture owns 18 roots with 512 four-byte-character titles.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from control_frames import ControlFrames, FRAME_BYTES
from releasectl import Releases
from validation import wait
from validation_launch import launch_fifo_fixture
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def source_hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'tests/clients/switcher_budget.py', ROOT/'scripts/qt_runtime.py',
             ROOT/'scripts/run-session.py', ROOT/'scripts/run-session.sh', ROOT/'scripts/env.sh',
             ROOT/'scripts/application_model.py', ROOT/'scripts/application_process.py',
             ROOT/'scripts/application_service.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/control_frames.py', ROOT/'scripts/output_observer.py',
             ROOT/'scripts/validation.py', ROOT/'scripts/capture.py', ROOT/'scripts/remote_exporter.py',
             ROOT/'remote/input_owner.py',
             ROOT/'scripts/validation_launch.py', ROOT/'scripts/validation_remote.py',
             ROOT/'scripts/validation_shell_supervision.py',
             ROOT/'shell/main.py', ROOT/'shell/Shell.qml', ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def path_identity(path):
    try:
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_uid]
    except FileNotFoundError:
        return None


class Subscriber:
    """Observe snapshots that Core sends on a separate real control socket."""
    def __init__(self, runtime, *, streamed=False, subscribe=True):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(3)
        self.socket.connect(str(Path(runtime)/'control.sock'))
        self.buffer = bytearray()
        self.frames = ControlFrames() if streamed else None
        self.messages = []
        self.eof = False
        token = (Path(runtime)/'control.token').read_text()
        self.send(dict(command='hello', id=1, version=1, snapshot_streams=streamed, token=token))
        hello = self.reply(1)
        assert hello['status'] == 'accepted'
        self.epoch = hello['epoch']
        if subscribe:
            self.send(dict(command='subscribe', id=2, epoch=self.epoch))
            assert self.reply(2)['status'] == 'accepted'
        self.socket.settimeout(.1)

    def send(self, value):
        self.socket.sendall((json.dumps(value)+'\n').encode())

    def collect(self):
        if self.frames is not None:
            try:
                value = self.frames.read(self.socket.recv)
            except socket.timeout:
                return
            if value is None:
                self.eof = True
            else:
                size = len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()) + 1
                self.messages.append(dict(bytes=size, value=value))
            return
        try:
            data = self.socket.recv(65536)
        except socket.timeout:
            return
        if not data:
            self.eof = True
            return
        self.buffer.extend(data)
        assert len(self.buffer) <= 131072, 'Unexpected oversized wire buffering'
        while b'\n' in self.buffer:
            end = self.buffer.index(b'\n')
            line = bytes(self.buffer[:end+1]); del self.buffer[:end+1]
            self.messages.append(dict(bytes=len(line), value=json.loads(line)))

    def reply(self, identity):
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            for message in self.messages:
                value = message['value']
                if value.get('event') == 'reply' and value.get('id') == identity:
                    return value
            if self.eof:
                raise RuntimeError('Subscriber closed before reply')
            self.collect()
        raise TimeoutError('Subscriber reply')

    def close(self):
        self.socket.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--streamed', action='store_true', help='exercise a full 22-root model and a paused subscriber')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    roots = 22 if args.streamed else 18
    product, bundle = ROOT, None
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-budget-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    result = dict(scope=f'{roots} native roots and the actual Shell switcher', streamed=args.streamed,
                  source_sha256=source_hashes(), checks=[], gpu_validation=False, remote=args.remote_input)
    references = {path: path_identity(path) for path in (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))}
    if bundle:
        result['installed_bundle'] = dict(commit=bundle['commit'], profile=bundle['profile'])
    process = fixture = session = control = subscriber = remote = None
    supervisor_fd = None
    display_paths = {}
    held = set()
    current_check = 'private session startup'

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(name, flush=True)

    try:
        flags = ['--with-remote'] if args.remote_input else []
        process = subprocess.Popen([*launcher, '--output-dir', str(run), *flags],
                                   cwd=product, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before readiness')
            return (run/'session.json').exists()
        wait(ready, 'budget private session', 40)
        session = read_json(run/'session.json')
        assert session['display'] != ':1'
        supervisor_fd = os.pidfd_open(session['session_pid'])
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if bundle:
            path = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
            assert path == product/'target'/bundle['profile']/'luma-compositor'
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        (run/'fixture-source.py').write_bytes((ROOT/'tests/clients/switcher_budget.py').read_bytes())
        control = ControlClient(session['runtime'])
        initial_shell, _, _, generation = wait(lambda: presented_shell(control, run), 'original Shell is ready')
        if args.remote_input:
            remote = RemoteInput(session, run, control)

        def state():
            return control.state()['state']

        def windows():
            return [w for w in state()['windows'] if w['pid'] == fixture.pid and w['mapped'] and w['buffer']]

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            if remote:
                remote.input(*values)
            else:
                subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                               env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        fixture = launch_fifo_fixture(
            control, session, run, ev, desktop_id='org.luma.SwitcherBudget.desktop', name='Budget Probe',
            argv=[ROOT/'.local/venv/bin/python', ROOT/'tests/clients/switcher_budget.py'],
            app_ids=['org.luma.SwitcherBudget'], environment={
                'LUMA_SWITCHER_BUDGET_LOG': run/'fixture.json', 'LUMA_SWITCHER_BUDGET_WINDOWS': roots,
                'LUMA_SWITCHER_BUDGET_OBSERVE_OUTPUT': int(args.streamed)},
        )
        result['fixture_pid'] = fixture.pid
        wait(lambda: len(windows()) == roots, f'{roots} mapped long-title native roots', 20)
        assert all(w['title'] == '😀'*512 and w['app_id'] == 'org.luma.SwitcherBudget' for w in windows())
        wait(lambda: len({w['application'] for w in windows()}) == 1, 'one registered application for the roots')
        current_shell, _, _, current_generation = wait(lambda: presented_shell(control, run), 'Shell stays ready after launch')
        assert (current_shell['shell_pid'], current_generation) == (initial_shell['shell_pid'], generation)
        record(f'the original Shell registration and panels survive mapping all {roots} roots',
               shell_pid=initial_shell['shell_pid'], shell_generation=generation)
        if not remote:
            ev('windowfocus', '--sync', session['host_window'])
        window_switch_key = '`' if remote else 'grave'
        origin = next(w['id'] for w in windows() if w['active'])
        subscriber = Subscriber(session['runtime'], streamed=args.streamed)
        baseline = next(m for m in subscriber.messages if m['value'].get('event') == 'snapshot')
        assert not baseline['value']['state']['switcher']['active']
        assert (baseline['bytes'] > FRAME_BYTES) == args.streamed
        result['baseline'] = baseline
        before_client = read_json(run/'fixture.json')
        record(f'all {roots} valid long-title roots are retrieved in baseline state', wire_bytes=baseline['bytes'], origin=origin)

        current_check = 'long-title switcher must keep subscribers connected'
        ev('keydown', 'Super_L'); held.add('Super_L')
        ev('key', window_switch_key)
        deadline = time.monotonic()+2
        preview = None
        while time.monotonic() < deadline and not subscriber.eof:
            subscriber.collect()
            preview = next((m for m in reversed(subscriber.messages)
                            if m['value'].get('event') == 'snapshot'
                            and m['value']['state']['switcher']['active']), None)
            if preview is not None:
                break
        result['subscriber_eof'] = subscriber.eof
        result['wire_messages'] = subscriber.messages
        result['core_alive_after_preview'] = Path('/proc', str(session['compositor_pid'])).exists()
        assert not subscriber.eof, 'Subscriber disconnected when the long-title preview was opened'
        assert preview is not None, 'No active switcher snapshot arrived'
        value = preview['value']['state']['switcher']
        if args.streamed:
            assert preview['bytes'] > FRAME_BYTES
            assert not value['truncated'] and len(value['entries']) == roots, value
        else:
            assert preview['bytes'] <= FRAME_BYTES
            assert value['truncated'] and 1 <= len(value['entries']) < roots, value
        assert any(entry['id'] == value['selected'] for entry in value['entries'])
        def preview_ui():
            ui = read_json(run/'shell-state.json').get('switcher_ui', {})
            return ui if (ui.get('active') and bool(ui.get('truncated')) == value['truncated']
                          and str(ui.get('selected')) == str(value['selected'])
                          and ui.get('motion', {}).get('track', {}).get('visible')) else None

        wait(preview_ui, 'original Shell displays the selected preview')
        assert next(w['id'] for w in windows() if w['active']) == origin
        assert read_json(run/'fixture.json') == before_client
        capture(session['display'], session['xauthority'], run/'budget-preview.png', session['host_window'])
        record('preview keeps its selected window and preserves focus and ordinary input',
               wire_bytes=preview['bytes'], retained_entries=len(value['entries']), selected=value['selected'])
        ev('key', 'Escape'); ev('keyup', 'Super_L'); held.clear()
        wait(lambda: not state()['switcher']['active'], 'budget preview canceled')
        assert next(w['id'] for w in windows() if w['active']) == origin
        before = read_json(run/'fixture.json')
        ev('key', 'a')
        wait(lambda: sum(w['presses'] for w in read_json(run/'fixture.json')['windows'])
             == sum(w['presses'] for w in before['windows'])+1, 'ordinary client input after cancellation')
        value = control.request('metrics')
        assert value['keyboard_pressed_count'] == value['system_keys']['physical_keys'] == value['system_keys']['consumed_keys'] == 0
        record('cancel preserves origin focus and subsequent native keyboard input', final_metrics=value)

        if args.streamed:
            current_check = 'ordinary output clients receive output state from a large snapshot'
            outputs = state()['outputs']
            assert outputs[0]['work_area']
            work_area = wait(lambda: read_json(run/'fixture.json').get('work_area'),
                             'a new Qt OutputObserver reads the streamed model')
            assert work_area == outputs[0]['work_area']
            if remote:
                code, _, topology = remote.http('/output?lease=' + remote.lease)
                assert code == 200 and topology['outputs'] == outputs
            record('a new Qt output observer receives work area and the active gateway can read topology',
                   work_area=work_area, gateway_confirmed=remote is not None)

        ev('keydown', 'Super_L'); held.add('Super_L')
        ev('key', window_switch_key)
        def selected_window():
            switcher = state()['switcher']
            if switcher['active'] and switcher['truncated'] != args.streamed:
                return next((int(entry['window']) for entry in switcher['entries']
                             if entry['id'] == switcher['selected']), None)

        selected = wait(selected_window, 'reopened preview retains its selected root')
        assert selected != origin
        ev('keyup', 'Super_L'); held.clear()
        wait(lambda: not state()['switcher']['active'] and any(
            w['id'] == selected and w['active'] for w in windows()),
            'physical Super release activates the selected retained root')
        record('confirmation focuses the selected root from the preview', selected_window=selected)

        if args.streamed:
            current_check = 'paused subscriber gets the newest complete model'
            slow = Subscriber(session['runtime'], streamed=True)
            try:
                marked = len(slow.messages)
                revisions = []
                previous = None
                ev('keydown', 'Super_L'); held.add('Super_L')
                for _ in range(12):
                    ev('key', window_switch_key)

                    def selected_revision():
                        latest = control.state()
                        preview = latest['state']['switcher']
                        if preview['active'] and preview['selected'] != previous:
                            return latest['revision'], preview['selected']

                    revision, previous = wait(selected_revision, 'a new selection is visible on a second peer')
                    revisions.append(revision)
                ev('key', 'Escape'); ev('keyup', 'Super_L'); held.clear()

                def canceled():
                    current = control.state()
                    return current if not current['state']['switcher']['active'] else None

                final_revision = wait(canceled, 'preview closed while the second subscriber is paused')['revision']
                slow.send(dict(command='metrics', id=3, epoch=slow.epoch))
                assert slow.reply(3)['status'] == 'accepted'

                def latest_complete():
                    assert not slow.eof
                    slow.collect()
                    for message in reversed(slow.messages[marked:]):
                        value = message['value']
                        if (value['event'] == 'snapshot' and value['revision'] >= final_revision
                                and not value['state']['switcher']['active']):
                            return value

                latest = wait(latest_complete, 'paused subscriber catches up with the complete model', 8)
                assert len([w for w in latest['state']['windows'] if w['pid'] == fixture.pid and w['mapped']]) == roots
                observed = [m['value']['revision'] for m in slow.messages[marked:] if m['value']['event'] == 'snapshot']
                assert len(set(revisions) & set(observed)) < len(revisions), (revisions, observed)
                assert observed == sorted(set(observed)), observed
                assert latest['epoch'] == slow.epoch
                registration = control.request('metrics')['shell_registration']
                assert (registration['pid'], registration['generation']) == (initial_shell['shell_pid'], generation)
                record('paused subscriber catches up with a complete snapshot and an ordered command reply',
                       published_revisions=revisions, observed_revisions=observed, final_revision=latest['revision'])
            finally:
                slow.close()

            current_check = 'legacy peer remains connected and resumes ordinary snapshots'
            legacy = Subscriber(session['runtime'], subscribe=False)
            try:
                legacy.send(dict(command='snapshot', id=2, epoch=legacy.epoch))
                refused = legacy.reply(2)
                assert refused['status'] == 'rejected' and refused['reason'] == 'snapshot_too_large'
                legacy.send(dict(command='metrics', id=3, epoch=legacy.epoch))
                assert legacy.reply(3)['status'] == 'accepted'
                fixture.terminate()
                wait(lambda: not windows(), '22 owned windows are withdrawn', 15)
                legacy.send(dict(command='snapshot', id=4, epoch=legacy.epoch))
                assert legacy.reply(4)['status'] == 'accepted' and not legacy.eof
                restored = next(m for m in reversed(legacy.messages) if m['value']['event'] == 'snapshot')
                assert restored['bytes'] <= FRAME_BYTES
                restored_shell, _, _, restored_generation = wait(
                    lambda: presented_shell(control, run), 'original panels after shrinking the model')
                assert (restored_shell['shell_pid'], restored_generation) == (initial_shell['shell_pid'], generation)
                record('legacy peer reports an oversized snapshot then obtains small state on the same socket',
                       restored_bytes=restored['bytes'], shell_generation=restored_generation)
            finally:
                legacy.close()
        result['passed'] = True
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
            except Exception as failure:
                result['failure_snapshot_error'] = str(failure)
        if session:
            try:
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        if session and held:
            try:
                ev('keyup', 'Super_L')
            except Exception:
                pass
        if subscriber:
            subscriber.close()
        if remote and remote.socket:
            remote.socket.close()
        if control:
            control.close()
        if fixture:
            fixture.close()
        if process:
            if process.poll() is None:
                if supervisor_fd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    process.terminate()
            try:
                output, _ = process.communicate(timeout=20)
                result['session_exit_code'] = process.returncode
                run.mkdir(parents=True, exist_ok=True)
                (run/'launcher.log').write_bytes(output)
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor did not finish within 20 seconds'
        if supervisor_fd is not None:
            os.close(supervisor_fd)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            pids += [process.pid]+([fixture.pid] if fixture else [])
            def cleaned():
                return (not Path(session['runtime']).exists()
                        and all(not Path('/proc', str(pid)).exists() for pid in pids)
                        and all(path_identity(path) != identity for path, identity in display_paths.items()))
            deadline = time.monotonic()+2
            while not cleaned() and time.monotonic() < deadline:
                time.sleep(.02)
            result.update(cleanup=cleaned(), owned_pids=pids,
                          remaining_pids=[pid for pid in pids if Path('/proc', str(pid)).exists()],
                          remaining_owned_display_paths=[str(path) for path, identity in display_paths.items()
                                                         if path_identity(path) == identity])
        else:
            result['cleanup'] = process is None or process.poll() is not None
        result['sources_unchanged'] = source_hashes() == result['source_sha256']
        result['reference_processes_unchanged'] = {path: path_identity(path) for path in references} == references
        if bundle:
            sealed = releases.validate(name) == (product, bundle)
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result.get('passed', False) and sealed
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'])
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
