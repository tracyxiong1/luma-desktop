#!/usr/bin/env python3
"""Use the real Launcher and native settings controls to configure a private output."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from control_frames import FRAME_BYTES
from releasectl import Releases
from validation import path_identity, pin_paths, source_digests, verification_root, wait, x11_display_paths
from validation_dock import activate_window_menu
from validation_launch import launch_fifo_fixture
from validation_remote import RemoteInput
from qt_runtime import prepare

ROOT = Path(__file__).resolve().parents[1]


def display_retired(paths):
    # Other tests can acquire this display number between Xvfb exiting and
    # the supervisor returning. Compare both pinned inodes, never unlink them.
    observed = {str(path): dict(before=before, after=path_identity(path)) for path, before in paths.items()}
    return len(paths) == 2 and all(p['after'] != p['before'] for p in observed.values()), observed


def inputs(product):
    drivers = ['scripts/verify-display-settings.py', 'tests/clients/title_updates.py', 'scripts/releasectl.py',
               'scripts/control_client.py', 'scripts/control_frames.py', 'scripts/validation.py',
               'scripts/validation_dock.py', 'scripts/validation_launch.py', 'scripts/validation_remote.py',
               'scripts/verify-remote-input-integration.py', 'scripts/capture.py']
    runtime = ['scripts/appearance.py', 'ui/tokens.json', 'tests/clients/switcher_budget.py',
               'tests/clients/stdin_fixture.py', 'tests/clients/qt_bootstrap.py', 'scripts/run-session.py',
               'scripts/run-session.sh', 'scripts/application_service.py', 'scripts/output_observer.py',
               'scripts/application_model.py', 'scripts/desktop_catalog.py', 'scripts/qt_runtime.py']
    for pattern in ('settings/*.*', 'ui/Luma/*', 'shell/*.py', 'shell/*.qml', 'crates/luma-compositor/src/**/*.rs'):
        runtime.extend(str(p.relative_to(product)) for p in sorted(product.glob(pattern)) if p.is_file())
    return source_digests(ROOT, product, drivers=drivers, runtime=runtime)


def launcher_snapshot(shell):
    ui = shell.get('switcher_ui', {})
    actions = ui.get('catalog_actions', {})
    return dict(query=shell.get('catalog_query'), service_ready=shell.get('application_service_ready'),
                popup_focus=ui.get('catalog_popup_native_focused'), search_focus=actions.get('search_focused'),
                selected=actions.get('result_desktop_id'), enabled=(actions.get('result') or {}).get('enabled'),
                confirmation_stage=actions.get('confirmation_stage'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--default-output-limit', action='store_true')
    parser.add_argument('--background-updates', action='store_true')
    parser.add_argument('--preview-recovery', action='store_true')
    parser.add_argument('--compact-controls', action='store_true')
    parser.add_argument('--large-snapshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.compact_controls and (args.remote_input or args.installed_bundle or args.preview_recovery):
        parser.error('compact controls require native input on a source build without preview recovery')
    if args.remote_input and args.default_output_limit:
        parser.error('remote sessions reserve their own output size')
    if args.remote_input and args.background_updates:
        parser.error('background update coverage uses the native input path')
    if args.preview_recovery and args.remote_input:
        parser.error('output preview recovery uses the native input path')
    run = verification_root(ROOT)/f'display-settings-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope='actual native display settings and remote read-only behavior', gpu_validation=False,
        input_mode='RFB' if args.remote_input else 'Native XTEST', checks=[])
    display_pins = ExitStack()
    display_paths = {}
    server_pid = None
    process = session = remote = app_pid = noise = fleet = None
    product = ROOT
    temporary = tempfile.TemporaryDirectory(prefix='luma-display-preview.') if args.preview_recovery else None
    try:
        flags = ['--with-remote'] if args.remote_input else ([] if args.default_output_limit else ['--max-output-size','3200x2400'])
        if temporary:
            profile = Path(temporary.name)/'profile'
            flags += ['--session-profile',str(profile)]
        launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(bundle_name)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            result['settings_sha256'] = digest(product/'settings/main.py')
            launch = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store',
                      str(releases.store), 'launch', '--bundle', bundle_name, '--']
        result['source_sha256'] = inputs(product)
        process = subprocess.Popen([*launch, '--with-demo', *flags, '--output-dir', str(run)],
            cwd=product, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'private session starts',40)
        session = json.loads((run/'session.json').read_text())
        display_paths = display_pins.enter_context(pin_paths(x11_display_paths(session['display'])))
        backend = json.loads((run/'backend-display.json').read_text())
        server_pid = backend['server_pid']
        assert {str(path): before for path, before in display_paths.items()} == backend['files']
        result['compositor_build'] = session['compositor_build']
        result['running_core_sha256'] = digest(Path('/proc',str(session['compositor_pid']),'exe'))
        result['qt_build'] = session['qt_build']
        assert result['running_core_sha256'] == result['compositor_build']['sha256']
        if args.installed_bundle:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == (
                product/'target'/bundle['profile']/'luma-compositor')
        def ev(*values):
            with (run/'input.jsonl').open('a') as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),args=values))+'\n')
            if remote:remote.input(*values)
            else:subprocess.run(['xdotool',*map(str,values)],check=True,capture_output=True,
                env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']))
        def shell():
            path=run/'shell-state.json'
            return json.loads(path.read_text())if path.exists()else{}
        def settings():
            path=run/'display-settings.json'
            return json.loads(path.read_text())if path.exists()else{}
        def record(name,**values):
            result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote=RemoteInput(session,run,control)
                result['remote_handshake'],result['remote_active']=remote.handshake,remote.active
            else:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            def state():return control.state()['state']
            wait(lambda:shell().get('application_service_ready')and shell().get('switcher_ui',{}).get('buttons',{}).get('launcher'),'actual Launcher ready')
            if args.large_snapshot:
                count = 28
                fleet = launch_fifo_fixture(control, session, run, ev,
                    desktop_id='org.luma.SwitcherBudget.desktop', name='Long Title Probe',
                    argv=[product/'.local/venv/bin/python', product/'tests/clients/switcher_budget.py'],
                    app_ids=['org.luma.SwitcherBudget'], environment={
                        'LUMA_SWITCHER_BUDGET_LOG': run/'long-title-windows.json',
                        'LUMA_SWITCHER_BUDGET_WINDOWS': count,
                    })
                def long_title_windows(snapshot):
                    return {window['id']: window['title'] for window in snapshot['state']['windows']
                            if window['pid'] == fleet.pid and window['role'] == 'application'
                            and window['mapped'] and window['buffer']}

                before = wait(lambda: snapshot if len(long_title_windows(snapshot := control.state())) == count else None,
                              'all long-title windows map with buffers')
                long_titles = long_title_windows(before)
                assert len(long_titles) == count and set(long_titles.values()) == {'😀' * 512}
                size = len(json.dumps(before, ensure_ascii=False, separators=(',', ':')).encode()) + 1
                assert size > FRAME_BYTES, size
                record('the real desktop model exceeds one control frame before Settings opens', windows=count, bytes=size)
            # The compositor recentres the Dock while startup clients map.
            # Do not combine its first buffer with a later launcher layout.
            previous_launcher = None
            def settled_launcher():
                nonlocal previous_launcher
                root = next((w for w in state()['windows'] if w.get('shell_panel') == 'dock'
                             and w['mapped'] and w['visible'] and w['buffer']), None)
                ui = shell().get('switcher_ui', {})
                launcher = ui.get('buttons', {}).get('launcher')
                if (not root or not launcher or not launcher['visible'] or not launcher['enabled']
                        or (root['width'], root['height']) != (ui.get('dock_width'), ui.get('dock_height'))
                        or root['id'] not in control.request('metrics')['presented_windows']):
                    previous_launcher = None
                    return None
                position = root['id'], root['x'], root['y'], launcher
                stable = position == previous_launcher
                previous_launcher = position
                return (root, launcher) if stable else None

            root, launcher = wait(settled_launcher, 'presented Launcher with stable Dock geometry')
            ev('mousemove',round(root['x']+launcher['x']+launcher['width']/2),round(root['y']+launcher['y']+launcher['height']/2),'click',1)
            wait(lambda:shell().get('catalog_popup_visible'),'real Launcher opens')
            ev('key','ctrl+a');ev('type','--clearmodifiers','System Settings')
            def settings_match():
                snapshot = shell()
                matches = snapshot.get('filtered_catalog', [])
                return snapshot if len(matches) == 1 and matches[0]['desktop_id'] == 'org.luma.Settings.desktop' else None

            # Send Return as soon as the model matches. Waiting for a rendered
            # delegate here would conceal lost confirmations during fast search.
            target = wait(settings_match, 'settings is a real application catalog entry')
            result['launcher_before_return'] = launcher_snapshot(target)
            ev('key','Return')
            def app():return next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None)
            original=wait(app,'real settings window')
            app_pid=original['pid'];result['original_window']=original
            if args.installed_bundle:
                command = Path('/proc', str(app_pid), 'cmdline').read_bytes().split(b'\0')
                assert os.fsencode(product/'settings/main.py') in command, command
                result['running_settings'] = str(product/'settings/main.py')
            def claimed():
                current=state();window=next(w for w in current['windows']if w['id']==original['id'])
                return next((a for a in current['applications']if a['id']==window['application']and a['desktop_id']=='org.luma.Settings.desktop'and a['identity_source']=='session_launch'),None)
            result['application']=wait(claimed,'real worker claims settings')
            wait(lambda:settings().get('model',{}).get('ready')and settings().get('ui',{}).get('apply'),'actual settings state and controls')
            record('actual Launcher launches worker-owned native settings with the real output')
            if args.background_updates:
                environment, result['background_qt'] = prepare(dict(os.environ,
                    XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                    DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], QT_QPA_PLATFORM='wayland',
                    QT_WAYLAND_DISABLE_WINDOWDECORATION='1', QT_IM_MODULE='none',
                    LUMA_TITLE_UPDATES_LOG=str(run/'title-updates.json')), 'luma')
                environment.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
                with (run/'title-updates.log').open('wb') as log:
                    noise=subprocess.Popen([str(ROOT/'.local/venv/bin/python'),str(ROOT/'tests/clients/title_updates.py')],
                        env=environment,stdout=log,stderr=log,start_new_session=True)
                wait(lambda:any(w['pid']==noise.pid and w['mapped']and w['title'].startswith('Background update ')for w in state()['windows']),
                     'ordinary background Qt client mapped with real changing title')
                activate_window_menu(control,run,original['id'],ev)
                result['background_pid']=noise.pid
            def click(name, *, require_enabled=False, step=0):
                def settled():
                    diagnostic = settings()
                    ui = diagnostic['ui']
                    if not ui['scrolling'] and (not require_enabled or ui[name]['enabled']):
                        return diagnostic

                for _ in range(16):
                    diagnostic = wait(settled, f'{name} available to click after Settings scrolling stops')
                    box=diagnostic['ui'][name];viewport=diagnostic['ui']['viewport'];w=app()
                    if name in ('close','keep_display','revert_display') or (box['y']>=viewport['y']and box['y']+box['height']<=diagnostic['ui']['window_height']):break
                    direction=5 if box['y']+box['height']>diagnostic['ui']['window_height']else 4
                    scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((w['x']+viewport['x']+viewport['width']/2)*scale),round((w['y']+viewport['y']+viewport['height']/2)*scale),'click','--repeat',3,direction)
                    time.sleep(.08)
                else:raise AssertionError('settings control never scrolled into view: '+name)
                scale=state()['outputs'][0]['scale']
                result.setdefault('clicks',[]).append(dict(control=name,box=box,
                    window=w,scrolling=diagnostic['ui']['scrolling'],content_y=diagnostic['ui']['content_y']))
                offset = box['width'] - 13 if step else box['width']/2
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+offset)*scale),
                    round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2-step*5)*scale),'click',1)
            def number(name,value):
                click(name);ev('key','ctrl+a')
                ev('type', *(['--delay',160] if args.background_updates else []), '--clearmodifiers',str(value))
                ev('key','Tab')
                wait(lambda:settings()['model']['draft'][name]==value,'user edits '+name)
            if args.remote_input:
                assert settings()['model']['remote']and not settings()['model']['can_edit']and not settings()['ui']['apply']['enabled']
                before=state()['outputs'][0]['configuration_id']
                click('apply');assert state()['outputs'][0]['configuration_id']==before
                record('remote settings show actual output and keep browser-owned configuration controls disabled')
                remote.configure_output(1120,720,1.25)
                wait(lambda:settings()['model']['output']['width']==1120 and settings()['model']['output']['scale']==1.25,'remote actual display change reaches settings')
                record('browser-authorized output changes update the open read-only settings window')
                assert not settings()['events']
            else:
                before=state()['outputs'][0]['configuration_id']
                for axis in ('width', 'height'):
                    initial = settings()['model']['draft'][axis]
                    for step, target in ((-1, initial - 4), (1, initial)):
                        click(axis, step=step)
                        wait(lambda: settings()['model']['draft'][axis] == target, axis + ' stepper')
                        assert state()['outputs'][0]['configuration_id'] == before
                record('both dimension steppers edit only the draft in four-pixel steps')
                number('width',1120);click('reset')
                wait(lambda:not settings()['model']['dirty']and settings()['model']['draft']['width']==1280,'reset discards unapplied edits')
                assert state()['outputs'][0]['configuration_id']==before
                record('editing and Reset leave the actual display unchanged')
                number('width',1119)
                assert settings()['model']['error'] and not settings()['model']['can_apply']
                click('apply');assert state()['outputs'][0]['configuration_id']==before
                assert not settings()['events']
                click('reset');wait(lambda:not settings()['model']['dirty'],'reset invalid draft')
                record('unsupported pixel steps explain the error and send no display mutation')
                if temporary:
                    def settings_rect():
                        window = app()
                        if window and not window['layout_pending']:
                            return tuple(window[key] for key in ('x', 'y', 'width', 'height'))

                    previous = wait(settings_rect, 'initial Settings floating rectangle')
                    number('width', 640);number('height', 480);click('apply')
                    wait(lambda:settings()['ui']['confirmation_visible'], 'small preview opens confirmation')
                    fitted = wait(settings_rect, 'Settings floating rectangle on the small output')
                    output = state()['outputs'][0]
                    assert (output['width'], output['height']) == (640, 480), output
                    area = output['work_area']
                    assert previous[2] > area['width'] and previous[3] > area['height'], previous
                    for index, (origin, size) in enumerate((('x', 'width'), ('y', 'height'))):
                        assert fitted[index] >= area[origin], (fitted, area)
                        assert fitted[index] + fitted[index+2] <= area[origin] + area[size], (fitted, area)
                    ev('key', 'Escape')
                    wait(lambda: state()['outputs'][0]['width'] == 1280 and not settings()['ui']['confirmation_visible'],
                         'Escape restores the large output')
                    try:
                        wait(lambda: settings_rect() == previous, 'Settings restores its original floating rectangle')
                    finally:
                        result['preview_window_rects'] = dict(before=previous, fitted=fitted, restored=settings_rect())
                    record('reverting the small display preview restores the original Settings window rectangle')
                previous_events = len(settings()['events'])
                cases = ([(800,520,1.5),(1024,720,1.0),(640,480,1.25),(1280,800,1.0)]
                    if args.default_output_limit else [(1120,720,1.25),(1280,800,2.0),(960,640,1.5),(1280,800,1.0)])
                for width,height,scale in cases:
                    # Choose scale with a real ComboBox, then edit logical dimensions.
                    # The reverted output can be visible before Settings enables editing.
                    click('scale', require_enabled=True);ev('key','Home')
                    for _ in range([1.0,1.25,1.5,2.0].index(scale)):ev('key','Down')
                    ev('key','Return')
                    wait(lambda:settings()['model']['draft']['scale']==scale,'user selects actual scale')
                    number('width',width);number('height',height)
                    serial=state()['outputs'][0]['configuration_id'];click('apply')
                    wait(lambda:settings()['ui']['confirmation_visible'],'the actual confirmation dialog opens')
                    if temporary:
                        trial=state()['display_preview']['configuration_id']
                        assert control.request('confirm_output_preview',configuration_id=trial)['reason']=='stale_output_preview'
                    click('keep_display')
                    wait(lambda:settings()['model']['message']=='Display settings applied.'and not settings()['model']['busy'],'display and actual layouts finish')
                    current=state();output=current['outputs'][0]
                    assert output['configuration_id']>serial and output['width']==width and output['height']==height and output['scale']==scale
                    assert app()['id']==original['id']and app()['pid']==app_pid
                    assert not any(w['layout_pending']for w in current['windows']if w['mapped'])
                    wait(lambda:app()['width']<=width and app()['height']<=output['work_area']['height'],
                         'settings fits the actual current work area')
                    wait(lambda:app()['buffer']['width']==round(app()['width']*scale),'settings has actual native scaled buffers')
                    if not args.installed_bundle and app()['width'] >= 580:
                        def preview_ready():
                            ui = settings()['ui']
                            frame = ui['display_image']
                            return frame if (ui['display_image_ready'] and frame['height'] > 0
                                             and abs(frame['width'] - frame['height'] * width / height) <= 1) else None
                        frame = wait(preview_ready, 'wallpaper thumbnail follows confirmed display proportions')
                        assert not frame['active_focus_on_tab']
                        record('wallpaper thumbnail reflects the active display', frame=frame, scale=scale)
                    record('real settings apply resizes output, commits layouts and retains the original window',output=output)
                events=settings()['events'][previous_events:]
                assert len([e for e in events if e['event']=='queued'])==4
                assert len([e for e in events if e['event']=='reply'and e['reply']['status']=='accepted'])==4
                record('each real Apply presents a single output request and Keep confirms it')
            if args.large_snapshot:
                latest = control.state()
                assert long_title_windows(latest) == long_titles
                wait(lambda: settings()['model']['output']['configuration_id'] == latest['state']['outputs'][0]['configuration_id'],
                     'settings reflects the latest real output configuration')
                assert app()['id'] == original['id'] and app()['pid'] == app_pid
                record('large live snapshots retain every original long-title window and update the same Settings process')
            if temporary:
                saved=profile/'config/display-single.json'
                wait(lambda:saved.exists() and json.loads(saved.read_bytes())['mode']['width']==1280
                     and json.loads(saved.read_bytes())['mode']['height']==800,'confirmed output is saved')
                previous=saved.read_bytes()

                def preview(width=1120, height=720, scale=1.0):
                    if settings()['model']['draft']['scale'] != scale:
                        click('scale', require_enabled=True)
                        ev('key', 'Home', *['Down'] * [1.0, 1.25, 1.5, 2.0].index(scale), 'Return')
                        wait(lambda: settings()['model']['draft']['scale'] == scale, 'select the trial scale')
                    number('width', width)
                    number('height', height)
                    click('apply')
                    wait(lambda:settings()['ui']['confirmation_visible'] and settings()['ui']['revert_display']['focused'],
                         'real preview with keyboard focus on Revert')
                    actual=state()
                    changed=actual['outputs'][0]
                    assert (changed['width'], changed['height'], changed['scale']) == (width, height, scale)
                    assert actual['display_preview']['configuration_id']==changed['configuration_id']
                    assert 0 < actual['display_preview']['seconds'] <= 15
                    assert saved.read_bytes()==previous
                    return changed['configuration_id']

                def restored(trial):
                    actual=state()
                    output=actual['outputs'][0]
                    return (actual['display_preview'] is None and output['configuration_id']>trial
                            and output['configuration_id']==output['presented_configuration_id']
                            and [output['width'],output['height'],output['scale']]==[1280,800,1.0])

                trial=preview()
                capture(session['display'],session['xauthority'],run/'confirmation.png',session['host_window'])
                ev('key','Escape')
                wait(lambda:restored(trial) and not settings()['ui']['confirmation_visible'],'Escape restores the previous mode')
                assert saved.read_bytes()==previous
                record('Escape reverts a visible preview and leaves the confirmed profile intact')

                def set_scale(scale):
                    result = subprocess.run([sys.executable, '-B', str(product/'scripts/lumactl.py'),
                                             str(run), 'set-scale', str(scale)],
                                            check=True, capture_output=True, timeout=5)
                    reply = json.loads(result.stdout)
                    assert reply['status'] == 'accepted', reply

                def visible_scale(scale):
                    actual = state()
                    output = actual['outputs'][0]
                    if (output['scale'] == scale and output['configuration_id'] == output['presented_configuration_id']
                            and actual['display_preview'] is None and not settings()['ui']['confirmation_visible']):
                        return output

                trial = preview(896, 576, 1.25)
                set_scale(1.5)
                superseded = wait(lambda: visible_scale(1.5), 'a scale-only command supersedes the visible trial')
                result['scale_during_preview'] = superseded
                assert (superseded['physical_width'], superseded['physical_height']) == (1280, 800), superseded
                assert saved.read_bytes() == previous
                assert control.request('confirm_output_preview', configuration_id=trial)['reason'] == 'stale_output_preview'
                set_scale(1.0)
                wait(lambda: visible_scale(1.0), 'ordinary scale changes still work after retiring the trial')
                record('a scale-only command cancels the trial size and uses the confirmed physical dimensions',
                       output=superseded)

                trial = preview(896, 576, 1.25)
                ev('windowsize', '--sync', session['host_window'], 1040, 680)
                resized = wait(lambda: output if
                               (output := state()['outputs'][0])['physical_width'] == 1040
                               and output['physical_height'] == 680
                               and not settings()['ui']['confirmation_visible'] else None,
                               'the host resize replaces the trial and closes confirmation')
                result['host_resize_during_preview'] = resized
                assert (resized['width'], resized['height'], resized['scale']) == (1040, 680, 1.0), resized
                wait(lambda: (view := settings()['model'])['draft']['width'] == 1040
                     and view['draft']['height'] == 680 and view['draft']['scale'] == 1.0,
                     'Settings shows the new host dimensions and restored scale')
                assert state()['display_preview'] is None and saved.read_bytes() == previous
                assert control.request('confirm_output_preview', configuration_id=trial)['reason'] == 'stale_output_preview'
                ev('windowsize', '--sync', session['host_window'], 1280, 800)
                wait(lambda: state()['outputs'][0]['width'] == 1280, 'the host returns to the confirmed canvas')
                record('an external host resize retains its new dimensions and restores the pre-trial scale',
                       output=resized)

                trial=preview()
                wait(lambda:restored(trial) and not settings()['ui']['confirmation_visible'],'the compositor expires the real preview',20)
                assert saved.read_bytes()==previous
                record('an untouched preview times out and restores the previous output without saving')
                trial=preview()
                assert app()['pid']==app_pid
                os.kill(app_pid,signal.SIGKILL)
                wait(lambda:restored(trial) and app() is None,'settings process exits and the compositor reverts',10)
                assert saved.read_bytes()==previous
                record('losing the original Settings process restores the confirmed output and profile')
            if args.compact_controls:
                ev('windowsize', '--sync', session['host_window'], 320, 480)
                wait(lambda: settings()['model']['output']['width'] == 320 and app()['width'] <= 320
                     and (view := settings()['ui'])['compact_width'] and not view['scrolling']
                     and view['viewport']['width'] == 320,
                     'single display fits a narrow host')
                ui = settings()['ui']
                group = ui['display_controls']
                controls = [ui[key] for key in ('width', 'height', 'scale')]
                assert group['x'] >= 0 and group['x'] + group['width'] <= 320, group
                assert len({item['x'] + item['width'] for item in controls}) == 1
                for item in controls:
                    assert group['x'] < item['x'] and item['x'] + item['width'] < group['x'] + group['width']
                    assert group['y'] < item['y'] and item['y'] + item['height'] < group['y'] + group['height']
                assert not ui['display_image_ready']
                assert (ui['displayed_width'], ui['displayed_height']) == (320, 480)
                click('scale', require_enabled=True)
                ev('key', 'Home', 'Down')
                wait(lambda: (ui := settings()['ui'])['scale_highlighted'] == 1 and ui['scale_option'],
                     'highlight second scale without applying')
                time.sleep(.2)
                capture(session['display'],session['xauthority'],run/'scale-menu.png',session['host_window'])
                ev('key', 'Escape')
                wait(lambda: not settings()['ui']['scale_option'] and not settings()['model']['dirty'],
                     'Escape preserves the original scale')
                click('scale', require_enabled=True)
                ev('key', 'Home', 'Down')
                wait(lambda: (ui := settings()['ui'])['scale_highlighted'] == 1 and ui['scale_option'],
                     'second scale available for pointer selection')
                click('scale_option')
                wait(lambda: (snapshot := settings())['model']['draft']['scale'] == 1.25
                     and snapshot['ui']['displayed_width'] == snapshot['model']['draft']['width'] == 640
                     and not snapshot['ui']['scale_option'], 'pointer selection updates the narrow draft')
                click('reset')
                wait(lambda: not settings()['model']['dirty'] and settings()['ui']['displayed_width'] == 320,
                     'narrow reset restores the current host width')
                wait(lambda: not settings()['ui']['scrolling'], 'narrow controls settle')
                time.sleep(.2)  # Allow the reset frame to reach the host.
                capture(session['display'],session['xauthority'],run/'compact.png',session['host_window'])
                record('single display controls fit and remain editable at 320 pixels', group=group, controls=controls)
                ev('windowsize', '--sync', session['host_window'], 1280, 800)
                wait(lambda: settings()['model']['output']['width'] == 1280, 'restore host dimensions')
            capture(session['display'],session['xauthority'],run/'settings.png',session['host_window'])
            result['final_settings']=settings()
            if noise:
                result['background_updates']=json.loads((run/'title-updates.json').read_text())
                assert result['background_updates']['count']>30
                record('slow real typing survives unrelated mapped-client title updates')
                noise.terminate();noise.wait(timeout=5)
            # Standard client close, then actual application worker observes exit.
            if not temporary:
                click('close')
                wait(lambda:not any(w['pid']==app_pid for w in state()['windows']),'real settings close removes its window')
                wait(lambda:any(item['desktop_id']=='org.luma.Settings.desktop'and item.get('pid')==app_pid and item.get('exit_code')==0 for item in json.loads((run/'application-service-state.json').read_text())['launches']),'worker observes original settings exit0')
                record('standard settings Close exits its original worker-owned process normally')
            if fleet:
                fleet.terminate()
                fleet.wait()
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            activate_window_menu(control,run,note['id'],ev)
            scale=state()['outputs'][0]['scale']
            ev('mousemove',round((note['x']+100)*scale),round((note['y']+180)*scale),'click',1,'type','--clearmodifiers','settings-survived')
            input_log = run/'input.txt'
            wait(lambda: input_log.is_file() and input_log.read_text() == 'settings-survived',
                 'original Notes still accepts input')
            record('original editor still accepts real input after display changes and settings exit')
            if remote:result['remote_terminal']=remote.close(control)
            if args.installed_bundle:
                assert releases.validate(bundle_name)[1] == bundle
                result['installed_bundle']['sealed_after_run'] = True
            result['passed']=True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if app_pid:
            try:result['failure_model'] = settings().get('model', {})
            except (OSError, ValueError) as observation_error:result['failure_model_error']=repr(observation_error)
        elif 'launcher_before_return' in result:
            try:result['launcher_failure'] = launcher_snapshot(shell())
            except (OSError, ValueError) as observation_error:result['launcher_error']=repr(observation_error)
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as observation_error:result['observation_error']=repr(observation_error)
    finally:
        if noise and noise.poll()is None:
            noise.terminate();noise.wait(timeout=5)
        if remote and remote.socket:
            with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
        if fleet:
            fleet.close()
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr);result['supervisor_exit']=process.returncode
        if session:
            pids=[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])+([app_pid]if app_pid else[])+([noise.pid]if noise else[])+([fleet.pid]if fleet else[])
            if server_pid is not None:
                pids.append(server_pid)
            port=True
            if session.get('remote'):
                with socket.socket()as probe:port=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            retired, paths = display_retired(display_paths)
            remaining = sorted(pid for pid in set(pids) if Path('/proc', str(pid)).exists())
            runtime_removed = not Path(session['runtime']).exists()
            result['cleanup_details'] = dict(display_retired=retired, display_paths=paths, remaining_pids=remaining,
                                             runtime_removed=runtime_removed, remote_port_closed=port)
            result['cleanup'] = process.returncode == 0 and runtime_removed and not remaining and port and retired
            result['checks'].append(dict(name='owned session processes, runtime, display and remote port cleanup',passed=result['cleanup']))
        display_pins.close()
        if temporary:
            temporary.cleanup()
        result['sources_unchanged'] = 'source_sha256' in result and inputs(product) == result['source_sha256']
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
