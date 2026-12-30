#!/usr/bin/env python3
"""Exercise Files startup and navigation when the work-area snapshot is delayed."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
from struct import iter_unpack
import subprocess
import tempfile
import time
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from profile_record import write_private_json
from releasectl import Releases
from validation import wait
from validation_orca import OrcaSpeech, capture_speech, private_audio
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
SESSION = APPLICATION['helpers']
APP_ID, DESKTOP_ID = APPLICATION['FILES'], APPLICATION['FILES_ID']
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']


def delay_files_connection(run, hold, product):
    wrapper = run/'files-layout-fixture.py'
    wrapper.write_text(f"""
from pathlib import Path
import sys

sys.path.insert(0, {str(product/'files')!r})
from main import OutputObserver, main

hold = Path({str(hold)!r})
original_connect = OutputObserver.connect
original_update = OutputObserver.update_areas

def connect(self):
    if hold.exists():
        hold.with_suffix('.observed').touch()
        self.retry.start(10)
        return
    self.retry.setInterval(1000)
    original_connect(self)

def update_areas(self, outputs):
    original_update(self, outputs)
    if self.workAreas:
        hold.with_suffix('.ready').touch()

OutputObserver.connect = connect
OutputObserver.update_areas = update_areas
raise SystemExit(main())
""")
    data = run/'data'
    argv = read_entry(DESKTOP_ID, data/'applications'/DESKTOP_ID, {}).argv({})
    argv[argv.index(str(product/'files/main.py'))] = str(wrapper)
    install_fixture_entry(data, DESKTOP_ID, 'Files', argv, visible=True, app_ids=[APP_ID])


def exercise(desk, remote, folder, result, product):
    def configure(width, height, scale):
        reply = (remote.configure_output(width, height, scale) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=scale))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the configured output is presented')

    output = configure(1120, 760, 1.25)
    area = result['wide_work_area'] = output['work_area']
    hold = desk.run/'files-layout.hold'
    delay_files_connection(desk.run, hold, product)

    def shown(label, width, height):
        window = desk.open_app('Files', APP_ID)
        wait(lambda: window['id'] in desk.control.request('metrics')['presented_windows'],
             'the Files buffer is presented')
        window = desk.window(APP_ID)
        result[label] = {key: window[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}
        assert (window['width'], window['height']) == (width, height), result[label]
        assert area['x'] <= window['x'] <= area['x'] + area['width'] - width
        assert area['y'] <= window['y'] <= area['y'] + area['height'] - height
        result['checks'].append(label)
        return window

    def close(window):
        button = wait(lambda: APPLICATION['files_state'](desk.run).get('ui', {}).get('chrome', {}).get('close'),
                      'Files title-bar Close')
        desk.click(window, button)
        wait(lambda: not desk.window(APP_ID), 'real Close withdraws Files')
        wait(lambda: any(row.get('pid') == window['pid'] and row.get('exit_code') == 0
                         for row in APPLICATION['service'](desk.run).get('launches', [])),
             'the Files worker exits normally')

    hold.touch()
    first = shown('wide_first_buffer_without_work_area', 940, min(620, area['height']))
    assert hold.with_suffix('.observed').exists()
    assert not hold.with_suffix('.ready').exists()
    APPLICATION['navigate'](desk, folder)
    APPLICATION['expect_tabs'](desk.run, [folder], 0)
    hold.unlink()
    wait(hold.with_suffix('.ready').exists, 'the original Files observer receives the work area')
    def restored():
        window = desk.window(APP_ID)
        if window:
            result['after_late_work_area'] = {key: window[key] for key in
                                             ('id', 'pid', 'active', 'x', 'y', 'width', 'height', 'buffer')}
        return (window and (window['id'], window['pid']) == (first['id'], first['pid'])
                and (window['width'], window['height']) == (first['width'], first['height'])
                and window['active'] and not window['layout_pending']
                and (window['x'], window['y']) == (first['x'], first['y']))

    wait(restored, 'late work-area information keeps the size of the already fitted Files window')
    APPLICATION['expect_tabs'](desk.run, [folder], 0)
    close(desk.window(APP_ID))
    result['checks'].append('late_work_area_preserves_the_fitted_wide_window_folder_and_focus')

    output = configure(640, 480, 1.5)
    area = result['work_area'] = output['work_area']
    hold.with_suffix('.ready').unlink()
    hold.touch()
    resized = shown('narrow_first_buffer_without_work_area', area['width'], area['height'])
    assert not hold.with_suffix('.ready').exists()

    def right_handle():
        frame = APPLICATION['files_state'](desk.run).get('ui', {}).get('resizeFrame')
        if frame and (frame['width'], frame['height']) == (area['width'], area['height']):
            handle = next(item for item in frame['handles'] if item['name'] == 'right')
            return frame['origin'], handle

    origin, handle = wait(right_handle, 'the compact Files right resize handle is mapped')
    scale = output['scale']
    x = round((resized['x'] - resized['geometry_offset']['x'] + origin['x'] + handle['x'] + handle['w']/2)*scale)
    y = round((resized['y'] - resized['geometry_offset']['y'] + origin['y'] + handle['y'] + handle['h']/2)*scale)

    def manual_window():
        window = desk.window(APP_ID)
        if window and (window['id'], window['pid']) == (resized['id'], resized['pid']):
            result['manual_resize_observed'] = {key: window[key] for key in ('width', 'height', 'buffer', 'layout_pending')}
            if (window['width'], window['height']) == (area['width'] - 48, area['height']):
                return window

    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        wait(lambda: desk.control.request('metrics').get('pointer_resize_window') == resized['id'],
             'the compositor installs the resize grab on the original Files window')
        desk.send('mousemove', x - round(48*scale), y)
        wait(manual_window, 'the Files window presents the requested size while the edge is held')
    finally:
        desk.send('mouseup', 1)

    def manual_size():
        window = manual_window()
        if window and not window['layout_pending'] and not desk.control.request('metrics')['pointer_grabbed']:
            return window

    wait(manual_size, 'Files presents the manually resized fallback')
    hold.unlink()
    wait(hold.with_suffix('.ready').exists, 'the manually resized Files receives the work area')
    APPLICATION['navigate'](desk, folder)
    APPLICATION['expect_tabs'](desk.run, [folder], 0)
    assert manual_size()
    window = desk.window(APP_ID)
    result['manual_size_after_late_work_area'] = {key: window[key] for key in ('id', 'pid', 'width', 'height', 'buffer')}
    result['checks'].append('late_work_area_preserves_the_manual_resize_on_the_narrow_output')
    configure(1120, 760, 1.25)
    moved = wait(manual_size, 'enlarging the output preserves the manually chosen window size')
    result['manual_size_after_output_expands'] = {key: moved[key] for key in ('id', 'pid', 'width', 'height')}
    close(moved)
    result['checks'].append('growing_the_output_preserves_the_manual_size')

    output = configure(640, 480, 1.5)
    area = result['work_area'] = output['work_area']
    ready_window = shown('fitted_with_work_area', area['width'], area['height'])
    expanded = configure(1120, 760, 1.25)['work_area']

    def restored_preferred_size():
        window = desk.window(APP_ID)
        if window and window['id'] == ready_window['id']:
            result['after_output_expands'] = {key: window[key] for key in ('id', 'pid', 'width', 'height', 'buffer')}
            if ((window['width'], window['height']) == (940, min(620, expanded['height']))
                    and not window['layout_pending']):
                return window

    restored_window = wait(restored_preferred_size, 'the initial preferred Files size returns on the larger output')
    close(restored_window)
    result['checks'].append('the preferred Files size returns after opening on a small output')
    result['checks'].append('close_in_fitted_window')


def exercise_address_submission(desk, window, initial, destination, result):
    probe_dir = desk.run/'address-atspi'
    probe_dir.mkdir()
    actor = Accessibility(desk.session, probe_dir)
    try:
        wait(lambda: actor.request('retarget', pid=window['pid']), 'the original Files AT-SPI application')

        def submit(address, target):
            desk.send('key', 'ctrl+l')
            field = actor.node('Folder path', 'text', focused=True)
            typed = actor.request('events')
            typed_after = typed[-1]['sequence'] if typed else 0
            desk.send('type', '--clearmodifiers', '--', address)

            def carets(after):
                return [event for event in actor.request('events', after=after)
                        if event['sender'] == field['service'] and event['path'] == field['path']
                        and event['member'] == 'TextCaretMoved']

            def final_typed_caret():
                events = carets(typed_after)
                return events if events and events[-1]['args'][1] == len(address) else None

            wait(lambda: actor.request('node', path=field['path']).get('text') == address,
                 'the address is fully visible to AT-SPI')
            typing = wait(final_typed_caret, 'the registry receives the final caret position during address entry')
            before = typing[-1]['sequence']
            desk.send('key', 'Return')
            listing = actor.node('Files in this folder', 'list', focused=True)
            wait(lambda: (state := APPLICATION['files_state'](desk.run))['path'] == str(target)
                 and not state['busy'], 'the original Files window opens the requested folder')
            assert actor.request('node', path=field['path'])['text'] == str(target)
            events = actor.request('events', after=before)
            assert any(event['sender'] == listing['service'] and event['path'] == listing['path']
                       and event['member'] == 'StateChanged' and event['args'][:2] == ['focused', 1]
                       for event in events), events
            caption = f'{target.name} — Files'
            chrome_names = [f'Close {caption}', f'Minimize {caption}', f'Enter fullscreen — {caption}']
            chrome = {name: actor.node(name, 'push button')['path'] for name in chrome_names}
            name_changes = [(event['path'], event['args'][3]) for event in events
                            if event['sender'] == listing['service'] and event['member'] == 'PropertyChange'
                            and event['args'][0] == 'accessible-name' and event['args'][3] in chrome]
            assert sorted(name_changes) == sorted((path, name) for name, path in chrome.items()), name_changes
            decoration_names = [(event['path'], event['args'][3]) for event in events
                                if event['sender'] == listing['service'] and event['member'] == 'PropertyChange'
                                and event['args'][0] == 'accessible-name' and event['args'][3] in ('↗', '0 B')]
            state_sources = {event['path'] for event in events
                             if event['sender'] == listing['service'] and event['member'] == 'StateChanged'
                             and event['args'][0] in ('enabled', 'sensitive')}
            closed_actions = [node['name'] for path in sorted(state_sources)
                              if (node := actor.request('node', path=path)).get('role') == 'menu item'
                              and node.get('name') in ('Copy Files', 'Cut Files')]
            row = dict(address=address, target=str(target), typed_caret_events=len(typing),
                       submitted_carets=[event['args'][1] for event in carets(before)],
                       chrome_name_changes=name_changes, row_decoration_names=decoration_names,
                       closed_action_state_sources=closed_actions)
            result.setdefault('address_submissions', []).append(row)
            assert not decoration_names, decoration_names
            assert not closed_actions, closed_actions
            return row['submitted_carets']

        canonical = submit(str(destination), destination)
        assert not canonical, canonical
        relative = submit('..', initial)
        assert relative == [len(str(initial))], relative
        desk.send('key', 'ctrl+l')
        actor.node('Folder path', 'text', focused=True)
        desk.send('type', '--clearmodifiers', '--', 'unsubmitted-draft')
        wait(lambda: APPLICATION['files_state'](desk.run)['ui']['addressText'] == 'unsubmitted-draft',
             'the original window has an unsubmitted draft')
        desk.send('key', 'Escape')
        actor.node('Files in this folder', 'list', focused=True)
        state = APPLICATION['files_state'](desk.run)
        assert state['path'] == state['ui']['addressText'] == str(initial), state
        result['checks'].append('the address caret reports only its committed position and Escape restores the current folder')
        result['checks'].append('changing folders announces each title-bar button name once')
        entry = next(row for row in state['rows'] if row['name'] == 'file-00.txt')
        name = f"{entry['name']}, {entry['type_label']}, {entry['size_label']}"
        item = actor.node(name, 'list item')
        assert item['description'] == 'Modified ' + entry['modified_label'], item
        assert not item['children'], item
        result['file_row_accessibility'] = item
        result['checks'].append('the file row exposes its metadata once without separate names from decorations')
        result['checks'].append('closed Actions entries do not emit availability changes during folder loading')
    finally:
        actor.close()


def exercise_compact_primary(desk, folder, tokens, result, orca, cleanup):
    cold_reader = orca if result['orca_from_start'] else None

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        return wait(lambda: outputs[0] if len(outputs := desk.state()['outputs']) == 2
                    and (outputs[0]['width'], outputs[0]['height']) == (width//2, height) else None,
                    'the isolated host presents the requested primary size')

    def files():
        return APPLICATION['files_state'](desk.run)

    def navigate(path):
        pause = result['address_pause_ms']
        if not result['home_relative_addresses'] and not pause:
            APPLICATION['navigate'](desk, path)
            return
        address = '~/' + path.relative_to(folder.parent).as_posix() if result['home_relative_addresses'] else str(path)
        desk.send('key', 'ctrl+l')
        if pause:
            for character in address:
                desk.send('type', '--clearmodifiers', '--', character)
                time.sleep(pause / 1000)
        else:
            desk.send('type', '--clearmodifiers', '--', address)
        wait(lambda: files()['ui']['addressText'] == address, 'typed folder address')
        desk.send('key', 'Return')

    def at(path):
        state = files()
        return state if not state.get('busy', True) and state['path'] == str(path) else None

    def window_fits(area):
        window = desk.window(APP_ID)
        if not window:
            return None
        result['last_geometry'] = {name: window[name] for name in ('x', 'y', 'width', 'height', 'id', 'pid', 'buffer')}
        if all(area[axis] <= window[axis] and window[axis]+window[extent] <= area[axis]+area[extent]
               for axis, extent in (('x','width'),('y','height'))):
            return window

    for index in range(24):
        (folder/f'file-{index:02}.txt').touch()
    preview_text = 'Luma Files compact preview'
    (folder/'file-23.txt').write_text(preview_text+'\n')
    destination = folder/'zz-inspected'
    destination.mkdir()
    resize(1280, 800)
    speech_mark = cold_reader.checkpoint() if cold_reader else None
    original = desk.open_app('Files', APP_ID)
    wait(lambda: desk.window(APP_ID)['active'], 'the original Files receives actual keyboard focus')
    if cold_reader:
        result['files_window_speech'] = cold_reader.hear(speech_mark, folder.parent.name + ' — Files', timeout=12)
    navigate(folder)
    wait(lambda: at(folder), 'Files displays the original fixture')
    original = desk.window(APP_ID)
    primary = resize(640, 480)
    area = result['work_area'] = primary['work_area']
    window = wait(lambda: window_fits(area), 'the original Files window fits the 320-pixel primary area', 5)
    assert window['id'] == original['id'] and window['pid'] == original['pid']
    result['compact'] = result['last_geometry'].copy()
    result['checks'].append('the same Files window fits fully on the 320-pixel primary')

    def ui():
        return files()['ui']

    def inside(box, parent):
        return (parent['x'] <= box['x'] < box['x']+box['width'] <= parent['x']+parent['width']
                and parent['y'] <= box['y'] < box['y']+box['height'] <= parent['y']+parent['height'])

    def compact_ui():
        view = ui()
        frame = dict(x=0, y=0, width=window['width'], height=window['height'])
        keys = ('address', 'listing', 'tabs', 'compactPlacesButton', 'compactActionsButton', 'queueButton')
        if (view.get('compactWidth') and all(inside(view[key], frame) for key in keys)
                and view['listing']['width'] >= 288 and view['listing']['height'] >= 2*view['rowHeight']):
            return view

    view = wait(compact_ui, 'Files controls and at least two complete rows fit inside its compact frame')
    result['compact_controls'] = {key: view[key] for key in
                                  ('address', 'listing', 'tabs', 'compactPlacesButton', 'compactActionsButton', 'queueButton')}
    result['checks'].append('the path, full-width list, tabs and compact controls lie inside the client')
    if result['address_submit_events']:
        exercise_address_submission(desk, window, folder, destination, result)

    desk.send('key', 'End')
    selected = wait(lambda: (row if (row := at(folder)) and row['selected'] == len(row['rows'])-1 else None),
                    'keyboard moves to the final file row')
    name = selected['rows'][-1]['name']

    def selected_row():
        view = ui()
        return next((item for item in view['visibleRows'] if item['name'] == name
                     and inside(item['geometry'], view['listing'])), None)

    result['final_row'] = wait(selected_row, 'the final selected file scrolls fully into view')
    result['checks'].append('the real keyboard selection scrolls the last file into the visible list')
    if not desk.remote:
        shot = desk.run/'compact-files.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['screenshot'] = str(shot.relative_to(ROOT))

    desk.send('key', 'space')
    wait(lambda: ui().get('previewOpened') and ui().get('previewTextPrefix', '').startswith(preview_text),
         'Quick Preview shows the original selected file')
    desk.send('key', 'Escape')
    wait(lambda: not ui().get('previewVisible') and ui()['listingFocused'], 'closing Quick Preview returns to the selected list')
    result['checks'].append('Quick Preview reads the original file and returns focus on the compact output')

    def toolbar_focus(control):
        desk.send('key', 'ctrl+l')
        wait(lambda: ui()['address']['focused'], 'the address field has keyboard focus')
        steps = [('Refresh', lambda view: view['refresh']['focused'])]
        if ui().get('nameFilterButton'):
            steps.append(('Filter folder names', lambda view: view['nameFilterButton']['focused']))
        steps.extend((
            ('the active tab', lambda view: any(tab['geometry']['focused'] for tab in view['tabTargets'])),
            ('New tab', lambda view: view['newTab']['focused']),
            ('Close tab', lambda view: view['closeTab']['focused']),
            ('Places', lambda view: view['compactPlacesButton']['focused']),
        ))
        if control == 'compactActionsButton':
            steps.append(('Actions', lambda view: view['compactActionsButton']['focused']))
        for label, focused in steps:
            desk.send('key', 'Tab')
            wait(lambda: focused(ui()), f'Tab reaches {label}')

    speech_mark = cold_reader.checkpoint() if cold_reader else None
    toolbar_focus('compactPlacesButton')
    if cold_reader:
        try:
            result['places_button_speech'] = cold_reader.hear(speech_mark, 'Places', timeout=12)
        except (AssertionError, RuntimeError) as error:
            failure = result['places_button_speech_failure'] = dict(
                error=str(error), synthesis=cold_reader.synthesis_events_since(speech_mark, 'Places'))
            # Inspect focus only after the speech wait, so the extra client cannot affect the outcome.
            try:
                probe_dir = desk.run/'places-before-open-atspi'
                probe_dir.mkdir()
                actor = Accessibility(desk.session, probe_dir)
                try:
                    wait(lambda: actor.request('retarget', pid=window['pid']), 'the original Files AT-SPI application')
                    failure['focused_button'] = actor.node('Places', 'push button', focused=True)
                finally:
                    actor.close()
            except (AssertionError, OSError, RuntimeError) as focus_error:
                failure['focus_error'] = str(focus_error)
            raise
        speech_mark = cold_reader.checkpoint()

    def places_entry():
        view = ui()
        return {key: view[key] for key in ('compactPlacesButton', 'compactPlacesOpen', 'compactActionsOpen',
                                          'favoriteToggle', 'focusItem', 'listingFocused', 'previewVisible')}

    result['places_entry_before_space'] = places_entry()
    desk.send('key', 'space')
    try:
        wait(lambda: ui()['compactPlacesOpen'] and ui()['favoriteToggle']['focused'],
             'Space opens Places and focuses the star')
    finally:
        result['places_entry_after_space'] = places_entry()
    if cold_reader:
        result['places_star_speech'] = cold_reader.hear(speech_mark, 'Add current folder to favorites', timeout=12)

    def focused_place(index):
        view = ui()
        return next((item for item in view['visiblePlaces'] if item['index'] == index
                     and item['geometry']['focused'] and inside(item['geometry'], view['places'])), None)

    def appearances():
        preference = desk.run/'config/luma/appearance.json'
        for scheme, high in (('light', False), ('dark', False), ('dark', True), ('light', True), ('light', False)):
            write_private_json(preference, dict(version=1, scheme=scheme, high_contrast=high))
            yield f'{scheme}-high' if high else scheme, tokens['highContrastColors' if high else 'colors'][scheme]

    def label_pixels(frame, window, box):
        offset = window['geometry_offset']
        x = round(window['x'] - offset['x'] + box['x'])
        y = round(window['y'] - offset['y'] + box['y'])
        region = frame.crop((x + 4, y + 2, x + min(round(box['width']) - 4, 116), y + round(box['height']) - 2))
        return list(iter_unpack('BBB', region.tobytes()))

    def check_place_status(actor, layout):
        disabled_path = folder.parent/'Desktop'
        read_only_path = folder.parent/'Downloads'
        expected = {'disabled': (disabled_path, 'Desktop, unavailable location', 'disabled'),
                    'read_only': (read_only_path, 'Downloads, read-only location', 'text')}
        samples = result.setdefault('place_status', {})[layout] = {}
        result.setdefault('place_status_observed_nodes', {})[layout] = [
            node for node in actor.snapshot() if node.get('role') == 'list item'
            and node.get('name', '').startswith(('Desktop', 'Downloads')) and 'showing' in node['states']]
        for theme, colors in appearances():
            def painted():
                view = ui()
                rows = {row['path']: row['geometry'] for row in view['visiblePlaces']
                        if inside(row['geometry'], view['places'])}
                if not all(str(path) in rows for path, _, _ in expected.values()):
                    return None
                current = desk.window(APP_ID)
                assert current['id'] == original['id']
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                measured = samples[theme] = {}
                for status, (path, _, role) in expected.items():
                    box = rows[str(path)]
                    assert box['enabled'] == (status == 'read_only')
                    pixels = label_pixels(frame, current, box)
                    foreground = tuple(bytes.fromhex(colors[role][1:]))
                    opposite = tuple(bytes.fromhex(colors['text' if role == 'disabled' else 'disabled'][1:]))
                    measured[status] = dict(foreground=pixels.count(foreground), opposite=pixels.count(opposite))
                if (measured['disabled']['foreground'] >= 3 and measured['disabled']['opposite'] == 0
                        and measured['read_only']['foreground'] >= 3):
                    if not desk.remote and theme == 'light':
                        preview = desk.run/f'places-status-{layout}.png'
                        frame.save(preview)
                        result.setdefault('place_status_screenshots', {})[layout] = str(preview.relative_to(ROOT))
                    return measured

            wait(painted, f'{layout} Places paints unavailable Desktop and readable Downloads in {theme}', 5)
        for status, (_, name, _) in expected.items():
            node = actor.node(name, 'list item')
            assert ('enabled' in node['states']) == (status == 'read_only'), node
            result.setdefault('place_status_accessible', {}).setdefault(layout, {})[status] = node
        result['checks'].append(f'{layout} Places distinguishes unavailable and read-only locations in pixels and AT-SPI')

    locations = files()['places']
    disabled = next(item for item in locations if item['path'] == str(folder.parent/'Desktop'))
    assert not disabled['available'], disabled
    options = [(index, item) for index, item in enumerate(locations) if item['available']]
    downloads_index = next(index for index, item in options if item['path'] == str(folder.parent/'Downloads'))
    def tab_drawer(key, focused, label):
        desk.send('key', key)

        def reached():
            view = ui()
            result['places_last_tab'] = dict(key=key, target=label, drawer_open=view['compactPlacesOpen'],
                                             focus=view['focusItem'], listing=view['listingFocused'])
            return view['compactPlacesOpen'] and focused()

        wait(reached, f'{key} reaches {label} inside Places', 5)
        result.setdefault('places_tab_navigation', []).append(result['places_last_tab'])

    tab_drawer('shift+Tab', lambda: focused_place(options[-1][0]), 'the last available location from the star')
    if not desk.remote:
        screenshot = desk.run/'places-backtab.png'
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
        result['places_backtab_screenshot'] = str(screenshot.relative_to(ROOT))
    tab_drawer('Tab', lambda: ui()['favoriteToggle']['focused'], 'the star from the last available location')
    tab_drawer('Tab', lambda: focused_place(options[0][0]), 'the first location')
    tab_drawer('Tab', lambda: focused_place(options[1][0]), 'the next location beyond the unavailable Desktop')
    tab_drawer('shift+Tab', lambda: focused_place(options[0][0]), 'the first location before the unavailable Desktop')
    tab_drawer('shift+Tab', lambda: ui()['favoriteToggle']['focused'], 'the star from the first location')
    result['checks'].append('Places without Favorites cycles in both directions and skips the unavailable location')
    desk.send('key', 'Tab')
    wait(lambda: focused_place(options[0][0]), 'Tab reaches the first available Locations row')
    desk.send('key', 'End')
    wait(lambda: focused_place(options[-1][0]), 'End focuses and reveals the final available location')
    desk.send('key', 'Up')
    wait(lambda: focused_place(options[-2][0]), 'Up focuses the previous available location')
    desk.send('key', 'Home')
    wait(lambda: focused_place(options[0][0]), 'Home returns keyboard focus to the first location')
    speech_mark = cold_reader.checkpoint() if cold_reader else None
    for index, _ in options[1:]:
        desk.send('key', 'Down')
        wait(lambda: focused_place(index), 'Down focuses the next available location')
        if index == downloads_index:
            break
    actor = Accessibility(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=window['pid']), 'the actual Files AT-SPI application is registered')
        result['places_focus'] = actor.node('Downloads, read-only location', focused=True)
        if cold_reader:
            result['places_downloads_speech'] = cold_reader.hear(speech_mark, 'Downloads, read-only location', timeout=12)
            result['checks'].append('Orca announces Places, the favorite control and the read-only Downloads location')
        check_place_status(actor, 'compact')
    finally:
        actor.close()
    result['checks'].append('keyboard navigation reveals Locations rows and AT-SPI sees the Downloads focus')
    desk.send('key', 'Return')
    wait(lambda: (state := at(folder.parent/'Downloads')) and state['read_only']
         and not ui().get('compactPlacesOpen') and ui()['listingFocused'],
         'Return browses the read-only location and restores file list focus')
    result['checks'].append('Return opens the keyboard-selected location in the original file window')

    desk.send('key', 'ctrl+d')
    wait(lambda: files()['current_favorite'], 'the actual keyboard adds Downloads to Favorites')
    navigate(folder)
    wait(lambda: at(folder) and ui()['listingFocused'], 'Documents is ready to become a second favorite')
    desk.send('key', 'ctrl+d')
    favorites = [str(folder.parent/'Downloads'), str(folder)]
    wait(lambda: [row['path'] for row in files()['favorites']] == favorites, 'both private folders are saved')
    navigate(folder.parent/'Downloads')
    wait(lambda: at(folder.parent/'Downloads') and ui()['listingFocused'], 'the original Downloads is active again')
    desk.click(window, ui()['compactPlacesButton'])
    wait(lambda: ui()['compactPlacesOpen'] and ui()['favoriteToggle']['focused'],
         'Places enters the sidebar with two favorites present')

    def focused_favorite(folder, control):
        return any(row['path'] == folder and row[control]['focused'] for row in ui()['favoriteRows'])

    for favorite in favorites:
        desk.send('key', 'Tab')
        wait(lambda: focused_favorite(favorite, 'open'), 'Tab reaches the saved folder')
        desk.send('key', 'Tab')
        wait(lambda: focused_favorite(favorite, 'remove'), 'Tab reaches Remove favorite')
    desk.send('key', 'Tab')
    wait(lambda: focused_place(options[0][0]), 'Tab leaves Favorites and enters Locations')
    desk.send('key', 'shift+Tab')
    wait(lambda: focused_favorite(favorites[-1], 'remove'), 'Shift+Tab returns to the last favorite')
    desk.send('key', 'Tab')
    wait(lambda: focused_place(options[0][0]), 'Tab returns to the first location')
    desk.send('key', 'End')
    wait(lambda: focused_place(options[-1][0]), 'the final location has focus with Favorites present')
    tab_drawer('Tab', lambda: ui()['favoriteToggle']['focused'], 'the enabled star when Favorites exist')
    tab_drawer('shift+Tab', lambda: focused_place(options[-1][0]), 'the last location when Favorites exist')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['compactPlacesOpen'] and ui()['listingFocused'] and at(folder.parent/'Downloads'),
         'leaving the drawer preserves the saved folder and file list focus')
    assert files()['current_favorite']
    result['checks'].append('the same Tab path goes from Favorites to Locations without changing the saved folder')

    missing = folder/'not-present'
    navigate(missing)
    wait(lambda: (state := at(missing)) and state['error'] and not ui()['favoriteToggle']['enabled'],
         'an unreadable folder leaves the favorite button unavailable')
    desk.click(window, ui()['compactPlacesButton'])
    wait(lambda: ui()['compactPlacesOpen'] and focused_place(options[0][0]),
         'Places focuses the first available row when the star is disabled')
    tab_drawer('shift+Tab', lambda: focused_favorite(favorites[-1], 'remove'),
               'the last favorite from the first location with the star disabled')
    desk.send('key', 'Tab', 'key', 'End')
    wait(lambda: focused_place(options[-1][0]), 'the last location is reachable with the star disabled')
    tab_drawer('Tab', lambda: focused_favorite(favorites[0], 'open'), 'the first favorite with the star disabled')
    tab_drawer('shift+Tab', lambda: focused_place(options[-1][0]), 'the last location from the first favorite')
    desk.send('key', 'Home')
    wait(lambda: focused_place(options[0][0]), 'Home returns to the first location without closing the drawer')
    tab_drawer('shift+Tab', lambda: focused_favorite(favorites[-1], 'remove'),
               'the last Remove favorite control before editing Favorites')
    desk.send('key', 'Return')
    wait(lambda: [row['path'] for row in files()['favorites']] == favorites[:1]
         and ui()['compactPlacesOpen'] and focused_favorite(favorites[0], 'open') and at(missing),
         'removing a favorite preserves the drawer, remaining favorite focus and original folder error')
    result['checks'].append('removing a favorite with the star disabled moves focus to the remaining favorite in Places')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['compactPlacesOpen'] and ui()['listingFocused'] and at(missing),
         'Escape closes Places and returns to the original listing without changing folders')
    result['checks'].append('a disabled star falls back to an available location and Escape preserves the current folder')

    def locate_from_popup(name, target=None):
        field = 'compactPlacesOpen' if name == 'Places' else 'compactActionsOpen'
        original_state = files()
        assert original_state['ui'][field]
        before = original_state['path'], original_state['selected_rows']
        desk.send('key', 'ctrl+l')

        def address_ready():
            view = ui()
            observed = dict(places=view['compactPlacesOpen'], actions=view['compactActionsOpen'],
                            address_focused=view['address']['focused'], file_list_focused=view['listingFocused'])
            result.setdefault('locate_popup', {})[name] = observed
            return observed['address_focused'] and not (observed['places'] or observed['actions'])

        wait(address_ready, f'Ctrl+L closes {name} and focuses the address', 5)
        if not desk.remote and name == 'Actions':
            screenshot = desk.run/'address-after-actions.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            result['locate_popup_screenshot'] = str(screenshot.relative_to(ROOT))
        replacement = target.name if target else 'draft folder'
        desk.send('type', '--clearmodifiers', '--', replacement)
        wait(lambda: ui()['addressText'] == replacement, 'typing replaces the original selected address')
        assert (files()['path'], files()['selected_rows']) == before
        if target:
            desk.send('key', 'Return')
            wait(lambda: at(target) and ui()['listingFocused'], 'Enter browses the address from the original menu')
            assert desk.window(APP_ID)['id'] == original['id']
            result['checks'].append(f'Ctrl+L leaves {name} for the selected address and Enter opens the typed folder')
            return
        desk.send('key', 'Escape')
        wait(lambda: ui()['listingFocused'] and ui()['addressText'] == before[0],
             'Escape discards the draft and focuses the original list')
        assert not ui()[field]
        final = files()
        assert (final['path'], final['selected_rows']) == before and desk.window(APP_ID)['id'] == original['id']
        result['checks'].append(f'Ctrl+L leaves {name} for the selected address and Escape preserves path and selection')

    desk.click(window, view['compactPlacesButton'])
    wait(lambda: ui()['compactPlacesOpen'] and focused_place(options[0][0]),
         'Places is ready before the address shortcut')
    locate_from_popup('Places')

    desk.click(window, view['compactPlacesButton'])
    wait(lambda: ui().get('compactPlacesOpen'), 'the real Places drawer opens')
    home = wait(lambda: next((item for item in ui()['visiblePlaces'] if item['path'] == str(folder.parent)), None),
                'Home is available in the original side pane')
    desk.click(window, home['geometry'])
    wait(lambda: at(folder.parent) and not ui().get('compactPlacesOpen') and ui()['listingFocused'],
         'choosing Home closes the drawer and restores list focus')
    navigate(destination)
    wait(lambda: at(destination) and ui()['listingFocused'], 'Ctrl+L and Enter navigate from the compact address')
    result['checks'].append('Places and the address field navigate the original file window')

    toolbar_focus('compactActionsButton')
    desk.send('key', 'space')
    wait(lambda: ui()['compactActionsOpen'], 'Space opens the compact Actions menu')

    def focused_action(name):
        return next((row for row in ui()['compactActions'] if row['name'] == name and row['geometry']['focused']
                     and row['geometry']['enabled'] and row['inView']), None)

    # Terminal integration adds a command after New Window when available.
    terminal = any(row['name'] == 'openFolderInTerminal' and row['geometry']['enabled']
                   for row in ui()['compactActions'])
    last_action = 'openFolderInTerminal' if terminal else 'newWindowTask'

    def check_action_colors(enabled):
        state = 'enabled' if enabled else 'disabled'
        samples = result.setdefault('actions_colors', {})[state] = {}
        for name, colors in appearances():
            expected = tuple(bytes.fromhex(colors['text' if enabled else 'disabled'][1:]))
            alternate = tuple(bytes.fromhex(colors['disabled' if enabled else 'text'][1:]))
            # FileActionMenu paints the panel token behind unselected rows.
            background = tuple(bytes.fromhex(colors['panel'][1:]))

            def painted():
                view = ui()
                if not view['compactActionsOpen']:
                    return None
                action = next((row for row in view['compactActions'] if row['name'] == 'renameTask'), None)
                if not action or not action['inView'] or action['geometry']['enabled'] != enabled:
                    return None
                current = desk.window(APP_ID)
                assert current['id'] == original['id']
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                pixels = label_pixels(frame, current, action['geometry'])
                sample = samples[name] = dict(foreground=expected, background=background,
                                              expected_pixels=pixels.count(expected),
                                              alternate_pixels=pixels.count(alternate),
                                              background_pixels=pixels.count(background))
                if sample['expected_pixels'] >= 3 and sample['alternate_pixels'] == 0 and sample['background_pixels'] >= 50:
                    if not desk.remote and name == 'light':
                        screenshot = desk.run/f'compact-actions-{state}.png'
                        frame.save(screenshot)
                        sample['screenshot'] = str(screenshot.relative_to(ROOT))
                    return sample

            wait(painted, f'{state} Rename uses its {name} label color in the original menu', 5)
        result['checks'].append(f'Rename is visibly {state} across light, dark and high contrast appearances')

    actor = Accessibility(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=window['pid']), 'the original Files AT-SPI application is available')
        actor.node('New Folder…', focused=True)
        desk.send('key', 'End')
        if terminal:
            result['terminal_end_focus'] = actor.node('Open Current Folder in Terminal', focused=True)
            wait(lambda: focused_action(last_action), 'End reveals the terminal command')
            desk.send('key', 'Up')
        result['actions_end_focus'] = actor.node('New Window', focused=True)
        result['actions_end_geometry'] = wait(lambda: focused_action('newWindowTask'),
                                              'New Window is visible in the viewport')
        if not desk.remote:
            screenshot = desk.run/'compact-actions-keyboard.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            result['actions_screenshot'] = str(screenshot.relative_to(ROOT))
        check_action_colors(False)
        desk.send('key', 'Up')
        result['actions_view_mode_focus'] = actor.node('Show as Icons', focused=True)
        wait(lambda: focused_action('filesViewMode'), 'Up reveals the available view choice')
        desk.send('key', 'Up')
        wait(lambda: focused_action('taskHistory'), 'Up from the view choice reaches History')
        desk.send('key', 'Home')
        result['actions_home_focus'] = actor.node('New Folder…', focused=True)
        wait(lambda: focused_action('newFolderTask'), 'Home reveals the first command in the viewport')
        desk.send('key', 'Down')
        wait(lambda: focused_action('openTrash'), 'Down skips disabled file commands to reveal Open Trash')
        actor.node('Open Trash…', focused=True)
        desk.send('key', 'Down')
        wait(lambda: focused_action('taskHistory'), 'Down skips disabled Undo and the separator to reach History')
        desk.send('key', 'Home')
        wait(lambda: focused_action('newFolderTask'), 'the first available command is focused again')
    finally:
        actor.close()
    result['checks'].append('Home and End focus the first and final enabled compact Actions in AT-SPI')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['compactActionsOpen'] and ui()['compactActionsButton']['focused'] and at(destination),
         'Escape closes Actions and returns to its original button')
    result['checks'].append('Escape restores the original Actions button and preserves the original folder')
    desk.send('key', 'space')
    wait(lambda: ui()['compactActionsOpen'] and focused_action('newFolderTask'),
         'the original button reopens Actions at the first available command')
    desk.send('key', 'Return')
    wait(lambda: ui()['operationVisible'] and ui()['operationKind'] == 'mkdir' and ui()['destination']['focused'],
         'the genuine New Folder dialog receives its named input')
    desk.send('type', '--clearmodifiers', '--', 'Compact folder')
    desk.send('key', 'Return')
    created = destination/'Compact folder'
    wait(lambda: created.is_dir() and not files()['task_busy'], 'the original file worker creates the new directory')
    result['checks'].append('the compact Actions menu can create a real folder')

    desk.click(window, ui()['queueButton'])
    wait(lambda: ui()['queueVisible'], 'the actual file queue opens at the compact width')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['queueVisible'], 'the queue withdraws from the original window')
    result['checks'].append('the file task queue remains reachable at the compact width')

    navigate(destination)
    wait(lambda: at(destination) and ui()['listingFocused'], 'file list is ready before the Actions resize')
    desk.send('key', 'End')
    selected = wait(lambda: state if (state := at(destination)) and state['selected_rows'] else None,
                    'the original folder is selected before the Actions resize')['selected_rows']
    toolbar_focus('compactActionsButton')
    desk.send('key', 'space')
    wait(lambda: ui()['compactActionsOpen'], 'the real Actions menu is open during expansion')
    desk.send('key', 'End')
    wait(lambda: focused_action(last_action), 'the last command is focused before expansion')
    locate_from_popup('Actions', created)
    navigate(destination)
    wait(lambda: at(destination) and ui()['listingFocused'], 'the address can return to the original folder')
    desk.send('key', 'End')
    wait(lambda: (state := at(destination)) and state['selected_rows'] == selected,
         'the original selection is restored before resizing')
    toolbar_focus('compactActionsButton')
    desk.send('key', 'space')
    wait(lambda: ui()['compactActionsOpen'], 'Actions reopens after leaving the draft address')
    desk.send('key', 'End')
    wait(lambda: focused_action(last_action), 'the reopened menu reaches the last command')
    check_action_colors(True)
    resize(1280, 800)
    wait(lambda: not ui()['compactWidth'] and not ui()['compactActionsOpen'] and ui()['listingFocused'],
         'expansion closes Actions and returns keyboard focus to the main file list')
    assert at(destination)['selected_rows'] == selected
    assert desk.window(APP_ID)['id'] == original['id']
    result['checks'].append('expanding with Actions open restores the original list selection and focus')
    primary = resize(640, 480)
    window = wait(lambda: window_fits(primary['work_area']) and ui()['compactWidth'] and desk.window(APP_ID),
                  'the same Files window returns to its compact size')

    actor = None
    if result['places_focus_events']:
        probe_dir = desk.run/'places-focus-events'
        probe_dir.mkdir()
        actor = Accessibility(desk.session, probe_dir)
        cleanup.callback(actor.close)
        application = wait(lambda: actor.request('retarget', pid=window['pid']), 'the Files AT-SPI application')

        def state_events(after=0):
            return [event for event in actor.request('events', after=after)
                    if event['sender'] == application['service'] and event['member'] == 'StateChanged']

        def focused_first_favorite():
            events = [event for event in state_events() if event['args'][0] == 'focused']
            if events and events[-1]['args'][1]:
                item = actor.request('node', path=events[-1]['path'])
                if item.get('name') == f'Open favorite {Path(favorites[0]).name}':
                    return events[-1]

    toolbar_focus('compactPlacesButton')
    desk.send('key', 'space')
    wait(lambda: ui()['compactPlacesOpen'] and ui()['favoriteToggle']['focused'],
         'the Places drawer opens from its keyboard button')
    desk.send('key', 'Tab')
    wait(lambda: focused_favorite(favorites[0], 'open'), 'the first saved folder is focused during the next resize')
    compact_frame = dict(x=0, y=0, width=window['width'], height=window['height'])
    result['places_before_expansion'] = ui()['places']
    if result['places_focus_events']:
        favorite_focus = wait(focused_first_favorite, 'AT-SPI receives focus on the first saved folder')
    if orca:
        if 'orca_startup' not in result:
            result['orca_startup'] = orca.start(key_echo=False)
        speech_mark = orca.checkpoint()
        # Use the wall clock shared with the private D-Bus monitor.
        result['places_expand_requested_ns'] = time.time_ns()
    primary = resize(1280, 800)

    def expanded():
        restored = window_fits(primary['work_area'])
        if not restored or (restored['width'], restored['height']) != (original['width'], original['height']):
            return None
        view = ui()
        result['places_after_expansion'] = {key: view[key] for key in ('compactWidth', 'compactPlacesOpen', 'places',
                                                                      'listing', 'listingFocused', 'focusItem')}
        frame = dict(x=0, y=0, width=restored['width'], height=restored['height'])
        places = view['places']
        # The drawer can be closing while its sidebar is still over the list.
        if (not view['compactWidth'] and not view['compactPlacesOpen'] and inside(places, frame)
                and places['x'] + places['width'] <= view['listing']['x']):
            return restored

    restored = wait(expanded, 'the same Files window and wide toolbar return after expansion')
    assert restored['id'] == original['id'] and restored['pid'] == original['pid']
    assert at(destination)['selected_rows'] == selected
    result['expanded'] = result['last_geometry'].copy()
    result['checks'].append('expansion restores the original size, wide layout and selected folder')
    assert inside(result['places_before_expansion'], compact_frame), result['places_before_expansion']
    wide = result['places_after_expansion']
    assert wide['places']['x'] + wide['places']['width'] <= wide['listing']['x'], wide
    result['checks'].append('Places fits the compact drawer and returns to the left of the wide file list')
    wait(lambda: ui()['listingFocused'], 'expansion with Places open returns keyboard focus to the original file list')
    # Let Orca handle the focus event before a second client traverses the tree.
    speech_error = None
    if orca:
        try:
            result['expanded_list_speech'] = orca.hear(speech_mark, 'Files in this folder', timeout=12)
        except (AssertionError, RuntimeError) as error:
            speech_error = error
            result['expanded_list_speech_error'] = str(error)
            result['expanded_list_synthesis'] = orca.synthesis_events_since(speech_mark, 'Files in this folder')
        else:
            result['checks'].append('Orca announces the file list after the drawer closes on expansion')
        finally:
            result['expanded_list_speech_observation_end_ns'] = time.time_ns()
            result['expanded_list_utterances'] = list(orca.utterances_since(speech_mark))

    if not actor:
        probe_dir = desk.run/'places-atspi'
        probe_dir.mkdir()
        actor = Accessibility(desk.session, probe_dir)
        cleanup.callback(actor.close)
        wait(lambda: actor.request('retarget', pid=window['pid']), 'the original Files AT-SPI application is available')
    result['expanded_list_focus'] = actor.node('Files in this folder', 'list', focused=True)
    check_place_status(actor, 'wide')
    if result['places_focus_events']:
        events = state_events(after=favorite_focus['sequence'])
        changes = result['places_expansion_focus_events'] = [
            dict(path=event['path'], name=actor.request('node', path=event['path']).get('name'),
                 focused=bool(event['args'][1])) for event in events if event['args'][0] == 'focused'
        ]
        listing = result['expanded_list_focus']
        destinations = {listing['path']}
        destinations.update(path for service, path in listing['children'] if service == listing['service'])
        assert len(changes) == 2 and changes[0]['path'] == favorite_focus['path'] and not changes[0]['focused'], changes
        assert changes[1]['focused'] and changes[1]['path'] in destinations, changes
        result['checks'].append('AT-SPI focus moves directly from the saved folder to the file list')
        showing = [event for event in events if event['args'][0] == 'showing']
        result['places_expansion_showing_events'] = len(showing)
        favorite_changes = result['places_expansion_favorite_visibility'] = [
            bool(event['args'][1]) for event in showing if event['path'] == favorite_focus['path']
        ]
        favorite = actor.request('node', path=favorite_focus['path'])
        assert not favorite_changes and {'showing', 'visible'} <= set(favorite.get('states', [])), (favorite_changes, favorite)
        result['checks'].append('the same saved folder stays visible to AT-SPI as Places docks')
    if not desk.remote:
        screenshot = desk.run/'places-expanded.png'
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
        result['expanded_screenshot'] = str(screenshot.relative_to(ROOT))
    desk.send('key', 'ctrl+Down')
    wait(lambda: at(created) and ui()['listingFocused'], 'Ctrl+Down after expansion opens the originally selected folder')
    result['checks'].append('expanding with Places open restores keyboard focus and opens the original selection with Ctrl+Down')
    if speech_error is not None:
        raise speech_error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--compact-primary', action='store_true')
    parser.add_argument('--places-orca-runtime', type=Path, help='verify spoken file-list focus after Places expansion')
    parser.add_argument('--orca-pulse', action='store_true', help='capture speech through an isolated PulseAudio server')
    parser.add_argument('--orca-from-start', action='store_true', help='run the entire keyboard flow with Orca already active')
    parser.add_argument('--home-relative-addresses', action='store_true', help='type addresses with ~/ in the compact flow')
    parser.add_argument('--address-pause-ms', type=int, default=0,
                        help='add a pause after each typed address character in the compact flow')
    parser.add_argument('--address-submit-events', action='store_true', help='check AT-SPI caret events at address submission')
    parser.add_argument('--places-focus-events', action='store_true', help='check AT-SPI focus events when Places closes on expansion')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.places_orca_runtime and not args.compact_primary:
        parser.error('--places-orca-runtime requires --compact-primary')
    if args.orca_from_start and not args.places_orca_runtime:
        parser.error('--orca-from-start requires --places-orca-runtime')
    if args.orca_pulse and not args.places_orca_runtime:
        parser.error('--orca-pulse requires --places-orca-runtime')
    if args.home_relative_addresses and not args.compact_primary:
        parser.error('--home-relative-addresses requires --compact-primary')
    if args.address_pause_ms < 0 or (args.address_pause_ms and not args.compact_primary):
        parser.error('--address-pause-ms must be nonnegative and requires --compact-primary when set')
    if args.address_submit_events and not args.compact_primary:
        parser.error('--address-submit-events requires --compact-primary')
    if args.places_focus_events and (not args.compact_primary or args.places_orca_runtime):
        parser.error('--places-focus-events requires --compact-primary without Orca')
    report = Path(tempfile.mkdtemp(prefix='files-initial-layout-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    run, home = report/'live', report/'home'
    folder = home/'Documents'
    folder.mkdir(parents=True)
    if args.compact_primary:
        (home/'Downloads').mkdir(mode=0o555)
        (home/'Desktop').mkdir(mode=0o000)
    paths = ('files/main.py', 'files/Files.qml', 'files/FolderAddress.qml', 'scripts/output_observer.py', 'ui/tokens.json')
    result = dict(passed=False, remote=args.remote_input, compact_primary=args.compact_primary,
                  orca_audio='pulse' if args.orca_pulse else 'alsa' if args.places_orca_runtime else None,
                  orca_from_start=args.orca_from_start, home_relative_addresses=args.home_relative_addresses,
                  address_pause_ms=args.address_pause_ms, address_submit_events=args.address_submit_events,
                  places_focus_events=args.places_focus_events, checks=[])
    try:
        product, bundle, launch = ROOT, None, SESSION.launch
        if args.installed_bundle:
            product, bundle, launch = SESSION.installed_launch(*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['sources'] = {path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in paths}
        verifier = Path(__file__).resolve()
        for path in (verifier, ROOT/'scripts/capture.py', ROOT/'scripts/validation_orca.py'):
            result['sources'][str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
        profile = bundle['profile'] if bundle else 'release'
        flags = ('--profile', profile)
        if args.compact_primary:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        if not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        with launch(run, home, None, remote=args.remote_input, demo=False, extra_args=flags,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.compact_primary else None) as (process, session):
            result['core'] = session['compositor_build']
            if bundle:
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert core == product/'target'/profile/'luma-compositor', core
            with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                if remote:
                    cleanup.callback(remote.close, control)
                desk = SESSION.Desktop(run, session, control, remote)
                orca = None
                if args.places_orca_runtime:
                    audio = cleanup.enter_context(private_audio(run/'private-speech-audio.log')) if args.orca_pulse else None
                    orca = OrcaSpeech(args.places_orca_runtime, session, run,
                                      pulse=audio.client_environment() if audio else None)
                    if audio:
                        orca.directory.mkdir()
                        cleanup.enter_context(capture_speech(audio, orca.pcm))
                    result['orca_runtime'] = str(args.places_orca_runtime)

                    def close_orca():
                        wake = None if args.orca_pulse else lambda: desk.send('key', 'Shift_L')
                        result['orca_cleanup'] = orca.close(wake=wake)
                        result['orca_exit_code'] = orca.reader.returncode if orca.reader else None
                        result['speech_dispatcher_exit_code'] = orca.dispatcher.returncode if orca.dispatcher else None

                    cleanup.callback(close_orca)
                    if args.orca_from_start:
                        result['orca_startup'] = orca.start(key_echo=False, debug=False)
                if args.compact_primary:
                    tokens = json.loads((product/'ui/tokens.json').read_text())
                    exercise_compact_primary(desk, folder, tokens, result, orca, cleanup)
                else:
                    exercise(desk, remote, folder, result, product)
        assert process.returncode == 0
        if bundle:
            store, name = args.installed_bundle
            result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, bundle)
            assert result['sealed_after_run']
        if args.places_orca_runtime:
            assert result['orca_cleanup']
        if args.orca_pulse:
            assert result['orca_exit_code'] == result['speech_dispatcher_exit_code'] == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        if args.compact_primary:
            (home/'Desktop').chmod(0o700)
            (home/'Downloads').chmod(0o700)
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
