#!/usr/bin/env python3
"""Real keyboard or AT-SPI Settings workflows on a private native/RFB session."""
import argparse
import hashlib
import importlib.util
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
from validation import wait
from validation_remote import RemoteInput
from validation_dock import activate_window_menu
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('_shell_accessibility', ROOT/'scripts/verify-shell-accessibility.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
Accessibility = module.Accessibility


def dock_checkpoint(control, run):
    metrics = control.request('metrics')
    state = control.state()['state']
    ui = json.loads((run/'shell-state.json').read_text())
    fields = ('shell_registration', 'presented_windows', 'native_host_keys', 'system_keys',
              'pointer_buttons_pressed', 'pointer_grabbed')
    return dict(monotonic_ns=time.monotonic_ns(), dock=state['dock_keyboard'],
                shell_entry=ui.get('dock_entry'), shell_root_focused=ui.get('shell_root_focused'),
                active_windows=[w['id'] for w in state['windows'] if w['active']],
                metrics={key: metrics[key] for key in fields})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--atspi-actions', action='store_true')
    parser.add_argument('--profile', choices=('debug','release'), default='debug')
    args = parser.parse_args()
    run = ROOT/'.local/verification'/f'settings-accessibility-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT/'scripts/appearance.py', ROOT/'ui/tokens.json', ROOT/'tests/clients/atspi_probe.py',
        *sorted((ROOT/'ui/Luma').glob('*')),
        *sorted((ROOT/'settings').glob('*.*')), *sorted((ROOT/'shell').glob('*.py')),
        ROOT/'shell/Shell.qml', ROOT/'shell/WorkspaceMenu.qml', ROOT/'shell/Probe.qml',
        *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
        *[ROOT/'scripts'/name for name in ['verify-shell-accessibility.py','run-session.py','run-session.sh',
        'application_service.py','application_model.py','desktop_catalog.py','control_client.py','validation.py',
        'validation_remote.py','validation_dock.py','validation_shell_supervision.py',
        'verify-remote-input-integration.py','qt_runtime.py','capture.py']]]
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope='real Launcher keyboard entry and Settings keyboard/AT-SPI controls, private bus only',
        gpu_validation=False, input_mode='RFB' if args.remote_input else 'Native XTEST',
        atspi_actions=args.atspi_actions, checks=[], snapshots=[], atspi_requests=[],
        source_sha256={str(p.relative_to(ROOT)):digest(p) for p in sources})
    process = session = remote = app_pid = accessibility = None
    try:
        environment = dict(os.environ, QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
        for name in ('DBUS_SESSION_BUS_ADDRESS','DBUS_STARTER_ADDRESS','DBUS_STARTER_BUS_TYPE',
                     'AT_SPI_BUS_ADDRESS','SESSION_MANAGER','NO_AT_BRIDGE'):
            environment.pop(name,None)
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--profile',args.profile,'--with-demo',*flags,'--output-dir',str(run)],
            env=environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'private session starts',40)
        session=json.loads((run/'session.json').read_text())
        result['compositor_build']=session['compositor_build'];result['qt_build']=session['qt_build']
        result['running_core_sha256']=digest(Path('/proc',str(session['compositor_pid']),'exe'))
        assert result['running_core_sha256']==result['compositor_build']['sha256']
        def ev(*values):
            with (run/'input.jsonl').open('a') as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=values))+'\n')
            if remote:remote.input(*values)
            else:subprocess.run(['xdotool',*map(str,values)],check=True,capture_output=True,
                env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']))
        def read(name):
            path=run/name
            return json.loads(path.read_text())if path.exists()else{}
        def settings():return read('display-settings.json')
        def shell():return read('shell-state.json')
        def record(name,**values):
            result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
        def at(command,**values):
            reply=accessibility.request(command,**values)
            result['atspi_requests'].append(dict(time_ns=time.monotonic_ns(),command=command,arguments=values,reply=reply))
            return reply
        with ControlClient(session['runtime']) as control:
            def state():return control.state()['state']
            if args.remote_input:
                remote=RemoteInput(session,run,control)
                result['remote_handshake'],result['remote_active']=remote.handshake,remote.active
            else:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            started, panels, _, generation = wait(lambda: presented_shell(control, run),
                                                  'registered Shell with its own presented Dock and menu bar')
            result['startup_shell'] = dict(pid=started['shell_pid'], shell_generation=generation,
                                           shell_ready_ns=started['shell_ready_ns'],
                                           dock=panels['dock']['id'], menu_bar=panels['menu_bar']['id'])
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            result['dock_before_first_entry'] = dock_checkpoint(control, run)
            try:
                result['initial_note_activation'] = activate_window_menu(control, run, note['id'], ev)
            except Exception:
                try:
                    result['dock_entry_failure'] = dock_checkpoint(control, run)
                except Exception as diagnostic_error:
                    result['dock_diagnostic_error'] = str(diagnostic_error)
                raise
            wait(lambda:read('qt-ime.json').get('focused'),'original Notes editor has actual Qt focus')
            ev('type','--clearmodifiers','before-settings')
            wait(lambda:(run/'input.txt').read_text()=='before-settings','original Notes has real initial text')
            accessibility=Accessibility(session,run)
            result['shell_registration']=wait(lambda:at('locate'),'real Shell AT-SPI registration')
            # Actual trusted keyboard entry; no pointer, activation RPC or AT action.
            ev('keydown','Super_L','key','F6','keyup','Super_L')
            wait(lambda:shell().get('switcher_ui',{}).get('dock_focus')=='launcher','actual Dock keyboard focus on Launcher')
            ev('key','space')
            wait(lambda:shell().get('catalog_popup_visible'),'keyboard opens actual Launcher')
            accessibility.node('Search applications','text',focused=True)
            ev('type','--clearmodifiers','System Settings')
            wait(lambda:len(shell().get('filtered_catalog',[]))==1 and shell()['filtered_catalog'][0]['desktop_id']=='org.luma.Settings.desktop','actual keyboard search finds Settings')
            ev('key','Return')
            def app():return next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None)
            original=wait(app,'keyboard launches real Settings');app_pid=original['pid'];result['original_window']=original
            wait(lambda:settings().get('model',{}).get('ready')and settings().get('ui',{}).get('close'),'actual Settings controls')
            result['settings_registration']=wait(lambda:at('retarget',pid=app_pid),'original Settings AT-SPI registration')
            record('trusted Launcher keyboard entry opens original worker-owned native Settings')
            def snapshot(label):
                view=dict(label=label,time_ns=time.monotonic_ns(),settings=settings(),nodes=accessibility.snapshot(),state=state())
                result['snapshots'].append(view)
                return view
            initial=snapshot('initial')
            for name,role in [('Desktop width','spin box'),('Desktop height','spin box'),
                              ('Display scale','combo box'),('Close System Settings','push button')]:
                accessibility.node(name,role)
            for key,minimum in [('width',640),('height',480)]:
                node=accessibility.node('Desktop '+key,'spin box')
                assert node['value']==dict(CurrentValue=float(settings()['model']['draft'][key]),
                    MinimumValue=float(minimum),MaximumValue=float(settings()['model']['max_'+key]),
                    MinimumIncrement=4.0),node
            scale_node=accessibility.node('Display scale','combo box')
            assert any(action[0].casefold()=='press'for action in scale_node['actions'])
            record('original Settings exposes named dimensions, actual ranges, scale action and close through real AT-SPI')
            def queued():return len([event for event in settings()['events']if event['event']=='queued'])
            def tab_to(name):
                # Include up to 13 sections, window controls, search and the display form.
                stops = []
                for _ in range(24):
                    view=settings()['ui']
                    stops.append([k for k, box in view.items() if isinstance(box,dict) and box.get('focused')])
                    if view['native_focused']and view[name]['focused']:
                        def visible_focus():
                            current=settings()['ui'];box=current[name]
                            return (current['native_focused']and box['focused']and
                                (name in ('close','keep_display')or(not current['scrolling']and box['y']>=current['viewport']['y']and box['y']+box['height']<=current['viewport']['y']+current['viewport']['height'])))
                        result.setdefault('tab_routes', []).append(dict(target=name, stops=stops))
                        wait(visible_focus,'actual focused Settings control scrolls inside the viewport: '+name,4)
                        return
                    ev('key','Tab');time.sleep(.06)
                raise AssertionError(('keyboard Tab never reaches '+name, stops))
            names={'width':'Desktop width','height':'Desktop height','scale':'Display scale','reset':'Reset','apply':'Apply','close':'Close System Settings','keep_display':'Keep'}
            roles={'width':'spin box','height':'spin box','scale':'combo box','reset':'push button','apply':'push button','close':'push button','keep_display':'push button'}
            def number(name,value):
                if args.atspi_actions:
                    node=accessibility.node(names[name],roles[name])
                    at('set_value',path=node['path'],value=value)
                else:
                    tab_to(name);ev('key','ctrl+a');ev('type','--clearmodifiers',str(value));ev('key','Tab')
                wait(lambda:settings()['model']['draft'][name]==value,'actual user changes '+name)
            def button(name):
                if args.atspi_actions:
                    node=accessibility.node(names[name],roles[name]);assert at('press',path=node['path'])is True
                else:tab_to(name);ev('key','space')
            def scale(value):
                if args.atspi_actions:
                    node=accessibility.node(names['scale'],roles['scale']);assert at('press',path=node['path'])is True
                    choice=accessibility.node(str(round(value*100))+'%')
                    assert at('press',path=choice['path'])is True
                else:
                    tab_to('scale');ev('key','Down'if value>settings()['model']['draft']['scale']else'Up')
                wait(lambda:settings()['model']['draft']['scale']==value,'actual user chooses scale')
            if args.remote_input:
                assert settings()['model']['remote']and not settings()['model']['can_edit']
                nodes=initial['nodes']
                for key in ['width','height','scale','apply','reset']:
                    node=next(n for n in nodes if n.get('name')==names[key] and n.get('role')==roles[key] and not n.get('error'))
                    assert 'enabled'not in node['states']and 'sensitive'not in node['states'],node
                if args.atspi_actions:
                    for name,value in [('width',960),('height',640)]:
                        node=accessibility.node(names[name],roles[name]);at('set_value',path=node['path'],value=value)
                    for name in ['reset','apply','scale']:
                        node=accessibility.node(names[name],roles[name]);at('press',path=node['path'])
                    time.sleep(.2)
                    assert queued()==0 and not settings()['model']['dirty']
                    disabled_nodes=accessibility.snapshot()
                    result['disabled_after_actions']=disabled_nodes
                    assert not any(n.get('name')in ['125%','150%','200%']and 'showing'in n.get('states',[])for n in disabled_nodes), 'disabled scale opened its options'
                    for name in ['width','height']:
                        node=next(n for n in disabled_nodes if n.get('name')==names[name]and n.get('role')=='spin box')
                        assert node['value']['CurrentValue']==settings()['model']['draft'][name], 'disabled AT value changed the displayed '+name
                record('remote Settings controls report disabled and do not submit output mutations')
                config=remote.configure_output(960,640,1.25)
                wait(lambda:settings()['model']['output']['configuration_id']==config['configuration_id'],'browser gateway output synchronizes read-only Settings')
                record('owner-bound browser output updates accessible remote Settings')
            else:
                number('width',960);number('height',640);scale(1.25)
                assert queued()==0 and settings()['model']['can_apply'];snapshot('draft')
                record('dimensions and scale edit the draft without changing actual output')
                number('width',962)
                wait(lambda:settings()['model']['error']and not settings()['model']['can_apply'],'invalid numeric step blocks Apply')
                error=accessibility.node('Use desktop dimensions in steps of 4 pixels.','alert message')
                assert error['name']==settings()['model']['message']and queued()==0
                changed=wait(lambda:next((event for event in at('events')
                    if event['sender']==error['service']and event['path']==error['path']
                    and event['member']=='PropertyChange'and event['args'][0]=='accessible-name'
                    and event['args'][3]==error['name']),None),'actual AT-SPI error name-change event')
                result['invalid_step_event']=changed
                snapshot('invalid-step');record('invalid dimensions expose actual accessible error and prevent Apply')
                button('reset')
                wait(lambda:not settings()['model']['dirty'],'user Reset discards draft')
                assert queued()==0;record('user Reset restores actual dimensions without a configuration request')
                number('width',640);number('height',480);scale(1.25);button('apply')
                wait(lambda:settings()['ui']['confirmation_visible'],'the real Keep or Revert dialog opens')
                accessibility.node('Revert','push button')
                button('keep_display')
                wait(lambda:settings()['model']['message']=='Display settings applied.','explicit user Apply finishes actual 640x480 configuration')
                assert queued()==1;snapshot('small-output')
                record('explicit Apply configures and settles actual small output exactly once')
                number('width',1280);number('height',800);scale(1.0);button('apply')
                wait(lambda:settings()['ui']['confirmation_visible'],'restore requires a fresh confirmation')
                button('keep_display')
                wait(lambda:settings()['model']['message']=='Display settings applied.','user restores original output from small Settings')
                assert queued()==2;snapshot('restored')
                record('user reaches controls at small size and restores original output')
            result['final_settings']=settings();snapshot('before-close')
            capture(session['display'],session['xauthority'],run/'settings.png',session['host_window'])
            button('close')
            wait(lambda:not any(w['pid']==app_pid for w in state()['windows']),'user Close removes original Settings window')
            wait(lambda:any(item['desktop_id']=='org.luma.Settings.desktop'and item.get('pid')==app_pid and item.get('exit_code')==0 for item in read('application-service-state.json')['launches']),'worker observes original Settings exit0')
            record('user Close exits original Settings process normally')
            # Closing the foreground root returns to Notes; preserve actual focus.
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            wait(lambda:next(w for w in state()['windows']if w['id']==note['id'])['active'],'original Notes focus after Settings closes')
            wait(lambda:read('qt-ime.json').get('focused'),'original Notes editor focus restored')
            ev('type','--clearmodifiers','--','-after-settings')
            wait(lambda:(run/'input.txt').read_text()=='before-settings-after-settings','original Notes keyboard input after close')
            log=next((run/'applications').glob('*/output.log')).read_text()
            assert not any(message in log for message in ('TypeError','ReferenceError','Unable to assign','Binding loop'))
            record('original Notes remains editable with real keyboard input after Settings closes')
            result['passed']=True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if accessibility:
            try:result['failure_nodes']=accessibility.snapshot()
            except Exception as e:result['failure_atspi_error']=str(e)
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as e:result['observation_error']=str(e)
    finally:
        if accessibility:
            accessibility.close();result['atspi_exit']=accessibility.process.returncode
        if remote and remote.socket:
            with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr);result['supervisor_exit']=process.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])+([app_pid]if app_pid else[])
            port=True
            if session.get('remote'):
                with socket.socket()as probe:port=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            n=session['display'][1:].split('.')[0]
            atspi_cleaned = accessibility is None or result.get('atspi_exit') == 0
            result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and port and not Path('/tmp/.X11-unix/X'+n).exists()and not Path('/tmp/.X'+n+'-lock').exists()and atspi_cleaned
            result['checks'].append(dict(name='owned session, AT observer, runtime, display and port cleanup',passed=result['cleanup']))
        result['sources_unchanged']=all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))]for p in sources)
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
