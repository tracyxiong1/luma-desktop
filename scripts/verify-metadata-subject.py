#!/usr/bin/env python3
"""Check ordinary-peer application metadata mutations against the session worker."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_launch import launch_fifo_fixture

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',action='store_true',help='collect the old failure and recovery; security failures remain false')
    args=parser.parse_args()
    run=ROOT/'.local/verification'/f'metadata-subject-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources=[Path(__file__),*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
        *sorted((ROOT/'shell').glob('*.py')),ROOT/'shell/Shell.qml',
        *[ROOT/'scripts'/name for name in ('application_model.py','application_service.py','run-session.py',
        'run-session.sh','control_client.py','validation.py','validation_dock.py','validation_launch.py','capture.py')],
        ROOT/'tests/clients/stdin_fixture.py',ROOT/'tests/clients/modal_protocol.c']
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='actual ordinary control peer versus session-owned application metadata',baseline=args.baseline,
        checks=[],source_sha256={str(p.relative_to(ROOT)):sha(p)for p in sources})
    process=session=pidfd=timer=fixture=None
    try:
        process=subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--with-demo','--with-gtk','--output-dir',str(run)],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return(run/'session.json').exists()
        wait(ready,'private session',40);session=json.loads((run/'session.json').read_text())
        result['compositor_build']=session['compositor_build']
        result['running_core_sha256']=sha(Path('/proc',str(session['compositor_pid']),'exe'))
        assert result['running_core_sha256']==session['compositor_build']['sha256']
        def diagnostic():return json.loads((run/'shell-state.json').read_text())
        def ev(*values):
            with(run/'input.jsonl').open('a')as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=values))+'\n')
            subprocess.run(['xdotool',*map(str,values)],check=True,capture_output=True,
                env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']))
        with ControlClient(session['runtime'])as control:
            def state():return control.state()['state']
            def window(title):return next((w for w in state()['windows']if w['title']==title and w['mapped']),None)
            note=wait(lambda:window('Luma Notes'),'original Notes');gtk=wait(lambda:window('Luma GTK Probe'),'original GTK')
            def app(w):
                current=state()
                target=next(item for item in current['windows']if item['id']==w['id'])
                return next(a for a in current['applications']if a['id']==target['application'])
            wait(lambda:app(note)['identity_source']=='session_launch'and app(gtk)['identity_source']=='session_launch','both legitimate launch identities')
            before=state();note_app=app(note);gtk_app=app(gtk)
            assert note_app['id']!=gtk_app['id']
            result['before']=before
            supervisor=session['session_pid'];info=Path('/proc',str(supervisor),'stat').read_text();ticks=info.rsplit(') ',1)[1].split()[19]
            cmd=Path('/proc',str(supervisor),'cmdline').read_bytes().split(b'\0');assert str(run).encode()in cmd
            pidfd=os.pidfd_open(supervisor)
            fired=threading.Event()
            def resume():
                fired.set();signal.pidfd_send_signal(pidfd,signal.SIGCONT)
            timer=threading.Timer(15,resume);timer.start()
            signal.pidfd_send_signal(pidfd,signal.SIGSTOP)
            wait(lambda:'\nState:\tT'in Path('/proc',str(supervisor),'status').read_text(),'own coordinator actually stopped for deterministic observation')
            payload=dict(window=gtk['id'],pid=gtk['pid'],app_id=gtk['app_id'],backend=gtk['backend'],
                desktop_id=note_app['desktop_id'],instance=note_app['instance'],name=note_app['name'])
            bind=control.request('bind_application',**payload)
            bound=state();bound_gtk=next(w for w in bound['windows']if w['id']==gtk['id'])
            bind_safe=bind['status']=='rejected'and bound_gtk['application']==gtk_app['id']
            result['checks'].append(dict(name='ordinary peer cannot replace actual GTK launch identity',passed=bind_safe))
            if args.baseline:
                assert bind['status']=='accepted'and bound_gtk['application']==note_app['id']
                wait(lambda:any(set(row['window_ids'])>={note['id'],gtk['id']}for row in diagnostic()['dock_applications']),'actual Shell receives forged merged group')
            else:assert bind_safe and bind['reason']=='worker_peer_mismatch',bind
            capture(session['display'],session['xauthority'],run/'after-ordinary-bind.png',session['host_window'])
            result['ordinary_bind']=dict(payload=payload,reply=bind,state=bound,shell=diagnostic())
            unbind=control.request('unbind_application',window=note['id'],worker_generation='1')
            unbound=state();after_note=next(w for w in unbound['windows']if w['id']==note['id'])
            unbind_safe=unbind['status']=='rejected'and after_note['application']==note_app['id']
            result['checks'].append(dict(name='ordinary peer cannot revoke session metadata using guessed worker generation',passed=unbind_safe))
            if args.baseline:assert unbind['status']=='accepted'and next(a for a in unbound['applications']if a['id']==after_note['application'])['identity_source']=='window'
            else:assert unbind_safe and unbind['reason']=='worker_peer_mismatch',unbind
            result['ordinary_unbind']=dict(reply=unbind,state=unbound)
            assert not fired.is_set()and Path('/proc',str(supervisor),'stat').read_text().rsplit(') ',1)[1].split()[19]==ticks
            timer.cancel();timer.join();timer=None
            signal.pidfd_send_signal(pidfd,signal.SIGCONT);os.close(pidfd);pidfd=None
            wait(lambda:app(note)['desktop_id']==note_app['desktop_id']and app(note)['instance']==note_app['instance']
                and app(gtk)['desktop_id']==gtk_app['desktop_id']and app(gtk)['instance']==gtk_app['instance'],'legitimate coordinator restores original identities')
            result['after_recovery']=state()
            ev('windowfocus','--sync',session['host_window'])
            wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            activate_window_menu(control,run,note['id'],ev)
            w=window('Luma Notes');ev('mousemove',w['x']+100,w['y']+180,'click',1,'type','--clearmodifiers','metadata-note-live')
            wait(lambda:(run/'input.txt').read_text()=='metadata-note-live','original Notes real input')
            activate_window_menu(control,run,gtk['id'],ev)
            w=window('Luma GTK Probe');box=json.loads((run/'gtk-geometry.json').read_text())['entry']
            ev('mousemove',w['x']-w['geometry_offset']['x']+box[0]+box[2]//2,w['y']-w['geometry_offset']['y']+box[1]+box[3]//2,'click',1)
            ev('type','--clearmodifiers','metadata-gtk-live')
            wait(lambda:json.loads((run/'gtk-state.json').read_text())['text']=='metadata-gtk-live','original GTK real input')
            result['checks'].append(dict(name='legitimate service metadata and real original editors recover',passed=True))
            if not args.baseline:
                build=ROOT/'.local'/('build-'+run.name);build.mkdir()
                scanner=ROOT/'.local/sysroot/usr/bin/wayland-scanner'
                for name,relative in [('xdg-shell','xdg-shell/xdg-shell.xml'),('xdg-dialog','xdg-dialog/xdg-dialog-v1.xml')]:
                    protocol=ROOT/'.local/qt-sdk/share/qt6/wayland/protocols'/relative
                    sources.append(protocol);result['source_sha256'][str(protocol.relative_to(ROOT))]=sha(protocol)
                    for mode,suffix in [('client-header','-client.h'),('private-code','.c')]:
                        subprocess.run([str(scanner),mode,str(protocol),str(build/(name+suffix))],check=True)
                binary=build/'protocol'
                subprocess.run(['cc','-std=c11','-O2','-Wall','-Wextra','-Werror','-I'+str(ROOT/'.local/sysroot/usr/include'),'-I'+str(build),
                    str(ROOT/'tests/clients/modal_protocol.c'),str(build/'xdg-shell.c'),str(build/'xdg-dialog.c'),'-l:libwayland-client.so.0','-o',str(binary)],check=True)
                result['client_sha256']=sha(binary)
                fixture=launch_fifo_fixture(control,session,run,ev,desktop_id='org.luma.MetadataProbe.desktop',name='Metadata Probe',
                    argv=[binary],app_ids=['org.luma.ModalProtocol'],environment={'LUMA_MODAL_PROTOCOL_LOG':str(run/'protocol.json')})
                group=fixture.wait_for_claims(control)
                original=next(w for w in state()['windows']if w['pid']==fixture.pid)
                fixture.stdin.write(b'appid 0 org.luma.UnregisteredHint\n');fixture.stdin.flush()
                def unclaimed():
                    current=state();w=next(w for w in current['windows']if w['id']==original['id'])
                    a=next(a for a in current['applications']if a['id']==w['application'])
                    return dict(window=w,application=a)if w['app_id']=='org.luma.UnregisteredHint'and a['identity_source']=='window'else None
                withdrawn=wait(unclaimed,'real client hint change removes its old presentation claim')
                def cleanup_reply():
                    entries=[json.loads(line)for line in(run/'application-authority.jsonl').read_text().splitlines()]
                    return next((entry for entry in entries if entry['command']=='unbind_application'and entry.get('request',{}).get('window')==original['id']and entry.get('reply',{}).get('status')=='accepted'),None)
                cleaned=wait(cleanup_reply,'actual worker idempotent cleanup acknowledged')
                fixture.stdin.write(b'appid 0 org.luma.ModalProtocol\n');fixture.stdin.flush()
                restored=fixture.wait_for_claims(control)
                assert original['id']in restored['window_ids']and original['pid']==fixture.pid
                result['hint_lifecycle']=dict(launch=fixture.launch,original=original,initial_group=group,withdrawn=withdrawn,cleanup_reply=cleaned,restored_group=restored)
                result['checks'].append(dict(name='worker cleanup survives already-invalidated claim and rebinds original client hint',passed=True))
            result['preconditions_established']=True
            result['passed']=all(c['passed']for c in result['checks'])
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
    finally:
        if fixture:
            if fixture.poll()is None:fixture.terminate()
            fixture.wait(timeout=10);fixture.close()
        if timer:timer.cancel();timer.join()
        if pidfd is not None:
            try:signal.pidfd_send_signal(pidfd,signal.SIGCONT)
            except ProcessLookupError:pass
            os.close(pidfd)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit']=process.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])+([fixture.pid]if fixture else[])
            result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)
            n=session['display'][1:].split('.')[0];result['cleanup'] &= not Path('/tmp/.X11-unix/X'+n).exists()and not Path('/tmp/.X'+n+'-lock').exists()
            result['checks'].append(dict(name='owned coordinator processes runtime and display cleanup',passed=result['cleanup']))
        result['sources_unchanged']=all(sha(p)==result['source_sha256'][str(p.relative_to(ROOT))]for p in sources)
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
