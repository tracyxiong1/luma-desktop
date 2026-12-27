#!/usr/bin/env python3
"""Real mouse use of the native Shell switcher, preserving application focus."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import time
import traceback

from validation_launch import launch_fifo_fixture
from capture import capture
from control_client import ControlClient
from validation import verifier_session_env, wait
from validation_dock import bottom_dock_width

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--overflow', action='store_true', help='cycle nine distinct apps at 2x scale')
    args = parser.parse_args()
    extras = []
    run = ROOT/'.local/verification'/f'switcher-shell-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    build = ROOT/'.local'/('build-'+run.name)
    sources = [Path(__file__), ROOT/'shell/Shell.qml', ROOT/'shell/DockArtwork.qml', ROOT/'scripts/validation_dock.py', *sorted((ROOT/'shell').glob('*.py')),
               ROOT/'scripts/appearance.py', ROOT/'ui/tokens.json', *sorted((ROOT/'ui/Luma').glob('*')),
               ROOT/'Cargo.toml', ROOT/'Cargo.lock', ROOT/'protocols/luma-shell-input-v1.xml',
               ROOT/'dependencies/smithay/source.json', ROOT/'dependencies/winit/source.json',
               ROOT/'scripts/qt_runtime.py', ROOT/'scripts/env.sh', ROOT/'scripts/run-session.sh',
               ROOT/'scripts/application_journal.py', ROOT/'scripts/x11_client_identity.py',
               ROOT/'scripts/display_lease.py', ROOT/'scripts/remote_exporter.py',
               ROOT/'scripts/run-session.py', ROOT/'scripts/application_model.py',
               ROOT/'scripts/application_service.py', ROOT/'scripts/application_process.py',
               ROOT/'scripts/desktop_catalog.py', ROOT/'scripts/control_client.py',
               ROOT/'scripts/capture.py', ROOT/'scripts/validation.py', ROOT/'scripts/verify-switcher-input.py',
               ROOT/'remote/gateway.py', ROOT/'remote/input_state.py', ROOT/'remote/viewer.js',
               ROOT/'tests/clients/modal_protocol.c', ROOT/'tests/clients/gtk_probe.py',
               ROOT/'scripts/validation_launch.py',ROOT/'tests/clients/stdin_fixture.py',
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')),
               *sorted((ROOT/'dependencies/smithay').glob('*.patch'))]
    result = dict(scope='real Qt Quick switcher mouse controls, native focus, software output',
                  gpu_validation=False, checks=[],
                  source_sha256={str(path.relative_to(ROOT)): sha(path) for path in sources})
    session = process = fixture = None
    try:
        build_fixture = runpy.run_path(str(ROOT/'scripts/verify-switcher-input.py'))['build_fixture']
        binary, protocols = build_fixture(build)
        result['source_sha256'].update(protocols)
        sources.extend(ROOT/name for name in protocols)
        result['client_sha256'] = sha(binary)
        command = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile, '--with-demo', '--with-gtk', '--with-ime', '--max-output-size', '3200x2400',
                   '--output-dir', str(run)]
        result['session_command'] = command
        process = subprocess.Popen(command,
                                   env=verifier_session_env(dict(os.environ, WAYLAND_DEBUG='client')),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()

        wait(ready, 'session ready', 40)
        session = json.loads((run/'session.json').read_text())
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                           WAYLAND_DISPLAY=session['wayland_display'],
                           DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                           LUMA_MODAL_PROTOCOL_LOG=str(run/'protocol.json'))
        for key in ('DISPLAY', 'XAUTHORITY', 'LUMA_CONTROL_TOKEN'):
            environment.pop(key, None)
        sequence = 0

        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ,
                           DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                           capture_output=True, check=True)

        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details))
            print(name, flush=True)

        def client():
            return json.loads((run/'protocol.json').read_text())

        def diagnostic():
            return json.loads((run/'shell-state.json').read_text())

        def fixture_command(line):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((line+'\n').encode())
            fixture.stdin.flush()
            wait(lambda: client()['sequence']==sequence, 'protocol '+line)

        with ControlClient(session['runtime']) as control:
            def state():
                return control.state()['state']

            def window(index):
                return next((w for w in state()['windows'] if w['title']==f'Luma Protocol {index}'), None)

            def note():
                return next((w for w in state()['windows'] if w['pid']==session['demo_pid'] and w['mapped']), None)

            def shell():
                return next((w for w in state()['windows'] if w.get('shell_panel')=='dock' and w['mapped']), None)

            def switcher():
                return state()['switcher']

            def ui():
                return diagnostic().get('switcher_ui', {})

            def synced_ui():
                core, view = switcher(), ui()
                return view if all(view.get(k)==core[k] for k in ('active', 'generation', 'selected')) else None

            def active():
                return next((w['id'] for w in state()['windows'] if w['active']), None)

            def click(name, button=1):
                view = wait(synced_ui, 'current Shell switcher state')
                rectangle = view['buttons'][name]
                assert rectangle['visible'] and rectangle['enabled'], (name, rectangle)
                dock = shell()
                scale = state()['outputs'][0]['scale']
                x = dock['x'] + rectangle['x'] + rectangle['width']/2
                y = dock['y'] + rectangle['y'] + rectangle['height']/2
                ev('mousemove', round(x*scale), round(y*scale), 'click', button)

            def focus_notes():
                view = wait(synced_ui, 'actual Dock before Notes activation')
                button = next(row['geometry'] for row in view['dock_buttons']
                              if row['application'] == note()['application'])
                area = view['dock_area']
                left, right = max(button['x'], area['x']), min(button['x']+button['width'], area['x']+area['width'])
                assert button['visible'] and button['enabled'] and right-left > 8
                dock, scale = shell(), state()['outputs'][0]['scale']
                ev('mousemove', round((dock['x']+(left+right)/2)*scale),
                   round((dock['y']+button['y']+button['height']/2)*scale), 'click', 1)
                wait(lambda: note()['active'] and json.loads((run/'qt-ime.json').read_text())['focused'], 'real Dock activates Notes')

            def preview_reply(kind):
                def reply():
                    last = diagnostic().get('preview_actions', {}).get('last') or {}
                    return last if (last.get('event') == 'reply' and last.get('action', {}).get('type') == kind
                        and last.get('status') == 'accepted' and last.get('consumed') is True
                        and last.get('action_state') == 'applied') else None
                result.setdefault('preview_replies', []).append(wait(reply, 'core consumed '+kind))

            def start(mode):
                assert not switcher()['active']
                click('apps' if mode=='applications' else 'windows')
                wait(lambda: switcher()['active'] and switcher()['mode']==mode, 'mouse starts '+mode)
                wait(synced_ui, 'Shell shows '+mode)
                preview_reply('start_switcher')
                return switcher()

            def choose(predicate):
                current = switcher()
                for _ in range(len(current['entries'])+1):
                    entry = next(e for e in current['entries'] if e['id']==current['selected'])
                    if predicate(entry):
                        return entry
                    previous = current['selected']
                    click('next')
                    wait(lambda: switcher()['selected']!=previous, 'mouse advances candidate')
                    preview_reply('cycle_switcher')
                    current = switcher()
                raise AssertionError('Requested candidate was not in the switcher')

            def cancel():
                click('cancel')
                wait(lambda: not switcher()['active'], 'mouse cancels selection')
                preview_reply('cancel_switcher')
                if shell()['visible']:
                    wait(synced_ui, 'normal Dock returns')

            def confirm():
                selected = next(e for e in switcher()['entries'] if e['id']==switcher()['selected'])
                before = active()
                legacy = control.request('switcher_confirm', generation=switcher()['generation'])
                assert legacy['status'] == 'rejected' and legacy['reason'] == 'shell_action_required', legacy
                assert switcher()['active'] and active() == before
                result.setdefault('legacy_confirm_rejections', []).append(legacy)
                for command in ('switcher_start','switcher_cycle','switcher_select','switcher_cancel','cancel_switcher_input'):
                    preview = switcher()
                    rejected = control.request(command, generation=preview['generation'],
                                               entry=preview['selected'], mode='applications', reverse=False)
                    assert rejected['status']=='rejected' and rejected['reason']=='shell_action_required', rejected
                    assert switcher()==preview and active()==before
                    result.setdefault('legacy_preview_rejections', []).append(rejected)
                for command in ('activate','activate_application','minimize','maximize','unmaximize','fullscreen','unfullscreen'):
                    target_before = next(w for w in state()['windows'] if w['id']==selected['window'])
                    preview_before = switcher()
                    denied = control.request(command, window=selected['window'], application=selected['application'])
                    assert denied['status']=='rejected' and denied['reason']=='shell_action_required', denied
                    target_after = next(w for w in state()['windows'] if w['id']==selected['window'])
                    for field in ('active','minimized','maximized','fullscreen','x','y','width','height'):
                        assert target_after[field] == target_before[field], (command, field)
                    assert switcher()==preview_before
                    result.setdefault('legacy_window_rejections', []).append(denied)
                click('confirm')
                wait(lambda: not switcher()['active'] and active()==selected['window'], 'mouse confirms actual window focus')
                wait(lambda: (last := diagnostic().get('dock_actions', {}).get('last', {}))
                     and last.get('event') == 'reply' and last.get('status') == 'accepted'
                     and last.get('consumed') is True, 'core consumed confirmation gesture')
                result.setdefault('confirmation_replies', []).append(diagnostic()['dock_actions']['last'])
                wait(synced_ui, 'Dock restored after confirmation')
                return selected

            def input_to(index):
                wait(lambda: window(index)['active'] and client()['keyboard']==index, 'native keyboard focus')
                before = client()['windows'][index]['keys']
                ev('key', 'a')
                wait(lambda: client()['windows'][index]['keys']==before+1, 'native keyboard event after switch')

            def capture_dock(name, *, hover=False):
                wait(synced_ui, 'presented Shell layout before capture')
                before = control.request('metrics')['rendered_frames']
                # Move the isolated host pointer out of the Dock to request a
                # redraw even when the damage-driven renderer is otherwise idle.
                if hover:
                    dock = shell()
                    scale = state()['outputs'][0]['scale']
                    ev('mousemove', round((dock['x']+22)*scale), round((dock['y']+24)*scale))
                else:
                    ev('mousemove', 0, 0)
                wait(lambda: control.request('metrics')['rendered_frames']>before,
                     'compositor presents Shell buffer before capture')
                dock, scale = shell(), state()['outputs'][0]['scale']
                sample = (round((dock['x']+10)*scale), round((dock['y']+44)*scale))
                def presented():
                    image = capture(session['display'], session['xauthority'], None, session['host_window'])
                    if all(abs(a-b)<=8 for a,b in zip(image.getpixel(sample), (232,237,244))):
                        return image
                image = wait(presented, 'Dock controls painted after pointer motion')
                image.save(run/name)
                color = image.getpixel(sample)
                tile = ui()['buttons']['launcher']
                x = round((dock['x'] + tile['x'] + tile['width']/2)*scale)
                y = round((dock['y'] + tile['y'] + tile['height']/2)*scale)
                size = round(16*scale)
                pixels = image.crop((x-size, y-size, x+size, y+size)).tobytes()
                return dict(path=name, sha256=sha(run/name), dock_background=color,
                            preview=hashlib.sha256(pixels).hexdigest())

            fixture=launch_fifo_fixture(control,session,run,ev,desktop_id='org.luma.SwitcherProbe.desktop',
                name='Switcher Probe',argv=[binary],app_ids=['org.luma.ModalProtocol'],
                environment={'LUMA_MODAL_PROTOCOL_LOG':str(run/'protocol.json')})
            result['fixture_launch']=fixture.launch
            wait(lambda: note() and shell() and window(0) and ui(), 'clients and Shell UI ready')
            wait(lambda: any(w['pid']==session['gtk_pid'] and w['mapped'] for w in state()['windows']), 'GTK mapped')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            fixture_command('create 1 -1 0')
            wait(lambda: window(1) and window(1)['mapped'], 'second protocol root')
            fixture.wait_for_claims(control)
            wait(lambda: window(0)['application']==window(1)['application'], 'two roots registered as one application')
            application = window(0)['application']
            focus_notes()
            wait(lambda: note()['active'] and json.loads((run/'qt-ime.json').read_text())['focused'], 'Notes editor focus')
            origin = active()
            initial = start('applications')
            assert len(initial['entries'])>=3 and not initial['keyboard']
            order = [e['id'] for e in initial['entries']]
            before = initial['selected']
            first_icon = capture_dock('preview-first.png')['preview']
            click('next')
            expected = order[(order.index(before)+1)%len(order)]
            wait(lambda: switcher()['selected']==expected, 'forward follows core MRU order')
            next_icon = capture_dock('preview-next.png')['preview']
            assert first_icon != next_icon, 'cycling must change the rendered application preview'
            click('previous')
            wait(lambda: switcher()['selected']==before, 'reverse returns to original preview')
            assert active()==origin and client()['keyboard']==-1
            assert json.loads((run/'qt-ime.json').read_text())['focused']
            shot = capture_dock('applications.png')
            assert shot['preview'] == first_icon, 'reverse must restore the original preview'
            choose(lambda entry: entry['window'] == origin)
            wait(synced_ui, 'Shell shows the original Notes application')
            notes_icon = capture_dock('preview-notes.png')
            assert notes_icon['preview'] not in (first_icon, next_icon)
            assert active() == origin
            record('cycling replaces the application icon and reverse restores it', notes=notes_icon)
            cancel()
            assert active()==origin and json.loads((run/'qt-ime.json').read_text())['focused']
            record('mouse start, forward, reverse and cancel keep actual Notes keyboard focus', order=order, screenshot=shot)

            start('applications')
            chosen = choose(lambda entry: entry['application']==application)
            confirm()
            current_index = 0 if chosen['window']==window(0)['id'] else 1
            input_to(current_index)
            current = start('windows')
            assert {entry['window'] for entry in current['entries']}=={window(0)['id'],window(1)['id']}
            assert all(entry['application']==application for entry in current['entries'])
            chosen = choose(lambda entry: entry['window']==window(1-current_index)['id'])
            assert client()['keyboard']==current_index
            confirm()
            current_index = 1-current_index
            input_to(current_index)
            record('application and same-application window modes confirm real native input targets')

            minimized = 1-current_index
            fixture_command('minimize '+str(minimized))
            wait(lambda: window(minimized)['minimized'], 'target minimized')
            start('windows')
            chosen = choose(lambda entry: entry['window']==window(minimized)['id'])
            assert chosen['minimized'] and window(minimized)['minimized']
            confirm()
            assert not window(minimized)['minimized']
            input_to(minimized)
            record('mouse confirmation restores a selected minimized root and routes native input')

            old = start('applications')
            cancel()
            new = start('applications')
            assert old['generation']!=new['generation']
            for operation in ('switcher_cycle','switcher_select','switcher_confirm','switcher_cancel'):
                reply = control.request(operation, generation=old['generation'], reverse=False, entry=old['selected'])
                assert reply['status']=='rejected', reply
                assert switcher()==new
            cancel()
            record('commands from a canceled generation cannot alter a new visible round', old=old['generation'], new=new['generation'])

            focus_notes()
            ev('key', 'F11')
            wait(lambda: note()['fullscreen'] and note()['active'] and not shell()['visible'], 'fullscreen hides ordinary Dock')
            ev('mousemove', 0, 0)
            baseline = capture(session['display'], session['xauthority'], None, session['host_window'])
            # The hidden fullscreen Dock cannot be clicked. A real held Super
            # prefix opens the preview; its buttons receive real pointer input.
            ev('keydown', 'Super_L', 'key', 'Tab')
            wait(lambda: shell()['visible'] and switcher()['active'], 'active switcher presented over fullscreen')
            wait(synced_ui, 'fullscreen Shell preview')
            def centered_preview():
                model = state()
                out = model['outputs'][0]
                preview = next((w for w in model['windows'] if w.get('shell_panel') == 'switcher_preview'
                                and w['visible'] and w['buffer']), None)
                if (preview and abs(2*preview['x'] + preview['width'] - out['width']) <= 1
                        and abs(2*preview['y'] + preview['height'] - out['height']) <= 1
                        and preview['id'] in control.request('metrics')['presented_windows']):
                    return preview
            overlay = wait(centered_preview, 'centered keyboard preview over fullscreen Notes')
            assert note()['active'] and not overlay['active']
            ev('mousemove', 0, 0)
            def clean_preview():
                image = capture(session['display'], session['xauthority'], None, session['host_window'])
                dock = shell()
                area = (dock['x']-8, dock['y']-8, dock['x']+dock['width']+8, image.height)
                if image.crop(area).tobytes() == baseline.crop(area).tobytes():
                    return image
            wait(clean_preview, 'keyboard preview leaves fullscreen content clear').save(run/'fullscreen.png')
            shot = capture_dock('fullscreen-hover.png', hover=True)
            initial = switcher()
            entries = initial['entries']
            assert len(entries) == 3
            selected = next(i for i, entry in enumerate(entries) if entry['id'] == initial['selected'])
            ev('key', 'Tab')
            following = (selected + 1) % len(entries)
            wait(lambda: switcher()['selected'] == entries[following]['id'] and synced_ui(),
                 'held Super and Tab advance the centered preview')
            palette = json.loads((ROOT/'ui/tokens.json').read_text())['colors']['light']
            selection = tuple(bytes.fromhex(palette['focus'][1:]))
            def cycled_frame():
                image = capture(session['display'], session['xauthority'], None, session['host_window'])
                def marker(index):
                    return image.getpixel((image.width//2 + (index-1)*100, image.height//2-60))[:3]
                if marker(following) == selection and marker(selected) != selection:
                    return image
            wait(cycled_frame, 'the selection moves to the next application tile').save(run/'keyboard-cycle.png')
            assert active() == origin and ui()['name'] == entries[following]['name']
            record('the centered preview follows held Super+Tab without activating another client')
            cancel()
            ev('keyup', 'Super_L')
            assert note()['active'] and note()['fullscreen'] and not shell()['visible']
            wait(lambda: not any(w.get('shell_panel') == 'switcher_preview' and w['visible']
                                 for w in state()['windows']), 'cancel withdraws the keyboard preview')
            ev('keydown', 'Super_L', 'key', 'Tab')
            wait(lambda: switcher()['active'], 'second fullscreen preview')
            choose(lambda entry: entry['application']==application)
            chosen = confirm()
            ev('keyup', 'Super_L')
            target_index = 0 if chosen['window']==window(0)['id'] else 1
            input_to(target_index)
            wait(lambda: window(target_index)['visible'] and chosen['window'] in control.request('metrics')['presented_windows'],
                 'confirmed fullscreen switch target is actually presented')
            assert note()['fullscreen'] and not note()['active'] and shell()['visible']
            switched_shot = capture_dock('fullscreen-switched.png')
            presented = control.request('metrics')['presented_windows']
            target_before_exit, keyboard_before_exit = window(target_index), client()['keyboard']
            focus_notes()
            ev('key', 'F11')
            wait(lambda: not note()['fullscreen'], 'real Notes F11 leaves fullscreen')
            record('fullscreen shows only the active switcher; mouse cancel and confirm preserve window state',
                   screenshot=shot, switched_screenshot=switched_shot, start='actual held Super+Tab',
                   target=target_before_exit, native_keyboard=keyboard_before_exit, presented=presented)

            for scale in (2, 1.5):
                response = control.request('configure_output', width=640, height=480, scale=scale)
                assert response['status']=='accepted', response
                wait(lambda: state()['outputs'][0]['configuration_id']==response['configuration_id'], 'scaled output applied')
                wait(lambda: shell()['buffer']['width']==round(bottom_dock_width(state(), 640)*scale) and shell()['buffer']['height']==round(state().get('dock_bottom_thickness', 88)*scale), 'native scaled Dock buffer')
                start('applications')
                choose(lambda entry: entry['application']==application)
                shot = capture_dock(f'switcher-{scale}x.png')
                chosen = confirm()
                input_to(0 if chosen['window']==window(0)['id'] else 1)
                record('scaled Shell uses native buffers and real mouse confirmation', scale=scale, buffer=shell()['buffer'], screenshot=shot)

            start('applications')
            generation, selected = switcher()['generation'], switcher()['selected']
            response = control.request('configure_output', width=640, height=480, scale=2)
            assert response['status']=='accepted', response
            wait(lambda: state()['outputs'][0]['configuration_id']==response['configuration_id'] and shell()['buffer']['width']==2*bottom_dock_width(state(), 640), 'open switcher follows scale')
            assert switcher()['generation']==generation and switcher()['selected']==selected
            cancel()
            record('an open preview follows an output scale change without replacing its round or selection')

            click('launcher')
            wait(lambda: diagnostic()['catalog_popup_visible'] and shell()['popup_count']>0, 'original native launcher popup')
            ev('key', 'ctrl+a')
            ev('type', '--clearmodifiers', 'Luma Notes')
            wait(lambda: diagnostic()['catalog_query']=='Luma Notes', 'actual launcher search input')
            ev('key', 'Escape')
            wait(lambda: not diagnostic()['catalog_popup_visible'] and shell()['popup_count']==0, 'launcher Escape closes popup')
            view = wait(synced_ui, 'normal Dock geometry')
            row = next(item['geometry'] for item in view['dock_buttons'] if item['application']==application)
            area = view['dock_area']
            left, right = max(row['x'],area['x']), min(row['x']+row['width'],area['x']+area['width'])
            assert right-left>8
            dock, scale = shell(), state()['outputs'][0]['scale']
            ev('mousemove', round((dock['x']+(left+right)/2)*scale), round((dock['y']+row['y']+row['height']/2)*scale), 'click', 3)
            # A passive name hint can be another xdg_popup on this Dock.
            # Require the actual two-window menu to own native keyboard focus.
            roots = next(a for a in state()['applications'] if a['id'] == application)['mapped_window_ids']
            assert len(roots) == 2
            def menu_ready():
                return any(m['visible'] and m['native_focused'] and m['opening']
                           and [item['window'] for item in m['items']] == list(map(str, roots))
                           and m['items'][0]['focused'] for m in ui()['window_menus'])
            wait(menu_ready, 'first row of original Dock window menu has focus')
            menu_target = roots[1]
            ev('key', 'Down', 'Return')
            wait(lambda: active() == menu_target and not any(m['visible'] for m in ui()['window_menus']),
                 'Dock selects the second root and closes the menu')
            # A hint may reopen under the stationary pointer after selection.
            assert not control.request('metrics')['pointer_grabbed']
            ev('mousemove', 0, 0)
            wait(lambda: shell()['popup_count'] == 0, 'no Dock popup survives pointer exit')
            input_to(0 if menu_target == window(0)['id'] else 1)
            assert active() == menu_target
            assert not control.request('metrics')['pointer_grabbed']
            record('original Launcher search and Dock native window-menu selection work after nonactivating Shell clicks')
            if args.overflow:
                for n in range(6):
                    identity = f'org.luma.Preview{n}'
                    extras.append(launch_fifo_fixture(control, session, run, ev,
                        desktop_id=identity+'.desktop', name=f'Gallery {n}', argv=[binary], app_ids=[identity],
                        environment={'LUMA_MODAL_PROTOCOL_APP_ID': identity,
                                     'LUMA_MODAL_PROTOCOL_LOG': str(run/f'gallery-{n}.json')}))
                original = active()
                ev('keydown', 'Super_L', 'key', 'Tab')
                wait(centered_preview, 'centered overlay on the resized output')
                entries = switcher()['entries']
                assert len(entries) == 9, entries
                seen = []
                for step in range(len(entries)+1):
                    view = wait(synced_ui, 'selection reaches Shell')
                    index = view['position'] - 1
                    assert active() == original and view['name'] == entries[index]['name']
                    seen.append(index)
                    if index in (0, 4, 8):
                        capture_dock(f'overflow-{index}.png', hover=True)
                    if step < len(entries):
                        ev('key', 'Tab')
                        wait(lambda: switcher()['selected'] == entries[(index+1)%len(entries)]['id'],
                             'advance one application across the strip')
                assert len(set(seen)) == 9 and seen[0] == seen[-1], seen
                for target in (0, len(entries)-1):
                    ev('keydown', 'Shift_L', 'key', 'Tab', 'keyup', 'Shift_L')
                    wait(lambda: switcher()['selected'] == entries[target]['id'] and synced_ui(),
                         'reverse across the first application')
                response = control.request('configure_output', width=1280, height=800, scale=1)
                assert response['status'] == 'accepted', response
                wait(lambda: state()['outputs'][0]['configuration_id'] == response['configuration_id']
                     and centered_preview(), 'the open preview recenters on the larger desktop')
                def all_icons():
                    image = capture(session['display'], session['xauthority'], None, session['host_window'])
                    if image.size != (1280, 800):
                        return None
                    # Nine 77px tiles now fit. The first and last tiles are
                    # both present, with the last one still selected.
                    for slot in range(9):
                        x = 640 + (slot-4)*77
                        icon = image.crop((x-24, 354, x+24, 402)).convert('L')
                        lo, hi = icon.getextrema()
                        if hi-lo < 60:
                            return None
                    if image.getpixel((948, 352))[:3] == selection:
                        return image
                frame = wait(all_icons, 'nine distinct painted tiles with the final selection')
                frame.save(run/'all-apps.png')
                # These two names share a base colour. Sample the upper reflections
                # above the letters so different text cannot satisfy the check.
                def reflection(name):
                    slot = next(i for i, entry in enumerate(entries) if entry['name'] == name)
                    x = 640 + (slot-4)*77
                    return frame.crop((x-18, 368, x-8, 375)).convert('RGB').resize((1, 1)).getpixel((0, 0))
                blue, violet = reflection('Gallery 0'), reflection('Gallery 2')
                assert max(abs(a-b) for a, b in zip(blue, violet)) > 30, (blue, violet)
                assert switcher()['selected'] == entries[-1]['id'] and active() == original
                ev('key', 'Escape', 'keyup', 'Super_L')
                wait(lambda: not switcher()['active'] and active() == original, 'cancel returns to original app')
                record('nine applications wrap without transferring keyboard focus', positions=seen)
            result['final_state'] = state()
            result['final_ui'] = ui()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
                result['failure_ui'] = json.loads((run/'shell-state.json').read_text())
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as capture_error:
                result['capture_error'] = str(capture_error)
    finally:
        for extra in extras:
            if extra.poll() is None:
                extra.terminate()
            extra.wait(timeout=10)
            extra.close()
        if fixture:
            if fixture.poll() is None:
                fixture.terminate()
            fixture.wait(timeout=10)
            fixture.close()
        current = json.loads((run/'session.json').read_text()) if session else None
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=30)
            (run/'supervisor.log').write_bytes(stdout+stderr)
        if current:
            pids = [value for key,value in current.items() if key.endswith('_pid') and isinstance(value,int)]
            pids += current.get('remote_pids', []) + ([fixture.pid] if fixture else [])
            result['cleanup_details'] = dict(runtime_removed=not Path(current['runtime']).exists(),
                                             remaining_pids=[pid for pid in pids if Path(f'/proc/{pid}').exists()])
            result['cleanup'] = result['cleanup_details']['runtime_removed'] and not result['cleanup_details']['remaining_pids']
        result['source_sha256_after'] = {str(path.relative_to(ROOT)): sha(path) for path in sources}
        result['sources_unchanged'] = result['source_sha256']==result['source_sha256_after']
        if build.exists() and result.get('cleanup'):
            shutil.rmtree(build)
        result['passed'] = result.get('passed',False) and result.get('cleanup',False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True, mode=0o700)
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
        print(run,flush=True)
    if not result['passed']:
        raise SystemExit(result.get('error','Switcher verification or cleanup failed'))


if __name__ == '__main__':
    main()
