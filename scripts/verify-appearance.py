#!/usr/bin/env python3
"""Exercise live Luma light/dark tokens through actual Settings, native pixels and input."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta
import fcntl
import hashlib
import importlib.util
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

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, pin_paths, verifier_session_env, wait, x11_display_paths
from validation_dock import activate_window_menu
from validation_motion import verify_switcher_motion, verify_window_button_motion
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def launcher_grid_errors(frame, texture, x, y, scale):
    """Compare the nine regular Launcher cells, including their glyphs, to DockArtwork's 2x tile."""
    from PIL import Image, ImageChops, ImageStat
    with Image.open(texture) as icon:
        assert icon.size == (120, 120), icon.size
        # 48 logical pixels plus the symmetric shadow margins. QML centers
        # the icon on the logical grid before presentation at output scale.
        side = round(60 * scale)
        expected = icon.convert('RGB').resize((side, side), Image.Resampling.BOX)
    cx, cy = (int(int(v + .5) * scale + .5) for v in (x, y))
    radius = round(15 * scale)
    center = side // 2
    actual = frame.crop((cx-radius, cy-radius, cx+radius, cy+radius)).convert('RGB')
    tile = expected.crop((center-radius, center-radius, center+radius, center+radius))
    delta = ImageChops.difference(actual, tile)
    bounds = [round(i * 2 * radius / 3) for i in range(4)]
    return [max(ImageStat.Stat(delta.crop((left, top, right, bottom))).mean)
            for top, bottom in zip(bounds, bounds[1:])
            for left, right in zip(bounds, bounds[1:])]


def measured_sources(workspace, product, portal_settings):
    """Test drivers run from the workspace, desktop components from the selected installation."""
    drivers = ['verify-appearance.py', 'verify-shell-accessibility.py', 'validation_motion.py',
               'control_client.py', 'validation.py', 'validation_dock.py', 'validation_remote.py',
               'verify-remote-input-integration.py', 'capture.py']
    if workspace != product:
        drivers.extend(['verify-release-bundle.py', 'releasectl.py'])
    runtime = [product/'dependencies/fonts/source.json', product/'ui/tokens.json',
               product/'ui/icons/dock-launcher.png',
               *sorted((product/'settings').glob('*.*')), *sorted((product/'ui/Luma').glob('*')),
               *sorted((product/'shell').glob('*.py')), *sorted((product/'shell').glob('*.qml')),
               *sorted((product/'crates/luma-compositor/src').rglob('*.rs'))]
    runtime.extend(product/'scripts'/name for name in (
        'appearance.py', 'appearance_preferences.py', 'typography.py', 'font_profile.py',
        'run-session.py', 'run-session.sh', 'application_service.py', 'application_model.py',
        'desktop_catalog.py', 'qt_runtime.py'))
    if portal_settings:
        drivers.append('portal_settings_validation.py')
        runtime.extend([*(product/'portal').glob('*.portal'), *(product/'dependencies/portal').glob('*.json')])
        runtime.extend(product/'scripts'/name for name in (
            'portal_settings.py', 'portal_backend.py', 'portal_frontend.py', 'portal_runtime.py'))
    paths = {str(path.relative_to(product)): path for path in runtime}
    paths.update({f'scripts/{name}': workspace/'scripts'/name for name in drivers})
    paths.update({f'tests/clients/{name}': workspace/'tests/clients'/name
                  for name in ('atspi_probe.py', 'title_updates.py', 'qt_bootstrap.py')})
    return paths


def contrast_minima(palette):
    def relative_luminance(role):
        channels = [value / 255 for value in bytes.fromhex(palette[role][1:])]
        linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in channels]
        return sum(component * weight for component, weight in zip(linear, (.2126, .7152, .0722)))

    def ratio(foreground, background):
        low, high = sorted((relative_luminance(foreground), relative_luminance(background)))
        return (high + .05) / (low + .05)

    surfaces = ('window', 'surface', 'panel', 'dock', 'header', 'sidebar', 'selection')
    text = [(role, surface) for role in ('text', 'muted', 'accent', 'error', 'errorStrong') for surface in surfaces]
    text += [('onAccent', 'accent'), ('onAccent', 'accentPressed')]
    controls = [(role, surface) for role in ('border', 'focus') for surface in surfaces]
    controls += [('chromeSymbol', button) for button in ('chromeClose', 'chromeMinimize', 'chromeFullscreen', 'chromeInactive')]
    controls.append(('focusContrast', 'focus'))
    return dict(text=min(ratio(*pair) for pair in text), controls=min(ratio(*pair) for pair in controls))


def palette_minima(tokens):
    minima = {}
    for name, variant in tokens['accents'].items():
        minima[name] = {}
        for key, text_minimum in [('colors', 4.5), ('highContrastColors', 7)]:
            for scheme in ('light', 'dark'):
                overrides = {}
                if name != 'default':
                    overrides = variant[key][scheme]
                    assert set(overrides) == {'accent', 'accentPressed', 'selection'}
                ratios = contrast_minima(tokens[key][scheme] | overrides)
                assert ratios['text'] >= text_minimum, (name, key, scheme, ratios)
                if key == 'highContrastColors':
                    assert ratios['controls'] >= 3, (name, scheme, ratios)
                minima[name][f'{key}.{scheme}'] = ratios
    return minima


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--with-ime', action='store_true')
    parser.add_argument('--interaction',choices=['pointer','keyboard','atspi'],default='pointer')
    parser.add_argument('--small-output',action='store_true')
    parser.add_argument('--motion', action='store_true')
    parser.add_argument('--contrast', action='store_true', help='exercise persisted high contrast and rendered palettes')
    parser.add_argument('--auto', action='store_true', help='exercise the schedule editor and wait for both real local-time transitions')
    parser.add_argument('--accent', action='store_true', help='exercise accent colors and retained preferences')
    parser.add_argument('--portal-settings', action='store_true', help='read and subscribe through the standard Settings portal')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--check-preview-pixels', action='store_true',
                        help='also require miniature desktop previews in an installed release')
    args = parser.parse_args()
    if args.portal_settings:
        args.auto = args.accent = True
    run = ROOT/'.local/verification'/f'appearance-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    product, bundle = ROOT, None
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(bundle_name)
    sources = measured_sources(ROOT, product, args.portal_settings)
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope='real appearance controls, live native UI colors, retained input and restart persistence', gpu_validation=False,
        with_ime=args.with_ime, interaction=args.interaction, small_output=args.small_output, motion=args.motion, contrast=args.contrast, automatic=args.auto, accent=args.accent,
        input_mode='RFB' if args.remote_input else 'Native XTEST', portal_settings=args.portal_settings, checks=[],
        source_sha256={name: digest(path) for name, path in sources.items()})
    process = session = remote = app_pid = actor = portal = None
    display_pins = ExitStack()
    display_paths = {}
    display_server_pid = None
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = tuple(map(path_identity, references))
    preference = run / 'config/luma/appearance.json'
    try:
        launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        if args.installed_bundle:
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
            launch = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store',
                      str(releases.store), 'launch', '--bundle', bundle_name, '--']
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size','3200x2400']
        if args.with_ime:flags.append('--with-ime')
        if args.portal_settings:flags.append('--with-portal')
        environment=dict(os.environ,QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1',GSETTINGS_BACKEND='memory')
        for key in ('DBUS_SESSION_BUS_ADDRESS','AT_SPI_BUS_ADDRESS','DBUS_STARTER_ADDRESS','DBUS_STARTER_BUS_TYPE','SESSION_MANAGER','NO_AT_BRIDGE'):environment.pop(key,None)
        process = subprocess.Popen([*launch, '--with-demo', *flags, '--output-dir', str(run)],
            cwd=product, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=verifier_session_env(environment))
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready,'private session starts',40)
        session = json.loads((run/'session.json').read_text())
        display_paths = display_pins.enter_context(pin_paths(x11_display_paths(session['display'])))
        backend = json.loads((run/'backend-display.json').read_text())
        assert {str(path): identity for path, identity in display_paths.items()} == backend['files']
        display_server_pid = backend['server_pid']
        result['compositor_build'] = session['compositor_build']
        result['running_core_sha256'] = digest(Path('/proc',str(session['compositor_pid']),'exe'))
        result['qt_build'] = session['qt_build']
        assert result['running_core_sha256'] == result['compositor_build']['sha256']
        if bundle:
            proof['verify_compositor'](session, product, bundle)
        if args.motion or args.contrast:
            # Use the isolated session's own config and the previous build's schema.
            preference.parent.mkdir(parents=True, exist_ok=True)
            legacy = preference.with_suffix('.legacy')
            legacy.write_text('{"version": 1, "scheme": "dark"}\n')
            legacy.replace(preference)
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
        if args.portal_settings:
            from portal_settings_validation import SettingsClient
            portal = SettingsClient(session['dbus_address'])
            version, values = portal.version_and_filters()
            record('standard Settings frontend serves typed Read, ReadAll namespace filters and NotFound',
                   version=version, values=values)
        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote=RemoteInput(session,run,control)
                result['remote_handshake'],result['remote_active']=remote.handshake,remote.active
            else:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            def state():return control.state()['state']
            wait(lambda:shell().get('application_service_ready')and shell().get('switcher_ui',{}).get('buttons',{}).get('launcher'),'actual Launcher ready')
            # Notes can resize the Dock between the initial shell snapshot
            # and the first committed layout. Click only matching geometry.
            def dock_ready():
                ui = shell().get('switcher_ui', {})
                if not any(b.get('desktop_id') == 'org.luma.Notes.desktop' for b in ui.get('dock_buttons', [])):
                    return None
                size = ui.get('dock_width'), ui.get('dock_height')
                return next((w for w in state()['windows'] if w['pid'] == session['shell_pid']
                             and w['shell_panel'] == 'dock' and w['mapped'] and w['visible'] and w['buffer']
                             and (w['width'], w['height']) == size
                             and (w['buffer']['width'], w['buffer']['height']) == size), None)
            if bundle:
                proof['verify_qt'](session['shell_pid'], product, 'shell/main.py')
            root=wait(dock_ready, 'original authenticated Dock commits the Notes layout')
            if args.interaction=='pointer':
                def launcher_center():
                    dock = dock_ready()
                    button = shell()['switcher_ui']['buttons']['launcher']
                    if dock and button['visible'] and button['enabled']:
                        return (round(dock['x'] + button['x'] + button['width']/2),
                                round(dock['y'] + button['y'] + button['height']/2))

                def stable_launcher():
                    point = launcher_center()
                    time.sleep(.1)
                    return point if point == launcher_center() else None

                result['launcher_point'] = wait(stable_launcher, 'settled Dock launcher position')
                ev('mousemove', *result['launcher_point'], 'click', 1)
            else:
                ev('keydown','Super_L','key','F6','keyup','Super_L')
                wait(lambda:shell()['switcher_ui']['root_focused']and shell()['switcher_ui']['dock_focus']=='launcher','actual keyboard Dock entry')
                ev('key','space')
            wait(lambda:(s:=shell()).get('catalog_popup_visible')
                 and s.get('switcher_ui',{}).get('catalog_popup_native_focused'),'actual Launcher receives native focus')
            ev('key','ctrl+a');ev('type','--clearmodifiers','System Settings')
            wait(lambda:len(shell().get('filtered_catalog',[]))==1 and shell()['filtered_catalog'][0]['desktop_id']=='org.luma.Settings.desktop','settings is a real application catalog entry')
            ev('key','Return')
            def app():return next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None)
            original=wait(app,'real settings window')
            app_pid=original['pid'];result['original_window']=original
            if bundle:
                proof['verify_qt'](app_pid, product, 'settings/main.py')
            def claimed():
                current=state();window=next(w for w in current['windows']if w['id']==original['id'])
                return next((a for a in current['applications']if a['id']==window['application']and a['desktop_id']=='org.luma.Settings.desktop'and a['identity_source']=='session_launch'),None)
            result['application']=wait(claimed,'real worker claims settings')
            wait(lambda:settings().get('model',{}).get('ready')and settings().get('ui',{}).get('apply'),'actual settings state and controls')
            record('actual Launcher launches worker-owned native settings with the real output')
            if args.interaction!='pointer':
                spec=importlib.util.spec_from_file_location('_appearance_a11y',ROOT/'scripts/verify-shell-accessibility.py')
                module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
                actor=module.Accessibility(session,run)
                result['settings_registration']=wait(lambda:actor.request('retarget',pid=app_pid),'original Settings actual AT-SPI registration')
            fixed_controls = ('close', 'appearance', 'sections_button', 'keep_display')

            def advance_tab(ui, visited, target):
                previous = ui['focus_item']
                if previous in visited:
                    raise AssertionError(f'Settings tab order cycled without reaching {target}')
                visited.add(previous)
                ev('key', 'Tab')
                wait(lambda: settings()['ui']['focus_item'] != previous,
                     'each real Tab commits its new Settings focus before the next key')

            def tab_to(name):
                visited = set()
                for _ in range(96):
                    ui=settings()['ui']
                    result.setdefault('tab_steps',[]).append(dict(target=name,ui=ui))
                    if ui['native_focused']and ui[name]['focused']:
                        wait(lambda:name in fixed_controls or(settings()['ui'][name]['y']>=settings()['ui']['viewport']['y']and settings()['ui'][name]['y']+settings()['ui'][name]['height']<=settings()['ui']['window_height']),'actual focused control scrolls into view')
                        if name=='appearance'and 'keyboard_focus_pixel'not in result:
                            time.sleep(.12)
                            view=settings()['ui'];box=view[name];w=app();scale=state()['outputs'][0]['scale']
                            shot=capture(session['display'],session['xauthority'],run/'appearance-keyboard-focus.png',session['host_window'])
                            point=(round((w['x']+box['x']+1)*scale),round((w['y']+box['y']+box['height']/2)*scale))
                            actual=shot.getpixel(point)[:3]
                            palette_key='highContrastColors' if view['high_contrast'] else 'colors'
                            token=json.loads((product/'ui/tokens.json').read_text())[palette_key][view['scheme']]['onAccent' if view['section'] == 'appearance' else 'focus']
                            expected=tuple(bytes.fromhex(token.lstrip('#')))
                            result['keyboard_focus_pixel']=dict(point=point,actual=actual,expected=expected,ui=view)
                            assert actual==expected
                            record('actual Tab focus on Appearance has a visible token-colored native focus border')
                        return
                    advance_tab(ui, visited, name)
                raise AssertionError('actual keyboard cannot reach '+name)
            def click(name):
                if name == 'appearance' and settings()['ui']['compact_width'] and not settings()['ui']['sections_open']:
                    click('sections_button')
                    wait(lambda: settings()['ui']['sections_open'], 'actual compact Settings sections open')
                if args.interaction=='atspi':
                    names={'appearance':'Appearance','light':'Light appearance','dark':'Dark appearance','automatic':'Auto appearance','close':'Close System Settings','width':'Desktop width','height':'Desktop height','apply':'Apply','motion_control':'Reduce motion','contrast_control':'Increase contrast','save_schedule':'Save schedule','reset_schedule':'Reset schedule','sections_button':'Sections','keep_display':'Keep'}
                    roles={'light':'radio button','dark':'radio button','automatic':'radio button','width':'spin box','height':'spin box','motion_control':'check box','contrast_control':'check box'}
                    accessible_name, role = names[name], roles.get(name,'push button')
                    if name not in fixed_controls and not actor.find(accessible_name, role):
                        tab_to(name)
                    node=actor.node(accessible_name,role)
                    result.setdefault('atspi_actions',[]).append(dict(control=name,node=node))
                    assert actor.request('press',path=node['path'])is True
                    return
                if args.interaction=='keyboard':
                    radios = ('light', 'dark', 'automatic')
                    if name in radios:
                        visited = set()
                        for _ in range(96):
                            ui=settings()['ui']
                            focused = next((radio for radio in radios if ui[radio]['focused']), None)
                            if ui['native_focused'] and focused:break
                            advance_tab(ui, visited, 'the appearance radio group')
                        else:raise AssertionError('actual keyboard cannot enter the appearance radio group')
                        while focused != name:
                            step = 1 if radios.index(name) > radios.index(focused) else -1
                            focused = radios[radios.index(focused) + step]
                            mode = 'auto' if focused == 'automatic' else focused
                            ev('key', 'Right' if step > 0 else 'Left')
                            wait(lambda: settings()['ui']['mode'] == mode and settings()['ui'][focused]['focused'],
                                 'actual arrow key alone focuses and chooses the matching appearance')
                            result.setdefault('arrow_choices',[]).append(dict(target=name,settings=settings()))
                        wait(lambda:settings()['ui'][name]['focused'],'original radio receives actual keyboard focus')
                        tab_to(name);ev('key','space')
                    else:tab_to(name);ev('key','space')
                    return
                for _ in range(16):
                    wait(lambda:not settings()['ui']['scrolling'], 'actual settings scroll stops')
                    diagnostic=settings();box=diagnostic['ui'][name];viewport=diagnostic['ui']['viewport'];w=app()
                    if name in fixed_controls or (box['y']>=viewport['y']and box['y']+box['height']<=diagnostic['ui']['window_height']):break
                    direction=5 if box['y']+box['height']>diagnostic['ui']['window_height']else 4
                    scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((w['x']+viewport['x']+viewport['width']/2)*scale),
                       round((w['y']+viewport['y']+viewport['height']/2)*scale), *('click', direction)*3)
                    before = diagnostic['ui']['content_y']
                    def scroll_settled():
                        ui = settings()['ui']
                        if ui['scrolling'] or ui['content_y'] == before:
                            return False
                        # Remote wheel bursts can span multiple frames.
                        time.sleep(.12)
                        settled = settings()['ui']
                        return not settled['scrolling'] and settled['content_y'] == ui['content_y']
                    wait(scroll_settled, 'wheel input moves and settles the settings viewport')
                else:raise AssertionError('settings control never scrolled into view: '+name)
                scale=state()['outputs'][0]['scale']
                result.setdefault('clicks',[]).append(dict(control=name,box=box,
                    window=w,scrolling=diagnostic['ui']['scrolling'],content_y=diagnostic['ui']['content_y']))
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+box['width']/2)*scale),
                    round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2)*scale),'click',1)
            if args.small_output:
                if remote:remote.configure_output(640,480,1.5 if args.motion or args.contrast or args.auto or args.accent else 1.0)
                else:
                    for name,value in [('width',640),('height',480)]:
                        if args.interaction=='atspi':
                            node=actor.node('Desktop '+name,'spin box');actor.request('set_value',path=node['path'],value=value)
                        elif args.interaction=='keyboard':tab_to(name);ev('key','ctrl+a');ev('type','--clearmodifiers',str(value));ev('key','Tab')
                        else:click(name);ev('key','ctrl+a');ev('type','--clearmodifiers',str(value));ev('key','Tab')
                        wait(lambda:settings()['model']['draft'][name]==value,'original display draft changes through actual '+args.interaction)
                    click('apply')
                    wait(lambda: settings()['ui']['confirmation_visible'], 'the small output opens its display preview')
                    click('keep_display')
                    wait(lambda: not settings()['ui']['confirmation_visible'] and not settings()['model']['busy'],
                         'the user keeps the previewed output')
                wait(lambda:state()['outputs'][0]['width']==640 and state()['outputs'][0]['height']==480 and not any(w['layout_pending']for w in state()['windows']if w['mapped']),'actual small output and client layouts commit')
                wait(lambda:app()['width']<=640 and app()['height']<=state()['outputs'][0]['work_area']['height'],'Settings fits the actual small work area')
                result['small_output_state']=state()['outputs'][0]
                record('actual 640 by 480 output retains original Settings inside the work area')
            # Archived Notes builds used a solid header above a separate window
            # background. Select the expected design before observing pixels.
            notes_qml = (product/'shell/Probe.qml').read_text()
            paper_header = 'contentTintAtTop:' in notes_qml and 'contentFill: meetsPaper' in notes_qml
            result['notes_paper_header'] = paper_header
            token_file = product/'ui/tokens.json'
            tokens=json.loads(token_file.read_text())
            token_sha=digest(token_file)
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            if bundle:
                proof['verify_qt'](note['pid'], product, 'shell/main.py')
            result['original_note']=note
            activate_window_menu(control,run,note['id'],ev)
            if args.interaction=='pointer':
                scale = state()['outputs'][0]['scale']
                ev('mousemove',round((note['x']+100)*scale),round((note['y']+180)*scale),'click',1)
            wait(lambda:json.loads((run/'qt-ime.json').read_text()).get('focused'),'actual Notes editor focus')
            ev('type','--clearmodifiers','appearance-original')
            expected_note='appearance-original'
            wait(lambda:(run/'input.txt').read_text()==expected_note,'original Notes receives actual baseline input')
            activate_window_menu(control,run,original['id'],ev)
            click('appearance');wait(lambda:settings()['ui']['section']=='appearance','actual Appearance navigation')
            reduce_expected = False
            contrast_expected = False
            accent_expected = 'default'

            def colors(scheme):
                key = 'highContrastColors' if contrast_expected else 'colors'
                return tokens[key][scheme] | tokens['accents'][accent_expected].get(key, {}).get(scheme, {})

            def portal_snapshot(scheme):
                return portal.snapshot(scheme, colors(scheme)['accent'], contrast_expected, reduce_expected)

            def portal_change(mark, previous, scheme, description):
                value = wait(lambda: portal_snapshot(scheme), description)
                change = wait(lambda: portal.expected_changes(mark, previous, value),
                              'frontend emits exactly one signal per changed key')
                record(description, values=value, **change)
                return value

            def theme_states(scheme, mode=None):
                states=[]
                for pid in (json.loads((run/'session.json').read_text())['shell_pid'],session['demo_pid'],app_pid):
                    path=run/'appearance'/f'{pid}.json'
                    if not path.exists():return None
                    value=json.loads(path.read_text())
                    if (value['scheme']!=scheme or value['mode'] != (mode or scheme)
                            or value['clock_active'] is not (mode == 'auto')
                            or value['reduce_motion'] is not reduce_expected
                            or value.get('high_contrast') is not contrast_expected
                            or value.get('accent') != accent_expected
                            or value['error'] or value['token_sha256']!=token_sha):return None
                    assert value['colors'] == colors(scheme)
                    assert value['palette']['Window']==colors(scheme)['window']
                    assert value['palette']['Text']==colors(scheme)['text']
                    assert value['palette']['Highlight']==colors(scheme)['accent']
                    assert value['palette']['Accent']==colors(scheme)['accent']
                    assert value['palette']['HighlightedText']==colors(scheme)['onAccent']
                    states.append(value)
                if portal and not portal_snapshot(scheme):
                    return None
                return states
            if args.motion or args.contrast:
                assert json.loads(preference.read_text()) == {'version': 1, 'scheme': 'dark'}
                wait(lambda:theme_states('dark'),'three original UIs load the old scheme-only preference')
                record('a saved version 1 scheme applies with default motion and contrast')
            def pixels(label,points,scheme):
                time.sleep(.15)
                shot=capture(session['display'],session['xauthority'],run/(label+'.png'),session['host_window'])
                scale=state()['outputs'][0]['scale']
                values={}
                for name,(x,y,role)in points.items():
                    actual=shot.getpixel((round(x*scale),round(y*scale)))[:3]
                    if role == 'notes_gradient':
                        # At y=20 in the 44px title bar, the editor fill fades
                        # from 72% to 100%. Qt rasterizes the blend in 8 bits.
                        header, paper = (bytes.fromhex(colors(scheme)[key][1:]) for key in ('header', 'surface'))
                        opacity = .72 + .28 * 20.5 / 44
                        expected = tuple(round(a + (b-a)*opacity) for a,b in zip(header, paper))
                    else:
                        expected=tuple(bytes.fromhex(colors(scheme)[role].lstrip('#')))
                    values[name]=dict(point=[x,y],role=role,actual=actual,expected=expected)
                result.setdefault('pixel_observations',[]).append(dict(label=label,scheme=scheme,high_contrast=contrast_expected,accent=accent_expected,values=values))
                assert all(all(abs(a-b) <= (1 if item['role']=='notes_gradient' else 0)
                               for a,b in zip(item['actual'],item['expected'])) for item in values.values()),values
                return shot
            if not args.installed_bundle:
                view = settings()['ui']
                choices = view['appearance_choices']
                expected = [view[key] for key in ('accent', 'menu_bar_auto_hide', 'title_bar_double_click', 'dock_size', 'dock_position')]
                assert [choice.get('value') for choice in choices] == expected and all(choice['text'] for choice in choices), choices
                record('all five appearance choices have labels and saved values before any theme change', choices=choices)
            for index,scheme in enumerate(('dark','light','dark')):
                click(scheme)
                applied=wait(lambda:theme_states(scheme),'all three actual processes apply the same token source and selected palette')
                result.setdefault('applied_themes',[]).append(applied)
                if actor:
                    nodes=actor.snapshot();radios=[node for node in nodes if node.get('name')in ('Light appearance','Dark appearance')and node.get('role')=='radio button'and not node.get('error')]
                    result.setdefault('appearance_nodes',[]).append(dict(scheme=scheme,nodes=radios))
                    assert len(radios)==2 and all(('checked'in node['states'])==(node['name']==scheme.title()+' appearance')for node in radios),radios
                w=app();box=settings()['ui']['light']
                frame = pixels(f'{index}-settings-'+scheme,dict(window=(w['x']+170,w['y']+80,'window'),
                    sidebar=(w['x']+5,w['y']+100,'sidebar'),card=(w['x']+box['x']-8,w['y']+box['y']+box['height']/2,'surface')),scheme)
                if not args.installed_bundle and not args.small_output:
                    dots = settings()['ui']['accent_swatches']
                    assert len(dots) == len(tokens['accents'])
                    key = 'highContrastColors' if contrast_expected else 'colors'
                    scale = state()['outputs'][0]['scale']
                    for dot, (name, choice) in zip(dots, tokens['accents'].items()):
                        x = w['x'] + dot['x'] + dot['width'] / 2
                        y = w['y'] + dot['y'] + dot['height'] / 2
                        color = choice.get(key, {}).get(scheme, {}).get('accent', tokens[key][scheme]['accent'])
                        actual = frame.getpixel((round(x * scale), round(y * scale)))[:3]
                        assert actual == tuple(bytes.fromhex(color[1:])), (name, scheme, actual, color)
                if args.check_preview_pixels:
                    assert box['height'] >= 64, 'the requested preview is not visible'
                if (not args.installed_bundle or args.check_preview_pixels) and box['height'] >= 64:
                    # Sample the window body below its miniature toolbar.
                    scale = state()['outputs'][0]['scale']
                    samples = {}
                    view = settings()['ui']
                    for key in ('light', 'dark', 'automatic'):
                        button = view[key]
                        cx = w['x'] + button['x'] + button['width']/2
                        y = round((w['y'] + button['y'] + 53) * scale)
                        samples[key] = [frame.getpixel((round((cx+dx)*scale), y))[0] for dx in (-8, 8)]
                    assert min(samples['light']) > 230 and max(samples['dark']) < 60, samples
                    assert samples['automatic'][0] > 230 and samples['automatic'][1] < 60, samples
                    record('Light, Dark and split Auto previews render in '+scheme, red=samples)
                activate_window_menu(control,run,note['id'],ev)
                current=next(w for w in state()['windows']if w['id']==note['id'])
                root=next(w for w in state()['windows']if w['role']=='shell'and w['mapped'])
                def active_chrome():
                    chrome=json.loads((run/'qt-ime.json').read_text()).get('chrome',{}).get('chrome',{})
                    return chrome if chrome.get('active') else None
                title=wait(active_chrome,'active Notes title after actual Dock activation')
                points=dict(window=(current['x']+10,current['y']+70,'surface' if paper_header else 'window'),
                    header=(current['x']+100,current['y']+20,'notes_gradient' if paper_header else 'header'),editor=(current['x']+40,current['y']+240,'surface'),
                    dock=(root['x']+8,root['y']+root['height']/2,'dock'),
                    top_panel=(state()['outputs'][0]['width']-8,14,'header'))
                for name, token in [('close','chromeClose'),('minimize','chromeMinimize'),('fullscreen','chromeFullscreen')]:
                    box=title[name]
                    points[name]=(current['x']+box['x']+box['width']/2,current['y']+box['y']+box['height']/2,token)
                pixels(f'{index}-notes-dock-'+scheme,points,scheme)
                assert (run/'input.txt').read_text()==expected_note
                ev('type','--clearmodifiers','--','-'+scheme);expected_note+='-'+scheme
                wait(lambda:(run/'input.txt').read_text()==expected_note,'same original Notes retains and appends actual text across live appearance change')
                record('actual '+scheme+' selection updates three processes, native surfaces and editor without replacing windows')
                activate_window_menu(control,run,original['id'],ev)
            if args.contrast:
                measured = {scheme: contrast_minima(palette) for scheme,palette in tokens['highContrastColors'].items()}
                assert all(row['text'] >= 7 and row['controls'] >= 3 for row in measured.values()), measured
                record('high contrast palettes meet the declared text and control pair ratios', minima=measured)
                def settled_controls(error_visible, original=None):
                    # The error signal can arrive before the following frame lays
                    # out the banner. Track both toggles in content coordinates,
                    # independent of the current scroll offset.
                    previous = None

                    def sample():
                        nonlocal previous
                        ui = settings()['ui']
                        if ui['scrolling'] or bool(ui['theme_error']) != error_visible:
                            previous = None
                            return None
                        positions = [ui[key]['y'] + ui['content_y'] for key in ('contrast_control', 'motion_control')]
                        if original is not None:
                            moved = all(y > base for y, base in zip(positions, original))
                            if (error_visible and not moved) or (not error_visible and positions != original):
                                previous = None
                                return None
                        settled = previous == positions
                        previous = positions
                        return positions if settled else None

                    positions = wait(sample, 'both appearance controls settle after the error banner changes')
                    result.setdefault('contrast_layout', []).append(dict(error=error_visible, y=positions))
                    return positions

                if args.interaction == 'pointer':
                    original_controls = settled_controls(False)
                with preference.with_name('appearance.lock').open('rb') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    before = preference.read_bytes()
                    click('contrast_control')
                    wait(lambda: settings()['ui']['theme_error'], 'locked preference save fails without applying contrast')
                    assert preference.read_bytes() == before and settings()['ui']['high_contrast'] is False
                    if actor:
                        assert 'checked' not in actor.node('Increase contrast', 'check box')['states']
                record('a locked preference leaves the real contrast control and saved bytes unchanged')

                if args.interaction == 'pointer':
                    settled_controls(True, original_controls)
                click('contrast_control')
                contrast_expected = True
                wait(lambda: theme_states('dark'), 'three live processes apply high contrast')
                if args.interaction == 'pointer':
                    settled_controls(False, original_controls)
                assert json.loads(preference.read_text())['high_contrast'] is True
                if actor:
                    assert 'checked' in actor.node('Increase contrast', 'check box')['states']

                original_motion = reduce_expected
                click('motion_control')
                reduce_expected = not original_motion
                wait(lambda: theme_states('dark'), 'changing motion keeps the original contrast')
                click('motion_control')
                reduce_expected = original_motion
                wait(lambda: theme_states('dark'), 'restoring motion keeps the original contrast')
                record('real contrast and motion controls save independent values across the three original processes')

                for scheme in ('light', 'dark'):
                    click(scheme)
                    wait(lambda: theme_states(scheme), 'high contrast preserves the chosen light or dark scheme')
                    tab_to('appearance')
                    current = app()
                    focus = settings()['ui']['appearance']
                    pixels('contrast-settings-'+scheme, dict(
                        window=(current['x']+170,current['y']+80,'window'),
                        sidebar=(current['x']+5,current['y']+100,'sidebar'),
                        focus=(current['x']+focus['x']+1,current['y']+focus['y']+focus['height']/2,'onAccent')), scheme)
                    activate_window_menu(control,run,note['id'],ev)
                    current = next(w for w in state()['windows'] if w['id']==note['id'])
                    dock = next(w for w in state()['windows'] if w['shell_panel']=='dock' and w['visible'])
                    pixels('contrast-notes-dock-'+scheme, dict(
                        editor=(current['x']+40,current['y']+240,'surface'),
                        header=(current['x']+100,current['y']+20,'header'),
                        dock=(dock['x']+8,dock['y']+dock['height']/2,'dock')), scheme)
                    assert (run/'input.txt').read_text()==expected_note and current['pid']==note['pid']
                    activate_window_menu(control,run,original['id'],ev)
                    record(f'live high contrast {scheme} updates native settings, editor and Dock pixels while retaining the editor')
            if args.motion:
                def exercise_motion(reduced):
                    sample=verify_switcher_motion(control=control,run=run,session=session,ev=ev,shell=shell,
                                                 note=note,reduced=reduced,colors=colors('dark'))
                    activate_window_menu(control,run,original['id'],ev)
                    return sample

                animation=exercise_motion(False)
                record('real switcher movement reverses from an in-flight position and cancel and confirm act on original windows', motion=animation)
                button=verify_window_button_motion(control=control,run=run,ev=ev,note=note,reduced=False,high_contrast=contrast_expected)
                record('high contrast keeps the idle and hovered symbols visible' if contrast_expected else 'real titlebar hover starts and reverses the shared button symbol while pointer targets stay fixed', motion=button)
                activate_window_menu(control,run,original['id'],ev)
                click('motion_control')
                reduce_expected = True
                observations=wait(lambda:theme_states('dark'),'real Reduce motion choice reaches the live Shell and both applications')
                assert json.loads(preference.read_text()) == dict(version=1,scheme='dark',reduce_motion=True,
                    **({'high_contrast': True} if contrast_expected else {}))
                if actor:
                    checkbox=actor.node('Reduce motion','check box')
                    assert 'checked' in checkbox['states'], checkbox
                record('actual Reduce motion control stores the choice without resetting Dark or restarting clients', states=observations)
                still=exercise_motion(True)
                record('reduced mode shows the selected position immediately in observed frames and preserves visible feedback and window actions', motion=still)
                button=verify_window_button_motion(control=control,run=run,ev=ev,note=note,reduced=True,high_contrast=contrast_expected)
                record('high contrast keeps the symbol visible with reduced motion' if contrast_expected else 'the reduced-motion titlebar shows and clears the hovered symbol immediately in observed frames', motion=button)
                activate_window_menu(control,run,original['id'],ev)
            if args.accent:
                def select_accent(value):
                    if args.interaction == 'pointer':
                        click('accent_choice')
                    else:
                        tab_to('accent_choice')
                        if args.interaction == 'atspi':
                            node = actor.node('Accent color', 'combo box')
                            assert actor.request('press', path=node['path']) is True
                        else:
                            ev('key', 'space')
                    wait(lambda: settings()['ui']['accent_popup'], 'actual accent menu opens')
                    ev('key', 'Home')
                    for _ in range(list(tokens['accents']).index(value)):
                        ev('key', 'Down')
                    ev('key', 'Return')
                    wait(lambda: not settings()['ui']['accent_popup'], 'actual accent menu closes')

                record('default and optional accent palettes meet text and high contrast control targets',
                       minima=palette_minima(tokens))

                with preference.with_name('appearance.lock').open('rb') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    before = preference.read_bytes()
                    select_accent('teal')
                    wait(lambda: 'could not be saved' in settings()['ui']['theme_error']
                         and settings()['ui']['accent_displayed'] == 'default', 'failed save restores the previous item')
                    assert preference.read_bytes() == before and settings()['ui']['accent'] == 'default'
                record('the actual accent menu keeps the previous selection on a locked save')

                if not (args.installed_bundle or args.small_output or portal) and args.interaction == 'pointer':
                    for name in ('teal', 'graphite', 'default'):
                        ui = settings()['ui']
                        dot = ui['accent_swatches'][list(tokens['accents']).index(name)]
                        w = app()
                        scale = state()['outputs'][0]['scale']
                        ev('mousemove', round((w['x'] + dot['x'] + dot['width']/2)*scale),
                           round((w['y'] + dot['y'] + dot['height']/2)*scale), 'click', 1)
                        accent_expected = name
                        # Palette and visible selection use separate diagnostic snapshots.
                        wait(lambda: theme_states('dark') and settings()['ui']['accent_displayed'] == name,
                             'swatch updates both the live accent and the visible selection')
                        assert not settings()['ui']['accent_popup']
                        assert json.loads(preference.read_text()).get('accent', 'default') == name
                        if name == 'graphite':
                            nav = settings()['ui']['appearance']
                            pixels('graphite-swatch-dark', dict(
                                settings_selection=(w['x'] + nav['x'] + nav['width'] - 12,
                                                    w['y'] + nav['y'] + nav['height']/2, 'accent')), 'dark')
                    record('direct swatch clicks select teal and graphite and restore the default without opening the menu')

                # The wide high-contrast Dock and the compact icon strip
                # publish their new geometry after the palette acknowledgment.
                def desktop_target():
                    dock = next((w for w in state()['windows'] if w['shell_panel'] == 'dock'
                                 and w['visible'] and w['buffer']), None)
                    if not dock:
                        return None
                    ui = shell()['switcher_ui']
                    if (dock['width'], dock['height']) != (ui['dock_width'], ui['dock_height']):
                        return None
                    return dock['x'], dock['width'], ui['buttons']['desktops']
                original_target = wait(desktop_target, 'visible Dock before changing contrast')
                was_contrast = contrast_expected
                for variant in tokens['accents']:
                    if variant == 'default':
                        continue
                    if portal and variant == 'teal':
                        previous = wait(lambda: portal_snapshot('dark'), 'initial portal accent before a real change')
                        mark = len(portal.changes)
                    select_accent(variant)
                    accent_expected = variant
                    wait(lambda: theme_states(settings()['ui']['scheme'])
                         and settings()['ui']['accent_displayed'] == variant,
                         'all three processes and the Settings control apply the selected accent')
                    assert json.loads(preference.read_text())['accent'] == variant
                    if variant == 'teal':
                        if args.interaction == 'pointer' and args.contrast:
                            settled_controls(False, original_controls)
                        if portal:
                            previous = portal_change(mark, previous, 'dark', 'real accent choice changes the standard accent signal')
                            mark = len(portal.changes)
                        click('contrast_control')
                        contrast_expected = not was_contrast
                        wait(lambda: theme_states('dark'), 'high contrast toggles independently of the chosen accent')
                        if portal:
                            previous = portal_change(mark, previous, 'dark', 'contrast choice signals contrast and the effective accent')
                            mark = len(portal.changes)
                        click('light')
                        wait(lambda: theme_states('light'), 'light mode keeps the chosen high contrast accent')
                        if portal:
                            portal_change(mark, previous, 'light', 'light choice signals the changed scheme and effective accent')
                    if not contrast_expected:
                        # An ordinary Launcher paints the fixed grid on a transparent
                        # button. Check all nine cells before switching to the solid
                        # high-contrast button for the original exact accent test.
                        wait(lambda: (target := desktop_target()) and target != original_target,
                             'ordinary Dock replaces the high-contrast layout')
                        current = app()
                        nav = settings()['ui']['appearance']
                        dock = next(w for w in state()['windows'] if w['shell_panel'] == 'dock' and w['visible'])
                        launcher = shell()['switcher_ui']['buttons']['launcher']
                        assert settings()['ui']['scheme'] == 'light'
                        shot = pixels('launcher-grid-' + variant, dict(
                            settings_selection=(current['x'] + nav['x'] + nav['width'] - 12,
                                                current['y'] + nav['y'] + nav['height']/2, 'accent')), 'light')
                        errors = launcher_grid_errors(shot, product/'ui/icons/dock-launcher.png',
                            dock['x'] + launcher['x'] + launcher['width']/2,
                            dock['y'] + launcher['y'] + launcher['height']/2, state()['outputs'][0]['scale'])
                        result.setdefault('launcher_grid_errors', {})[variant] = errors
                        # 1x and fractional scaling use different texture filters.
                        # Bound every cell's worst mean RGB channel error independently.
                        assert max(errors) <= 10, (variant, errors)
                        click('contrast_control')
                        contrast_expected = True
                        wait(lambda: theme_states('light') and desktop_target() == original_target,
                             'the solid Launcher has the selected high-contrast accent layout')
                    current = app()
                    nav = settings()['ui']['appearance']
                    dock = next(w for w in state()['windows'] if w['shell_panel'] == 'dock' and w['visible'])
                    launcher = shell()['switcher_ui']['buttons']['launcher']
                    pixels('accent-' + variant, dict(
                        launcher=(dock['x'] + launcher['x'] + 9, dock['y'] + launcher['y'] + launcher['height']/2, 'accent'),
                        settings_selection=(current['x'] + nav['x'] + nav['width'] - 12,
                                            current['y'] + nav['y'] + nav['height']/2, 'accent')),
                        settings()['ui']['scheme'])
                    if was_contrast:
                        click('contrast_control')
                        contrast_expected = False
                        wait(lambda: theme_states('light') and (target := desktop_target()) and target != original_target,
                             'ordinary Dock returns with the selected accent')
                click('dark')
                wait(lambda: theme_states('dark'), 'dark mode keeps the selected accent')
                click('contrast_control')
                contrast_expected = was_contrast
                wait(lambda: theme_states('dark'), 'restoring the original contrast keeps the selected accent')
                wait(lambda: desktop_target() == original_target,
                     'the Dock restores its original bounds and Desktops target after contrast changes')
                record('all alternate accent choices update original Shell and Settings pixels and the Notes palette')
                if portal:
                    previous = wait(lambda: portal_snapshot('dark'), 'portal steady before motion toggle')
                    mark = len(portal.changes)
                    click('motion_control')
                    reduce_expected = not reduce_expected
                    previous = portal_change(mark, previous, 'dark', 'motion choice signals only the standardized motion value')
                    mark = len(portal.changes)
                    click('motion_control')
                    reduce_expected = not reduce_expected
                    portal_change(mark, previous, 'dark', 'restoring motion signals only the standardized motion value')
            # Open the real desktop menu in dark mode and sample its native popup.
            root=next(w for w in state()['windows']if w['shell_panel']=='dock'and w['mapped'])
            if args.interaction=='pointer':
                desktop_button=shell()['switcher_ui']['buttons']['desktops']
                scale = state()['outputs'][0]['scale']
                ev('mousemove',round((root['x']+desktop_button['x']+desktop_button['width']/2)*scale),
                   round((root['y']+desktop_button['y']+desktop_button['height']/2)*scale),'click',1)
            else:
                ev('keydown','Super_L','key','F6','keyup','Super_L')
                def focused_control():
                    ui = shell()['switcher_ui']
                    return ui['dock_focus'] if ui['root_focused'] else None

                wait(lambda: focused_control() == 'launcher', 'new actual Dock keyboard entry')
                visited = result['workspace_focus_steps'] = ['launcher']
                for _ in range(40):
                    previous = visited[-1]
                    if previous == 'desktops':
                        break
                    ev('key', 'Right')
                    # A second Right can otherwise arrive after focus reaches Desktops.
                    current = wait(lambda: key if (key := focused_control()) and key != previous else None,
                                   'each real Right advances the focused Dock control')
                    assert current not in visited, ('Dock traversal cycled before Desktops', visited, current)
                    visited.append(current)
                else:
                    raise AssertionError('actual keyboard cannot reach desktop menu')
                ev('key','space')
            wait(lambda:shell()['switcher_ui']['workspace_menu']['native_focused'],'actual dark workspace popup receives native focus')
            first=shell()['switcher_ui']['workspace_menu']['actions'][0]['geometry']
            pixels('dark-workspace-popup',dict(popup=(root['x']+first['x']-4,root['y']+first['y']+12,'panel')),'dark')
            record('actual native workspace popup uses the current dark surface')
            ev('key','Escape')
            # A malformed persisted preference must not mix or reset live colors.
            temporary=preference.with_suffix('.invalid')
            invalid='{"version":1,"scheme":"light","reduce_motion":"false"}' if args.motion else '{invalid'
            if args.contrast:
                invalid='{"version":1,"scheme":"light","high_contrast":"true"}'
            if args.accent:
                invalid='{"version":1,"scheme":"light","accent":"unknown"}'
            if portal:
                previous = wait(lambda: portal_snapshot('dark'), 'valid appearance immediately before an invalid file')
                mark = len(portal.changes)
            temporary.write_text(invalid);temporary.replace(preference)
            def errors_retained():
                rows=[json.loads((run/'appearance'/f'{pid}.json').read_text())for pid in (session['shell_pid'],session['demo_pid'],app_pid)]
                return rows if all(row['scheme']=='dark' and row['reduce_motion'] is reduce_expected
                                   and row.get('high_contrast') is contrast_expected
                                   and row.get('accent') == accent_expected
                                   and row['error'] for row in rows)else None
            result['invalid_preference']=wait(errors_retained,'all native UIs retain valid colors and report original preference read failure')
            if portal:
                portal_change(mark, previous, 'dark', 'invalid preference preserves all four exported settings without a signal')
            activate_window_menu(control,run,original['id'],ev);click('dark')
            wait(lambda:theme_states('dark'),'actual user choice repairs invalid preference in all live processes')
            record('malformed preference preserves live colors and actual user choice repairs persistence')
            # Keep clients alive; replace only our actual Shell, then check its persisted scheme.
            old=json.loads((run/'session.json').read_text())['shell_pid'];result['replaced_shell_pids']=[old]
            fd=os.pidfd_open(old)
            try:signal.pidfd_send_signal(fd,signal.SIGKILL)
            finally:os.close(fd)
            def recovered():
                manifest=json.loads((run/'session.json').read_text())
                if manifest['shell_pid']==old:return None
                new=next((w for w in state()['windows']if w['role']=='shell'and w['pid']==manifest['shell_pid']and w['mapped']and w['buffer']and w['visible']),None)
                if not new or not shell().get('application_service_ready')or not any(w['pid']==manifest['shell_pid']for w in shell().get('state',{}).get('windows',[])):return None
                return new if theme_states('dark')else None
            result['recovered_shell']=wait(recovered,'actual replacement Shell loads persisted dark scheme',20)
            result['replaced_shell_pids'].append(result['recovered_shell']['pid'])
            if bundle:
                proof['verify_qt'](result['recovered_shell']['pid'], product, 'shell/main.py')
                record('the original and replacement desktop processes use the installed compositor and Qt runtime')
            assert app()['id']==original['id']and app()['pid']==app_pid
            assert (run/'input.txt').read_text()==expected_note
            record('actual Shell replacement loads persisted dark appearance while original Settings and Notes remain alive')
            activate_window_menu(control,run,original['id'],ev);click('light')
            wait(lambda:theme_states('light'),'new Shell and both original apps observe the next actual light choice')
            record('actual light choice reaches replacement Shell and both original application windows')
            if args.accent:
                assert json.loads(preference.read_text())['accent'] == accent_expected
                select_accent('default')
                accent_expected = 'default'
                wait(lambda: theme_states('light'), 'default restores the original palette in all three processes')
                assert 'accent' not in json.loads(preference.read_text())
                record('the replacement Shell loads the saved accent, then Default restores the original appearance')
            if args.contrast:
                assert json.loads(preference.read_text())['high_contrast'] is True
                record('original Settings repairs invalid contrast and replacement Shell restores valid high contrast from disk')
                click('contrast_control')
                contrast_expected = False
                wait(lambda: theme_states('light'), 'actual contrast toggle restores the normal light palette')
                assert 'high_contrast' not in json.loads(preference.read_text())
                if actor:
                    assert 'checked' not in actor.node('Increase contrast', 'check box')['states']
                record('disabling high contrast restores normal colors without resetting scheme or motion')
            if args.motion:
                assert json.loads(preference.read_text()) == {'version':1,'scheme':'light','reduce_motion':True}
                wait(lambda:shell().get('switcher_ui',{}).get('motion',{}).get('reduced') is True,
                     'replacement Shell uses saved Reduce motion for its painted switcher')
                record('replacement Shell applies the retained motion preference after malformed data is repaired and colors change')
                with preference.with_name('appearance.lock').open('rb') as lock:
                    def acquire_lock():
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return False
                        return True
                    wait(acquire_lock, 'original color save releases the preference lock')
                    original_preference = preference.read_bytes()
                    click('motion_control')
                    previous = result['clicks'][-1] if args.interaction == 'pointer' else None

                    def busy_feedback_ready():
                        ui = settings()['ui']
                        if not ui.get('theme_error'):
                            return False
                        if previous is None:
                            return True
                        # The error label sits above the checkbox and moves it
                        # after the theme error becomes observable.
                        current_y = ui['motion_control']['y'] + ui['content_y']
                        old_y = previous['box']['y'] + previous['content_y']
                        return not ui['scrolling'] and current_y > old_y

                    wait(busy_feedback_ready, 'busy preference error has updated the checkbox layout')
                    assert settings()['ui']['reduce_motion'] is True and preference.read_bytes() == original_preference
                    if actor:
                        assert 'checked' in actor.node('Reduce motion','check box')['states']
                record('an occupied preference lock keeps the rendered check mark and stored settings intact')
                click('motion_control')
                reduce_expected = False
                wait(lambda:theme_states('light'),'turning Reduce motion off updates the original apps and replacement Shell')
                assert json.loads(preference.read_text()) == {'version':1,'scheme':'light','reduce_motion':False}
                record('the original control restores standard motion and retains the current color scheme')
            if args.auto:
                def auto_states(scheme=None):
                    scheme = scheme or settings()['ui']['scheme']
                    return theme_states(scheme, 'auto') if scheme else None

                def edit_schedule(light, dark):
                    for field, value in [('light_start', light), ('dark_start', dark)]:
                        tab_to(field)
                        ev('key', 'ctrl+a')
                        ev('type', '--clearmodifiers', value)
                    wait(lambda: settings()['ui']['schedule_draft'] == dict(light=light, dark=dark, dirty=True),
                         'both new times reach the live editor through keyboard input')

                def replace_schedule(light, dark):
                    update = dict(json.loads(preference.read_text()), light_at=light, dark_at=dark)
                    temporary = preference.with_suffix('.updated')
                    temporary.write_text(json.dumps(update) + '\n')
                    temporary.replace(preference)

                click('automatic')
                default = wait(auto_states, 'actual Auto choice reaches three live clients')
                assert all(row['light_at']=='07:00' and row['dark_at']=='19:00' for row in default)
                assert json.loads(preference.read_text())['scheme'] == 'auto'
                if actor:
                    for name in ('Light', 'Dark', 'Auto'):
                        radio = actor.node(f'{name} appearance', 'radio button')
                        assert ('checked' in radio['states']) == (name == 'Auto'), radio
                record('the real Auto choice is saved separately from its effective colors', states=default)

                edit_schedule('19:00', '19:00')
                before = preference.read_bytes()
                click('save_schedule')
                wait(lambda: 'two different times' in settings()['ui']['theme_error'], 'invalid draft displays a schedule error')
                assert preference.read_bytes() == before and settings()['ui']['schedule_draft']['dirty']
                click('reset_schedule')
                wait(lambda: not settings()['ui']['theme_error'] and not settings()['ui']['schedule_draft']['dirty'],
                     'reset restores the last saved schedule')
                record('equal start times are rejected and Reset restores the saved fields')

                # Reset hides the conflict message before the next layout pass.
                # Record the row gap without it, independent of scroll position.
                def contrast_gap(ui):
                    return ui['contrast_control']['y'] - ui['reset_schedule']['y']

                edit_schedule('08:20', '20:20')
                normal_gap = contrast_gap(settings()['ui'])
                replace_schedule('08:15', '20:15')
                live_path = run/'appearance'/f'{app_pid}.json'
                wait(lambda: json.loads(live_path.read_text())['light_at'] == '08:15', 'open Settings receives the newer schedule')
                assert settings()['ui']['schedule_draft'] == dict(light='08:20', dark='20:20', dirty=True)
                before = preference.read_bytes()
                click('save_schedule')
                wait(lambda: 'changed elsewhere' in settings()['ui']['theme_error'], 'stale draft displays a conflict')
                assert preference.read_bytes() == before
                click('reset_schedule')
                wait(lambda: (ui := settings()['ui'])['schedule_draft'] == dict(light='08:15', dark='20:15', dirty=False)
                     and not ui['theme_error'] and contrast_gap(ui) == normal_gap,
                     'reset reloads the newer saved times and removes the conflict row')
                record('a newer saved schedule is kept when the original editor saves a stale draft')

                click('contrast_control')
                contrast_expected = not contrast_expected
                wait(auto_states, 'the original contrast control preserves saved Auto and reaches every live client')
                if portal:
                    select_accent('amber')
                    accent_expected = 'amber'
                    wait(auto_states, 'Auto retains its schedule when the standard portal starts reporting Amber')
                now = datetime.now()
                first = now.replace(second=0, microsecond=0) + timedelta(minutes=1 if now.second <= 35 else 2)
                second = first + timedelta(minutes=1)
                light, dark = first.strftime('%H:%M'), second.strftime('%H:%M')
                edit_schedule(light, dark)
                click('save_schedule')
                def current_schedule():
                    rows = auto_states('dark')
                    return rows if rows and all((row['light_at'], row['dark_at']) == (light, dark) for row in rows) else None

                start = wait(current_schedule, 'the edited schedule applies dark outside its light interval')
                before = (preference.read_bytes(), preference.stat().st_ino, preference.stat().st_mtime_ns)
                record('actual edited local times persist with the independent contrast preference',
                       scheduled=(first.isoformat(), second.isoformat()), states=start)
                if portal:
                    previous = wait(lambda: portal_snapshot('dark'), 'portal sees the scheduled Amber dark palette')
                    mark = len(portal.changes)
                for boundary, scheme in [(first, 'light'), (second, 'dark')]:
                    applied = wait(lambda: auto_states(scheme), f'real local clock crosses the {scheme} boundary', 125)
                    observed_at = datetime.now()
                    assert 0 <= (observed_at - boundary).total_seconds() < 10, (boundary, observed_at)
                    assert all((row['light_at'], row['dark_at']) == (light, dark) for row in applied)
                    assert before == (preference.read_bytes(), preference.stat().st_ino, preference.stat().st_mtime_ns)
                    wait(lambda: settings()['ui']['mode'] == 'auto' and settings()['ui']['scheme'] == scheme,
                         'the live Settings frame reflects the new colors')
                    current = app()
                    pixels('auto-settings-'+scheme, dict(
                        sidebar=(current['x']+5,current['y']+100,'sidebar')), scheme)
                    assert current['pid'] == app_pid and (run/'input.txt').read_text() == expected_note
                    if actor:
                        assert 'checked' in actor.node('Auto appearance', 'radio button')['states']
                    record(f'the real clock switches the original UI to {scheme} without rewriting the schedule',
                           seen=observed_at.isoformat(), states=applied)
                    if portal:
                        previous = portal_change(mark, previous, scheme, f'Auto {scheme} boundary signals scheme and Amber to the portal subscriber')
                        mark = len(portal.changes)
                if args.interaction == 'keyboard':
                    tab_to('automatic')
                click('dark')
                manual = wait(lambda: theme_states('dark'), 'choosing the already effective Dark switches to manual')
                assert all((row['light_at'], row['dark_at']) == (light, dark) for row in manual)
                assert app()['id'] == original['id'] and (run/'input.txt').read_text() == expected_note
                record('choosing fixed Dark keeps the saved times and stops all three timers', states=manual)
                if portal:
                    portal_change(mark, previous, 'dark', 'choosing fixed Dark with identical output sends no spurious portal signal')
                    result['portal_signals'] = portal.changes
            result['expected_note']=expected_note
            capture(session['display'],session['xauthority'],run/'settings.png',session['host_window'])
            result['final_settings']=settings()
            # Standard client close, then actual application worker observes exit.
            click('close')
            wait(lambda:not any(w['pid']==app_pid for w in state()['windows']),'real settings close removes its window')
            wait(lambda:any(item['desktop_id']=='org.luma.Settings.desktop'and item.get('pid')==app_pid and item.get('exit_code')==0 for item in json.loads((run/'application-service-state.json').read_text())['launches']),'worker observes original settings exit0')
            record('standard settings Close exits its original worker-owned process normally')
            note=next(w for w in state()['windows']if w['title']=='Luma Notes')
            activate_window_menu(control,run,note['id'],ev)
            scale=state()['outputs'][0]['scale']
            ev('type','--clearmodifiers','--','-settings-survived')
            expected_note+='-settings-survived'
            wait(lambda:(run/'input.txt').read_text()==expected_note,'original Notes still accepts input')
            record('original editor still accepts real input after display changes and settings exit')
            if args.with_ime:
                wait(lambda:control.state()['state']['input_method_keyboard_grabbed'],'actual original Notes focus activates the real Fcitx keyboard protocol')
                ev('key','ctrl+space')
                if remote:
                    for character in 'nihao':
                        ev('type','--clearmodifiers',character);time.sleep(.1)
                else:ev('type','--clearmodifiers','--delay',100,'nihao')
                def ime():return json.loads((run/'qt-ime.json').read_text())
                wait(lambda:ime().get('preedit','').replace(' ','')=='nihao','actual Notes Pinyin preedit after appearance changes and Shell replacement')
                result['ime_preedit']=ime()
                candidate=wait(lambda:next((w for w in state()['windows']if w['id']==note['id']and w['input_popups']),None),'actual Fcitx candidate surface follows the original Notes window')
                result['ime_candidate']=candidate['input_popups']
                capture(session['display'],session['xauthority'],run/'appearance-pinyin.png',session['host_window'])
                ev('key','space');expected_note+='你好'
                wait(lambda:(run/'input.txt').read_text()==expected_note and not ime().get('preedit'),'actual Fcitx commits Chinese into the original Notes editor')
                ev('key','ctrl+space');ev('type','--clearmodifiers','--','-latin');expected_note+='-latin'
                wait(lambda:(run/'input.txt').read_text()==expected_note,'real Latin input resumes after the Chinese commit')
                result['ime_final']=ime()
                record('original Notes preserves actual Pinyin preedit, candidate, Chinese commit and Latin input after live appearance changes')
            if remote:result['remote_terminal']=remote.close(control)
            result['passed']=True
    except BaseException as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
        if actor:
            try:result['failure_nodes']=actor.snapshot()
            except Exception as observation_error:result['atspi_observation_error']=str(observation_error)
        if session:
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as observation_error:result['observation_error']=repr(observation_error)
    finally:
        if portal:
            portal.close()
        if actor:actor.close();result['atspi_exit']=actor.process.returncode
        if remote and remote.socket:
            with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=20);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr);result['supervisor_exit']=process.returncode
        if session:
            latest=json.loads((run/'session.json').read_text())
            result['final_shell_pid']=latest['shell_pid']
            pids=result.get('replaced_shell_pids',[])+[latest['shell_pid']]+[v for k,v in session.items()if k.endswith('_pid')and type(v)is int]+session.get('remote_pids',[])+([app_pid]if app_pid else[])
            if display_server_pid is not None:
                pids.append(display_server_pid)
            port=True
            if session.get('remote'):
                with socket.socket()as probe:port=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            display_after = {path: path_identity(path) for path in display_paths}
            display_retired = bool(display_paths) and all(display_after[path] != before
                                                         for path, before in display_paths.items())
            remaining_pids = sorted({pid for pid in pids if Path('/proc', str(pid)).exists()})
            runtime_removed = not Path(session['runtime']).exists()
            reader_exited = actor is None or actor.process.returncode == 0
            result['cleanup_details'] = dict(
                display_paths={str(path): dict(before=before, after=display_after[path])
                               for path, before in display_paths.items()},
                display_retired=display_retired, remaining_pids=remaining_pids,
                runtime_removed=runtime_removed, remote_port_closed=port, reader_exited=reader_exited)
            result['cleanup'] = (reader_exited and process.returncode == 0 and runtime_removed
                                 and not remaining_pids and port and display_retired)
            result['checks'].append(dict(name='owned session processes, runtime, display and remote port cleanup',passed=result['cleanup']))
        display_pins.close()
        result['sources_unchanged'] = all(path.is_file() and digest(path) == result['source_sha256'][name]
                                          for name, path in sources.items())
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['sources_unchanged']
        result['reference_display_unchanged'] = tuple(map(path_identity, references)) == reference_before
        result['passed'] &= result['reference_display_unchanged']
        if bundle:
            try:
                result['sealed_after_run'] = releases.validate(bundle_name) == (product, bundle)
            except (OSError, ValueError) as error:
                result['sealed_after_run'] = False
                result['seal_error'] = str(error)
            result['passed'] &= result['sealed_after_run']
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
