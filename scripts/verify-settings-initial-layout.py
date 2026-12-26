#!/usr/bin/env python3
"""Exercise Settings startup with and without a work-area snapshot."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import DesktopTarget, record_bundle_seal, source_digests, verification_root, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'
DESKTOP_ID = APP_ID + '.desktop'
FIXTURE_DESKTOP_ID = 'org.luma.SettingsFirstFrameProbe.desktop'


def traced_entry(path):
    # Only the delayed probe runs this code. The ordinary launch stays on
    # the product's own desktop entry. Write once, after its event loop exits.
    return f"""
import json, os, time
import main as settings

timestamps = dict()
def stamp(name):
    if name not in timestamps:
        timestamps[name] = dict(monotonic_ns=time.monotonic_ns(), process_ns=time.process_time_ns())

show = settings.show_window_with_work_area
def traced_show(window, *args, **kwargs):
    stamp('qml_root_created')
    once = settings.Qt.ConnectionType.SingleShotConnection
    window.visibleChanged.connect(lambda visible: stamp('shown') if visible else None, once)
    window.frameSwapped.connect(lambda: stamp('frame_swapped_callback'), once)
    return show(window, *args, **kwargs)

record = Displays.record
def traced_record(self):
    if self.ui.get('sections_open'):
        stamp('drawer_open')
    if self.ui.get('section') == 'appearance':
        stamp('appearance_open')
    if self.output.get('work_area'):
        stamp('work_area_available')
    return record(self)

settings.show_window_with_work_area = traced_show
Displays.record = traced_record
stamp('main')
code = main()
Path({str(path)!r}).write_text(json.dumps(dict(pid=os.getpid(), timestamps=timestamps)))
raise SystemExit(code)
"""


def delay_settings_connection(run, hold, product, *, trace=False):
    wrapper = run/'settings-layout-fixture.py'
    wrapper.write_text(f"""
from pathlib import Path
import sys

sys.path.insert(0, {str(product/'settings')!r})
from main import Displays, QTimer, main

hold = Path({str(hold)!r})
original_connect = Displays.connect

def connect(self):
    if not hold.exists():
        if hasattr(self, '_layout_fixture'):
            self._layout_fixture.stop()
        original_connect(self)
        return
    if not hasattr(self, '_layout_fixture'):
        hold.with_suffix('.observed').touch()
        self._layout_fixture = QTimer(self)
        self._layout_fixture.timeout.connect(self.connect)
        self._layout_fixture.start(10)

Displays.connect = connect
{traced_entry(run/'settings-startup.json') if trace else 'raise SystemExit(main())'}
""")
    data = run/'data'
    entry = data/'applications'/DESKTOP_ID
    argv = read_entry(DESKTOP_ID, entry, {}).argv({})
    argv[argv.index(str(product/'settings/main.py'))] = str(wrapper)
    # Keep the real entry available for the connected first-frame check.
    install_fixture_entry(data, FIXTURE_DESKTOP_ID, 'System Settings first-frame probe', argv,
                          visible=True, app_ids=[APP_ID])


def finish_startup_trace(run, result):
    # Reuse the Launcher's original before_enter marker. The external waits
    # bound when a state was first observed, not when it actually changed.
    rows = [json.loads(line) for line in (run/'launcher-input.jsonl').read_text().splitlines()]
    assert result['fallback']['pid'] != result['observed']['pid']
    for label, entry in (('fallback', FIXTURE_DESKTOP_ID), ('observed', DESKTOP_ID)):
        assert result[label]['launch_desktop_id'] == entry
        stamps = result['startup_ns'][label]
        enter, = [row['monotonic_ns'] for row in rows if row['phase'] == 'before_enter'
                  and row['selected'] == result[label]['launch_desktop_id']]
        stamps['before_enter'] = enter
        assert enter <= stamps['mapped'] <= stamps['presented'] <= stamps['close_request'] <= stamps['removed']
    assert result['startup_ns']['fallback']['removed'] <= result['startup_ns']['observed']['before_enter']
    probe = json.loads((run/'settings-startup.json').read_text())
    result['startup_ns']['probe'] = probe
    assert probe['pid'] == result['fallback']['pid']
    stamps = result['startup_ns']['fallback']
    t = {key: value['monotonic_ns'] for key, value in probe['timestamps'].items()}
    assert stamps['before_enter'] <= t['main'] <= t['qml_root_created'] <= t['shown'] <= stamps['drawer_request']
    assert t['qml_root_created'] <= t['frame_swapped_callback'] <= stamps['close_request']
    assert stamps['drawer_request'] <= t['drawer_open'] <= stamps['appearance_request']
    assert stamps['appearance_request'] <= t['appearance_open'] <= stamps['release_work_area']
    assert stamps['release_work_area'] <= t['work_area_available'] <= stamps['recovered'] <= stamps['close_request']


def exercise(desk, remote, result, record, product, *, trace=False):
    if remote:
        reply = remote.configure_output(640, 480, 1.5)
    else:
        reply = desk.control.request('configure_output', width=640, height=480, scale=1.5)
    assert reply['status'] == 'accepted', reply
    output = wait(lambda: o if (o := desk.state()['outputs'][0])['configuration_id'] == reply['configuration_id']
                  and o['pending_configuration_id'] is None and o['presented_configuration_id'] == reply['configuration_id']
                  else None, 'the narrow output is presented')
    area = output['work_area']
    result['work_area'] = area
    hold = desk.run/'settings-layout.hold'
    hold.touch()
    delay_settings_connection(desk.run, hold, product, trace=trace)
    if trace:
        result['startup_ns'] = dict(fallback={}, observed={})

    def stamp(label, phase):
        if trace:
            result['startup_ns'][label][phase] = time.monotonic_ns()

    def view():
        return SESSION['read'](desk.run/'display-settings.json')

    def launched(window):
        return next((row for row in SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
                     if (row['desktop_id'], row['pid']) == (window['launch_desktop_id'], window['pid'])), None)

    def shown(label, width, height, desktop_id):
        mapped = desk.open_app('System Settings', APP_ID, desktop_id=desktop_id)
        stamp(label, 'mapped')
        wait(lambda: mapped['id'] in desk.control.request('metrics')['presented_windows'],
             'the original Settings buffer is presented')
        stamp(label, 'presented')
        observed = desk.window(APP_ID)
        assert (observed['id'], observed['pid']) == (mapped['id'], mapped['pid'])
        result[label] = view = {k: observed[k] for k in ('id','pid','x','y','width','height','buffer')}
        view['launch_desktop_id'] = desktop_id
        wait(lambda: launched(view), 'the worker records the actual Settings launch entry')
        assert (observed['width'], observed['height']) == (width, height), result[label]
        assert area['x'] <= observed['x'] and observed['x'] + width <= area['x'] + area['width']
        assert area['y'] <= observed['y'] and observed['y'] + height <= area['y'] + area['height']
        return view

    def close(label, window):
        stamp(label, 'close_request')
        desk.control_click('display-settings.json', APP_ID, 'close')
        wait(lambda: not desk.window(APP_ID), 'the real title-bar Close removes Settings')
        stamp(label, 'removed')
        wait(lambda: (row := launched(window)) and row['exit_code'] == 0,
             'the application worker sees Settings exit normally')

    fallback = shown('fallback', 320, 300, FIXTURE_DESKTOP_ID)
    wait(lambda: hold.with_suffix('.observed').exists() and view().get('model', {}).get('ready') is False,
         'Settings still has no work-area connection')
    record('Settings has a usable compact first frame with its work-area connection withheld')
    stamp('fallback', 'drawer_request')
    desk.control_click('display-settings.json', APP_ID, 'sections_button')
    wait(lambda: view()['ui']['sections_open'], 'the compact Settings sections drawer opens')
    stamp('fallback', 'appearance_request')
    desk.control_click('display-settings.json', APP_ID, 'appearance')
    wait(lambda: view()['ui']['section'] == 'appearance', 'Appearance opens in the same compact Settings window')
    stamp('fallback', 'release_work_area')
    hold.unlink()

    def recovered():
        window = desk.window(APP_ID)
        return (window and (window['id'], window['pid']) == (fallback['id'], fallback['pid'])
                and all(window[key] == area[key] for key in ('x', 'y', 'width', 'height'))
                and not window['layout_pending'] and window['active']
                and view().get('model', {}).get('ready') and view()['ui']['section'] == 'appearance')

    wait(recovered, 'the original Settings restores its work-area size and keeps Appearance open')
    stamp('fallback', 'recovered')
    window = desk.window(APP_ID)
    result['recovered_fallback'] = {key: window[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}
    close('fallback', fallback)
    record('the original Settings fits the late work area with Appearance still open and Close available')

    fitted = shown('observed', area['width'], area['height'], DESKTOP_ID)
    wait(lambda: view().get('model', {}).get('ready'), 'fresh Settings reports the actual output')
    close('observed', fitted)
    record('the normal Settings launch presents the actual work-area dimensions and closes normally')
    if trace:
        finish_startup_trace(desk.run, result)


def output_description(output):
    percent = round(output['scale'] * 100)
    return (f"Logical size {output['width']} by {output['height']} pixels. "
            f"Scale {percent} percent. Rotation {output['rotation']} degrees.")


def exercise_compact(desk, result, record, accessibility=None):
    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width * 2), str(height)], env=desk.env, check=True, timeout=5)
        return wait(lambda: outputs[0] if len(outputs := desk.state()['outputs']) == 2
                    and (outputs[0]['width'], outputs[0]['height']) == (width, height) else None,
                    'the isolated host presents the requested primary size')

    def view():
        return SESSION['read'](desk.run/'display-settings.json')

    def ui():
        return view()['ui']

    def inside(box, bounds):
        return all(bounds[axis] <= box[axis] < box[axis]+box[extent] <= bounds[axis]+bounds[extent]
                   for axis, extent in (('x', 'width'), ('y', 'height')))

    def click(name):
        desk.control_click('display-settings.json', APP_ID, name)

    def open_sections():
        wait(lambda: not ui()['sections_visible'] and desk.window(APP_ID)['active'],
             'Settings is active and the previous drawer is fully closed')
        click('sections_button')
        return wait(lambda: state if (state := ui())['sections_open'] else None, 'the actual sections drawer opens')

    def find(phrase, title, target):
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'the real search field gets focus on the compact page')
        desk.send('type', '--clearmodifiers', '--', phrase)
        wait(lambda: ui()['finder']['names'] and ui()['finder']['names'][0] == title,
             'Settings search ranks the expected target first')
        desk.send('key', 'Return')
        return wait(lambda: state if (state := ui())[target]['focused'] and not state['finder']['visible']
                    and inside(state[target], state['viewport']) else None, 'the original target is focused and scrolled into view')

    geometry = ('x', 'y', 'width', 'height')
    resize(640, 800)
    original = desk.open_app('System Settings', APP_ID)
    wait(lambda: view().get('model', {}).get('ready') and desk.window(APP_ID)['active'], 'Settings loads and has focus')
    original = desk.window(APP_ID)
    area = result['work_area'] = resize(320, 480)['work_area']

    def fits():
        window = desk.window(APP_ID)
        if window:
            result['last_geometry'] = {name: window[name] for name in (*geometry, 'id', 'pid', 'buffer')}
            if not window['layout_pending'] and all(window[key] == area[key] for key in geometry):
                return window

    window = wait(fits, 'the original Settings window fits the 320-pixel primary', 5)
    assert window['id'] == original['id'] and window['pid'] == original['pid']
    result['compact'] = result['last_geometry'].copy()
    record('the same Settings window fits inside the 320-pixel work area')
    client = dict(x=0, y=0, width=window['width'], height=window['height'])
    shown = wait(lambda: state if (state := ui())['compact_width'] and state['viewport']['width'] == window['width']
                 and len(state['display_output_lines']) == 2 and '320 × 480' in state['display_output_lines'][0]
                 else None, 'display summaries and compact layout commit')
    model = view()['model']
    assert (model['output']['width'], model['output']['height'], model['dirty']) == (320, 480, False)
    assert not any(event['event'] == 'queued' for event in view()['events'])
    assert inside(shown['viewport'], client) and inside(shown['sections_button'], client)
    assert inside(shown['finder']['field'], client) and all(inside(box, shown['viewport']) for box in shown['display_output_boxes'])
    assert '256 × 384 · 125%' in shown['display_output_lines'][1]
    result['compact_controls'] = {key: shown[key] for key in ('viewport', 'sections_button', 'display_output_boxes', 'display_output_lines')}
    if not desk.remote:
        shot = desk.run/'compact-display-settings.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['screenshot'] = str(shot.relative_to(ROOT))
    record('both live mode summaries and the search field fit the full-width Displays page')

    arrangement = shown['display_arrangement']
    left, right = arrangement['cells']
    assert arrangement['visible'] and inside(arrangement['bounds'], shown['viewport'])
    assert all(inside(cell['rect'], arrangement['bounds']) for cell in (left, right))
    assert left['label'] == 'Primary' and right['label'] == 'Secondary'
    factor = arrangement['scale']
    assert factor > 0
    for cell, output in zip((left, right), desk.state()['outputs'], strict=True):
        assert cell['name'] == output['name']
        assert abs(cell['rect']['width'] - output['width'] * factor) < 0.5
        assert abs(cell['rect']['height'] - output['height'] * factor) < 0.5
    assert abs(right['rect']['x'] - left['rect']['x'] - left['rect']['width']) < 0.5
    assert abs(right['rect']['y'] - left['rect']['y']) < 0.5
    result['display_arrangement'] = arrangement
    record('the physical Settings window shows both displays at their relative logical positions and sizes')

    events = view()['events']
    if desk.remote:
        assert all(not cell['rect']['focus_policy'] for cell in (left, right))
        desk.click(window, right['rect'])
        assert not ui()['virtual_scale']['focused'] and view()['events'] == events
        record('the remote arrangement is visible and its tiles remain read-only')
    else:
        desk.click(window, right['rect'])
        wait(lambda: ui()['virtual_scale']['focused'] and inside(ui()['virtual_scale'], ui()['viewport']),
             'clicking the secondary tile reveals the right scale control')
        for _ in range(8):
            if ui()['display_arrangement']['cells'][0]['rect']['focused']:
                break
            last = ui()['focus_item']
            desk.send('key', 'Shift+Tab')
            wait(lambda: ui()['focus_item'] != last, 'keyboard focus moves towards the primary tile')
        wait(lambda: ui()['display_arrangement']['cells'][0]['rect']['focused'],
             'the primary display tile is keyboard focusable')
        desk.send('key', 'Return')
        wait(lambda: ui()['virtual_primary_scale']['focused']
             and inside(ui()['virtual_primary_scale'], ui()['viewport']),
             'activating the primary tile reveals the left scale control')
        assert view()['events'] == events
        record('pointer and keyboard shortcuts from the arrangement focus the matching scale controls')

    if accessibility:
        wait(lambda: accessibility.request('retarget', pid=window['pid']), 'the original Settings AT-SPI application')
        names = ('Primary display', 'Secondary display')
        nodes = [accessibility.node(name) for name in names]
        result['arrangement_atspi'] = nodes
        for node, output in zip(nodes, desk.state()['outputs'], strict=True):
            action_names = [action[0].casefold() for action in node.get('actions', [])]
            if desk.remote:
                assert node['role'] in ('image', 'graphic') and not action_names, node
                assert 'focusable' not in node['states'], node
            else:
                assert node['role'] == 'push button' and action_names.count('press') == 1, node
                assert 'focusable' in node['states'], node
            assert node['description'] == output_description(output), node
        if not desk.remote:
            for node, key, label in zip(nodes, ('virtual_primary_scale', 'virtual_scale'), names, strict=True):
                assert accessibility.request('press', path=node['path']) is True
                wait(lambda: ui()[key]['focused'] and inside(ui()[key], ui()['viewport']),
                     f'AT-SPI activates {label} and reveals its scale control')
        assert view()['events'] == events
        record('AT-SPI exposes both output modes and activates only the native scale shortcuts')

    opened = open_sections()
    assert inside(opened['appearance'], opened['sections_viewport'])
    wait(lambda: ui()['displays_navigation']['focused'], 'the active category receives drawer focus')

    def move_section(key, name):
        desk.send('key', key)
        wait(lambda: (state := ui())['section'] == 'displays' and state[name]['focused']
             and inside(state[name], state['sections_viewport']), f'{key} focuses the visible {name} category')

    move_section('End', 'battery_navigation')
    if ui().get('accessibility_available'):
        move_section('Up', 'accessibility_navigation')
    move_section('Up', 'keyboard_navigation')
    move_section('Home', 'displays_navigation')
    move_section('Down', 'appearance')
    desk.send('key', 'space')
    wait(lambda: ui()['section'] == 'appearance' and not ui()['sections_visible'] and ui()['sections_button']['focused'],
         'opening Appearance dismisses the drawer and restores focus')
    record('compact arrow and endpoint navigation scrolls the focused category and opens only on Space')
    find('dark appearance', 'Dark appearance', 'dark')
    assert ui()['scheme'] == 'light'
    record('the compact drawer opens Appearance and search focuses Dark with no preference change')

    open_sections()
    desk.send('key', 'Escape')
    wait(lambda: not ui()['sections_visible'] and ui()['sections_button']['focused'], 'Escape closes the drawer and restores focus')
    open_sections()
    click('displays_navigation')
    wait(lambda: ui()['section'] == 'displays' and not ui()['sections_visible'] and ui()['sections_button']['focused'],
         'the original Displays page reopens through the same drawer')
    record('Escape and category selection both return focus to Sections')

    if desk.remote:
        shown = ui()
        model = view()['model']
        status = shown['display_status']
        assert model['remote'] and not any(model[key] for key in ('can_edit', 'can_edit_virtual_scale', 'can_apply'))
        assert 'display options in your browser' in status['text'] and inside(status['geometry'], shown['viewport'])
        result['remote_status'] = status
        record('remote mode displays the real read-only notice within the compact viewport')
    else:
        def select_scale():
            shown = find('secondary display scale', 'Secondary display scale', 'virtual_scale')
            click('virtual_scale')
            wait(lambda: ui()['virtual_scale_popup'], 'the actual secondary scale list opens')
            desk.send('key', 'Home', 'Return')
            wait(lambda: view()['model']['dirty'] and ui()['reset']['enabled'] and ui()['apply']['enabled'],
                 'selecting the scale edits the draft and enables Reset and Apply')
            return shown['virtual_scale']

        initial = desk.state()['outputs'][1]['scale']
        result['virtual_scale_control'] = select_scale()
        assert desk.state()['outputs'][1]['scale'] == initial
        for name, expected in (('reset', initial), ('apply', 1.0)):
            for _ in range(6):
                if ui()[name]['focused']:
                    break
                previous = ui()['focus_item']
                desk.send('key', 'Tab')
                wait(lambda: ui()['focus_item'] != previous, 'Tab moves to the next control')
            focused = wait(lambda: shown if (shown := ui())[name]['focused']
                           and inside(shown[name], shown['viewport']) else None, f'{name} is focused in the viewport')
            result[name] = focused[name]
            desk.send('key', 'space')
            if name == 'apply':
                confirmation = wait(lambda: state if (state := ui())['confirmation_visible']
                                    and state['revert_display']['focused'] else None,
                                    'the compact display preview opens with focus on Revert')
                assert inside(confirmation['keep_display'], client)
                assert inside(confirmation['revert_display'], client)
                if accessibility:
                    prefix = 'The previous display settings will return in '
                    countdown = wait(lambda: next((node for node in accessibility.snapshot()
                                                   if (node.get('name') or node.get('text') or '').startswith(prefix)
                                                   and 'showing' in node.get('states', [])), None),
                                     'AT-SPI can read the visible display preview countdown')
                    result['confirmation_countdown'] = countdown
                shot = desk.run/'compact-display-confirmation.png'
                capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
                result['confirmation_screenshot'] = str(shot.relative_to(ROOT))
                click('keep_display')
            wait(lambda: not view()['model']['dirty'] and not view()['model']['busy']
                 and not view()['model']['confirming']
                 and desk.state()['outputs'][1]['scale'] == expected, 'the real command finishes at the expected scale')
            if name == 'reset':
                select_scale()
        assert desk.state()['outputs'][0]['work_area'] == area
        record('the compact layout exposes Reset and Apply and changes only the secondary scale')

    open_sections()
    wait(lambda: ui()['displays_navigation']['focused'], 'the selected page receives focus in the drawer')
    desk.send('key', 'Tab')
    wait(lambda: ui()['appearance']['focused'] and ui()['section'] == 'displays',
         'keyboard focus moves to Appearance without changing the selected page')
    resize(640, 800)
    expanded = wait(lambda: w if (w := desk.window(APP_ID)) and not w['layout_pending']
                    and (w['width'], w['height']) == (original['width'], original['height'])
                    and not ui()['compact_width'] and not ui()['sections_visible'] else None,
                    'expansion restores the original Settings size and side navigation')
    assert expanded['id'] == original['id'] and expanded['pid'] == original['pid'] and ui()['section'] == 'displays'
    result['expanded'] = {key: expanded[key] for key in (*geometry, 'id', 'pid', 'buffer')}

    def wide_focus(name, stage):
        def focused():
            state = ui()
            box = state[name]
            result['last_navigation_focus'] = {key: state[key] for key in (
                'section', 'compact_width', 'sections_visible', 'sections_viewport', 'focus_item')}
            result['last_navigation_focus'].update(stage=stage, expected=name, control=box)
            return (not state['compact_width'] and not state['sections_visible']
                    and box['focused'] and inside(box, state['sections_viewport']))

        wait(focused, 'the sidebar focuses ' + name + ' after ' + stage, 4)

    wide_focus('appearance', 'widening with the drawer open')
    assert ui()['section'] == 'displays'
    record('widening transfers the focused, unselected category from the drawer to the sidebar')
    move_section('End', 'battery_navigation')
    move_section('Home', 'displays_navigation')
    move_section('Down', 'appearance')
    record('wide sidebar arrow and endpoint navigation keeps the current page and reveals the original category')
    if accessibility:
        updated = []
        for node, output in zip(nodes, desk.state()['outputs'], strict=True):
            description = output_description(output)

            def reported_mode():
                candidate = accessibility.find(node['name'])
                return candidate if candidate and candidate['description'] == description else None

            current = wait(reported_mode, 'the accessible display text follows the presented geometry')
            assert current['path'] == node['path'] and current['description'] != node['description']
            updated.append(current)
        result['resized_arrangement_atspi'] = updated
        record('the same AT-SPI objects report the new display modes after host expansion')

    resize(320, 480)
    wait(lambda: (state := ui())['compact_width'] and not state['sections_visible']
         and state['sections_button'].get('focused'), 'the Sections button receives focus when the sidebar collapses')
    assert ui()['section'] == 'displays'
    desk.send('key', 'space')
    wait(lambda: (state := ui())['sections_open'] and state['appearance']['focused']
         and inside(state['appearance'], state['sections_viewport']), 'the drawer resumes the same keyboard navigation')
    desk.send('key', 'space')
    wait(lambda: ui()['section'] == 'appearance' and not ui()['sections_visible'] and ui()['sections_button']['focused'],
         'keyboard activation selects the resumed category and restores its narrow entry point')
    record('narrowing a focused sidebar returns to Sections and reopening resumes the original category')

    resize(640, 800)
    wide_focus('appearance', 'widening with the Sections button focused')
    assert ui()['section'] == 'appearance'
    record('widening from the closed Sections button transfers focus to the selected category')

    if 'bundle' not in result:
        state = ui()
        field, sidebar = state['finder']['field'], state['sections_viewport']
        assert sidebar['x'] <= field['x'] and field['x']+field['width'] <= sidebar['x']+sidebar['width']
        assert field['y']+field['height'] <= sidebar['y'], (field, sidebar)
        desk.click(desk.window(APP_ID), field)
        wait(lambda: ui()['finder']['field']['focused'], 'click focuses the search above sidebar categories')
        record('the fixed sidebar search has its own target above the scrollable categories')
    desk.send('key', 'ctrl+f')
    wait(lambda: ui()['finder']['field']['focused'], 'Settings focus moves to the actual search field')
    desk.send('type', '--clearmodifiers', '--', 'display')
    resize(320, 480)
    wait(lambda: (state := ui())['compact_width'] and state['finder']['field']['focused']
         and state['finder']['query'] == 'display', 'narrowing keeps the active search and its query')
    if 'bundle' not in result:
        def search_above_results():
            search = ui()['finder']
            field = search['field']
            return search['rows'] and field['y'] + field['height'] <= search['rows'][0]['box']['y']
        wait(search_above_results, 'compact search stays above its results after moving out of the sidebar')
    resize(640, 800)
    wait(lambda: not ui()['compact_width'] and ui()['finder']['field']['focused']
         and ui()['finder']['query'] == 'display', 'widening keeps focus in the same active search')
    assert desk.window(APP_ID)['id'] == original['id'] and ui()['section'] == 'appearance'
    record('the same focused search and its query survive both layout changes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--compact-primary', action='store_true')
    parser.add_argument('--startup-trace', action='store_true',
                        help='record the existing delayed and ordinary Settings launch checks without extra polls')
    parser.add_argument('--arrangement-atspi', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('Assertions required')
    if args.arrangement_atspi and not args.compact_primary:
        parser.error('--arrangement-atspi requires --compact-primary')
    if args.startup_trace and args.compact_primary:
        parser.error('--startup-trace requires the delayed and ordinary launch checks')
    parent = verification_root(ROOT)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = Path(tempfile.mkdtemp(prefix='settings-initial-layout-', dir=parent))
    print(report, flush=True)
    run = report/'live'
    home = report/'home'
    home.mkdir()
    product_paths = ('settings/main.py', 'settings/Displays.qml', 'settings/DisplayArrangement.qml',
                     'settings/SettingsFinder.qml', 'scripts/output_observer.py', 'scripts/appearance.py',
                     'ui/tokens.json')
    harness_paths = ('scripts/capture.py', 'scripts/verify-settings-initial-layout.py',
                     'scripts/validation.py', 'scripts/validation_remote.py', 'scripts/verify-session-profile.py',
                     'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py')
    target = DesktopTarget(SESSION, args.installed_bundle)
    product, bundle = target.root, target.manifest
    sources = source_digests(ROOT, product, drivers=harness_paths, runtime=product_paths)
    result = dict(passed=False, remote=args.remote_input, compact_primary=args.compact_primary,
                  atspi=args.arrangement_atspi, checks=[], sources=sources)
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        flags = ('--profile', bundle['profile'] if bundle else 'release')
        if not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        if args.compact_primary:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.arrangement_atspi else None
        with target.launch(run, home, None, remote=args.remote_input, demo=False,
                           extra_args=flags, extra_env=environment) as (process, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                accessibility = None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.arrangement_atspi:
                        client = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                        accessibility = client(session, run)
                    if args.compact_primary:
                        exercise_compact(desk, result, record, accessibility)
                    else:
                        exercise(desk, remote, result, record, product, trace=args.startup_trace)
                finally:
                    if accessibility:
                        accessibility.close()
                        result['atspi_exit'] = accessibility.process.returncode
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        if args.arrangement_atspi:
            assert result['atspi_exit'] == 0
        if args.compact_primary:
            launches = SESSION['read'](run/'application-service-state.json')['launches']
            logs = [run/'applications'/row['instance']/'output.log' for row in launches
                    if row['desktop_id'] == DESKTOP_ID and row['pid']]
            assert logs and all(path.is_file() for path in logs)
            warnings = [line for path in logs for line in path.read_text().splitlines()
                        if 'Binding loop detected for property' in line]
            result['binding_warnings'] = warnings
            if not bundle:
                title_warnings = [line for line in warnings if 'WindowTitleBar.qml:' in line and 'property "width"' in line]
                assert not title_warnings, title_warnings
                record('the window heading changes layout without a width binding loop')
            draft_warnings = [line for line in warnings if 'property "displayState"' in line]
            assert not draft_warnings, draft_warnings
            record('host resizing synchronizes the display draft without a displayState binding loop')
            confirmation_warnings = [line for line in warnings
                                     if 'QML Dialog: Binding loop detected for property "implicitHeight"' in line
                                     and 'Displays.qml:' in line]
            assert not confirmation_warnings, confirmation_warnings
            record('the display confirmation dialog measures its height without a binding loop')
        result['sources_unchanged'] = sources == source_digests(
            ROOT, product, drivers=harness_paths, runtime=product_paths)
        assert result['sources_unchanged']
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
