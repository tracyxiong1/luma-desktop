#!/usr/bin/env python3
"""Real application grouping, explicit launch instances and activation lifecycle."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from application_model import SessionApplications, install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"applications-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    build = ROOT/'.local'/('build-'+run.name); build.mkdir(mode=0o700)
    result = {'scope': 'application identities from session launch records and live protocol windows; software backend', 'checks': []}
    session = process = fixture = browser = chrome = None
    sources = [*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')), Path(__file__),
        ROOT/'scripts/application_model.py', ROOT/'scripts/run-session.py', ROOT/'scripts/lumactl.py', ROOT/'tests/clients/modal_protocol.c']
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    try:
        scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
        for name, relative in [('xdg-shell', 'xdg-shell/xdg-shell.xml'), ('xdg-dialog', 'xdg-dialog/xdg-dialog-v1.xml')]:
            protocol = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols'/relative
            for mode, suffix in [('client-header','-client.h'), ('private-code','.c')]:
                subprocess.run([str(scanner), mode, str(protocol), str(build/(name+suffix))], check=True)
        binary = build/'protocol'
        subprocess.run(['cc','-std=c11','-O2','-Wall','-Wextra','-Werror','-I'+str(ROOT/'.local/sysroot/usr/include'),
            '-I'+str(build),str(ROOT/'tests/clients/modal_protocol.c'),str(build/'xdg-shell.c'),str(build/'xdg-dialog.c'),
            '-l:libwayland-client.so.0','-o',str(binary)],check=True)
        result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'),'--with-demo','--with-gtk','--with-x11',
            '--with-chromium','--output-dir',str(run)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'session',45)
        session = json.loads((run/'session.json').read_text()); result['compositor_build'] = session['compositor_build']
        environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
            DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], XDG_CONFIG_HOME=str(run/'extra-config'),
            XDG_CACHE_HOME=str(run/'extra-cache'), LUMA_MODAL_PROTOCOL_LOG=str(run/'protocol.json'))
        for key in ['DISPLAY','LUMA_CONTROL_TOKEN']:
            environment.pop(key,None)
        with (run/'protocol.log').open('wb') as log:
            fixture = subprocess.Popen([str(binary)],env=environment,stdin=subprocess.PIPE,stdout=log,stderr=log,start_new_session=True)
        sequence = 0
        def client():
            return json.loads((run/'protocol.json').read_text())
        def command(line):
            nonlocal sequence
            sequence += 1; fixture.stdin.write((line+'\n').encode()); fixture.stdin.flush()
            wait(lambda: client()['sequence']==sequence,'protocol '+line)
        def ev(*args):
            subprocess.run(['xdotool',*map(str,args)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),
                check=True,capture_output=True)
        def record(name, **details):
            result['checks'].append(dict(name=name,passed=True,**details)); print(name,flush=True)
        with ControlClient(session['runtime']) as control:
            def state():
                return control.state()['state']
            def window(index):
                return next((w for w in state()['windows'] if w['title']==f'Luma Protocol {index}'),None)
            def by_id(identity):
                return next((w for w in state()['windows'] if w['id']==identity),None)
            def application(w):
                return next(a for a in state()['applications'] if a['id']==w['application'])
            def activate_window(w):
                assert control.request('activate',window=w['id'])['status']=='accepted'
            def activate_app(identity,index):
                reply=json.loads(subprocess.check_output(['/usr/bin/python3',str(ROOT/'scripts/lumactl.py'),str(run),
                    'activate-application',str(identity)],text=True))
                assert reply['status']=='accepted'
                wait(lambda: window(index)['active'] and client()['keyboard']==index,'application actual focus')
                keys=client()['windows'][index]['keys'];ev('key','a')
                wait(lambda: client()['windows'][index]['keys']==keys+1,'application keyboard input')
            wait(lambda: window(0) and window(0)['mapped'],'raw parent')
            wait(lambda: len([w for w in state()['windows'] if w['role']=='application'])>=5,'launched applications')
            ev('search','--name','^Luma Desktop$','windowfocus','--sync')
            command('create 1 -1 0');wait(lambda: window(1) and window(1)['mapped'],'independent root')
            assert window(0)['app_id']==window(1)['app_id'] and window(0)['pid']==window(1)['pid']
            assert window(0)['application']!=window(1)['application']
            command('create 2 0 1');wait(lambda: window(2) and window(2)['mapped'],'transient')
            assert window(2)['application']==window(0)['application']
            record('unregistered independent roots stay separate despite identical PID and app_id; explicit transient inherits presentation ownership')

            install_fixture_entry(run/'data', 'org.luma.IdentityProbe.desktop', 'Identity Probe', [binary])
            model=SessionApplications(data_home=run/'data')
            launch=model.track(fixture,'org.luma.IdentityProbe.desktop','alpha','Identity Probe',['org.luma.ModalProtocol'])
            invalid=SessionApplications([replace(launch,start_ticks='invalid')]);invalid.update(control)
            assert application(window(0))['identity_source']=='window'
            model.update(control)
            group=wait(lambda: (a:=application(window(0))) and a['identity_source']=='session_launch' and len(a['window_ids'])==3 and a,'three claimed windows')
            group_id=group['id'];assert len(group['root_window_ids'])==2
            assert window(0)['application']==window(1)['application']==window(2)['application']
            record('explicit launch and process generation join two roots and a dialog; stale process generation cannot assign identity')

            def gtk_group():
                candidates=[w for w in state()['windows'] if w['pid'] in [session['gtk_pid'],session['x11_pid']]]
                if len(candidates)!=2: return None
                return candidates if len({w['application'] for w in candidates})==1 and application(candidates[0])['desktop_id']=='org.luma.GtkProbe.desktop' else None
            gtk=wait(gtk_group,'session-owned cross-backend instance')
            assert len({w['pid'] for w in gtk})==2 and {w['backend'] for w in gtk}=={'x11','wayland'}
            record('session records combine explicit GTK Wayland and X11 processes into one instance without name or PID grouping')

            command('title 1 SameTitle');raw1=next(w for w in state()['windows'] if w['title']=='SameTitle')
            assert raw1['application']==group_id
            command('title 1 Luma_Protocol_1')
            # Restore the title including spaces through the fixture's existing show lifecycle later;
            # use ID for this window until then.
            raw1_id=raw1['id']
            command('appid 1 org.luma.Other')
            wait(lambda: by_id(raw1_id)['app_id']=='org.luma.Other' and by_id(raw1_id)['application']!=group_id,'changed declaration invalidates claim')
            raw1=by_id(raw1_id)
            base=dict(window=raw1_id,pid=raw1['pid'],backend=raw1['backend'],app_id=raw1['app_id'],
                desktop_id=launch.desktop_id,instance=launch.instance,name=launch.name)
            for change in [dict(app_id='wrong'),dict(desktop_id='../bad.desktop'),dict(instance=''),dict(name='x'*257)]:
                assert control.request('bind_application',**(base|change))['status']=='rejected'
            command('appid 1 org.luma.ModalProtocol');model.update(control)
            wait(lambda: by_id(raw1_id)['application']==group_id,'current declaration can rebind')
            record('title edits preserve identity; app_id edits invalidate claims and malformed or stale metadata is rejected')

            conflict=replace(launch,instance='ambiguous');model.records.append(conflict);model.update(control)
            wait(lambda: application(window(0))['identity_source']=='window','ambiguous registration revoked')
            assert by_id(raw1_id)['application']!=window(0)['application']
            model.records.remove(conflict);model.update(control);group_id=wait(lambda: application(window(0))['desktop_id']==launch.desktop_id and window(0)['application'],'unambiguous instance restored')
            record('conflicting launch instances revoke owned claims and leave independently activatable windows')

            # Return to the standard title by removing and remapping this role.
            command('hide 1');command('show 1 -1 0');wait(lambda:window(1) and window(1)['mapped'],'renamed role restored')
            model.update(control);wait(lambda:window(1)['application']==group_id,'restored root rejoined')
            note=next(w for w in state()['windows'] if w['title']=='Luma Notes')
            activate_window(window(0));wait(lambda:window(2)['active'],'modal most recent')
            activate_window(note);activate_app(group_id,2)
            activate_window(window(1));wait(lambda:window(1)['active'],'independent most recent')
            control.request('minimize',window=window(1)['id']);wait(lambda:window(1)['minimized'],'root minimized')
            activate_window(note);activate_app(group_id,2)
            control.request('minimize',window=window(0)['id']);wait(lambda:window(0)['minimized'],'other root group minimized')
            control.request('activate',window=window(1)['id']);wait(lambda:window(1)['active'],'last active root restored')
            control.request('minimize',window=window(1)['id']);wait(lambda:window(1)['minimized'],'all roots minimized')
            activate_window(note);activate_app(group_id,1);assert not window(1)['minimized']
            record('application activation restores the most recent real window and respects its modal target and minimized state')

            command('destroy 2');command('destroy 1');wait(lambda:not by_id(raw1_id),'member destroyed')
            assert application(window(0))['id']==group_id
            raw0_id=window(0)['id']
            command('hide 0');wait(lambda:not by_id(raw0_id)['mapped'],'only root withdrawn')
            assert application(by_id(raw0_id))['id']==group_id and application(by_id(raw0_id))['mapped_window_ids']==[]
            assert control.request('activate_application',application=group_id)['status']=='rejected'
            command('show 0 -1 0');wait(lambda:window(0)['mapped'],'same role remapped')
            assert application(window(0))['id']==group_id
            record('member destruction and temporary native unmap preserve the remaining application identity; empty mapped sets reject activation')

            browser_env=dict(environment)
            browser_env.pop('LUMA_MODAL_PROTOCOL_LOG',None)
            with (run/'browser-second.log').open('wb') as log:
                browser=subprocess.Popen(['chromium','--ozone-platform=wayland','--disable-gpu','--no-first-run',
                    '--no-default-browser-check','--disable-background-networking','--disable-component-update','--password-store=basic',
                    '--user-data-dir='+str(run/'browser-second-profile'),'--window-size=640,480',
                    '--app='+(ROOT/'tests/clients/chromium.html').as_uri()],env=browser_env,stdout=log,stderr=log,start_new_session=True)
            def browser_window(pid):
                return next((w for w in state()['windows'] if w['pid']==pid and w['role']=='application' and w['mapped']),None)
            first=wait(lambda:browser_window(session['chromium_pid']),'first Chromium')
            second=wait(lambda:browser_window(browser.pid),'second Chromium',30)
            assert first['app_id']==second['app_id'],(first,second)
            browsers=SessionApplications(data_home=run/'data')
            # The first process was created by this test's private session launcher.
            class ExistingProcess:
                pid=session['chromium_pid']
                def poll(self): return None if Path('/proc',str(self.pid)).exists() else 0
            browsers.track(ExistingProcess(),'chromium.desktop','profile-a','Chromium · A',[first['app_id']])
            browsers.track(browser,'chromium.desktop','profile-b','Chromium · B',[second['app_id']])
            browsers.update(control)
            first=browser_window(session['chromium_pid']);second=browser_window(browser.pid)
            assert first['application']!=second['application']
            assert application(first)['desktop_id']==application(second)['desktop_id']=='chromium.desktop'
            assert {application(first)['instance'],application(second)['instance']}=={'profile-a','profile-b'}
            for w,letter in [(first,'profile-a'),(second,'profile-b')]:
                control.request('activate_application',application=w['application'])
                wait(lambda:by_id(w['id'])['active'],'browser instance activation')
                current=by_id(w['id']);ev('mousemove',current['x']+120,current['y']+130,'click',1)
                ev('type','--clearmodifiers',letter)
                wait(lambda:letter in by_id(w['id'])['title'],'browser identity actual text')
            record('two real isolated Chromium profiles with the same Wayland app_id remain separate and receive targeted input')
            with (run/'chrome.log').open('wb') as log:
                chrome=subprocess.Popen(['google-chrome','--ozone-platform=wayland','--disable-gpu','--no-first-run',
                    '--no-default-browser-check','--disable-background-networking','--disable-component-update','--password-store=basic',
                    '--user-data-dir='+str(run/'chrome-profile'),'--window-size=640,480',
                    '--app='+(ROOT/'tests/clients/chromium.html').as_uri()],env=browser_env,stdout=log,stderr=log,start_new_session=True)
            chrome_window=wait(lambda:browser_window(chrome.pid),'Google Chrome',30)
            browsers.track(chrome,'google-chrome.desktop','profile-a','Google Chrome · A',[chrome_window['app_id']])
            browsers.update(control);chrome_window=browser_window(chrome.pid)
            assert application(chrome_window)['desktop_id']=='google-chrome.desktop'
            assert len({chrome_window['application'],first['application'],second['application']})==3
            control.request('activate_application',application=chrome_window['application'])
            wait(lambda:by_id(chrome_window['id'])['active'],'Chrome application activation')
            current=by_id(chrome_window['id']);ev('mousemove',current['x']+120,current['y']+130,'click',1)
            ev('type','--clearmodifiers','chrome-profile')
            wait(lambda:'chrome-profile' in by_id(chrome_window['id'])['title'],'Chrome actual input')
            record('installed Chrome and Chromium desktop IDs remain distinct even with the same instance label',
                chrome_app_id=chrome_window['app_id'],chromium_app_id=first['app_id'])
            result['browser_versions']={name:subprocess.check_output([name,'--version'],text=True).strip() for name in ['chromium','google-chrome']}


            before={(a['desktop_id'],a['instance']):a['id'] for a in state()['applications'] if a['desktop_id']}
            old=session['shell_pid'];os.kill(old,signal.SIGKILL)
            def fresh_shell():
                updated=json.loads((run/'session.json').read_text())
                return updated['shell_pid']!=old and any(w['role']=='shell' and w['pid']==updated['shell_pid'] for w in state()['windows']) and updated
            updated=wait(fresh_shell,'Shell replacement');session['shell_pid']=updated['shell_pid']
            after={(a['desktop_id'],a['instance']):a['id'] for a in state()['applications'] if a['desktop_id']}
            assert after==before
            wait(lambda:len(json.loads((run/'shell-state.json').read_text())['state']['applications'])==len(state()['applications']),'Shell receives application snapshot')
            activate_app(group_id,0)
            record('Shell crash preserves application IDs, process-instance separation and real activation')
            capture(session['display'],session['xauthority'],run/'applications.png',session['host_window'])
            second_app=second['application'];os.killpg(browser.pid,signal.SIGTERM);browser.wait(timeout=10)
            wait(lambda:not any(a['id']==second_app for a in state()['applications']),'closed instance removed')
            activate_window(note)
            ev('mousemove',note['x']+100,note['y']+180,'click',1);ev('type','--clearmodifiers','survived')
            wait(lambda:(run/'input.txt').read_text()=='survived','native input after browser exit')
            assert control.request('activate_application',application=second_app)['status']=='rejected'
            record('instance exit removes stale activation targets while another native application remains editable')
            result['applications']=state()['applications'];result['windows']=state()['windows']
        result['passed']=True
    except Exception as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control: result['failure_state']=control.state()['state']
                capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as failure: result['capture_error']=str(failure)
    finally:
        for child in [chrome,browser,fixture]:
            if child and child.poll() is None:
                os.killpg(child.pid,signal.SIGTERM)
                try: child.wait(timeout=10)
                except subprocess.TimeoutExpired: os.killpg(child.pid,signal.SIGKILL);child.wait()
        if process:
            if process.poll() is None: os.kill(session['session_pid'] if session else process.pid,signal.SIGTERM)
            process.communicate(timeout=30)
        if session:
            result['cleanup']=not Path(session['runtime']).exists() and all(not Path('/proc',str(pid)).exists() for pid in [
                session['compositor_pid'],session['session_pid'],session['shell_pid'],session['demo_pid'],
                session['gtk_pid'],session['x11_pid'],session['xwayland_pid'],session['chromium_pid'],
                *([fixture.pid] if fixture else []),*([browser.pid] if browser else []),*([chrome.pid] if chrome else [])])
            result['passed']=result.get('passed',False) and result['cleanup']
        run.mkdir(parents=True,exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error','Application validation or cleanup failed'))


if __name__=='__main__': main()
