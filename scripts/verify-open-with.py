#!/usr/bin/env python3
"""Real Files, Shell confirmation receipts and managed content execution."""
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
from application_model import install_fixture_entry
from desktop_catalog import read_entry
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput,_transport
from validation_shell_supervision import presented_shell
from capture import capture
from qt_runtime import BUILD_INPUTS

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--context-menu', action='store_true', help='invoke Open With from the real file row menu')
    parser.add_argument('--default-applications', action='store_true')
    parser.add_argument('--direct-default', action='store_true')
    parser.add_argument('--double-click-default', action='store_true')
    parser.add_argument('--replay-default', action='store_true')
    parser.add_argument('--cancel-prepared-default', action='store_true')
    parser.add_argument('--settings-defaults', action='store_true')
    args = parser.parse_args()
    if args.context_menu and args.direct_default:
        parser.error('--context-menu exercises the explicit application chooser')
    if args.settings_defaults and not args.direct_default:parser.error('--settings-defaults requires --direct-default')
    if args.cancel_prepared_default and not(args.direct_default and args.replay_default):parser.error('--cancel-prepared-default requires --direct-default --replay-default')
    run=ROOT/'.local/verification'/f'open-with-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    desktop=run/'desktop';home=run/'home';home.mkdir();fixture=home/'Documents';fixture.mkdir();source=fixture/'literal 中文.txt';source.write_text('original content')
    probe=run/'probe.py';probe.write_text('''import sys,os,json
from pathlib import Path
sys.path.insert(0,ROOT_SCRIPTS)
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtWidgets import QApplication,QLabel
from PySide6.QtGui import QShortcut,QKeySequence
p=Path(os.environ['LUMA_APPLICATION_STATE_DIR'])/'probe.json'
p.write_text(json.dumps(dict(pid=os.getpid(),argv=sys.argv[1:]),ensure_ascii=True))
app=QApplication([sys.argv[0]]);app.setDesktopFileName('org.luma.OpenProbe')
w=QLabel('Original managed document application');w.resize(420,200);w.setWindowTitle('Open With Probe');w.show()
shortcut=QShortcut(QKeySequence('Ctrl+Q'),w);shortcut.activated.connect(app.quit)
raise SystemExit(app.exec())
'''.replace('ROOT_SCRIPTS',repr(str(ROOT/'scripts'))))
    sources=[Path(__file__),*[p for folder in ('shell','files')for p in (ROOT/folder).glob('*')if p.is_file()],*[ROOT/'scripts'/n for n in ('application_content.py','application_service.py','application_exec_gate.py','application_journal.py','content_open_worker.py','content_handlers.py','mime_preferences.py','mime_preferences_worker.py','mime_associations.py','desktop_catalog.py','run-session.py')],ROOT/'crates/luma-compositor/src/control.rs',ROOT/'crates/luma-compositor/src/window_layout.rs']
    sources.extend([ROOT/'ui/tokens.json', *sorted((ROOT/'ui/Luma').glob('*')),
                    ROOT/'scripts/validation_dock.py', ROOT/'scripts/validation_shell_supervision.py'])
    if args.settings_defaults:sources.extend([*(p for p in (ROOT/'settings').glob('*')if p.is_file()),*(ROOT/'scripts'/n for n in ('default_applications_model.py','default_applications_worker.py','default_applications_validation.py'))])
    sources=list(dict.fromkeys([*sources,*(ROOT/name for name in BUILD_INPUTS),*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]))
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(remote=args.remote_input,scope='actual Files selection and Shell Open With confirmation through original Core receipts and managed content execution',checks=[],sources={str(p.relative_to(ROOT)):sha(p)for p in sources},references=_transport.reference_processes(),gpu_validation=False,default_applications=args.default_applications,direct_default=args.direct_default,double_click_default=args.double_click_default,replay_default=args.replay_default,cancel_prepared_default=args.cancel_prepared_default,settings_defaults=args.settings_defaults)
    process=None;session=None;control=None
    def read(path):return json.loads(path.read_text())if path.exists()else{}
    def check(name,**values):result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
    remote=None;owned={}
    def own(pid):
        if pid and pid not in owned:
            value=_transport.identity(pid)
            if value:owned[pid]=value
    snapshots=run/'source-inputs';snapshots.mkdir()
    for source_path in sources:
        dest=snapshots/source_path.relative_to(ROOT);dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(source_path.read_bytes())
    try:
        flags=['--with-remote']if args.remote_input else[]
        flags += ['--profile', args.profile]
        result['context_menu']=args.context_menu
        launch_env=dict(os.environ,HOME=str(home))
        if args.cancel_prepared_default:
            hook=run/'cancel-prepared';hook.mkdir();module=hook/'sitecustomize.py'
            module.write_text('''import builtins,json
from pathlib import Path
original_import=builtins.__import__
def importing(name,*args,**kwargs):
 result=original_import(name,*args,**kwargs)
 if name=='launch_actions' and hasattr(result,'LaunchActions') and not getattr(result,'_cancel_prepared_fixture',False):
  result._cancel_prepared_fixture=True
  original_prepared=result.LaunchActions.prepared
  def prepared(self,action_id,message):
   action=original_prepared(self,action_id,message)
   if action and action.owner.content_source and not Path(CAPTURE).exists():
    Path(CAPTURE).write_text(json.dumps(dict(reply=message,request=action.intent.prepare_fields())))
    raise result.ActionError('fixture_cancel_prepared_content')
   return action
  result.LaunchActions.prepared=prepared
 return result
builtins.__import__=importing
'''.replace('CAPTURE',repr(str(hook/'actual-prepared.json'))))
            result.setdefault('private_sources',{})[str(module.relative_to(ROOT))]=sha(module)
            launch_env['PYTHONPATH']=str(hook)
        process=subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--output-dir',str(desktop),*flags],env=launch_env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return read(desktop/'session.json')
        session=wait(ready,'owned session',40);result['core']=session['compositor_build'];result['qt']=session['qt_build']
        control=ControlClient(session['runtime']);state=lambda:control.state()['state']
        def ev(*args):
            with(run/'input.jsonl').open('a')as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),arguments=args))+'\n')
            if remote:return remote.input(*args)
            subprocess.run(['xdotool',*map(str,args)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
        if args.remote_input:remote=RemoteInput(session,desktop,control)
        else:ev('windowfocus','--sync',session['host_window'])
        argv=read_entry('org.luma.Files.desktop',desktop/'data/applications/org.luma.Files.desktop',os.environ).argv(os.environ)
        probe_argv=argv[:-1]+[str(probe)]
        argv.insert(1,'LUMA_FILES_STATE_LOG='+str(desktop/'files-state.json'));argv.extend(['--directory',str(fixture)])
        if args.replay_default:
            gate=run/'source-replay';gate.mkdir();module=gate/'sitecustomize.py'
            module.write_text('''import builtins,json,sys
from pathlib import Path
original_import=builtins.__import__
def importing(name,*args,**kwargs):
 result=original_import(name,*args,**kwargs)
 if name=='open_content' and hasattr(result,'OpenContent') and not getattr(result,'_source_replay_fixture',False):
  result._source_replay_fixture=True
  cls=result.OpenContent
  original_connect=cls.connect_request
  original_receive=cls.receive
  def connect(self,value):
   if 'activation'in value and not hasattr(self,'_actual_source_request'):
    self._actual_source_request=json.loads(json.dumps(value))
    Path(REQUEST_PATH).write_text(json.dumps(dict(pid=__import__('os').getpid(),request=value)))
   return original_connect(self,value)
  def receive(self,peer):
   original_receive(self,peer)
   if self.terminal and hasattr(self,'_actual_source_request')and not getattr(self,'_source_replay_scheduled',False):
    self._source_replay_scheduled=True
    from PySide6.QtCore import QTimer
    QTimer.singleShot(150,lambda:original_connect(self,self._actual_source_request))
  cls.connect_request=connect;cls.receive=receive
 return result
builtins.__import__=importing
'''.replace('REQUEST_PATH',repr(str(gate/'actual-source.json'))))
            result.setdefault('private_sources',{})[str(module.relative_to(ROOT))]=sha(module)
            argv.insert(1,'PYTHONPATH='+str(gate))

        install_fixture_entry(desktop/'data','org.luma.Files.desktop','Files',argv,visible=True,app_ids=['org.luma.Files'])
        entry=install_fixture_entry(desktop/'data','org.luma.OpenProbe.desktop','Document Probe',probe_argv,visible=False,app_ids=['org.luma.OpenProbe'])
        entry.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in entry.read_text().splitlines())+'\nMimeType=text/plain;\n')
        config=desktop/'config';config.mkdir(exist_ok=True);(config/'mimeapps.list').write_text('[Default Applications]\ntext/plain=org.luma.OpenProbe.desktop;\n[Added Associations]\ntext/plain=org.luma.OpenProbe.desktop;\n')
        if args.settings_defaults:
            from default_applications_validation import verify
            verify(desktop,run,home,probe_argv,ev,state,read,check,result,own,remote=remote)
        ui=wait(lambda:read(desktop/'shell-state.json')if read(desktop/'shell-state.json').get('application_service_ready')else None,'directory')
        dock=wait(lambda:next((w for w in state()['windows']if w.get('shell_panel')=='dock'and w['visible']),None),'Dock')
        button=ui['switcher_ui']['buttons']['launcher'];ev('mousemove',round(dock['x']+button['x']+button['width']/2),round(dock['y']+button['y']+button['height']/2),'click',1)
        wait(lambda:read(desktop/'shell-state.json').get('catalog_popup_visible')and read(desktop/'shell-state.json').get('switcher_ui',{}).get('catalog_popup_native_focused'),'catalog popup original native focus');ev('key','ctrl+a');ev('type','--clearmodifiers','Files');wait(lambda:read(desktop/'shell-state.json').get('catalog_query')=='Files','actual Files search')
        entries=read(desktop/'shell-state.json')['filtered_catalog'];index=next(i for i,row in enumerate(entries)if row['desktop_id']=='org.luma.Files.desktop')
        for _ in range(index+1):ev('key','Down')
        ev('key','Return')
        def files():
            value=read(desktop/'files-state.json');own(value.get('worker_pid'));return value
        f=wait(lambda:files()if files().get('rows')and not files().get('busy')and files().get('ui',{}).get('listing')else None,'Files listing',20)
        w=wait(lambda:next((w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible']),None),'Files visible')
        listing=f['ui']['listing'];ev('mousemove',round(w['x']+listing['x']+100),round(w['y']+listing['y']+24))
        if not args.context_menu and not(args.direct_default and args.double_click_default):ev('click',1)
        def chooser():
            value=read(desktop/'shell-state.json').get('content_open',{});own(value.get('worker_pid'));own(value.get('defaults',{}).get('worker_pid'));return value
        def dialog():return next((w for w in state()['windows']if w.get('shell_panel')=='content_dialog'and w['visible']),None)
        if args.direct_default:
            if args.double_click_default:
                if args.remote_input:ev('click',1);time.sleep(.09);ev('click',1)
                else:ev('click','--repeat',2,'--delay',90,1)
            else:ev('key','Return')
        else:
            if args.context_menu:
                ev('click',3)
                def open_with_menu():
                    ui = files().get('ui', {})
                    if not ui.get('contextVisible'):
                        return None
                    return next((item['geometry'] for item in ui['contextEntries']
                                 if item['text'] == 'Open With…' and item['geometry']['enabled']), None)
                box = wait(open_with_menu, 'Open With in the actual row menu')
                offset = w['geometry_offset']
                ev('mousemove', round(w['x'] - offset['x'] + box['x'] + box['width']/2),
                   round(w['y'] - offset['y'] + box['y'] + box['height']/2), 'click', 1)
            else:
                ev('key','ctrl+o')
            c=wait(lambda:chooser()if chooser().get('ui',{}).get('open',{}).get('enabled')and chooser().get('ui',{}).get('request')==chooser().get('request')and not chooser().get('busy')and dialog()else None,'actual content confirmation ready',20)
            assert str(source.as_uri())in c['files'] or str(source)in c['files']
            assert c['handlers'][c['selected']]['desktop_id']=='org.luma.OpenProbe.desktop'
            before=read(desktop/'application-service-state.json');assert not any(v['desktop_id']=='org.luma.OpenProbe.desktop'for v in before['launches'])
            action = 'context Open With' if args.context_menu else 'Ctrl+O'
            check(f'real Files {action} resolves the fixed selected file and shows a NoDisplay handler without executing it',chooser=c)
            d=dialog();b=c['ui']['open'];ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
        def launch():return next((r for r in read(desktop/'application-service-state.json').get('launches',[])if r['desktop_id']=='org.luma.OpenProbe.desktop'and r.get('pid')),None)
        if args.cancel_prepared_default:
            wait(lambda:'content_gesture_plan_mismatch'in files().get('open_message',''),'original unconsumed gesture cannot bind a second plan after real preparation cancellation',15)
            captured=read(run/'cancel-prepared/actual-prepared.json')
            assert captured['reply']['status']=='accepted' and captured['request']['content_source']==captured['reply']['content_source']
            assert launch() is None and not any(row.get('content_source')for row in state()['launch_intents']['recent'])
            result['cancelled_actual_preparation']=captured
            check('actual first Core preparation is cancelled before submission; original Files replays the unconsumed gesture and Core refuses a replacement plan without execution')
            wait(lambda:not chooser().get('request'),'replacement plan refusal settles original File request')
            ev('key','Return')

        def accepted_launch():
            if args.direct_default:assert dialog()is None,'direct default unexpectedly opened a confirmation window'
            return launch()
        launched=wait(accepted_launch,'accepted managed content process',15)
        observed=wait(lambda:read(desktop/'applications'/launched['instance']/'probe.json'),'actual argv')
        if args.direct_default:
            source_binding=next(row['content_source']for row in state()['launch_intents']['recent']if row.get('content_source'))
            assert source_binding['pid']==w['pid']and source_binding['window']==str(w['id'])and source_binding['instance_generation']==w['launch_instance_generation']and source_binding['press']!=source_binding['release']
            result['accepted_content_source']=source_binding
        assert observed['argv']==[str(source)]and observed['pid']==launched['pid']
        wait(lambda:any(row['desktop_id']=='org.luma.OpenProbe.desktop'and row['instance']==launched['instance']and row['identity_source']=='session_launch'and row['mapped_window_ids']for row in state()['applications']),'real native target bound',15)
        check('a real Files activation is accepted directly by Core and the original worker/gate executes the default application'if args.direct_default else'a real Shell Open press is accepted by Core and the original worker/gate executes the selected file in the managed native target',launch=launched,observed=observed)
        wait(lambda:not chooser().get('request'),'original confirmation closes after the actual target maps',8)
        check('the original file request settles after its actual default target maps'if args.direct_default else'the accepted content window maps before its original confirmation is withdrawn')
        if args.replay_default and not args.cancel_prepared_default:
            wait(lambda:any(text in files().get('open_message','')for text in ('receipt_unavailable','gesture_consumed')),'same original File process replay is actually refused',15)
            service=read(desktop/'application-service-state.json')
            assert sum(row['desktop_id']=='org.luma.OpenProbe.desktop'and row.get('pid')is not None for row in service['launches'])==1
            captured=read(run/'source-replay/actual-source.json');assert captured['pid']==w['pid']and captured['request']['activation']==dict(press=source_binding['press'],release=source_binding['release'])
            check('the original Files process replays its original complete selection and consumed receipt pair without new input; Core refuses and no second target process starts',captured=captured,refusal=files()['open_message'])
        def focus_selection(all_files=False):
            w=next(w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible'])
            activate_window_menu(control, desktop, w['id'], ev)
            wait(lambda: files().get('ui', {}).get('nativeFocused'), 'actual Files focus before selecting contents')
            f=files();listing=f['ui']['listing']
            ev('mousemove',round(w['x']+listing['x']+100),round(w['y']+listing['y']+24),'click',1)
            if all_files:ev('key','ctrl+a')
            ev('key','ctrl+o')
            return wait(lambda:chooser()if chooser().get('request')and chooser().get('ui',{}).get('open',{}).get('enabled')and chooser().get('ui',{}).get('request')==chooser().get('request')and not chooser().get('busy')and dialog()else None,'next actual content confirmation',15)
        def click_dialog(name):
            c=chooser();d=dialog();b=c['ui'][name]
            ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
        def launches():return [row for row in read(desktop/'application-service-state.json').get('launches',[])if row['desktop_id']=='org.luma.OpenProbe.desktop']
        c=focus_selection();click_dialog('cancel');wait(lambda:not chooser().get('request'),'actual Cancel closes')
        assert len(launches())==1
        check('actual Cancel withdraws the fixed request without another application launch')
        c=focus_selection();source.write_text('changed while the application confirmation is visible')
        click_dialog('open')
        failed=wait(lambda:next((row for row in launches()if row['instance']!=launched['instance']and row['execution_state']=='exec_failed'),None),'changed source refused by actual worker gate',15)
        assert not(desktop/'applications'/failed['instance']/'probe.json').exists()
        wait(lambda:'changed before execution'in chooser().get('message',''),'visible content change failure')
        check('source changes after the actual dialog opens refuse target execution and show the original gate error',failed=failed)
        click_dialog('cancel');wait(lambda:not chooser().get('request'),'failed request cancelled')
        second=fixture/'02-second.txt';second.write_text('second original')
        raw_name=os.fsencode(fixture)+b'/raw-\xff.txt';fd=os.open(raw_name,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw original');os.close(fd)
        wait(lambda:len(files().get('rows',[]))==3 and not files().get('busy'),'three actual watched files')
        c=focus_selection(True);assert len(c['files'].splitlines())==3
        capture(session['display'],session['xauthority'],run/'chooser.png',session['host_window'])
        alternate=install_fixture_entry(desktop/'data','org.luma.AlternateProbe.desktop','Alternate Probe',probe_argv,visible=False,app_ids=['org.luma.OpenProbe'])
        alternate.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in alternate.read_text().splitlines())+'\nMimeType=text/plain;\n')
        # Reopen so the actual MIME lookup includes the newly installed handler.
        click_dialog('cancel');wait(lambda:not chooser().get('request'),'original multi selection cancelled')
        c=focus_selection(True)
        alternative=next(i for i,row in enumerate(c['handlers'])if row['desktop_id']=='org.luma.AlternateProbe.desktop')
        d=dialog();b=wait(lambda:next((row for row in chooser()['ui'].get('handlers',[])if row['index']==alternative),None),'actual alternative row')
        ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
        wait(lambda:chooser().get('selected')==alternative and not chooser().get('busy')and chooser()['handlers'][alternative].get('entry_fingerprint'),'selected alternative frozen')
        if args.default_applications:
            count_before=len(read(desktop/'application-service-state.json')['launches'])
            prefs=config/'mimeapps.list';old_preferences=prefs.read_bytes()
            wait(lambda:chooser().get('ui',{}).get('defaults',{}).get('enabled'),'actual Set as Default enabled')
            click_dialog('defaults')
            wait(lambda:chooser().get('defaults',{}).get('message')=='Default application saved.'and not chooser().get('busy'),'actual preference save reply',15)
            capture(session['display'],session['xauthority'],run/'default-saved.png',session['host_window'])
            assert len(read(desktop/'application-service-state.json')['launches'])==count_before
            from mime_preferences import parse
            saved=parse(prefs.read_bytes());assert saved.get('Default Applications','text/plain').startswith('org.luma.AlternateProbe.desktop;')
            assert saved.get('Added Associations','text/plain').startswith('org.luma.AlternateProbe.desktop;')
            check('real Set as Default saves the chosen MIME default and association without spawning an application',preferences=prefs.read_text(),previous=old_preferences.decode())
            click_dialog('cancel');wait(lambda:not chooser().get('request'),'saved chooser closes')
            c=focus_selection(True)
            assert c['handlers'][c['selected']]['desktop_id']=='org.luma.AlternateProbe.desktop'and c['handlers'][c['selected']]['default']
            check('a fresh actual lookup selects the persisted default after reopening the original Files selection')
            # Change the original file outside the chooser, then attempt the
            # other application's default using the old displayed snapshot.
            primary=next(i for i,row in enumerate(c['handlers'])if row['desktop_id']=='org.luma.OpenProbe.desktop')
            d=dialog();b=wait(lambda:next((row for row in chooser()['ui'].get('handlers',[])if row['index']==primary),None),'original app row')
            ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
            wait(lambda:chooser().get('selected')==primary and not chooser().get('busy')and chooser().get('ui',{}).get('defaults',{}).get('enabled'),'other app ready for default change')
            prefs.write_bytes(prefs.read_bytes()+b'# external preference edit\n');externally_edited=prefs.read_bytes()
            click_dialog('defaults')
            wait(lambda:'changed since'in chooser().get('defaults',{}).get('message',''),'actual stale preference error',15)
            assert prefs.read_bytes()==externally_edited
            check('an actual external MIME configuration edit refuses stale Set as Default and keeps the external bytes')
            click_dialog('cancel');wait(lambda:not chooser().get('request'),'conflicting chooser closes')
            c=focus_selection(True);assert c['handlers'][c['selected']]['desktop_id']=='org.luma.AlternateProbe.desktop'
        old_instances={row['instance']for row in read(desktop/'application-service-state.json')['launches']};click_dialog('open')
        multiple=wait(lambda:next((row for row in read(desktop/'application-service-state.json')['launches']if row['desktop_id']=='org.luma.AlternateProbe.desktop'and row['instance']not in old_instances and row.get('pid')),None),'separate actual multiple document instance',15)
        observed=wait(lambda:read(desktop/'applications'/multiple['instance']/'probe.json'),'multiple literal argv')
        expected=[str(second),str(source),os.fsdecode(raw_name)]
        assert observed['argv']==expected and observed['pid']==multiple['pid']
        assert multiple['instance']!=launched['instance']
        wait(lambda:not chooser().get('request'),'multi confirmation closes after map',10)
        check('multi-selection keeps literal Unicode and raw-byte argv in a distinct managed instance while the earlier application remains live',observed=observed,instance=multiple['instance'])
        # Crash only this supervisor's current Shell, retaining the same Files.
        c=focus_selection(True)
        original_files=next(row for row in read(desktop/'application-service-state.json')['launches']if row['desktop_id']=='org.luma.Files.desktop')
        old_shell=read(desktop/'session.json')['shell_pid'];before_shell=_transport.identity(old_shell);assert before_shell
        fd=os.pidfd_open(old_shell)
        try:
            assert _transport.identity(old_shell)['start_ticks']==before_shell['start_ticks']
            signal.pidfd_send_signal(fd,signal.SIGKILL)
        finally:os.close(fd)
        ready_session, roots, ui, generation = wait(
            lambda: presented_shell(control, desktop, previous=old_shell),
            'replacement Shell has its own registered and presented panels', 20)
        new_shell = ready_session['shell_pid']
        assert not ui.get('content_open', {}).get('request')
        result['replacement_ready'] = dict(pid=new_shell, generation=generation, ready_ns=ready_session['shell_ready_ns'],
                                          dock=roots['dock']['id'], menu_bar=roots['menu_bar']['id'])
        assert _transport.identity(new_shell)and _transport.identity(original_files['pid'])['start_ticks']==original_files['start_ticks']
        c=focus_selection(True)
        if args.default_applications:assert c['handlers'][c['selected']]['desktop_id']=='org.luma.AlternateProbe.desktop'and c['handlers'][c['selected']]['default']
        click_dialog('cancel');wait(lambda:not chooser().get('request'),'new Shell chooser can cancel')
        check('actual Shell SIGKILL withdraws the original request and its replacement reclaims the stale endpoint while the original Files stays alive',old_shell=old_shell,new_shell=new_shell)
        w=next(w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible'])
        activate_window_menu(control, desktop, w['id'], ev)
        wait(lambda: files().get('ui', {}).get('nativeFocused'), 'actual Files focus before Ctrl+Q')
        ev('key','ctrl+q')
        wait(lambda:any(row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==original_files['pid']and row.get('exit_code')==0 for row in read(desktop/'application-service-state.json')['launches']),'Files normal exit',15)
        for target in sorted([w for w in state()['windows']if w['app_id']=='org.luma.OpenProbe'and w['visible']],key=lambda row:row['id'],reverse=True):
            ev('mousemove',target['x']+30,target['y']+40,'click',1);ev('key','ctrl+q')
            wait(lambda:not any(w['id']==target['id']and w['mapped']for w in state()['windows']),'actual target normal close',10)
        check('original Files and both original managed content targets close using real Ctrl+Q')
        result['final_core']=control.state();capture(session['display'],session['xauthority'],run/'final.png',session['host_window']);result['passed']=True
    except BaseException:
        result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
        if session:result['failure_shell']=read(desktop/'shell-state.json');result['failure_service']=read(desktop/'application-service-state.json')
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as error:result['capture_error']=str(error)
    finally:
        if session:
            for row in read(desktop/'application-service-state.json').get('launches',[]):own(row.get('pid'))
            for key,pid in read(desktop/'session.json').items():
                if key.endswith('_pid')and type(pid)is int:own(pid)
        if remote and remote.socket:result['remote_terminal']=remote.close(control)
        if control:control.close()
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            out,err=process.communicate(timeout=30);(run/'launcher.log').write_bytes(out+err);result['supervisor_exit']=process.returncode
        if session:result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()
        result['owned_processes']=owned;result['owned_retired']=all(not(value:=_transport.identity(pid))or value['start_ticks']!=before['start_ticks']for pid,before in owned.items())
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']};result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==v['start_ticks']for pid,v in result['references'].items());result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in sources)
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','sources_unchanged','owned_retired'));(run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
