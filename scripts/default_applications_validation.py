"""Real Settings preference controls used by the content-opening validator."""
import json
import os
from pathlib import Path
import signal
import secrets
import subprocess
import sys
import time

from application_content import entry_plan
from application_model import install_fixture_entry
from capture import capture
from desktop_catalog import read_entry
from validation import verification_path, wait
from validation_remote import _transport

ROOT=Path(__file__).resolve().parents[1]


def verify(desktop,run,home,probe_argv,ev,state,read,check,result,own,*,remote=None,rapid_search=False):
    original_output=dict(state()['outputs'][0])
    if remote:
        remote.configure_output(640,480,1.5)
        wait(lambda:state()['outputs'][0]['width']==640 and state()['outputs'][0]['height']==480 and state()['outputs'][0]['scale']==1.5,'actual narrow preference output')
    gate=run/'settings-preference-gate';gate.mkdir();module=gate/'sitecustomize.py'
    module.write_text('''import builtins,json,os,signal
from pathlib import Path
root=Path(GATE);original_import=builtins.__import__
def importing(name,*args,**kwargs):
 module=original_import(name,*args,**kwargs)
 if name=='default_applications_model'and hasattr(module,'handle')and not getattr(module,'_preference_gate',False):
  module._preference_gate=True;original=module.handle
  def handle(request,environment):
   arm=root/'arm.json'
   try:instruction=json.loads(arm.read_text())
   except FileNotFoundError:instruction=None
   if instruction and request.get('command')==instruction.get('command'):
    try:arm.rename(root/('consumed-'+instruction['case']))
    except FileNotFoundError:pass
    else:
     pid=os.getpid();ticks=Path('/proc/self/stat').read_text().rsplit(') ',1)[1].split()[19]
     (root/'held.json').write_text(json.dumps(dict(pid=pid,start_ticks=ticks,case=instruction['case'],request=request)))
     os.kill(pid,signal.SIGSTOP)
   return original(request,environment)
  module.handle=handle
 return module
builtins.__import__=importing
'''.replace('GATE',repr(str(gate))))
    import hashlib
    result.setdefault('private_sources',{})[verification_path(ROOT, module)]=hashlib.sha256(module.read_bytes()).hexdigest()
    alternative=install_fixture_entry(desktop/'data','org.luma.AlternateProbe.desktop','<b>Other Editor</b>',probe_argv,visible=False,app_ids=['org.luma.OpenProbe'])
    alternative.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in alternative.read_text().splitlines())+'\nMimeType=text/plain;\n')
    target=desktop/'config/mimeapps.list';target.write_bytes(b'# original private preference\r\n[Default Applications]\r\ntext/plain=org.luma.AlternateProbe.desktop;\r\n[Added Associations]\r\ntext/plain=org.luma.AlternateProbe.desktop;org.luma.OpenProbe.desktop;\r\n[User Notes]\r\nvalue=keep me\r\n')
    entry_path=desktop/'data/applications/org.luma.Settings.desktop'
    argv=read_entry('org.luma.Settings.desktop',entry_path,os.environ).argv(os.environ);argv.insert(1,'PYTHONPATH='+str(gate))
    entry_path=install_fixture_entry(desktop/'data','org.luma.Settings.desktop','System Settings',argv,visible=True,app_ids=['org.luma.Settings'])
    entry_path.write_text(entry_path.read_text()+'\nPath='+str(home)+'\n')
    expected=entry_plan(read_entry('org.luma.Settings.desktop',entry_path,os.environ),os.environ)[0]
    def shell():return read(desktop/'shell-state.json')
    def settings():
        value=read(desktop/'display-settings.json');own((value.get('defaults')or{}).get('worker_pid'));return value
    def model():return settings().get('defaults')or{}
    def window():return next((row for row in state()['windows']if row.get('app_id')=='org.luma.Settings'and row['mapped']and row['visible']and row.get('buffer')),None)
    def content_launches():return [row for row in read(desktop/'application-service-state.json').get('launches',[])if row['desktop_id']in ('org.luma.OpenProbe.desktop','org.luma.AlternateProbe.desktop')and row.get('pid')]
    def click(name,defaults=True):
        def geometry():
            value=settings();w=window()
            if not w or not value.get('ui',{}).get('native_focused') or w.get('layout_pending'):
                return None
            if defaults and (value['ui']['scrolling'] or value['ui']['window_height'] != w['height']):
                return None
            b=(value['ui'].get('defaults',{})if defaults else value['ui']).get(name)
            if not b or not b.get('enabled'):return None
            viewport=value['ui']['viewport']
            if not defaults or (b['y']>=viewport['y']and b['y']+b['height']<=viewport['y']+viewport['height']):return w,b
            return None
        pair=None
        for _ in range(24):
            pair=geometry()
            if pair:break
            previous=settings().get('ui',{}).get('focus_item')
            ev('key','Tab')
            wait(lambda:geometry()or(settings().get('ui',{}).get('focus_item')and settings()['ui']['focus_item']!=previous),'actual original Tab focus advances before scrolling '+name,8)
            wait(lambda:not settings().get('ui',{}).get('scrolling'),'original Settings focus scrolling settles',8)
        previous = None
        changed = time.monotonic()

        def settled():
            nonlocal previous, changed
            pair = geometry()
            if pair:
                window, button = pair
                snapshot = (window['x'], window['y'], window['geometry_offset'], button)
            else:
                snapshot = None
            if snapshot != previous:
                previous, changed = snapshot, time.monotonic()
            return pair if time.monotonic() - changed >= .10 else None

        # Focus reveal can start on the next frame after the control becomes visible.
        w,b=wait(settled,'original Settings '+name+' has stable geometry and native focus',8)
        scale=state()['outputs'][0]['scale']
        ev('mousemove',round((w['x']-w['geometry_offset']['x']+b['x']+b['width']/2)*scale),round((w['y']-w['geometry_offset']['y']+b['y']+b['height']/2)*scale),'click',1)
    wait(lambda:shell().get('application_service_ready'),'application service ready before actual Launcher refresh',15)
    # A resize can publish a scaled buffer before the Dock is recentered.
    # Confirm the hit against the actual launcher before sending the one click.
    aimed = None

    def launcher_ready():
        nonlocal aimed
        snapshot = state()
        scale = snapshot['outputs'][0]['scale']
        dock = next((w for w in snapshot['windows'] if w.get('shell_panel') == 'dock'
                     and w['mapped'] and w['visible'] and w.get('buffer') and not w.get('layout_pending')), None)
        ui = shell().get('switcher_ui', {})
        button = ui.get('buttons', {}).get('launcher')
        if (not dock or not button or not button['visible'] or not button['enabled']
                or (dock['width'], dock['height']) != (ui.get('dock_width'), ui.get('dock_height'))
                or any(abs(dock['buffer'][axis] - dock[axis] * scale) > 2 for axis in ('width', 'height'))):
            return False
        point = tuple(round((dock[axis] - dock['geometry_offset'][axis] + button[axis]
                             + button[size] / 2) * scale) for axis, size in (('x', 'width'), ('y', 'height')))
        if point != aimed:
            ev('mousemove', *point)
            aimed = point
            return False
        return ui.get('launcher_hovered')

    wait(launcher_ready, 'pointer reaches the Launcher on the scaled Dock')
    ev('click', 1)
    wait(lambda:shell().get('catalog_popup_visible')and shell().get('switcher_ui',{}).get('catalog_popup_native_focused'),'actual Launcher native focus for Settings');ev('type','--clearmodifiers','System Settings')
    wait(lambda:len(shell().get('filtered_catalog',[]))==1 and shell()['filtered_catalog'][0]['entry_fingerprint']==expected,'original current Settings entry');ev('key','Return')
    def settings_ready():
        w = window()
        if not w or w['layout_pending']:
            return None
        if remote and (w['width'] > 640 or w['height'] > state()['outputs'][0]['work_area']['height']):
            return None
        return w

    original=wait(settings_ready,'native Settings window fitted to the output',15);own(original['pid'])
    wait(lambda:settings().get('ui',{}).get('applications')and settings()['ui'].get('native_focused'),'Settings actual page navigation')
    click('applications',False)
    wait(lambda:settings()['ui']['section']=='applications'and not model().get('busy',True)and model().get('mime_type')=='text/plain'and model().get('handlers'),'actual file types and original text handlers',15)
    assert model()['default']=='org.luma.AlternateProbe.desktop'and not content_launches()
    wait(lambda:settings()['ui']['defaults'].get('application_text')=='<b>Other Editor</b>'and settings()['ui']['defaults'].get('application_text_format')==0,'actual Qt application label retains literal markup as PlainText',8)
    initial=target.read_bytes();check('real Settings page loads MIME descriptions, current default and NoDisplay handlers without changing preferences or launching an application')
    def visible_result():
        value=settings();ui=value.get('ui',{});diagnostic=ui.get('defaults',{});bounds=diagnostic.get('result',{});viewport=ui.get('viewport',{})
        return (diagnostic.get('message_visible')and diagnostic.get('message_text')==model().get('message')and
            diagnostic.get('result_generation')==model().get('generation')and bounds.get('y',-1)>=viewport.get('y',0)and
            bounds.get('y',0)+bounds.get('height',0)<=viewport.get('y',0)+viewport.get('height',0)+1)
    def choose_type(mime):
        def focused():
            ui = settings().get('ui', {})
            return ui.get('native_focused') and ui.get('defaults', {}).get('search', {}).get('focused')

        click('search')
        if rapid_search:
            ev('key', 'ctrl+a')
        else:
            wait(focused, 'MIME search receives keyboard focus')
            if model().get('query'):
                ev('key', 'ctrl+a', 'BackSpace')
                wait(lambda: model().get('query') == '', 'the previous MIME query is cleared')
        ev('type', '--clearmodifiers', mime)
        wait(lambda: (v := model()).get('query') == mime
             and [item['mime_type'] for item in v['filtered_types']] == [mime], 'actual MIME search '+mime)
        previous_generation = model()['generation']
        ev('key','Down')
        wait(lambda: (v := model()).get('mime_type') == mime and v['generation'] > previous_generation
             and not v['busy'], 'actual completed MIME selection ' + mime, 15)
    def choose_application(identifier):
        index=next(i for i,row in enumerate(model()['handlers'])if row['desktop_id']==identifier)
        click('application');wait(lambda:settings()['ui']['defaults'].get('application_popup'),'actual application popup')
        ev('key','Home')
        for _ in range(index):ev('key','Down')
        ev('key','Return');wait(lambda:model().get('chosen')==identifier and not settings()['ui']['defaults'].get('application_popup'),'actual original application choice')
    choose_type('text/plain');choose_application('org.luma.OpenProbe.desktop')
    assert model()['can_save']and target.read_bytes()==initial and not content_launches()
    click('save');wait(lambda:not model().get('busy',True)and model().get('default')=='org.luma.OpenProbe.desktop'and model().get('message')=='Default application saved.','actual preference saved',15)
    wait(visible_result,'actual painted save result and action buttons are visible together',8)
    saved=target.read_bytes();assert b'text/plain=org.luma.OpenProbe.desktop;'in saved and b'# original private preference\r\n'in saved and b'[User Notes]\r\nvalue=keep me\r\n'in saved and not content_launches()
    capture_session=read(desktop/'session.json');capture(capture_session['display'],capture_session['xauthority'],run/'settings-default-saved.png',capture_session['host_window'])
    check('real Search, application popup and Set as Default save the exact type while preserving unrelated bytes and starting no target application')
    # Hold only the original preference reader. A new real MIME selection must
    # cancel it; its completed/failed callback cannot relabel the replacement.
    case=secrets.token_hex(8);(gate/'arm.json').write_text(json.dumps(dict(command='describe',case=case)))
    click('reload')
    held_read=wait(lambda:(v if (v:=read(gate/'held.json')).get('case')==case else None),'original description reader held in its actual worker',8)
    own(held_read['pid']);wait(lambda:model().get('worker_pid')==held_read['pid'],'actual held reader appears in its original Settings')
    choose_type('image/png')
    wait(lambda:not(value:=_transport.identity(held_read['pid']))or value['start_ticks']!=held_read['start_ticks'],'later real selection retires the original reader')
    assert model()['mime_type']=='image/png'and not content_launches()and target.read_bytes()==saved
    check('actual search and new MIME selection remain usable while the original reader is stopped; its process is retired without publishing into the replacement')
    choose_type('text/plain')
    if rapid_search:
        for _ in range(6):
            choose_type('image/png')
            choose_type('text/plain')
        assert target.read_bytes() == saved and not content_launches()
        check('14 rapid query replacements using only click, Ctrl+A and typing select the exact MIME type')
    case=secrets.token_hex(8);(gate/'arm.json').write_text(json.dumps(dict(command='describe',case=case)))
    click('reload')
    dead_read=wait(lambda:(v if (v:=read(gate/'held.json')).get('case')==case else None),'original description reader before actual SIGKILL',8)
    own(dead_read['pid']);fd=os.pidfd_open(dead_read['pid'])
    try:signal.pidfd_send_signal(fd,signal.SIGKILL)
    finally:os.close(fd)
    wait(lambda:not model().get('busy',True)and model().get('error'),'reader death leaves original Settings usable')
    assert window()['pid']==original['pid']and target.read_bytes()==saved
    click('reload');wait(lambda:not model().get('busy',True)and model().get('default')=='org.luma.OpenProbe.desktop'and not model().get('error'),'real Reload recovers after reader death',15)
    result['settings_preferences_read_faults']=dict(cancelled_original=held_read,killed_original=dead_read)
    check('actual preference reader SIGKILL preserves the original Settings; real Reload starts a new reader and restores its saved default')
    choose_application('org.luma.AlternateProbe.desktop');external=saved+b'# actual external edit\r\n';target.write_bytes(external)
    click('save');wait(lambda:not model().get('busy',True)and model().get('error')and not model().get('can_save'),'actual stale preference refused',15)
    wait(visible_result,'actual conflict message and Reload are visible together',8)
    assert target.read_bytes()==external and not content_launches()
    check('an independent edit after the actual UI choice refuses stale saving, preserves the external bytes and disables reuse')
    # Restore the other default through an independent private-file edit; final
    # explicit UI save must persist OpenProbe before closing Settings.
    target.write_bytes(external.replace(b'text/plain=org.luma.OpenProbe.desktop;',b'text/plain=org.luma.AlternateProbe.desktop;',1))
    click('reload');wait(lambda:not model().get('busy',True)and model().get('default')=='org.luma.AlternateProbe.desktop','fresh actual Reload reads the external default',15)
    choose_application('org.luma.OpenProbe.desktop')
    case=secrets.token_hex(8);(gate/'arm.json').write_text(json.dumps(dict(command='save',case=case)))
    click('save')
    held=wait(lambda:(v if (v:=read(gate/'held.json')).get('case')==case else None),'original save worker held before filesystem work',8)
    own(held['pid']);assert model().get('saving')and model()['worker_pid']==held['pid']and held['request']['mime_type']=='text/plain'and held['request']['desktop_id']=='org.luma.OpenProbe.desktop'
    click('close',False);wait(lambda:model().get('closing')and window(),'actual Settings close waits for original requested save')
    wait(visible_result,'actual pending-close save feedback remains visible',8)
    assert _transport.identity(held['pid'])['start_ticks']==held['start_ticks']and not content_launches()
    fd=os.pidfd_open(held['pid'])
    try:signal.pidfd_send_signal(fd,signal.SIGCONT)
    finally:os.close(fd)
    wait(lambda:window()is None,'original Settings window closes after its own save settles',15)
    wait(lambda:any(row['desktop_id']=='org.luma.Settings.desktop'and row.get('pid')==original['pid']and row.get('exit_code')==0 for row in read(desktop/'application-service-state.json')['launches']),'original Settings normal exit',15)
    assert b'text/plain=org.luma.OpenProbe.desktop;'in target.read_bytes()and not content_launches()
    result['settings_preferences']=dict(original_window=original,held_original_save=held,final_state=settings(),target_sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    if remote:
        assert original['width']<=640
        check('actual 640 by 480 at 1.5 scale keeps preference search, choices, save, errors and close reachable')
        remote.configure_output(original_output['width'],original_output['height'],original_output['scale'])
        wait(lambda:all(state()['outputs'][0][key]==original_output[key]for key in ('width','height','scale')),'restore original output before Files activation')
    check('real Close waits for the original actual save worker, preserves its type/application binding and exits Settings normally after publication')
