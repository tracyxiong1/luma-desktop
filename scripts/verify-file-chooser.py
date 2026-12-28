#!/usr/bin/env python3
"""Real standard frontend -> Luma Qt Quick chooser -> client response checks."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import path_identity, pin_paths, verification_root, verifier_session_env, wait, x11_display_paths
from validation_remote import RemoteInput,_transport

ROOT=Path(__file__).resolve().parents[1]


def chooser_fixture(run, *, delay_output, trace_protocol):
    fixture = run/'chooser-fixture'
    fixture.mkdir()
    hook = fixture/'sitecustomize.py'
    source = """\
import os
import sys

if sys.argv[0].endswith('scripts/portal_ui.py') and TRACE_PROTOCOL:
    os.environ['WAYLAND_DEBUG'] = 'client'
""".replace('TRACE_PROTOCOL', repr(trace_protocol))
    if not delay_output:
        hook.write_text(source)
        return fixture
    hook.write_text(source + """
import builtins
from pathlib import Path

fixture = Path(FIXTURE)
if sys.argv[0].endswith('scripts/portal_ui.py') and (fixture/'hold').exists():
    original_import = builtins.__import__

    def imported(name, *args, **kwargs):
        module = original_import(name, *args, **kwargs)
        if name == 'output_observer' and hasattr(module, 'OutputObserver'):
            original_connect = module.OutputObserver.connect

            def connect(self):
                if (fixture/'hold').exists():
                    (fixture/str(os.getpid())).touch(exist_ok=True)
                    self.retry.start(10)
                    return
                self.retry.setInterval(1000)
                original_connect(self)

            module.OutputObserver.connect = connect
            builtins.__import__ = original_import
        return module

    builtins.__import__ = imported
""".replace('FIXTURE', repr(str(fixture))))
    return fixture


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--remote-input',action='store_true');parser.add_argument('--document-portal',action='store_true')
    parser.add_argument('--contrast', action='store_true', help='exercise both high contrast palettes in the live chooser')
    parser.add_argument('--accent', action='store_true', help='exercise painted accent selection in the live chooser')
    parser.add_argument('--accessibility', action='store_true', help='exercise keyboard and AT-SPI through an actual portal request')
    parser.add_argument('--list-navigation', action='store_true', help='verify paging and acceptance of the existing selection')
    parser.add_argument('--name-filter', action='store_true', help='verify live name filtering and its compact layout')
    parser.add_argument('--folder-identity', action='store_true', help='verify that a displayed directory cannot be replaced before acceptance')
    late = parser.add_mutually_exclusive_group()
    late.add_argument('--late-lock', choices=('control', 'locked', 'round-trip'),
                      help='resume the backend after chooser exit, optionally across a real desktop lock')
    late.add_argument('--late-replace', action='store_true',
                      help='replace the approved file after chooser exit and before the backend resumes')
    parser.add_argument('--late-method', choices=('OpenFile', 'SaveFile'),
                        help='limit a delayed handoff run to one method (default: both)')
    parser.add_argument('--open-editing', action='store_true', help='verify read-only and explicit write grants in the actual Flatpak chooser')
    parser.add_argument('--selection-speech', type=Path, metavar='ORCA_RUNTIME',
                        help='verify spoken keyboard selection with an isolated Orca runtime')
    parser.add_argument('--initial-layout', action='store_true', help='exercise initial chooser placement with a delayed work-area observer')
    parser.add_argument('--trace-chooser-protocol', action='store_true',
                        help='record the isolated chooser’s Wayland protocol in the portal backend log')
    parser.add_argument('--place-shortcuts', action='store_true', help='exercise standard folders during compact save')
    parser.add_argument('--compact', action='store_true', help='exercise narrow chooser layouts and reviews')
    parser.add_argument('--x11-parent', action='store_true', help='use a real Qt client on the session’s private XWayland')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    runtime.add_argument('--upstream-portal', action='store_true',
                         help='use the locked original upstream frontend in a workspace session')
    runtime.add_argument('--upstream-portal-version', choices=('1.22.1',))
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='run the document checks through the prepared original Flatpak test installation')
    args=parser.parse_args()
    delayed = args.late_lock or args.late_replace
    if args.late_method and not delayed:
        parser.error('--late-method requires --late-lock or --late-replace')
    if delayed and any((args.document_portal, args.flatpak_fixture, args.x11_parent, args.initial_layout,
                        args.accessibility, args.selection_speech, args.list_navigation, args.compact,
                        args.place_shortcuts, args.folder_identity, args.name_filter, args.contrast, args.accent)):
        parser.error('delayed handoffs use the standalone FileChooser caller without other scenarios')
    if args.place_shortcuts:
        args.compact = True
    if args.open_editing and not args.flatpak_fixture:
        parser.error('--open-editing requires --flatpak-fixture')
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
        args.document_portal = True
    if args.selection_speech:
        args.list_navigation = True
        args.accessibility = True
    if args.document_portal:
        from document_portal_validation import enter_namespace, reap_adopted
        enter_namespace(Path(__file__).resolve())
    run=verification_root(ROOT)/f'file-chooser-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True,mode=0o700);desktop=run/'desktop';home=run/'home';folder=home/'Source';folder.mkdir(parents=True)
    if args.place_shortcuts:
        for name in ('Documents', 'Downloads'):
            (home / name).mkdir()
    (folder/'01 <b>中文.txt').write_text('original literal filename');(folder/'02-other.txt').write_text('second original');(folder/'03-image.png').write_bytes(b'not an image')
    (folder/'Nested').mkdir();(folder/'existing.txt').write_text('original save target')
    raw=os.fsencode(folder)+b'/04-raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw original');os.close(fd)
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    original={str(p):sha(p)for p in folder.iterdir()if p.is_file()}
    portal_files = sorted(path for path in (ROOT/'portal').iterdir() if path.is_file())
    sources=[Path(__file__),ROOT/'tests/clients/portal_qt.py',*sorted((ROOT/'files').glob('*.*')),*portal_files,*sorted((ROOT/'dependencies/portal').glob('*')),
        ROOT/'ui/tokens.json', ROOT/'scripts/appearance.py', *sorted((ROOT/'ui/Luma').glob('*')),
        *[ROOT/'scripts'/name for name in ('appearance_preferences.py','portal_settings.py','portal_backend.py','portal_ui.py','portal_runtime.py','portal_frontend.py','portal_probe.py','portal_documents.py','portal_sandbox.py','document_portal_probe.py','document_portal_control.py','document_portal_validation.py','display_lease.py','run-session.py','run-session.sh','qt_runtime.py','content_handlers.py','mime_associations.py','desktop_catalog.py','validation_remote.py','verify-remote-input-integration.py','validation.py','control_client.py','capture.py','output_observer.py')]]
    if args.upstream_portal:
        sources.append(ROOT/'scripts/portal_frontend_build.py')
    if args.upstream_portal_version:
        sources.append(ROOT/'scripts/portal_upstream_runtime.py')
    if args.flatpak_fixture:
        sources.append(ROOT/'scripts/flatpak_document_client.py')
    if args.accessibility:
        sources.extend((ROOT/'scripts/verify-shell-accessibility.py', ROOT/'tests/clients/atspi_probe.py'))
    if args.selection_speech:
        sources.append(ROOT/'scripts/validation_orca.py')
    if delayed:
        sources.extend(ROOT/name for name in ('scripts/validation_portal_order.py', 'scripts/verify-session-lock.py',
            'scripts/verify-session-profile.py', 'tests/clients/session-lock.c', 'scripts/portal_launch_lifetime.py',
            'crates/luma-compositor/src/session_lock.rs'))
    sources.extend(ROOT/name for name in ('scripts/portal_chooser_hints.py', 'scripts/window_placement_client.py', 'scripts/build_native_helpers.py',
        'scripts/portal_screenshot.py', 'scripts/x11_client_identity.py', 'crates/luma-compositor/src/screenshot.rs',
        'crates/luma-compositor/src/modal.rs',
        'protocols/xdg-foreign-unstable-v2.xml', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
        'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/window_owners.rs',
        'crates/luma-compositor/src/focus.rs',
        'dependencies/smithay/source.json', 'dependencies/smithay/0045-track-foreign-toplevel-children.patch'))
    source_paths = {str(path.relative_to(ROOT)): path for path in sources}
    result=dict(scope='actual private standard portal frontend, real Qt Quick chooser input and caller responses; '+('real app-scoped FUSE clients and filtered bus proxies'if args.document_portal else'no sandbox document export acceptance'),remote=args.remote_input,document_portal=args.document_portal,
        contrast=args.contrast, accent=args.accent, x11_parent=args.x11_parent, checks=[],sources={},references=_transport.reference_processes(),gpu_validation=False)
    if args.trace_chooser_protocol:
        result['chooser_protocol_log'] = 'desktop/portal-backend.log'
    if args.flatpak_fixture:
        from flatpak_document_client import fixture_digests

        result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)
    clients=[];session=None;launcher=None;remote=None;uis={};readers={};document_suite=None
    actor = None
    display_pins=ExitStack()
    display_paths={}
    bundle = None
    product = ROOT
    def read(path):return json.loads(path.read_text())if path.exists()else{}
    def record(name, passed=True):
        result['checks'].append(dict(name=name, passed=passed))
        print(name if passed else 'FAIL: '+name, flush=True)
    try:
        if args.installed_bundle:
            from releasectl import Releases
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(bundle_name)
            if args.flatpak_fixture and 'portal' not in bundle:
                raise ValueError('The real Flatpak bundle check requires a sealed upstream Portal runtime')
            # Test clients and probes run in the workspace. Resolve the
            # compositor and the actual chooser from the sealed installation.
            runtime_dirs = ('files/', 'portal/', 'ui/Luma/', 'dependencies/portal/')
            source_paths = {name: path for name, path in source_paths.items()
                            if not name.startswith(runtime_dirs)}
            for directory in runtime_dirs:
                source_paths.update({str(path.relative_to(product)): path
                                     for path in (product/directory).glob('*') if path.is_file()})
            for name in source_paths:
                if name.startswith(('crates/', 'protocols/', 'dependencies/smithay/')):
                    source_paths[name] = product/name
            for name in ('run-session.py', 'run-session.sh', 'portal_backend.py', 'portal_ui.py',
                         'portal_settings.py', 'portal_screenshot.py', 'portal_chooser_hints.py', 'portal_launch_lifetime.py',
                         'portal_permission_bridge.py', 'window_placement_client.py', 'x11_client_identity.py'):
                path = product/'scripts'/name
                if path.is_file():
                    source_paths['scripts/'+name] = path
            source_paths['scripts/releasectl.py'] = ROOT/'scripts/releasectl.py'
            result['bundle_commit'] = bundle['commit']
            result['chooser_qml_sha256'] = sha(product/'files/Chooser.qml')
            command = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store',
                       str(releases.store), 'launch', '--bundle', bundle_name, '--']
        else:
            result['chooser_qml_sha256'] = sha(ROOT/'files/Chooser.qml')
            command = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        if (product/'scripts/chooser_identity.py').is_file():
            source_paths['scripts/chooser_identity.py'] = product/'scripts/chooser_identity.py'
        result['sources'] = {name: sha(path) for name, path in source_paths.items()}
        command += ['--with-portal', '--output-dir', str(desktop)]
        if delayed:
            from validation_portal_order import choice_locker, delayed_choice, unlock_choice
            lock_test = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
            commands = None
            if args.late_lock:
                locker, protocol, commands, wrapper = choice_locker(run, lock_test['build_fixture'])
                result.update(locker_sha256=sha(locker), lock_protocol_sha256=sha(protocol))
                command.extend(('--session-locker', str(wrapper)))
        if args.upstream_portal:command.append('--with-upstream-portal')
        if args.upstream_portal_version:command.extend(('--upstream-portal-version', args.upstream_portal_version))
        if args.x11_parent:command.append('--with-x11')
        if args.flatpak_fixture:
            command.append('--with-flatpak-document-portal')
        elif args.document_portal:
            command.append('--with-document-portal')
        if args.remote_input:command.append('--with-remote')
        environment = dict(os.environ, HOME=str(home))
        if args.initial_layout or args.trace_chooser_protocol:
            layout_fixture = chooser_fixture(run, delay_output=args.initial_layout,
                                             trace_protocol=args.trace_chooser_protocol)
            environment['PYTHONPATH'] = os.pathsep.join(filter(None, (str(layout_fixture), environment.get('PYTHONPATH'))))
        if args.accessibility:
            environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        launcher = subprocess.Popen(command,
            env=environment if args.document_portal or args.flatpak_fixture else verifier_session_env(environment),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if launcher.poll()is not None:raise RuntimeError(launcher.communicate())
            return (desktop/'session.json').exists()
        wait(ready,'private portal session',40);session=read(desktop/'session.json');result['core']=session['compositor_build'];result['qt']=session['qt_build']
        if bundle:
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            proof['verify_compositor'](session, product, bundle)
            result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
        else:
            result['frontend_sha256'] = sha(Path('/proc', str(session['portal_frontend_pid']), 'exe'))
        if args.upstream_portal:
            from portal_frontend_build import verify as verify_frontend
            assert result['frontend_sha256'] == sha(verify_frontend(upstream=True))
        if args.upstream_portal_version:
            from portal_upstream_runtime import verify as verify_upstream

            assert result['frontend_sha256'] == sha(verify_upstream()/'libexec/xdg-desktop-portal')
        display_paths=display_pins.enter_context(pin_paths(x11_display_paths(session['display'])))
        if args.x11_parent:
            display_paths.update(display_pins.enter_context(pin_paths(x11_display_paths(session['xwayland_display']))))
            # Keep the private X server, and replace its built-in sample with
            # the actual Qt caller later in this run.
            sample_pid = session['x11_pid']
            fd = os.pidfd_open(sample_pid)
            try:signal.pidfd_send_signal(fd, signal.SIGTERM)
            finally:os.close(fd)
        with ControlClient(session['runtime'])as control:
            if args.remote_input:
                remote = RemoteInput(session, desktop, control)
                reply = remote.configure_output(640, 480, 1.5)
                assert reply['status'] == 'accepted', reply
                wait(lambda: (output := control.state()['state']['outputs'][0])['configuration_id'] == reply['configuration_id']
                     and output['scale'] == 1.5 and not output['pending_configuration_id'],
                     'the initial private RFB output is presented at 1.5×')
            def state():return control.state()['state']
            if args.x11_parent:
                wait(lambda: not any(w['pid'] == sample_pid for w in state()['windows']), 'built-in sample exits')
            def ev(*values):
                with(run/'input.jsonl').open('a')as stream:stream.write(json.dumps(dict(time_ns=time.monotonic_ns(),arguments=values))+'\n')
                if remote:remote.input(*values)
                else:subprocess.run(['xdotool',*map(str,values)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
            if delayed:
                desk = lock_test['HELPERS']['Desktop'](desktop, session, control, remote)
            elif not remote:
                ev('windowfocus','--sync',session['host_window'])
            current=None
            def ui():
                value=read(current['ui']);pid=value.get('reader_pid')
                if pid and pid not in readers:
                    identity=_transport.identity(pid)
                    if identity:readers[pid]=identity
                return value
            def window():return next((w for w in state()['windows']if w['app_id']=='org.luma.FileChooser'and w['mapped']and w['pid']==current['pid']),None)
            def click(name, *, rfb_prefix=b'', button=1):
                def target():
                    value=ui().get('ui',{})
                    w=window()
                    if (not w or w['layout_pending'] or (value.get('width'),value.get('height')) != (w['width'],w['height'])):
                        return None
                    if name.startswith('choice:'):
                        box=value.get('choiceControls',{}).get(name[7:])
                    elif name.startswith('row:'):
                        box=next((row['geometry'] for row in value.get('rows',[]) if row['name']==name[4:]), None)
                    elif name=='windowClose':
                        box=value.get('chrome',{}).get('close')
                    else:
                        box=value.get(name)
                    if name.startswith('overwrite')and not value.get('overwriteReady'):return None
                    if not box or not box.get('enabled'):
                        return None
                    output=state()['outputs'][0]
                    scale=output['scale']
                    display = w.get('presentation') or dict(x=w['x'], y=w['y'], scale=1)
                    x = round((display['x'] + display['scale']*(box['x']+box['width']/2-w['geometry_offset']['x']))*scale)
                    y = round((display['y'] + display['scale']*(box['y']+box['height']/2-w['geometry_offset']['y']))*scale)
                    if 0<=x<output['width']*scale and 0<=y<output['height']*scale:
                        return box,w,value,x,y
                    return None
                b,w,value,x,y=wait(target,'visible chooser control '+name)
                with(run/'clicks.jsonl').open('a')as stream:stream.write(json.dumps(dict(time_ns=time.monotonic_ns(),name=name,box=b,window=w,ui=value))+'\n')
                if rfb_prefix:
                    remote.position = (x, y)
                    pointer = b''.join(_transport.pointer(mask, x, y) for mask in (0, 1, 0))
                    remote.send(rfb_prefix + pointer, 'ordered keyboard and pointer in one RFB message')
                else:
                    ev('mousemove',x,y,'click',button)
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
            def request(method='OpenFile', *, parent_window='', wait_for_frame=True, **options):
                nonlocal sequence,current
                sequence+=1;options_path=run/f'options-{sequence}.json';options_path.write_text(json.dumps(options));client_state=run/f'client-{sequence}.json';close_file=run/f'close-{sequence}'
                log=(run/f'client-{sequence}.log').open('wb')
                try:p=subprocess.Popen([sys.executable,str(ROOT/'scripts/portal_probe.py'),'--options',str(options_path),'--state',str(client_state),'--method',method,'--title',f'Chooser proof {sequence}','--parent-window',parent_window,'--close-file',str(close_file)],env=dict(os.environ,DBUS_SESSION_BUS_ADDRESS=session['dbus_address']),stdout=log,stderr=subprocess.STDOUT)
                finally:log.close()
                clients.append(p)
                def handle():
                    if p.poll()is not None:raise RuntimeError((run/f'client-{sequence}.log').read_text())
                    return read(client_state).get('handle')
                handle=wait(handle,'actual frontend request handle',20)
                value=wait(lambda:next((v for v in read(desktop/'portal-state.json').get('requests',[])if v['handle']==handle and v['pid']),None),'backend owns original chooser process',20)
                current=dict(client=p,client_state=client_state,handle=handle,pid=value['pid'],ui=desktop/(handle.rsplit('/',1)[-1]+'-chooser.json'),close_file=close_file)
                uis[current['pid']]=_transport.identity(current['pid'])
                if wait_for_frame:
                    wait(lambda:window()and window().get('buffer')and window().get('visible')and not window().get('layout_pending')and ui().get('ui',{}).get('visible'),'actual chooser frame',20)
                    if not args.installed_bundle and 'chooser_controls' not in result:
                        def restricted_controls():
                            chrome = ui().get('ui', {}).get('chrome', {})
                            if chrome.get('allowedControls') != 0:
                                return None
                            w = window()
                            if w and w['can_close'] and not any(w['can_' + action] for action in
                                    ('minimize', 'maximize', 'fullscreen', 'unmaximize', 'unfullscreen')):
                                return {key: value for key, value in w.items() if key.startswith('can_')}
                        result['chooser_controls'] = wait(restricted_controls, 'Core confirms close-only chooser')
                        record('Chooser title and Core snapshot both deny minimize, fill and fullscreen')
                return current
            def receive_response():
                value=wait(lambda:read(current['client_state'])if'response'in read(current['client_state'])else None,'actual standard Response',20)
                assert current['client'].wait(timeout=5)==0
                wait(lambda:not window(),'original chooser window removed')
                wait(lambda:not any(v['handle']==current['handle']for v in read(desktop/'portal-state.json').get('requests',[])),'backend request retired')
                return value
            def response(expected):
                value = receive_response()
                assert value['response']==expected,value
                return value['results']
            def choose(name,modifiers=0,*,focus_listing=True):
                value=ui();index=next(i for i,row in enumerate(value['rows'])if row['name']==name)
                # The list's genuine Home/Down path also reaches virtualized rows.
                if focus_listing:
                    click('listing')
                    if not args.installed_bundle:
                        wait(lambda: ui()['ui']['listingFocused'], 'clicking the list gives it keyboard focus')
                ev('key','Home')
                for _ in range(index):ev('key','Down')
                wait(lambda:ui()['selected']==index,'actual chooser row '+name)

            if delayed:
                records = result['delayed_handoffs'] = {}

                def prepare(method, path):
                    options = {'current_name': path.name} if method == 'SaveFile' else {}
                    request(method, current_folder=list(os.fsencode(path.parent)+b'\0'), **options)
                    view = settled(path.parent)
                    if args.installed_bundle:
                        proc = Path('/proc', str(current['pid']))
                        script = os.fsdecode((proc/'cmdline').read_bytes().split(b'\0')[1])
                        assert (proc/'cwd'/script).resolve(strict=True) == product/'scripts/portal_ui.py'
                    if method == 'OpenFile':
                        choose(path.name)
                        return 'accept'
                    assert view['file_name'] == path.name
                    click('accept')
                    wait(lambda: ui()['ui'].get('overwriteReady'), 'the actual overwrite confirmation')
                    return 'overwriteYes'

                for method in ((args.late_method,) if args.late_method else ('OpenFile', 'SaveFile')):
                    directory = home/('Delayed '+method)
                    directory.mkdir()
                    target = directory/'approved.txt'
                    target.write_bytes(b'approved original\n')
                    before = target.stat()
                    button = prepare(method, target)
                    evidence = records[method] = dict(mode=args.late_lock or 'control', replace=args.late_replace,
                        chooser=current['pid'], original_sha256=sha(target), button=button)
                    backend = Path('/proc', str(session['portal_backend_pid']))
                    assert read(desktop/'portal-state.json')['pid'] == session['portal_backend_pid']
                    assert (backend/'cwd').resolve(strict=True) == (product if bundle else ROOT)
                    assert b'scripts/portal_backend.py' in (backend/'cmdline').read_bytes().split(b'\0')

                    def after_exit():
                        assert current['client'].poll() is None and 'response' not in read(current['client_state'])
                        assert os.path.samestat(before, target.stat()) and sha(target) == evidence['original_sha256']
                        if args.late_replace:
                            replacement = directory/'replacement.txt'
                            replacement.write_bytes(b'different object\n')
                            replacement.replace(target)
                            assert not os.path.samestat(before, target.stat())
                            evidence['replaced_before_resume'] = True
                        evidence['resume_sha256'] = sha(target)

                    if commands:
                        for marker in ('draw', 'keyboard'):
                            (commands/marker).unlink(missing_ok=True)
                    with delayed_choice(desk, commands, evidence, app_id='org.luma.FileChooser', after_exit=after_exit):
                        click(button)
                    resumed = time.monotonic()
                    reply = receive_response()
                    assert reply['handle'] == current['handle'] and reply['method'] == method
                    evidence.update(status=reply['response'], results=reply['results'],
                                    retired_after_resume_seconds=time.monotonic()-resumed, final_sha256=sha(target))
                    expected_state = 'locked' if args.late_lock == 'locked' else 'unlocked'
                    assert evidence['resume_state'] == control.request('metrics')['session_lock'] == expected_state
                    assert evidence['final_sha256'] == evidence['resume_sha256']
                    assert list(directory.iterdir()) == [target]
                    if args.late_lock == 'control':
                        passed = reply['response'] == 0 and reply['results'].get('uris') == [target.as_uri()]
                    else:
                        # The public FileChooser frontend supplies an empty URI
                        # array for both cancellation and failure. Refuse any
                        # selected URI or extra field in the caller's response.
                        passed = (reply['response'] == (2 if args.late_replace else 1)
                                  and reply['results'] == {'uris': []})
                    record(f'{method} returns the expected response after {args.late_lock or "replacement"}', passed)
                    if args.late_lock == 'locked':
                        unlock_choice(desk, commands)
                    if args.late_lock != 'control':
                        fresh = directory/'fresh.txt'
                        fresh.write_bytes(b'new selection\n')
                        click(prepare(method, fresh))
                        evidence['fresh'] = response(0)['uris']
                        assert evidence['fresh'] == [fresh.as_uri()] and fresh.read_bytes() == b'new selection\n'
                        assert sha(target) == evidence['final_sha256']
                        record(f'{method} completes a new request with only the freshly approved file')
                result['passed'] = all(check['passed'] for check in result['checks'])
                return result

            def start_document_suite():
                from document_portal_validation import Validation as DocumentValidation

                return DocumentValidation(session=session, run=run, folder=folder, adopt=adopt, navigate=navigate,
                                          choose=choose, click=click, ui=ui, window=window, result=result,
                                          record=record, control=control, flatpak_fixture=args.flatpak_fixture)

            if args.open_editing:
                document_suite = start_document_suite()
                document_suite.check_open_editing(ev)
                result['passed'] = True
                return result

            def check_replaced_folder(method, options, button, expected_names):
                destination = home / ('Folder for ' + method)
                destination.mkdir()
                (destination/'original.txt').write_text('original directory')
                request(method, current_folder=list(os.fsencode(destination)+b'\0'), **options)
                listing = settled(destination)
                reader = listing['reader_pid']
                reader_fd = os.pidfd_open(reader)
                try:
                    reader_stat = Path('/proc', str(reader), 'stat').read_text().rsplit(') ', 1)[1].split()
                    assert int(reader_stat[1]) == current['pid']
                    # Keep the actual displayed scan while the filesystem path changes.
                    signal.pidfd_send_signal(reader_fd, signal.SIGSTOP)
                    wait(lambda: _transport.identity(reader)['state'] == 'T',
                         'the original directory reader is stopped')
                    original_folder = destination.with_name(destination.name + ' original')
                    destination.rename(original_folder)
                    destination.mkdir()
                    (destination/'Replacement marker').mkdir()
                    click(button)
                    def outcome():
                        reply = read(current['client_state'])
                        view = ui()
                        return reply if 'response' in reply else view.get('message') or view.get('confirmation')
                    actual = wait(outcome, 'the original chooser resolves the selection')
                    result.setdefault('replaced_folder', {})[method] = actual
                    assert isinstance(actual, str) and 'folder changed' in actual.lower(), actual
                    assert 'response' not in read(current['client_state'])
                finally:
                    try:
                        signal.pidfd_send_signal(reader_fd, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                    os.close(reader_fd)
                navigate(home)
                navigate(destination)
                wait(lambda: [row['name'] for row in ui()['rows']] == ['Replacement marker'],
                     'the chooser explicitly reopens the replacement folder')
                click(button)
                if method == 'SaveFiles':
                    click('overwriteYes')
                assert response(0)['uris'] == [(destination / name).as_uri() for name in expected_names]
                assert [path.name for path in destination.iterdir()] == ['Replacement marker']
                assert (original_folder/'original.txt').read_text() == 'original directory'
                record(f'{method} rejects a replacement folder until it is explicitly reopened')

            if args.folder_identity:
                check_replaced_folder('SaveFile', {'current_name': 'fresh.txt'}, 'accept', ['fresh.txt'])
                check_replaced_folder('SaveFiles', {'files': [list(b'fresh.txt\0')]}, 'currentFolder', ['fresh.txt'])
                check_replaced_folder('OpenFile', {'directory': True}, 'currentFolder', [''])
                result['passed'] = True
                return result

            if args.name_filter:
                directory = home/'Name filtering'
                directory.mkdir()
                for filename in ('01-exclude.txt', '02-other.txt', 'Other report.txt', 'other.png'):
                    (directory/filename).write_text(filename)
                matches = ['02-other.txt', 'Other report.txt']
                nested = directory/'Nested'
                nested.mkdir()
                (nested/'Inside.txt').write_text('nested witness')
                hint = list(os.fsencode(directory)+b'\0')
                text_filter = ['Text files', [[0, '*.txt']]]
                image_filter = ['Images', [[0, '*.png']]]
                original_output = state()['outputs'][0]

                def filter_output(width, height, scale):
                    configure = remote.configure_output if remote else (
                        lambda w, h, s: control.request('configure_output', width=w, height=h, scale=s))
                    reply = configure(width, height, scale)
                    assert reply['status'] == 'accepted', reply
                    wait(lambda: (output := state()['outputs'][0])['configuration_id'] == reply['configuration_id']
                         and not output['pending_configuration_id'], 'the name filter output is presented')

                def filter_names(query, names, *, pointer=False):
                    if pointer:
                        click('nameFilterButton')
                    else:
                        if not ui()['ui']['active']:
                            click('address')
                            wait(lambda: ui()['ui']['active'], 'the private chooser has keyboard focus')
                        ev('key', 'ctrl+f')
                    wait(lambda: ui()['ui'].get('nameFilterInput', {}).get('focused'), 'name filter receives input focus')
                    ev('type', '--clearmodifiers', query)
                    wait(lambda: ui()['ui'].get('nameFilterText') == query
                         and [row['name'] for row in ui()['rows']] == names, 'chooser shows the exact name matches')

                filter_output(820, 620, 1)
                request(current_folder=hint, multiple=True, filters=[text_filter, image_filter])
                settled(directory)
                choose('01-exclude.txt')
                ev('key', 'ctrl+a')
                wait(lambda: len([row for row in ui()['rows'] if row['selected']]) == 3, 'three allowed files are selected')
                filter_names('oThEr', matches)
                assert all(row['selected'] for row in ui()['rows'])
                ev('key', 'Return')
                wait(lambda: ui()['ui']['listingFocused'], 'Enter moves focus to the filtered list')
                assert 'response' not in read(current['client_state'])
                ev('key', 'Return')
                value = response(0)
                assert value['uris'] == [(directory/name).as_uri() for name in matches] and value['current_filter'] == text_filter
                record('the name filter preserves visible multi-selection and composes with the caller file type filter')

                request('SaveFile', current_folder=hint, current_name='draft.txt', filters=[text_filter, image_filter])
                settled(directory)
                filter_names('other', matches)
                original_window = window()['id']
                subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), '320', '240'],
                               env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                               check=True, timeout=5)
                wait(lambda: (output := state()['outputs'][0])['physical_width'] == 320
                     and output['physical_height'] == 240, 'the private window host presents 320 by 240')

                def compact_filter_view():
                    w, view = window(), ui()['ui']
                    if (not w or w['layout_pending'] or w['id'] != original_window or w['width'] != 320
                            or (view['width'], view['height']) != (w['width'], w['height'])):
                        return None
                    output = state()['outputs'][0]
                    if output['pending_configuration_id'] or (output['physical_width'], output['physical_height']) != (320, 240):
                        return None
                    area = output['work_area']
                    fields = {key: view.get(key, {}) for key in ('nameFilterInput', 'nameFilterButton', 'listing',
                                                                'options', 'requester', 'filename', 'cancel', 'accept')}
                    evidence = result['name_filter_compact'] = dict(
                        window={key: w[key] for key in ('id', 'x', 'y', 'width', 'height')},
                        work_area=area, presentation=w.get('presentation'), controls=fields)
                    if w.get('presentation') or any(
                            not area[axis] <= w[axis] < w[axis]+w[size] <= area[axis]+area[size]
                            for axis, size in (('x', 'width'), ('y', 'height'))):
                        return None
                    if (view.get('nameFilterText') == 'other' and fields['nameFilterInput'].get('focused')
                            and fields['nameFilterInput']['width'] >= 120
                            and (row_height := view.get('listingRowHeight'))
                            and fields['listing']['height'] >= row_height
                            and all(box.get('enabled') and 0 <= box['x'] < box['x']+box['width'] <= w['width']
                                    and 0 <= box['y'] < box['y']+box['height'] <= w['height'] for box in fields.values())):
                        return evidence

                wait(compact_filter_view, 'the 320 by 240 output shows the chooser at unit scale with a full file row')
                capture(session['display'], session['xauthority'], run/'short-save-filter.png', session['host_window'])
                ev('key', 'Escape')
                wait(lambda: ui()['ui']['listingFocused'] and ui()['ui']['address']['enabled']
                     and not ui()['ui']['nameFilterInput']['enabled'], 'Escape clears the filter and returns to the list')
                assert ui()['file_name'] == 'draft.txt' and 'response' not in read(current['client_state'])
                filter_names('not found', [], pointer=True)
                wait(lambda: ui()['ui']['noNameMatches'], 'filter has a visible empty state')
                ev('key', 'Return')
                assert 'response' not in read(current['client_state']) and ui()['ui']['nameFilterInput']['focused']
                ev('key', 'ctrl+l')
                wait(lambda: ui()['ui']['addressFocused'] and not ui()['ui']['nameFilterText'], 'Ctrl+L restores compact address entry')
                click('options')
                wait(lambda: ui()['ui']['optionsOpen'], 'Options opens on the short output')
                click('filter')
                wait(lambda: ui()['ui']['filterPopupOpen'], 'the options filter opens on the short output')
                ev('key', 'Escape', 'Escape')
                wait(lambda: not ui()['ui']['optionsOpen'], 'both option menus close without submitting')
                click('newFolder')
                wait(lambda: ui()['ui']['folderName']['focused'], 'the short New Folder dialog takes keyboard focus')
                ev('type', '--clearmodifiers', 'Cancelled folder')
                ev('key', 'Escape')
                wait(lambda: not ui()['ui']['newFolderOpen'], 'the short New Folder dialog closes without submitting')
                assert not (directory/'Cancelled folder').exists()
                assert ui()['file_name'] == 'draft.txt'
                click('accept')
                assert response(0)['uris'] == [(directory/'draft.txt').as_uri()] and not (directory/'draft.txt').exists()
                record('the 320 by 240 save chooser retains filter focus and the original draft during live resize')
                record('an empty filter does not submit, and compact Escape and Ctrl+L return to browsing')
                record('Options and New Folder remain usable at 320 by 240 and cancellation preserves the save draft')

                request(current_folder=hint)
                settled(directory)
                filter_names('nEsTeD', ['Nested'])
                ev('key', 'Return')
                wait(lambda: ui()['ui']['listingFocused'], 'the folder match receives list focus')
                ev('key', 'Home', 'Return')
                view = settled(nested)
                assert view['rows'][0]['name'] == 'Inside.txt' and not view['ui']['nameFilterText']
                ev('key', 'alt+Left')
                view = settled(directory)
                assert view['ui']['nameFilterText'] == 'nEsTeD' and [row['name'] for row in view['rows']] == ['Nested']
                click('nameFilterButton')
                wait(lambda: len(ui()['rows']) == 5 and ui()['ui']['listingFocused'], 'Clear restores the current folder listing')
                ev('key', 'Escape')
                response(1)
                record('opening a folder starts unfiltered and Back restores the earlier directory query')

                filter_output(original_output['width'], original_output['height'], original_output['scale'])

            if args.compact:
                def primary_output():
                    return state()['outputs'][0]

                if remote:
                    original_output = wait(lambda: output if (output := primary_output())['scale'] == 1.5
                                           and not output['pending_configuration_id'] else None,
                                           'the original private RFB output is stable')
                    assert remote.configure_output(640, 480, 1)['status'] == 'accepted'
                    wait(lambda: primary_output()['scale'] == 1, 'the actual private output has unit scale')
                else:
                    original_output = primary_output()

                def resize(width, height):
                    subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), str(width), str(height)],
                                   env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                                   check=True, timeout=5)
                    wait(lambda: (output := state()['outputs'][0])['physical_width'] == width
                         and output['physical_height'] == height, 'the private output is resized')

                def layout(label, controls):
                    area = state()['outputs'][0]['work_area']
                    capture(session['display'], session['xauthority'], run/f'{label}.png', session['host_window'])

                    def ready():
                        w = window()
                        view = ui().get('ui', {})
                        if (not w or w['layout_pending'] or w.get('presentation')
                                or (w['width'], w['height']) != (view.get('width'), view.get('height'))):
                            return None
                        evidence = result.setdefault('compact_layout', {})[label] = {
                            'work_area': area,
                            'window': {key: w[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')},
                            'controls': {key: view[key] for key in controls},
                        }
                        if any(not area[axis] <= w[axis] < w[axis]+w[size] <= area[axis]+area[size]
                               for axis, size in (('x', 'width'), ('y', 'height'))):
                            return None
                        if any(not (0 <= b['x'] < b['x']+b['width'] <= w['width']
                                    and 0 <= b['y'] < b['y']+b['height'] <= w['height'])
                               for b in evidence['controls'].values()):
                            return None
                        return w

                    value = wait(ready, f'the actual {label} chooser controls fit')
                    capture(session['display'], session['xauthority'], run/f'{label}.png', session['host_window'])
                    return value

                hint = list(os.fsencode(folder)+b'\0')
                resize(320, 360)
                request(current_folder=hint)
                settled(folder)
                layout('compact-open', ('address', 'listing', 'cancel', 'accept'))
                choose('02-other.txt')
                click('accept')
                assert response(0)['uris'] == [(folder/'02-other.txt').as_uri()]
                record('the short Open File chooser keeps its list and actions visible and returns the selected original file')

                resize(640, 490)
                request('SaveFile', current_folder=hint, current_name='draft.txt',
                        choices=[['flag', 'Keep metadata', [], 'true']])
                settled(folder)
                original_id = window()['id']
                click('filename')
                ev('key', 'ctrl+a'); ev('type', '--clearmodifiers', 'compact draft')
                wait(lambda: ui()['file_name'] == 'compact draft', 'original save draft reached the focused editor')
                resize(320, 360)
                small = layout('compact-save', ('address', 'listing', 'filename', 'newFolder', 'cancel', 'accept'))
                assert small['id'] == original_id and ui()['ui']['filename']['focused']
                assert ui()['file_name'] == 'compact draft'
                ev('type', '--clearmodifiers', '.txt')
                wait(lambda: ui()['file_name'] == 'compact draft.txt', 'typing resumes in the same save draft')
                if args.place_shortcuts:
                    for shortcut, destination in (
                            ('ctrl+shift+h', home), ('ctrl+shift+o', home / 'Documents'),
                            ('ctrl+alt+l', home / 'Downloads'), ('ctrl+bracketleft', home / 'Documents'),
                            ('ctrl+bracketleft', home), ('ctrl+bracketleft', folder)):
                        ev('key', shortcut)
                        settled(destination)
                        assert ui()['file_name'] == 'compact draft.txt' and window()['id'] == original_id
                    record('standard folder shortcuts and Back preserve the compact Save File draft')
                click('options')
                wait(lambda: ui()['ui']['optionsOpen'], 'the save options are open')
                ev('key', 'ctrl+shift+n', 'space')
                wait(lambda: ui()['choices'].get('flag') == 'false' and not ui()['ui']['newFolderOpen'],
                     'the active save option handles input while the folder shortcut is suspended')
                ev('key', 'Escape')
                wait(lambda: not ui()['ui']['optionsOpen'], 'the save options close')
                click('accept')
                saved = response(0)
                assert saved['uris'] == [(folder/'compact draft.txt').as_uri()]
                assert dict(saved['choices'])['flag'] == 'false'
                assert not (folder/'compact draft.txt').exists()
                record('resizing a live Save File chooser retains the filename focus, draft and resulting URI')

                request(directory=True, current_folder=hint)
                settled(folder)
                layout('compact-directory', ('address', 'listing', 'newFolder', 'currentFolder', 'cancel', 'accept'))
                click('currentFolder')
                assert response(0)['uris'] == [folder.as_uri()]
                record('the narrow directory chooser exposes Use this folder and returns that exact folder')

                image_filter = ['Image files', [[0, '*.png']]]
                text_filter = ['Text files', [[0, '*.txt']]]
                request(current_folder=hint, filters=[image_filter, text_filter],
                        choices=[['flag','Read-only choice',[],'true']])
                settled(folder)
                layout('compact-options-entry', ('address', 'listing', 'places', 'options', 'cancel', 'accept'))
                click('places')
                wait(lambda: ui()['ui']['placesOpen'], 'the compact Places menu is open')
                ev('key', 'Down', 'Return')
                settled(home)
                navigate(folder)
                click('options')
                wait(lambda: ui()['ui']['optionsOpen'], 'the compact Options popup is open')
                click('filter')
                wait(lambda: ui()['ui']['filterPopupOpen'], 'the real filter menu is open')
                ev('key', 'Home', 'Down', 'Return')
                wait(lambda: ui()['filter_index'] == 1 and not ui()['ui']['filterPopupOpen'], 'the selected filter is applied')
                click('choice:flag')
                ev('key', 'Escape')
                wait(lambda: not ui()['ui']['optionsOpen'], 'Escape dismisses only the Options popup')
                settled(folder)
                choose('02-other.txt')
                click('accept')
                selected = response(0)
                assert selected['uris'] == [(folder/'02-other.txt').as_uri()]
                assert selected['current_filter'] == text_filter and dict(selected['choices'])['flag'] == 'false'
                record('compact Places navigates home and compact Options returns the changed filter and choice')

                def read_full_warning():
                    view = ui()['ui']
                    assert view['reviewDetailsRange'] > 0
                    section = view['review'] if view['review']['enabled'] else view['reviewDetails']
                    assert section['y'] + section['height'] <= view['overwriteYes']['y']
                    for _ in range(4):
                        if ui()['ui']['reviewDetails']['focused']:
                            break
                        ev('key', 'Tab')
                        time.sleep(0.12)
                    wait(lambda: ui()['ui']['reviewDetails']['focused'], 'Tab reaches the scrollable review details')
                    ev('key', 'Page_Down')
                    wait(lambda: ui()['ui']['reviewDetailsOffset'] > 0, 'Page Down reveals more of the review details')
                    ev('key', 'End')
                    wait(lambda: (view := ui()['ui'])['reviewDetailsOffset'] >= view['reviewDetailsRange']-1,
                         'End reveals the bottom of the review details')

                destination = home
                for index in range(5):
                    destination = destination / (f'long-destination-{index}-' + 'abcdefghij' * 8)
                destination.mkdir(parents=True)
                names = [f'document-{index:02}.txt' for index in range(12)]
                resize(640, 490)
                request('SaveFiles', current_folder=list(os.fsencode(destination)+b'\0'),
                        files=[list(os.fsencode(name)+b'\0') for name in names])
                settled(destination)
                batch_window = window()['id']
                click('currentFolder')
                wait(lambda: ui()['ui']['overwriteReady'], 'the compact batch review opens')
                wait(lambda: ui()['ui']['reviewLabels'][0]['geometry']['focused'], 'the first reviewed file is focused')
                ev('key', 'End')

                def final_name_visible():
                    view = ui()['ui']
                    last = view['reviewLabels'][-1]['geometry']
                    review = view['review']
                    return last['focused'] and review['y'] <= last['y'] and last['y']+last['height'] <= review['y']+review['height']+1

                wait(final_name_visible, 'the last proposed file name is focused and visible')
                resize(320, 240)
                review = layout('compact-batch-review', ('reviewDetails', 'review', 'overwriteYes', 'overwriteNo'))
                assert review['id'] == batch_window
                wait(final_name_visible, 'the same last name is still focused and visible after resizing')
                read_full_warning()
                click('overwriteNo')
                wait(lambda: not ui()['ui']['overwriteVisible'], 'No returns to the original folder')
                assert 'response' not in read(current['client_state'])
                click('currentFolder')
                click('overwriteYes')
                assert response(0)['uris'] == [(destination/name).as_uri() for name in names]
                assert not any(destination.iterdir())
                record('a compact batch review of a long destination exposes the final name and both decisions')

                long_name = 'long-file-' + 'W' * 230 + '.txt'
                target = home / long_name
                target.write_text('original file contents')
                request('SaveFile', current_folder=list(os.fsencode(home)+b'\0'), current_name=long_name)
                settled(home)
                click('accept')
                wait(lambda: ui()['ui']['overwriteReady'], 'the compact overwrite warning opens')
                layout('compact-overwrite', ('reviewDetails', 'overwriteYes', 'overwriteNo'))
                read_full_warning()
                click('overwriteNo')
                wait(lambda: not ui()['ui']['overwriteVisible'], 'the overwrite warning closes')
                assert ui()['file_name'] == long_name and 'response' not in read(current['client_state'])
                click('accept')
                click('overwriteYes')
                assert response(0)['uris'] == [target.as_uri()]
                assert target.read_text() == 'original file contents'
                record('a compact overwrite warning with a long name exposes both decisions and preserves file bytes')

                if remote:
                    assert remote.configure_output(original_output['width'], original_output['height'],
                                                   original_output['scale'])['status'] == 'accepted'
                    wait(lambda: state()['outputs'][0]['scale'] == original_output['scale'], 'the prior scale is restored')
                else:
                    resize(original_output['physical_width'], original_output['physical_height'])

            if args.initial_layout:
                def configure_output(width, height, scale):
                    request_output = remote.configure_output if remote else (
                        lambda width, height, scale: control.request('configure_output', width=width, height=height, scale=scale))
                    reply = request_output(width, height, scale)
                    assert reply['status'] == 'accepted', reply
                    return wait(lambda: output if (output := state()['outputs'][0])['configuration_id'] == reply['configuration_id']
                                and not output['pending_configuration_id'] else None, 'the actual chooser output is stable')

                original_output = state()['outputs'][0]
                output = configure_output(640, 480, 1.5)
                work = output['work_area']
                hold = layout_fixture/'hold'
                evidence = result['initial_layout'] = dict(work_area=work)

                def start_held():
                    hold.touch()
                    request(current_folder=list(os.fsencode(folder)+b'\0'), wait_for_frame=False)
                    wait(lambda: (layout_fixture/str(current['pid'])).exists(), 'chooser reaches the withheld observer connection')

                def presented():
                    w = window()
                    if w and w['visible'] and w['buffer'] and w['id'] in control.request('metrics')['presented_windows']:
                        return w

                start_held()
                fallback = wait(presented, 'a chooser frame is presented with the observer held', 4)
                evidence['fallback'] = {k:fallback[k] for k in ('id','x','y','width','height','buffer')}
                assert (fallback['width'], fallback['height']) == (540, 320), evidence
                click('cancel')
                response(1)
                hold.unlink()
                record('a withheld work-area observer opens a usable compact chooser after the bounded fallback')

                start_held()
                assert not presented(), 'the chooser was presented before the first work area'
                hold.unlink()
                exact = wait(presented, 'chooser presents after the real output observer connects', 4)
                evidence['observed'] = {k:exact[k] for k in ('id','x','y','width','height','buffer')}
                assert (exact['width'], exact['height']) == (work['width'], work['height']), evidence
                click('cancel')
                response(1)
                record('the first presented chooser frame fits the real work area when the observer connects')

                start_held()
                assert not presented()
                current['close_file'].touch()
                wait(lambda: read(current['client_state']).get('closed'), 'caller cancels a waiting chooser')
                assert current['client'].wait(timeout=5) == 0
                wait(lambda: _transport.identity(current['pid']) is None, 'the waiting chooser has exited')
                assert not window()
                hold.unlink()
                record('Request.Close retires a chooser while it waits for the initial work area')
                if not remote:
                    configure_output(original_output['width'], original_output['height'], original_output['scale'])

            if args.list_navigation:
                directory = home/'Chooser paging'
                directory.mkdir()
                entries = [directory/f'file-{index:02}.txt' for index in range(64)]
                for path in entries:
                    path.touch()
                start_folder = list(os.fsencode(directory) + b'\0')

                def start_list(method='OpenFile', **options):
                    request(method, current_folder=start_folder, **options)
                    settled(directory)
                    click('listing')
                    if not args.installed_bundle:
                        wait(lambda: ui()['ui']['listingFocused'], 'clicking the list gives it keyboard focus')
                    ev('key', 'Home')

                def expect_list(index, selected, *, file_name=None):
                    def presented():
                        value = ui()
                        layout = value.get('ui', {})
                        if (value.get('selected') != index or not layout.get('listingFocused')
                                or (file_name is not None and value.get('file_name') != file_name)
                                or [i for i, row in enumerate(value['rows']) if row['selected']] != selected):
                            return None
                        viewport = layout['listing']
                        for row in layout['rows']:
                            box = row['geometry']
                            if (row['index'] == index and viewport['y'] <= box['y']
                                    and box['y'] + box['height'] <= viewport['y'] + viewport['height'] + .5):
                                return value
                    return wait(presented, f'visible chooser row {index} with selection {selected}', 5)

                def page_length(layout):
                    row_height = next(row['geometry']['height'] for row in layout['rows'] if row['index'] == 0)
                    return max(1, int(layout['listing']['height'] // row_height))

                if args.selection_speech:
                    from validation_orca import OrcaSpeech
                    speech = OrcaSpeech(args.selection_speech, session, run)
                    spoken = result['selection_speech'] = {}
                    try:
                        spoken['start'] = speech.start()
                        checkpoint = speech.checkpoint()
                        start_list(multiple=True)
                        expect_list(0, [0])
                        spoken['initial_file'] = speech.hear(checkpoint, entries[0].name)
                        checkpoint = speech.checkpoint()
                        ev('key', 'ctrl+End')
                        expect_list(63, [0])
                        spoken['focused_end'] = speech.hear(checkpoint, entries[63].name)
                        for count, selected in ((2, [0, 63]), (1, [0])):
                            checkpoint = speech.checkpoint()
                            ev('key', 'ctrl+space')
                            expect_list(63, selected)
                            spoken[str(count)] = speech.hear(checkpoint, f'{count} selected')
                        checkpoint = speech.checkpoint()
                        ev('key', 'ctrl+Home')
                        expect_list(0, [0])
                        spoken['focused_start'] = speech.hear(checkpoint, entries[0].name)
                        checkpoint = speech.checkpoint()
                        ev('key', 'ctrl+space')
                        expect_list(0, [])
                        spoken['0'] = speech.hear(checkpoint, '0 selected')
                        checkpoint = speech.checkpoint()
                        ev('key', 'Return')
                        spoken['empty'] = speech.hear(checkpoint, 'Choose an item first.')
                        assert 'response' not in read(current['client_state'])
                        ev('key', 'ctrl+space')
                        expect_list(0, [0])
                    finally:
                        result['selection_speech_cleanup'] = speech.close(wake=lambda: ev('key', 'shift+Tab'))
                    assert result['selection_speech_cleanup']
                    wait(lambda: not ui()['ui']['listingFocused'], 'wake key left the list')
                    ev('key', 'Tab')
                    expect_list(0, [0])
                    ev('key', 'Return')
                    assert response(0)['uris'] == [entries[0].as_uri()]
                    record('Orca speaks the keyboard selection counts and empty selection prompt in the real chooser')

                start_list(multiple=True)
                expect_list(0, [0])
                ev('key', 'shift+Down')
                expect_list(1, [0, 1])
                if remote and not args.installed_bundle:
                    def row_y():
                        return next((row['geometry']['y'] for row in ui()['ui']['rows'] if row['index'] == 1), None)

                    start = row_y()
                    for delta in (12, -12):
                        remote.scroll_pixels(delta)
                        expected = start - (12 if delta > 0 else 0)
                        wait(lambda: (y := row_y()) is not None and abs(y - expected) <= 1,
                             f'chooser row reaches {expected} after {delta} pixel scroll', 4)
                        expect_list(1, [0, 1])
                    record('small pixel scroll and reversal preserve both selected files')
                ev('key', 'ctrl+End')
                end = expect_list(63, [0, 1])
                ev('key', 'Return')
                chosen = response(0)['uris']
                result['list_navigation'] = dict(focused=end['rows'][63]['name'], returned=chosen)
                assert chosen == [path.as_uri() for path in entries[:2]], result['list_navigation']
                record('Return submits the selected files after Ctrl moved focus to an unselected file')

                start_list(multiple=True)
                expect_list(0, [0])
                ev('key', 'ctrl+End')
                expect_list(63, [0])
                ev('keydown', 'Control_L', 'keydown', 'space', 'sleep', '0.8',
                   'keyup', 'space', 'keyup', 'Control_L')
                expect_list(63, [0, 63])
                ev('key', 'ctrl+Home', 'ctrl+space')
                expect_list(0, [63])
                ev('key', 'ctrl+End', 'ctrl+space')
                expect_list(63, [])
                ev('key', 'Return')
                wait(lambda: ui()['message'] == 'Choose an item first.', 'empty keyboard selection stays open')
                assert 'response' not in read(current['client_state'])
                record('Ctrl+Space removes the last selected file and Return keeps the empty request open')

                ev('key', 'ctrl+space', 'ctrl+Home', 'ctrl+Down', 'ctrl+Down', 'ctrl+space')
                expect_list(2, [2, 63])
                ev('key', 'ctrl+Down')
                expect_list(3, [2, 63])
                ev('key', 'Return')
                chosen = response(0)['uris']
                assert chosen == [entries[index].as_uri() for index in (2, 63)], chosen
                result['list_navigation']['disjoint'] = chosen
                record('Ctrl+Space toggles disjoint files and Return sends the exact selected URIs')

                start_list()
                expect_list(0, [0])
                ev('key', 'ctrl+space')
                expect_list(0, [0])
                ev('key', 'Return')
                assert response(0)['uris'] == [entries[0].as_uri()]
                record('Ctrl+Space leaves a single-file request selected')

                folders = home/'Chooser folders'
                subfolders = [folders/f'folder-{index}' for index in range(3)]
                for path in subfolders:
                    path.mkdir(parents=True)
                request(directory=True, multiple=True, current_folder=list(os.fsencode(folders) + b'\0'))
                settled(folders)
                click('listing')
                ev('key', 'Home', 'ctrl+End', 'ctrl+space')
                expect_list(2, [0, 2])
                click('accept')
                assert response(0)['uris'] == [path.as_uri() for path in (subfolders[0], subfolders[2])]
                record('Ctrl+Space selects two disjoint folders for a multiple-directory request')

                start_list(multiple=True)
                page = page_length(expect_list(0, [0])['ui'])
                assert page * 2 < len(entries)
                result['list_navigation']['rows_per_page'] = page
                ev('key', 'Page_Down')
                expect_list(page, [page])
                ev('key', 'Page_Up')
                expect_list(0, [0])
                record('Page Up and Page Down select a visible page target in the actual chooser')

                ev('key', 'shift+Page_Down')
                selected = list(range(page + 1))
                expect_list(page, selected)
                ev('key', 'shift+Page_Down')
                expect_list(page * 2, list(range(page * 2 + 1)))
                ev('key', 'shift+Page_Up')
                expect_list(page, selected)
                ev('key', 'ctrl+Page_Down')
                expect_list(page * 2, selected)
                ev('key', 'ctrl+Page_Up')
                expect_list(page, selected)
                ev('key', 'Return')
                assert response(0)['uris'] == [path.as_uri() for path in entries[:page + 1]]
                record('Shift paging extends and contracts an anchored range while Ctrl paging preserves it')

                start_list('SaveFile', current_name='draft.txt')
                page = page_length(expect_list(0, [0])['ui'])
                ev('key', 'Page_Down')
                expect_list(page, [page], file_name=entries[page].name)
                ev('key', 'ctrl+space')
                expect_list(page, [page], file_name=entries[page].name)
                ev('key', 'Page_Up')
                expect_list(0, [0], file_name=entries[0].name)
                click('cancel')
                response(1)
                record('Save paging updates the proposed name from the newly selected file')

            hint = home / os.fsdecode(b'Chooser hint-\xff')
            hint.mkdir()
            suggested_file = hint/'suggested.txt'
            suggested_file.write_text('selected from the suggested directory')
            hint_path = list(os.fsencode(hint) + b'\0')
            request(current_folder=hint_path)
            assert ui()['path'] == str(hint), 'OpenFile dropped the caller’s current_folder hint'
            settled(hint)
            choose(suggested_file.name)
            click('accept')
            assert response(0)['uris'] == [suggested_file.as_uri()]
            record('OpenFile starts in the requested raw-byte directory and returns the explicitly selected file')

            request(directory=True, current_folder=hint_path)
            assert ui()['path'] == str(hint)
            settled(hint)
            click('currentFolder')
            assert response(0)['uris'] == [hint.as_uri()]
            record('the directory picker also honors the public current_folder hint')

            invalid_hints = {
                'relative': b'../Source\0',
                'embedded NUL': os.fsencode(hint) + b'\0extra\0',
                'missing absolute': os.fsencode(home/'Previously opened folder') + b'\0',
                'regular file': os.fsencode(suggested_file) + b'\0',
            }
            result['invalid_hints'] = {}
            for kind, path in invalid_hints.items():
                request(current_folder=list(path))
                start = Path(ui()['path'])
                assert start in (home, hint), start
                settled(start)
                click('cancel')
                response(1)
                result['invalid_hints'][kind] = start == home
                record(f'{kind} folder hints leave the chooser at its default location', start == home)

            request('SaveFile', current_folder=hint_path, current_name='new draft.txt',
                    current_file=list(os.fsencode(home/'Previous export'/'old draft.txt') + b'\0'))
            view = settled(hint)
            assert view['file_name'] == 'new draft.txt', view
            click('cancel')
            response(1)
            record('a disappeared SaveFile source keeps the caller’s usable folder and suggested draft')

            reply = subprocess.run(['busctl', '--address='+session['dbus_address'], 'get-property',
                'org.freedesktop.portal.Desktop', '/org/freedesktop/portal/desktop',
                'org.freedesktop.portal.FileChooser', 'version'], capture_output=True, text=True, check=True)
            result['filechooser_version'] = int(reply.stdout.split()[1])
            record('the public frontend advertises FileChooser version 4 for clients that gate current_folder',
                   result['filechooser_version'] >= 4)

            source_folder = list(os.fsencode(folder) + b'\0')
            images = ['Image formats', [[1, 'image/*']]]
            request(current_folder=source_folder, current_filter=images)
            view = settled(folder)
            rows = [row['name'] for row in view['rows']]
            result['filter_defaults'] = {'open': dict(rows=rows, picker_enabled=view['ui']['filter']['enabled'])}
            assert rows == ['Nested', '03-image.png'] and not view['ui']['filter']['enabled']
            choose('03-image.png')
            click('accept')
            value = response(0)
            assert value['uris'] == [(folder/'03-image.png').as_uri()] and value['current_filter'] == images
            result['filter_defaults']['open']['response'] = value
            record('OpenFile applies and returns the requested MIME filter when filters is omitted')

            text_files = ['Text files', [[0, '*.txt']]]
            draft = folder/'filtered-draft.txt'
            request('SaveFile', current_folder=source_folder, current_name=draft.name,
                    filters=[], current_filter=text_files)
            view = settled(folder)
            assert '03-image.png' not in [row['name'] for row in view['rows']]
            assert any(row['name'] == '02-other.txt' for row in view['rows']) and view['file_name'] == draft.name
            click('accept')
            value = response(0)
            assert value['uris'] == [draft.as_uri()] and value['current_filter'] == text_files and not draft.exists()
            result['filter_defaults']['save'] = value
            record('SaveFile applies a fixed glob with an explicitly empty filter list and returns it without creating a file')

            request(current_folder=source_folder, filters=[text_files, images], current_filter=images)
            view = settled(folder)
            assert view['filter_index'] == 1 and [row['name'] for row in view['rows']] == ['Nested', '03-image.png']
            choose('03-image.png')
            click('accept')
            value = response(0)
            assert value['uris'] == [(folder/'03-image.png').as_uri()] and value['current_filter'] == images
            result['filter_defaults']['list'] = value
            record('OpenFile preselects and returns a non-first filter from an explicit list')

            request(current_folder=source_folder, accept_label='_Import &Review__all <b>')
            settled(folder)
            observed = result['accept_mnemonics'] = {}
            if args.accessibility:
                accessibility_tools = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))
                actor = accessibility_tools['Accessibility'](session, run)
                wait(lambda: actor.request('retarget', pid=current['pid']), 'custom chooser on the private AT-SPI bus')
                observed['accessible_button'] = actor.node('Import &Review_all <b>', 'push button')['name']
            choose('02-other.txt')
            ev('key', 'alt+r', 'Home')
            wait(lambda: ui()['selected'] == 0, 'the literal ampersand does not consume input or submit the request')
            assert 'response' not in read(current['client_state'])
            choose('02-other.txt', focus_listing=False)
            ev('key', 'alt+i')
            observed['open'] = response(0)
            assert observed['open']['uris'] == [(folder/'02-other.txt').as_uri()]
            record('OpenFile activates its mnemonic and keeps the literal ampersand from becoming a shortcut')
            if args.accessibility:
                record('AT-SPI exposes the custom label with a literal ampersand, underscore and angle brackets')

            target = folder/'existing.txt'
            original_target = target.read_bytes()
            request('SaveFile', current_folder=source_folder, current_name=target.name, accept_label='_Replace')
            settled(folder)
            click('filename')
            wait(lambda: ui()['ui']['active'] and ui()['ui']['filename']['focused'], 'file name receives focus before its mnemonic')
            ev('key', 'alt+r')
            wait(lambda: ui()['ui']['overwriteReady'], 'custom accept mnemonic opens overwrite confirmation')
            ev('key', 'alt+r')
            click('overwriteNo')
            wait(lambda: not ui()['ui']['overwriteVisible'], 'the actual No button dismisses confirmation')
            assert 'response' not in read(current['client_state']) and target.read_bytes() == original_target
            ev('key', 'alt+r')
            wait(lambda: ui()['ui']['overwriteReady'], 'custom accept mnemonic reopens overwrite confirmation')
            click('overwriteYes')
            observed['save'] = response(0)
            assert observed['save']['uris'] == [target.as_uri()] and target.read_bytes() == original_target
            record('SaveFile mnemonic opens review and still requires a separate overwrite confirmation')

            request('SaveFiles', current_folder=source_folder, accept_label='_Review destinations',
                    files=[list(b'mnemonic-one.txt\0'), list(b'mnemonic-two.txt\0')])
            nested = folder/'Nested'
            settled(folder)
            choose(nested.name)
            ev('key', 'alt+r')
            wait(lambda: ui()['ui']['overwriteReady'], 'batch save mnemonic opens destination review')
            click('overwriteYes')
            observed['batch'] = response(0)
            assert observed['batch']['uris'] == [(nested/name).as_uri() for name in ('mnemonic-one.txt', 'mnemonic-two.txt')]
            assert not any((nested/name).exists() for name in ('mnemonic-one.txt', 'mnemonic-two.txt'))
            record('SaveFiles mnemonic reaches batch review and returns both destinations after confirmation')

            history = home/'Chooser history'
            child, branch = history/'Child', history/'New branch'
            child.mkdir(parents=True);branch.mkdir()
            first, second = 'item-24.txt', 'item-25.txt'
            for index in range(28):
                (history/f'item-{index:02}.txt').touch()
            for path in (child/'first.txt', child/'selected.txt', branch/'other.txt'):
                path.touch()

            def history_view(value):
                index = value['selected']
                return dict(selection=[row['name'] for row in value['rows'] if row['selected']],
                            focused=value['rows'][index]['name'] if 0 <= index < len(value['rows']) else None)

            def focus_visible(name):
                value = ui()['ui']
                row = next((row['geometry'] for row in value['rows'] if row['name'] == name), None)
                listing = value['listing']
                return (row is not None and value['listingFocused'] and row['y'] >= listing['y'] - 1
                        and row['y']+row['height'] <= listing['y']+listing['height']+1)

            request(multiple=True, current_folder=list(os.fsencode(history) + b'\0'))
            settled(history)
            choose(first)
            ev('key', 'shift+Down')
            parent_view = dict(selection=[first, second], focused=second)
            wait(lambda: history_view(ui()) == parent_view, 'two files are actually selected before leaving')
            navigate(child)
            choose('selected.txt', focus_listing=False)
            child_view = dict(selection=['selected.txt'], focused='selected.txt')
            ev('key', 'alt+Left')
            result['history_navigation'] = observations = {'back': history_view(settled(history))}
            assert observations['back'] == parent_view, observations
            wait(lambda: focus_visible(second), 'returning to history scrolls to show the original focused row')
            assert ui()['ui']['forward']['enabled']
            if args.accessibility:
                wait(lambda: actor.request('retarget', pid=current['pid']), 'history chooser on the private AT-SPI bus')
                observations['accessible_forward'] = actor.node('Forward', 'push button')['name']
            ev('key', 'alt+Right')
            observations['forward_key'] = history_view(settled(child))
            assert observations['forward_key'] == child_view and not ui()['ui']['forward']['enabled']
            record('chooser keyboard history restores the selection and focus of each visit, scrolling to the focused row')

            if not args.installed_bundle:
                click('back', button=8)
                assert history_view(settled(history)) == parent_view
                wait(lambda: focus_visible(second), 'side Back restores selection and scroll position')
                if remote:
                    ev('key', 'XF86Forward')
                else:
                    ev('click', 9)
                assert history_view(settled(child)) == child_view and ui()['ui']['listingFocused']
                record('chooser side buttons restore both visits and list focus')

            ev('key', 'alt+Left')
            settled(history)
            click('forward')
            assert history_view(settled(child)) == child_view and ui()['ui']['listingFocused']
            # Keep the original inode alive so the replacement cannot reuse it.
            (history/second).rename(home/'original-history-item.txt')
            (history/second).write_text('replacement')
            ev('key', 'alt+Left')
            observations['back_after_replacement'] = history_view(settled(history))
            assert observations['back_after_replacement']['selection'] == [first]
            record('the Forward button returns focus to the list and history drops a same-name replacement from selection')

            navigate(branch)
            assert not ui()['ui']['forward']['enabled']
            ev('key', 'alt+Right', 'Home')
            wait(lambda: history_view(ui())['focused'] == 'other.txt', 'keyboard input stays on the new history branch')
            assert ui()['path'] == str(branch)
            click('accept')
            observations['response'] = response(0)
            assert observations['response']['uris'] == [(branch/'other.txt').as_uri()]
            record('a new directory branch clears forward history and submits only the file in the new directory')

            request('SaveFile', current_folder=list(os.fsencode(history) + b'\0'), current_name=first)
            navigate(child)
            ev('key', 'alt+Left')
            view = settled(history)
            assert view['file_name'] == first and view['ui']['forward']['enabled']
            click('accept')
            wait(lambda: ui()['ui']['overwriteReady'] and not ui()['ui']['forward']['enabled'],
                 'the active save confirmation disables an available forward destination')
            ev('key', 'alt+Right')
            assert ui()['path'] == str(history)
            click('overwriteYes')
            observations['save_response'] = response(0)
            assert observations['save_response']['uris'] == [(history/first).as_uri()] and not (history/first).read_bytes()
            record('save history retains the suggested name and forward navigation stays suspended during confirmation')

            request(parent_window='wayland:unknown-surface-handle', modal=True)
            settled(home)
            chooser_id = window()['id']
            assert window()['parent'] is None
            assert all(value['blocked_by'] != chooser_id for value in state()['windows'])
            click('cancel')
            response(1)
            record('an unknown Wayland parent still opens an independent chooser without blocking another window')

            initial_bytes = suggested_file.read_bytes()
            request('SaveFile', current_file=list(os.fsencode(suggested_file) + b'\0'),
                    current_folder=list(os.fsencode(folder) + b'\0'), current_name='unused draft.txt')
            assert settled(hint)['file_name'] == suggested_file.name
            click('accept')
            wait(lambda: ui()['ui'].get('overwriteReady'), 'the existing suggested file requires overwrite review')
            click('overwriteYes')
            assert response(0)['uris'] == [suggested_file.as_uri()] and suggested_file.read_bytes() == initial_bytes
            record('SaveFile prefills the exact file and its raw-byte parent when both folder and name hints are supplied')

            parent = home / 'New Folder fixture'
            parent.mkdir()
            occupied = parent / 'Occupied'
            occupied.write_text('keep this original file')
            create_shortcut = 'ctrl+shift+N' if remote else 'ctrl+shift+n'
            request()
            assert not navigate(parent)['ui']['newFolder']['enabled']
            click('listing')
            ev('key', create_shortcut)
            assert not ui()['ui']['newFolderOpen']
            click('cancel')
            response(1)
            record('ordinary OpenFile does not offer to create a folder')

            def folder_prompt():
                wait(lambda: (view := ui()['ui'])['newFolderOpen'] and view['folderName']['focused'],
                     'new folder prompt focuses its name field')

            def folder_name(value):
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', value)

            request('SaveFile', current_name='keep my draft.txt')
            navigate(parent)
            click('newFolder')
            folder_prompt()
            folder_name('Discarded')
            ev('key', 'Escape')
            wait(lambda: (view := ui()['ui'])['listingFocused'] and not view['newFolderOpen'],
                 'Escape dismisses only the new folder prompt and restores list focus')
            assert not (parent/'Discarded').exists() and 'response' not in read(current['client_state'])
            ev('key', create_shortcut)
            folder_prompt()
            folder_name('../Escape')
            wait(lambda: not ui()['ui']['createFolder']['enabled'], 'path components are refused by the name field')
            ev('key', 'Return')
            assert set(parent.iterdir()) == {occupied} and not (parent.parent/'Escape').exists()
            folder_name(occupied.name)
            ev('key', 'Return')
            wait(lambda: 'already exists' in ui()['message'] and ui()['ui']['newFolderOpen'],
                 'the existing file leaves the original folder prompt available for retry')
            assert occupied.read_text() == 'keep this original file'
            record('the SaveFile folder prompt cancels without side effects and refuses paths and occupied names')

            created = parent / 'Folder from Save'
            if remote and args.accessibility:
                wait(lambda: actor.request('retarget', pid=current['pid']), 'folder chooser on the private AT-SPI bus')
                result['folder_order_qt'] = accessibility_tools['qt_mapping'](current['pid'], session['qt_build'])
                assert actor.request('consume_key', text='z', delay_ms=25)
                # Send the edit and click together so the real AT-SPI key
                # acknowledgments can still be pending when Qt sees the click.
                ctrl, select_all = remote.symbol('ctrl'), remote.symbol('a')
                prefix = (_transport.key(ctrl, True) + _transport.key(select_all, True)
                          + _transport.key(select_all, False) + _transport.key(ctrl, False))
                delivered = created.name.replace(' ', 'z ', 1)
                text = b''.join(_transport.key(ord(char), down)
                                for char in delivered for down in (True, False))
                click('createFolder', rfb_prefix=prefix + text)
            else:
                folder_name(created.name)
                click('createFolder')
            assert settled(created)['file_name'] == 'keep my draft.txt'
            assert created.is_dir() and not list(created.iterdir()) and 'response' not in read(current['client_state'])
            if remote and args.accessibility:
                result['folder_order_consumed'] = actor.request('stop_consuming_key')
                assert result['folder_order_consumed'] == [0, 1]
                record('AT-SPI consumes a key while the remaining edit reaches the folder field before the click')
            click('accept')
            assert response(0)['uris'] == [(created/'keep my draft.txt').as_uri()] and not list(created.iterdir())
            record('SaveFile enters the created folder, keeps the draft and returns its URI only after Save')

            request('SaveFiles', files=[list(b'batch.txt\0')])
            navigate(parent)
            click('newFolder')
            folder_prompt()
            moved = parent.with_name('Original folder fixture')
            parent.rename(moved)
            parent.mkdir()
            folder_name('Stale draft')
            ev('key', 'Return')
            wait(lambda: 'parent folder changed' in ui()['message'], 'the worker checks the original parent inode')
            assert not (moved/'Stale draft').exists() and not (parent/'Stale draft').exists()
            ev('key', 'Escape')
            wait(lambda: not ui()['ui']['newFolderOpen'], 'the stale folder prompt can be dismissed')
            previous_scan = ui()['generation']
            navigate(parent)
            wait(lambda: ui()['generation'] > previous_scan, 'the replaced parent gets a fresh directory scan')
            settled(parent)
            wait(lambda: (view := ui()['ui'])['active'] and view['listingFocused'],
                 'the refreshed SaveFiles listing regains focus after address entry')
            click('newFolder')
            folder_prompt()
            batch = parent/'Batch folder'
            folder_name(batch.name)
            ev('key', 'Return')
            settled(batch)
            click('currentFolder')
            wait(lambda: ui()['ui']['overwriteVisible'], 'SaveFiles still reviews destinations in the new folder')
            click('overwriteYes')
            assert response(0)['uris'] == [(batch/'batch.txt').as_uri()] and not list(batch.iterdir())
            record('SaveFiles rejects a replaced parent, then creates in the refreshed folder and uses the original review')

            request(directory=True)
            navigate(parent)
            click('newFolder')
            folder_prompt()
            directory = parent/'Selected new folder'
            folder_name(directory.name)
            ev('key', 'Return')
            settled(directory)
            click('currentFolder')
            assert response(0)['uris'] == [directory.as_uri()]
            record('the directory picker returns a folder explicitly created and selected by the user')

            if args.accessibility:
                first, second = '01 <b>中文.txt', '02-other.txt'
                request(multiple=True)
                wait(lambda: actor.request('retarget', pid=current['pid']), 'actual chooser on private AT-SPI bus')
                # A caller without a parent window has no activation token.
                click('listing')
                wait(lambda: ui()['ui']['active'], 'standalone chooser has keyboard focus')
                ev('key', 'ctrl+l')
                wait(lambda: ui()['ui']['addressFocused'], 'keyboard focus on Folder path')
                ev('type', '--clearmodifiers', str(folder))
                ev('key', 'Return')
                settled(folder)
                ev('key', 'Home', 'Down')
                actor.node(first, 'list item', focused=True, selected=True)
                after = max((event['sequence'] for event in actor.request('events')), default=0)
                ev('key', 'shift+Down')
                wait(lambda: (value := ui())['rows'][value['selected']]['name'] == second,
                     'keyboard focus on the end of the selected range')
                nodes = {node['name']: node for node in actor.snapshot() if not node.get('error')}
                listing_node, first_node, second_node = (nodes.get(label) for label in
                    ('Files in this folder', first, second))
                assert listing_node and listing_node['role'] == 'list'
                for node in (first_node, second_node):
                    assert node and node['role'] == 'list item'
                    assert node['parent'] == [listing_node['service'], listing_node['path']]
                    assert {'selectable', 'selected'} <= set(node['states'])
                assert 'focused' not in first_node['states'] and 'focused' in second_node['states']

                def selection_notifications(row, selected, after):
                    events = [event for event in actor.request('events', after=after)
                              if event['sender'] == listing_node['service']]
                    row_events = [event for event in events if event['path'] == row['path']
                                  and event['member'] == 'StateChanged' and event['args'][:2] == ['selected', selected]]
                    if row_events:
                        list_events = [event for event in events if event['path'] == listing_node['path']
                                       and event['member'] == 'SelectionChanged'
                                       and event['sequence'] > row_events[-1]['sequence']]
                        if list_events:
                            return row_events + list_events
                    return None

                events = wait(lambda: selection_notifications(second_node, 1, after),
                              'AT-SPI delivers row and aggregate selection changes')
                assert len(events) == 2
                result['accessibility_before_submit'] = dict(listing=listing_node, rows=[first_node, second_node],
                                                              selection_events=events)
                record('AT-SPI exposes row focus, selection states and one aggregate selection notification')
                ev('key', 'shift+Tab')
                wait(lambda: not ui()['ui']['listingFocused'], 'reverse Tab leaves the file list')
                ev('key', 'Tab')
                actor.node(second, 'list item', focused=True, selected=True)
                record('Tab returns to the focused file after visiting the preceding control')
                toggles = []
                for selected in (0, 1):
                    after = max((event['sequence'] for event in actor.request('events')), default=0)
                    ev('key', 'ctrl+space')
                    actor.node(second, 'list item', focused=True, selected=bool(selected))
                    events = wait(lambda: selection_notifications(second_node, selected, after),
                                  'AT-SPI reports the keyboard toggle to the focused row and list')
                    assert len(events) == 2
                    toggles.extend(events)
                result['chooser_selection_toggle_events'] = toggles
                record('Ctrl+Space publishes the focused file selection states and aggregate AT-SPI events')
                ev('key', 'Return')
                result['keyboard_response'] = response(0)
                assert result['keyboard_response']['uris'] == [(folder/label).as_uri() for label in (first, second)]
                record('keyboard-only range selection returns both files using Return')
                request()
                wait(lambda: actor.request('retarget', pid=current['pid']), 'next chooser on private AT-SPI bus')
                navigate(folder)
                ev('key', 'Home', 'Return')
                settled(folder/'Nested')
                ev('key', 'alt+Up')
                settled(folder)
                record('Return enters the focused directory and Alt+Up returns to its parent')
                ev('key', 'ctrl+l')
                wait(lambda: ui()['ui']['addressFocused'], 'returned chooser address focus')
                node = actor.press(second, 'list item')
                focused = actor.node(second, 'list item', selected=True, focused=True)
                assert node['path'] == focused['path']
                ev('key', 'KP_Enter')
                assert response(0)['uris'] == [(folder/second).as_uri()]
                record('AT-SPI Press selects and focuses a file before keypad Enter sends its URI')

                def at_row(index, file_name=None):
                    def matches():
                        value = ui()
                        if (value['selected'] == index and value['ui']['listingFocused']
                                and (file_name is None or value['file_name'] == file_name)):
                            return value
                    return wait(matches, 'the keyboard moves to the expected file row and updates the save name')

                def selected_names(view):
                    return [row['name'] for row in view['rows'] if row['selected']]

                request(multiple=True)
                opened = navigate(folder)
                end = len(opened['rows']) - 1
                expected_files = [row['name'] for row in opened['rows'] if not row['directory']]
                ev('key', 'Home', 'Down', 'shift+End')
                extended = selected_names(at_row(end))
                ev('key', 'ctrl+Home')
                focus_only = selected_names(at_row(0))
                result['keyboard_boundaries'] = dict(extended=extended, focus_only=focus_only, expected=expected_files)
                click('cancel')
                response(1)

                request('SaveFile', current_name='draft-name.txt')
                opened = navigate(folder)
                ev('key', 'Home')
                assert at_row(0)['file_name'] == 'draft-name.txt'
                ev('key', 'Down')
                first_name = at_row(1, first)['file_name']
                ev('key', 'End')
                final_name = at_row(len(opened['rows'])-1, 'existing.txt')['file_name']
                result['keyboard_save_names'] = dict(down=first_name, end=final_name)
                assert final_name == 'existing.txt' and first_name == first, result['keyboard_save_names']
                assert extended == focus_only == expected_files, result['keyboard_boundaries']
                record('Shift+End extends the selection and Ctrl+Home moves focus without changing it')

                click('accept')
                wait(lambda: ui()['ui']['overwriteVisible'], 'the keyboard-selected destination prompts for overwrite')
                click('overwriteYes')
                assert response(0)['uris'] == [(folder/'existing.txt').as_uri()]
                assert sha(folder/'existing.txt') == original[str(folder/'existing.txt')]
                assert not (folder/'draft-name.txt').exists()
                record('Save uses the existing filename selected by keyboard and confirms before returning its URI')

                request()
                wait(lambda: actor.request('retarget', pid=current['pid']), 'the chooser for accessible path editing')
                click('address')
                field = actor.node('Folder path', 'text', focused=True)
                assert actor.request('set_text', path=field['path'], text=str(folder/'Nested'))
                wait(lambda: ui()['ui']['addressText'] == str(folder/'Nested'), 'AT-SPI sets the real path field')
                ev('key', 'Return')
                settled(folder/'Nested')
                wait(lambda: ui()['ui']['listingFocused'], 'address submission returns focus to the listing')
                click('cancel')
                response(1)
                record('a path set through AT-SPI opens the entered directory and returns focus to the listing')

                mixed = home/'Mixed selection'
                nested = mixed/'00 Folder'
                other = mixed/'01 Folder'
                nested.mkdir(parents=True)
                other.mkdir()
                first_file = mixed/'a.txt'
                link = mixed/'b.txt'
                link_target = home/'Target for selection'
                first_file.touch()
                link_target.touch()
                link.symlink_to(link_target)

                request(multiple=True)
                wait(lambda: actor.request('retarget', pid=current['pid']), 'the chooser with files and folders')
                navigate(mixed)
                ev('key', 'Home', 'shift+End')
                at_row(3)
                ev('key', 'ctrl+Home')
                result['open_range_with_folders'] = selected_names(at_row(0))
                assert result['open_range_with_folders'] == [first_file.name, link.name], result['open_range_with_folders']
                folder_node = actor.node(nested.name, 'list item', focused=True)
                assert 'selected' not in folder_node['states']
                click('accept')
                assert response(0)['uris'] == [first_file.as_uri(), link.as_uri()]
                record('a range spanning folders returns only the selected files while a folder holds keyboard focus')

                request(multiple=True)
                navigate(mixed)
                ev('key', 'Home', 'shift+Down')
                assert selected_names(at_row(1)) == [other.name]
                click('accept')
                settled(other)
                click('cancel')
                response(1)
                record('a range containing only folders leaves the focused folder available for navigation')

                request(multiple=True)
                navigate(mixed)
                ev('key', 'Home', 'shift+End')
                assert selected_names(at_row(3)) == [first_file.name, link.name]
                link_target.rename(home/'Original selection target')
                link_target.mkdir()
                refreshed = wait(lambda: view if (view := ui()) and not view['browser_busy']
                                 and any(row['name'] == link.name and row['directory'] for row in view['rows']) else None,
                                 'the actual listing reloads the link as a directory')
                assert selected_names(refreshed) == [first_file.name]
                click('accept')
                assert response(0)['uris'] == [first_file.as_uri()]
                record('a selected link that becomes a folder leaves the file selection without a local directory change')

                request(directory=True)
                navigate(mixed)
                assert any(row['name'] == link.name for row in ui()['rows'])
                link_target.rmdir()
                wait(lambda: (view := ui()) and not view['browser_busy']
                     and not any(row['name'] == link.name for row in view['rows']),
                     'a link with no directory target leaves the directory-only listing')
                link_target.mkdir()
                wait(lambda: (view := ui()) and not view['browser_busy']
                     and any(row['name'] == link.name and row['directory'] for row in view['rows']),
                     'a previously filtered link reappears when the external directory returns')
                click('cancel')
                response(1)
                record('the directory picker removes and restores a link as its external directory disappears and returns')

                prefixes = home/'Name prefixes'
                prefixes.mkdir()
                for index in range(36):
                    (prefixes/f'item-{index:02}.txt').touch()
                for name in ('Nectar.txt', 'Release draft.txt', 'Release notes.txt', 'Zebra.txt', 'Zest.txt'):
                    (prefixes/name).write_text(name)

                def prefix_selection(name):
                    def matches():
                        view = ui()
                        if view['selected'] >= 0 and view['ui']['listingFocused']:
                            focused = view['rows'][view['selected']]
                            if focused['name'] == name and selected_names(view) == [name]:
                                return view
                    return wait(matches, 'typing locates the real chooser entry '+name, 5)

                request()
                wait(lambda: actor.request('retarget', pid=current['pid']), 'the chooser for filename matching')
                navigate(prefixes)
                ev('type', '--clearmodifiers', 'z')
                prefix_selection('Zebra.txt')
                ev('type', '--clearmodifiers', 'z')
                prefix_selection('Zest.txt')
                ev('type', '--clearmodifiers', 'eb')
                prefix_selection('Zebra.txt')
                actor.node('Zebra.txt', 'list item', focused=True, selected=True)
                ev('key', 'Return')
                assert response(0)['uris'] == [(prefixes/'Zebra.txt').as_uri()]
                record('type-ahead jumps past the viewport, cycles a repeated initial and returns the selected file URI')

                request()
                navigate(prefixes)
                ev('type', '--clearmodifiers', 'release')
                prefix_selection('Release draft.txt')
                ev('key', 'space', 'n')
                prefix_selection('Release notes.txt')
                ev('key', 'Return')
                assert response(0)['uris'] == [(prefixes/'Release notes.txt').as_uri()]
                record('the chooser keeps a literal space in the typed prefix and returns the complete file URI')

                request('SaveFile', current_name='draft-name.txt')
                navigate(prefixes)
                ev('type', '--clearmodifiers', 'n')
                prefix_selection('Nectar.txt')
                wait(lambda: ui()['file_name'] == 'Nectar.txt', 'the filename prefix selection updates the save draft')
                ev('key', 'ctrl+l')
                wait(lambda: ui()['ui']['addressFocused'], 'the address bar receives keyboard focus')
                ev('type', '--clearmodifiers', 'z')
                wait(lambda: ui()['ui']['addressFocused'] and ui()['ui']['addressText'] == 'z',
                     'text entered in the address field stays in the path editor')
                assert selected_names(ui()) == ['Nectar.txt'] and ui()['file_name'] == 'Nectar.txt'
                click('accept')
                wait(lambda: ui()['ui']['overwriteVisible'], 'the located existing name requires confirmation')
                click('overwriteYes')
                assert response(0)['uris'] == [(prefixes/'Nectar.txt').as_uri()]
                assert (prefixes/'Nectar.txt').read_text() == 'Nectar.txt'
                record('Save type-ahead updates the name while address focus and overwrite confirmation keep their behavior')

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
                document_suite = start_document_suite()
                document_suite.checks()
            request('SaveFile', current_file=list(b'../unavailable\0'), current_folder=hint_path,
                    current_name='fresh draft.txt')
            assert settled(hint)['file_name'] == 'fresh draft.txt'
            click('cancel')
            response(1)
            record('a relative current file leaves the valid folder and draft hints in place')

            filters=[['Text',[[0,'*.txt']]]]
            request(filters=[*filters,['Images',[[1,'image/png']]]],choices=[['flag','Read-only choice',[],'true'],['encoding','Encoding',[['utf8','UTF-8'],['latin1','Latin-1']],'utf8']]);value=navigate(folder)
            click('choice:flag')
            wait(lambda: ui()['choices']['flag'] == 'false', 'the chooser commits the checkbox change')
            click('choice:encoding')
            wait(lambda: ui()['ui']['choiceControls']['encoding']['focused'],
                 'the encoding control receives focus before keyboard input')
            ev('key', 'End', 'Return')
            wait(lambda: ui()['choices'] == {'flag': 'false', 'encoding': 'latin1'},
                 'the chooser commits the encoding change')
            assert'03-image.png'not in [r['name']for r in value['rows']]
            # Switch the real filter control through MIME and back to glob.
            def pick_filter(key, index):
                click('filter')
                wait(lambda: ui()['ui']['filterPopupOpen'], 'the filter popup is open before keyboard input')
                ev('key', key)
                wait(lambda: ui()['ui']['filterHighlighted'] == index, 'the requested filter is highlighted')
                ev('key', 'Return')

            pick_filter('End', 1)
            wait(lambda:ui()['filter_index']==1 and not ui()['browser_busy']and [r['name']for r in ui()['rows']]==['Nested','03-image.png'],'actual MIME image filter')
            pick_filter('Home', 0)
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
                        # Sample above the fade, then check the join with the body.
                        roles={(100, 6): 'header', (6, 65): 'window'}
                        if contrast:
                            roles[(6, 22)] = 'header'
                        else:
                            roles[(100, 43)] = 'window'
                            middle = image.getpixel((round((origin[0]+100)*scale), round((origin[1]+22)*scale)))[0]
                            if not int(palette['window'][1:3], 16) < middle < int(palette['header'][1:3], 16):
                                return False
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
                        button = ui()['ui']['accept']
                        bx = round((w['x'] - w['geometry_offset']['x'] + button['x'] + 8) * scale)
                        by = round((w['y'] - w['geometry_offset']['y'] + button['y'] + button['height']/2) * scale)
                        fill = list(image.getpixel((bx, by))[:3])
                        flag = ui()['ui']['choiceControls']['flag']
                        cx = round((w['x'] - w['geometry_offset']['x'] + flag['x'] + flag['width']/2) * scale)
                        cy = round((w['y'] - w['geometry_offset']['y'] + flag['y'] + flag['height']/2) * scale)
                        radius = round(10 * scale)
                        scan = [image.getpixel((px, cy))[:3] for px in range(cx-radius, cx+radius)]
                        if not args.installed_bundle and (scan.count(tuple(bytes.fromhex(palette['muted'][1:]))) < 2
                                                          or scan[radius] != tuple(bytes.fromhex(palette['surface'][1:]))):
                            return False
                        if actual == expected and (args.installed_bundle or fill == list(bytes.fromhex(palette['accent'][1:]))):
                            return dict(accent=variant, scheme=scheme, point=[x,y], expected=expected,
                                        actual=actual, primary_fill=fill, checkbox_scan=scan)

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
            click('currentFolder')
            wait(lambda: ui()['ui'].get('overwriteReady') and not ui()['ui']['reviewFocusPending']
                 and len(ui()['ui'].get('reviewLabels', [])) == 6, 'actual batch names review frame')
            proof=ui();assert proof['confirmation']['names']==expected_names and all(v['textFormat']==0 for v in proof['ui']['reviewLabels'])
            chrome=proof['ui']['chrome']
            assert chrome['blocked'] and not any(chrome[b]['enabled'] for b in ('close','minimize','fullscreen'))
            assert proof['ui']['resizeFrame']['blocked']
            assert any('<b>中文'in v['text']for v in proof['ui']['reviewLabels'])and'response'not in read(current['client_state'])
            if remote:
                for name in ('overwriteYes','overwriteNo'):
                    b=proof['ui'][name];assert b['enabled']and b['x']>=0 and b['y']>=0 and b['x']+b['width']<=proof['ui']['width']+1 and b['y']+b['height']<=proof['ui']['height']+1,(name,b)
            def review_name_visible(index):
                value = ui()['ui']
                viewport = value['review']
                label = value['reviewLabels'][index]['geometry']
                return (label['y'] >= viewport['y'] - 1
                        and label['y'] + label['height'] <= viewport['y'] + viewport['height'] + 1)

            def review_name_focused(index):
                rows = ui()['ui'].get('reviewLabels', [])
                return bool(rows and rows[index]['geometry']['focused'])

            initially_clipped = not review_name_visible(-1)
            assert proof['ui']['reviewFocused'] == initially_clipped
            if not initially_clipped:
                def review_target():
                    frame = ui()['ui']
                    if review_name_focused(0):
                        return 'review'
                    return next((name for name in ('overwriteYes', 'overwriteNo') if frame[name]['focused']), None)

                focused = review_target()
                for _ in range(3):
                    ev('key', 'Tab')
                    focused = wait(lambda: target if (target := review_target()) != focused else None,
                                   'Tab advances among short review controls')
                    if focused == 'review':
                        break
                assert focused == 'review'
                ev('key', 'Down')
                wait(lambda: review_name_focused(1), 'short review reaches the next individual name')
                record('a fully visible SaveFiles review can be reached by Tab and focuses each name without scrolling')
            capture(session['display'],session['xauthority'],run/'chooser-savefiles-review.png',session['host_window'])
            click('review');ev('click',5)
            wait(lambda: review_name_visible(-1), 'actual final batch name is fully inside the scrolled review viewport')
            capture(session['display'],session['xauthority'],run/'chooser-savefiles-review-end.png',session['host_window'])
            if initially_clipped:
                assert not review_name_visible(0)
                ev('click', 4)
                wait(lambda: review_name_visible(0) and not review_name_visible(-1),
                     'a single actual wheel step brings the review back to the first name')
                ev('click', 5)
                wait(lambda: review_name_visible(-1) and not review_name_visible(0),
                     'a single actual wheel step brings the review back to the last name')
                record('actual wheel steps in both directions reveal the clipped SaveFiles names one step at a time')
            ev('key','Escape');wait(lambda:not ui()['ui'].get('overwriteVisible'),'Escape rejects only batch review')
            assert'response'not in read(current['client_state'])
            click('currentFolder');wait(lambda:ui()['ui'].get('overwriteVisible'),'batch review reopened');click('overwriteYes');value=response(0)
            assert value['uris']==[(folder/n).as_uri()for n in expected_names]and value['choices']==[['flag','false']]
            assert all(not os.path.lexists(folder/n)for n in expected_names)
            result['save_files']=dict(requested=batch_names,review=proof,response=value)
            record('real standard SaveFiles reviews literal names, Escape keeps the request, and Yes returns six distinct ordered Unicode/raw-byte locations and the actual choice without creating files')

            keyboard_names = [f'review-{number:02}.txt' for number in range(28)]
            keyboard_names[13] = 'review-13-' + 'W' * 210 + '.txt'
            request('SaveFiles', files=[list(os.fsencode(name) + b'\0') for name in keyboard_names],
                    current_folder=list(os.fsencode(folder) + b'\0'))
            settled(folder)
            click('currentFolder')
            wait(lambda: ui()['ui'].get('overwriteReady')
                 and review_name_focused(0)
                 and len(ui()['ui'].get('reviewLabels', [])) == len(keyboard_names),
                 'actual overflowing SaveFiles review is open')
            start_y = ui()['ui']['reviewLabels'][0]['geometry']['y']
            assert review_name_visible(0) and not review_name_visible(-1)
            ev('key', 'Page_Down')
            wait(lambda: ui()['ui']['reviewLabels'][0]['geometry']['y'] < start_y - 30,
                 'Page Down scrolls the open SaveFiles review from the keyboard')
            assert not review_name_visible(-1)
            ev('key', 'Page_Up')
            wait(lambda: review_name_visible(0) and review_name_focused(0), 'Page Up returns to the first review name')
            ev('key', 'Down')
            wait(lambda: review_name_focused(1), 'Down focuses the second review name')
            assert review_name_visible(0) and review_name_visible(1)
            ev('key', 'Up')
            wait(lambda: review_name_focused(0), 'Up focuses the first review name')
            ev('key', 'End')
            wait(lambda: review_name_visible(-1) and review_name_focused(-1), 'End reveals and focuses the final review name')
            capture(session['display'], session['xauthority'], run/'chooser-savefiles-keyboard-end.png', session['host_window'])
            before_shortcuts = ui()['ui']
            ev('key', 'ctrl+l', 'alt+Up', 'alt+Left', 'alt+Right', 'ctrl+h')
            ev('key', 'Home')
            wait(lambda: review_name_visible(0) and review_name_focused(0), 'Home returns to the first review name')
            after_shortcuts = ui()['ui']
            assert after_shortcuts['reviewFocused'] and not after_shortcuts['addressFocused']
            assert after_shortcuts['path'] == before_shortcuts['path'] == str(folder)
            assert after_shortcuts['showHidden'] == before_shortcuts['showHidden']
            ev('key', 'Tab')
            focused_button = wait(lambda: next((name for name in ('overwriteYes', 'overwriteNo')
                                                if ui()['ui'][name].get('focused')), None),
                                  'Tab leaves the review for a confirmation button')
            ev('key', 'shift+Tab')
            wait(lambda: review_name_focused(0), 'Shift+Tab returns to the first review name')
            ev('key', 'End')
            wait(lambda: review_name_visible(-1), 'review can scroll after returning keyboard focus')
            ev('key', 'Escape')
            wait(lambda: not ui()['ui'].get('overwriteVisible'), 'Escape leaves the batch open for a new review')
            assert 'response' not in read(current['client_state'])
            click('currentFolder')
            wait(lambda: ui()['ui'].get('overwriteReady') and review_name_focused(0)
                 and review_name_visible(0), 'reopened review focuses the first page')
            ev('key', 'Tab')
            wait(lambda: ui()['ui'][focused_button].get('focused'), 'reopened review retains tab order')
            if focused_button == 'overwriteNo':
                ev('key', 'Tab')
                wait(lambda: ui()['ui']['overwriteYes'].get('focused'), 'Tab reaches the Yes button')
            ev('key', 'space')
            value = response(0)
            assert value['uris'] == [(folder/name).as_uri() for name in keyboard_names]
            assert all(not (folder/name).exists() for name in keyboard_names)
            record('the overflowing SaveFiles review focuses individual names, scrolls by keyboard, tabs to confirmation, and returns every original location')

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
            request('SaveFile', current_name='original draft.txt')
            navigate(folder)
            click('filename')
            wait(lambda: ui()['ui']['filename']['focused'], 'SaveFile name field has keyboard focus')
            ev('key', 'ctrl+a')
            ev('type', '--clearmodifiers', 'new file.txt')
            wait(lambda: ui()['file_name'] == 'new file.txt', 'the chooser has received the full save name')
            click('accept')
            value=response(0)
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
            request();navigate(folder)
            ev('key','alt+space')
            def focused_close():
                chrome = ui().get('ui', {}).get('chrome', {})
                return chrome if (chrome.get('menuOpened') and chrome.get('menuSelection') == 'Close'
                                  and chrome.get('menuSelectionFocused')) else None
            result['keyboard_menu_close'] = wait(focused_close, 'the window menu focuses the only enabled chooser action')
            ev('key','Return');response(1)
            record('the keyboard window menu skips disabled chooser actions and cancels only the original request')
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
            if args.x11_parent:
                environment.update(QT_QPA_PLATFORM='xcb', DISPLAY=session['xwayland_display'],
                                   XAUTHORITY=session['xwayland_authority'])
                environment.pop('WAYLAND_DISPLAY', None)
                libraries = str(ROOT/'.local/compat/usr/lib/x86_64-linux-gnu')
                environment['LD_LIBRARY_PATH'] = ':'.join(filter(None, (libraries, environment.get('LD_LIBRARY_PATH'))))
            qt_state=run/'qt-client.json';log=(run/'qt-client.log').open('wb')
            try:qt_client=subprocess.Popen([str(ROOT/'.local/venv/bin/python'),str(ROOT/'tests/clients/portal_qt.py'),str(qt_state),str(folder)],env=environment,stdout=log,stderr=subprocess.STDOUT)
            finally:log.close()
            clients.append(qt_client)
            def qt_window():return next((w for w in state()['windows']if w['pid']==qt_client.pid and w['mapped']and w['visible']),None)
            def qt_click(name):
                w=wait(qt_window,'ordinary Qt client frame');b=wait(lambda:read(qt_state).get(name),'actual Qt widget '+name);scale=state()['outputs'][0]['scale']
                frame=read(qt_state)['frame']
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+frame.get('left',0)+b['x']+b['width']/2)*scale),round((w['y']-w['geometry_offset']['y']+frame.get('top',0)+b['y']+b['height']/2)*scale),'click',1)
            if args.x11_parent:
                qt_click('label')
                parent = wait(lambda: (w := qt_window()) and w['backend'] == 'x11' and w['x11_owner'] and w['active'] and w,
                              'genuine XWayland owner is verified and active')
                result['x11_parent_identity'] = dict(xid=parent['x11_id'], owner=parent['x11_owner'])
                request(parent_window=f"x11:{parent['x11_id']:x}")
                assert window()['parent'] is None and qt_window()['blocked_by'] is None
                current['close_file'].touch()
                wait(lambda:read(current['client_state']).get('closed')and not window(),
                     'the independent request can close on its own')
                record('a separate portal caller cannot block the owner of a real XWayland window ID')
            def open_qt_chooser():
                qt_click('open')
                request = wait(lambda: next((row for row in read(desktop/'portal-state.json').get('requests', [])
                                             if row['pid']), None), 'actual QFileDialog reaches the portal', 25)
                adopt(request['handle'])

                def attached():
                    child, parent = window(), qt_window()
                    if (child and parent and child['active'] and child['modal_hint']
                            and child['parent'] == parent['id']
                            and parent['blocked_by'] == child['id'] and not child['layout_pending']):
                        work = state()['outputs'][0]['work_area']
                        frame = {axis:child[axis] for axis in ('x','y','width','height')}
                        assert work['x'] <= frame['x'] and frame['x'] + frame['width'] <= work['x'] + work['width'], frame
                        assert work['y'] <= frame['y'] and frame['y'] + frame['height'] <= work['y'] + work['height'], frame
                        return dict(parent=parent['id'], child=child['id'], modal=child['modal_hint'],
                                    child_frame=frame, work_area=work)

                return wait(attached, 'the Qt caller owns a focused modal chooser', 15)

            def qt_focus_restored():
                parent = qt_window()
                return not window() and parent and parent['active'] and parent['blocked_by'] is None

            result['qt_modal'] = {'accepted': open_qt_chooser()}
            result['qt_client_initial_folder'] = ui()['path']
            assert result['qt_client_initial_folder'] == str(folder)
            opened = settled(folder)
            click('address')
            wait(lambda: (view := ui()['ui'])['addressFocused'] and view['active'],
                 'the hinted Qt file chooser receives explicit input focus')
            click('row:'+opened['rows'][0]['name'])
            wait(lambda: (view := ui()['ui'])['listingFocused'] and view['active'],
                 'a real file row receives focus in the hinted Qt dialog')
            choose('02-other.txt', focus_listing=False)
            click('accept')
            qt_result=wait(lambda:read(qt_state)if read(qt_state).get('result')is not None else None,'QFileDialog returns actual selected path',20)
            assert qt_result['result']==[str(folder/'02-other.txt')],qt_result
            wait(qt_focus_restored, 'accepting the result restores focus to the original Qt window')
            result['qt_client']=qt_result
            record('QFileDialog attaches to the actual Qt parent and restores its focus after accepting a selected file')
            result['qt_modal']['cancelled'] = open_qt_chooser()
            ev('key','Escape')
            wait(lambda: (value := read(qt_state)).get('result') == [] and not value['pending'],
                 'Escape returns cancellation to the actual Qt caller')
            wait(qt_focus_restored, 'cancelling restores focus to the original Qt window')
            qt_click('close');assert qt_client.wait(timeout=5)==0
            record('a second Qt dialog uses the same parent, handles Escape and returns focus')
            if document_suite:document_suite.fault()
            else:
                request();navigate(folder);backend_pid=session['portal_backend_pid'];result['backend_before_crash']=read(desktop/'portal-state.json')
                fd=os.pidfd_open(backend_pid)
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                failed=wait(lambda:read(current['client_state'])if'response'in read(current['client_state'])else None,'frontend failure after original backend death',20)
                assert failed['response']==2 and current['client'].wait(timeout=5)==0
                wait(lambda:not window(),'backend death retires its original chooser')
                def replacement_backend():
                    latest = read(desktop/'session.json')
                    return latest if (latest.get('portal_status') == 'running'
                                      and latest['portal_backend_pid'] != backend_pid) else None
                latest = wait(replacement_backend, 'the supervisor replaces the failed portal backend')
                assert latest['portal_frontend_pid'] == session['portal_frontend_pid']
                assert latest['portal_last_backend_exit'] == -signal.SIGKILL
                assert _transport.identity(session['compositor_pid'])is not None and control.state()['state']['shell_connected']
                result['portal_after_crash']=latest['portal_status']
                request();click('cancel');response(1)
                record('actual backend SIGKILL retires the original chooser and a fresh request reaches the replacement behind the original frontend')
            if args.installed_bundle:
                assert releases.validate(bundle_name)[1] == bundle
            result['passed'] = all(check['passed'] for check in result['checks'])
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
        if actor:
            actor.close()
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
            try:result['adopted_children_reaped']=reap_adopted()
            except AssertionError as error:result['document_cleanup_error']=str(error)
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']}
        result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==v['start_ticks']for pid,v in result['references'].items())
        result['uis']=uis;result['readers']=readers
        result['workers_retired']=all(not(v:=_transport.identity(pid))or v['start_ticks']!=before['start_ticks']for pid,before in {**uis,**readers}.items())
        result['sources_unchanged'] = bool(result['sources']) and all(
            sha(source_paths[name]) == checksum for name, checksum in result['sources'].items())
        if bundle:
            try:
                result['sealed_after_run'] = releases.validate(bundle_name) == (product, bundle)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
        result['source_data_unchanged']=all(Path(p).exists()and sha(Path(p))==expected for p,expected in original.items())
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])
            result['display_paths_retired'] = bool(display_paths) and all(
                path_identity(path) != identity for path, identity in display_paths.items())
            result['cleanup']=launcher.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and result['display_paths_retired']
        display_pins.close()
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','workers_retired','sources_unchanged','source_data_unchanged'))and not result.get('document_cleanup_error')
        result['passed'] &= result.get('sealed_after_run', True)
        if args.document_portal:result['passed']=result['passed']and result.get('documents',{}).get('cleanup',{}).get('all_retired',False)
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return result


if __name__=='__main__':raise SystemExit(0 if main()['passed'] else 1)
