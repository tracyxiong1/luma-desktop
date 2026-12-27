#!/usr/bin/env python3
"""Pause real Qt notify before QML across authenticated RFB lease retirement."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import threading
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import shell_receipts_source, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]

RECEIPTS = ROOT/shell_receipts_source(ROOT)

NOTIFY_GATE = '''        try:
            held = None
            gate = Path(os.environ['LUMA_CALLBACK_GATE'])
            if (event.type() in (QEvent.KeyPress,QEvent.KeyRelease)
                    and event.key()==Qt.Key_Return and not event.isAutoRepeat()):
                with (gate/'callback-events.jsonl').open('a') as log:
                    log.write(json.dumps(dict(time_ns=time.monotonic_ns(),receipt=bridge.capture(),
                        event_type=int(event.type()),scan=event.nativeScanCode(),timestamp=str(event.timestamp()),
                        spontaneous=event.spontaneous(),receiver=type(receiver).__name__))+'\\n')
            armed = gate/'armed.json'
            if armed.exists():
                arm = json.loads(armed.read_text())
                if (event.type() == (QEvent.KeyPress if arm['phase']=='press' else QEvent.KeyRelease)
                        and event.key() == Qt.Key_Return and not event.isAutoRepeat()
                        and bridge.capture()):
                    held = dict(stage=arm['stage'], phase=arm['phase'], pid=os.getpid(),
                        receipt=bridge.capture(), token=str(token), event_type=int(event.type()),
                        key=event.key(), scan=event.nativeScanCode(), spontaneous=event.spontaneous(),
                        receiver=type(receiver).__name__, time_ns=time.monotonic_ns())
                    armed.unlink()
                    temporary=gate/'held.tmp'
                    temporary.write_text(json.dumps(held)+'\\n')
                    temporary.replace(gate/'held.json')
                    os.kill(os.getpid(), signal.SIGSTOP)
                    (gate/'resumed.json').write_text(json.dumps(dict(**held,
                        resumed_ns=time.monotonic_ns(), receipt_after_resume=bridge.capture()))+'\\n')
            delivered = bridge.deliver(receiver, event)
            if held is not None:
                (gate/'returned.json').write_text(json.dumps(dict(**held,
                    returned_ns=time.monotonic_ns(), delivered=bool(delivered),
                    receipt_after_qml=bridge.capture()))+'\\n')
            return delivered
        finally:
'''


def prepare_private_shell(run, wsi_probe=None):
    private = run/'private-shell'
    private.mkdir(parents=True)
    for source in (ROOT/'shell').iterdir():
        if source.suffix in ('.py','.qml'):
            shutil.copy2(source,private/source.name)
    bridge=private/'input_receipts.py'
    source=RECEIPTS.read_text().replace('import ctypes\n','import ctypes\nimport json\nimport signal\nimport time\nfrom pathlib import Path\n')
    source=source.replace('from PySide6.QtCore import QThread','from PySide6.QtCore import QThread, QEvent, Qt')
    needle='        try:\n            return bridge.deliver(receiver, event)\n        finally:\n'
    assert source.count(needle)==1
    source=source.replace(needle,NOTIFY_GATE)
    if wsi_probe:
        needle='        self._input_receipts = InputReceipts(self)'
        assert source.count(needle)==1
        source=source.replace(needle,needle+f'''
        self._wsi_probe = ctypes.CDLL({str(wsi_probe)!r})
        self._wsi_probe.luma_wsi_probe_install.restype = ctypes.c_bool
        self._wsi_probe.luma_wsi_probe_remove.restype = ctypes.c_bool
        if not self._wsi_probe.luma_wsi_probe_install():
            raise RuntimeError('Cannot chain the WSI scheduling probe to the original handler')
        self.aboutToQuit.connect(self._wsi_probe.luma_wsi_probe_remove)
''')
    bridge.write_text(source)
    main=private/'main.py'
    source=main.read_text()
    needle='from luma.shell.input_receipts import ReceiptApplication'
    assert source.count(needle)==1
    source=source.replace(needle, 'from input_receipts import ReceiptApplication')
    source=source.replace("str(Path(__file__).resolve().parents[1] / 'scripts')",repr(str(ROOT/'scripts')))
    start=source.index('    def send_window_action(')
    end=source.index('    @Slot(',start)
    section=source[start:end]
    needle='        if self.socket.write(encoded) != len(encoded):'
    assert section.count(needle)==1
    section=section.replace(needle,"        with (Path(os.environ['LUMA_CALLBACK_GATE'])/'sent.jsonl').open('a') as log:\n            log.write(json.dumps(dict(message=request, encoded_hex=encoded.hex()))+'\\n')\n"+needle)
    source=source[:start]+section+source[end:]
    main.write_text(source)
    entry=private/'launch.py'
    launcher=run/'private-launcher.py'
    source=(ROOT/'scripts/run-session.py').read_text()
    source=source.replace('ROOT = Path(__file__).resolve().parents[1]',f'ROOT = Path({str(ROOT)!r})')
    needle='launch([str(ROOT / ".local/venv/bin/python"), "shell/launch.py"],'
    assert source.count(needle)==1
    source=source.replace(needle,f'launch([str(ROOT / ".local/venv/bin/python"), {str(entry)!r}],')
    launcher.write_text(source)
    return private,launcher


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wsi-probe',type=Path,help='private scheduling ELF and adjacent .build.json manifest')
    args=parser.parse_args()
    wsi_probe=args.wsi_probe.resolve()if args.wsi_probe else None
    run=ROOT/'.local/verification'/f'shell-input-callback-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    prepared=run.with_name(run.name+'-source')
    prepared.mkdir(parents=True)
    (prepared/'ui').symlink_to(ROOT/'ui', target_is_directory=True)
    gate=prepared/'callback-gate'
    gate.mkdir()
    private,launcher=prepare_private_shell(prepared,wsi_probe)
    sources=[Path(__file__),RECEIPTS,*sorted((ROOT/'shell').glob('*.py')),ROOT/'shell/Shell.qml',ROOT/'shell/Probe.qml',
             *sorted(path for path in (ROOT/'ui').rglob('*') if path.is_file()),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
             *[ROOT/'scripts'/name for name in ('control_client.py','validation.py','validation_dock.py',
               'validation_remote.py','verify-remote-input-integration.py','run-session.py','run-session.sh',
               'qt_runtime.py','capture.py')],ROOT/'tests/clients/gtk_probe.py',launcher,*sorted(private.glob('*'))]
    digest=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
    probe_manifest=None
    if wsi_probe:
        manifest_path=Path(str(wsi_probe)+'.build.json')
        probe_manifest=json.loads(manifest_path.read_text())
        assert digest(wsi_probe)==probe_manifest['elf_sha256']
        for name,value in {**probe_manifest['source_sha256'],**probe_manifest['libraries']}.items():
            assert digest(ROOT/name)==value
        sources += [manifest_path,*[ROOT/name for name in probe_manifest['source_sha256']]]
    result=dict(scope='private original-input scheduling; selected boundary recorded per stage; ordinary Core/Qt and actual RFB',
                checks=[],stages=[],source_sha256={str(p.relative_to(ROOT)):digest(p) for p in sources},wsi_probe=probe_manifest)
    process=session=remote=stopped=timer=None
    try:
        process=subprocess.Popen(['dbus-run-session','--',str(ROOT/'.local/venv/bin/python'),str(launcher),
            '--with-demo','--with-gtk','--with-remote','--output-dir',str(run)],
            env=dict(os.environ,PYTHONPATH=str(ROOT/'scripts'),LUMA_CALLBACK_GATE=str(gate)),
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll() is not None:raise RuntimeError(process.communicate())
            manifest = run/'session.json'
            if not manifest.exists():
                return None
            state = json.loads(manifest.read_text())
            return state if state.get('shell_status') == 'running' else None
        session=wait(ready,'isolated private Shell ready',40)
        result['private_bus']=session['dbus_address']!=os.environ.get('DBUS_SESSION_BUS_ADDRESS')
        assert result['private_bus']
        result['compositor_build'],result['qt_build']=session['compositor_build'],session['qt_build']
        result['running_core_sha256']=digest(Path('/proc',str(session['compositor_pid']),'exe'))
        assert result['running_core_sha256']==session['compositor_build']['sha256']
        if wsi_probe:
            def loaded():
                lines=Path('/proc',str(session['shell_pid']),'maps').read_text().splitlines()
                return [line for line in lines if str(wsi_probe)in line]
            result['probe_maps']=wait(loaded,'actual scheduling ELF loaded in original Shell')
        def read(path):return json.loads(path.read_text()) if path.exists() else None
        def diagnostic():return read(run/'shell-state.json')
        with ControlClient(session['runtime']) as control:
            remote=RemoteInput(session,run,control)
            def state():return control.state()['state']
            def window(title):return next((w for w in state()['windows'] if w['title']==title and w['mapped']),None)
            note=wait(lambda:window('Luma Notes'),'Notes mapped')
            gtk=wait(lambda:window('Luma GTK Probe'),'GTK mapped')
            def by_id(identity):return next(w for w in state()['windows'] if w['id']==identity)
            def gtk_text():return read(run/'gtk-state.json')['text']
            def edit(value):
                w=by_id(gtk['id'])
                remote.input('mousemove',w['x']+20,w['y']+20,'click',1)
                wait(lambda:by_id(gtk['id'])['active'],'original GTK focus')
                box=read(run/'gtk-geometry.json')['entry']
                remote.input('mousemove',w['x']-w['geometry_offset']['x']+box[0]+box[2]//2,
                    w['y']-w['geometry_offset']['y']+box[1]+box[3]//2,'click',1,'key','ctrl+a')
                remote.input('type','--clearmodifiers',value)
                wait(lambda:gtk_text()==value,'original GTK text')
            def open_operation(operation):
                row=wait(lambda:next((r for r in diagnostic()['switcher_ui']['dock_buttons']
                    if r['application']==by_id(note['id'])['application']),None),'original Notes Dock row')
                remote.input('keydown','Super_L','key','F6','keyup','Super_L')
                def entered():
                    d=diagnostic();current=state()['dock_keyboard']
                    return current['active'] and d['shell_root_focused'] and d['state']['dock_keyboard']==current and (d.get('dock_entry',{}).get('last')or{}).get('entry_generation')==current['generation']
                wait(entered,'actual native Dock entry')
                for _ in range(128):
                    ui=diagnostic()['switcher_ui']
                    if ui['dock_focus']==row['key']:break
                    previous=ui['dock_focus'];remote.input('key','Right')
                    wait(lambda:diagnostic()['switcher_ui']['dock_focus']!=previous,'Dock focus advances')
                else:raise AssertionError('Original Notes unreachable')
                remote.input('key','Down')
                def menu():return next((m for m in diagnostic()['switcher_ui']['window_menus']if m['application']==row['application']and m['visible']and m['opening']),None)
                opened=wait(lambda:(m if(m:=menu())and m['native_focused']else None),'original popup native focus')
                assert len(opened['items'])==1 and opened['items'][0]['window']==str(note['id'])
                remote.input('key','Right')
                for _ in range(6):
                    selected=wait(lambda:next((c for c in menu()['state_controls']if c['focused']),None),'state control focus')
                    if selected['operation']==operation:return opened['opening']
                    old=selected['operation'];remote.input('key','Right')
                    wait(lambda:any(c['focused']and c['operation']!=old for c in menu()['state_controls']),'state focus advances')
                raise AssertionError('Original operation unreachable')
            edit('initial-live')
            def sent_messages():
                path=gate/'sent.jsonl'
                return [json.loads(line)for line in path.read_text().splitlines()]if path.exists()else[]
            def callback_events():
                path=gate/'callback-events.jsonl'
                return [json.loads(line)for line in path.read_text().splitlines()]if path.exists()else[]
            for phase in ('release','press','protocol'):
                for operation in ('maximize','minimize','fullscreen','unmaximize','unfullscreen'):
                    name=phase+'-'+operation
                    registration=control.request('metrics')['shell_registration']
                    shell_pid=session['shell_pid']
                    ticks=Path('/proc',str(shell_pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
                    opening=open_operation(operation)
                    message_offset=len(sent_messages())
                    event_offset=len(callback_events())
                    for filename in ('held.json','resumed.json','returned.json'):(gate/filename).unlink(missing_ok=True)
                    stopped=os.pidfd_open(shell_pid)
                    fired=threading.Event()
                    def watchdog():
                        fired.set()
                        try:signal.pidfd_send_signal(stopped,signal.SIGCONT)
                        except ProcessLookupError:pass
                    timer=threading.Timer(20,watchdog);timer.start()
                    if phase=='protocol':
                        signal.pidfd_send_signal(stopped,signal.SIGSTOP)
                        wait(lambda:'\nState:\tT' in Path('/proc',str(shell_pid),'status').read_text(),'original Shell stopped before Wayland delivery')
                        before_input=control.request('metrics')['shell_input']
                        remote.input('key','Return')
                        def delivered():
                            current=control.request('metrics')['shell_input']
                            last=current.get('last')or{}
                            return current if current['issued']>=before_input['issued']+2 and last.get('kind')=='key' and last.get('code')==28 and last.get('state')==0 else None
                        delivery=wait(delivered,'original Return pair actually delivered by Core while Shell stopped')
                        assert len(callback_events())==event_offset
                        held=dict(stage=name,phase=phase,pid=shell_pid,receipt=delivery['last']['receipt'],
                            time_ns=time.monotonic_ns(),core_before=before_input,core_delivered=delivery)
                    else:
                        before_input=control.request('metrics')['shell_input']
                        (gate/'armed.json').write_text(json.dumps(dict(stage=name,phase=phase)))
                        remote.input('key','Return')
                        held=wait(lambda:read(gate/'held.json'),'actual original callback held before QML')
                        assert held['stage']==name and held['pid']==shell_pid
                        assert bool(held.get('wsi_event'))if wsi_probe else bool(held.get('receipt'))
                        if wsi_probe:
                            assert held['queue_caller'], 'Native event did not come from the actual WSI queue dispatcher'
                        wait(lambda:'\nState:\tT' in Path('/proc',str(shell_pid),'status').read_text(),'original Shell actually stopped')
                    before=diagnostic()
                    if phase=='release':assert before['window_actions']['pending']==1
                    stage=dict(name=name,phase=phase,operation=operation,opening=opening,held=held,
                        held_shell=before,registration=registration,shell_pid=shell_pid,start_ticks=ticks)
                    result['stages'].append(stage)
                    if wsi_probe and phase!='protocol':
                        def original_delivery():
                            current=control.request('metrics')['shell_input'];last=current.get('last')or{}
                            origin=last.get('source',{});origin=origin.get('Remote',{})if isinstance(origin,dict)else{}
                            return current if current['issued']>=before_input['issued']+2 and last.get('code')==28 and last.get('state')==0 and origin.get('lease_generation')==remote.active['lease_generation']else None
                        stage['core_delivery_before_retire']=wait(original_delivery,'actual original Core pair before native WSI resume')
                    old=remote.active;terminal=remote.close(control);remote=None
                    remote=RemoteInput(session,run,control)
                    assert remote.active['lease_generation']>old['lease_generation']
                    edit(name+'-new-owner')
                    expected=by_id(note['id']);expected_text=gtk_text()
                    owner_input_ns=time.monotonic_ns()
                    assert not fired.is_set() and not (gate/'resumed.json').exists()
                    assert control.request('metrics')['shell_registration']==registration
                    assert Path('/proc',str(shell_pid),'stat').read_text().rsplit(') ',1)[1].split()[19]==ticks
                    timer.cancel();timer.join();timer=None
                    signal.pidfd_send_signal(stopped,signal.SIGCONT);os.close(stopped);stopped=None
                    if phase=='protocol':
                        wait(lambda:len(callback_events())>event_offset,'original queued Return reaches notify after retirement')
                        returned=resumed=None
                    else:
                        returned=wait(lambda:read(gate/'returned.json'),'original callback returned after QML')
                        resumed=read(gate/'resumed.json')
                        if wsi_probe:
                            assert returned['same_event']==held['wsi_event']==resumed['same_event']
                        else:
                            assert returned['receipt']==held['receipt']==resumed['receipt']
                    def settled():
                        action=diagnostic()['window_actions']
                        return action if action['pending']==0 and action['inflight']==0 else None
                    actions=wait(settled,'old callback action is terminal')
                    if wsi_probe and phase!='protocol':
                        matches=[e for e in callback_events()[event_offset:]if e['spontaneous']and e['event_type']==held['event_type']and e['scan']==held['scan']and e['timestamp']==held['timestamp']]
                        assert len(matches)==1 and matches[0]['time_ns']>owner_input_ns
                        original_receipt=matches[0]['receipt']
                        stage['receipt_after_original_handler']=matches[0]
                    else:
                        original_receipt=held['receipt']
                    sent=sent_messages()[message_offset:]
                    if sent:
                        assert len(sent)==1
                        message=sent[0]['message']
                        assert message['actor']=='input' and message['action']==dict(type='set_window_state',window=str(note['id']),operation=operation)
                        assert message['trigger']['press' if phase=='press'else'release']==original_receipt
                        if wsi_probe and phase!='protocol':
                            assert message['trigger']['release']==stage['core_delivery_before_retire']['last']['receipt']
                        assert bytes.fromhex(sent[0]['encoded_hex'])==(json.dumps(message)+'\n').encode()
                        reply=actions['last']
                        assert reply['event']=='reply' and reply['action_id']==message['action_id'] and reply['status']=='rejected' and reply['consumed']is False,reply
                    else:
                        last=actions['last']or{}
                        assert (last.get('event')=='local_rejection'and last.get('sent')is False)or(
                            phase=='protocol'and last==before['window_actions']['last']),actions
                    observations=[]
                    deadline=time.monotonic()+.3
                    while time.monotonic()<deadline:
                        after=by_id(note['id'])
                        for key in ('id','pid','window_generation','minimized','maximized','fullscreen','layout_pending','x','y','width','height'):
                            assert after[key]==expected[key],(name,key)
                        assert by_id(gtk['id'])['active'] and gtk_text()==expected_text
                        assert sent_messages()[message_offset:]==sent,'Additional or requalified old action appeared'
                        observations.append(dict(time_ns=time.monotonic_ns(),note=after,gtk=by_id(gtk['id'])))
                        time.sleep(.02)
                    stage.update(old_lease=old,terminal=terminal,new_lease=remote.active,expected=expected,
                        gtk_text=expected_text,owner_input_ns=owner_input_ns,resumed=resumed,returned=returned,sent=sent,actions=actions,observations=observations,
                        callback_events=callback_events()[event_offset:])
                    assert all(event['time_ns']>owner_input_ns for event in stage['callback_events'])if phase=='protocol'else True
                    result['checks'].append(dict(name=name+' actual callback cannot cross real retirement',passed=True))
                    fresh=activate_window_menu(control,run,note['id'],remote.input,operation='maximize')
                    wait(lambda:by_id(note['id'])['maximized']and not by_id(note['id'])['layout_pending'],'fresh actual Fill commit')
                    back=activate_window_menu(control,run,note['id'],remote.input,operation='unmaximize')
                    wait(lambda:not by_id(note['id'])['maximized']and not by_id(note['id'])['layout_pending'],'fresh actual restore commit')
                    remote.input('key','Escape');edit(name+'-recovered')
                    stage.update(fresh=fresh,back=back)
                    result['checks'].append(dict(name=name+' fresh original menu and GTK input recover',passed=True))
                    print(name+' original callback rejected; new input recovered',flush=True)
            result['passed']=True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        try:
            result['failure_shell']=read(run/'shell-state.json')
            if session:
                with ControlClient(session['runtime'])as control:result['failure_state']=control.state()['state']
                capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
        except Exception as secondary:result['capture_error']=repr(secondary)
    finally:
        run.mkdir(parents=True,exist_ok=True)
        (gate/'armed.json').unlink(missing_ok=True)
        if timer:timer.cancel();timer.join()
        if stopped is not None:
            try:signal.pidfd_send_signal(stopped,signal.SIGCONT)
            except ProcessLookupError:pass
            os.close(stopped)
        if remote and session:
            try:
                with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
            except Exception as error:result.update(passed=False,remote_cleanup_error=repr(error))
        if process:
            if process.poll()is None:
                if session:
                    pid=session['session_pid'];cmd=Path('/proc',str(pid),'cmdline').read_bytes().split(b'\0')
                    assert str(launcher).encode()in cmd and str(run).encode()in cmd
                    fd=os.pidfd_open(pid);signal.pidfd_send_signal(fd,signal.SIGTERM);os.close(fd)
                else:process.terminate()
            stdout,stderr=process.communicate(timeout=20)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit']=process.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])
            with socket.socket()as probe:port_closed=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and port_closed and not(run/'remote-url').exists()
            for display in (session['display'],session.get('xwayland_display')):
                if display:
                    number=display[1:].split('.')[0]
                    result['cleanup'] &= not Path('/tmp/.X11-unix/X'+number).exists()and not Path('/tmp/.X'+number+'-lock').exists()
            result['checks'].append(dict(name='owned processes runtime and remote port cleanup',passed=result['cleanup']))
        result['sources_unchanged']=all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))]for p in sources)
        if wsi_probe:result['sources_unchanged'] &= digest(wsi_probe)==probe_manifest['elf_sha256']
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':
    raise SystemExit(main())
