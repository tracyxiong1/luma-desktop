#!/usr/bin/env python3
"""Real Files, Shell confirmation receipts and managed content execution."""
import argparse
from base64 import urlsafe_b64encode
from contextlib import ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import time
import traceback
from PIL import Image
from application_model import install_fixture_entry
from desktop_catalog import read_entry
from control_client import ControlClient
from validation import paused_process, verification_path, verification_root, verifier_session_env, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput,_transport
from validation_shell_supervision import presented_shell
from capture import capture

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'VERSION'))
    parser.add_argument('--remote-exporter-build', type=Path,
                        help='use this checked exporter for a source-mode remote session')
    parser.add_argument('--context-menu', action='store_true', help='invoke Open With from the real file row menu')
    parser.add_argument('--preview-open-with', action='store_true',
                        help='invoke Open With for only the document displayed in Quick Preview')
    parser.add_argument('--chooser-keyboard', action='store_true',
                        help='exercise initial keyboard focus and recover from an empty application list')
    parser.add_argument('--orca-runtime', type=Path, help='verify spoken application choices with an isolated Orca runtime')
    parser.add_argument('--orca-debug', action='store_true', help='record verbose Orca events in the private run directory')
    parser.add_argument('--compact-chooser', action='store_true',
                        help='resize the open application chooser and confirm on a 320×240 output')
    parser.add_argument('--default-applications', action='store_true')
    parser.add_argument('--default-resize', action='store_true',
                        help='verify Set as Default requires a fresh click after a resize')
    parser.add_argument('--direct-default', action='store_true')
    parser.add_argument('--multi-window-default', action='store_true',
                        help='open different documents from two windows of one Files process')
    parser.add_argument('--context-default', choices=('pointer', 'keyboard'),
                        help='invoke the default application from the real file row menu')
    parser.add_argument('--double-click-default', action='store_true')
    parser.add_argument('--replay-default', action='store_true')
    parser.add_argument('--cancel-prepared-default', action='store_true')
    parser.add_argument('--settings-defaults', action='store_true')
    parser.add_argument('--rapid-settings-search', action='store_true',
                        help='replace the MIME query directly after a click and Ctrl+A')
    args = parser.parse_args()
    if args.multi_window_default:
        args.direct_default = True
    if args.remote_exporter_build and (not args.remote_input or args.installed_bundle):
        parser.error('--remote-exporter-build requires source-mode --remote-input')
    if args.context_default:
        if args.double_click_default:
            parser.error('--context-default and --double-click-default are separate input paths')
        args.direct_default = True
    if args.context_menu and args.direct_default:
        parser.error('--context-menu exercises the explicit application chooser')
    if args.preview_open_with and (args.context_menu or args.direct_default):
        parser.error('--preview-open-with exercises a separate entry to the explicit application chooser')
    if args.chooser_keyboard and args.direct_default:
        parser.error('--chooser-keyboard requires the explicit application chooser')
    if args.compact_chooser and not args.chooser_keyboard:
        parser.error('--compact-chooser requires --chooser-keyboard')
    if args.orca_runtime and not args.chooser_keyboard:
        parser.error('--orca-runtime requires --chooser-keyboard')
    if args.orca_debug and not args.orca_runtime:
        parser.error('--orca-debug requires --orca-runtime')
    if args.default_resize and not args.default_applications:
        parser.error('--default-resize requires --default-applications')
    if args.settings_defaults and not args.direct_default:parser.error('--settings-defaults requires --direct-default')
    if args.rapid_settings_search and not args.settings_defaults:
        parser.error('--rapid-settings-search requires --settings-defaults')
    if args.cancel_prepared_default and not(args.direct_default and args.replay_default):parser.error('--cancel-prepared-default requires --direct-default --replay-default')
    if args.cancel_prepared_default and args.installed_bundle:
        parser.error('The Shell cancellation fixture requires a workspace run')
    product_root = ROOT
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    bundle = None
    if args.installed_bundle:
        from releasectl import Releases

        store, version = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(version)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', version, '--']
        release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
    run=verification_root(ROOT)/f'open-with-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    desktop=run/'desktop';home=run/'home';home.mkdir();fixture=home/'Documents';fixture.mkdir();source=fixture/'literal 中文.txt';source.write_text('original content')
    if args.preview_open_with:
        other_preview_file = fixture/'second preview source.txt'
        other_preview_file.write_text('This selected file must not be opened.')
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
'''.replace('ROOT_SCRIPTS',repr(str(product_root/'scripts'))))
    sources=[product_root/Path(__file__).relative_to(ROOT),*[p for folder in ('shell','files')for p in (product_root/folder).glob('*')if p.is_file()],*[product_root/'scripts'/n for n in ('application_content.py','application_service.py','application_exec_gate.py','application_journal.py','content_open_worker.py','content_handlers.py','mime_preferences.py','mime_preferences_worker.py','mime_associations.py','desktop_catalog.py','run-session.py')],product_root/'crates/luma-compositor/src/control.rs',product_root/'crates/luma-compositor/src/window_layout.rs']
    sources.extend([product_root/'ui/tokens.json', *sorted((product_root/'ui/Luma').glob('*')),
                    product_root/'scripts/filename_jump.py', product_root/'scripts/validation_dock.py',
                    product_root/'scripts/validation_shell_supervision.py'])
    if args.context_menu or args.chooser_keyboard or args.default_resize:
        sources.extend((product_root/'scripts/verify-shell-accessibility.py', product_root/'tests/clients/atspi_probe.py'))
    if args.orca_runtime:
        sources.extend((product_root/'scripts/validation_orca.py', product_root/'scripts/orca_runtime.py'))
    if args.settings_defaults:
        sources.extend(p for p in (product_root/'settings').glob('*') if p.is_file())
        sources.extend(product_root/'scripts'/name for name in (
            'default_applications_model.py', 'default_applications_worker.py'))
    qt_inputs = runpy.run_path(str(product_root/'scripts/qt_runtime.py'))['BUILD_INPUTS']
    sources=list(dict.fromkeys([*sources,*(product_root/name for name in qt_inputs),*sorted((product_root/'crates/luma-compositor/src').rglob('*.rs'))]))
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(remote=args.remote_input,scope='actual Files selection and Shell Open With confirmation through original Core receipts and managed content execution',checks=[],sources={str(p.relative_to(product_root)):sha(p)for p in sources},references=_transport.reference_processes(),gpu_validation=False,default_applications=args.default_applications,direct_default=args.direct_default,double_click_default=args.double_click_default,replay_default=args.replay_default,cancel_prepared_default=args.cancel_prepared_default,settings_defaults=args.settings_defaults,context_default=args.context_default)
    if bundle:
        result['installed_bundle'] = dict(name=version, commit=bundle['commit'], profile=bundle['profile'])
        result['verifier_sha256'] = sha(Path(__file__))
    drivers = [Path(__file__), ROOT/'scripts/validation.py', ROOT/'scripts/validation_remote.py',
               ROOT/'scripts/control_client.py', ROOT/'scripts/validation_dock.py',
               ROOT/'scripts/validation_shell_supervision.py']
    if args.context_menu or args.chooser_keyboard or args.default_resize:
        drivers.extend((ROOT/'scripts/verify-shell-accessibility.py', ROOT/'tests/clients/atspi_probe.py'))
    if args.orca_runtime:
        drivers.extend((ROOT/'scripts/validation_orca.py', ROOT/'scripts/orca_runtime.py'))
        result.update(orca=args.orca_runtime.resolve().parent.name, orca_debug=args.orca_debug)
    if args.settings_defaults:
        drivers.append(ROOT/'scripts/default_applications_validation.py')
    result['driver_sha256'] = {str(p.relative_to(ROOT)): sha(p) for p in drivers}
    process=None;session=None;control=None
    accessibility_lifetime = ExitStack()
    chooser_actor = speech = None
    focus_report = run/'atspi-handler-focus'
    default_handler = 'Document Probe (Default)'
    def read(path):return json.loads(path.read_text())if path.exists()else{}
    def check(name,**values):result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
    remote=None;owned={}
    def own(pid):
        if pid and pid not in owned:
            value=_transport.identity(pid)
            if value:owned[pid]=value
    snapshots=run/'source-inputs';snapshots.mkdir()
    for source_path in sources:
        dest=snapshots/source_path.relative_to(product_root);dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(source_path.read_bytes())
    try:
        flags=['--with-remote']if args.remote_input else[]
        if args.remote_exporter_build:
            flags += ['--remote-exporter-build', str(args.remote_exporter_build.resolve(strict=True))]
        result['context_menu']=args.context_menu
        result['multi_window_default'] = args.multi_window_default
        result['preview_open_with'] = args.preview_open_with
        result['chooser_keyboard'] = args.chooser_keyboard
        launch_env=dict(os.environ,HOME=str(home))
        if args.chooser_keyboard:
            data_dir = run/'chooser-data'
            data_dir.mkdir()
            (data_dir/'mime').symlink_to('/usr/share/mime', target_is_directory=True)
            (data_dir/'glib-2.0').symlink_to('/usr/share/glib-2.0', target_is_directory=True)
            launch_env['XDG_DATA_DIRS'] = str(data_dir)
        if args.preview_open_with:
            from content_handlers import identity

            original = run/'original-preview.txt'
            original.write_text('Previewed document')
            link = run/'linked-preview.txt'
            link.symlink_to(original)
            frozen = dict(uri=link.as_uri(), identity=identity(link.lstat()),
                          target_identity=identity(original.stat()))
            replacement = run/'replacement-preview.txt'
            replacement.write_text('Replacement document')
            replacement.replace(original)
            worker = subprocess.run([sys.executable, str(product_root/'scripts/content_open_worker.py')],
                                    input=json.dumps(dict(sources=[frozen])), capture_output=True,
                                    text=True, env=launch_env, timeout=12, check=True)
            refusal = json.loads(worker.stdout)
            assert refusal['status'] == 'error' and 'previewed file changed' in refusal['message'], refusal
            check('the real application lookup rejects a changed preview target despite the unchanged symlink',
                  refusal=refusal)
        if args.context_menu or args.chooser_keyboard or args.default_resize:
            launch_env['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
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
            result.setdefault('private_sources',{})[verification_path(ROOT, module)]=sha(module)
            launch_env['PYTHONPATH']=str(hook)
        process=subprocess.Popen([*launcher,'--output-dir',str(desktop),*flags],env=verifier_session_env(launch_env),stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return read(desktop/'session.json')
        session=wait(ready,'owned session',40);result['core']=session['compositor_build'];result['qt']=session['qt_build']
        if bundle:
            release_checks['verify_compositor'](session, product_root, bundle)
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
            result.setdefault('private_sources',{})[verification_path(ROOT, module)]=sha(module)
            argv.insert(1,'PYTHONPATH='+str(gate))

        install_fixture_entry(desktop/'data','org.luma.Files.desktop','Files',argv,visible=True,app_ids=['org.luma.Files'])
        chooser_icon = None
        icon_color = (219, 13, 173)
        if args.chooser_keyboard:
            chooser_icon = run/'document-app.png'
            Image.new('RGB', (32, 32), icon_color).save(chooser_icon)
        entry=install_fixture_entry(desktop/'data','org.luma.OpenProbe.desktop','Document Probe',probe_argv,visible=False,app_ids=['org.luma.OpenProbe'],icon=chooser_icon)
        entry.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in entry.read_text().splitlines())+'\nMimeType=text/plain;\n')
        config=desktop/'config';config.mkdir(exist_ok=True);(config/'mimeapps.list').write_text('[Default Applications]\ntext/plain=org.luma.OpenProbe.desktop;\n[Added Associations]\ntext/plain=org.luma.OpenProbe.desktop;\n')
        if args.settings_defaults:
            from default_applications_validation import verify
            result['rapid_settings_search'] = args.rapid_settings_search
            verify(desktop,run,home,probe_argv,ev,state,read,check,result,own,remote=remote,
                   rapid_search=args.rapid_settings_search)
        def ready_launcher():
            ui = read(desktop/'shell-state.json')
            button = ui.get('switcher_ui', {}).get('buttons', {}).get('launcher')
            if not (ui.get('application_service_ready') and button and button.get('visible') and button.get('enabled')):
                return None
            dock = next((w for w in state()['windows'] if w.get('shell_panel') == 'dock' and w['visible']), None)
            if dock and button['width'] > 0 and button['height'] > 0:
                return dock, button

        dock, button = wait(ready_launcher, 'visible Dock launcher and ready application directory')
        ev('mousemove', round(dock['x'] + button['x'] + button['width']/2),
           round(dock['y'] + button['y'] + button['height']/2), 'click', 1)
        wait(lambda:read(desktop/'shell-state.json').get('catalog_popup_visible')and read(desktop/'shell-state.json').get('switcher_ui',{}).get('catalog_popup_native_focused'),'catalog popup original native focus');ev('key','ctrl+a');ev('type','--clearmodifiers','Files');wait(lambda:read(desktop/'shell-state.json').get('catalog_query')=='Files','actual Files search')
        entries=read(desktop/'shell-state.json')['filtered_catalog'];index=next(i for i,row in enumerate(entries)if row['desktop_id']=='org.luma.Files.desktop')
        for _ in range(index+1):ev('key','Down')
        ev('key','Return')
        def files():
            value=read(desktop/'files-state.json');own(value.get('worker_pid'));return value
        f=wait(lambda:files()if files().get('rows')and not files().get('busy')and files().get('ui',{}).get('listing')else None,'Files listing',20)
        w=wait(lambda:next((w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible']),None),'Files visible')
        if bundle:
            release_checks['verify_qt'](w['pid'], product_root, 'files/main.py')
            check('the running Files and compositor binaries come from the validated installed archive')
        listing=f['ui']['listing'];ev('mousemove',round(w['x']+listing['x']+100),round(w['y']+listing['y']+24))
        if not args.context_menu and not(args.direct_default and args.double_click_default):ev('click',1)
        def chooser():
            value=read(desktop/'shell-state.json').get('content_open',{});own(value.get('worker_pid'));own(value.get('defaults',{}).get('worker_pid'));return value
        def dialog():return next((w for w in state()['windows']if w.get('shell_panel')=='content_dialog'and w['visible']),None)

        def chooser_ready():
            value = chooser()
            ui = value.get('ui', {})
            return value if (value.get('request') and ui.get('open', {}).get('enabled')
                             and ui.get('request') == value['request'] and not value.get('busy') and dialog()) else None

        def observe_accessibility():
            focus_report.mkdir()
            access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            probe = access(session, focus_report)
            accessibility_lifetime.callback(probe.close)
            return probe

        if args.orca_runtime:
            from validation_orca import OrcaSpeech

            chooser_actor = observe_accessibility()
            wait(lambda: chooser_actor.request('locate'), 'the original Shell accessibility application')
            subscriptions = {'object:statechanged:focused', 'window:activate'}

            def registered_a11y_events():
                return {event.casefold().replace('-', '').rstrip(':')
                        for event in chooser_actor.request('registered_event_types')}

            assert not subscriptions & registered_a11y_events(), 'the private session already has a focus listener'
            speech = OrcaSpeech(args.orca_runtime, session, run)
            spoken = result['chooser_speech'] = {}

            def close_speech():
                def wake_reader():
                    with suppress(Exception):
                        ev('key', 'Down')

                spoken['cleanup'] = speech.close(wake=wake_reader)

            accessibility_lifetime.callback(close_speech)
            spoken['startup'] = speech.start(key_echo=False, debug=args.orca_debug)
            wait(lambda: subscriptions <= registered_a11y_events(),
                 'Orca subscribes to focus and window activation')

            def hear_default_choice(checkpoint, action):
                handler = chooser_actor.node(default_handler, 'list item', focused=True, selected=True)
                spoken[action] = speech.hear(checkpoint, default_handler)
                check('Orca reads the default choice on opening, without navigating the list',
                      action=action, handler=handler)

        def resize_output(width, height):
            environment = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
            subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), str(width), str(height)],
                           env=environment, check=True, timeout=10)

            def applied():
                output, = state()['outputs']
                return ((output['width'], output['height']) == (width, height)
                        and output['configuration_id'] == output['presented_configuration_id'])

            wait(applied, 'Core applies the requested host size')

        def compact_controls(request):
            current, window = chooser(), dialog()
            result['compact_observation'] = dict(
                window=window, same_request=current.get('request') == request,
                busy=current.get('busy'), selected=current.get('selected'), ui=current.get('ui'))
            if not window or current.get('request') != request or current.get('busy'):
                return None
            if window['width'] > 320 or window['height'] > 240:
                return None
            for name in ('defaults', 'cancel', 'open'):
                box = current['ui'][name]
                left, top = window['x'] + box['x'], window['y'] + box['y']
                if not (0 <= box['x'] < box['x'] + box['width'] <= window['width']
                        and 0 <= box['y'] < box['y'] + box['height'] <= window['height']
                        and 0 <= left < left + box['width'] <= 320 and 0 <= top < top + box['height'] <= 240):
                    return None
            return window

        def menu_opening(keyboard=False):
            row = files()['selected'] if keyboard else 0
            if keyboard:
                ev('key', 'shift+F10')
            else:
                ev('click', 3)
            wait(lambda: (ui := files().get('ui', {})).get('contextVisible') and ui['contextRow'] == row,
                 'the original Files row menu is open')

        def menu_point(action, *, focused=False):
            previous = None
            changed_at = time.monotonic()

            def settled():
                nonlocal previous, changed_at
                entries = files().get('ui', {}).get('contextEntries', [])
                if entries != previous:
                    previous, changed_at = entries, time.monotonic()
                if time.monotonic() - changed_at < .1:
                    return None
                boxes = [item['geometry'] for item in entries]
                if any(first['y'] + first['height'] > second['y'] for first, second in zip(boxes, boxes[1:])):
                    return None
                return next((item['geometry'] for item in entries if item['text'] == action
                             and item['geometry']['enabled'] and (not focused or item['geometry']['focused'])), None)

            box = wait(settled, f'{action} has settled in the Files row menu')
            offset = w['geometry_offset']
            return (round(w['x'] - offset['x'] + box['x'] + box['width']/2),
                    round(w['y'] - offset['y'] + box['y'] + box['height']/2))

        keyboard = args.context_default == 'keyboard'

        def invoke_default():
            menu_opening(keyboard)
            point = menu_point('Open', focused=keyboard)
            if keyboard:
                ev('key', 'Return')
            else:
                ev('mousemove', *point, 'click', 1)

        if args.direct_default:
            if args.context_default:
                menu_opening(keyboard)
                point = menu_point('Open', focused=keyboard)
                capture(session['display'], session['xauthority'], run/'context-default.png', session['host_window'])
                if keyboard:
                    ev('keydown', 'Return')
                    release = ('keyup', 'Return')
                else:
                    ev('mousemove', *point, 'mousedown', 1)
                    release = ('mouseup', 1)
                changed = fixture/'watched while Open is held'
                try:
                    wait(lambda: files()['ui'].get('contextOpenArmed'), 'actual Open press has a native input receipt')
                    generation = files()['generation']
                    changed.touch()
                    wait(lambda: (f := files())['generation'] > generation and not f['ui']['contextVisible']
                         and not f['ui']['contextOpenArmed'], 'directory refresh cancels the held Open')
                    wait(lambda: (f := files()) and not f['busy']
                         and any(row['name'] == changed.name for row in f['rows']),
                         'Files finishes displaying the changed directory before the next mutation')
                finally:
                    ev(*release)
                    removal_generation = files()['generation']
                    changed.unlink(missing_ok=True)
                wait(lambda: (f := files())['generation'] > removal_generation
                     and f['ui']['listingFocused'] and not f['busy'] and len(f['rows']) == 1,
                     'the original file list has settled after the cancelled press')
                assert not chooser().get('request') and not any(
                    row.get('content_source') for row in state()['launch_intents']['recent'])
                assert not any(row['desktop_id'] == 'org.luma.OpenProbe.desktop'
                               for row in read(desktop/'application-service-state.json')['launches'])
                check('directory refresh dismisses an armed context Open and the original release starts no application')
                if not keyboard:
                    ev('mousemove', round(w['x'] + listing['x'] + 100), round(w['y'] + listing['y'] + 24))
                invoke_default()
            elif args.double_click_default:
                if args.remote_input:ev('click',1);time.sleep(.09);ev('click',1)
                else:ev('click','--repeat',2,'--delay',90,1)
            else:ev('key','ctrl+o')
        else:
            if speech:
                opened_speech = speech.checkpoint()
            if args.context_menu:
                menu_opening()
                ev('mousemove', *menu_point('Open With…'), 'click', 1)
                action = 'context Open With'
            elif args.preview_open_with:
                ev('key', 'ctrl+a')
                wait(lambda: len(files()['selected_rows']) == 2, 'both original documents are selected')

                def open_preview():
                    ev('key', 'space')
                    def ready():
                        view = files()
                        preview, ui = view['preview'], view['ui']
                        return (ui if preview.get('name') == source.name and preview['status'] == 'ready'
                                and ui['previewOpened'] and ui['previewOpenWith']['enabled'] else None)
                    return wait(ready, 'the original Quick Preview and its Open With control')

                def click_preview(box):
                    offset = w['geometry_offset']
                    ev('mousemove', round(w['x'] - offset['x'] + box['x'] + box['width']/2),
                       round(w['y'] - offset['y'] + box['y'] + box['height']/2), 'click', 1)

                preview = open_preview()
                click_preview(preview['previewClose'])
                wait(lambda: not files()['ui']['previewOpened'] and files()['ui']['listingFocused'],
                     'the original Close control returns focus to Files')
                assert not chooser().get('request') and len(files()['selected_rows']) == 2
                click_preview(open_preview()['previewOpenWith'])
                wait(lambda: not files()['ui']['previewOpened'], 'Open With dismisses the original preview')
                action = 'Quick Preview Open With'
            else:
                ev('key','ctrl+alt+o')
                action = 'Ctrl+Alt+O'
            c=wait(chooser_ready,'actual content confirmation ready',20)
            assert str(source.as_uri())in c['files'] or str(source)in c['files']
            if args.preview_open_with:
                assert c['files'].splitlines() in ([str(source)], [source.as_uri()])
                assert len(files()['selected_rows']) == 2
            assert c['handlers'][c['selected']]['desktop_id']=='org.luma.OpenProbe.desktop'
            before=read(desktop/'application-service-state.json');assert not any(v['desktop_id']=='org.luma.OpenProbe.desktop'for v in before['launches'])
            check(f'real Files {action} resolves the fixed selected file and shows a NoDisplay handler without executing it',chooser=c)
            if speech:
                hear_default_choice(opened_speech, 'first_open')
            if args.compact_chooser:
                original_output = state()['outputs'][0]
                original_request = c['request']
                original_dialog = dialog()
                assert 0 < original_dialog['height'] < 400, original_dialog

                def open_point(view, window):
                    box = view['ui']['open']
                    return (round(window['x'] + box['x'] + box['width']/2),
                            round(window['y'] + box['y'] + box['height']/2))

                def held_launches():
                    return read(desktop/'shell-state.json')['launch_actions']['presses']

                original_point = open_point(c, original_dialog)
                ev('mousemove', *original_point, 'mousedown', 1)
                try:
                    wait(lambda: held_launches() == 1, 'the actual Open press is armed')
                    resize_output(1040, 660)

                    def moved_open():
                        current = chooser_ready()
                        window = dialog()
                        if not current or current['request'] != original_request or window['id'] != original_dialog['id']:
                            return None
                        point = open_point(current, window)
                        return point if point != original_point else None

                    moved = wait(moved_open, 'the same Open button moves with the resized output')
                    wait(lambda: held_launches() == 0, 'moving the Open button withdraws the held pointer launch')
                    ev('mousemove', *moved)
                finally:
                    ev('mouseup', 1)
                assert not any(row['desktop_id'] == 'org.luma.OpenProbe.desktop'
                               for row in read(desktop/'application-service-state.json')['launches'])
                check('a held pointer release on the moved Open button cannot launch; a new confirmation is required')
                ev('key', 'shift+Tab', 'shift+Tab')
                wait(lambda: chooser_ready() and chooser()['ui']['list_focused'],
                     'keyboard navigation returns from Open to the handler list')
                resize_output(320, 240)

                def compact_actions():
                    current = chooser_ready()
                    window = compact_controls(original_request)
                    if not current or not window:
                        return None
                    if window['id'] != original_dialog['id'] or not current['ui']['list_focused']:
                        return None
                    if not any(row['index'] == current['selected'] and row['in_view'] for row in current['ui']['handlers']):
                        return None
                    return window

                check('the chooser fits one handler at the default size and keeps its real actions and focus after a 320×240 resize',
                      original=original_dialog, compact=wait(compact_actions, 'the compact chooser keeps the selected row and all actions visible'))
            if args.chooser_keyboard:
                wait(lambda: chooser_ready() and dialog()['active'] and chooser()['ui']['list_focused'],
                     'opening the application chooser gives its list real keyboard focus')
                ev('key', 'Return')
                wait(lambda: chooser()['ui']['open']['focused'], 'the first Return focuses Open')
                assert not any(v['desktop_id'] == 'org.luma.OpenProbe.desktop'
                               for v in read(desktop/'application-service-state.json')['launches'])
                ev('key', 'Return')
                check('initial application list focus lets the first Return focus Open and the second confirm')
            else:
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
            ev('key','ctrl+Down')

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
        if args.compact_chooser:
            resize_output(original_output['width'], original_output['height'])
        check('the original file request settles after its actual default target maps'if args.direct_default else'the accepted content window maps before its original confirmation is withdrawn')
        if args.replay_default and not args.cancel_prepared_default:
            wait(lambda:any(text in files().get('open_message','')for text in ('receipt_unavailable','gesture_consumed')),'same original File process replay is actually refused',15)
            service=read(desktop/'application-service-state.json')
            assert sum(row['desktop_id']=='org.luma.OpenProbe.desktop'and row.get('pid')is not None for row in service['launches'])==1
            captured=read(run/'source-replay/actual-source.json');assert captured['pid']==w['pid']and captured['request']['activation']==dict(press=source_binding['press'],release=source_binding['release'])
            check('the original Files process replays its original complete selection and consumed receipt pair without new input; Core refuses and no second target process starts',captured=captured,refusal=files()['open_message'])
        def select_files(all_files=False):
            w=next(w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible'])
            activate_window_menu(control, desktop, w['id'], ev)
            wait(lambda: files().get('ui', {}).get('nativeFocused'), 'actual Files focus before selecting contents')
            f=files();listing=f['ui']['listing']
            ev('mousemove',round(w['x']+listing['x']+100),round(w['y']+listing['y']+24),'click',1)
            wait(lambda: files()['selected_rows'] == [0], 'click selects only the first file row')
            if all_files:
                ev('key','ctrl+a')
                wait(lambda: len(files()['selected_rows']) == len(files()['rows']), 'all original file rows are selected')

        def focus_selection(all_files=False, *, read_default=False, ready=chooser_ready):
            select_files(all_files)
            if read_default:
                checkpoint = speech.checkpoint()
            ev('key','ctrl+alt+o')
            view = wait(ready,'next actual content confirmation',15)
            if read_default:
                hear_default_choice(checkpoint, 'reopen')
            return view
        def click_dialog(name, *, snapshot=None):
            c, d = snapshot or (chooser(), dialog())
            b = c['ui'][name]
            ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
        def launches():return [row for row in read(desktop/'application-service-state.json').get('launches',[])if row['desktop_id']=='org.luma.OpenProbe.desktop']
        if args.chooser_keyboard:
            unhandled = fixture/'00-unhandled.bin'
            unhandled.write_bytes(bytes(range(256)))
            wait(lambda: len(files()['rows']) == 2 and not files()['busy']
                 and files()['rows'][0]['name'] == unhandled.name, 'the unsupported document is listed first')
            select_files()
            if speech:
                empty_speech = speech.checkpoint()
            ev('key', 'ctrl+alt+o')
            message = 'No installed application can open this selection.'

            def empty_focused():
                view = chooser()
                ui = view.get('ui', {})
                return (view if dialog() and view.get('message') == message and not view.get('busy')
                        and not view.get('handlers') and ui.get('cancel', {}).get('focused')
                        and not ui.get('open', {}).get('enabled') else None)

            empty = wait(empty_focused, 'the empty application chooser focuses Cancel')
            assert empty['files'] == str(unhandled)
            if speech:
                assert chooser_actor.node('Cancel', 'push button', focused=True)['description'] == message
                spoken['empty'] = speech.hear(empty_speech, message)
                check('Orca explains that no application can open the selection before Cancel is pressed')
            elif not args.remote_input:
                access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = access(session, run)
                try:
                    assert actor.node('Cancel', 'push button', focused=True)['description'] == message
                finally:
                    actor.close()
            ev('key', 'space')
            wait(lambda: not chooser().get('request') and files()['ui']['nativeFocused'],
                 'Cancel returns keyboard focus to the original Files window')
            assert len(launches()) == 1 and files()['rows'][files()['selected']]['name'] == unhandled.name
            check('an empty chooser focuses Cancel, explains the missing handler and preserves the Files selection')
            unhandled.unlink()
            wait(lambda: len(files()['rows']) == 1 and not files()['busy'], 'the unsupported fixture is removed')
        if args.context_menu:
            select_files()
            menu_opening()
            accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            actor = accessibility(session, run)
            try:
                wait(lambda: actor.request('retarget', pid=w['pid']), 'the original Files AT-SPI application')
                actor.press('Open', 'menu item')
                c = wait(chooser_ready, 'the AT-SPI Open action reaches explicit application confirmation')
                assert str(source) in c['files'] and len(launches()) == 1
                click_dialog('cancel')
                wait(lambda:not chooser().get('request'),'AT-SPI Open confirmation closes')
                check('AT-SPI Press on Open reaches the chooser without triggering a direct launch')
            finally:
                actor.close()
        if args.context_default:
            html = fixture/'second.html'
            prefs = config/'mimeapps.list'
            original_entry, original_prefs = entry.read_bytes(), prefs.read_bytes()
            handler = install_fixture_entry(desktop/'data', 'org.luma.HtmlProbe.desktop', 'HTML Probe',
                                            probe_argv, visible=False, app_ids=['org.luma.OpenProbe'])
            handler.write_text('\n'.join(line + ' %F' if line.startswith('Exec=') else line
                                         for line in handler.read_text().splitlines()) + '\nMimeType=text/html;\n')
            try:
                entry.write_bytes(original_entry.replace(b'MimeType=text/plain;', b'MimeType=text/plain;text/html;'))
                prefs.write_text('[Default Applications]\ntext/plain=org.luma.OpenProbe.desktop;\n'
                                 'text/html=org.luma.HtmlProbe.desktop;\n[Added Associations]\n'
                                 'text/html=org.luma.OpenProbe.desktop;org.luma.HtmlProbe.desktop;\n')
                html.write_text('<!doctype html><html><title>Second document</title></html>\n')
                wait(lambda: len(files()['rows']) == 2 and not files()['busy'], 'both mixed-type files are listed')
                select_files(True)
                invoke_default()
                c = wait(chooser_ready, 'context Open with different defaults falls back to the chooser')
                assert set(c['files'].splitlines()) == {str(html), str(source)}
                assert not any(row['default'] for row in c['handlers']) and len(launches()) == 1
                assert not any(row['desktop_id'] == 'org.luma.HtmlProbe.desktop'
                               for row in read(desktop/'application-service-state.json')['launches'])
                click_dialog('cancel')
                wait(lambda: not chooser().get('request'), 'mixed-type chooser cancels without launching')
                check('Open on a mixed selection with different preferred apps reaches the common handler chooser')
            finally:
                html.unlink(missing_ok=True)
                handler.unlink()
                entry.write_bytes(original_entry)
                prefs.write_bytes(original_prefs)
            wait(lambda: len(files()['rows']) == 1 and not files()['busy'], 'the private mixed fixture is removed')
        if args.preview_open_with:
            other_preview_file.unlink()
            wait(lambda: len(files()['rows']) == 1 and not files()['busy'], 'the second preview fixture is removed')
        c=focus_selection();click_dialog('cancel');wait(lambda:not chooser().get('request'),'actual Cancel closes')
        assert len(launches())==1
        check('actual Cancel withdraws the fixed request without another application launch')
        c=focus_selection();source.write_text('changed while the application confirmation is visible')
        if speech:
            original_dialog = dialog()['id']
            assert dialog()['active']
            error_checkpoint = speech.checkpoint()
            events = chooser_actor.request('events')
            error_mark = events[-1]['sequence'] if events else 0
        click_dialog('open')
        failed=wait(lambda:next((row for row in launches()if row['instance']!=launched['instance']and row['execution_state']=='exec_failed'),None),'changed source refused by actual worker gate',15)
        assert not(desktop/'applications'/failed['instance']/'probe.json').exists()
        error_message = wait(lambda: message if 'changed before execution' in (message := chooser().get('message', '')) else None,
                             'visible content change failure')
        check('source changes after the actual dialog opens refuse target execution and show the original gate error',failed=failed)
        if speech:
            try:
                spoken['refused_open'] = speech.hear(error_checkpoint, error_message)
            finally:
                result['refusal_synthesis'] = speech.synthesis_events_since(error_checkpoint, error_message)
            standard = 'object:announcement' in registered_a11y_events()
            events = chooser_actor.request('events', after=error_mark)
            delivered = [event for event in events if event['member'] == 'Announcement'
                         and event['args'][3] == error_message]
            if standard:
                assert len(delivered) == 1 and delivered[0]['args'][1:3] == [1, 0], delivered
                notice = chooser_actor.node(error_message, 'label')
                assert notice['service'] == delivered[0]['sender'] and notice['path'] == delivered[0]['path']
            else:
                assert not delivered
                notice = chooser_actor.node(error_message, 'notification')
                delivered = [event for event in events if event['sender'] == notice['service']
                             and event['path'] == notice['path'] and event['member'] == 'StateChanged'
                             and event['args'][:2] == ['showing', 1]]
                assert len(delivered) == 1, delivered
            assert 'focused' not in notice['states']
            open_control = chooser_actor.node('Open', 'push button', focused=True)
            assert dialog()['id'] == original_dialog and dialog()['active']
            check('Orca speaks the refusal without taking focus away from the original chooser',
                  notice=notice, standard=standard, events=delivered, open_control=open_control)
        if args.compact_chooser:
            resize_output(320, 240)
            error_window = wait(lambda: compact_controls(c['request']), 'the error leaves the compact chooser actions visible')
        if speech:
            ev('key', 'Escape')
        else:
            click_dialog('cancel')
        wait(lambda:not chooser().get('request'),'failed request cancelled')
        if speech:
            wait(lambda: files()['ui']['nativeFocused'], 'Escape returns focus to the original Files window')
            assert len(launches()) == 2
            check('Escape cancels after the spoken refusal and restores the original Files window')
        if args.compact_chooser:
            check('the compact chooser keeps Cancel available after a real content change failure', compact=error_window)
            resize_output(original_output['width'], original_output['height'])
        second=fixture/'02-second.txt';second.write_text('second original')
        if args.multi_window_default:
            wait(lambda: len(files()['rows']) == 2 and not files()['busy'], 'both documents appear in Files')
            select_files()
            ev('key', 'Super_L+n')

            def other_files():
                return read(desktop/'files-state-2.json')

            def new_window():
                view = other_files()
                if view.get('busy', True) or not view.get('ui', {}).get('nativeFocused'):
                    return None
                return next((row for row in state()['windows'] if row['app_id'] == 'org.luma.Files'
                             and row['id'] != w['id'] and row['active'] and row['mapped'] and row['buffer']), None)

            other = wait(new_window, 'a second Files window has native focus')
            assert other['pid'] == w['pid'] and other['launch_instance_generation'] == w['launch_instance_generation']
            assert [row['name'] for row in other_files()['rows']] == [second.name, source.name]
            ev('key', 'End')
            wait(lambda: other_files()['selected_rows'] == [1], 'second window selects a different file')
            assert files()['selected_rows'] == [0] and not chooser().get('request')
            with socket.socket(socket.AF_UNIX) as caller:
                caller.settimeout(3)
                caller.connect(str(Path(session['runtime'])/'content-open.sock'))
                with caller.makefile('rb') as stream:
                    refusal = json.loads(stream.readline(1024))
            assert refusal['status'] == 'error' and 'caller is unavailable' in refusal['message']
            check('the chooser refuses a same-user caller outside the managed Files process')

            def check_open(origin, expected_file, method):
                before = {app['instance'] for app in launches()}
                if method == 'Super+O':
                    ev('key', 'Super_L+o')
                else:
                    box = files()['ui']['listing']
                    ev('mousemove', round(origin['x'] + box['x'] + 100),
                       round(origin['y'] + box['y'] + files()['ui']['rowHeight']/2))
                    ev('click', 1)
                    time.sleep(.09)
                    ev('click', 1)
                app = wait(lambda: next((row for row in launches() if row['instance'] not in before
                           and row.get('pid') and row.get('instance_generation')), None), 'new document process')
                document = wait(lambda: read(desktop/'applications'/app['instance']/'probe.json'), 'document argument')
                assert document == dict(pid=app['pid'], argv=[str(expected_file)])
                target = wait(lambda: next((row for row in state()['windows'] if row['active'] and row['buffer']
                              and row['pid'] == app['pid']), None), 'the document receives focus')
                assert target['launch_instance_generation'] == app['instance_generation']
                receipt, = [row['content_source'] for row in state()['launch_intents']['recent']
                            if row['instance_generation'] == app['instance_generation']]
                assert receipt['pid'] == origin['pid'] and receipt['window'] == str(origin['id'])
                assert receipt['instance_generation'] == origin['launch_instance_generation']
                assert receipt['press'] != receipt['release']
                wait(lambda: not chooser().get('request'), 'original Files request settled')
                assert [row['instance'] for row in launches() if row['instance'] not in before] == [app['instance']]
                check(f'{method} opens only the document selected in its own Files window',
                      window=origin['id'], document=expected_file.name, receipt=receipt)
                ev('key', 'ctrl+q')
                wait(lambda: not any(row['id'] == target['id'] for row in state()['windows']), 'document closes')

            check_open(other, source, 'Super+O')
            activate_window_menu(control, desktop, w['id'], ev)
            wait(lambda: files()['ui']['nativeFocused'], 'focus returns to the original Files window')
            assert files()['selected_rows'] == [0] and other_files()['selected_rows'] == [1]
            check_open(w, second, 'double-click')
            activate_window_menu(control, desktop, other['id'], ev)
            ev('key', 'ctrl+w')
            wait(lambda: not any(row['id'] == other['id'] for row in state()['windows']), 'second Files window closes')
        raw_name=os.fsencode(fixture)+b'/raw-\xff.txt';fd=os.open(raw_name,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw original');os.close(fd)
        wait(lambda:len(files().get('rows',[]))==3 and not files().get('busy'),'three actual watched files')
        expected = [str(second), str(source), os.fsdecode(raw_name)]
        if args.context_default:
            old_instances = {row['instance'] for row in launches()}
            select_files(True)
            invoke_default()
            batch = wait(lambda: next((row for row in launches() if row['instance'] not in old_instances
                                      and row.get('pid')), None), 'context Open launches the common default once')
            observed = wait(lambda: read(desktop/'applications'/batch['instance']/'probe.json'), 'actual multi-file argv')
            assert observed['argv'] == expected and observed['pid'] == batch['pid'] and dialog() is None
            wait(lambda: not chooser().get('request'), 'the multi-file default request settles')
            check('context Open passes the entire selected group to its shared default, including the raw filename', observed=observed)
        c=focus_selection(True);assert len(c['files'].splitlines())==3
        capture(session['display'],session['xauthority'],run/'chooser.png',session['host_window'])
        alternate=install_fixture_entry(desktop/'data','org.luma.AlternateProbe.desktop','Alternate Probe',probe_argv,visible=False,app_ids=['org.luma.OpenProbe'])
        alternate.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in alternate.read_text().splitlines())+'\nMimeType=text/plain;\n')
        if args.chooser_keyboard:
            almanac = install_fixture_entry(desktop/'data', 'org.luma.AlmanacProbe.desktop', 'Almanac Probe',
                                            probe_argv, mime_types=['text/plain'])
            almanac.write_text('\n'.join(line + ' %F' if line.startswith('Exec=') else line
                                         for line in almanac.read_text().splitlines()) + '\n')
        # Reopen so the actual MIME lookup includes the newly installed handler.
        click_dialog('cancel');wait(lambda:not chooser().get('request'),'original multi selection cancelled')
        c=focus_selection(True, read_default=speech is not None)
        assert len(c['files'].splitlines()) == len(expected), c
        alternative=next(i for i,row in enumerate(c['handlers'])if row['desktop_id']=='org.luma.AlternateProbe.desktop')
        if args.chooser_keyboard:
            primary = next(i for i, row in enumerate(c['handlers']) if row['desktop_id'] == 'org.luma.OpenProbe.desktop')
            key = urlsafe_b64encode(str(chooser_icon).encode()).decode().rstrip('=')
            assert c['handlers'][primary].get('icon_url') == f'image://application-icons/{key}'
            assert c['handlers'][alternative].get('icon_url') == 'image://application-icons/_'

            def painted_icon():
                window = dialog()
                row = next((item for item in chooser()['ui'].get('handlers', []) if item['index'] == primary), None)
                if not window or not row or not row['in_view']:
                    return None
                x, y = round(window['x'] + row['x']), round(window['y'] + row['y'])
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                row_image = frame.crop((x, y, x + round(row['width']), y + round(row['height'])))
                colors = row_image.getcolors(row_image.width * row_image.height)
                return frame if any(color == icon_color and count >= 64 for count, color in colors) else None

            frame = wait(painted_icon, 'the desktop entry icon is painted in the live chooser')
            frame.save(run/'chooser-icons.png')
            check('the chooser paints the registered application icon and uses the shared fallback for an entry without an icon')

            almanac_index = next(i for i, row in enumerate(c['handlers']) if row['desktop_id'] == almanac.name)

            def selection_ready(index):
                view = chooser_ready()
                return (view and view['ui']['list_focused'] and view['selected'] == index
                        and (not args.remote_input or any(row['index'] == index and row.get('focused')
                                                         for row in view['ui']['handlers'])))

            wait(lambda: selection_ready(primary), 'the full chooser starts on the default row')
            launch_count = len(read(desktop/'application-service-state.json')['launches'])
            ev('keydown', 'Return', 'key', 'z', 'keyup', 'Return')
            ev('key', 'shift+a')
            wait(lambda: selection_ready(almanac_index), 'typing after a cancelled Return selects the first A row')
            ev('key', 'l', 't')
            wait(lambda: selection_ready(alternative), 'the application name prefix selects Alternate')
            assert len(read(desktop/'application-service-state.json')['launches']) == launch_count
            check('a typed application prefix selects a matching row without focusing Open or launching the held Return target')

            ev('key', 'Home')
            wait(lambda: selection_ready(primary), 'Home clears the typed prefix and shows the first row')
            ev('key', 'a')
            wait(lambda: selection_ready(almanac_index), 'a new prefix selects the first A row')
            ev('key', 'a')
            wait(lambda: selection_ready(alternative), 'repeating the initial cycles to the next matching application')
            check('repeating an initial cycles through matching applications after ordinary navigation clears the prefix')

            if not args.remote_input or args.orca_runtime:
                if chooser_actor is None:
                    chooser_actor = observe_accessibility()
                events_path = focus_report/'atspi-events.jsonl'
                chooser_actor.node('Alternate Probe', 'list item', focused=True, selected=True)
                before = len(events_path.read_text().splitlines()) if events_path.exists() else 0
                focused = []
                for key, index, name in (('Home', primary, default_handler),
                                         ('End', alternative, 'Alternate Probe')):
                    if speech:
                        checkpoint = speech.checkpoint()
                    ev('key', key)
                    wait(lambda: selection_ready(index), f'the original chooser selects {name}')
                    focused.append(chooser_actor.node(name, 'list item', focused=True, selected=True))
                    if speech:
                        spoken[key] = speech.hear(checkpoint, name)
                accessibility_lifetime.close()
                default, selected = focused
                events = [json.loads(line) for line in events_path.read_text().splitlines()[before:]]
                gains = [event['path'] for event in events if event['member'] == 'StateChanged'
                         and event['args'][:2] == ['focused', 1]]
                assert gains.count(default['path']) == gains.count(selected['path']) == 1, (
                    'a handler received repeat focus while checking the selection', gains, default['path'], selected['path'])
                check('AT-SPI gets one focus gain per selected handler without repeating the row during lookup',
                      alternate=selected, default=default, focus_gains=gains)

                if speech:
                    assert spoken['cleanup']
                    check('Orca speaks the focused application names after Home and End in the original chooser')
        else:
            d=dialog();b=wait(lambda:next((row for row in chooser()['ui'].get('handlers',[])if row['index']==alternative),None),'actual alternative row')
            ev('mousemove',round(d['x']+b['x']+b['width']/2),round(d['y']+b['y']+b['height']/2),'click',1)
        wait(lambda:chooser().get('selected')==alternative and not chooser().get('busy')and chooser()['handlers'][alternative].get('entry_fingerprint'),'selected alternative frozen')
        if args.default_applications:
            count_before=len(read(desktop/'application-service-state.json')['launches'])
            prefs=config/'mimeapps.list';old_preferences=prefs.read_bytes()
            wait(lambda:chooser().get('ui',{}).get('defaults',{}).get('enabled'),'actual Set as Default enabled')
            if args.default_resize:
                output = state()['outputs'][0]
                original = (output['width'], output['height'])
                request = chooser()['request']
                original_dialog = dialog()['id']

                def default_point():
                    view = chooser()
                    window = dialog()
                    if not window or window['id'] != original_dialog or view.get('request') != request:
                        return None
                    box = view.get('ui', {}).get('defaults', {})
                    if box.get('enabled'):
                        return (round(window['x'] + box['x'] + box['width']/2),
                                round(window['y'] + box['y'] + box['height']/2))
                    return None

                first = wait(default_point, 'the original enabled Set as Default button')
                focus_report = run/'atspi-default-press'
                focus_report.mkdir()
                access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = access(session, focus_report)

                def stale_press(*, paused, middle=False):
                    # The registered Shell normally races the control snapshot.
                    # Also queue the release while it cannot observe the resize.
                    with ExitStack() as held:
                        ev('mousemove', *first)
                        if middle:
                            ev('mousedown', 2)
                            held.callback(ev, 'mouseup', 2)
                        ev('mousedown', 1)
                        try:
                            actor.node('Set as Default', 'push button', focused=True)
                            wait(lambda: chooser()['ui']['defaults'].get('pressed'), 'the chooser receives the held pointer')
                            down = control.request('metrics')
                            assert down['pointer_buttons_pressed'] == down['pointer_internal_pressed_count'] == 1 + middle
                            edge = down['shell_input']['last']
                            assert (edge['kind'], edge['code'], edge['state']) == ('button', 0x110, 1)
                            assert down['shell_registration']['pid'] == session['shell_pid']
                            evidence = dict(original=first, shell_paused=paused, middle_first=middle,
                                            issued_at_press=down['shell_input']['issued'],
                                            revoked_before=down['shell_input']['revoked'])
                            result.setdefault('default_resize', []).append(evidence)
                            if paused:
                                held.enter_context(paused_process(session['shell_pid']))
                            resize_output(original[0] - 40, original[1])
                            moved = wait(lambda: point if (point := default_point()) and point != first else None,
                                         'Set as Default moves with the same chooser and selection')
                            evidence['moved'] = moved
                            ev('mousemove', *moved)
                        finally:
                            ev('mouseup', 1)

                        def released():
                            m = control.request('metrics')
                            if (m['pointer_buttons_pressed'] == m['pointer_internal_pressed_count']
                                    == m['shell_input']['held_gestures'] == int(middle)):
                                return m

                        up = wait(released, 'Core processes the original left release', 2)
                        evidence.update(issued_at_release=up['shell_input']['issued'], revoked_after=up['shell_input']['revoked'])
                        assert up['shell_registration'] == down['shell_registration']
                        if paused:
                            assert chooser()['ui']['defaults']['pressed']
                    wait(lambda: not chooser()['ui']['defaults']['pressed'], 'the original button is released')
                    try:
                        wait(lambda: prefs.read_bytes() != old_preferences or chooser()['defaults']['busy'],
                             'stale pointer release starts a default preference write', timeout=2)
                    except AssertionError:
                        pass
                    else:
                        raise AssertionError('releasing the stale pointer on the moved button started a default preference write')
                    assert chooser()['request'] == request and prefs.read_bytes() == old_preferences
                    assert evidence['issued_at_press'] == evidence['issued_at_release'], (
                        'the old release still received a Shell input receipt', evidence)
                    assert evidence['revoked_after'] > evidence['revoked_before'] and up['shell_input']['last'] != edge
                    resize_output(*original)
                    wait(lambda: default_point() == first, 'Set as Default returns to its initial position')

                try:
                    stale_press(paused=False)
                    stale_press(paused=True)
                    stale_press(paused=True, middle=True)
                finally:
                    actor.close()
                check('Set as Default rejects a moved press even when Core receives button-up before Shell can react')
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
            if args.default_resize:
                ev('key', 'Tab')
                wait(lambda: chooser()['ui']['defaults'].get('focused'), 'Tab focuses Set as Default')
                ev('key', 'space')
            else:
                click_dialog('defaults')
            wait(lambda:'changed since'in chooser().get('defaults',{}).get('message',''),'actual stale preference error',15)
            assert prefs.read_bytes()==externally_edited
            check('an actual external MIME configuration edit refuses stale Set as Default and keeps the external bytes')
            click_dialog('cancel');wait(lambda:not chooser().get('request'),'conflicting chooser closes')
            c=focus_selection(True);assert c['handlers'][c['selected']]['desktop_id']=='org.luma.AlternateProbe.desktop'
        old_instances={row['instance']for row in read(desktop/'application-service-state.json')['launches']};click_dialog('open')
        multiple=wait(lambda:next((row for row in read(desktop/'application-service-state.json')['launches']if row['desktop_id']=='org.luma.AlternateProbe.desktop'and row['instance']not in old_instances and row.get('pid')),None),'separate actual multiple document instance',15)
        observed=wait(lambda:read(desktop/'applications'/multiple['instance']/'probe.json'),'multiple literal argv')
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

        def replacement_chooser():
            view = chooser_ready()
            window = dialog() if view else None
            if not window or window['pid'] != new_shell or not window['active'] or not window['mapped'] or not window['buffer']:
                return None
            # Open can be enabled before the list is laid out. The keyboard fixture
            # fits on the restored output. Other runs can include more installed handlers.
            ui = view['ui']
            rows = sorted((row for row in ui['handlers'] if row['in_view']), key=lambda row: row['index'])
            if (not ui['visible'] or not ui['list_focused']
                    or (args.chooser_keyboard and [row['index'] for row in rows] != list(range(len(view['handlers']))))
                    or not any(row['index'] == view['selected'] and row['focused'] for row in rows)):
                return None
            bottom = 0
            for row in rows:
                if not (0 <= row['x'] < row['x'] + row['width'] <= window['width']
                        and bottom <= row['y'] < row['y'] + row['height']):
                    return None
                bottom = row['y'] + row['height']
            cancel, button = ui['cancel'], ui['open']
            if not all(0 <= box['x'] < box['x'] + box['width'] <= window['width']
                       and bottom <= box['y'] < box['y'] + box['height'] <= window['height']
                       for box in (cancel, button)):
                return None
            # The same form margin anchors the action row at the right and bottom.
            margin = window['width'] - button['x'] - button['width']
            if (abs(window['height'] - cancel['y'] - cancel['height'] - margin) > 1
                    or window['id'] not in control.request('metrics')['presented_windows']):
                return None
            return view, window

        c, window = focus_selection(True, ready=replacement_chooser)
        if args.default_applications:assert c['handlers'][c['selected']]['desktop_id']=='org.luma.AlternateProbe.desktop'and c['handlers'][c['selected']]['default']
        click_dialog('cancel', snapshot=(c, window))
        wait(lambda:not chooser().get('request'),'new Shell chooser can cancel')
        check('actual Shell SIGKILL withdraws the original request and its replacement reclaims the stale endpoint while the original Files stays alive',old_shell=old_shell,new_shell=new_shell)
        w=next(w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['visible'])
        activate_window_menu(control, desktop, w['id'], ev)
        wait(lambda: files().get('ui', {}).get('nativeFocused'), 'actual Files focus before Ctrl+Q')
        ev('key','ctrl+q')
        wait(lambda:any(row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==original_files['pid']and row.get('exit_code')==0 for row in read(desktop/'application-service-state.json')['launches']),'Files normal exit',15)
        for target in sorted([w for w in state()['windows']if w['app_id']=='org.luma.OpenProbe'and w['visible']],key=lambda row:row['id'],reverse=True):
            ev('mousemove',target['x']+30,target['y']+40,'click',1);ev('key','ctrl+q')
            wait(lambda:not any(w['id']==target['id']and w['mapped']for w in state()['windows']),'actual target normal close',10)
        check('original Files and all managed content targets close using real Ctrl+Q')
        result['final_core']=control.state();capture(session['display'],session['xauthority'],run/'final.png',session['host_window']);result['passed']=True
    except BaseException:
        result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
        if session:result['failure_shell']=read(desktop/'shell-state.json');result['failure_service']=read(desktop/'application-service-state.json')
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as error:result['capture_error']=str(error)
    finally:
        accessibility_lifetime.close()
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
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']};result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==v['start_ticks']for pid,v in result['references'].items());result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(product_root))]for p in sources)
        result['drivers_unchanged'] = all(p.is_file() and sha(p) == result['driver_sha256'][str(p.relative_to(ROOT))]
                                          for p in drivers)
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','sources_unchanged','drivers_unchanged','owned_retired'))
        if bundle:
            try:
                sealed = releases.validate(version) == (product_root, bundle)
            except (OSError, ValueError):
                sealed = False
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result['passed'] and sealed
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
