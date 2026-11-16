#!/usr/bin/env python3
"""Real queued input metadata after original client surface destruction."""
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
from validation_remote import RemoteInput,_transport
from capture import capture
from qt_runtime import BUILD_INPUTS

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--remote-input',action='store_true');parser.add_argument('--recreate-surface',action='store_true');args=parser.parse_args()
    run=ROOT/'.local/verification'/f'receipt-surface-retirement-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    desktop=run/'desktop';home=run/'home';home.mkdir();fixture=home/'Documents';fixture.mkdir();source=fixture/'literal 中文.txt';source.write_text('original content')
    hook_source=ROOT/'tests/fixtures/receipt-surface-retirement.py'
    sources=[Path(__file__),hook_source,*[p for folder in ('shell','files')for p in (ROOT/folder).glob('*')if p.is_file()],*[ROOT/'scripts'/n for n in ('application_content.py','application_service.py','application_exec_gate.py','application_journal.py','content_open_worker.py','content_handlers.py','mime_preferences.py','mime_preferences_worker.py','mime_associations.py','desktop_catalog.py','run-session.py')],ROOT/'crates/luma-compositor/src/control.rs',ROOT/'crates/luma-compositor/src/window_layout.rs']
    sources=list(dict.fromkeys([*sources,*(ROOT/name for name in BUILD_INPUTS),*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]))
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(remote=args.remote_input,scope='actual original Core receipts queued before the original Files client destroys its own wl_surface; real libwayland dispatch, no fabricated receipt or callback',checks=[],sources={str(p.relative_to(ROOT)):sha(p)for p in sources},references=_transport.reference_processes(),gpu_validation=False)
    process=None;session=None;control=None;stopped=None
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
    gate=run/'retire-gate';gate.mkdir();module=gate/'sitecustomize.py'
    module.write_text(hook_source.read_text().replace('GATE',repr(str(gate))).replace('RECREATE',repr(args.recreate_surface)))
    result['private_sources']={str(module.relative_to(ROOT)):sha(module)}
    try:
        flags=['--with-remote']if args.remote_input else[]
        launch_env=dict(os.environ,HOME=str(home))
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
        argv.insert(1,'PYTHONPATH='+str(gate))
        argv.insert(1,'LUMA_FILES_STATE_LOG='+str(desktop/'files-state.json'));argv.extend(['--directory',str(fixture)])
        install_fixture_entry(desktop/'data','org.luma.Files.desktop','Files',argv,visible=True,app_ids=['org.luma.Files'])
        ui=wait(lambda:read(desktop/'shell-state.json')if read(desktop/'shell-state.json').get('application_service_ready')else None,'directory')
        dock=wait(lambda:next((w for w in state()['windows']if w.get('shell_panel')=='dock'and w['visible']),None),'Dock')
        button=ui['switcher_ui']['buttons']['launcher'];ev('mousemove',round(dock['x']+button['x']+button['width']/2),round(dock['y']+button['y']+button['height']/2),'click',1)
        wait(lambda:read(desktop/'shell-state.json').get('catalog_popup_visible')and read(desktop/'shell-state.json').get('switcher_ui',{}).get('catalog_popup_native_focused'),'catalog popup original native focus');ev('type','--clearmodifiers','Files');wait(lambda:read(desktop/'shell-state.json').get('catalog_query')=='Files','actual Files search')
        entries=read(desktop/'shell-state.json')['filtered_catalog'];index=next(i for i,row in enumerate(entries)if row['desktop_id']=='org.luma.Files.desktop')
        for _ in range(index+1):ev('key','Down')
        ev('key','Return')
        def files():
            value=read(desktop/'files-state.json');own(value.get('worker_pid'));return value
        f=wait(lambda:files()if files().get('rows')and not files().get('busy')and files().get('ui',{}).get('listing')else None,'Files listing',20)
        w=wait(lambda:next((w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible']),None),'Files visible')
        listing=f['ui']['listing'];ev('mousemove',round(w['x']+listing['x']+100),round(w['y']+listing['y']+24))
        (gate/'arm').touch()
        held=wait(lambda:read(gate/'held.json'),'actual original Files GUI stops before dispatch',10)
        assert held['pid']==w['pid'] and _transport.identity(held['pid'])
        original=_transport.identity(held['pid']);stopped=original;result['original_window']=w;result['held']=held
        before=control.request('metrics')['shell_input']['issued']
        if args.remote_input:ev('click',1);time.sleep(.09);ev('click',1)
        else:ev('click','--repeat',2,'--delay',90,1)
        issued=wait(lambda:(d if (d:=control.request('metrics'))['shell_input']['issued']>=before+4 else None),'four actual receipts delivered to original live Files while its GUI is stopped',5)
        assert not (gate/'destroyed.json').exists() and any(row['id']==w['id']and row['mapped']for row in state()['windows'])
        result['actual_issued']=issued
        assert _transport.identity(held['pid'])['start_ticks']==original['start_ticks']
        os.kill(held['pid'],signal.SIGCONT);stopped=None
        destroyed=wait(lambda:read(gate/'destroyed.json'),'original Files destroys its own surface before default queue resumes',5)
        result['actual_proxy_destroyed']=destroyed
        def completed_or_exited():
            value=read(gate/'completed.json')
            service=read(desktop/'application-service-state.json')
            launch=next((row for row in service.get('launches',[])if row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==held['pid']),{})
            return (value,launch)if value or launch.get('exit_code')is not None else None
        value,launch=wait(completed_or_exited,'actual late queue result or original process exit',10)
        result['retirement_diagnostics']=value;result['original_file_exit']=launch
        if value:
            diag=value['input'];trace=diag['trace'][len(held['input']['trace']):]
            metadata=[row for row in trace if row.get('stage')=='metadata']
            result['late_metadata']=metadata
            assert len(metadata)>=4 and all(row['receipt']=='0'for row in metadata),metadata
            assert not diag['disabled']
            if args.recreate_surface:
                fresh=wait(lambda:next((row for row in state()['windows']if row.get('pid')==held['pid']and row.get('app_id')=='org.luma.Files'and row['id']!=w['id']and row['visible']and row['mapped']and row.get('buffer')),None),'same original Files process recreates a distinct actual Core window',8)
                assert not any(row['id']==w['id']for row in state()['windows'])
                result['recreated_window']=fresh
                check('original surface retirement rejects all old metadata and the same Files process recreates a distinct mapped window without inheriting receipts')
                ev('mousemove',round(fresh['x']+listing['x']+100),round(fresh['y']+listing['y']+24),'click',1)
                (gate/'fresh-arm').touch()
                fresh_value=wait(lambda:read(gate/'fresh-completed.json'),'new original input is actually matched on recreated surface',8)
                fresh_metadata=[row for row in fresh_value['input']['trace'][len(diag['trace']):]if row.get('stage')=='metadata']
                assert len(fresh_metadata)>=2 and all(int(row['receipt'])>0 for row in fresh_metadata),fresh_metadata
                assert fresh_value['input']['matched']>diag['matched']and not fresh_value['input']['disabled']
                result['fresh_input_diagnostics']=fresh_value;result['fresh_metadata']=fresh_metadata
                ev('key','ctrl+q')
            wait(lambda:any(row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==held['pid']and row.get('exit_code')==0 for row in read(desktop/'application-service-state.json')['launches']),'original Files exits zero after rejecting late metadata',5)
            assert not any(row['desktop_id']=='org.luma.OpenProbe.desktop'and row.get('pid')for row in read(desktop/'application-service-state.json')['launches'])
            check('actual original Core receipts precede local surface destruction; late dispatch is rejected and original Files exits zero after fresh input'if args.recreate_surface else'actual original Core receipts precede local surface destruction; real libwayland late dispatch is rejected without inherited authority and original Files exits zero')
            result['passed']=True
        else:
            assert launch.get('exit_code')==-11,launch
            result['baseline_crash_reproduced']=True
            result['passed']=False
            result['checks'].append(dict(name='late metadata after actual local surface destruction must not crash Files',passed=False))
    except BaseException:
        result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
        if session:result['failure_shell']=read(desktop/'shell-state.json');result['failure_service']=read(desktop/'application-service-state.json')
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as error:result['capture_error']=str(error)
    finally:
        if stopped and (current:=_transport.identity(stopped['pid']))and current['start_ticks']==stopped['start_ticks']:
            os.kill(stopped['pid'],signal.SIGCONT)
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
