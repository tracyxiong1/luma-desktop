#!/usr/bin/env python3
"""Real standard frontend -> Luma Qt Quick chooser -> client response checks."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput,_transport

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--remote-input',action='store_true');parser.add_argument('--document-portal',action='store_true')
    parser.add_argument('--contrast', action='store_true', help='exercise both high contrast palettes in the live chooser')
    parser.add_argument('--accent', action='store_true', help='exercise painted accent selection in the live chooser')
    args=parser.parse_args()
    if args.document_portal:
        from portal_documents import namespace
        from display_lease import user_key
        os.environ.setdefault('LUMA_DISPLAY_LEASE_UID',user_key())
        try:namespace()
        except RuntimeError:
            # EXTERNAL bus authentication uses the caller UID as seen by the
            # bus daemon. Keep the validators and their daemon in the same
            # mapping, without overriding or weakening authentication.
            os.execv('/usr/bin/unshare',['unshare','--user','--map-root-user','--mount','--propagation','private',sys.executable,str(Path(__file__).resolve()),*sys.argv[1:]])
        if ctypes.CDLL(None).prctl(36,1,0,0,0):raise RuntimeError('Cannot supervise the original sandbox descendants')
    run=ROOT/'.local/verification'/f'file-chooser-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True,mode=0o700);desktop=run/'desktop';home=run/'home';folder=home/'Source';folder.mkdir(parents=True)
    (folder/'01 <b>中文.txt').write_text('original literal filename');(folder/'02-other.txt').write_text('second original');(folder/'03-image.png').write_bytes(b'not an image')
    (folder/'Nested').mkdir();(folder/'existing.txt').write_text('original save target')
    raw=os.fsencode(folder)+b'/04-raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw original');os.close(fd)
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    original={str(p):sha(p)for p in folder.iterdir()if p.is_file()}
    sources=[Path(__file__),ROOT/'tests/clients/portal_qt.py',*sorted((ROOT/'files').glob('*.*')),*sorted((ROOT/'portal').glob('*')),*sorted((ROOT/'dependencies/portal').glob('*')),
        ROOT/'ui/tokens.json', ROOT/'scripts/appearance.py', *sorted((ROOT/'ui/Luma').glob('*')),
        *[ROOT/'scripts'/name for name in ('appearance_preferences.py','portal_settings.py','portal_backend.py','portal_ui.py','portal_runtime.py','portal_frontend.py','portal_probe.py','portal_documents.py','portal_sandbox.py','document_portal_probe.py','document_portal_control.py','document_portal_validation.py','display_lease.py','run-session.py','run-session.sh','qt_runtime.py','content_handlers.py','mime_associations.py','desktop_catalog.py','validation_remote.py','verify-remote-input-integration.py','validation.py','control_client.py','capture.py')]]
    result=dict(scope='actual private standard portal frontend, real Qt Quick chooser input and caller responses; '+('real app-scoped FUSE clients and filtered bus proxies'if args.document_portal else'no sandbox document export acceptance'),remote=args.remote_input,document_portal=args.document_portal,
        contrast=args.contrast, accent=args.accent, checks=[],sources={str(p.relative_to(ROOT)):sha(p)for p in sources},references=_transport.reference_processes(),gpu_validation=False)
    clients=[];session=None;launcher=None;remote=None;uis={};readers={};document_suite=None
    def read(path):return json.loads(path.read_text())if path.exists()else{}
    def record(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    try:
        command=[str(ROOT/'scripts/run-session.sh'),'--with-portal','--output-dir',str(desktop)]
        if args.document_portal:command.append('--with-document-portal')
        if args.remote_input:command.append('--with-remote')
        launcher=subprocess.Popen(command,env=dict(os.environ,HOME=str(home)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if launcher.poll()is not None:raise RuntimeError(launcher.communicate())
            return (desktop/'session.json').exists()
        wait(ready,'private portal session',40);session=read(desktop/'session.json');result['core']=session['compositor_build'];result['qt']=session['qt_build']
        with ControlClient(session['runtime'])as control:
            if args.remote_input:
                remote=RemoteInput(session,desktop,control);remote.configure_output(640,480,1.5)
            def state():return control.state()['state']
            def ev(*values):
                with(run/'input.jsonl').open('a')as stream:stream.write(json.dumps(dict(time_ns=time.monotonic_ns(),arguments=values))+'\n')
                if remote:remote.input(*values)
                else:subprocess.run(['xdotool',*map(str,values)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
            if not remote:ev('windowfocus','--sync',session['host_window'])
            current=None
            def ui():
                value=read(current['ui']);pid=value.get('reader_pid')
                if pid and pid not in readers:
                    identity=_transport.identity(pid)
                    if identity:readers[pid]=identity
                return value
            def window():return next((w for w in state()['windows']if w['app_id']=='org.luma.FileChooser'and w['mapped']and w['pid']==current['pid']),None)
            def click(name):
                def control_box():
                    value=ui().get('ui',{})
                    if name.startswith('choice:'):
                        box=value.get('choiceControls',{}).get(name[7:])
                    elif name=='windowClose':
                        box=value.get('chrome',{}).get('close')
                    else:
                        box=value.get(name)
                    if name.startswith('overwrite')and not value.get('overwriteReady'):return None
                    return box if box and box.get('enabled')else None
                b=wait(control_box,'enabled chooser '+name)
                w=wait(window,'original chooser window');scale=state()['outputs'][0]['scale']
                with(run/'clicks.jsonl').open('a')as stream:stream.write(json.dumps(dict(time_ns=time.monotonic_ns(),name=name,box=b,window=w,ui=ui().get('ui',{})))+'\n')
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+b['x']+b['width']/2)*scale),round((w['y']-w['geometry_offset']['y']+b['y']+b['height']/2)*scale),'click',1)
            def settled(path):
                return wait(lambda:ui()if ui().get('path')==str(path)and not ui().get('browser_busy',True)and ui().get('ui',{}).get('generation')==ui().get('generation')and not ui()['ui'].get('busy',True)else None,'real chooser path '+str(path))
            def navigate(path):
                click('address');wait(lambda:ui()['ui'].get('addressFocused')and ui()['ui'].get('active'),'actual address focus before typing');ev('key','ctrl+a');ev('type','--clearmodifiers',str(path));ev('key','Return');return settled(path)
            sequence=0
            def adopt(handle):
                nonlocal current
                value=wait(lambda:next((v for v in read(desktop/'portal-state.json').get('requests',[])if v['handle']==handle and v['pid']),None),'original sandbox request reaches the real backend',20)
                current=dict(handle=handle,pid=value['pid'],ui=desktop/(handle.rsplit('/',1)[-1]+'-chooser.json'))
                uis[current['pid']]=_transport.identity(current['pid'])
                wait(lambda:window()and window().get('buffer')and window().get('visible')and not window().get('layout_pending')and ui().get('ui',{}).get('visible'),'actual sandbox chooser frame',20)
            def request(method='OpenFile',**options):
                nonlocal sequence,current
                sequence+=1;options_path=run/f'options-{sequence}.json';options_path.write_text(json.dumps(options));client_state=run/f'client-{sequence}.json';close_file=run/f'close-{sequence}'
                log=(run/f'client-{sequence}.log').open('wb')
                try:p=subprocess.Popen([sys.executable,str(ROOT/'scripts/portal_probe.py'),'--options',str(options_path),'--state',str(client_state),'--method',method,'--title',f'Chooser proof {sequence}','--close-file',str(close_file)],env=dict(os.environ,DBUS_SESSION_BUS_ADDRESS=session['dbus_address']),stdout=log,stderr=subprocess.STDOUT)
                finally:log.close()
                clients.append(p)
                def handle():
                    if p.poll()is not None:raise RuntimeError((run/f'client-{sequence}.log').read_text())
                    return read(client_state).get('handle')
                handle=wait(handle,'actual frontend request handle',20)
                value=wait(lambda:next((v for v in read(desktop/'portal-state.json').get('requests',[])if v['handle']==handle and v['pid']),None),'backend owns original chooser process',20)
                current=dict(client=p,client_state=client_state,handle=handle,pid=value['pid'],ui=desktop/(handle.rsplit('/',1)[-1]+'-chooser.json'),close_file=close_file)
                uis[current['pid']]=_transport.identity(current['pid'])
                wait(lambda:window()and window().get('buffer')and window().get('visible')and not window().get('layout_pending')and ui().get('ui',{}).get('visible'),'actual chooser frame',20)
                return current
            def response(expected):
                value=wait(lambda:read(current['client_state'])if'response'in read(current['client_state'])else None,'actual standard Response',20)
                assert value['response']==expected,value
                assert current['client'].wait(timeout=5)==0
                wait(lambda:not window(),'original chooser window removed')
                wait(lambda:not any(v['handle']==current['handle']for v in read(desktop/'portal-state.json').get('requests',[])),'backend request retired')
                return value['results']
            def choose(name,modifiers=0):
                value=ui();index=next(i for i,row in enumerate(value['rows'])if row['name']==name)
                # The list's genuine Home/Down path also reaches virtualized rows.
                click('listing');ev('key','Home')
                for _ in range(index):ev('key','Down')
                wait(lambda:ui()['selected']==index,'actual chooser row '+name)
            direct_code='''import asyncio,json,sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()/'scripts'))
from portal_runtime import verify
sys.path.insert(0,str(verify()))
from dbus_next.aio import MessageBus
from dbus_next import Message
async def probe():
    bus=await MessageBus().connect()
    reply=await bus.call(Message(destination='org.freedesktop.impl.portal.desktop.luma',path='/org/freedesktop/portal/desktop',interface='org.freedesktop.impl.portal.FileChooser',member='OpenFile',signature='osssa{sv}',body=['/org/freedesktop/portal/desktop/request/untrusted/probe','','','Untrusted direct request',{}]))
    print(json.dumps(dict(error_name=reply.error_name,body=reply.body)));bus.disconnect()
asyncio.run(probe())
'''.replace('\n','\n')
            denied=subprocess.run([sys.executable,'-c',direct_code],env=dict(os.environ,DBUS_SESSION_BUS_ADDRESS=session['dbus_address']),capture_output=True,text=True,timeout=10)
            assert denied.returncode==0,denied.stderr
            result['direct_backend_probe']=json.loads(denied.stdout)
            assert result['direct_backend_probe']['error_name']=='org.freedesktop.DBus.Error.AccessDenied'and not read(desktop/'portal-state.json')['requests']
            record('a direct arbitrary bus client cannot bypass the standard frontend to open a chooser')
            if args.document_portal:
                from document_portal_validation import Validation as DocumentValidation
                document_suite=DocumentValidation(session=session,run=run,folder=folder,adopt=adopt,navigate=navigate,choose=choose,click=click,ui=ui,window=window,result=result,record=record,control=control)
                document_suite.checks()
            filters=[['Text',[[0,'*.txt']]]]
            request(filters=[*filters,['Images',[[1,'image/png']]]],choices=[['flag','Read-only choice',[],'true'],['encoding','Encoding',[['utf8','UTF-8'],['latin1','Latin-1']],'utf8']]);value=navigate(folder)
            click('choice:flag');click('choice:encoding');ev('key','End');ev('key','Return');wait(lambda:ui()['choices']=={'flag':'false','encoding':'latin1'},'actual chooser extra options changed')
            assert'03-image.png'not in [r['name']for r in value['rows']]
            # Switch the real filter control through MIME and back to glob.
            click('filter');ev('key','End');ev('key','Return')
            wait(lambda:ui()['filter_index']==1 and not ui()['browser_busy']and [r['name']for r in ui()['rows']]==['Nested','03-image.png'],'actual MIME image filter')
            click('filter');ev('key','Home');ev('key','Return')
            wait(lambda:ui()['filter_index']==0 and not ui()['browser_busy']and'02-other.txt'in [r['name']for r in ui()['rows']],'actual glob filter restored')
            record('real filter controls switch between shared MIME filename filtering and glob filtering in the original chooser')
            choose('01 <b>中文.txt')
            if args.contrast:
                original_window = window()
                selection = ui()['selected']
                preference = desktop/'config/luma/appearance.json'
                theme_log = desktop/'appearance'/f"{current['pid']}.json"
                tokens = read(ROOT/'ui/tokens.json')
                for scheme, contrast in (('dark', True), ('light', True), ('light', False)):
                    new = preference.with_suffix('.fixture')
                    new.write_text(json.dumps(dict(version=1,scheme=scheme,high_contrast=contrast)))
                    new.replace(preference)
                    wait(lambda: (value:=read(theme_log)).get('scheme')==scheme and value.get('high_contrast') is contrast,
                         'live portal chooser observes the session preference')
                    palette = tokens['highContrastColors' if contrast else 'colors'][scheme]
                    shot = run/f'chooser-contrast-{scheme}-{contrast}.png'

                    def expected_frame():
                        w=window();scale=state()['outputs'][0]['scale']
                        image=capture(session['display'],session['xauthority'],shot,session['host_window'])
                        origin=(w['x']-w['geometry_offset']['x'],w['y']-w['geometry_offset']['y'])
                        roles={(6, 22): 'header', (6, 65): 'window'}
                        return all(image.getpixel((round((origin[0]+x)*scale),round((origin[1]+y)*scale)))[:3]
                                   == tuple(bytes.fromhex(palette[role][1:])) for (x,y),role in roles.items())

                    wait(expected_frame,'actual chooser shows the current header and body colors')
                    assert window()['id']==original_window['id'] and ui()['selected']==selection and ui()['choices']=={'flag':'false','encoding':'latin1'}
                record('standard portal chooser changes both contrast palettes in place and retains the original selection and options')
            if args.accent:
                w = window()
                request_window = w['id']
                selection = ui()['selected']
                preference = desktop/'config/luma/appearance.json'
                preference.parent.mkdir(exist_ok=True, parents=True)
                theme_log = desktop/'appearance'/f"{current['pid']}.json"
                tokens = read(ROOT/'ui/tokens.json')
                observations = []
                for scheme, contrast, variant in [('light', False, 'purple'), ('dark', True, 'teal'), ('light', False, 'default')]:
                    update = preference.with_suffix('.fixture')
                    update.write_text(json.dumps(dict(version=1, scheme=scheme, high_contrast=contrast, accent=variant)))
                    update.replace(preference)
                    wait(lambda: (value:=read(theme_log)).get('accent') == variant and value.get('scheme') == scheme
                         and value.get('high_contrast') is contrast, 'original chooser observes the saved accent')
                    key = 'highContrastColors' if contrast else 'colors'
                    palette = tokens[key][scheme] | tokens['accents'][variant].get(key, {}).get(scheme, {})
                    shot = run/f'chooser-accent-{variant}.png'
                    expected = list(bytes.fromhex(palette['selection'][1:]))

                    def row_color():
                        w = window()
                        row = next(v for v in ui()['ui']['rows'] if v['index'] == selection)['geometry']
                        scale = state()['outputs'][0]['scale']
                        x = round((w['x'] - w['geometry_offset']['x'] + row['x'] + row['width'] - 20) * scale)
                        y = round((w['y'] - w['geometry_offset']['y'] + row['y'] + row['height']/2) * scale)
                        image = capture(session['display'], session['xauthority'], shot, session['host_window'])
                        actual = list(image.getpixel((x, y))[:3])
                        return dict(accent=variant, scheme=scheme, point=[x,y], expected=expected, actual=actual) if actual == expected else None

                    observations.append(wait(row_color, 'real chooser paints the selected row with the current accent'))
                    assert window()['id'] == request_window and ui()['selected'] == selection
                    assert ui()['choices'] == {'flag':'false','encoding':'latin1'}
                result['accent_pixels'] = observations
                record('the same standard chooser request paints two accent selections and Default while retaining the original selection and choices')
            capture(session['display'],session['xauthority'],run/'chooser-open.png',session['host_window']);click('accept');value=response(0)
            assert value['uris']==[(folder/'01 <b>中文.txt').as_uri()]and value['current_filter']==filters[0]and value['choices']==[['flag','false'],['encoding','latin1']]
            record('real standard OpenFile returns the selected literal Unicode file URI, actual filter and supplied choice through the Qt Quick window')
            request(multiple=True,filters=filters);navigate(folder);click('listing');ev('key','ctrl+a')
            expected_text={p.as_uri()for p in folder.iterdir()if p.is_file()and p.name.endswith('.txt')}
            wait(lambda:sum(r['selected']for r in ui()['rows'])==len(expected_text),'real multi-file Select All excludes folders');click('accept');value=response(0)
            assert set(value['uris'])==expected_text
            record('real multi-file selection returns all actual matching text URIs including raw Linux filename bytes and excludes folders')
            request(directory=True);navigate(folder);assert all(r['directory']for r in ui()['rows']);click('currentFolder');value=response(0);assert value['uris']==[folder.as_uri()]
            record('real directory mode shows folders and returns the explicitly chosen current folder')
            batch_names=['01 <b>中文.txt','fresh.txt','fresh.txt',os.fsdecode(b'04-raw-\xff.txt'),'existing.txt','Nested']
            expected_names=['01 <b>中文 (1).txt','fresh.txt','fresh (1).txt',os.fsdecode(b'04-raw-\xff (1).txt'),'existing (1).txt','Nested (1)']
            batch_options=dict(files=[list(os.fsencode(n)+b'\0')for n in batch_names],current_folder=list(os.fsencode(folder)+b'\0'),choices=[['flag','Keep metadata',[],'true']])
            request('SaveFiles',**batch_options);value=settled(folder);assert all(r['directory']for r in value['rows'])
            click('choice:flag');wait(lambda:ui()['choices']=={'flag':'false'},'actual batch option changed')
            click('currentFolder');wait(lambda:ui()['ui'].get('overwriteVisible')and len(ui()['ui'].get('reviewLabels',[]))==6,'actual batch names review frame')
            proof=ui();assert proof['confirmation']['names']==expected_names and all(v['textFormat']==0 for v in proof['ui']['reviewLabels'])
            chrome=proof['ui']['chrome']
            assert chrome['blocked'] and not any(chrome[b]['enabled'] for b in ('close','minimize','fullscreen'))
            assert proof['ui']['resizeFrame']['blocked']
            assert any('<b>中文'in v['text']for v in proof['ui']['reviewLabels'])and'response'not in read(current['client_state'])
            if remote:
                for name in ('overwriteYes','overwriteNo'):
                    b=proof['ui'][name];assert b['enabled']and b['x']>=0 and b['y']>=0 and b['x']+b['width']<=proof['ui']['width']+1 and b['y']+b['height']<=proof['ui']['height']+1,(name,b)
            capture(session['display'],session['xauthority'],run/'chooser-savefiles-review.png',session['host_window'])
            click('review');ev('click',5)
            def reviewed_last_name():
                value=ui()['ui'];viewport=value['review'];last=value['reviewLabels'][-1]['geometry']
                return value if last['y']>=viewport['y']-1 and last['y']+last['height']<=viewport['y']+viewport['height']+1 else None
            wait(reviewed_last_name,'actual final batch name is fully inside the scrolled review viewport')
            capture(session['display'],session['xauthority'],run/'chooser-savefiles-review-end.png',session['host_window'])
            ev('key','Escape');wait(lambda:not ui()['ui'].get('overwriteVisible'),'Escape rejects only batch review')
            assert'response'not in read(current['client_state'])
            click('currentFolder');wait(lambda:ui()['ui'].get('overwriteVisible'),'batch review reopened');click('overwriteYes');value=response(0)
            assert value['uris']==[(folder/n).as_uri()for n in expected_names]and value['choices']==[['flag','false']]
            assert all(not os.path.lexists(folder/n)for n in expected_names)
            result['save_files']=dict(requested=batch_names,review=proof,response=value)
            record('real standard SaveFiles reviews literal names, Escape keeps the request, and Yes returns six distinct ordered Unicode/raw-byte locations and the actual choice without creating files')
            request('SaveFiles',files=[list(b'appeared.txt\0')],current_folder=list(os.fsencode(folder)+b'\0'));settled(folder)
            click('currentFolder');wait(lambda:ui()['ui'].get('overwriteVisible'),'batch review before actual collision')
            collision=folder/'appeared.txt';collision.write_text('external file after review');click('overwriteYes')
            wait(lambda:not ui()['busy']and'changed after review'in ui()['message'],'actual reviewed batch conflict refused')
            assert'response'not in read(current['client_state'])and collision.read_text()=='external file after review'
            click('cancel');response(1);collision.unlink()
            record('a real file created during batch review refuses the original response and preserves the new file until actual Cancel')
            request('SaveFiles',files=[list(b'child.txt\0')]);navigate(folder);choose('Nested');click('accept')
            wait(lambda:ui()['ui'].get('overwriteVisible'),'selected child folder batch review');click('overwriteYes');value=response(0)
            assert value['uris']==[(folder/'Nested/child.txt').as_uri()]and not(folder/'Nested/child.txt').exists()
            record('SaveFiles accepts a genuinely selected child folder and returns its reviewed destination rather than the current parent')
            request('SaveFiles',**batch_options);settled(folder);click('currentFolder');wait(lambda:ui()['ui'].get('overwriteVisible'),'batch review before caller Close')
            current['close_file'].touch();wait(lambda:read(current['client_state']).get('closed'),'SaveFiles caller Request.Close during review')
            assert current['client'].wait(timeout=5)==0;wait(lambda:not window(),'batch Close removes its chooser')
            record('SaveFiles original caller Request.Close retires the actual pending review without returning save locations')
            request('SaveFiles',**batch_options);settled(folder);current['client'].kill();current['client'].wait(timeout=5)
            wait(lambda:not window(),'SaveFiles caller death removes chooser',20)
            record('SaveFiles actual caller SIGKILL cancels only its original chooser')
            request('SaveFiles',**batch_options);settled(folder);os.kill(current['pid'],signal.SIGKILL);response(2)
            record('SaveFiles actual chooser SIGKILL returns standard frontend failure instead of successful locations')
            request('SaveFile',current_name='new file.txt');navigate(folder);click('filename');ev('key','ctrl+a');ev('type','--clearmodifiers','new file.txt');click('accept');value=response(0)
            assert value['uris']==[(folder/'new file.txt').as_uri()]and not(folder/'new file.txt').exists()
            record('real SaveFile returns a new location without creating or modifying its contents')
            request('SaveFile',current_name='existing.txt');navigate(folder);click('accept');wait(lambda:ui()['ui'].get('overwriteVisible'),'actual overwrite prompt')
            click('overwriteNo');wait(lambda:not ui()['ui'].get('overwriteVisible'),'actual overwrite No');assert(folder/'existing.txt').read_text()=='original save target'
            click('accept');wait(lambda:ui()['ui'].get('overwriteVisible'),'repeat overwrite prompt');click('overwriteYes');value=response(0);assert value['uris']==[(folder/'existing.txt').as_uri()]
            record('real overwrite No retains the pending chooser; Yes returns its original reviewed location while preserving the file bytes')
            request('SaveFile',current_name='existing.txt');navigate(folder);click('accept');wait(lambda:ui()['ui'].get('overwriteVisible'),'overwrite before actual external change')
            (folder/'existing.txt').write_text('external update during prompt');click('overwriteYes');wait(lambda:not ui()['busy']and'changed after'in ui()['message'],'actual changed save identity refused')
            assert'response'not in read(current['client_state']);click('cancel');response(1);(folder/'existing.txt').write_text('original save target')
            record('a real file change during overwrite confirmation cannot publish the previously reviewed save selection')
            request();navigate(folder);victim=ui()['reader_pid'];birth=_transport.identity(victim)
            chrome=ui()['ui']['chrome']
            assert chrome['close']['enabled'] and not (chrome['minimize']['enabled'] or chrome['fullscreen']['enabled'])
            os.kill(victim,signal.SIGSTOP);click('windowClose');response(1)
            wait(lambda:not(v:=_transport.identity(victim))or v['start_ticks']!=birth['start_ticks'],'stopped reader reaped on window close')
            record('actual titlebar Close cancels the request and retires its stopped directory worker')
            request();navigate(folder);current['close_file'].touch();wait(lambda:read(current['client_state']).get('closed'),'caller invokes its own standard Request.Close')
            assert current['client'].wait(timeout=5)==0;wait(lambda:not window(),'Request.Close removes chooser')
            record('the original caller standard Request.Close cancels its matching chooser window')
            request();navigate(folder);victim=current['pid'];current['client'].kill();current['client'].wait(timeout=5)
            wait(lambda:not window(),'actual caller death removes chooser',20)
            record('actual caller SIGKILL causes frontend cancellation and removes its original chooser')
            request();navigate(folder);os.kill(current['pid'],signal.SIGKILL);response(2)
            assert control.state()['state']['windows']
            record('actual chooser SIGKILL returns frontend failure rather than success and preserves the desktop session')
            # An ordinary QFileDialog consumer must reach the same standard
            # frontend, rather than using the project's protocol probe directly.
            from qt_runtime import prepare
            environment,_=prepare(dict(os.environ,DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],XDG_RUNTIME_DIR=session['runtime'],WAYLAND_DISPLAY=session['wayland_display'],HOME=str(home),XDG_CONFIG_HOME=str(desktop/'config'),XDG_DATA_HOME=str(desktop/'data')),'luma')
            environment['QT_QPA_PLATFORM']='wayland';environment['QT_QPA_PLATFORMTHEME']='xdgdesktopportal'
            qt_state=run/'qt-client.json';log=(run/'qt-client.log').open('wb')
            try:qt_client=subprocess.Popen([str(ROOT/'.local/venv/bin/python'),str(ROOT/'tests/clients/portal_qt.py'),str(qt_state),str(folder)],env=environment,stdout=log,stderr=subprocess.STDOUT)
            finally:log.close()
            clients.append(qt_client)
            def qt_window():return next((w for w in state()['windows']if w['pid']==qt_client.pid and w['mapped']and w['visible']),None)
            def qt_click(name):
                w=wait(qt_window,'ordinary Qt client frame');b=wait(lambda:read(qt_state).get(name),'actual Qt widget '+name);scale=state()['outputs'][0]['scale']
                frame=read(qt_state)['frame']
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+frame.get('left',0)+b['x']+b['width']/2)*scale),round((w['y']-w['geometry_offset']['y']+frame.get('top',0)+b['y']+b['height']/2)*scale),'click',1)
            qt_click('open')
            active=wait(lambda:next((v for v in read(desktop/'portal-state.json').get('requests',[])if v['pid']),None),'actual QFileDialog request reaches Luma backend',25)
            current=dict(pid=active['pid'],handle=active['handle'],ui=desktop/(active['handle'].rsplit('/',1)[-1]+'-chooser.json'))
            uis[current['pid']]=_transport.identity(current['pid'])
            wait(lambda:window()and window()['visible']and ui().get('ui',{}).get('visible'),'ordinary Qt request opens actual chooser',20)
            navigate(folder);choose('02-other.txt');click('accept')
            qt_result=wait(lambda:read(qt_state)if read(qt_state).get('result')is not None else None,'QFileDialog returns actual selected path',20)
            assert qt_result['result']==[str(folder/'02-other.txt')],qt_result
            result['qt_client']=qt_result;qt_click('close');assert qt_client.wait(timeout=5)==0
            record('ordinary Qt Widgets QFileDialog uses the standard portal frontend and returns the genuinely selected local file')
            if document_suite:document_suite.fault()
            else:
                request();navigate(folder);backend_pid=session['portal_backend_pid'];result['backend_before_crash']=read(desktop/'portal-state.json')
                fd=os.pidfd_open(backend_pid)
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                failed=wait(lambda:read(current['client_state'])if'response'in read(current['client_state'])else None,'frontend failure after original backend death',20)
                assert failed['response']==2 and current['client'].wait(timeout=5)==0
                wait(lambda:not window(),'backend death retires its original chooser')
                wait(lambda:read(desktop/'session.json')['portal_status']=='failed','supervisor reports portal component failure')
                assert _transport.identity(session['compositor_pid'])is not None and control.state()['state']['shell_connected']
                result['portal_after_crash']=read(desktop/'session.json')['portal_status']
                record('actual backend SIGKILL retires its chooser, returns frontend failure and leaves Core and Shell running with an explicit failed component state')
            result['passed']=True
    except BaseException:
        result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
        if session:
            result['failure_ui']=ui()if current else None
            try:
                with ControlClient(session['runtime'])as failure_control:result['failure_core']=failure_control.state()
            except Exception:pass
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception:pass
    finally:
        if document_suite:
            try:document_suite.close()
            except BaseException as error:result['document_cleanup_error']=repr(error)
        for p in clients:
            if p.poll()is None:p.kill()
            p.wait(timeout=5)
        if remote and remote.socket:
            with ControlClient(session['runtime'])as c:result['remote_terminal']=remote.close(c)
        if launcher:
            if launcher.poll()is None:os.kill(session['session_pid']if session else launcher.pid,signal.SIGTERM)
            out,err=launcher.communicate(timeout=25);(run/'launcher.log').write_bytes(out+err);result['supervisor_exit']=launcher.returncode
        if args.document_portal:
            # Core and all Popen owners have exited. Reap only actual children
            # adopted by this validator's subreaper, including killed UI readers.
            reaped=[]
            def reap_adopted():
                children=Path('/proc/self/task/'+str(os.getpid())+'/children').read_text().split()
                for value in children:
                    pid=int(value);before=_transport.identity(pid)
                    try:ended,status=os.waitpid(pid,os.WNOHANG)
                    except ChildProcessError:continue
                    if ended:reaped.append(dict(process=before,wait_status=status))
                return not Path('/proc/self/task/'+str(os.getpid())+'/children').read_text().split()
            try:wait(reap_adopted,'actual adopted portal/UI children reaped',10)
            except AssertionError as error:result['document_cleanup_error']=str(error)
            result['adopted_children_reaped']=reaped
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']}
        result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==v['start_ticks']for pid,v in result['references'].items())
        result['uis']=uis;result['readers']=readers
        result['workers_retired']=all(not(v:=_transport.identity(pid))or v['start_ticks']!=before['start_ticks']for pid,before in {**uis,**readers}.items())
        result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in sources)
        result['source_data_unchanged']=all(Path(p).exists()and sha(Path(p))==expected for p,expected in original.items())
        if session:
            n=session['display'][1:].split('.')[0];pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])
            result['cleanup']=launcher.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and not Path('/tmp/.X11-unix/X'+n).exists()
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','workers_retired','sources_unchanged','source_data_unchanged'))and not result.get('document_cleanup_error')
        if args.document_portal:result['passed']=result['passed']and result.get('documents',{}).get('cleanup',{}).get('all_retired',False)
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
