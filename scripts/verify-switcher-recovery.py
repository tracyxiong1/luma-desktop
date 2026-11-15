#!/usr/bin/env python3
"""Real W09 rejection when no candidate fits, and Shell loss with Super held.

The unchanged long-title fixture owns 21 roots in one process. Notes provides a
real text editor whose focus/text must survive rejection and Shell replacement.
Only this verifier, its private session, and explicitly owned children are used.
"""
import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from application_model import SessionApplications, install_fixture_entry, process_start
from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
MODEL_BUDGET = 56320
WIRE_LIMIT = 65536
LONG_ROOTS = 21

# Reuse the existing raw subscriber, which measures complete wire lines and
# notices EOF. Loading the guarded verifier does not launch its main function.
spec = importlib.util.spec_from_file_location('luma_budget_verifier', ROOT/'scripts/verify-switcher-budget.py')
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)
Subscriber, read_json, path_identity = budget.Subscriber, budget.read_json, budget.path_identity


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def source_hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'scripts/verify-switcher-budget.py', ROOT/'tests/clients/switcher_budget.py',
             ROOT/'scripts/qt_runtime.py', ROOT/'scripts/run-session.py', ROOT/'scripts/run-session.sh',
             ROOT/'scripts/env.sh', ROOT/'scripts/application_model.py', ROOT/'scripts/application_process.py',
             ROOT/'scripts/application_service.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/capture.py',
             *sorted((ROOT/'shell').glob('*.py')), ROOT/'shell/Shell.qml', ROOT/'shell/Probe.qml',
             ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    args = parser.parse_args()
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    result = dict(scope='no-candidate budget rejection and owned Shell loss during Super preview',
                  source_sha256=source_hashes(), checks=[], gpu_validation=False,
                  limitations=['US layout and native Qt clients; no remote/RFB or stalled Fcitx claim',
                               'One Shell replacement; no restart storm or performance acceptance'])
    references = {str(pid): process_start(pid) for pid in (4011, 4870)}
    supervisor = session = control = subscriber = None
    supervisor_fd = None
    fixtures, shell_pids, owned_pids, display_paths = [], set(), set(), {}
    held = set()
    current_check = 'private session startup'

    def save():
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        save()
        print(name, flush=True)

    def ev(*values):
        with (run/'input.jsonl').open('a') as log:
            log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
        subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                       env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

    def stop_fixture(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)

    try:
        command = [str(ROOT/'scripts/run-session.sh'), '--with-demo', '--output-dir', str(run)]
        result['session_command'] = command
        supervisor = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, start_new_session=True)

        def ready():
            if supervisor.poll() is not None:
                raise RuntimeError('Session exited before readiness')
            return (run/'session.json').exists()

        wait(ready, 'private recovery session', 40)
        session = read_json(run/'session.json')
        assert session['display'] != ':1'
        supervisor_fd = os.pidfd_open(session['session_pid'])
        shell_pids.add(session['shell_pid'])
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        (run/'fixture-source.py').write_bytes((ROOT/'tests/clients/switcher_budget.py').read_bytes())
        environment, _ = prepare(os.environ, 'luma')
        environment.update(XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                           DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                           QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software',
                           QT_WAYLAND_DISABLE_WINDOWDECORATION='1')
        for key in ('DISPLAY', 'XAUTHORITY', 'LUMA_CONTROL_TOKEN', 'QT_IM_MODULE', 'XMODIFIERS', 'GTK_IM_MODULE'):
            environment.pop(key, None)
        fixture_command = [str(ROOT/'.local/venv/bin/python'), str(ROOT/'tests/clients/switcher_budget.py')]
        install_fixture_entry(run/'data', 'org.luma.SwitcherBudget.desktop', 'Budget Probe', fixture_command)
        model = SessionApplications(data_home=run/'data')
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def metrics():
            return control.request('metrics')

        def note():
            return next((w for w in state()['windows'] if w['pid']==session['demo_pid'] and w['mapped'] and w['buffer']), None)

        def client():
            return read_json(run/'qt-ime.json')

        def active():
            return next((w['id'] for w in state()['windows'] if w['active']), None)

        def activate_notes():
            def current_dock():
                diagnostic = read_json(run/'shell-state.json')
                current = state()
                shell_window = next((w for w in current['windows'] if w['role']=='shell' and w['mapped']), None)
                ui = diagnostic.get('switcher_ui', {})
                if not shell_window or not any(w['pid']==shell_window['pid'] and w['role']=='shell'
                        for w in diagnostic.get('state',{}).get('windows',[])):
                    return None
                button = next((r['geometry'] for r in ui.get('dock_buttons',[])
                               if r['application']==note()['application']), None)
                return (shell_window, ui, button) if button and button['visible'] and button['enabled'] else None
            shell_window, ui, button = wait(current_dock, 'current real Dock Notes button')
            area = ui['dock_area']
            left, right = max(button['x'],area['x']), min(button['x']+button['width'],area['x']+area['width'])
            assert right-left > 8
            scale = state()['outputs'][0]['scale']
            ev('mousemove', round((shell_window['x']+(left+right)/2)*scale),
               round((shell_window['y']+button['y']+button['height']/2)*scale), 'click', 1)
            wait(lambda: note()['active'] and client().get('focused'), 'actual Dock activates original Notes')

        def fixture_windows(process):
            return [w for w in state()['windows'] if w['pid']==process.pid and w['mapped'] and w['buffer']]

        def launch_fixture(count, name):
            env = dict(environment, XDG_CONFIG_HOME=str(run/(name+'-config')),
                       XDG_CACHE_HOME=str(run/(name+'-cache')),
                       LUMA_SWITCHER_BUDGET_LOG=str(run/(name+'.json')),
                       LUMA_SWITCHER_BUDGET_WINDOWS=str(count))
            with (run/(name+'.log')).open('wb') as log:
                process = subprocess.Popen(fixture_command, cwd=ROOT, env=env,
                                           stdout=log, stderr=log, start_new_session=True)
            fixtures.append(process)
            wait(lambda: len(fixture_windows(process))==count, str(count)+' mapped native roots', 20)
            windows = fixture_windows(process)
            assert all(w['title']=='😀'*512 and w['app_id']=='org.luma.SwitcherBudget' for w in windows)
            model.track(process, 'org.luma.SwitcherBudget.desktop', name, 'Budget Probe', ['org.luma.SwitcherBudget'])
            model.update(control)
            wait(lambda: len({w['application'] for w in fixture_windows(process)})==1
                 and fixture_windows(process)[0]['application'] is not None,
                 'registered single-process roots')
            return process

        def subscriber_ping(identity):
            subscriber.send(dict(command='metrics', id=identity, epoch=control.epoch))
            reply = subscriber.reply(identity)
            assert reply['status']=='accepted' and not subscriber.eof, reply
            return reply

        def quiescent():
            value = metrics()
            keys = value['system_keys']
            return value if (value['keyboard_pressed_count']==keys['physical_keys']==keys['consumed_keys']
                             ==keys['pending_prefix']==0 and not keys['gesture']) else None

        def keyboard_preview():
            value = state()['switcher']
            return value if value['active'] and value['keyboard'] else None

        long_fixture = launch_fixture(LONG_ROOTS, 'long-roots')
        wait(lambda: note() and state()['shell_connected'] and any(w['role']=='shell' and w['mapped']
             and w['buffer'] for w in state()['windows']), 'Notes and registered Shell')
        ev('windowfocus', '--sync', session['host_window'])
        activate_notes()
        wait(lambda: note()['active'] and client().get('focused'), 'real Notes editor focus')
        text = 'budget-rejection-keeps-text'
        ev('type', '--clearmodifiers', text)
        wait(lambda: client().get('text')==text, 'seed actual Notes text')
        wait(quiescent, 'ordinary seed input released')
        origin = note()['id']
        before_client = client()
        subscriber = Subscriber(session['runtime'])
        subscriber_ping(10)
        baseline = next(m for m in reversed(subscriber.messages) if m['value'].get('event')=='snapshot')
        assert baseline['bytes'] < WIRE_LIMIT and not baseline['value']['state']['switcher']['active']
        # Match the actual Rust wire length before using compact JSON to
        # calculate the lower bound for an active single-candidate model.
        assert len(encoded(baseline['value']))+1 == baseline['bytes']
        base = baseline['value']['state']
        one_candidate = []
        for application in base['applications']:
            for window_id in application['root_window_ids']:
                minimal = copy.deepcopy(base)
                entry = dict(id=application['id'], application=application['id'], window=window_id,
                             name=application['name'][:256], minimized=application['minimized'])
                minimal['switcher'] = dict(active=True, generation=base['switcher']['generation']+1,
                    mode='applications', keyboard=False, selected=entry['id'], entries=[entry], truncated=True)
                one_candidate.append(dict(application=entry['application'], window=window_id,
                                          model_bytes=len(encoded(minimal))))
        assert one_candidate and min(x['model_bytes'] for x in one_candidate) > MODEL_BUDGET, one_candidate
        result['baseline'] = baseline
        record('21 valid long-title roots fit the wire limit but no one-candidate preview fits its model budget',
               root_count=LONG_ROOTS, baseline_wire_bytes=baseline['bytes'], baseline_model_bytes=len(encoded(base)),
               model_budget=MODEL_BUDGET, one_candidate_bytes=one_candidate)

        current_check = 'rejected no-candidate preview retains connection, focus and text'
        # Exercise the actual Shell actor. The removed legacy endpoint would
        # reject even without a budget problem and cannot establish this check.
        diagnostic = read_json(run/'shell-state.json')
        shell_window = next(w for w in state()['windows'] if w['role']=='shell' and w['mapped'])
        button = diagnostic['switcher_ui']['buttons']['apps']
        scale = state()['outputs'][0]['scale']
        ev('mousemove', round((shell_window['x']+button['x']+button['width']/2)*scale),
           round((shell_window['y']+button['y']+button['height']/2)*scale), 'click', 1)
        def failed_preview():
            value = read_json(run/'shell-state.json').get('preview_actions',{}).get('last') or {}
            return value if value.get('event')=='reply' and value.get('action',{}).get('type')=='start_switcher' else None
        reply = wait(failed_preview, 'actual accepted Shell intention fails its preview budget')
        assert reply['status']=='accepted' and reply['consumed'] is True and reply['action_state']=='failed', reply
        rejected = state()
        assert not rejected['switcher']['active'] and active()==origin and client()==before_client
        assert rejected['shell_connected'] and read_json(run/'session.json')['shell_pid']==session['shell_pid']
        subscriber_ping(11)
        assert not any(m['value'].get('event')=='snapshot' and m['value']['state']['switcher']['active']
                       for m in subscriber.messages)
        ev('type', '--clearmodifiers', '--', '-still-editable')
        text += '-still-editable'
        wait(lambda: client().get('text')==text and client().get('focused'), 'real input after rejected preview')
        subscriber_ping(12)
        record('actual Shell start consumes input but fails budget without subscriber EOF or editor changes',
               reply=reply, origin=origin, before=before_client, after=client(), final_metrics=wait(quiescent, 'keys drained'))
        result['budget_wire_messages'] = subscriber.messages
        subscriber.close(); subscriber = None

        # Retire only our long-title process so recovery uses an ordinary-size
        # model. The original editor and its text remain in the same session.
        stop_fixture(long_fixture)
        wait(lambda: not any(w['pid']==long_fixture.pid for w in state()['windows']), 'long-title roots withdrawn')
        small_fixture = launch_fixture(2, 'recovery-roots')
        activate_notes()
        wait(lambda: note()['active'] and client().get('focused') and client().get('text')==text,
             'original editor before Shell replacement')
        before_client = client()
        before_geometry = {key:note()[key] for key in ('id','pid','x','y','width','height')}
        subscriber = Subscriber(session['runtime'])
        subscriber_ping(20)
        ev('keydown', 'Super_L'); held.add('Super_L')
        ev('key', 'Tab')
        preview = wait(keyboard_preview, 'real Super-first preview')
        selected = next(e for e in preview['entries'] if e['id']==preview['selected'])
        assert selected['window']!=origin and active()==origin and client()==before_client
        assert metrics()['system_keys']['physical_keys']==1
        current_check = 'held-Super preview interrupted by owned Shell loss'
        old_shell = read_json(run/'session.json')['shell_pid']
        shell_pids.add(old_shell)
        old_start = process_start(old_shell)
        old_epoch = control.epoch
        started = time.monotonic()
        fd = os.pidfd_open(old_shell)
        try:
            assert process_start(old_shell)==old_start
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)

        def recovered():
            manifest = read_json(run/'session.json')
            if manifest['shell_pid']==old_shell:
                return None
            shell_pids.add(manifest['shell_pid'])
            snapshot = state()
            shell = next((w for w in snapshot['windows'] if w['role']=='shell'
                          and w['pid']==manifest['shell_pid'] and w['mapped'] and w['buffer'] and w['visible']), None)
            diagnostic = read_json(run/'shell-state.json')
            if (not shell or shell['id'] not in metrics()['presented_windows']
                    or not any(w['pid']==manifest['shell_pid'] and w['mapped']
                               for w in diagnostic.get('state',{}).get('windows',[]))):
                return None
            if diagnostic.get('switcher_ui',{}).get('active') is not False:
                return None
            assert snapshot['shell_connected'] and not snapshot['switcher']['active']
            return dict(pid=manifest['shell_pid'], window=shell, state=snapshot, diagnostic=diagnostic)

        new = wait(recovered, 'new Shell mapped, presented and synchronized', 15)
        recovery_seconds = time.monotonic()-started
        assert control.epoch==old_epoch and active()==origin and client()==before_client
        assert {key:note()[key] for key in before_geometry}==before_geometry
        value = metrics()
        assert value['system_keys']['physical_keys']==1
        assert new['state']['switcher']['generation']==preview['generation']
        ev('mousemove', 0, 0)
        before_frame = metrics()['rendered_frames']
        ev('mousemove', 1, 0)
        wait(lambda: metrics()['rendered_frames']>before_frame, 'recovered Shell frame presented')
        shot = capture(session['display'], session['xauthority'], run/'recovered-shell.png', session['host_window'])
        shell = new['window']
        color = shot.getpixel((shell['x']+28, shell['y']+28))
        assert all(abs(a-b)<=8 for a,b in zip(color, (80,103,218))), color
        subscriber_ping(21)
        record('replacing only the owned Shell cancels a held-Super preview and preserves the actual editor',
               old_shell_pid=old_shell, new_shell_pid=new['pid'], generation=preview['generation'],
               selected_window=selected['window'], origin=origin, recovery_seconds=recovery_seconds,
               before=before_client, after=client(), held_metrics=value,
               screenshot_sha256=digest(run/'recovered-shell.png'))

        ev('keyup', 'Super_L'); held.clear()
        wait(quiescent, 'release after Shell replacement drains held keys')
        assert not state()['switcher']['active'] and active()==origin and client()==before_client
        subscriber_ping(22)
        record('the old held Super release cannot confirm the canceled preview', origin=origin,
               old_target=selected['window'], final_metrics=metrics())

        current_check = 'new keyboard round after Shell replacement'
        ev('keydown', 'Super_L'); held.add('Super_L')
        ev('key', 'Tab')
        fresh = wait(keyboard_preview, 'new keyboard preview after recovery')
        assert fresh['generation']!=preview['generation']
        target = next(e for e in fresh['entries'] if e['id']==fresh['selected'])
        assert target['window']!=origin
        ev('keyup', 'Super_L'); held.clear()
        wait(lambda: not state()['switcher']['active'] and active()==target['window'], 'new round confirms target')
        wait(lambda: any(w['active'] for w in read_json(run/'recovery-roots.json').get('windows',[])),
             'fixture receives actual keyboard focus')
        before_keys = sum(w['presses'] for w in read_json(run/'recovery-roots.json')['windows'])
        ev('key', 'a')
        wait(lambda: sum(w['presses'] for w in read_json(run/'recovery-roots.json')['windows'])==before_keys+1,
             'fresh target receives actual native key')
        activate_notes()
        wait(lambda: note()['active'] and client().get('focused'), 'original editor remains available')
        ev('type', '--clearmodifiers', '--', '-after-restart')
        text += '-after-restart'
        wait(lambda: client().get('text')==text, 'original text remains editable after recovery')
        subscriber_ping(23)
        record('a fresh Super round confirms a real input target and the original text remains editable',
               generation=fresh['generation'], selected=target, fixture_pid=small_fixture.pid,
               final_text=client(), final_metrics=wait(quiescent, 'final keys drained'))
        result['recovery_wire_messages'] = subscriber.messages
        result['final_state'] = state()
        result['passed'] = True
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
        if subscriber:
            result['failure_subscriber_eof'] = subscriber.eof
            result['failure_wire_messages'] = subscriber.messages
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
            except Exception as failure:
                result['failure_snapshot_error'] = str(failure)
        if session:
            try:
                result['failure_client'] = read_json(run/'qt-ime.json')
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        if session and held:
            try:
                ev('key', 'Escape', 'keyup', 'Super_L')
            except Exception:
                pass
        if subscriber:
            subscriber.close()
        if control:
            control.close()
        for fixture in fixtures:
            stop_fixture(fixture)
        if session:
            manifest = read_json(run/'session.json') or session
            shell_pids.add(manifest['shell_pid'])
            owned_pids.update(value for key,value in manifest.items() if key.endswith('_pid') and isinstance(value,int))
            owned_pids.update(shell_pids)
            owned_pids.update(process.pid for process in fixtures)
        if supervisor:
            owned_pids.add(supervisor.pid)
            if supervisor.poll() is None:
                if supervisor_fd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    supervisor.terminate()
            try:
                output, _ = supervisor.communicate(timeout=20)
                result['session_exit_code'] = supervisor.returncode
                run.mkdir(parents=True, exist_ok=True)
                (run/'launcher.log').write_bytes(output)
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Supervisor did not finish within 20 seconds'
        if supervisor_fd is not None:
            os.close(supervisor_fd)
        def cleaned():
            return ((not session or not Path(session['runtime']).exists())
                    and all(not Path('/proc',str(pid)).exists() for pid in owned_pids)
                    and all(path_identity(path)!=identity for path,identity in display_paths.items()))
        deadline = time.monotonic()+2
        while not cleaned() and time.monotonic()<deadline:
            time.sleep(.02)
        result.update(cleanup=cleaned(), owned_pids=sorted(owned_pids),
                      remaining_pids=[pid for pid in sorted(owned_pids) if Path('/proc',str(pid)).exists()],
                      remaining_owned_display_paths=[str(path) for path,identity in display_paths.items()
                                                     if path_identity(path)==identity])
        result['source_sha256_after'] = source_hashes()
        result['sources_unchanged'] = result['source_sha256_after']==result['source_sha256']
        result['reference_processes_unchanged'] = {str(pid):process_start(pid) for pid in (4011,4870)}==references
        result['passed'] = (result.get('passed',False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'])
        save()
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
