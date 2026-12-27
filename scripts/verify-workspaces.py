#!/usr/bin/env python3
"""Real desktops: keyboard Shell actions, culling, input and cross-space activation."""
import argparse, hashlib, importlib.util, json, os, signal, socket, subprocess, time, traceback
from contextlib import ExitStack
from pathlib import Path
from capture import capture
from profile_record import write_private_json
from control_client import ControlClient
from validation import display_retired, pin_paths, wait, x11_display_paths
from validation_dock import activate_window_menu, focus_dock
from validation_remote import RemoteInput
from validation_wallpaper import ASSET, PIXEL_TOLERANCE, crop_delta
from application_model import install_fixture_entry
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('_a11y',ROOT/'scripts/verify-shell-accessibility.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
TILE_LABELS = {'left': 'Tile Left', 'right': 'Tile Right', 'top': 'Tile Top', 'bottom': 'Tile Bottom',
               'top_left': 'Tile Top Left', 'top_right': 'Tile Top Right',
               'bottom_left': 'Tile Bottom Left', 'bottom_right': 'Tile Bottom Right'}


def verify_menu_palette(run, session, menu, scale, page, command):
    """Repaint the same open popup without losing keyboard selection."""
    tokens = json.loads((ROOT/'ui/tokens.json').read_text())
    preference = run/'config/luma/appearance.json'
    assert not preference.exists()
    opening = menu()['opening']
    samples = {}
    try:
        for scheme, high in [('dark', False), ('dark', True), ('light', True), ('light', False)]:
            name = scheme + ('-contrast' if high else '')
            colors = tokens['highContrastColors' if high else 'colors']
            selection = colors[scheme if high else 'light']
            write_private_json(preference, dict(version=1, scheme=scheme, high_contrast=high))

            def painted():
                ui = menu()
                assert ui['opening'] == opening and ui['focused_action'] == command
                box = next(row['geometry'] for row in ui['actions'] if row['name'] == command)
                frame = capture(session['display'], session['xauthority'], run/f'{page}-{name}.png', session['host_window'])
                x = round((box['x'] + box['width'] - 24)*scale)
                y = round(box['y']*scale)
                def pixel(offset):
                    return '#%02x%02x%02x' % frame.getpixel((x, y + round(offset*scale)))[:3]
                fill, ring, background = pixel(12), pixel(2 if page == 'window' else 1), pixel(32)
                samples[name] = dict(fill=fill, ring=ring, background=background)
                if (fill != selection['accent'] or background != colors[scheme]['panel']
                        or ring != (selection['focusContrast'] if high else fill)):
                    return False
                rows = {row['name']: row for row in ui['actions'] if row['visible']}
                if page == 'spaces':
                    # Sample the gap immediately above Show Desktop.
                    top = round(rows['Show Desktop']['geometry']['y']*scale)
                    gap = [frame.getpixel((x, top-round(i*scale)))[0] for i in range(1, 7)]
                    delta = max(gap)-min(gap)
                    samples[name]['separator_delta'] = delta
                    return delta >= (150 if high else 25)
                if rows.get('Tile Left', {}).get('enabled'):
                    tile = rows['Tile Left']['geometry']
                    tx = round((tile['x'] + tile['width']/2 - 8)*scale)
                    ty = round((tile['y'] + tile['height']/2)*scale)
                    pane = '#%02x%02x%02x' % frame.getpixel((tx, ty))[:3]
                    samples[name]['pane'] = pane
                    return pane == colors[scheme]['accent']
                return True
            wait(painted, page+' menu palette and keyboard outline '+name, 5)
    finally:
        preference.unlink(missing_ok=True)
    return samples


def activate_while_binding(control, run, window_id, send, result):
    """Let the worker join the original X11 window to its app between real Return edges."""
    gate = run/'owner-gate/menu'
    sample = result['menu_binding'] = dict(window=window_id)

    def shell():
        return json.loads((run/'shell-state.json').read_bytes())

    def active_row(state):
        return next((m['opening'] for m in state['switcher_ui']['window_menus']
                     if m['visible'] and m['native_focused'] and any(
                         row['window'] == str(window_id) and row['focused'] and row['in_view']
                         for row in m['items'])), None)

    def layout(state):
        dock, = (w for w in state['state']['windows'] if w.get('shell_panel') == 'dock' and w['mapped'])
        return dict(rows=len(state['dock_applications']), items=state['state']['dock_items'],
                    x=dock['x'], width=dock['width'], pending=state['window_actions']['pending'])

    def submit(*args):
        if args != ('key', 'Return'):
            return send(*args)
        assert 'pressed' not in sample, 'only one Return may be sent'
        send('keydown', 'Return')
        try:
            pressed = wait(lambda: s if (s := shell())['window_actions']['pending'] == 1 else None,
                           'the original row owns Return before instance binding')
            original = active_row(pressed)
            assert original
            sample['pressed'] = before = layout(pressed)
            assert before['items'] == before['rows']
            (gate/'release').touch()

            def grouped():
                state = shell()
                apps = state['dock_applications']
                if len(apps) + 1 == before['rows'] and any(
                        window_id in a['mapped_window_ids'] and a['launch_instance_generation'] for a in apps):
                    return state

            after = wait(grouped, 'the same window joins its launched app while Return is held')
            sample['grouped'] = layout(after)
            assert active_row(after) == original and sample['grouped']['pending'] == 1
            assert all(sample['grouped'][k] == before[k] for k in ('items', 'x', 'width'))
            sample['core_items'] = control.state()['state']['dock_items']
            assert sample['core_items'] == before['items'], 'Core recentered the Dock before Return release'
        finally:
            send('keyup', 'Return')

    held = wait(lambda: json.loads((gate/'held.json').read_bytes()) if (gate/'held.json').exists() else None,
                'the final instance binding is held before submission')
    assert held['command'] == 'worker_bind_window' and held['values']['window'] == str(window_id)
    assert held['values']['pid'] == result['closed_source_pid']
    action = activate_window_menu(control, run, window_id, submit)
    sample['action'] = action['window_action']
    reply = json.loads((gate/'completed.json').read_bytes())['reply']
    assert reply['status'] == 'accepted' and reply['bound'] and reply['window'] == str(window_id)
    rows = sample['grouped']['rows']
    sample['closed'] = wait(lambda: s if (s := layout(shell()))['items'] == rows and s['rows'] == rows
                            and s['width'] < sample['pressed']['width'] else None,
                            'the Dock shrinks after activation')
    assert not sample['closed']['pending']


def main():
    with ExitStack() as display_pins:
        return verify(display_pins)


def verify(display_pins):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--remote-input',action='store_true');parser.add_argument('--child-admission','--wayland-child-admission',dest='wayland_child_admission',action='store_true');parser.add_argument('--native-owner-admission',action='store_true');parser.add_argument('--retired-instance-bind',action='store_true');parser.add_argument('--retirement-backend',choices=['wayland','x11'],default='wayland');parser.add_argument('--capacity',action='store_true');parser.add_argument('--pointer',action='store_true');parser.add_argument('--hidden-output',action='store_true');parser.add_argument('--atspi-actions',action='store_true');parser.add_argument('--toolkits',action='store_true');parser.add_argument('--top-panel',action='store_true');parser.add_argument('--top-menu',action='store_true');parser.add_argument('--menu-entry',action='store_true');parser.add_argument('--bar-navigation',action='store_true');parser.add_argument('--bar-atspi',action='store_true');parser.add_argument('--bar-pointer',action='store_true');parser.add_argument('--bar-state',action='store_true');parser.add_argument('--shell-recovery',action='store_true');parser.add_argument('--x11-launch',action='store_true');parser.add_argument('--owner-binding-race',action='store_true');parser.add_argument('--first-map-admission',action='store_true');parser.add_argument('--owner-proof-admission',action='store_true');parser.add_argument('--owner-binding-transition',choices=['switch','close'],default='switch')
    parser.add_argument('--bind-during-menu', action='store_true',
                        help='complete X11 instance binding while Return is held on the migrated Dock row')
    args = parser.parse_args()
    if args.bind_during_menu and not (args.owner_proof_admission and args.owner_binding_transition == 'close'):
        parser.error('--bind-during-menu requires --owner-proof-admission and --owner-binding-transition close')
    if args.bar_state:args.bar_navigation=True
    if args.bar_pointer:args.top_menu=True
    if args.bar_atspi and(not args.bar_navigation or args.remote_input):parser.error('bar accessibility scenario requires Native bar navigation')
    if args.bar_navigation:args.menu_entry=True
    if args.menu_entry:args.top_menu=True
    if args.bind_during_menu and (args.top_panel or args.top_menu or args.toolkits or args.capacity):
        parser.error('--bind-during-menu requires the X11 workspace migration scenario')
    if args.shell_recovery and not args.toolkits:parser.error('Shell recovery uses the actual four-toolkit workspace scenario')
    if args.atspi_actions and args.remote_input:parser.error('mutating native accessibility uses the native source')
    if args.owner_binding_race and not args.x11_launch:parser.error('owner binding scheduling requires the actual X11 launch fixture')
    if args.first_map_admission and not(args.x11_launch and args.owner_binding_race):parser.error('first-map admission requires original X11 worker binding scheduling')
    if args.owner_proof_admission and not args.first_map_admission:parser.error('owner-proof scheduling requires first-map admission')
    if args.wayland_child_admission and (args.x11_launch or args.owner_binding_race):parser.error('native child scheduling uses its own original Wayland bind gate')
    if args.native_owner_admission and not args.wayland_child_admission:parser.error('native owner scheduling requires the actual child scenario')
    if args.retired_instance_bind and (not args.wayland_child_admission or args.native_owner_admission):parser.error('retirement scheduling requires the original native child instance-bind gate')
    if args.retirement_backend=='x11'and not args.retired_instance_bind:parser.error('X11 retirement backend requires the retirement scenario')
    run=ROOT/'.local/verification'/f'workspaces-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources=[Path(__file__),ROOT/'scripts/appearance.py',ROOT/'ui/tokens.json',ROOT/'scripts/bootstrap-compat.sh',ROOT/'dependencies/compat-packages.txt',ROOT/'dependencies/compat-packages.sha256',*sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
        *sorted((ROOT/'shell').glob('*.py')),*sorted((ROOT/'shell').glob('*.qml')),*sorted((ROOT/'settings').glob('*.*')),
        *[ROOT/'scripts'/name for name in ['run-session.sh','run-session.py','native_window_owners.py','application_service.py','application_process.py','application_journal.py','x11_client_identity.py','validation.py','validation_dock.py','validation_remote.py','verify-shell-accessibility.py','verify-remote-input-integration.py','control_client.py','qt_runtime.py','capture.py']],ROOT/'tests/clients/gtk_probe.py',ROOT/'tests/clients/chromium.html',ROOT/'tests/clients/atspi_probe.py',ROOT/'tests/clients/launcher_probe.py',ROOT/'tests/clients/modal_probe.py',ROOT/'tests/clients/qt_bootstrap.py',ROOT/'scripts/application_model.py',ROOT/'scripts/desktop_catalog.py']
    sources += [ROOT/'scripts/typography.py', ROOT/'scripts/font_profile.py', ROOT/'dependencies/fonts/source.json']
    sources += [ASSET, ROOT/'scripts/validation_wallpaper.py', ROOT/'ui/Luma/WallpaperImage.qml']
    digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='single-output workspaces through actual Shell/shortcuts, no direct mutation RPC',input_mode='RFB'if args.remote_input else'Native XTEST',gpu_validation=False,top_panel=args.top_panel,top_menu=args.top_menu,menu_entry=args.menu_entry,bar_navigation=args.bar_navigation,bar_atspi=args.bar_atspi,bar_pointer=args.bar_pointer,bar_state=args.bar_state,wayland_child_admission=args.wayland_child_admission,native_owner_admission=args.native_owner_admission,retired_instance_bind=args.retired_instance_bind,retirement_backend=args.retirement_backend,capacity=args.capacity,pointer=args.pointer,hidden_output=args.hidden_output,atspi_actions=args.atspi_actions,toolkits=args.toolkits,shell_recovery=args.shell_recovery,x11_launch=args.x11_launch,owner_binding_race=args.owner_binding_race,owner_binding_transition=args.owner_binding_transition,first_map_admission=args.first_map_admission,owner_proof_admission=args.owner_proof_admission,checks=[],snapshots=[],source_sha256={str(p.relative_to(ROOT)):digest(p)for p in sources})
    process=session=remote=actor=unmanaged_process=None
    displays, display_paths, backend_pid = [], {}, None
    try:
        env=dict(os.environ,QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1',GSETTINGS_BACKEND='memory')
        for k in ['DBUS_SESSION_BUS_ADDRESS','AT_SPI_BUS_ADDRESS','DBUS_STARTER_ADDRESS','DBUS_STARTER_BUS_TYPE','SESSION_MANAGER','NO_AT_BRIDGE']:env.pop(k,None)
        flags=['--with-remote']if args.remote_input else['--max-output-size','3200x2400']
        if args.toolkits:flags.extend(['--with-gtk','--with-chromium','--with-x11'])
        elif args.x11_launch or args.retirement_backend=='x11':flags.append('--with-x11')
        command=[str(ROOT/'scripts/run-session.sh')]
        if args.owner_binding_race or args.wayland_child_admission:
            prepared=run.with_name(run.name+'-source');prepared.mkdir(parents=True,exist_ok=False)
            wrapper=prepared/'private-owner-binding.py'
            wrapper.write_text('''import json, runpy, sys, time
from pathlib import Path
sys.path.insert(0, ROOT_SCRIPTS)
from application_service import ApplicationService
_original = ApplicationService.worker_request
_root = Path(GATE_PATH)
def request(self, command, **values):
    held = False
    _gate = _root
    menu = _root/'menu'
    if (command == 'worker_bind_window' and 'owner_binding' in values and (menu/'arm').exists()
            and int((menu/'arm').read_text()) == values['pid']):
        _gate = menu
    target = command == GATE_COMMAND and (command == 'worker_bind_window_owner' or 'owner_binding' in values or NATIVE_CHILD and 'client_generation' in values)
    if (_gate == menu or target) and (_gate/'arm').exists():
        held = True
        (_gate/'arm').unlink()
        (_gate/'held.json').write_text(json.dumps(dict(command=command, values=values, held_ns=time.monotonic_ns())))
        deadline=time.monotonic()+(12 if RETIRE_CASE else 6)
        while not (_gate/'release').exists() and time.monotonic()<deadline:
            if RETIRE_CASE and (_gate/'retire-request').exists() and not (_gate/'retired.json').exists():
                slot=next(slot for slot in self.slots.values()if slot.instance_generation==values['instance_generation'])
                assert slot.identity.live()and slot.children[values['pid']].live()
                request_values=dict(instance_generation=slot.instance_generation,pid=slot.identity.pid,start_ticks=slot.identity.start_ticks)
                retired=_original(self,'retire_instance',**request_values)
                (_gate/'retired.json').write_text(json.dumps(dict(request=request_values,reply=retired,retired_ns=time.monotonic_ns())))
            time.sleep(.005)
        explicit=(_gate/'release').exists()
        (_gate/'released.json').write_text(json.dumps(dict(explicit=explicit, released_ns=time.monotonic_ns())))
        if not explicit:raise RuntimeError('Original owner bind scheduling was not explicitly released')
    try:reply = _original(self, command, **values)
    except Exception as error:
        if command == 'worker_bind_window_owner' and _gate.is_dir():(_gate/('owner-attempt-'+values['window']+'.json')).write_text(json.dumps(dict(command=command,values=values,error=str(error))))
        if held and RETIRE_CASE:(_gate/'completed.json').write_text(json.dumps(dict(command=command,values=values,error=str(error),completed_ns=time.monotonic_ns())))
        raise
    if command == 'worker_bind_window_owner' and _gate.is_dir():(_gate/('owner-attempt-'+values['window']+'.json')).write_text(json.dumps(dict(command=command,values=values,reply=reply)))
    if held and command == 'worker_bind_native_window_owner':
        from desktop_catalog import EntryError
        checks=[]
        repeated=_original(self, command, **values)
        assert repeated['owner_binding']==reply['owner_binding']
        checks.append(dict(case='same original fields keep the original binding', passed=True, reply=repeated))
        for field,value in [('client_generation',str(int(values['client_generation'])+1)),('pid',values['pid']+1),('start_ticks',str(int(values['start_ticks'])+1)),('process_handle_generation',str(int(values['process_handle_generation'])+1)),('unexpected',True)]:
            changed=dict(values);changed[field]=value
            try:_original(self, command, **changed)
            except EntryError as error:checks.append(dict(case=field, passed=True, request=changed, reason=str(error)))
            else:raise AssertionError('Actual Core accepted changed native owner '+field)
        try:_original(self, 'worker_retire_native_window_owner', window=values['window'],client_generation=str(int(values['client_generation'])+1),owner_binding=reply['owner_binding'])
        except EntryError as error:checks.append(dict(case='stale retirement', passed=True, reason=str(error)))
        else:raise AssertionError('Actual Core accepted stale native owner retirement')
        (_gate/'validation.json').write_text(json.dumps(checks))
    if held:(_gate/'completed.json').write_text(json.dumps(dict(command=command, values=values, reply=reply, completed_ns=time.monotonic_ns())))
    return reply
ApplicationService.worker_request=request
runpy.run_path(RUN_SESSION, run_name='__main__')
'''.replace('RETIRE_CASE',repr(args.retired_instance_bind)).replace('NATIVE_CHILD',repr(args.wayland_child_admission)).replace('GATE_COMMAND',repr('worker_bind_native_window_owner'if args.native_owner_admission else'worker_bind_window_owner'if args.owner_proof_admission else'worker_bind_window')).replace('ROOT_SCRIPTS',repr(str(ROOT/'scripts'))).replace('GATE_PATH',repr(str(run/'owner-gate'))).replace('RUN_SESSION',repr(str(ROOT/'scripts/run-session.py'))))
            result['private_source_sha256']={str(wrapper.relative_to(ROOT)):digest(wrapper)}
            command=['bash','-c','source "$1"; shift; exec dbus-run-session -- /usr/bin/python3 "$@"','luma-owner-scheduler',str(ROOT/'scripts/env.sh'),str(wrapper)]
        process=subprocess.Popen([*command,'--with-demo',*flags,'--output-dir',str(run)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return(run/'session.json').exists()
        wait(ready,'private workspace session starts',40);session=json.loads((run/'session.json').read_text())
        displays = [value for value in (session['display'], session.get('xwayland_display')) if value]
        for display in displays:
            display_paths.update(display_pins.enter_context(pin_paths(x11_display_paths(display))))
        backend = json.loads((run/'backend-display.json').read_text())
        backend_pid = backend['server_pid']
        assert all(display_paths[Path(path)] == identity for path, identity in backend['files'].items())
        if args.owner_binding_race or args.wayland_child_admission:(run/'owner-gate').mkdir(exist_ok=True)
        result['compositor_build']=session['compositor_build'];result['qt_build']=session['qt_build'];result['running_core_sha256']=digest(Path('/proc',str(session['compositor_pid']),'exe'))
        def read(name):
            p=run/name
            return json.loads(p.read_text())if p.exists()else{}
        def ev(*values):
            with(run/'input.jsonl').open('a')as f:f.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=values))+'\n')
            if remote:remote.input(*values)
            else:subprocess.run(['xdotool',*map(str,values)],env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']),check=True,capture_output=True)
        def record(name,**extra):result['checks'].append(dict(name=name,passed=True,**extra));print(name,flush=True)
        with ControlClient(session['runtime'])as control:
            def state():return control.state()['state']
            def spaces():return state()['workspaces']
            def window(id):return next(w for w in state()['windows']if w['id']==id)
            def snapshot(name):result['snapshots'].append(dict(label=name,state=state(),shell=read('shell-state.json'),ime=read('qt-ime.json')))
            if args.remote_input:
                remote=RemoteInput(session,run,control);result['remote_active']=remote.active
            else:ev('windowfocus','--sync',session['host_window'])
            wait(lambda:read('shell-state.json').get('application_service_ready'),'actual Shell directory ready')
            actor=module.Accessibility(session,run);result['atspi_registration']=wait(lambda:actor.request('locate'),'actual Shell accessibility bus')
            def dock(key):
                focus_dock(control, lambda: read('shell-state.json'), ev, lambda: key, reuse_entry=True, limit=40)
            def launch(name):
                dock('launcher');ev('key','space');actor.node('Search applications','text',focused=True)
                ev('key','ctrl+a')
                if args.top_panel and not remote and len(name) > 100:
                    def typing_metrics():
                        metrics = control.request('metrics')
                        return {k:v for k,v in metrics.items() if k in ('shell_input','native_host_keys','ime_gate')}
                    result['typing'] = []
                    for iteration in range(4):
                        if iteration:
                            ev('key', 'ctrl+a')
                        query = name if iteration % 2 else name.rstrip()
                        sample = dict(before=typing_metrics())
                        result['typing'].append(sample)
                        ev('type', '--clearmodifiers', query)
                        sample['after'] = typing_metrics()
                        wait(lambda: read('shell-state.json').get('catalog_query') == query, 'complete long launcher query', 4)
                else:
                    ev('type','--clearmodifiers',name)
                wait(lambda:len(read('shell-state.json').get('filtered_catalog',[]))==1,'actual Launcher unique result')
                ev('key','Return')
            def fixture_argv(source,env,arguments=()):
                # The probe is its own application. Settings no longer pins Qt
                # libraries in Exec and its private flags do not belong here.
                if (args.x11_launch or args.retirement_backend=='x11')and source=='launcher_probe.py':
                    env=dict(env,QT_QPA_PLATFORM='xcb',DISPLAY=session['xwayland_display'],
                             XAUTHORITY=session['xwayland_authority'],
                             LD_LIBRARY_PATH=ROOT/'.local/compat/usr/lib/x86_64-linux-gnu')
                return ['/usr/bin/env', *(key+'='+str(value) for key,value in env.items()),
                        str(ROOT/'.local/venv/bin/python'), str(ROOT/'tests/clients'/source), *arguments]
            def fixture_entry(identity,name,source,env,arguments=()):
                install_fixture_entry(run/'data',identity,name,fixture_argv(source,env,arguments),visible=True,app_ids=['org.luma.LauncherProbe'if source=='launcher_probe.py'else'org.luma.ModalProbe'])
            def action_reply(operation):
                reply=wait(lambda:(value if (value:=(read('shell-state.json').get('workspace_actions',{}).get('last')or{})).get('event')=='reply'and value.get('action',{}).get('operation')==operation else None),'original workspace action reply')
                record_workspace_reply(reply)
            def record_workspace_reply(reply):
                assert reply['status'] == 'accepted' and reply['consumed'] is True and reply['action_state'] == 'applied', reply
                result.setdefault('accepted_actions', []).append(reply)
            def menu(at_limit=False):
                dock('desktops')
                if args.pointer:
                    root=next(w for w in state()['windows']if w['role']=='shell'and w['mapped'])
                    box=read('shell-state.json')['switcher_ui']['buttons']['desktops'];scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((root['x']+box['x']+box['width']/2)*scale),round((root['y']+box['y']+box['height']/2)*scale),'click',1)
                else:ev('key','space')
                wait(lambda:read('shell-state.json')['switcher_ui']['workspace_menu']['native_focused'],'actual desktop popup keyboard focus')
                if not at_limit:actor.focused_node('New Desktop', 'push button')
            def change_before_dock(operation, destination, label):
                # Core can publish the new desktop before Shell has consumed
                # the reply and retired the menu. Send the next shortcut once.
                menu()
                before = state()
                original = next(w for w in before['windows'] if w['shell_panel'] == 'dock')
                assert original['popup_count'] > 0, 'Missing original Dock workspace menu'
                revision = before['workspaces']['revision']
                choose({'create': 'New Desktop', 'close': 'Close current Desktop'}[operation])
                observation = dict(operation=operation, desktop=destination, revision=revision)
                result.setdefault('workspace_transitions', []).append(observation)

                def ready_for_dock():
                    current = state()
                    if current['workspaces']['active'] != destination:
                        return False
                    root = next((w for w in current['windows'] if w['id'] == original['id']), None)
                    assert root, 'Original Dock withdrawn during desktop change'
                    shell = read('shell-state.json')
                    popup = shell['popup_authority']
                    reply = shell['workspace_actions']['last'] or {}
                    action = reply.get('action') or {}
                    answered = (reply.get('event') == 'reply' and action.get('operation') == operation
                                and action.get('revision') == revision)
                    observation.setdefault('first', dict(popups=root['popup_count'], openings=popup['openings'],
                                                          bound=popup['bound_windows'], replied=answered))
                    if answered and not (root['popup_count'] or popup['openings'] or popup['bound_windows']):
                        return reply

                record_workspace_reply(wait(ready_for_dock, label + ' and original Dock menu closed'))
            def choose(name):
                if args.atspi_actions:
                    node=actor.node(name,'push button')
                    assert 'enabled'in node['states']
                    result['last_at_action']=node
                    assert actor.request('press',path=node['path'])is True
                    return
                if args.pointer:
                    item=wait(lambda:next((item for item in read('shell-state.json')['switcher_ui']['workspace_menu'].get('actions',[])if item['name']==name and item['visible']and item['enabled']),None),'actual visible workspace pointer target')
                    root=next(w for w in state()['windows']if w['role']=='shell'and w['mapped']);box=item['geometry'];scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((root['x']+box['x']+box['width']/2)*scale),round((root['y']+box['y']+box['height']/2)*scale),'click',1)
                    return
                for _ in range(48):
                    ui=read('shell-state.json')['switcher_ui']['workspace_menu']
                    if ui.get('focused_action')==name:
                        wait(lambda:read('shell-state.json')['switcher_ui']['workspace_menu'].get('focused_visible'),'focused desktop control is fully visible')
                        node=actor.focused_node(name, 'push button')
                        assert 'enabled'in node['states'];ev('key','space');return
                    ev('key','Tab');time.sleep(.06)
                raise AssertionError('Desktop action not keyboard reachable: '+name)
            note=next(w for w in state()['windows']if w['title']=='Luma Notes');nid=note['id'];result['original_note']=note
            activate_window_menu(control,run,nid,ev)
            ev('type','--clearmodifiers','desktop-one');wait(lambda:(run/'input.txt').read_text()=='desktop-one','original Notes input')
            if args.hidden_output:
                ev('key','F11')
                wait(lambda:window(nid)['fullscreen']and not window(nid)['layout_pending'],'original Qt Quick Notes commits fullscreen')
            assert spaces()['active']=='1'and window(nid)['workspace']=='1'
            def narrow_output():
                if remote:
                    remote.configure_output(640,480,1.5)
                else:
                    launch('System Settings')
                    settings_window=wait(lambda:next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None),'actual Settings launched for narrow output')
                    result['original_settings']=settings_window
                    wait(lambda:read('display-settings.json').get('model',{}).get('ready'),'actual display controls ready')
                    def click_setting(key):
                        ui=read('display-settings.json')['ui'];box=ui[key];w=next(w for w in state()['windows']if w['id']==settings_window['id'])
                        ev('mousemove',round(w['x']+box['x']+box['width']/2),round(w['y']+box['y']+box['height']/2),'click',1)
                    click_setting('scale');ev('key','Home','key','Down','key','Down','key','Return')
                    for key,value in [('width',640),('height',480)]:
                        click_setting(key);ev('key','ctrl+a');ev('type','--clearmodifiers',str(value));ev('key','Tab')
                        wait(lambda:read('display-settings.json')['model']['draft'][key]==value,'actual original Settings draft '+key)
                    click_setting('apply')
            if args.top_menu:
                def menu_ui(kind):
                    view=read('shell-state.json')
                    return view['top_panel']['menu']if kind=='bar'else view['switcher_ui']['top_menu']
                def enter_bar():
                    view=read('shell-state.json')
                    previous=sum(value['consumed']for value in view['panel_entries'].values())
                    dock_count=view['dock_entry']['consumed']
                    ev('keydown','Super_L','key','F2','keyup','Super_L')
                    wait(lambda:sum(value['consumed']for value in read('shell-state.json')['panel_entries'].values())>previous and read('shell-state.json')['top_panel']['native_focused']and read('shell-state.json')['top_panel']['desktop_focused'],'original native menu bar entry selects its first control')
                    now=state();bar=next(w for w in now['windows']if w.get('shell_panel')=='menu_bar')
                    assert now['dock_keyboard']['panel']=='menu_bar'and now['dock_keyboard']['shell_window']==bar['id']
                    assert read('shell-state.json')['dock_entry']['consumed']==dock_count
                    assert not read('shell-state.json')['shell_root_focused']
                    result.setdefault('menu_bar_entries',[]).append(dict(state=now,view=read('shell-state.json')))
                def open_top(kind):
                    if kind=='bar'and args.menu_entry:
                        enter_bar();ev('key','space')
                    elif kind=='bar':
                        panel=wait(lambda:read('shell-state.json').get('top_panel',{}).get('desktop_button'),'actual bar desktop button')
                        scale=state()['outputs'][0]['scale']
                        ev('mousemove',round((panel['x']+panel['width']/2)*scale),round((panel['y']+panel['height']/2)*scale),'click',1)
                    else:
                        dock('top-menus');ev('key','space')
                    wait(lambda:menu_ui(kind)['visible']and menu_ui(kind)['native_focused']and menu_ui(kind)['opening'],'actual '+kind+' native popup is bound and focused')
                    def coherent_geometry():
                        observed=dict(kind=kind,ui=menu_ui(kind),state=state(),authority=control.request('metrics')['shell_input']['popup_authority'])
                        root=next(w for w in observed['state']['windows']if w.get('shell_panel')==('dock'if kind=='dock'else'menu_bar'))
                        actions=observed['ui']['actions']
                        if not actions:return None
                        box=actions[0]['geometry'];output=observed['state']['outputs'][0]
                        if (28<=root['y']+box['y']<150 and 0<=root['x']+box['x']
                                and root['x']+box['x']+box['width']<=output['width']):return observed
                        result.setdefault('pending_menu_geometry',[]).append(dict(time_ns=time.monotonic_ns(),view=observed))
                        return None
                    observed=wait(coherent_geometry,'actual menu geometry catches the committed output and stays within it')
                    result.setdefault('top_menu_openings',[]).append(observed)
                    capture(session['display'],session['xauthority'],run/('top-menu-'+kind+'-'+str(len(result['top_menu_openings']))+'.png'),session['host_window'])
                    return observed
                def choose_top(kind,name):
                    opening=menu_ui(kind)['opening']
                    for _ in range(48):
                        ui=menu_ui(kind);assert ui['opening']==opening
                        if ui['focused_action']==name:
                            wait(lambda: any(row['name'] == name and row['visible']
                                             for row in menu_ui(kind)['actions']), 'focused popup item is visible')
                            ev('key','space');return
                        ev('key','Tab');time.sleep(.06)
                    raise AssertionError('actual top menu cannot reach '+name)
                if args.bar_pointer:
                    opened=open_top('bar');original=opened['ui']['opening']
                    box=read('shell-state.json')['top_panel']['window_button'];scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale))
                    result['bar_pointer_hover_attempt']=dict(ui=menu_ui('bar'),target=box,origin=opened)
                    wait(lambda:menu_ui('bar')['page']=='window'and menu_ui('bar')['native_focused'],'actual pointer hover over Window switches the live shared popup page')
                    assert menu_ui('bar')['opening']==original and menu_ui('bar')['window']==str(nid)
                    record('actual menu header hover switches one live native popup without replacing its original target or opening')
                    ev('key','Escape');wait(lambda:not menu_ui('bar')['visible'],'pointer hover test closes original popup')
                    activate_window_menu(control,run,nid,ev)
                    def pointer_header(name,command='click'):
                        box=read('shell-state.json')['top_panel'][name+'_button'];scale=state()['outputs'][0]['scale']
                        ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale))
                        ev('mousedown',1)if command=='down'else ev('click',1)
                    def pointer_action(name):
                        row=wait(lambda:next((row for row in menu_ui('bar')['actions']if row['name']==name and row['enabled']and row['visible']),None),'actual drag item '+name)
                        box=row['geometry'];scale=state()['outputs'][0]['scale']
                        ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale))
                        result.setdefault('bar_drag_selections',[]).append(dict(action=name,ui=menu_ui('bar'),state=state()))
                        ev('mouseup',1)
                    pointer_header('desktop','down')
                    wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and menu_ui('bar')['pointer_gesture'],'actual primary press opens live menu before its original release')
                    original=menu_ui('bar')['opening'];box=read('shell-state.json')['top_panel']['window_button'];scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale))
                    wait(lambda:menu_ui('bar')['page']=='window','held primary pointer crosses real Window title')
                    assert menu_ui('bar')['opening']==original and menu_ui('bar')['window']==str(nid)
                    pointer_action('Fill')
                    wait(lambda:window(nid)['maximized']and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'original root press and real popup release actually fill original Notes')
                    reply=read('shell-state.json')['window_actions']['last'];assert reply['event']=='reply'and reply['status']=='accepted'and reply['actor']=='pointer_menu_release'and reply['consumed']and reply['window']==str(nid),reply
                    result['first_bar_drag_reply']=reply
                    activate_window_menu(control,run,nid,ev)
                    record('real press on Desktops, held hover to Window and release on Fill consumes one original gesture and fills only original Notes')
                    activate_window_menu(control,run,nid,ev,operation='unmaximize')
                    activate_window_menu(control,run,nid,ev)
                    ev('keydown','Super_L','key','F2','keyup','Super_L')
                    wait(lambda:read('shell-state.json')['top_panel']['native_focused'],'original keyboard bar entry before pointer rearm')
                    ev('key','space');wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused'],'keyboard-opened live popup before real pointer rearm')
                    previous=menu_ui('bar')['opening']
                    result['keyboard_popup_before_rearm']=menu_ui('bar')
                    pointer_header('window','down')
                    wait(lambda:menu_ui('bar')['pointer_gesture']and menu_ui('bar')['page']=='window'and(read('shell-state.json')['pointer_menu_arm']or{}).get('status')=='accepted','fresh root press re-arms live keyboard popup')
                    assert menu_ui('bar')['opening']==previous and(read('shell-state.json')['pointer_menu_arm']or{})['consumed']
                    result['keyboard_popup_rearm']=dict(ui=menu_ui('bar'),reply=read('shell-state.json')['pointer_menu_arm'])
                    pointer_action('Fill')
                    wait(lambda:window(nid)['maximized']and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'re-armed keyboard popup consumes real release on original Fill')
                    assert read('shell-state.json')['window_actions']['last']['actor']=='pointer_menu_release'
                    activate_window_menu(control,run,nid,ev)
                    record('fresh real header press re-arms the same keyboard-opened popup and its original release applies Fill once')
                    pointer_header('window')
                    wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and not menu_ui('bar')['pointer_gesture'],'ordinary header click latches pointer menu')
                    previous=menu_ui('bar')['opening'];pointer_header('window','down')
                    wait(lambda:menu_ui('bar')['pointer_gesture']and(read('shell-state.json')['pointer_menu_arm']or{}).get('status')=='accepted','fresh press re-arms existing pointer popup')
                    assert menu_ui('bar')['opening']==previous
                    pointer_action('Restore from Fill')
                    wait(lambda:not window(nid)['maximized']and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'re-armed pointer popup restores original window')
                    activate_window_menu(control,run,nid,ev)
                    pointer_header('window');wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and not menu_ui('bar')['pointer_gesture'],'normal latched menu for real ordinary item click')
                    row=next(row for row in menu_ui('bar')['actions']if row['name']=='Fill');box=row['geometry'];scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale),'click',1)
                    wait(lambda:window(nid)['maximized']and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'ordinary real click within latched menu fills original Notes')
                    assert read('shell-state.json')['window_actions']['last']['actor']=='input'
                    activate_window_menu(control,run,nid,ev,operation='unmaximize');activate_window_menu(control,run,nid,ev)
                    record('existing pointer menu re-arms with fresh root input, while a normal item click keeps ordinary pair authority')
                    pointer_header('desktop','down');wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused'],'original desktop header held before drag create')
                    pointer_action('New Desktop');wait(lambda:spaces()['active']=='2'and len(spaces()['entries'])==2,'real drag release creates actual Desktop 2')
                    action_reply('create');assert result['accepted_actions'][-1]['actor']=='pointer_menu_release'
                    menu();choose('Close current Desktop');wait(lambda:len(spaces()['entries'])==1 and spaces()['active']=='1','original Dock closes actual dragged desktop');action_reply('close')
                    activate_window_menu(control,run,nid,ev)
                    record('desktop drag release uses the original menu continuation and legacy Dock closes the created workspace')
                    before=read('shell-state.json')['window_actions']['last']
                    pointer_header('window','down');wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused'],'original held header before outside cancellation')
                    ev('mousemove',10,round((state()['outputs'][0]['height']/2)*state()['outputs'][0]['scale']),'mouseup',1)
                    wait(lambda:not menu_ui('bar')['visible'],'actual release outside the menu and headers cancels pointer tracking')
                    assert read('shell-state.json')['window_actions']['last']==before and not window(nid)['maximized']
                    activate_window_menu(control,run,nid,ev)
                    wait(lambda:control.request('metrics')['pointer_buttons_pressed']==0 and control.request('metrics')['pointer_internal_pressed_count']==0,'all real pointer release state drains')
                    record('release outside cancels with no action and both pointer state sets drain to zero')
                if args.bar_navigation:
                    def return_note():
                        if menu_ui('bar')['visible']:
                            ev('key','Escape');wait(lambda:not menu_ui('bar')['visible'],'actual bar popup closes before return')
                        if not window(nid)['active']:
                            wait(lambda:read('shell-state.json')['top_panel']['native_focused'],'actual bar root receives popup return focus')
                            ev('key','Escape')
                        wait(lambda:window(nid)['active'],'actual original Notes receives bar return')
                    def window_menu(mode='root',target=None):
                        target=nid if target is None else target
                        if mode=='pointer':
                            box=read('shell-state.json')['top_panel']['window_button'];scale=state()['outputs'][0]['scale']
                            ev('mousemove',round((box['x']+box['width']/2)*scale),round((box['y']+box['height']/2)*scale),'click',1)
                        else:
                            enter_bar();ev('key','Right')
                            wait(lambda:read('shell-state.json')['top_panel']['window_focused'],'actual root Right selects Window menu')
                            before=read('shell-state.json')['panel_entries'];generation=state()['dock_keyboard']['generation']
                            ev('keydown','Super_L','key','F2','keyup','Super_L')
                            wait(lambda:not control.request('metrics')['system_keys']['physical_keys'],'actual repeated F2 drains')
                            assert read('shell-state.json')['panel_entries']==before and state()['dock_keyboard']['generation']==generation
                            assert read('shell-state.json')['top_panel']['window_focused']
                            ev('key','space')
                        wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and menu_ui('bar')['page']=='window'and menu_ui('bar')['focused_action']=='Activate Window','actual Window page is bound and focuses its first action')
                        assert menu_ui('bar')['window']==str(target)
                        assert all(row['window']==str(target)for row in menu_ui('bar')['actions'])
                        result.setdefault('window_menu_openings',[]).append(dict(mode=mode,ui=menu_ui('bar'),state=state()))
                        if args.bar_state:
                            selected=window(target);pending=selected['layout_pending'];full=selected['fullscreen'];minimized=selected['minimized']
                            horizontal=selected['maximized_horizontal'];vertical=selected['maximized_vertical']
                            expected={'Activate Window':True,'Minimize':not minimized and not pending,
                                'Fill':not minimized and not pending and not full and not(horizontal and vertical),
                                'Restore from Fill':not minimized and not pending and not full and(horizontal or vertical),
                                'Full Screen':not minimized and not pending and not full,
                                'Exit Full Screen':not minimized and not pending and full,
                                'Center Window':not minimized and not pending and selected['can_center'],
                                'Close Window':selected['can_close'] and not selected['restoring']}
                            if selected.get('can_tile'):
                                tiling_ready=not minimized and not pending and not full
                                expected.update({label: tiling_ready and not selected['tile_refusals'][slot]
                                                 and selected['tile'] != slot for slot, label in TILE_LABELS.items()})
                                expected['Restore from Tile'] = tiling_ready and bool(selected['tile'])
                            partners = [w for w in state()['windows'] if w['id'] != target and w.get('arrange_output')
                                        and w['arrange_output'] == selected['arrange_output']
                                        and w['workspace'] == selected['workspace']]
                            if target != nid:
                                assert partners and partners[-1]['id'] == nid
                            if partners:
                                companion = partners[-1]
                                for first, second in [('left','right'), ('right','left'), ('top','bottom'), ('bottom','top')]:
                                    expected[f'Arrange {first.title()} & {second.title()}'] = not (
                                        selected['tile_refusals'][first] or companion['tile_refusals'][second]
                                        or (selected['tile'], companion['tile']) == (first, second))
                            # Mutually exclusive labels occupy the same row.
                            # A partial fill can still offer both directions.
                            expected.pop('Full Screen' if full else 'Exit Full Screen')
                            if not selected.get('tile'):
                                expected.pop('Restore from Tile', None)
                            if full:
                                expected = {k: v for k, v in expected.items()
                                            if k in ('Activate Window', 'Minimize', 'Exit Full Screen', 'Close Window')}
                            elif horizontal and vertical:
                                expected.pop('Fill')
                            elif not (horizontal or vertical):
                                expected.pop('Restore from Fill')
                            actual={row['name']:row['enabled']for row in menu_ui('bar')['actions']}
                            result.setdefault('bar_action_states',[]).append(dict(window=selected,expected=expected,actual=actual,ui=menu_ui('bar')))
                            assert actual==expected,(actual,expected,selected)

                        from PIL import Image
                        target_path=run/('bar-window-'+str(len(result['window_menu_openings']))+'.png')
                        scale=state()['outputs'][0]['scale']
                        color=json.loads((ROOT/'ui/tokens.json').read_text())['colors']['light']['accent']
                        expected=tuple(int(color[i:i+2],16)for i in(1,3,5));samples=[]
                        def focused_pixel():
                            # Popup focus may arrive before Qt reports the final
                            # screen position of the newly opened native menu.
                            rows={row['name']:row['geometry'] for row in menu_ui('bar')['actions'] if row['visible']}
                            if not all(name in rows for name in ('Activate Window','Minimize')):return False
                            def sample_point(box, offset):
                                return (round((box['x']+offset)*scale),round((box['y']+box['height']/2)*scale))
                            box=rows['Activate Window']
                            point=sample_point(box,2)
                            capture(session['display'],session['xauthority'],target_path,session['host_window'])
                            with Image.open(target_path) as image:
                                frame=image.convert('RGB')
                            actual=frame.getpixel(point)
                            trailing=frame.getpixel(sample_point(box,box['width']-16))
                            neighbor=frame.getpixel(sample_point(rows['Minimize'],2))
                            samples.append(dict(time_ns=time.monotonic_ns(),point=point,actual=actual,
                                                trailing=trailing,neighbor=neighbor))
                            return frame if actual==trailing==expected and neighbor!=expected else None
                        frame=wait(focused_pixel,'only the focused Window command has a full-width accent fill')
                        if len(result['window_menu_openings']) == 1:
                            # The first, full-size menu exposes both rows of layout diagrams.
                            boxes = {row['name']: row['geometry'] for row in menu_ui('bar')['actions'] if row['visible']}
                            if 'Tile Left' in boxes:
                                tiles = [boxes[name] for name in TILE_LABELS.values()]
                                for group in (tiles[:4], tiles[4:]):
                                    assert len({(tile['y'], tile['height']) for tile in group}) == 1, group
                                assert [t['x'] for t in tiles[:4]] == [t['x'] for t in tiles[4:]], tiles
                            for name in ('Center Window', 'Close Window'):
                                row = boxes[name]
                                x = round((row['x'] + row['width']/2)*scale)
                                y = round((row['y'] - 6)*scale)
                                line = [frame.getpixel((x,y+offset))[0] for offset in range(-2,3)]
                                assert max(line)-min(line) >= 25, (name, line)
                            if not args.remote_input and not result.get('window_palette'):
                                result['window_palette'] = verify_menu_palette(
                                    run, session, lambda: menu_ui('bar'), scale, 'window', 'Activate Window')
                        result.setdefault('bar_focus_pixels',[]).append(dict(point=samples[-1]['point'],expected=expected,samples=samples))
                    def window_reply(operation):
                        reply=wait(lambda:(v if(v:=(read('shell-state.json')['window_actions'].get('last')or{})).get('event')=='reply'and v.get('operation')==operation else None),'original window menu reply '+operation)
                        assert reply['status']=='accepted'and reply['consumed']is True and reply['window']==str(nid)and reply['action_state']in('submitted','applied','deferred'),reply
                        result.setdefault('bar_window_replies',[]).append(reply)
                    def open_tile_menu(root):
                        if root == 'bar':
                            actor.press('Window menu', 'push button')
                            def current():
                                menu = menu_ui('bar')
                                return menu if menu['visible'] and menu['native_focused'] and menu['page'] == 'window' else None
                        else:
                            application = window(nid)['application']
                            row = wait(lambda: next((r for r in read('shell-state.json')['switcher_ui']['dock_buttons']
                                                     if r['application'] == application), None), 'original Notes Dock entry')
                            dock(row['key'])
                            ev('key', 'Down')
                            def current():
                                return next((m for m in read('shell-state.json')['switcher_ui']['window_menus']
                                             if m['application'] == application and m['visible'] and m['native_focused']), None)
                        opening = wait(current, f'actual {root} window menu opened')
                        if root == 'bar':
                            assert opening['window'] == str(nid)
                        else:
                            assert any(item['window'] == str(nid) and item['focused'] for item in opening['items'])
                        return current, opening['opening']

                    def close_tile_menu(root):
                        if root == 'bar':
                            return_note()
                        elif not window(nid)['active']:
                            ev('key', 'Escape')
                            wait(lambda: window(nid)['active'], 'Dock focus returns to original Notes')

                    def disabled_tile(menu, opening, label, explanation):
                        node = actor.node(label, 'push button')
                        assert 'enabled' not in node['states'] and node['description'] == explanation, node
                        before = read('shell-state.json')['window_actions']
                        pressed = actor.request('press', path=node['path'])
                        after = read('shell-state.json')['window_actions']
                        assert after == before and menu()['opening'] == opening, (before, after, menu())
                        return dict(node=node, pressed=pressed, opening=opening)

                    def press_tile(menu, opening, label, operation, tile, geometry):
                        node = actor.node(label, 'push button')
                        assert 'enabled' in node['states'], node
                        assert actor.request('press', path=node['path']) is True
                        def committed():
                            selected = window(nid)
                            return (menu() is None and selected['tile'] == tile and not selected['layout_pending']
                                    and [selected[key] for key in ('x', 'y', 'width', 'height')] == geometry
                                    and selected)
                        selected = wait(committed, f'AT commits {label} on original Notes')
                        window_reply(operation)
                        reply = result['bar_window_replies'][-1]
                        parts = opening.split(':')
                        assert reply['actor'] == 'native_accessibility' and reply['opening'] == parts[-1]
                        assert reply['popup'] == parts[0] and reply['action_state'] == 'submitted', reply
                        return dict(node=node, reply=reply, geometry=geometry, tile=selected['tile'])

                    if args.bar_atspi:
                        before = window(nid)
                        floating = [before[k] for k in ('x', 'y', 'width', 'height')]
                        area = state()['outputs'][0]['work_area']
                        split = area['width'] // 2
                        left = [area['x'], area['y'], split, area['height']]
                        right = [area['x'] + split, area['y'], area['width'] - split, area['height']]
                        menu, opening = open_tile_menu('bar')
                        ev('key', 'End')
                        wait(lambda: menu() and menu()['focused_action'] == 'Close Window',
                             'keyboard reaches the last row and reveals the disabled restore control')
                        disabled = disabled_tile(menu, opening, 'Restore from Tile', 'The window is floating.')
                        ev('key', 'Home')
                        wait(lambda: menu() and menu()['focused_action'] == 'Activate Window',
                             'keyboard reveals the original tiling actions again')
                        placed = press_tile(menu, opening, 'Tile Left', 'tile_left', 'left', left)
                        close_tile_menu('bar')
                        record('Native AT reads why floating restore is disabled and tiles the original Notes from the Window menu',
                               disabled=disabled, selected=placed)

                        menu, opening = open_tile_menu('dock')
                        disabled = disabled_tile(menu, opening, 'Tile Left', 'The window is already tiled here.')
                        placed = press_tile(menu, opening, 'Tile Right', 'tile_right', 'right', right)
                        close_tile_menu('dock')
                        record('Native AT skips the selected tile and places the window on the opposite side from the Dock menu',
                               disabled=disabled, selected=placed)

                        menu, opening = open_tile_menu('dock')
                        restored = press_tile(menu, opening, 'Restore from Tile', 'untile', None, floating)
                        close_tile_menu('dock')
                        assert (run/'input.txt').read_text() == 'desktop-one'
                        record('Native AT from the Dock restores the original rectangle and preserves Notes text', restored=restored)

                    if args.bar_state:
                        def rect(w):
                            return [w[key] for key in ('x', 'y', 'width', 'height')]

                        floating = rect(window(nid))
                        x, y, width, height = rect(state()['outputs'][0]['work_area'])
                        half_w, half_h = width // 2, height // 2
                        corners = {
                            'top_left': [x, y, half_w, half_h],
                            'top_right': [x + half_w, y, width - half_w, half_h],
                            'bottom_left': [x, y + half_h, half_w, height - half_h],
                            'bottom_right': [x + half_w, y + half_h, width - half_w, height - half_h],
                        }

                        def placed_in(slot):
                            w = window(nid)
                            return w['tile'] == slot and not w['layout_pending'] and rect(w) == corners[slot]

                        keyboard = []
                        for index, slot in enumerate(corners):
                            operation = 'tile_' + slot
                            if index in (0, 3):
                                window_menu()
                                original_opening = menu_ui('bar')['opening']
                                choose_top('bar', TILE_LABELS[slot])
                                wait(lambda: placed_in(slot) and not menu_ui('bar')['visible'], 'actual bar corner geometry')
                                window_reply(operation)
                                reply = result['bar_window_replies'][-1]
                                assert reply['opening'] == original_opening.split(':')[-1], reply
                                close_tile_menu('bar')
                            else:
                                reply = activate_window_menu(control, run, nid, ev, operation=operation)['window_action']
                                wait(lambda: placed_in(slot), 'actual Dock corner geometry')
                                close_tile_menu('dock')
                            assert reply['actor'] == 'input' and reply['action_state'] == 'submitted', reply
                            keyboard.append(dict(slot=slot, geometry=corners[slot], reply=reply))
                        window_menu()
                        # Exercise a genuinely disabled command on the current tile.
                        label = TILE_LABELS[window(nid)['tile']]
                        row=next(row for row in menu_ui('bar')['actions']if row['name']==label)
                        assert not row['enabled']and row['visible'],row
                        before=read('shell-state.json')['window_actions']
                        at=row['geometry'];scale=state()['outputs'][0]['scale']
                        ev('mousemove',round((at['x']+at['width']/2)*scale),round((at['y']+at['height']/2)*scale),'click',1)
                        if args.bar_atspi:
                            node=actor.node(label,'push button');assert 'enabled'not in node['states'],node
                            pressed=actor.request('press',path=node['path'])
                        else:node=pressed=None
                        ev('key','Tab')
                        wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['focused_action']=='Minimize','real Tab after disabled click skips unavailable operations')
                        after=read('shell-state.json')['window_actions']
                        assert after['last']==before['last']and after['pending']==0 and after['inflight']==0,(before,after)
                        assert not window(nid)['maximized']and not window(nid)['fullscreen']
                        result.setdefault('bar_disabled_controls',[]).append(dict(label=label,before=before,after=after,atspi_node=node,atspi_press=pressed,ui=menu_ui('bar')))
                        ev('key','shift+Tab');wait(lambda:menu_ui('bar')['focused_action']=='Activate Window','actual ShiftTab returns through enabled action chain')
                        return_note()
                        record('the current tile is disabled and a real click sends no action')
                        activate_window_menu(control, run, nid, ev, operation='untile')
                        wait(lambda: window(nid)['tile'] is None and rect(window(nid)) == floating,
                             'keyboard restore returns to original floating rectangle')
                        close_tile_menu('dock')
                        record('real keyboard input reaches all four corners from the bar and Dock and restores Notes',
                               corners=keyboard, restored=floating)

                        if args.bar_atspi:
                            accessible = []
                            for index, slot in enumerate(corners):
                                root = 'bar' if index in (0, 3) else 'dock'
                                menu, opening = open_tile_menu(root)
                                accessible.append(press_tile(menu, opening, TILE_LABELS[slot], 'tile_' + slot,
                                                             slot, corners[slot]))
                                close_tile_menu(root)
                            menu, opening = open_tile_menu('bar')
                            restored = press_tile(menu, opening, 'Restore from Tile', 'untile', None, floating)
                            close_tile_menu('bar')
                            assert (run/'input.txt').read_text() == 'desktop-one'
                            record('actual AT-SPI reaches all four corners and restores the same Notes text and rectangle',
                                   corners=accessible, restored=restored)

                    opened=open_top('bar');opening=opened['ui']['opening']
                    if not args.remote_input:
                        result['spaces_palette'] = verify_menu_palette(
                            run, session, lambda: menu_ui('bar'), state()['outputs'][0]['scale'], 'spaces', 'New Desktop')
                    for key,page in [('Right','window'),('Left','desktops'),('Right','window')]:
                        ev('key',key);wait(lambda:menu_ui('bar')['page']==page and bool(menu_ui('bar')['focused_action']),'actual open-menu '+key+' selects '+page)
                        assert menu_ui('bar')['opening']==opening and menu_ui('bar')['native_focused']and menu_ui('bar')['window']==str(nid)
                        result.setdefault('bar_page_transitions',[]).append(dict(key=key,ui=menu_ui('bar')))
                    def cancel_on_page_switch(key):
                        opening = menu_ui('bar')['opening']
                        ev('key', 'Tab')
                        wait(lambda: menu_ui('bar')['focused_action'] == 'Minimize', 'original Window Minimize focus')
                        ev('keydown', key)
                        try:
                            wait(lambda: read('shell-state.json')['window_actions']['pending'] == 1,
                                 f'held {key} captures the original Minimize action')
                            held = read('shell-state.json')['window_actions']
                            ev('key', 'Right')
                            wait(lambda: menu_ui('bar')['page'] == 'desktops'
                                 and menu_ui('bar')['focused_action'] == 'New Desktop', 'the actual desktop page has focus')
                        finally:
                            ev('keyup', key)
                        wait(lambda: read('shell-state.json')['window_actions']['pending'] == 0,
                             f'the old {key} press cancels when its page hides')
                        after = read('shell-state.json')['window_actions']
                        assert len(spaces()['entries']) == 1 and not window(nid)['minimized']
                        assert menu_ui('bar')['opening'] == opening and after['last'] == held['last']
                        return dict(held=held, after=after, state=state())

                    result['bar_navigation_cancel'] = cancel_on_page_switch('space')
                    capture(session['display'],session['xauthority'],run/'bar-navigation-cancel.png',session['host_window'])
                    return_note()
                    window_menu()
                    result['bar_enter_cancel'] = cancel_on_page_switch('Return')
                    return_note()
                    record('real open-menu arrows keep one exact native opening and switching pages cancels held Space or Enter without creating a desktop')
                    for label,operation,flag,expected in [('Fill','maximize','maximized',True),('Restore from Fill','unmaximize','maximized',False),('Full Screen','fullscreen','fullscreen',True),('Exit Full Screen','unfullscreen','fullscreen',False)]:
                        window_menu();choose_top('bar',label)
                        wait(lambda:window(nid)[flag]==expected and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'actual original Window '+label+' commits')
                        window_reply(operation);return_note()
                    record('root arrows and repeated shortcut retain selected Window menu; original Fill/Restore and fullscreen actions consume their own input')
                    window_menu('pointer');choose_top('bar','Minimize')
                    wait(lambda:window(nid)['minimized']and not menu_ui('bar')['visible'],'actual pointer Window menu minimizes pinned original Notes');window_reply('minimize')
                    activate_window_menu(control,run,nid,ev);wait(lambda:window(nid)['active']and not window(nid)['minimized'],'original Dock restores original minimized Notes')
                    window_menu();choose_top('bar','Activate Window');window_reply('activate')
                    wait(lambda:window(nid)['active']and not menu_ui('bar')['visible'],'Window Activate uses original pinned Notes')
                    assert(run/'input.txt').read_text()=='desktop-one'
                    record('actual Window pointer menu and keyboard activation preserve original target, Notes contents and legacy Dock restore')
                    directory=run/'panel-probe';directory.mkdir()
                    fixture_entry('org.luma.BarWindowProbe.desktop','Bar window probe','launcher_probe.py',dict(LUMA_APPLICATION_STATE_DIR=directory))
                    launch('Bar window probe')
                    probe=wait(lambda:(json.loads((directory/'probe.json').read_text())if(directory/'probe.json').exists()else None),'actual worker-owned original bar target probe')
                    result['panel_probe_pid']=probe['pid']
                    target=wait(lambda:next((w for w in state()['windows']if w['pid']==probe['pid']and w['active']),None),'actual probe receives original foreground')
                    wait(lambda:read('shell-state.json')['top_panel']['window']==str(target['id']),'bar displays original active probe before pinning target')
                    window_menu(target=target['id']);opening=menu_ui('bar')['opening']
                    probe_sequence=0
                    if args.bar_state:
                        for _ in range(12):
                            if menu_ui('bar')['focused_action']=='Fill':break
                            ev('key','Tab')
                            time.sleep(.04)
                        assert menu_ui('bar')['focused_action']=='Fill'
                        ev('keydown','space');wait(lambda:read('shell-state.json')['window_actions']['pending']==1,'real original Fill held before client state changes')
                        held=read('shell-state.json')['window_actions'];probe_sequence+=1
                        (directory/'command.json').write_text(json.dumps(dict(sequence=probe_sequence,command='layout',layout='maximize')))
                        wait(lambda:window(target['id'])['maximized']and not window(target['id'])['layout_pending'],'original client commits its own actual maximization request while Shell action remains held')
                        def fill_cancelled():
                            panel = menu_ui('bar')
                            pending = read('shell-state.json')['window_actions']['pending']
                            result['fill_cancellation'] = dict(pending=pending, ui=panel)
                            return pending == 0 and panel['focused_action'] == 'Activate Window'
                        wait(fill_cancelled, 'disabled original Fill cancels its captured press and selects available action')
                        ev('keyup','space')
                        after=read('shell-state.json')['window_actions']
                        assert after['last']==held['last']and after['inflight']==0,(held,after)
                        assert menu_ui('bar')['opening']==opening and menu_ui('bar')['window']==str(target['id'])and not window(nid)['maximized']
                        result['bar_state_cancel']=dict(held=held,after=after,target=window(target['id']),ui=menu_ui('bar'))
                        probe_sequence+=1
                        (directory/'command.json').write_text(json.dumps(dict(sequence=probe_sequence,command='layout',layout='normal')))
                        wait(lambda:not window(target['id'])['maximized']and not window(target['id'])['layout_pending']and any(row['name']=='Fill'and row['enabled']for row in menu_ui('bar')['actions']),'original client restores and original menu availability updates again')
                        record('real client state change disables original held Fill, cancels its capture without action and preserves exact target and opening')

                    ev('key','Tab');wait(lambda:menu_ui('bar')['focused_action']=='Minimize','real probe Minimize focus')
                    ev('keydown','space');wait(lambda:read('shell-state.json')['window_actions']['pending']==1,'real probe held Window intention')
                    original=read('shell-state.json')['window_actions']
                    (directory/'command.json').write_text(json.dumps(dict(sequence=probe_sequence+1,command='destroy_windows')))
                    wait(lambda:not any(w['id']==target['id']and w['mapped']for w in state()['windows']),'original client actually destroys its original native window')
                    wait(lambda:menu_ui('bar')['focused_action']=='No selected window'and all(not row['enabled']for row in menu_ui('bar')['actions']),'withdrawn target has no enabled action and a real focusable empty state')
                    ev('keyup','space');wait(lambda:read('shell-state.json')['window_actions']['pending']==0,'withdrawal cancels original held Window action')
                    assert menu_ui('bar')['window']==str(target['id'])and menu_ui('bar')['opening']==opening
                    assert read('shell-state.json')['window_actions']['last']==original['last']and not window(nid)['minimized']
                    result['bar_target_withdrawal']=dict(original=target,held=original,after=read('shell-state.json')['window_actions'],ui=menu_ui('bar'),state=state())
                    capture(session['display'],session['xauthority'],run/'bar-window-withdrawn.png',session['host_window'])
                    ev('key','Left');wait(lambda:menu_ui('bar')['page']=='desktops','empty window page can still navigate to real Desktops page')
                    ev('key','Escape');wait(lambda:not menu_ui('bar')['visible'],'withdrawn original menu closes normally')
                    activate_window_menu(control,run,nid,ev);wait(lambda:window(nid)['active'],'real Dock returns to original Notes after another target withdraws')
                    (directory/'command.json').write_text(json.dumps(dict(sequence=probe_sequence+2,command='exit')))
                    wait(lambda:not Path('/proc',str(probe['pid'])).exists(),'withdrawn probe exits through its original client command')
                    record('actual target withdrawal cancels held action, pins old identity without retargeting Notes and preserves empty-page keyboard navigation')
                    if args.bar_atspi:
                        for label,operation,expected in [('Fill','maximize',True),('Restore from Fill','unmaximize',False)]:
                            opened=actor.press('Window menu','push button')
                            wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and menu_ui('bar')['page']=='window','actual explicit bar Accessible Press opens bound Window page')
                            assert menu_ui('bar')['window']==str(nid)
                            original=menu_ui('bar');pressed=actor.press(label,'push button')
                            wait(lambda:window(nid)['maximized']==expected and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'actual explicit native AT Window '+label)
                            window_reply(operation);assert result['bar_window_replies'][-1]['actor']=='native_accessibility'
                            result.setdefault('bar_native_accessibility',[]).append(dict(opener=opened,action=pressed,ui=original,reply=result['bar_window_replies'][-1]))
                            return_note()
                        record('explicit Native AT bar opening and Window Fill/Restore consume their original popup context and target')
                if args.menu_entry:
                    enter_bar()
                    before=read('shell-state.json');generation=state()['dock_keyboard']['generation']
                    ev('keydown','Super_L','key','F2','keyup','Super_L')
                    wait(lambda:not control.request('metrics')['system_keys']['physical_keys'],'repeated menu shortcut drains its real modifier prefix')
                    assert state()['dock_keyboard']['generation']==generation
                    assert read('shell-state.json')['panel_entries']==before['panel_entries']
                    dock('launcher')
                    assert state()['dock_keyboard']['panel']=='dock'and state()['dock_keyboard']['return_window']==nid
                    enter_bar();assert state()['dock_keyboard']['return_window']==nid
                    ev('key','Escape');wait(lambda:window(nid)['active'],'cross-root borrowed focus returns to original Notes')
                    record('dedicated menu bar shortcut consumes its exact native entry; repeated entry and Dock-to-bar transition retain original return target')

                    headers = [('desktops', 'menu', 'Return'), ('window', 'menu', 'KP_Enter'),
                               ('controls', 'control_center', 'Return'), ('notifications', 'notification_center', 'KP_Enter')]
                    activations = []
                    order = ['desktops', 'window', 'search', 'notifications', 'controls']
                    for name, diagnostics, key in headers:
                        enter_bar()

                        def panel():
                            return read('shell-state.json')['top_panel']

                        for destination in order[1:order.index(name)+1]:
                            ev('key', 'Right')
                            wait(lambda: panel()['selected_menu'] == destination,
                                 f'keyboard selects the {destination} header')
                        original = control.request('metrics')['shell_input']['popup_authority']
                        previous_action = read('shell-state.json')['window_actions']['last']
                        original_workspace = spaces()['active']
                        ev('keydown', key)
                        try:
                            def opened():
                                popup = panel()[diagnostics]
                                if popup['visible'] and popup['native_focused'] and popup['opening']:
                                    return popup

                            popup = wait(opened, f'{key} opens the native {name} popup')
                            if diagnostics == 'menu':
                                assert popup['page'] == name and popup['window'] == str(nid)
                            accepted = control.request('metrics')['shell_input']['popup_authority']
                            assert accepted['accepted'] == original['accepted'] + 1
                            assert accepted['rejected'] == original['rejected']
                            ev('sleep', .6)
                            assert panel()[diagnostics]['opening'] == popup['opening']
                            assert control.request('metrics')['shell_input']['popup_authority']['accepted'] == accepted['accepted']
                            assert read('shell-state.json')['window_actions']['last'] == previous_action
                            assert spaces()['active'] == original_workspace and not window(nid)['minimized']
                        finally:
                            ev('keyup', key)

                        ev('key', 'Escape')
                        wait(lambda: not panel()[diagnostics]['visible'] and panel()['native_focused'],
                             f'first Escape returns from {name} to the menu bar')
                        ev('key', 'Escape')
                        wait(lambda: window(nid)['active'], f'second Escape restores Notes from {name}')
                        activations.append(dict(header=name, key=key, opening=popup['opening'], window=nid))
                    record('Return and keypad Enter open all four system headers once and Escape restores the original Notes',
                           headers=activations)
                second,third=('3','4')if args.bar_pointer else('2','3')
                first=open_top('bar')
                ev('key','Escape')
                if args.menu_entry:
                    wait(lambda:not menu_ui('bar')['visible']and read('shell-state.json')['top_panel']['native_focused'],'first Escape returns from popup to actual bar root')
                    ev('key','Escape')
                wait(lambda:not menu_ui('bar')['visible']and window(nid)['active'],'bar popup dismissal restores original Notes focus')
                ev('type','--clearmodifiers','--','-bar-cancel');wait(lambda:(run/'input.txt').read_text()=='desktop-one-bar-cancel','original Notes receives text after actual bar popup cancellation')
                record('actual '+('dedicated bar keyboard'if args.menu_entry else'bar pointer')+' pair opens its own native menu and Escape restores original application input')
                open_top('bar');choose_top('bar','New Desktop')
                wait(lambda:spaces()['active']==second and len(spaces()['entries'])==2,'actual bar menu creates Desktop 2');action_reply('create')
                assert window(nid)['workspace']=='1'and not window(nid)['visible']
                record('actual bar popup action consumes its original input and creates a real desktop without moving Notes')
                keyboard=open_top('dock')
                dock_window=next(w for w in state()['windows']if w.get('shell_panel')=='dock')
                assert state()['dock_keyboard']['shell_window']==dock_window['id']
                tools={item['key']:item['geometry'] for item in read('shell-state.json')['switcher_ui']['dock_controls']}
                # The magnifying Dock uses a shared tool cell, including Menus.
                menus=tools['top-menus']
                # The strip fits the current application count and reserves
                # magnification space. Compare with the actual tool pitch.
                assert menus['width']==tools['desktops']['width']==tools['windows']['width']==tools['apps']['width'],tools
                assert menus['width'] >= 48 and menus['height'] >= 48, tools
                assert tools['desktops']['x']+tools['desktops']['width']<=menus['x']
                assert menus['x']+menus['width']<=tools['trash']['x']
                box=keyboard['ui']['actions'][0]['geometry']
                assert dock_window['y']+box['y']>=28 and dock_window['y']+box['y']<150
                assert keyboard['ui']['opening']!=first['ui']['opening']
                choose_top('dock','New Desktop')
                wait(lambda:spaces()['active']==third and len(spaces()['entries'])==3,'actual Dock-owned keyboard top menu creates Desktop 3');action_reply('create')
                record('actual Dock keyboard entry opens a separately bound top-positioned menu and applies its own input action')
                activate_window_menu(control,run,nid,ev);wait(lambda:spaces()['active']=='1','original Note activated through actual Dock')
                open_top('bar');choose_top('bar','Switch to Desktop '+second)
                wait(lambda:spaces()['active']==second,'actual bar menu switches to Desktop 2');action_reply('switch')
                open_top('dock');choose_top('dock','Close current Desktop')
                wait(lambda:len(spaces()['entries'])==2 and all(row['id']!=second for row in spaces()['entries']),'actual keyboard menu closes original Desktop 2');action_reply('close')
                narrow_output()
                wait(lambda:state()['outputs'][0]['width']==640 and state()['outputs'][0]['scale']==1.5 and not any(w['layout_pending']for w in state()['windows']if w['mapped']),'actual narrow fractional output before top menu reuse')
                activate_window_menu(control,run,nid,ev)
                open_top('bar');choose_top('bar','Switch to Desktop '+third)
                wait(lambda:spaces()['active']==third,'actual narrow bar menu switches to Desktop 3');action_reply('switch')
                open_top('dock');choose_top('dock','Switch to Desktop 1')
                wait(lambda:spaces()['active']=='1','actual narrow keyboard menu returns to original desktop');action_reply('switch')
                record('both original menu roots reopen at the top within a 640-wide 1.5-scale output and retain real desktop actions')
                activate_window_menu(control,run,nid,ev)
                if args.bar_atspi:
                    observations = []
                    refusals = window(nid)['tile_refusals']
                    for root in ('bar', 'dock'):
                        tile_menu, opening = open_tile_menu(root)
                        for tile in ('left', 'top_left'):
                            label = TILE_LABELS[tile]
                            if refusals[tile] is None:
                                node = actor.node(label, 'push button')
                                assert 'enabled' in node['states'], node
                                observations.append(dict(node=node, opening=opening))
                            else:
                                assert refusals[tile] == 'minimum_size', refusals
                                observations.append(disabled_tile(tile_menu, opening, label,
                                                                  'Window is too large for this tile'))
                        if root == 'dock':
                            ev('key', 'Escape')
                            wait(lambda: tile_menu() is None, 'disabled Dock tile menu closes on Escape')
                        close_tile_menu(root)
                    assert window(nid)['tile'] is None
                    record('both AT-SPI menus reflect the original window minimum at 640 wide and 1.5 scale',
                           menus=observations, tile_refusals=refusals)
                if args.bar_pointer:
                    for label,expected in [('Fill',True),('Restore from Fill',False)]:
                        pointer_header('window','down')
                        wait(lambda:menu_ui('bar')['visible']and menu_ui('bar')['native_focused']and menu_ui('bar')['pointer_gesture'],'actual narrow held Window header before '+label)
                        pointer_action(label)
                        wait(lambda:window(nid)['maximized']==expected and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'actual fractional narrow pointer drag '+label)
                        reply=read('shell-state.json')['window_actions']['last']
                        assert reply['actor']=='pointer_menu_release'and reply['status']=='accepted'and reply['consumed'],reply
                        result.setdefault('narrow_drag_replies',[]).append(reply)
                        activate_window_menu(control,run,nid,ev)
                    record('real pointer drag Fill and Restore retain exact native popup authority at 640 by 480 and 1.5 scale')
                if args.bar_navigation:
                    for label,operation,expected in [('Fill','maximize',True),('Restore from Fill','unmaximize',False)]:
                        window_menu();choose_top('bar',label)
                        wait(lambda:window(nid)['maximized']==expected and not window(nid)['layout_pending']and not menu_ui('bar')['visible'],'actual narrow fractional Window '+label)
                        window_reply(operation);return_note()
                    record('both real menu pages remain keyboard usable at 640 by 480 and 1.5 scale with original window input and geometry')
                ev('type','--clearmodifiers','--','-top-menu-final')
                wait(lambda:(run/'input.txt').read_text()=='desktop-one-bar-cancel-top-menu-final','original Note retains actual text and receives input after both top menu paths')
                record('actual bar and Dock-owned menu paths switch and close desktops while preserving original application input')
                if args.menu_entry:
                    ev('key','F11');wait(lambda:window(nid)['fullscreen']and not window(nid)['layout_pending'],'original Notes fullscreens before direct menu bar borrow')
                    entered=open_top('bar')
                    bar=next(w for w in state()['windows']if w.get('shell_panel')=='menu_bar')
                    wait(lambda:bar['id']in control.request('metrics')['presented_windows'],'actual borrowed menu bar is presented above fullscreen')
                    ev('key','Escape');wait(lambda:read('shell-state.json')['top_panel']['native_focused'],'fullscreen popup first Escape returns to exact bar')
                    ev('key','Escape');wait(lambda:window(nid)['active']and window(nid)['fullscreen'],'second Escape restores original fullscreen application')
                    result['fullscreen_menu_entry']=entered
                    ev('type','--clearmodifiers','--','-fullscreen-menu')
                    wait(lambda:(run/'input.txt').read_text().endswith('-top-menu-final-fullscreen-menu'),'original fullscreen Notes receives actual text after menu borrow')
                    ev('key','F11');wait(lambda:not window(nid)['fullscreen']and not window(nid)['layout_pending'],'Notes exits fullscreen before actual Shell replacement')
                    record('direct native menu bar entry opens over fullscreen and two Escapes restore original fullscreen editor input')
                    old=read('session.json')['shell_pid'];old_bar=bar['id'];result.setdefault('replaced_shell_pids',[]).append(old)
                    os.kill(old,signal.SIGKILL)
                    new=wait(lambda:(pid if(pid:=read('session.json')['shell_pid'])!=old else None),'supervisor actually replaces original Shell process')
                    wait(lambda:read('shell-state.json').get('application_service_ready')and any(w['pid']==new and w.get('shell_panel')=='menu_bar'and w['mapped']and w['buffer']for w in read('shell-state.json')['state']['windows'])and bool(read('shell-state.json')['panel_entries']),'new Shell exact panel root is mapped and registered')
                    assert not any(w['id']==old_bar for w in state()['windows'])
                    enter_bar();assert state()['dock_keyboard']['return_window']==nid
                    ev('key','Escape');wait(lambda:window(nid)['active'],'new native menu bar entry returns to unchanged original Notes')
                    ev('type','--clearmodifiers','--','-new-shell-menu')
                    wait(lambda:(run/'input.txt').read_text()=='desktop-one-bar-cancel-top-menu-final-fullscreen-menu-new-shell-menu','original Notes content and actual input survive Shell replacement and new panel entry')
                    result['menu_entry_replacement']=dict(old_pid=old,new_pid=new,old_bar=old_bar,window=window(nid),panel_entries=read('shell-state.json')['panel_entries'])
                    record('actual Shell SIGKILL replacement creates new independent native root observer and preserves original application input')
                snapshot('top-menu-final');capture(session['display'],session['xauthority'],run/'top-menu.png',session['host_window'])
                result['passed']=True
            elif args.top_panel:
                def panels():
                    now=state()
                    bar=next((w for w in now['windows']if w.get('shell_panel')=='menu_bar'and w['mapped']and w['buffer']),None)
                    dock=next((w for w in now['windows']if w.get('shell_panel')=='dock'and w['mapped']and w['buffer']),None)
                    return (bar,dock)if bar and dock else None
                bar,dock_window=wait(panels,'actual independent top panel and original Dock mapped')
                assert bar['role']=='panel'and dock_window['role']=='shell'and bar['pid']==dock_window['pid']==session['shell_pid']
                output=state()['outputs'][0]
                assert bar['x']==0 and bar['y']==0 and bar['width']==output['width']and bar['height']==28
                assert output['work_area']['y']==28 and output['work_area']['height']==output['height']-44-state().get('dock_bottom_edge_inset',16)-state().get('dock_bottom_thickness',88)
                wait(lambda:read('shell-state.json').get('top_panel',{}).get('window')==str(nid),'top panel reflects actually active original Notes')
                result['original_panels']=dict(bar=bar,dock=dock_window,ui=read('shell-state.json')['top_panel'])
                record('authenticated Shell has distinct bar and Dock with top work-area reservation and real current application')
                activate_window_menu(control,run,nid,ev,operation='maximize')
                wait(lambda:window(nid)['maximized']and not window(nid)['layout_pending'],'actual Notes work-area fill commits')
                assert window(nid)['y']==28 and window(nid)['height']==output['work_area']['height']
                activate_window_menu(control,run,nid,ev)
                ev('type','--clearmodifiers','--','-filled');wait(lambda:(run/'input.txt').read_text()=='desktop-one-filled','original maximized Notes editor input')
                record('actual work-area fill leaves the bar and Dock uncovered and original editor usable')
                wait(lambda:bar['id']in control.request('metrics')['presented_windows'],'actual top panel is presented before the pointer probe')
                # The former x=20 target now opens the system menu. Probe the
                # spacer between the last window action and status controls.
                panel=read('shell-state.json')['top_panel']
                left=panel['window_button']['x']+panel['window_button']['width']
                right=panel['search_button']['x']
                assert right-left>100
                ev('mousemove',round((left+right)/2),14)
                wait(lambda:control.request('metrics')['pointer_window']==bar['id'],'actual interactive panel owns its visible pointer region')
                before=control.request('metrics')['shell_input']['issued']
                ev('click',1)
                wait(lambda:control.request('metrics')['shell_input']['issued']>before,'actual bar pointer event reaches Core before receipt observation')
                result['panel_pointer_probe']=dict(before=before,after=control.request('metrics')['shell_input']['issued'],
                    pointer_window=control.request('metrics')['pointer_window'],presented=control.request('metrics')['presented_windows'])
                assert result['panel_pointer_probe']['after']>result['panel_pointer_probe']['before']and result['panel_pointer_probe']['pointer_window']==bar['id']
                assert not read('shell-state.json')['catalog_popup_visible']
                activate_window_menu(control,run,nid,ev);ev('type','--clearmodifiers','--','-panel-click')
                wait(lambda:(run/'input.txt').read_text()=='desktop-one-filled-panel-click','original Notes resumes after the actual interactive bar background click')
                record('actually presented interactive bar receives its own pointer input without performing a desktop action')
                ev('key','F11');wait(lambda:window(nid)['fullscreen']and not window(nid)['layout_pending'],'actual Notes fullscreen commit')
                wait(lambda:not window(bar['id'])['visible']and not window(dock_window['id'])['visible'],'existing fullscreen scene hides both actual Shell panels')
                result['fullscreen_panels']=dict(bar=window(bar['id']),dock=window(dock_window['id']),note=window(nid))
                record('actual fullscreen client keeps the full output and hides bar and Dock under the existing scene policy')
                ev('key','F11');wait(lambda:not window(nid)['fullscreen']and not window(nid)['layout_pending'],'original Notes exits fullscreen')
                menu();choose('New Desktop');action_reply('create');wait(lambda:spaces()['active']=='2','real new desktop')
                wait(lambda:read('shell-state.json')['top_panel']['name']=='Desktop','empty actual workspace has no stale foreground app label')
                directory=run/'panel-probe';directory.mkdir()
                name='Long application '+('verified desktop name '*5)
                fixture_entry('org.luma.PanelProbe.desktop',name,'launcher_probe.py',dict(LUMA_APPLICATION_STATE_DIR=directory))
                launch(name)
                probe=wait(lambda:(json.loads((directory/'probe.json').read_text())if(directory/'probe.json').exists()else None),'actual long-name worker-owned application')
                result['panel_probe_pid']=probe['pid']
                test=wait(lambda:next((w for w in state()['windows']if w['pid']==probe['pid']and w['active']),None),'actual probe receives foreground through real Launcher')
                wait(lambda:read('shell-state.json')['top_panel']['window']==str(test['id']),'bar follows actual new application')
                (directory/'command.json').write_text(json.dumps(dict(sequence=1,command='title',title='Luma Menu Bar')))
                wait(lambda:window(test['id'])['title']=='Luma Menu Bar','ordinary original client changes its own real title')
                assert window(test['id'])['role']=='application'and window(test['id'])['shell_panel']is None
                record('ordinary process cannot obtain panel role or reserved placement by copying the trusted bar title')
                narrow_output()
                wait(lambda:state()['outputs'][0]['width']==640 and state()['outputs'][0]['scale']==1.5 and not any(w['layout_pending']for w in state()['windows']if w['mapped']),'real narrow fractional output layouts commit')
                activate_window_menu(control,run,test['id'],ev)
                wait(lambda:read('shell-state.json')['top_panel']['window']==str(test['id'])and read('shell-state.json')['top_panel']['truncated'],'actual long app name elides on narrow bar')
                bar,dock_window=panels();ui=read('shell-state.json')['top_panel']
                assert bar['width']==640 and bar['buffer']['width']==960 and bar['buffer']['height']==42 and ui['compact']
                assert ui['application_geometry']['x']+ui['application_geometry']['width']<=ui['clock_geometry']['x']
                observed_clock=time.time()
                assert ui['clock']in{time.strftime('%H:%M',time.localtime(observed_clock)),time.strftime('%H:%M',time.localtime(observed_clock-2))}
                result['narrow_panel']=dict(bar=bar,dock=dock_window,ui=ui,output=state()['outputs'][0],clock_observed_epoch=observed_clock)
                record('actual 640-wide fractional bar elides the long app name, retains clock and uses native scaled buffers')
                assert ui['name'] == name.strip(), ui['name']
                title = ui['application_geometry']
                ev('mousemove', round((title['x'] + title['width']/2)*1.5), 21)
                def title_hint():
                    hint = read('shell-state.json')['top_panel']['header_hint']
                    return hint if hint.get('text') == ui['name'] and hint['lines'] > 1 and not hint['truncated'] else None
                hint = wait(title_hint, 'full application name in a wrapped panel hint', 5)
                assert not hint['focused'] and window(test['id'])['active']
                assert 6 <= hint['x'] and hint['x'] + hint['width'] <= 634 and hint['y'] >= 28, hint
                def painted_hint():
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    center = round((title['x'] + title['width']/2)*1.5)
                    y = round((hint['y'] + 4)*1.5)
                    if frame.getpixel((center, y))[0] < 235:
                        return None
                    # Require the last line of text on the light hint surface.
                    x = round((hint['x'] + hint['width']/2)*1.5)
                    bottom = round((hint['y'] + hint['height'] - 7)*1.5)
                    strip = frame.crop((x-120, bottom-21, x+120, bottom)).convert('L')
                    if sum(strip.histogram()[:145]) > 100 and sum(strip.histogram()[235:]) > 3000:
                        return frame
                wait(painted_hint, 'application hint paints its tip and last line').save(run/'application-hint.png')
                record('hovering the truncated name preserves application focus', hint=hint)
                ev('key','ctrl+q');wait(lambda:not any(w['pid']==probe['pid']for w in state()['windows']),'original worker-owned probe closes normally')
                wait(lambda: not read('shell-state.json')['top_panel']['header_hint'], 'retire the closed application hint')
                activate_window_menu(control,run,nid,ev)
                wait(lambda:spaces()['active']=='1'and read('shell-state.json')['top_panel']['window']==str(nid),'original Dock cross-desktop activation restores Notes and bar state')
                ev('type','--clearmodifiers','--','-panel-final')
                wait(lambda:(run/'input.txt').read_text()=='desktop-one-filled-panel-click-panel-final','original Notes keeps all actual text after bar and output changes')
                record('real Dock keyboard routing retains original application and actual input across desktop and output changes')
                snapshot('top-panel-final');capture(session['display'],session['xauthority'],run/'top-panel.png',session['host_window'])
                result['passed']=True
            elif args.wayland_child_admission:
                parent_dir=run/'native-parent';parent_dir.mkdir()
                fixture_entry('org.luma.NativeParent.desktop','Native Parent Probe','launcher_probe.py',{'LUMA_APPLICATION_STATE_DIR':parent_dir},['--no-window'])
                launch('Native Parent Probe')
                parent_state=lambda:json.loads((parent_dir/'probe.json').read_text())
                wait(lambda:(parent_dir/'probe.json').exists(),'real accepted native parent without windows')
                result['native_parent_pid']=parent_state()['pid']
                (parent_dir/'command.json').write_text(json.dumps(dict(sequence=1,command='spawn_child')))
                child=wait(lambda:next(iter(parent_state().get('children',[])),None),'real native parent spawns its own child process')
                child_dir=Path(child['directory']);child_state=lambda:json.loads((child_dir/'probe.json').read_text())
                wait(lambda:(child_dir/'probe.json').exists(),'child actual QApplication establishes original native connection')
                result['native_child_pid']=child['pid'];assert child_state()['pid']==child['pid']and child['pid']!=result['native_parent_pid']
                menu();choose('New Desktop');wait(lambda:spaces()['active']=='2','actual new desktop after child connected without a window');action_reply('create')
                (run/'owner-gate/arm').touch();(child_dir/'command.json').write_text(json.dumps(dict(sequence=1,command='show')))
                original=wait(lambda:next((w for w in state()['windows']if w['pid']==child['pid']and w['mapped']),None),'actual child first map')
                held=wait(lambda:read('owner-gate/held.json'),'original native child worker binding held after process ancestry proof')
                assert held['values']['pid']==child['pid']and held['values']['window']==str(original['id'])
                if args.retirement_backend=='x11':assert held['values']['owner_binding']==window(original['id'])['x11_owner']['binding']
                else:assert held['values']['client_generation']==original['client_generation']
                result['native_child_held']=held;result['native_child_before_binding']=window(original['id'])
                snapshot('native-child-held');time.sleep(.15)
                frame=capture(session['display'],session['xauthority'],run/'native-child-held.png',session['host_window'])
                x,y=original['x'],original['y']
                pixels=crop_delta(frame,(x+50,y+90,x+150,y+150))
                ev('mousemove',original['x']+120,original['y']+80,'click',1);ev('type','--clearmodifiers','not-for-native-child');time.sleep(.1)
                result['native_child_pixels']=pixels;result['native_child_client_before_binding']=child_state()
                isolated=not window(original['id'])['visible']and pixels<=PIXEL_TOLERANCE and child_state()['windows'][0]['text']==''
                if args.retired_instance_bind:
                    activate_window_menu(control,run,original['id'],ev);ev('type','--clearmodifiers','before-retire')
                    wait(lambda:child_state()['windows'][0]['text']=='before-retire','live original child input before actual instance retirement')
                    result['retirement_before']=state()
                    (run/'owner-gate/retire-request').touch();result['retirement']=wait(lambda:read('owner-gate/retired.json'),'original worker actually retires original live instance')
                    result['retirement_after']=state()
                    ev('type','--clearmodifiers','--','-after-retire');time.sleep(.1)
                    result['retired_child_client']=child_state();result['retired_note_text']=(run/'input.txt').read_text()
                    result['retired_child_window']=window(original['id'])
                (run/'owner-gate/release').touch();result['native_child_completed']=wait(lambda:read('owner-gate/completed.json'),'original native child bind actually completes')
                if args.retired_instance_bind:
                    snapshot('after-retirement-and-original-bind-release')
                    assert result['native_child_completed'].get('error')=='instance_unavailable'
                    assert not window(original['id'])['visible']and not window(original['id'])['active']and child_state()['windows'][0]['text']=='before-retire'and result['retired_note_text']=='desktop-one-after-retire','retired original instance must not become unmanaged, render or receive the subsequent input'
                    record('live instance retirement fences its original window and rejects original delayed bind')
                    (child_dir/'command.json').write_text(json.dumps(dict(sequence=2,command='destroy_windows')))
                    wait(lambda:not any(w['pid']==child['pid']for w in state()['windows']),'original client has no remaining windows')
                    (child_dir/'command.json').write_text(json.dumps(dict(sequence=3,command='new_window')))
                    replacement=wait(lambda:next((w for w in state()['windows']if w['pid']==child['pid']and w['mapped']),None),'same live original client maps a new owner-verified root')
                    if args.retirement_backend=='wayland':assert replacement['client_generation']==original['client_generation']
                    else:
                        attempt=wait(lambda:read('owner-gate/owner-attempt-'+str(replacement['id'])+'.json'),'actual original worker submits new XRes owner with held instance source')
                        result['retired_connection_owner_attempt']=attempt
                        assert attempt['values']['client_resource_base']==result['native_child_before_binding']['x11_owner']['client_resource_base']
                        if 'reply'in attempt:
                            replacement=wait(lambda:(w if(w:=window(replacement['id']))and w['x11_owner']else None),'actual XRes owner accepted on replacement')
                        else:assert attempt['error']=='instance_unavailable'
                    result['retired_connection_new_window']=replacement
                    assert replacement['id']!=original['id']
                    time.sleep(.15);capture(session['display'],session['xauthority'],run/'retired-client-new-root.png',session['host_window'])
                    if replacement['visible']:activate_window_menu(control,run,replacement['id'],ev)
                    ev('type','--clearmodifiers','--','-after-new-root');time.sleep(.1)
                    result['retired_connection_client']=child_state();result['retired_connection_note_text']=(run/'input.txt').read_text()
                    assert not replacement['visible']and child_state()['windows'][1]['text']==''and(run/'input.txt').read_text()=='desktop-one-after-retire-after-new-root','retired original client must not regain rendering or input after destroying all its windows'
                    record('retired client namespace survives all window destruction and rejects a new root on the same connection')
                    (child_dir/'command.json').write_text(json.dumps(dict(sequence=4,command='exit')))
                    wait(lambda:parent_state()['children'][0]['exit_code']==0,'live retired child exits normally through its actual fixture command')
                    (parent_dir/'command.json').write_text(json.dumps(dict(sequence=2,command='exit')))
                    wait(lambda:not Path('/proc',str(result['native_parent_pid'])).exists(),'retired parent exits normally after actual child reap')
                    record('retirement preserves independent Notes input and actual parent/child normal exits')
                    result['passed']=True

                if not args.retired_instance_bind:
                    if args.native_owner_admission:
                        assert result['native_child_completed']['reply']['owner_binding']
                        result['native_owner_validation']=read('owner-gate/validation.json')
                        assert len(result['native_owner_validation'])==7 and all(row['passed']for row in result['native_owner_validation'])
                        record('original worker native owner keeps exact binding and rejects changed connection, process and retirement')
                    else:assert result['native_child_completed']['reply']['bound']is True
                    assert isolated,'unbound native child must not render on the other desktop or receive its real click input'
                    wait(lambda:window(original['id'])['workspace']=='1'and not window(original['id'])['visible'],'actual native child proof resolves original accepted scene')
                    wait(lambda:window(original['id'])['launch_instance_generation']is not None,'original native child instance binding completes')
                    audit=[json.loads(line)for line in(run/'application-authority.jsonl').read_text().splitlines()]
                    worker_generation=next(row['worker_generation']for row in audit if row['command']=='worker_register')
                    owner_row=next(row for row in audit if row['command']=='worker_bind_native_window_owner'and row['request']['window']==str(original['id']))
                    result['native_child_owner']=owner_row
                    before_native=state()['window_owners']['verified_native_windows']
                    bind_rejected=control.request('worker_bind_native_window_owner',worker_generation=worker_generation,**owner_row['request'])
                    retire_rejected=control.request('worker_retire_native_window_owner',worker_generation=worker_generation,window=str(original['id']),client_generation=original['client_generation'],owner_binding=owner_row['reply']['owner_binding'])
                    assert bind_rejected['status']=='rejected'and retire_rejected['status']=='rejected'and state()['window_owners']['verified_native_windows']==before_native
                    result['ordinary_native_owner_rejections']=[bind_rejected,retire_rejected]
                    record('ordinary peer cannot replay real native owner registration or retirement')
                    record('native child original first map remains hidden and unclickable until original binding')
                    activate_window_menu(control,run,original['id'],ev);ev('type','--clearmodifiers','native-child-live')
                    wait(lambda:child_state()['windows'][0]['text']=='native-child-live','original native child accepts actual Dock activation and real text')
                    ev('key','ctrl+q');wait(lambda:parent_state()['children'][0]['exit_code']==0,'original child exits and parent reaps it')
                    (parent_dir/'command.json').write_text(json.dumps(dict(sequence=2,command='exit')))
                    wait(lambda:not Path('/proc',str(result['native_parent_pid'])).exists(),'original parent exits normally')
                    record('native child and accepted parent preserve real process identity and exit normally')
                    ev('keydown','Super_L','key','Right','keyup','Super_L');wait(lambda:spaces()['active']=='2','actual empty desktop for independently launched native client')
                    unmanaged=run/'unmanaged-native';unmanaged.mkdir()
                    argv=fixture_argv('launcher_probe.py',dict(LUMA_APPLICATION_STATE_DIR=unmanaged,QT_QPA_PLATFORM='wayland',WAYLAND_DISPLAY=session['wayland_display'],XDG_RUNTIME_DIR=session['runtime'],DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],XDG_DATA_HOME=run/'data',XDG_CONFIG_HOME=run/'config',XDG_STATE_HOME=run/'state',XDG_CACHE_HOME=run/'cache'))
                    direct_env=dict(env);direct_env.pop('LUMA_CONTROL_TOKEN',None)
                    with(run/'unmanaged-native.log').open('wb')as output:unmanaged_process=subprocess.Popen(argv,env=direct_env,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
                    result['unmanaged_pid']=unmanaged_process.pid
                    independent=wait(lambda:next((w for w in state()['windows']if w['pid']==unmanaged_process.pid and w['mapped']and w['visible']),None),'real unmanaged native client admitted through original worker proof')
                    assert independent['launch_instance_generation']is None and independent['workspace']=='2'
                    result['unmanaged_native_window']=independent
                    activate_window_menu(control,run,independent['id'],ev);ev('type','--clearmodifiers','unmanaged-native-live')
                    wait(lambda:json.loads((unmanaged/'probe.json').read_text())['windows'][0]['text']=='unmanaged-native-live','independent native client remains editable')
                    ev('key','ctrl+q');wait(lambda:unmanaged_process.poll()==0,'independent native client exits normally')
                    record('independent unmanaged native client remains visible, editable and exits normally')
                    snapshot('native-child-final');result['passed']=True
            elif args.toolkits:
                titles={'qt':'Luma Notes','gtk':'Luma GTK Probe','chromium':'Luma Chromium Probe','x11':'Luma X11 Probe'}
                targets=wait(lambda:(found if all(found.values())else None)if (found:={kind:next((w for w in state()['windows']if w['title']==title and w['mapped']and w['buffer']),None)for kind,title in titles.items()})else None,'four real toolkit roots')
                result['toolkit_originals']=targets
                def text(kind,identity,value):
                    w=wait(lambda:(w if (w:=window(identity))['active']else None),'actual original toolkit focus')
                    if kind in ('qt','chromium'):x,y=w['x']+120,w['y']+(180 if kind=='qt'else 150)
                    else:
                        entry=read(kind+'-geometry.json')['entry']
                        x=w['x']-w['geometry_offset']['x']+entry[0]+entry[2]/2
                        y=w['y']-w['geometry_offset']['y']+entry[1]+entry[3]/2
                    ev('mousemove',round(x),round(y),'click',1,'key','ctrl+a');ev('type','--clearmodifiers',value)
                    if kind=='qt':wait(lambda:(run/'input.txt').read_text()==value,'actual Qt text')
                    elif kind=='chromium':wait(lambda:window(identity)['title']=='Luma Chromium | '+value,'actual Chromium text')
                    else:wait(lambda:read(kind+'-state.json').get('text')==value,'actual GTK or X11 text')
                def restart_shell(label):
                    before=state();old=read('session.json')['shell_pid'];core_epoch=control.epoch
                    def members(value):
                        fields=('id','pid','backend','parent','workspace','minimized','x','y','width','height','fullscreen','maximized','application','launch_instance_generation','window_generation','client_generation','title')
                        return {str(w['id']):{key:w[key]for key in fields}for w in value['windows']if w['role']=='application'}
                    def editor_state():
                        return dict(qt=(run/'input.txt').read_text(),**{kind:{key:read(kind+'-state.json').get(key)for key in ('text','dialog_text','dialog_open')}for kind in ('gtk','x11')})
                    before_editors=editor_state()
                    expected=members(before);original_spaces={key:before['workspaces'][key]for key in ('active','entries')}
                    ticks=Path('/proc',str(old),'stat').read_text().rsplit(')',1)[1].split()[19]
                    result.setdefault('replaced_shell_pids',[]).append(old)
                    snapshot(label+'-before-Shell-loss')
                    fd=os.pidfd_open(old)
                    try:
                        assert Path('/proc',str(old),'stat').read_text().rsplit(')',1)[1].split()[19]==ticks
                        signal.pidfd_send_signal(fd,signal.SIGKILL)
                    finally:os.close(fd)
                    def recovered():
                        manifest=read('session.json');now=state();ui=read('shell-state.json')
                        if manifest['shell_pid']==old:return None
                        shell=next((w for w in now['windows']if w['role']=='shell'and w['pid']==manifest['shell_pid']and w['mapped']and w['buffer']and w['visible']),None)
                        if not shell or not now['shell_connected']or not ui.get('application_service_ready'):return None
                        if not any(w['pid']==manifest['shell_pid']for w in ui.get('state',{}).get('windows',[])):return None
                        if shell['id']not in control.request('metrics')['presented_windows']:return None
                        return dict(old_pid=old,new_pid=manifest['shell_pid'],old_start_ticks=ticks,state=now,diagnostic=ui)
                    recovered_state=wait(recovered,'new actual Shell is mapped, presented and synchronized',20)
                    result['replaced_shell_pids'].append(recovered_state['new_pid'])
                    assert control.epoch==core_epoch and members(recovered_state['state'])==expected
                    assert editor_state()==before_editors
                    recovered_state['retained_editors']=before_editors
                    assert {key:recovered_state['state']['workspaces'][key]for key in original_spaces}==original_spaces
                    assert not recovered_state['diagnostic']['switcher_ui']['workspace_menu']['visible']
                    assert not recovered_state['diagnostic']['switcher_ui']['active']
                    actor.request('retarget',pid=recovered_state['new_pid'])
                    wait(lambda:actor.request('locate'),'new Shell original AT-SPI registration')
                    wait(lambda:not Path('/proc',str(old)).exists(),'old private Shell process reaped')
                    result.setdefault('shell_recoveries',[]).append(dict(label=label,**recovered_state))
                    record(label+' actual Shell replacement retains original window identities, desktops and minimized state')
                for desktop,(kind,original)in enumerate(targets.items(),2):
                    identity=original['id'];activate_window_menu(control,run,identity,ev);text(kind,identity,kind+'-source')
                    menu();choose('New Desktop');wait(lambda:spaces()['active']==str(desktop),'new toolkit destination');action_reply('create')
                    assert not window(identity)['visible']and window(identity)['workspace']=='1'
                    activate_window_menu(control,run,identity,ev)
                    menu();choose('Send current window to Desktop '+str(desktop));action_reply('move')
                    wait(lambda:window(identity)['workspace']==str(desktop)and not window(identity)['visible'],'actual toolkit root moved to hidden desktop')
                    activate_window_menu(control,run,identity,ev);wait(lambda:spaces()['active']==str(desktop),'actual Dock enters original toolkit desktop')
                    text(kind,identity,kind+'-destination')
                    record(kind+' original root moves through Shell and cross-desktop Dock preserves actual editor input')
                    activate_window_menu(control,run,identity,ev,operation='minimize');wait(lambda:window(identity)['minimized'],'actual toolkit minimize')
                    ev('keydown','Super_L','key','Left','keyup','Super_L');wait(lambda:spaces()['active']=='1','source desktop after minimize')
                    if args.shell_recovery:
                        if kind=='qt':menu()
                        restart_shell(kind+'-hidden-minimized')
                    activate_window_menu(control,run,identity,ev)
                    wait(lambda:spaces()['active']==str(desktop)and not window(identity)['minimized']and window(identity)['active'],'actual cross-desktop minimized restoration')
                    text(kind,identity,kind+'-restored');record(kind+' minimized original restores across desktops with live input')
                    if kind in ('gtk','x11'):
                        w=window(identity);box=read(kind+'-geometry.json')['dialog_button']
                        ev('mousemove',round(w['x']-w['geometry_offset']['x']+box[0]+box[2]/2),round(w['y']-w['geometry_offset']['y']+box[1]+box[3]/2),'click',1)
                        child=wait(lambda:next((w for w in state()['windows']if w['title']==original['title']+' Dialog'and w['mapped']and w['active']),None),'actual toolkit modal child')
                        wait(lambda:window(child['id'])['workspace']==str(desktop),'actual modal inherits moved root desktop')
                        ev('type','--clearmodifiers',kind+'-modal');wait(lambda:read(kind+'-state.json').get('dialog_text')==kind+'-modal','actual toolkit modal text')
                        ev('keydown','Super_L','keydown','shift','key','Left','keyup','shift','keyup','Super_L')
                        wait(lambda:all(window(i)['workspace']=='1'for i in (identity,child['id'])),'whole toolkit modal tree follows deepest active child')
                        activate_window_menu(control,run,identity,ev,expected_window_id=child['id'])
                        ev('type','--clearmodifiers','--','-moved');wait(lambda:read(kind+'-state.json').get('dialog_text')==kind+'-modal-moved','moved original toolkit modal input')
                        if args.shell_recovery:
                            restart_shell(kind+'-live-modal')
                            activate_window_menu(control,run,identity,ev,expected_window_id=child['id'])
                            ev('type','--clearmodifiers','--','-recovered')
                            wait(lambda:read(kind+'-state.json').get('dialog_text')==kind+'-modal-moved-recovered','original modal resumes input after actual Shell loss')
                            record(kind+' original modal relation and actual editor input survive Shell replacement')
                        ev('key','Escape');wait(lambda:not read(kind+'-state.json').get('dialog_open'),'actual modal closes normally')
                        wait(lambda:not any(w['id']==child['id']and w['mapped']for w in state()['windows'])and window(identity)['active'],'Core finishes original modal unmap and restores original parent focus before next gesture')
                        ev('keydown','Super_L','key','Right','keyup','Super_L');wait(lambda:spaces()['active']==str(desktop),'return to empty toolkit destination')
                        record(kind+' real modal inherits moved desktop and complete tree moves without losing input')
                    menu();choose('Close current Desktop');action_reply('close')
                    wait(lambda:spaces()['active']=='1'and window(identity)['workspace']=='1','toolkit desktop closes preserving original root')
                    activate_window_menu(control,run,identity,ev);text(kind,identity,kind+'-final')
                    assert window(identity)['pid']==original['pid']
                    record(kind+' close and migration retain original process, window and actual input')
                snapshot('toolkits-final');capture(session['display'],session['xauthority'],run/'toolkits.png',session['host_window'])
                result['passed']=True
            elif args.capacity:
                for desktop_id in range(2,17):
                    menu();choose('New Desktop')
                    wait(lambda:spaces()['active']==str(desktop_id),'actual repeated desktop creation')
                    action_reply('create')
                assert len(spaces()['entries'])==16
                menu(at_limit=True)
                disabled=actor.node('New Desktop','push button')
                assert 'enabled'not in disabled['states']
                before=read('shell-state.json')['workspace_actions']['last']
                assert actor.request('press',path=disabled['path'])is True
                time.sleep(.15)
                assert read('shell-state.json')['workspace_actions']['last']==before and len(spaces()['entries'])==16
                ev('key','Escape')
                record('actual sixteen-desktop limit disables creation and ignores disabled native AT Press')
                activate_window_menu(control,run,nid,ev)
                wait(lambda:spaces()['active']=='1','actual off-space activation returns to original note')
                menu(at_limit=True);choose('Send current window to Desktop 16')
                wait(lambda:window(nid)['workspace']=='16'and spaces()['active']=='1','actual long-menu keyboard move reaches final desktop')
                action_reply('move')
                ev('keydown','Super_L','key','Left','keyup','Super_L')
                wait(lambda:spaces()['active']=='16'and window(nid)['active'],'wrap-around shortcut activates last desktop')
                ev('type','--clearmodifiers','--','-capacity')
                wait(lambda:(run/'input.txt').read_text()=='desktop-one-capacity','original note input at last desktop')
                record('long workspace menu scrolls the focused destination into view and preserves original editor')
                menu(at_limit=True);choose('Close current Desktop')
                wait(lambda:len(spaces()['entries'])==15 and window(nid)['workspace']=='15','closing final desktop preserves its window on neighbor')
                action_reply('close')
                snapshot('capacity-final');capture(session['display'],session['xauthority'],run/'capacity.png',session['host_window'])
                record('last desktop close remains keyboard-reachable after scrolling sixteen entries')
                result['passed']=True
            else:
                menu();choose('New Desktop')
                wait(lambda:spaces()['active']=='2','real Shell creates second desktop');action_reply('create')
                assert window(nid)['mapped']and not window(nid)['visible']and window(nid)['workspace']=='1'
                if args.atspi_actions:
                    original=result['last_at_action'];before_action=read('shell-state.json')['workspace_actions']['last'];before_space=spaces()
                    wait(lambda:not read('shell-state.json')['switcher_ui']['workspace_menu']['visible'],'original action popup actually closes')
                    result['hidden_at_reply']=actor.request('press',path=original['path'])
                    time.sleep(.15)
                    assert spaces()==before_space and read('shell-state.json')['workspace_actions']['last']==before_action
                    record('cached hidden desktop action is ignored without a new request or workspace mutation')
                snapshot('empty-second')
                frame=capture(session['display'],session['xauthority'],run/'empty-second.png',session['host_window'])
                x,y=note['x'],note['y']
                pixels=crop_delta(frame,(x+50,y+90,x+150,y+150))
                assert pixels<=PIXEL_TOLERANCE,pixels
                result['empty_desktop_crop']=pixels
                ev('mousemove',note['x']+100,note['y']+180,'click',1)
                ev('type','--clearmodifiers','hidden-must-not-type');time.sleep(.15);assert(run/'input.txt').read_text()=='desktop-one'
                record('real Shell creates a desktop while preserving and isolating original Notes')
                dock('launcher');ev('key','space');actor.node('Search applications','text',focused=True)
                ev('type','--clearmodifiers','System Settings');wait(lambda:len(read('shell-state.json').get('filtered_catalog',[]))==1,'actual Launcher search');ev('key','Return')
                settings=wait(lambda:next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']),None),'real Settings on second desktop');sid=settings['id'];result['original_settings']=settings
                wait(lambda:window(sid)['workspace']=='2'and window(sid)['active'],'new root assigned and focused on current desktop')
                record('real Launcher app receives the current desktop without moving the hidden app')
                if args.hidden_output:
                    for width,height,scale in [(1120,720,1.25),(1280,800,1.0)]:
                        request=remote.configure_output(width,height,scale)if remote else control.request('configure_output',width=width,height=height,scale=scale)
                        assert request['status']=='accepted'
                        wait(lambda:state()['outputs'][0]['configuration_id']==request['configuration_id']and not window(nid)['layout_pending'],'hidden fullscreen Qt Quick commits actual output reconfiguration',12)
                        assert spaces()['active']=='2'and not window(nid)['visible']and window(nid)['fullscreen']
                        assert window(nid)['width']==width and window(nid)['height']==height
                        snapshot('hidden-output-'+str(request['configuration_id']))
                    record('hidden fullscreen Qt Quick commits actual resize and fractional scale without blocking current desktop')
                ev('keydown','Super_L','key','Tab','keyup','Super_L')
                wait(lambda:spaces()['active']=='1'and window(nid)['active'],'actual global app switcher activates an original window on another desktop')
                ev('type','--clearmodifiers','--','-switcher')
                wait(lambda:(run/'input.txt').read_text()=='desktop-one-switcher','actual input after cross-desktop switcher confirmation')
                record('actual application switcher crosses desktops and restores original input')
                ev('keydown','Super_L','key','Right','keyup','Super_L')
                wait(lambda:spaces()['active']=='2'and window(sid)['active'],'actual right shortcut restores second desktop')
                ev('keydown','Super_L','key','Left','keyup','Super_L')
                wait(lambda:spaces()['active']=='1'and window(nid)['active'],'actual shortcut restores first desktop focus')
                ev('type','--clearmodifiers','--','-back');wait(lambda:(run/'input.txt').read_text()=='desktop-one-switcher-back','restored real editor input')
                assert not window(sid)['visible']and window(sid)['mapped'];record('workspace shortcut restores original editor and excludes other desktop input')
                ev('keydown','Super_L','keydown','shift','key','Right','keyup','shift','keyup','Super_L')
                wait(lambda:window(nid)['workspace']=='2','actual shortcut moves original window')
                assert spaces()['active']=='1'and not window(nid)['visible'];record('move shortcut retains original window and leaves source desktop active')
                activate_window_menu(control,run,nid,ev)
                wait(lambda:spaces()['active']=='2'and window(nid)['active'],'actual Dock activation switches to original off-desktop window')
                ev('type','--clearmodifiers','--','-dock');wait(lambda:(run/'input.txt').read_text()=='desktop-one-switcher-back-dock','cross-space Dock input')
                record('actual Dock activation enters the target desktop with original window and contents')
                menu();choose('Send current window to Desktop 1')
                wait(lambda:window(nid)['workspace']=='1'and spaces()['active']=='2','actual Shell moves fixed window without following it')
                action_reply('move');assert not window(nid)['visible']and window(sid)['active'];record('actual Shell move preserves target identity and restores remaining source window')
                menu();choose('Close current Desktop')
                wait(lambda:spaces()['active']=='1'and len(spaces()['entries'])==1,'actual Shell closes second desktop')
                action_reply('close');assert window(nid)['workspace']==window(sid)['workspace']=='1'
                assert window(nid)['pid']==note['pid']and window(sid)['pid']==settings['pid'];record('closing a desktop migrates original windows without losing identity')
                delayed=run/'delayed-client';delayed.mkdir()
                fixture_entry('org.luma.WorkspaceDelay.desktop','Workspace Delayed Probe','launcher_probe.py',
                    {'LUMA_APPLICATION_STATE_DIR':delayed},['--no-window'])
                launch('Workspace Delayed Probe')
                wait(lambda:(delayed/'probe.json').exists(),'actual accepted process runs with no window')
                delay_state=lambda:json.loads((delayed/'probe.json').read_text())
                assert delay_state()['windows']==[];result['delayed_pid']=delay_state()['pid']
                if args.x11_launch:
                    libraries={}
                    for line in Path('/proc',str(result['delayed_pid']),'maps').read_text().splitlines():
                        fields=line.split(maxsplit=5)
                        if len(fields)==6 and any(name in fields[5]for name in ('libqxcb.so','libQt6XcbQpa.so','libxcb-cursor.so')):
                            library=Path(fields[5]);assert library.is_file()and library.stat().st_ino==int(fields[4])
                            libraries[str(library)]=digest(library)
                    assert any('libqxcb.so'in name for name in libraries)and any('libxcb-cursor.so'in name for name in libraries)
                    result['x11_fixture_loaded_libraries']=libraries
                menu();choose('New Desktop');wait(lambda:spaces()['active']=='3','closed desktop identifier is never reused');action_reply('create')
                record('created desktop IDs are monotonic across close and recreate')
                if args.first_map_admission:(run/'owner-gate/arm').touch()
                (delayed/'command.json').write_text(json.dumps(dict(sequence=1,command='show')))
                late=wait(lambda:next((w for w in state()['windows']if (w['pid']==result['delayed_pid']or(args.owner_proof_admission and w['backend']=='x11'and w['title']=='Luma Launcher Probe 0'))and w['mapped']),None),'original accepted process creates a real late window')
                if args.first_map_admission:
                    held=wait(lambda:read('owner-gate/held.json'),'actual late first-map instance binding held')
                    assert held['values']['window']==str(late['id'])and held['values']['pid']==result['delayed_pid']
                    result['first_map_held']=held
                    snapshot('first-map-before-instance-bind')
                    time.sleep(.15)
                    frame=capture(session['display'],session['xauthority'],run/'first-map-held.png',session['host_window'])
                    x,y=late['x'],late['y']
                    pixels=crop_delta(frame,(x+50,y+90,x+150,y+150))
                    result['first_map_pixels']=pixels;result['first_map_window']=window(late['id'])
                    ev('mousemove',late['x']+120,late['y']+80,'click',1)
                    ev('type','--clearmodifiers','not-for-hidden-window');time.sleep(.1)
                    result['first_map_client']=delay_state()
                    isolated=not window(late['id'])['visible']and pixels<=PIXEL_TOLERANCE and delay_state()['windows'][0]['text']==''
                    (run/'owner-gate/release').touch()
                    result['first_map_release']=wait(lambda:read('owner-gate/released.json'),'original first-map instance bind explicitly released')
                    assert result['first_map_release']['explicit']
                    result['first_map_completed']=wait(lambda:read('owner-gate/completed.json'),'original held call returns its actual acknowledgement')
                    assert isolated,'unverified background first-map must not render or receive actual pointer input'
                    record('actual background first-map remains unpresented and unclickable before original instance bind')
                    for name in ['held.json','released.json','completed.json','release']:(run/'owner-gate'/name).unlink(missing_ok=True)
                if args.x11_launch:
                    result['late_x11_window']=wait(lambda:(w if (w:=window(late['id'])).get('x11_owner')and w.get('launch_instance_generation')else None),'actual original XRes-owned X11 late window')
                if args.owner_proof_admission:
                    assert result['first_map_window']['x11_owner']is None
                    acknowledgement=result['first_map_completed']['reply'];assert acknowledgement['binding_state']=='pending'
                    observations=[json.loads(line)for line in(run/'application-authority.jsonl').read_text().splitlines()]
                    proof=next((row for row in observations if row.get('command')=='worker_poll_window_owner'and row.get('request',{}).get('pending_id')==acknowledgement['pending_id']and row.get('reply',{}).get('binding_state')=='bound'),None)
                    assert proof and proof['reply']['owner_binding']==result['late_x11_window']['x11_owner']['binding'],'original unextended owner proof must actually bind, without replacing the held call'
                    result['first_map_original_proof']=proof
                wait(lambda:window(late['id'])['workspace']=='1','late window remains on original accepted launch desktop')
                assert spaces()['active']=='3'and not window(late['id'])['visible']and not window(late['id'])['active']
                snapshot('late-original-workspace');record('accepted no-window launch maps later onto its original desktop without stealing current input')
                if args.first_map_admission:
                    unmanaged=run/'unmanaged-client';unmanaged.mkdir()
                    argv=fixture_argv('launcher_probe.py',dict(LUMA_APPLICATION_STATE_DIR=unmanaged,
                        XDG_RUNTIME_DIR=session['runtime'],DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                        XDG_DATA_HOME=run/'data',XDG_CONFIG_HOME=run/'config',XDG_STATE_HOME=run/'state',XDG_CACHE_HOME=run/'cache'))
                    direct_env=dict(env);direct_env.pop('LUMA_CONTROL_TOKEN',None)
                    with(run/'unmanaged.log').open('wb')as output:
                        unmanaged_process=subprocess.Popen(argv,env=direct_env,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
                    result['unmanaged_pid']=unmanaged_process.pid
                    unowned=wait(lambda:next((w for w in state()['windows']if w['pid']==unmanaged_process.pid and w['mapped']and w['visible']and w.get('x11_owner')),None),'actual unmanaged X11 root admitted after real owner proof')
                    assert unowned['launch_instance_generation']is None and unowned['workspace']=='3'
                    result['unmanaged_window']=unowned
                    activate_window_menu(control,run,unowned['id'],ev)
                    ev('type','--clearmodifiers','unmanaged-live')
                    wait(lambda:json.loads((unmanaged/'probe.json').read_text())['windows'][0]['text']=='unmanaged-live','actual unmanaged original window receives input')
                    ev('key','ctrl+q');wait(lambda:unmanaged_process.poll()==0,'unmanaged application exits normally')
                    wait(lambda:not any(w['id']==unowned['id']for w in state()['windows']),'original unmanaged window retires')
                    record('unmanaged real X11 application remains visible and editable after verified owner admission')
                    reference=next(w for w in state()['windows']if w['title']=='Luma X11 Probe')
                    activate_window_menu(control,run,reference['id'],ev)
                    w=window(reference['id']);box=read('x11-geometry.json')['combo']
                    ev('mousemove',round(w['x']-w['geometry_offset']['x']+box[0]+box[2]/2),round(w['y']-w['geometry_offset']['y']+box[1]+box[3]/2),'click',1)
                    popup=wait(lambda:next((w for w in state()['windows']if w['role']=='popup'and w['backend']=='x11'and w['mapped']and w.get('x11_owner')),None),'actual owner-verified X11 dropdown popup')
                    result['x11_dropdown_popup']=popup;snapshot('x11-dropdown-admission')
                    assert popup['visible'],'verified managed X11 dropdown must remain presented'
                    ev('key','Down','Return');wait(lambda:read('x11-state.json').get('selection')=='Second','actual X11 dropdown selects original option')
                    record('real managed X11 dropdown remains presented and receives original input')
                    ev('keydown','Super_L','key','Right','keyup','Super_L');wait(lambda:spaces()['active']=='3','return to original empty late-launch desktop')
                menu();choose('Close current Desktop');wait(lambda:spaces()['active']=='1','final close restores remaining desktop');action_reply('close')
                activate_window_menu(control,run,late['id'],ev);ev('type','--clearmodifiers','late-live')
                wait(lambda:delay_state()['windows'][0]['text']=='late-live','original late app accepts input after actual Dock activation')
                change_before_dock('create', '4', 'target desktop for active application root creation')
                activate_window_menu(control,run,late['id'],ev)
                ev('keydown','Super_L','keydown','shift','key','Right','keyup','shift','keyup','Super_L')
                wait(lambda:window(late['id'])['workspace']=='4','existing application root moves away from its launch desktop')
                activate_window_menu(control,run,late['id'],ev)
                wait(lambda:spaces()['active']=='4'and window(late['id'])['active'],'original moved application has real focus')
                if args.owner_binding_race:(run/'owner-gate/arm').touch()
                ev('key','ctrl+n')
                additional=wait(lambda:next((w for w in state()['windows']if (w['pid']==result['delayed_pid']or(args.owner_proof_admission and w['backend']=='x11'and w['title']=='Luma Launcher Probe 1'))and w['id']!=late['id']and w['mapped']),None),'actual active application creates a new independent root')
                if args.owner_binding_race:
                    held=wait(lambda:read('owner-gate/held.json'),'actual original worker bind held after real XRes proof')
                    assert held['values']['window']==str(additional['id'])and held['values']['pid']==result['delayed_pid']
                    result['owner_bind_held']=held;result['new_root_before_switch']=window(additional['id'])
                    assert spaces()['active']=='4'and window(additional['id'])['workspace']=='4'
                    if args.owner_binding_transition=='close':
                        menu();choose('Close current Desktop');action_reply('close')
                        wait(lambda:spaces()['active']=='1'and not any(x['id']=='4'for x in spaces()['entries']),'actual source desktop closes while original bind is held')
                    else:
                        ev('keydown','Super_L','key','Left','keyup','Super_L')
                        wait(lambda:spaces()['active']=='1','actual desktop switch while original bind is held')
                    snapshot('held-bind-after-desktop-switch')
                    (run/'owner-gate/release').touch()
                    result['owner_bind_release']=wait(lambda:read('owner-gate/released.json'),'original worker bind explicitly resumes')
                    assert result['owner_bind_release']['explicit']
                if args.x11_launch:
                    result['new_root_x11_window']=wait(lambda:(w if (w:=window(additional['id'])).get('x11_owner')and w.get('launch_instance_generation')else None),'actual new X11 root has original worker and XRes proof')
                expected_desktop='1'if args.owner_binding_race and args.owner_binding_transition=='close'else'4'
                wait(lambda:window(additional['id'])['workspace']==expected_desktop,'new active-app root retains original scene or its explicit closed-desktop successor')
                if args.owner_binding_race:
                    assert spaces()['active']=='1'
                    if args.owner_binding_transition=='switch':assert not window(additional['id'])['visible']and not window(additional['id'])['active']
                    result['new_root_after_binding']=window(additional['id'])
                    record('actual original X11 bind retains first-map context across '+args.owner_binding_transition)
                activate_window_menu(control,run,additional['id'],ev);ev('type','--clearmodifiers','new-root-live')
                wait(lambda:delay_state()['windows'][1]['text']=='new-root-live','actual independent root input on moved application desktop')
                if not(args.owner_binding_race and args.owner_binding_transition=='close'):
                    change_before_dock('close', '1', 'multi-root application desktop closes')
                assert all(window(id)['workspace']=='1'for id in [late['id'],additional['id']])
                activate_window_menu(control,run,additional['id'],ev)
                record('new root of an active moved application follows that desktop and survives multi-root migration')
                ev('key','ctrl+q');wait(lambda:not any(w['pid']==result['delayed_pid']for w in state()['windows']),'late app exits normally')
                record('late original application remains usable and exits without losing workspace identity')
                modal_commands=run/'modal-commands';modal_commands.mkdir()
                fixture_entry('org.luma.WorkspaceModal.desktop','Workspace Modal Probe','modal_probe.py',
                    {'LUMA_MODAL_LOG':run/'modal.json','LUMA_MODAL_COMMAND_DIR':modal_commands})
                launch('Workspace Modal Probe')
                parent=wait(lambda:next((w for w in state()['windows']if w['title']=='Luma Modal parent'and w['mapped']),None),'real worker-owned modal root')
                result['modal_pid']=parent['pid'];parent_id=parent['id'];sequence=0
                def command(**values):
                    nonlocal sequence
                    sequence+=1
                    (modal_commands/'command.json').write_text(json.dumps(dict(sequence=sequence,**values)))
                    if values['op']!='quit':wait(lambda:read('modal.json').get('sequence')==sequence,'actual Qt fixture processes original command')
                def modal(name):return next((w for w in state()['windows']if w['title']=='Luma Modal '+name and w['mapped']),None)
                command(op='create',name='child',parent='parent',modal=True)
                child=wait(lambda:modal('child'),'actual child modal window')
                command(op='create',name='grandchild',parent='child',modal=True)
                grand=wait(lambda:modal('grandchild'),'actual grandchild modal window')
                wait(lambda:window(grand['id'])['active'],'real deepest modal focus')
                command(op='layout',name='parent',mode='fullscreen')
                wait(lambda:window(parent_id)['fullscreen']and not window(parent_id)['layout_pending'],'original modal root commits actual fullscreen buffer')
                group=[parent_id,child['id'],grand['id']]
                assert all(window(id)['workspace']=='1'for id in group)
                change_before_dock('create', '5', 'separate target desktop for modal tree')
                activate_window_menu(control,run,parent_id,ev,expected_window_id=grand['id'])
                wait(lambda:spaces()['active']=='1'and window(grand['id'])['active'],'actual Dock activation resolves original modal tree')
                ev('keydown','Super_L','keydown','shift','key','Right','keyup','shift','keyup','Super_L')
                wait(lambda:all(window(id)['workspace']=='5'for id in group),'entire original modal group moves together')
                assert spaces()['active']=='1'and all(not window(id)['visible']for id in group)and window(parent_id)['fullscreen']and window(sid)['visible']
                record('moving deepest modal preserves fullscreen root and complete modal tree without covering source desktop')
                command(op='create',name='background-child',parent='parent',modal=False)
                background=wait(lambda:modal('background-child'),'actual late transient of background root')
                wait(lambda:window(background['id'])['workspace']=='5','new background transient inherits its actual root desktop')
                assert not window(background['id'])['visible']and not window(background['id'])['active']
                record('new transient of a background parent inherits that desktop without taking current focus')
                activate_window_menu(control,run,parent_id,ev,expected_window_id=grand['id'])
                wait(lambda:spaces()['active']=='5'and window(grand['id'])['active'],'cross-desktop activation restores deepest modal focus')
                ev('type','--clearmodifiers','modal-live');wait(lambda:read('modal.json')['windows']['grandchild']['text']=='modal-live','original modal editor input')
                change_before_dock('close', '1', 'closing desktop containing live modal tree')
                assert all(window(id)['workspace']=='1'and window(id)['pid']==result['modal_pid']for id in group+[background['id']])
                activate_window_menu(control,run,parent_id,ev,expected_window_id=grand['id'])
                assert read('modal.json')['windows']['grandchild']['text']=='modal-live'
                command(op='quit');wait(lambda:not any(w['pid']==result['modal_pid']for w in state()['windows']),'original modal app quits and retires actual windows')
                record('closing a workspace preserves all modal IDs, blocking relation and editor contents')
                closed=run/'closed-source-client';closed.mkdir()
                fixture_entry('org.luma.WorkspaceClosed.desktop','Workspace Closed Source Probe','launcher_probe.py',
                    {'LUMA_APPLICATION_STATE_DIR':closed},['--no-window'])
                change_before_dock('create', '6', 'actual source desktop for unmapped application')
                launch('Workspace Closed Source Probe')
                wait(lambda:(closed/'probe.json').exists(),'actual no-window process before source desktop closes')
                closed_state=lambda:json.loads((closed/'probe.json').read_text())
                assert not closed_state()['windows'];result['closed_source_pid']=closed_state()['pid']
                menu();choose('Close current Desktop');wait(lambda:spaces()['active']=='1','source desktop closes before first window');action_reply('close')
                if args.bind_during_menu:
                    (run/'owner-gate/menu').mkdir()
                    (run/'owner-gate/menu/arm').write_text(str(result['closed_source_pid']))
                (closed/'command.json').write_text(json.dumps(dict(sequence=1,command='show')))
                migrated=wait(lambda:next((w for w in state()['windows']if w['pid']==result['closed_source_pid']and w['mapped']),None),'accepted process maps after its original desktop closes')
                wait(lambda:window(migrated['id'])['workspace']=='1','unmapped instance follows the closed desktop migration')
                assert not window(migrated['id'])['active']
                if args.bind_during_menu:
                    activate_while_binding(control, run, migrated['id'], ev, result)
                else:
                    activate_window_menu(control,run,migrated['id'],ev)
                ev('type','--clearmodifiers','closed-source-live')
                wait(lambda:closed_state()['windows'][0]['text']=='closed-source-live','migrated original instance accepts user input')
                ev('key','ctrl+q');wait(lambda:not any(w['pid']==result['closed_source_pid']for w in state()['windows']),'closed-source instance exits normally')
                record('closing a desktop also migrates accepted applications whose first window has not yet mapped')
                before=spaces()
                rejected=control.request('workspace',operation='create')
                assert rejected['status']=='rejected'and spaces()==before
                record('ordinary control has no legacy workspace mutation endpoint')
                snapshot('final');capture(session['display'],session['xauthority'],run/'workspaces.png',session['host_window'])
                assert result['running_core_sha256']==session['compositor_build']['sha256']
                result['passed']=True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if session:
            result['failure_shell']=read('shell-state.json')
            try:
                with ControlClient(session['runtime'])as observation:result['failure_state']=observation.state()['state']
            except Exception as e:result['failure_state_error']=str(e)
        if actor:
            try:result['failure_nodes']=actor.snapshot()
            except Exception as e:result['failure_atspi_error']=str(e)
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as e:result['observation_error']=str(e)
    finally:
        for gate in (run/'owner-gate', run/'owner-gate/menu'):
            if gate.is_dir():
                (gate/'release').touch(exist_ok=True)
        if unmanaged_process:
            if unmanaged_process.poll()is None:os.killpg(unmanaged_process.pid,signal.SIGTERM)
            unmanaged_process.wait(timeout=8);result['unmanaged_exit']=unmanaged_process.returncode
        if actor:actor.close();result['atspi_exit']=actor.process.returncode
        if remote and remote.socket:
            with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            out,err=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(out+err);result['supervisor_exit']=process.returncode
        if session:
            ids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])
            if result.get('original_settings'):ids.append(result['original_settings']['pid'])
            ids.extend(result.get('replaced_shell_pids',[]))
            latest=json.loads((run/'session.json').read_text())
            if latest.get('shell_pid'):ids.append(latest['shell_pid'])
            result['final_shell_pid']=latest.get('shell_pid')
            ids.extend(result[key]for key in ['delayed_pid','modal_pid','closed_source_pid','unmanaged_pid','native_parent_pid','native_child_pid','panel_probe_pid']if key in result)
            if backend_pid:
                ids.append(backend_pid)
            port = True
            if session.get('remote'):
                with socket.socket()as probe:port=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            retired, result['display_paths'] = display_retired(display_paths, count=len(displays))
            remaining = sorted({pid for pid in ids if Path('/proc', str(pid)).exists()})
            removed = not Path(session['runtime']).exists()
            result['cleanup_details'] = dict(display_retired=retired, remaining_pids=remaining,
                                             runtime_removed=removed, port_closed=port)
            result['cleanup'] = (process.returncode == 0 and retired and not remaining and removed
                                 and port and (actor is None or result['atspi_exit'] == 0))
            result['checks'].append(dict(name='owned workspace session, display, actor and ports cleanup',passed=result['cleanup']))
        result['sources_unchanged']=all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))]for p in sources)
        result['private_sources_unchanged']=all(digest(ROOT/name)==value for name,value in result.get('private_source_sha256',{}).items())
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']and result['private_sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1

if __name__=='__main__':raise SystemExit(main())
