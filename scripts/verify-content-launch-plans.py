#!/usr/bin/env python3
"""Real Core content-plan reservation and rejection before user acceptance."""
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid

from application_model import install_fixture_entry
from application_content import FIELDS,current_identity
from control_client import ControlClient
from validation import wait
from validation_remote import _transport

ROOT=Path(__file__).resolve().parents[1]


def main():
    run=ROOT/'.local/verification'/f'content-launch-plans-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True,mode=0o700)
    desktop=run/'desktop';home=run/'home';home.mkdir();source=home/'literal 中文.txt';source.write_text('original source')
    raw=os.fsencode(home)+b'/raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw source');os.close(fd);raw=Path(os.fsdecode(raw))
    probe=run/'probe.py';probe.write_text('import json,os,signal\nfrom pathlib import Path\np=Path(os.environ["LUMA_APPLICATION_STATE_DIR"])/"probe.json"\np.write_text(json.dumps(dict(pid=os.getpid(),argv=__import__("sys").argv[1:])))\nsignal.pause()\n')
    paths=[Path(__file__),*[ROOT/'scripts'/n for n in ('application_content.py','application_service.py','application_journal.py','application_exec_gate.py','desktop_catalog.py','application_model.py','run-session.py','control_client.py')],ROOT/'shell/main.py',ROOT/'shell/Shell.qml']
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(scope='real Shell input for an ordinary launch, real Core prepared content plans without acceptance, actual duplicate/conflict and commit rejection; not accepted document execution',checks=[],replies=[],sources={str(p.relative_to(ROOT)):sha(p)for p in paths},references=_transport.reference_processes(),gpu_validation=False)
    launcher=None;session=None;peer=None;reader=None
    def read(path):return json.loads(path.read_text())if path.exists()else{}
    def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    def content(paths):return dict(version=1,sources=[dict(uri=p.as_uri(),identity=dict(zip(FIELDS,current_identity(p.lstat()))),target_identity=dict(zip(FIELDS,current_identity(p.stat()))))for p in paths])
    try:
        launcher=subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--output-dir',str(desktop)],env=dict(os.environ,HOME=str(home)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if launcher.poll()is not None:raise RuntimeError(launcher.communicate())
            return (desktop/'session.json').exists()
        wait(ready,'private content plan session',40);session=read(desktop/'session.json');result['core']=session['compositor_build'];result['qt']=session['qt_build']
        identifier='org.luma.ContentProbe.desktop'
        path=install_fixture_entry(desktop/'data',identifier,'Content Probe',[sys.executable,str(probe)],visible=True)
        path.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in path.read_text().splitlines())+'\nPath='+str(home)+'\nMimeType=text/plain;\n')
        with ControlClient(session['runtime'])as control:
            def state():return control.state()['state']
            def ev(*args):
                with(run/'input.jsonl').open('a')as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),arguments=args))+'\n')
                subprocess.run(['xdotool',*map(str,args)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
            ev('windowfocus','--sync',session['host_window'])
            ui=wait(lambda:read(desktop/'shell-state.json')if read(desktop/'shell-state.json').get('application_service_ready')else None,'actual directory ready')
            dock=wait(lambda:next((w for w in state()['windows']if w['role']=='shell'and w['visible']),None),'actual Dock frame')
            button=ui['switcher_ui']['buttons']['launcher'];ev('mousemove',round(dock['x']+button['x']+button['width']/2),round(dock['y']+button['y']+button['height']/2),'click',1)
            wait(lambda:read(desktop/'shell-state.json').get('catalog_popup_visible'),'real catalog popup');ev('type','--clearmodifiers','Content Probe')
            wait(lambda:any(row['desktop_id']==identifier for row in read(desktop/'shell-state.json').get('filtered_catalog',[])),'installed content probe in actual catalog')
            ev('key','Down');ev('key','Return')
            def original():return next((v for v in read(desktop/'application-service-state.json').get('launches',[])if v['desktop_id']==identifier and v.get('pid')),None)
            launched=wait(original,'original normal launch accepted and spawned',20)
            received=wait(lambda:read(desktop/'applications'/launched['instance']/'probe.json'),'actual managed probe execution')
            assert received['argv']==[] and received['pid']==launched['pid'];result['normal_launch']=launched;result['normal_probe']=received
            check('an actual trusted Shell catalog press launches one ordinary managed process through the existing Core and exec gate')
            peer=socket.socket(socket.AF_UNIX);peer.settimeout(10);peer.connect(str(Path(session['runtime'])/'applications.sock'));reader=peer.makefile('rb');sequence=0
            def request(command,**values):
                nonlocal sequence
                sequence+=1;peer.sendall((json.dumps(dict(command=command,id=sequence,**values),ensure_ascii=True)+'\n').encode())
                while True:
                    value=json.loads(reader.readline())
                    if value.get('event')=='reply'and value.get('id')==sequence:
                        result['replies'].append(dict(command=command,reply=value));return value
            hello=request('hello',version=1,token=(Path(session['runtime'])/'control.token').read_text());assert hello['status']=='accepted'
            epoch=hello['epoch'];core_epoch=control.state()['epoch'];generation=read(desktop/'shell-state.json')['dock_actions']['shell_generation']
            payload=content([source,raw]);description=request('describe_content',epoch=epoch,desktop_id=identifier,content=payload)
            assert description['status']=='accepted'and description['mode']=='new'
            action=uuid.uuid4().hex;fields=dict(epoch=epoch,request_id=action,core_epoch=core_epoch,shell_generation=generation,desktop_id=identifier,expected_entry_fingerprint=description['entry_fingerprint'],content=payload)
            prepared=request('prepare_launch',**fields);assert prepared['status']=='accepted'and prepared['mode']=='new'and prepared['instance']!=launched['instance']
            assert prepared['content_fingerprint']==description['content_fingerprint']
            check('real Core reserves a new instance for document content even while the same application already has a live managed process')
            duplicate=request('prepare_launch',**fields);assert duplicate==dict(prepared,id=duplicate['id'])
            changed=dict(fields,content=content([source]));changed.pop('expected_entry_fingerprint');conflict=request('prepare_launch',**changed);assert conflict['status']=='rejected'and'content conflicts'in conflict['reason']
            omitted=dict(fields);omitted.pop('content');omitted.pop('expected_entry_fingerprint')
            conflict=request('prepare_launch',**omitted);assert conflict['status']=='rejected'and'content conflicts'in conflict['reason']
            check('the same original action returns its prepared plan once and a changed URI selection cannot relabel that plan')
            rejected=request('commit_launch',epoch=epoch,plan_id=prepared['plan_id'],worker_generation=prepared['worker_generation'],instance=prepared['instance'],launch_id='9999')
            assert rejected['status']=='rejected'
            journal=desktop/'application-authority/launch-journal.sqlite3'
            assert journal.is_file()
            with sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True)as db:
                db.row_factory=sqlite3.Row
                reserved=dict(db.execute('SELECT * FROM plans WHERE plan_id=?',(prepared['plan_id'],)).fetchone())
                instance=dict(db.execute('SELECT * FROM instances WHERE instance=?',(prepared['instance'],)).fetchone())
                assert reserved['phase']=='prepared' and reserved['launch_id'] is None and reserved['claim_id'] is None
                assert reserved['entry_fingerprint']==description['entry_fingerprint']
                assert instance['spawn_attempted']==0 and instance['pid'] is None
                result['unaccepted_journal']=dict(plan=reserved,instance=instance)
            assert len(read(desktop/'application-service-state.json')['launches'])==1
            check('a real prepared content plan without Core user acceptance cannot commit or create a second application process')
            hidden=install_fixture_entry(desktop/'data','org.luma.HiddenContent.desktop','Hidden content',[sys.executable,str(probe)],visible=False)
            hidden.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in hidden.read_text().splitlines())+'\nPath='+str(home)+'\nMimeType=text/plain;\n')
            value=request('describe_content',epoch=epoch,desktop_id='org.luma.HiddenContent.desktop',content=payload)
            assert value['status']=='accepted';assert not any(v['desktop_id']=='org.luma.HiddenContent.desktop'for v in read(desktop/'application-service-state.json')['catalog'])
            check('NoDisplay content handlers can be described without adding them to the normal application launcher')
            original_entry=path.read_bytes()
            try:
                path.write_bytes(original_entry.replace(b' %F',b' --changed-command %F'))
                stale=dict(fields,request_id=uuid.uuid4().hex)
                value=request('prepare_launch',**stale)
                assert value['status']=='rejected'and'entry changed'in value['reason']
                fresh=request('describe_content',epoch=epoch,desktop_id=identifier,content=payload)
                assert fresh['entry_fingerprint']!=description['entry_fingerprint']
                with sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True)as db:
                    assert db.execute('SELECT count(*) FROM plans WHERE action_id=?',(stale['request_id'],)).fetchone()[0]==0
                check('a changed application command cannot reserve a plan using the earlier described content fingerprint')
            finally:path.write_bytes(original_entry)
            result['final_core']=control.state();result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        if reader:reader.close()
        if peer:peer.close()
        if launcher:
            if launcher.poll()is None:os.kill(session['session_pid']if session else launcher.pid,signal.SIGTERM)
            out,err=launcher.communicate(timeout=25);(run/'launcher.log').write_bytes(out+err);result['supervisor_exit']=launcher.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+([result['normal_launch']['pid']]if'normal_launch'in result else[])
            result['cleanup']=launcher.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']};result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==v['start_ticks']for pid,v in result['references'].items());result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in paths)
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','sources_unchanged'));(run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
