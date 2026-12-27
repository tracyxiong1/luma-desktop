#!/usr/bin/env python3
"""Exercise real display settings under delayed Qt commits, supersession and socket EOF."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import traceback
import shutil
import threading

from capture import capture
from control_client import ControlClient
from validation import verifier_session_env, wait
from validation_dock import activate_window_menu
from application_model import install_fixture_entry
from desktop_catalog import read_entry
from releasectl import Releases

ROOT = Path(__file__).resolve().parents[1]


def prepare_private(prepared, product):
    private = prepared/'settings'
    private.mkdir(parents=True)
    (prepared/'ui').symlink_to(product/'ui', target_is_directory=True)
    gate = prepared/'control-fault'
    gate.mkdir()
    for path in (product/'settings').glob('*.*'):
        if path.is_file():
            shutil.copyfile(path, private/path.name)
    path = private/'main.py'
    source = path.read_text().replace('ROOT = Path(__file__).resolve().parents[1]', f'ROOT = Path({str(product)!r})')
    needle = '        self.connect()\n\n    def connect(self):'
    assert source.count(needle) == 1
    source = source.replace(needle, '''        self._fault_timer = QTimer(self)
        self._fault_timer.setInterval(20)
        self._fault_timer.timeout.connect(self._observe_fault)
        self._fault_timer.start()
        self._held_decision_reply = None
        self.connect()

    def _observe_fault(self):
        directory = Path(os.environ['LUMA_SETTINGS_FAULT_DIR'])
        release = directory/'release-decision'
        if self._held_decision_reply is not None and release.exists():
            release.unlink()
            reply, self._held_decision_reply = self._held_decision_reply, None
            self.process(reply)
            (directory/'decision-released.json').write_text(json.dumps(dict(id=reply['id'])))
        arm = directory/'disconnect-arm.json'
        if not arm.exists():return
        intent = json.loads(arm.read_text())
        arm.rename(directory/'disconnect-consumed.json')
        before = dict(self.pending or {})
        observed = dict(pid=os.getpid(), pending_before=before, epoch=self.epoch,
            socket_before=self.socket.state().value, time_ns=time.monotonic_ns())
        if (before.get('request') != intent['request']
                or before.get('configuration_id') != intent['configuration_id']):
            observed['precondition_error'] = 'original accepted pending request changed'
        else:
            # Actual original QLocalSocket EOF; never forge a Core response.
            self.socket.abort()
            observed['socket_after'] = self.socket.state().value
        (directory/'disconnected.json').write_text(json.dumps(observed)+'\\n')

    def connect(self):''')
    needle = "    def process(self, value):\n"
    assert source.count(needle) == 1
    source = source.replace(needle, needle + '''        directory = Path(os.environ['LUMA_SETTINGS_FAULT_DIR'])
        arm = directory/'decision-arm.json'
        if value.get('event') == 'reply' and arm.exists():
            command = self.requests.get(value.get('id'))
            if command == json.loads(arm.read_text())['command']:
                arm.unlink()
                self._held_decision_reply = value
                (directory/'decision-held.json').write_text(json.dumps(value))
                return
''')
    path.write_text(source)
    return private, gate

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', action='store_true', help='retain an old UI outcome failure without changing its result')
    parser.add_argument('--profile', choices=('debug','release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product = ROOT
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(bundle_name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
    run = ROOT/'.local/verification'/f'display-settings-faults-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    prepared = run.with_name(run.name+'-source')
    private, gate = prepare_private(prepared, product)
    sources = [Path(__file__), private/'main.py', private/'Displays.qml', *sorted((ROOT/'settings').glob('*.*')),
        *sorted((ROOT/'shell').glob('*.py')), ROOT/'shell/Shell.qml', ROOT/'shell/WorkspaceMenu.qml', ROOT/'shell/Probe.qml',
        *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
        *[ROOT/'scripts'/name for name in ['run-session.py','run-session.sh','application_service.py',
        'application_model.py','desktop_catalog.py','control_client.py','validation.py','validation_dock.py',
        'validation_remote.py','verify-remote-input-integration.py','qt_runtime.py','capture.py']]]
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope='original Qt Notes pending layouts, real output supersession and original settings socket EOF', gpu_validation=False,
        input_mode='Native XTEST', baseline=args.baseline, stages=[], checks=[],
        source_sha256={str(p.relative_to(ROOT)):digest(p) for p in sources})
    if args.installed_bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['bundle_settings_sha256'] = digest(product/'settings/main.py')
    process = session = app_pid = held_fd = watchdog = None
    try:
        flags = ['--max-output-size','3200x2400']
        process = subprocess.Popen([*launcher, '--with-demo', *flags, '--output-dir', str(run)],
            cwd=product, stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=verifier_session_env(), start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'private session starts',40)
        session = json.loads((run/'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        result['running_core_sha256'] = digest(Path('/proc',str(session['compositor_pid']),'exe'))
        result['qt_build'] = session['qt_build']
        assert result['running_core_sha256'] == result['compositor_build']['sha256']
        if args.installed_bundle:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == (
                product/'target'/bundle['profile']/'luma-compositor')
        def ev(*values):
            with (run/'input.jsonl').open('a') as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=values))+'\n')
            subprocess.run(['xdotool',*map(str,values)],check=True,capture_output=True,
                env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']))
        def shell():
            path=run/'shell-state.json'
            return json.loads(path.read_text())if path.exists()else{}
        def settings():
            path=run/'display-settings.json'
            return json.loads(path.read_text())if path.exists()else{}
        def record(name,**values):
            result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
        with ControlClient(session['runtime']) as control:
            ev('windowfocus','--sync',session['host_window'])
            wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            entry_path = run/'data/applications/org.luma.Settings.desktop'
            argv = read_entry('org.luma.Settings.desktop', entry_path, os.environ).argv(os.environ)
            original_main = argv.index(str(product/'settings/main.py'))
            argv[original_main] = str(private/'main.py')
            argv.insert(1, 'LUMA_SETTINGS_FAULT_DIR='+str(gate))
            install_fixture_entry(run/'data', 'org.luma.Settings.desktop', 'System Settings', argv,
                                  visible=True, app_ids=['org.luma.Settings'])
            result['private_entry_argv'] = argv
            def state():return control.state()['state']

            def launcher_target():
                ui = shell()
                button = ui.get('switcher_ui', {}).get('buttons', {}).get('launcher')
                current = state()
                dock = next((window for window in current['windows'] if window.get('shell_panel') == 'dock'), None)
                scene = current['outputs'][0] if current['outputs'] else None
                status = dict(service_ready=bool(ui.get('application_service_ready')), button=button,
                              dock={key: dock[key] for key in ('id', 'mapped', 'visible', 'buffer')} if dock else None)
                result['launcher_readiness'] = status
                if (status['service_ready'] and button and button['visible'] and button['enabled']
                        and button['width'] > 0 and button['height'] > 0
                        and dock and dock['mapped'] and dock['visible'] and dock['buffer'] and scene):
                    return dock, button, scene['scale']

            dock, button, scale = wait(launcher_target, 'the real Dock buffer and Launcher button are ready')
            offset = dock['geometry_offset']
            ev('mousemove', round((dock['x'] - offset['x'] + button['x'] + button['width']/2)*scale),
               round((dock['y'] - offset['y'] + button['y'] + button['height']/2)*scale), 'click', 1)
            wait(lambda: (ui := shell().get('switcher_ui', {})).get('catalog_popup_native_focused')
                 and ui.get('catalog_actions', {}).get('search_focused'), 'the real Launcher search receives focus')
            ev('key','ctrl+a');ev('type','--clearmodifiers','System Settings')
            wait(lambda:len(shell().get('filtered_catalog',[]))==1 and shell()['filtered_catalog'][0]['desktop_id']=='org.luma.Settings.desktop','settings is a real application catalog entry')
            ev('key','Return')
            def app():return next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None)
            original=wait(app,'real settings window')
            app_pid=original['pid'];result['original_window']=original
            def claimed():
                current=state();window=next(w for w in current['windows']if w['id']==original['id'])
                return next((a for a in current['applications']if a['id']==window['application']and a['desktop_id']=='org.luma.Settings.desktop'and a['identity_source']=='session_launch'),None)
            result['application']=wait(claimed,'real worker claims settings')
            wait(lambda:settings().get('model',{}).get('ready')and settings().get('ui',{}).get('apply'),'actual settings state and controls')
            record('actual Launcher launches worker-owned native settings with the real output')
            area=state()['outputs'][0]['work_area']
            assert original['x']>=area['x']and original['y']>=area['y']
            assert original['x']+original['width']<=area['x']+area['width']
            assert original['y']+original['height']<=area['y']+area['height']
            record('first committed settings window fits the actual reserved work area')
            def click(name):
                for _ in range(16):
                    wait(lambda:not settings()['ui']['scrolling'], 'actual settings scroll stops')
                    diagnostic=settings();box=diagnostic['ui'][name];viewport=diagnostic['ui']['viewport'];w=app()
                    if name in ('close','keep_display') or (box['y']>=viewport['y']and box['y']+box['height']<=diagnostic['ui']['window_height']):break
                    direction=5 if box['y']+box['height']>diagnostic['ui']['window_height']else 4
                    scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((w['x']+viewport['x']+viewport['width']/2)*scale),round((w['y']+viewport['y']+viewport['height']/2)*scale),'click','--repeat',3,direction)
                    time.sleep(.08)
                else:raise AssertionError('settings control never scrolled into view: '+name)
                scale=state()['outputs'][0]['scale']
                result.setdefault('clicks',[]).append(dict(control=name,box=box,
                    window=w,scrolling=diagnostic['ui']['scrolling'],content_y=diagnostic['ui']['content_y']))
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+box['width']/2)*scale),
                    round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2)*scale),'click',1)
            def number(name,value):
                click(name)
                wait(lambda:settings()['ui']['native_focused']and settings()['ui'][name]['focused'],
                     'actual original settings window and editable field focus')
                ev('key','ctrl+a');ev('type','--clearmodifiers',str(value));ev('key','Tab')
                wait(lambda:settings()['model']['draft'][name]==value,'user edits '+name)
            note = wait(lambda: next((window for window in state()['windows']
                                     if window['pid'] == session['demo_pid'] and window['title'] == 'Luma Notes'
                                     and window['mapped'] and window['visible'] and window['buffer']), None),
                        'the original Notes editor presents its window')
            note_id, note_pid = note['id'], note['pid']
            note_ticks = Path('/proc',str(note_pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
            assert note_pid == session['demo_pid']
            def note_window():return next(w for w in state()['windows']if w['id']==note_id)
            activate_window_menu(control,run,note_id,ev,operation='maximize')
            wait(lambda:note_window()['maximized']and not note_window()['layout_pending'],'original Qt Notes commits its real maximized state')
            activate_window_menu(control,run,original['id'],ev)
            record('actual original Qt Notes is maximized and settings retains its worker identity')
            def hold():
                nonlocal held_fd,watchdog
                assert Path('/proc',str(note_pid),'stat').read_text().rsplit(') ',1)[1].split()[19]==note_ticks
                held_fd=os.pidfd_open(note_pid)
                def resume_watchdog():
                    try:signal.pidfd_send_signal(held_fd,signal.SIGCONT)
                    except ProcessLookupError:pass
                watchdog=threading.Timer(25,resume_watchdog);watchdog.start()
                signal.pidfd_send_signal(held_fd,signal.SIGSTOP)
                wait(lambda:'\nState:\tT'in Path('/proc',str(note_pid),'status').read_text(),'only original owned Notes actually stopped')
            def resume():
                nonlocal held_fd,watchdog
                watchdog.cancel();watchdog.join();watchdog=None
                signal.pidfd_send_signal(held_fd,signal.SIGCONT);os.close(held_fd);held_fd=None
                wait(lambda:not note_window()['layout_pending'],'original Qt Notes actually commits the newest layout')
                assert Path('/proc',str(note_pid),'stat').read_text().rsplit(') ',1)[1].split()[19]==note_ticks
            def queued():return len([event for event in settings()['events']if event['event']=='queued'])
            def snapshot(label):
                view=dict(label=label,time_ns=time.monotonic_ns(),settings=settings(),state=state())
                result['stages'].append(view)
                return view
            def begin(width,height):
                number('width',width);number('height',height)
                count=queued();hold();click('apply')
                wait(lambda:settings()['pending']and settings()['pending'].get('configuration_id')
                    and note_window()['layout_pending'],'actual Core accepts one request while original Qt commit is withheld')
                wait(lambda:settings()['model']['output']['width']==width,'actual output changed before blocked Qt commit')
                assert queued()==count+1 and settings()['model']['busy']and not settings()['model']['can_apply']
                return dict(settings()['pending'])

            first=begin(1120,720);snapshot('timeout-pending')
            wait(lambda:settings()['model']['error']and not settings()['model']['busy'],'actual unchanged ten second deadline reports incomplete layouts',15)
            assert note_window()['layout_pending']and queued()==1
            snapshot('timeout-visible')
            record('actual ten second timeout does not report success or replay the accepted request')
            resume()
            assert queued()==1 and settings()['model']['message']!='Display settings applied.'
            wait(lambda:state()['display_preview'] is None and state()['outputs'][0]['width']==1280
                 and state()['outputs'][0]['pending_configuration_id'] is None,'Core restores the output after an unpresented preview')
            click('reset');wait(lambda:not settings()['model']['dirty'],'user resets timed-out draft against actual output')
            record('late original Qt commit clears real layout without changing the timed-out result')

            second=begin(1152,736);snapshot('supersession-pending')
            external=control.request('configure_output',width=1184,height=752,scale=1.0)
            assert external['status']=='accepted'and external['configuration_id']>second['configuration_id']
            wait(lambda:not settings()['model']['busy']and settings()['model']['error'],'actual later configuration supersedes original pending request')
            assert queued()==2 and note_window()['layout_pending']
            snapshot('supersession-visible')
            record('real external output configuration cancels pending UI success without replay')
            resume();click('reset');wait(lambda:not settings()['model']['dirty'],'user resets superseded draft')

            third=begin(1216,768);snapshot('eof-pending')
            (gate/'disconnect-arm.json').write_text(json.dumps({key:third[key]for key in ('request','configuration_id')}))
            wait(lambda:(gate/'disconnected.json').exists(),'actual original settings socket aborted')
            dropped=json.loads((gate/'disconnected.json').read_text())
            assert not dropped.get('precondition_error')and dropped['pid']==app_pid and dropped['socket_after']==0
            wait(lambda:settings()['model']['ready'],'same settings process reconnects to original Core')
            wait(lambda:state()['outputs'][0]['configuration_id']>third['configuration_id']
                 and state()['outputs'][0]['width']==1184,'Core restores the previous output after Settings EOF')
            after=snapshot('eof-reconnected');model=after['settings']['model']
            assert queued()==3 and after['state']['display_preview'] is None
            safe=model['error']and bool(model['message'])and model['message']!='Display settings applied.'and not model['busy']
            result['checks'].append(dict(name='actual EOF preserves a visible uncertain outcome after reconnect until user review',passed=bool(safe),model=model,dropped=dropped))
            if not args.baseline:assert safe,'reconnect erased the incomplete request outcome'
            resume()
            assert queued()==3
            if not args.baseline:
                number('width',1212);number('width',1184);number('height',752)
                assert not settings()['model']['dirty']and settings()['model']['error']
                wait(lambda:settings()['ui']['reset']['enabled'],'Reset remains available for a reviewed incomplete outcome')
            click('reset');wait(lambda:not settings()['model']['dirty']and not settings()['model']['error'],'explicit user Reset reconciles with actual display')
            for iteration in range(12):
                number('width' if iteration % 2 == 0 else 'height',1220 if iteration % 2 == 0 else 772)
                click('reset')
                wait(lambda:not settings()['model']['dirty']and settings()['model']['draft']['width']==1184,
                     'actual repeated user edit and Reset after connection recovery')
            assert queued()==3
            record('twelve focused user edits and Resets preserve the reviewed output without sending mutations')
            fourth=state()['outputs'][0]['configuration_id']
            number('width',1280);number('height',800);click('apply')
            wait(lambda:settings()['ui']['confirmation_visible'],'new request presents a real confirmation')
            click('keep_display')
            wait(lambda:settings()['model']['message']=='Display settings applied.','new explicit user request completes after actual connection recovery')
            assert queued()==4 and state()['outputs'][0]['configuration_id']>fourth and not note_window()['layout_pending']
            snapshot('fresh-success')
            record('reconnected original settings only changes display after a new explicit Apply')

            diagnostic = gate/'decision-held.json'
            released = gate/'decision-released.json'
            for keep, width, height in ((True, 1120, 720), (False, 1200, 760)):
                actual = state()['outputs'][0]
                expected = (width, height) if keep else (actual['width'], actual['height'])
                command = 'confirm_output_preview' if keep else 'revert_output_preview'
                number('width',width);number('height',height);click('apply')
                wait(lambda:settings()['ui']['confirmation_visible'] and settings()['model']['can_decide'],
                     'the original preview is available for a real decision')
                (gate/'decision-arm.json').write_text(json.dumps(dict(command=command)))
                if keep:
                    click('keep_display')
                else:
                    ev('key', 'Escape')
                wait(diagnostic.is_file, 'the actual Core decision reply is withheld before dispatch')
                acknowledgment = json.loads(diagnostic.read_text())
                assert acknowledgment['status'] == 'accepted', acknowledgment
                def actual_decision():
                    snapshot = state()
                    output = snapshot['outputs'][0]
                    return (snapshot['display_preview'] is None and (output['width'], output['height']) == expected
                            and output['configuration_id'] == output['presented_configuration_id'])
                wait(actual_decision, 'the Core really finishes the selected decision while the reply is withheld')
                observed = snapshot(command+'-reply-held')
                assert observed['settings']['model']['ready'] and not observed['settings']['model']['can_decide']
                wait(lambda:not settings()['ui']['confirmation_visible'] and settings()['model']['error'],
                     'the confirmation dialog times out without inventing a success', 13)
                outcome = settings()['model']
                assert (outcome['output']['width'], outcome['output']['height']) == expected
                assert outcome['ready'] and not outcome['busy'] and actual_decision()
                (gate/'release-decision').touch()
                wait(released.exists, 'the real late decision reply is dispatched')
                assert json.loads(released.read_text())['id'] == acknowledgment['id']
                assert settings()['model']['message'] == outcome['message'] and settings()['model']['error']
                diagnostic.unlink()
                released.unlink()
                click('reset')
                wait(lambda:not settings()['model']['error'] and not settings()['model']['dirty'],
                     'the original Settings process reviews the displayed state')
                record('a delayed display decision cannot strand the dialog or change its timed-out UI result',
                       command=command, dimensions=expected, reply=acknowledgment)

            capture(session['display'],session['xauthority'],run/'settings.png',session['host_window'])
            result['final_settings']=settings()
            # Standard client close, then actual application worker observes exit.
            click('close')
            wait(lambda:not any(w['pid']==app_pid for w in state()['windows']),'real settings close removes its window')
            wait(lambda:any(item['desktop_id']=='org.luma.Settings.desktop'and item.get('pid')==app_pid and item.get('exit_code')==0 for item in json.loads((run/'application-service-state.json').read_text())['launches']),'worker observes original settings exit0')
            app_log = next((run/'applications').glob('*/output.log')).read_text()
            assert not any(message in app_log for message in
                ('TypeError', 'ReferenceError', 'Unable to assign', 'Binding loop'))
            record('standard settings Close exits its original worker-owned process normally')
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            activate_window_menu(control,run,note['id'],ev)
            scale=state()['outputs'][0]['scale']
            ev('mousemove',round((note['x']+100)*scale),round((note['y']+180)*scale),'click',1,'type','--clearmodifiers','settings-survived')
            wait(lambda:(run/'input.txt').read_text()=='settings-survived','original Notes still accepts input')
            record('original editor still accepts real input after display changes and settings exit')
            if args.installed_bundle:
                assert releases.validate(bundle_name)[1] == bundle
                result['installed_bundle']['sealed_after_run'] = True
            result['passed']=all(check['passed'] for check in result['checks'])
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as observation_error:result['observation_error']=repr(observation_error)
    finally:
        if watchdog:
            watchdog.cancel();watchdog.join()
        if held_fd is not None:
            try:signal.pidfd_send_signal(held_fd, signal.SIGCONT)
            except ProcessLookupError:pass
            os.close(held_fd)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr);result['supervisor_exit']=process.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])+([app_pid]if app_pid else[])
            port=True
            if session.get('remote'):
                with socket.socket()as probe:port=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            n=session['display'][1:].split('.')[0]
            result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and port and not Path('/tmp/.X11-unix/X'+n).exists()and not Path('/tmp/.X'+n+'-lock').exists()
            result['checks'].append(dict(name='owned session processes, runtime, display and remote port cleanup',passed=result['cleanup']))
        result['sources_unchanged']=all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))]for p in sources)
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
