#!/usr/bin/env python3
"""Real Qt Quick fill/fullscreen controls, buffer/geometry transactions and recovery."""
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
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input',action='store_true')
    args=parser.parse_args()
    run = ROOT/'.local/verification'/f"window-layout-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope':'native Qt Quick fill/fullscreen, software winit; no GPU acceptance','checks':[]}
    files=[Path(__file__),ROOT/'shell/Probe.qml',*sorted((ROOT/'shell').glob('*.py')),ROOT/'shell/Shell.qml',
           ROOT/'scripts/validation_dock.py',ROOT/'scripts/validation_remote.py',ROOT/'scripts/verify-remote-input-integration.py',
           ROOT/'scripts/run-session.py',ROOT/'scripts/run-session.sh',ROOT/'scripts/control_client.py',ROOT/'scripts/validation.py',
           *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result['source_sha256']={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    result['input_mode']='RFB' if args.remote_input else 'native XTEST'
    process = session = remote = None
    shells = set()
    try:
        flags=['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--with-demo',*flags,'--output-dir',str(run)],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'session',40)
        manifest=lambda:json.loads((run/'session.json').read_text())
        session=manifest(); shells.add(session['shell_pid']); result['compositor_build']=session['compositor_build']
        result['running_core_sha256']=hashlib.sha256(Path('/proc',str(session['compositor_pid']),'exe').read_bytes()).hexdigest()
        assert result['running_core_sha256']==session['compositor_build']['sha256']
        def ev(*args):
            with (run/'input.jsonl').open('a') as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=args))+'\n')
            if remote:remote.input(*args)
            else:subprocess.run(['xdotool',*map(str,args)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
        def record(name,**details):
            result['checks'].append(dict(name=name,passed=True,**details));print(name,flush=True)
        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote=RemoteInput(session,run,control)
                result['remote_handshake'],result['remote_active']=remote.handshake,remote.active
            def windows(): return control.state()['state']['windows']
            def note(): return next((w for w in windows() if w['title']=='Luma Notes' and w['mapped']),None)
            def shell(): return next((w for w in windows() if w['role']=='shell' and w['mapped']),None)
            def output(): return control.state()['state']['outputs'][0]
            def rect(w): return [w[k] for k in ['x','y','width','height']]
            def mode(maximized,fullscreen,expected=None):
                def matches():
                    w=note()
                    return w and w['maximized']==maximized and w['fullscreen']==fullscreen and not w['layout_pending'] and (expected is None or rect(w)==expected) and w
                return wait(matches,'committed window layout')
            def command(name,pointer=False):
                action=activate_window_menu(control,run,note()['id'],ev,operation=name,pointer=pointer)
                assert action['window_action']['action_state']==('applied' if name=='minimize' else 'submitted')
                result.setdefault('window_actions',[]).append(action)
                return action
            def text(value,expected,scale=1):
                w=note();ev('mousemove',round((w['x']+100)*scale),round((w['y']+180)*scale),'click',1)
                ev('key','ctrl+End');ev('type','--clearmodifiers','--',value)
                wait(lambda:(run/'input.txt').read_text()==expected,'Notes input')
            def button(offset,scale=1):
                w=note();ev('mousemove',round((w['x']+w['width']-offset)*scale),round((w['y']+24)*scale),'click',1)
            def presented(ids): return set(control.request('metrics')['presented_windows'])==set(ids)
            wait(lambda:note() and note()['visible'] and shell(),'mapped Qt windows')
            if not remote:ev('windowfocus','--sync',session['host_window'])
            text('geometry','geometry');original=note(); original_rect=rect(original)
            button(72)
            work=output()['work_area'];fill_rect=[work[k] for k in ['x','y','width','height']]
            mode(True,False,fill_rect)
            assert shell()['visible'] and note()['height'] < shell()['y']
            wait(lambda:note()['buffer']['width']==fill_rect[2],'fill buffer')
            text('-fill','geometry-fill')
            capture(session['display'],session['xauthority'],run/'filled.png',session['host_window'])
            record('real Fill button uses the work area, keeps Dock visible and accepts input',floating=original_rect,filled=fill_rect)

            ev('mousemove',200,24,'mousedown',1,'sleep',.1,'mousemove',350,90,'mouseup',1)
            assert rect(note())==fill_rect and not control.request('metrics')['pointer_grabbed']
            ev('key','F11'); mode(False,True,[0,0,output()['width'],output()['height']])
            wait(lambda:presented([original['id']]),'fullscreen scene excludes Dock')
            assert not shell()['visible'] and shell()['mapped']
            image=capture(session['display'],session['xauthority'],run/'fullscreen.png',session['host_window'])
            assert image.getpixel((5,795))==(248,246,242)
            text('-full','geometry-fill-full')
            ev('key','F11');mode(True,False,fill_rect)
            button(72);mode(False,False,original_rect)
            record('fill rejects interactive movement; fullscreen covers output and exits through fill to the original rectangle')

            def paused(action):
                pid=session['demo_pid'];os.kill(pid,signal.SIGSTOP)
                resumed=threading.Event()
                def watchdog():resumed.set();os.kill(pid,signal.SIGCONT)
                timer=threading.Timer(15,watchdog);timer.start()
                try:
                    wait(lambda:'\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),'owned client actually stopped')
                    action()
                    assert not resumed.is_set() and '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),'client resumed before pending observations'
                finally: os.kill(pid,signal.SIGCONT);timer.cancel();timer.join()
            def pending_fill():
                command('maximize',pointer=True);w=note()
                assert w['layout_pending'] and not w['maximized'] and rect(w)==original_rect,w
                result['paused_fill_observation']=w
            paused(pending_fill);mode(True,False,fill_rect)
            command('unmaximize');mode(False,False,original_rect)
            def superseded():
                for name in ['maximize','fullscreen','unmaximize','unfullscreen']:
                    command(name)
                assert note()['layout_pending'] and rect(note())==original_rect
                result['paused_superseded_observation']=note()
            paused(superseded);mode(False,False,original_rect)
            cycle_started=time.monotonic_ns()
            for _ in range(5):
                for name in ['maximize','fullscreen','unfullscreen','unmaximize']:command(name)
                mode(False,False,original_rect)
            text('-serial','geometry-fill-full-serial')
            result['five_ui_cycles_elapsed_ns']=time.monotonic_ns()-cycle_started
            record('paused-client configure waits for commit; superseded requests and five consecutive UI cycles preserve floating geometry')

            button(72);mode(True,False,fill_rect)
            command('minimize');wait(lambda:note()['minimized'],'filled window minimized')
            result.setdefault('restores',[]).append(activate_window_menu(control,run,note()['id'],ev))
            mode(True,False,fill_rect);assert note()['active'] and not note()['minimized']
            ev('key','F11');mode(False,True)
            old_shell=session['shell_pid'];os.kill(old_shell,signal.SIGKILL)
            wait(lambda:manifest()['shell_pid']!=old_shell and shell() and shell()['pid']==manifest()['shell_pid'],'Shell restarts behind fullscreen')
            shells.add(manifest()['shell_pid'])
            assert not shell()['visible'];wait(lambda:presented([original['id']]),'restarted Dock stays outside fullscreen scene')
            command('minimize');wait(lambda:note()['minimized'] and shell()['visible'],'fullscreen minimize reveals Dock')
            result.setdefault('restores',[]).append(activate_window_menu(control,run,note()['id'],ev))
            wait(lambda:note()['active'] and not note()['minimized'],'Dock restore fullscreen')
            mode(False,True);wait(lambda:presented([original['id']]),'restored fullscreen scene')
            record('filled/fullscreen minimization and Shell crash retain layout; actual Dock restores fullscreen')

            change=remote.configure_output(640,480,2) if remote else control.request('configure_output',width=640,height=480,scale=2)
            wait(lambda:output()['configuration_id']==change['configuration_id'],'2x smaller output')
            mode(False,True,[0,0,640,480]);wait(lambda:note()['buffer']['width']==1280 and note()['buffer']['height']==960,'fullscreen native 2x buffer')
            text('-2x','geometry-fill-full-serial-2x',2)
            ev('key','F11');mode(True,False,[0,0,640,360])
            button(72,2)
            restored=[min(original_rect[0],640-original_rect[2]),min(original_rect[1],480-original_rect[3]),*original_rect[2:]]
            mode(False,False,restored)
            capture(session['display'],session['xauthority'],run/'restored-2x.png',session['host_window'])
            assert note()['id']==original['id'] and note()['pid']==original['pid']
            record('output shrink reconfigures fullscreen/fill at 2x and restores reachable original size and editable content',restored=restored)
            command('maximize',pointer=True);mode(True,False,[0,0,640,360])
            command('unmaximize',pointer=True);mode(False,False,restored)
            text('-menu2x','geometry-fill-full-serial-2x-menu2x',2)
            record('scaled Shell state buttons apply exact original window actions through real 2x pointer input')
            for name in ['maximize','fullscreen']:
                assert control.request(name,window=shell()['id'])['status']=='rejected'
            denied=control.request('shell_action',action_id='f'*32,shell_generation='1',actor='input',
                trigger=dict(press='1',release='2'),action=dict(type='set_window_state',window=str(shell()['id']),operation='maximize'))
            assert denied['status']=='rejected' and denied['reason']=='shell_peer_mismatch',denied
            result['ordinary_peer_rejection']=denied
            record('Shell cannot be filled or fullscreened through the application control API')
            result['final_note']=note()
        result['passed']=True
    except Exception as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:result['failure_windows']=control.state()['state']['windows']
                capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as secondary:result['capture_error']=str(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as cleanup_control:result['remote_terminal']=remote.close(cleanup_control)
            except Exception as error:result.update(passed=False,remote_cleanup_error=str(error))
        current=manifest() if session else None
        if process:
            if process.poll() is None:os.kill(session['session_pid'] if session else process.pid,signal.SIGTERM)
            process.communicate(timeout=20)
            result['supervisor_exit']=process.returncode
        if current:
            pids=[value for key,value in current.items() if key.endswith('_pid') and isinstance(value,int)]
            result['cleanup']=not Path(current['runtime']).exists() and all(not Path(f'/proc/{pid}').exists() for pid in [*pids,*shells,*current.get('remote_pids',[])])
            result['passed']=result.get('passed',False) and result['cleanup']
        result['sources_unchanged']=all(hashlib.sha256(p.read_bytes()).hexdigest()==result['source_sha256'][str(p.relative_to(ROOT))] for p in files)
        result['passed']=result.get('passed',False) and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    if not result.get('passed'):raise SystemExit(result.get('error','layout validation or cleanup failed'))


if __name__=='__main__':main()
