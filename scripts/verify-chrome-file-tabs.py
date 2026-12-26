#!/usr/bin/env python3
"""Open HTML tabs in system Chrome on Wayland and preview a duplicate download in Files."""
import argparse
from html import escape
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from urllib.parse import quote, unquote, urlsplit
import math
import os
import signal
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time

from application_model import process_start
from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from validation import wait
from validation_files import invoke_file_action
from validation_dock import activate_window_menu
from validation_remote import RemoteInput, ViewerInput

fixture = runpy.run_path(str(Path(__file__).with_name('verify-chromium-document-recovery.py')))
helpers = fixture['helpers']
chrome = Path('/usr/bin/google-chrome')
RICH_FOLDER = '资料 & Notes 📂 %2F'
DOWNLOADS = 'Received files 中文 #1'
TEXT = 'Official Chrome · 下载内容'


def download_case(numbered, reopen=False):
    # A literal plus and percent escape must survive the browser-to-portal
    # URI round trip. The numbered sibling is a different, older download.
    stem = 'Luma 下载 #1 + %2F' if numbered else 'Luma 下载 #1'
    extension = '.html' if reopen else '.txt'
    name = stem + extension
    existing = {name: 'Existing file · 保留'}
    if numbered:
        existing[stem + ' (1)' + extension] = 'Previous download · 上次下载'
    content = '<meta charset="utf-8"><title>Downloaded | 新文件</title>' + TEXT if reopen else TEXT
    return name, existing, f'{stem} ({len(existing)}){extension}', content


@contextmanager
def paused_reveal(desk, offset):
    # Pause only the newly registered portal child, never the original
    # Files instance. A pidfd keeps resume tied to the same process.
    def registered():
        with (desk.run/'application-authority.jsonl').open('rb') as stream:
            stream.seek(offset)
            for line in stream:
                if not line.endswith(b'\n'):
                    break
                entry = json.loads(line)
                if (entry['command'] == 'worker_register_portal_instance'
                        and entry['request']['desktop_id'] == 'org.luma.Files.desktop'
                        and entry['reply'].get('registered')):
                    return entry['request']

    registration = wait(registered, 'new Files portal instance')
    pid = registration['pid']
    fd = os.pidfd_open(pid)
    try:
        if process_start(pid) != registration['start_ticks']:
            raise AssertionError('Portal process identity changed')
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        try:
            yield pid
        finally:
            signal.pidfd_send_signal(fd, signal.SIGCONT)
    finally:
        os.close(fd)


def exercise(desk, home, report, video_session=None, viewer=None, link=None, mouse_exit=False):
    download_name, existing, saved_name, content = download_case(report['numbered_download'], report['reopen_download'])
    files = desk.open_app('Files', fixture['recovery'].FILES)
    if report.get('show_download'):
        # Existing document helpers use the default state filename. The
        # Downloads watcher must not overwrite the reveal window's state.
        (desk.run/'files-state.json').symlink_to(f"files-state-{files['pid']}.json")

    def focused(title, *, count=1, expected=None):
        def match():
            windows = [w for w in desk.control.state()['state']['windows']
                       if w['mapped'] and w['app_id'] == 'google-chrome']
            report['last_windows'] = [{k: w[k] for k in ('id', 'pid', 'title', 'active', 'backend')}
                                      for w in windows]
            if len(windows) == count:
                return next((w for w in windows if w['active'] and w['title'].removesuffix(' - Google Chrome') == title), None)
        window = wait(match, 'foreground Chrome tab ' + title, 20)
        assert window['backend'] == 'wayland'
        assert Path(f"/proc/{window['pid']}/exe").resolve() == Path('/opt/google/chrome/chrome').resolve(strict=True)
        identity = [window['id'], window['pid']]
        if expected is None:
            expected = report.setdefault('window_pid', identity)
        assert expected == identity, (expected, identity)
        report['steps'].append(window['title'])

    def select_pair(names):
        activate_window_menu(desk.control, desk.run, files['id'], desk.send)
        def selection():
            current = fixture['recovery'].files_state(desk.run)
            return [current['rows'][i]['name'] for i in current['selected_rows']]

        def first_row():
            ui = fixture['recovery'].files_state(desk.run).get('ui', {})
            return next((row['geometry'] for row in ui.get('visibleRows', []) if row['name'] == names[0]), None)

        first = wait(first_row, 'the first HTML file is visible')
        desk.click(desk.window(fixture['recovery'].FILES), first)
        wait(lambda: selection() == names[:1], 'select the first HTML document')
        desk.send('key', 'shift+Down')
        wait(lambda: selection() == names, 'both files are selected together in list order')

    def open_pair(names, titles):
        select_pair(names)
        desk.send('key', 'Return')
        wait(lambda: any(w['mapped'] and w['active'] and w['app_id'] == 'google-chrome'
                         and w['title'].removesuffix(' - Google Chrome') in titles
                         for w in desk.control.state()['state']['windows']), 'Chrome receives the multi-file selection', 20)

    if report['cold_open']:
        profile = home.parent/'profile/config/luma-chromium'
        assert not (profile/'SingletonLock').is_symlink() and not (profile/'Default/Preferences').exists()
        assert not any(w['app_id'] == 'google-chrome' for w in desk.control.state()['state']['windows'])
        assert not any(row['desktop_id'] == 'org.luma.Chromium.desktop'
                       for row in helpers.read(desk.run/'application-launches.json'))
        open_pair([name for name, _, _ in report['pages']], ('Alpha', 'Beta | ready'))

    for index, (name, title, key) in enumerate(report['pages'], 1):
        if report['cold_open']:
            desk.send('key', f'ctrl+{index}')
        else:
            fixture['documents'].launch_from_files(desk, files, home/name)
        focused('Beta | ready' if title == 'Beta' else title)
        desk.send('key', key)
        focused(title + ' | ' + key)

    if report['cold_open']:
        pid = report['window_pid'][1]
        launches = [row for row in helpers.read(desk.run/'application-launches.json')
                    if row['desktop_id'] == 'org.luma.Chromium.desktop']
        assert len(launches) == 1 and launches[0]['pid'] == pid, launches
        report['cold_launch'] = launches[0]
        desk.send('key', 'ctrl+Tab')
        focused('Alpha | a')
        desk.send('key', 'ctrl+Tab')
        focused('Beta | b')
        report['steps'].append('One cold launch opens exactly both selected documents and keeps their edits')

    if report['nested_scroll'] or report['drag_text']:
        from capture import capture
        from PIL import ImageChops

        def magenta_target():
            shot = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            red, green, blue = shot.convert('RGB').split()
            mask = ImageChops.subtract(ImageChops.darker(red, blue), green).point(lambda v: 255 if v > 230 else 0)
            if mask.histogram()[255] > 10000:
                return mask.getbbox()

    if report['nested_scroll']:
        x1, y1, x2, y2 = wait(magenta_target, 'Chrome paints the nested scroll area')
        point = report['scroll_point'] = [(x1+x2)//2, (y1+y2)//2]
        desk.send('mousemove', *point)
        for button, edge in [(5, 'bottom'), (4, 'top'), (5, 'bottom')]:
            desk.send('click', button)
            focused('Beta | scroll ' + edge)
        desk.send('click', 1)
        focused('Beta | scrolled click')
        desk.send('key', 'k')
        focused('Beta | bk')
        desk.send('key', 'BackSpace')
        focused('Beta | b')
        report['steps'].append('Wheel reverses inside the page and the revealed button accepts a click')

    if report['drag_text']:
        # The line is exactly ten monospace cells wide. Leave the first
        # and last two characters unselected to rule out whole-line copy.
        x1, y1, x2, y2 = wait(magenta_target, 'Chrome paints the selectable text')
        y = (y1+y2)//2
        start, middle, end = [round(x1 + (x2-x1)*n/10) for n in (2, 5, 8)]
        report['drag_points'] = [[start, y], [end, y]]
        desk.send('mousemove', start, y, 'mousedown', 1, 'mousemove', middle, y,
                  'mousemove', end, y, 'mouseup', 1)
        focused('Beta | selected Luma42')
        before = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+c')
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > before,
             'Chrome publishes the dragged substring')
        desk.send('key', 'ctrl+1')
        focused('Alpha | a')
        desk.send('key', 'End', 'key', 'ctrl+v')
        focused('Alpha | aLuma42')
        desk.send('key', 'ctrl+z')
        focused('Alpha | a')
        desk.send('key', 'ctrl+2')
        focused('Beta | selected Luma42')
        # Click back into the original field directly above the line.
        desk.send('mousemove', middle, y1-40, 'click', 1, 'key', 'End', 'key', 'k')
        focused('Beta | bk')
        desk.send('key', 'BackSpace')
        focused('Beta | b')
        report['steps'].append('Dragged just Luma42, pasted into Alpha and resumed editing Beta')

    if report['page_zoom']:
        for shortcut, state in (('ctrl+equal', 'larger'), ('ctrl+minus', 'original'),
                                ('ctrl+minus', 'smaller'), ('ctrl+0', 'original')):
            desk.send('key', shortcut)
            focused('Beta | zoom ' + state)
        desk.send('key', 'k')
        focused('Beta | bk')
        desk.send('key', 'BackSpace')
        focused('Beta | b')
        report['steps'].append('Chrome page zoom changes viewport size and preserves input focus through reset')

    def portal_chooser():
        return next((w for w in desk.state()['windows'] if w['app_id'] == 'org.luma.FileChooser'
                     and w['visible'] and w['active'] and w['buffer']), None)

    def chooser_log(window):
        requests = helpers.read(desk.run/'portal-state.json').get('requests', [])
        handle = next((r['handle'] for r in requests if r.get('pid') == window['pid']), None)
        if handle:
            path = desk.run/(handle.rsplit('/', 1)[-1] + '-chooser.json')
            if path.is_file():
                return path

    if report.get('pick_file'):
        if report['click_open']:
            from capture import capture
            from PIL import ImageChops

            def file_button():
                shot = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                red, green, blue = shot.convert('RGB').split()
                mask = ImageChops.subtract(ImageChops.darker(red, blue), green).point(lambda v: 255 if v > 230 else 0)
                if mask.histogram()[255] > 2000:
                    return mask.getbbox()

            x1, y1, x2, y2 = wait(file_button, 'Chrome paints the file input button')
            report['picker_clicks'] = {'page': [(x1+x2)//2, (y1+y2)//2]}
            desk.send('mousemove', *report['picker_clicks']['page'], 'click', 1)
        else:
            desk.send('key', 'o')

        dialog = wait(portal_chooser, 'Chrome opens the active portal chooser', 15)
        assert dialog['backend'] == 'wayland'
        report['picker_windows'] = [dialog['id']]

        log = wait(lambda: chooser_log(dialog), 'chooser diagnostics')

        def ui():
            return helpers.read(log)

        def click_picker(action, name=None, double=False):
            def target():
                current = ui()['ui']
                window = portal_chooser()
                if (not window or window['layout_pending'] or not current.get('active')
                        or (current['width'], current['height']) != (window['width'], window['height'])):
                    return None
                box = (next((r['geometry'] for r in current['rows'] if r['name'] == name), None)
                       if name else current['accept'])
                return desk.hit_point(window, box) if box and box['enabled'] else None

            point = wait(target, 'Clickable chooser control ' + action)
            report['picker_clicks'][action] = point
            desk.send('mousemove', *point, 'click', 1, *(['click', 1] if double else []))

        folder = home/'pick'
        if report['pick_by_path']:
            desk.send('key', 'ctrl+l')
            wait(lambda: ui()['ui']['addressFocused'], 'Chooser address focus')
            report['expected_folder'] = str(folder)
            stop = threading.Event()

            def trace_focus():
                with ControlClient(desk.session['runtime']) as sample, \
                        (desk.run/'picker-focus.jsonl').open('w', buffering=1) as output:
                    previous = None
                    while not stop.is_set():
                        state = ui().get('ui', {})
                        row = {key: state.get(key) for key in ('active', 'addressFocused', 'addressText')}
                        row['foreground'] = [w['app_id'] for w in sample.state()['state']['windows'] if w['active']]
                        if report['remote']:
                            row['phase'] = sample.request('remote_input_status')['remote_input']['phase']
                        if row != previous:
                            output.write(json.dumps(dict(time_ns=time.monotonic_ns(), **row)) + '\n')
                            previous = row
                        stop.wait(.05)

            with ThreadPoolExecutor(max_workers=1) as pool:
                trace = pool.submit(trace_focus)
                try:
                    desk.send('key', 'ctrl+a')
                    desk.send('type', '--clearmodifiers', '--', str(folder))
                    desk.send('key', 'Return')
                    wait(lambda: ui()['path'] == str(folder), 'Chooser opens the full typed path')
                finally:
                    stop.set()
                    trace.result()
        else:
            wait(lambda: ui()['path'] == str(home) and not ui()['browser_busy'] and ui()['ui']['listingFocused'],
                 'Chooser opens with the home folder focused')
            if report['click_open']:
                click_picker('folder', folder.name, double=True)
            else:
                index = [row['name'] for row in ui()['rows']].index(folder.name)
                desk.send('key', 'Home', *(['key', 'Down'] * index), 'key', 'Return')
        wait(lambda: ui()['path'] == str(folder) and not ui()['browser_busy'] and ui()['ui']['listingFocused'],
             'Chooser lists the selection folder')
        expected = report['selected_files']
        assert [row['name'] for row in ui()['rows']] == sorted(report['picker_files'])
        receipt = ' | '.join(name + ' | ' + report['picker_files'][name] for name in expected)
        if report['click_open']:
            click_picker('file', report['pick_file'])
            wait(lambda: ui()['rows'][0]['selected'], 'The file row is selected before confirming')
            if len(expected) > 1:
                desk.send('keydown', 'ctrl')
                try:
                    click_picker('additional_file', expected[1])
                finally:
                    desk.send('keyup', 'ctrl')
                wait(lambda: [r['name'] for r in ui()['rows'] if r['selected']] == expected,
                     'Only the two non-adjacent rows are selected')
            click_picker('open')
        else:
            desk.send('key', 'Home', 'key', 'Return')
        focused('Browser read | ' + receipt)
        if report.get('replacement_file'):
            desk.send('mousemove', *report['picker_clicks']['page'], 'click', 1)
            replacement = wait(portal_chooser, 'Chrome requests a replacement selection', 15)
            assert replacement['backend'] == 'wayland' and replacement['id'] not in report['picker_windows']
            report['picker_windows'].append(replacement['id'])
            log = wait(lambda: chooser_log(replacement), 'replacement chooser diagnostics')
            wait(lambda: ui()['path'] in (str(home), str(folder)) and not ui()['browser_busy']
                 and ui()['ui']['listingFocused'], 'Replacement chooser lists a folder')
            if ui()['path'] == str(home):
                click_picker('replacement_folder', folder.name, double=True)
            wait(lambda: ui()['path'] == str(folder) and not ui()['browser_busy']
                 and ui()['ui']['listingFocused'], 'Replacement folder is ready')
            name = report['replacement_file']
            click_picker('replacement', name)
            wait(lambda: [r['name'] for r in ui()['rows'] if r['selected']] == [name],
                 'Only the replacement file is selected')
            click_picker('replacement_open')
            receipt = name + ' | ' + report['picker_files'][name]
            focused('Browser read | ' + receipt)
        if report['click_open']:
            # Shift+Tab selects the previous field's text. Collapse that selection.
            desk.send('key', 'shift+Tab', 'key', 'End')
        if report['cancel_picker']:
            desk.send('key', 'o')
            reopened = wait(portal_chooser, 'Chrome reopens the portal chooser', 15)
            assert reopened['backend'] == 'wayland' and reopened['id'] not in report['picker_windows']
            report['picker_windows'].append(reopened['id'])
            if report['click_cancel']:
                def cancel_target():
                    window = portal_chooser()
                    if not window or window['id'] != reopened['id'] or window['layout_pending']:
                        return None
                    path = chooser_log(window)
                    if not path:
                        return None
                    current = helpers.read(path).get('ui', {})
                    button = current.get('cancel', {})
                    if (current.get('active') and button.get('enabled')
                            and (current['width'], current['height']) == (window['width'], window['height'])):
                        return window, button

                window, button = wait(cancel_target, 'Active chooser exposes its Cancel button')
                report['cancel_click'] = desk.hit_point(window, button)
                desk.send('mousemove', *report['cancel_click'], 'click', 1)
            else:
                desk.send('key', 'Escape')
            focused('Cancelled | ' + receipt)
            assert not any(w['mapped'] and w['app_id'] == 'org.luma.FileChooser' for w in desk.state()['windows'])
        desk.send('key', 'k')
        focused('Beta | bk')
        desk.send('key', 'BackSpace')
        focused('Beta | b')

    if report['find_in_page']:
        desk.send('key', 'ctrl+f')
        focused('Beta | find')
        desk.send('type', '--clearmodifiers', '--', 'lumasearch')
        desk.send('key', 'Escape')
        focused('Beta | match')
        before = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+c')
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > before,
             'Chrome offers the selected search result')
        desk.send('key', 'ctrl+1')
        focused('Alpha | a')
        desk.send('key', 'End', 'key', 'ctrl+v')
        focused('Alpha | aLumaSearch')
        desk.send('key', 'ctrl+z')
        focused('Alpha | a')
        desk.send('key', 'ctrl+2')
        focused('Beta | match')
        desk.send('key', 'shift+Tab')
        focused('Beta | b')
        report['steps'].append('Copied the mixed-case page match, preserving both form edits')

    if report['cut_between_tabs']:
        desk.send('key', 'End')
        desk.send('type', '--clearmodifiers', '--', 'luma')
        focused('Beta | bluma')
        desk.send(*(['key', 'shift+Left'] * 4))
        before = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+x')
        focused('Beta | b')
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > before,
             'Chrome publishes the cut substring to the Wayland clipboard')
        desk.send('key', 'ctrl+1')
        focused('Alpha | a')
        desk.send('key', 'End', 'key', 'ctrl+v')
        focused('Alpha | aluma')
        # Undo the source cut while the destination still contains the
        # pasted text, then undo the destination edit independently.
        redo = 'ctrl+shift+Z' if desk.remote else 'ctrl+shift+z'
        for key, title in [('ctrl+2', 'Beta | b'), ('ctrl+z', 'Beta | bluma'),
                           ('ctrl+1', 'Alpha | aluma'), ('ctrl+z', 'Alpha | a'),
                           ('ctrl+2', 'Beta | bluma'), (redo, 'Beta | b'),
                           ('ctrl+1', 'Alpha | a'), (redo, 'Alpha | aluma'),
                           ('ctrl+z', 'Alpha | a'), ('ctrl+2', 'Beta | b')]:
            desk.send('key', key)
            focused(title)
        report['steps'].append('Chrome keeps independent cut and paste histories across two tabs')

    if report['reorder_tabs']:
        # Moving the selected tab keeps its title. Select the opposite slot
        # after each move to prove the order changed before checking edits.
        for move, other, back in [('Page_Up', 'ctrl+2', 'ctrl+1'), ('Page_Down', 'ctrl+1', 'ctrl+2')]:
            if viewer:
                move = move.replace('_', '')  # Playwright uses PageUp and PageDown.
            desk.send('key', 'ctrl+shift+' + move, 'key', other)
            focused('Alpha | a')
            desk.send('key', back)
            focused('Beta | b')
        desk.send('key', 'k')
        focused('Beta | bk')
        desk.send('key', 'BackSpace')
        focused('Beta | b')
        report['steps'].append('Moved Beta left and right without losing either edit or keyboard focus')

    if report.get('multi_open'):
        names, titles = zip(*report['multi_open'])
        open_pair(list(names), titles)
        # Cycling from the fourth tab must land on the first. This catches
        # duplicate opens as well as a missing or replaced background tab.
        for key, title in [('ctrl+3', 'Gamma'), ('ctrl+4', 'Sigma'), ('ctrl+Tab', 'Alpha | a'),
                           ('ctrl+2', 'Beta | b'), ('ctrl+4', 'Sigma'), ('ctrl+w', 'Gamma'),
                           ('ctrl+w', 'Beta | b')]:
            desk.send('key', key)
            focused(title)
        report['steps'].append('Enter opens both selected HTML files once and preserves both edited tabs')

    if report.get('mixed'):
        names = report['mixed']
        prefs = home.parent/'profile/config/mimeapps.list'
        original_prefs = prefs.read_bytes()

        def open_png():
            fixture['documents'].launch_from_files(desk, files, home/names[1])
            wait(lambda: (w := desk.window('org.luma.PictureProbe')) and w['active']
                 and w['title'] == names[1] + ' 23x17', 'the existing PNG viewer displays the image and receives focus')
            desk.send('key', 'ctrl+q')
            wait(lambda: not desk.window('org.luma.PictureProbe'), 'close the PNG viewer')

        def chooser():
            return helpers.read(desk.run/'shell-state.json').get('content_open', {})

        open_png()
        def choose_handler(selected, handler, previous=None):
            desk.send('key', 'ctrl+o')
            dialog = wait(lambda: next((w for w in desk.state()['windows']
                                       if w.get('shell_panel') == 'content_dialog' and w['visible']), None), 'Open With')
            options = wait(lambda: c if (c := chooser()).get('handlers') and not c['busy']
                           and c['ui'].get('open', {}).get('enabled') else None, 'common handlers in Open With')
            assert options['files'].splitlines() == [str(home/name) for name in selected]
            defaults = [h['desktop_id'] for h in options['handlers'] if h['default']]
            assert defaults == ([previous] if previous else []), defaults
            index = next(i for i, h in enumerate(options['handlers']) if h['desktop_id'] == handler)
            button = wait(lambda: next((b for b in chooser()['ui']['handlers'] if b['index'] == index), None),
                          handler + ' is visible in Open With')
            desk.click(dialog, button)
            ready = wait(lambda: c if (c := chooser()).get('selected') == index and not c['busy']
                         and c['handlers'][index].get('entry_fingerprint') else None, handler + ' is selected')
            return dialog, ready

        browser_id = 'org.luma.Chromium.desktop'
        select_pair(names)
        dialog, ready = choose_handler(names, browser_id)
        desk.click(dialog, ready['ui']['open'])
        wait(lambda: not chooser().get('request'), 'Open With confirmed')
        def received():
            windows = desk.state()['windows']
            report['mixed_windows'] = [{k: w.get(k) for k in ('id', 'active', 'title', 'app_id', 'visible')}
                                       for w in windows if w['mapped'] and (w['active'] or w['app_id'] == 'google-chrome')]
            return next((w for w in windows if w['mapped'] and w['active'] and w['id'] == report['window_pid'][0]
                         and w['title'].startswith(('Mixed document', names[1]))), None)

        wait(received, 'Chrome receives a selected file and focus')
        desk.send('key', 'ctrl+3')
        focused('Mixed document')
        desk.send('key', 'ctrl+4')
        focused(names[1] + ' (23×17)')
        desk.send('key', 'ctrl+w')
        focused('Mixed document')
        desk.send('key', 'ctrl+w')
        focused('Beta | b')
        open_png()
        assert prefs.read_bytes() == original_prefs
        if report['live_default']:
            from mime_preferences import parse
            from contextlib import suppress
            import os

            picture_id = 'org.luma.PictureProbe.desktop'
            changes = report['default_changes'] = []

            def watches():
                found = []
                for fd in Path(f"/proc/{desk.session['session_pid']}/fd").iterdir():
                    with suppress(FileNotFoundError):
                        if os.readlink(fd) == 'anon_inode:inotify':
                            found.append(fd.name)
                return found

            def change_default(previous, handler):
                activate_window_menu(desk.control, desk.run, files['id'], desk.send)
                row = wait(lambda: next((r for r in fixture['recovery'].files_state(desk.run)['ui']['visibleRows']
                                         if r['name'] == names[1]), None), 'PNG row is visible')
                desk.click(desk.window(fixture['recovery'].FILES), row['geometry'])
                dialog, ready = choose_handler([names[1]], handler, previous)
                assert ready['defaults']['types'] == ['image/png']
                button = wait(lambda: box if (box := chooser()['ui']['defaults']).get('enabled') else None,
                              'Set as Default becomes enabled for the selected handler')
                change = dict(handler=handler, before_inotify_fds=watches())
                changes.append(change)
                desk.click(dialog, button)
                saved = wait(lambda: c if (c := chooser())['defaults']['message'] == 'Default application saved.'
                             and not c['busy'] else None, 'the chooser confirms the PNG preference')
                change['after_inotify_fds'] = watches()
                defaults = parse(prefs.read_bytes())['Default Applications']
                assert defaults['image/png'].split(';')[0] == handler
                assert defaults['text/html'] == browser_id + ';'
                desk.click(dialog, saved['ui']['cancel'])
                wait(lambda: not chooser().get('request'), 'close Open With without launching its selection')

            change_default(picture_id, browser_id)
            fixture['documents'].launch_from_files(desk, files, home/names[1])
            focused(names[1] + ' (23×17)')
            desk.send('key', 'ctrl+w')
            focused('Beta | b')
            change_default(browser_id, picture_id)
            open_png()
            report['steps'].append('The same Files window follows both saved PNG defaults immediately')
        activate_window_menu(desk.control, desk.run, files['id'], desk.send)
        activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
        focused('Beta | b')
        report['steps'].append('Explicit Chrome selection opens both types and preserves the existing PNG viewer')

    def minimized(window_id):
        window = next(w for w in desk.control.state()['state']['windows'] if w['id'] == window_id)
        return (window['minimized'] and not window['active'] and not window['visible']
                and window_id not in desk.control.request('metrics')['presented_windows'])

    if report.get('relative_page'):
        if report['minimized_open']:
            window_id = report['window_pid'][0]
            activate_window_menu(desk.control, desk.run, window_id, desk.send, operation='minimize')

            wait(lambda: minimized(window_id), 'Chrome is minimized and no longer presented')
            report['steps'].append('Both edited tabs are in a minimized Chrome window')
        page = home/report['relative_page']
        fixture['documents'].launch_from_files(desk, files, page.parent)
        fixture['recovery'].expect_tabs(desk.run, [page.parent], 0)
        if report['minimized_open']:
            assert minimized(window_id), 'Opening a directory unexpectedly restored Chrome'
        fixture['documents'].launch_from_files(desk, files, page)
        focused('Relative image | 31x19')
        if report['minimized_open']:
            wait(lambda: window_id in desk.control.request('metrics')['presented_windows'],
                 'Restored Chrome window is presented')
            for key, title in [('ctrl+Tab', 'Alpha | a'), ('ctrl+Tab', 'Beta | b'),
                               ('ctrl+Tab', 'Relative image | 31x19')]:
                desk.send('key', key)
                focused(title)
            report['steps'].append('Files restored the same foreground Chrome window with all three tabs')
        desk.send('key', 'ctrl+w')
        focused('Beta | b')
        activate_window_menu(desk.control, desk.run, files['id'], desk.send)
        desk.send('key', 'alt+Up')
        fixture['recovery'].expect_tabs(desk.run, [home], 0)
        activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
        focused('Beta | b')

    def geometry(fullscreen, expected=None, *, window_id=None):
        state = desk.control.state()['state']
        if window_id is None:
            window_id = report['window_pid'][0]
        window = next((w for w in state['windows'] if w['id'] == window_id), None)
        if not window or not window['active'] or window['layout_pending'] or window['fullscreen'] != fullscreen:
            return None
        presented = desk.control.request('metrics')['presented_windows']
        panels = {w['shell_panel'] for w in state['windows'] if w['id'] in presented}
        if window['id'] not in presented or (panels & {'dock', 'menu_bar'}) != (
                set() if fullscreen else {'dock', 'menu_bar'}):
            return None
        rect = [window[k] for k in ('x', 'y', 'width', 'height')]
        if expected is not None:
            samples = report.setdefault('fullscreen_transitions', [])
            if not samples or samples[-1] != rect:
                samples.append(rect)
            if rect != expected:
                return None
        return rect

    output = desk.control.state()['state']['outputs'][0]
    desk.send('mousemove', output['width']//2, output['height']//2)
    before = wait(lambda: geometry(False), 'Chrome and the desktop panels are presented')
    desk.send('key', 'F11')
    screen = [output[k] for k in ('x', 'y', 'width', 'height')]
    full = wait(lambda: geometry(True, screen), 'Chrome fills the output and hides both panels')
    desk.send('key', 'ctrl+Tab')
    focused('Alpha | a')
    desk.send('key', 'x')
    focused('Alpha | ax')
    desk.send('key', 'BackSpace', 'key', 'ctrl+shift+Tab')
    focused('Beta | b')
    assert geometry(True) == full
    desk.send('key', 'F11')
    restored = wait(lambda: geometry(False, before), 'Chrome restores its original bounds and both panels')
    report['fullscreen'] = dict(before=before, full=full, restored=restored)
    if video_session:
        from capture import capture

        if viewer:
            canvas = viewer.locator('#desktop canvas').first
            if link:
                report['play_queue'] = link['queued_down']
                play_bytes = link['sent_down']
            # Start at the actual Enter event. The five-second sample below
            # starts only after two host color changes and may miss startup.
            canvas.evaluate("""c => {
                const ctx = c.getContext('2d');
                window.videoStart = {};
                function start(event) {
                    if (event.key !== 'Enter') return;
                    window.removeEventListener('keydown', start, true);
                    const began = performance.now();
                    function tick() {
                        const ms = Math.round(performance.now() - began);
                        const pixels = ctx.getImageData(0, c.height >> 1, c.width, 1).data;
                        for (const channel of [0, 2]) {
                            if ([.1, .9].every(x => {
                                const i = 4 * Math.floor(c.width * x);
                                return pixels[i+channel] > 200 && pixels[i+1] < 50 && pixels[i+2-channel] < 50;
                            })) {
                                window.videoStart = {ms, channel};
                                return;
                            }
                        }
                        if (ms < 10000) requestAnimationFrame(tick);
                    }
                    requestAnimationFrame(tick);
                }
                window.addEventListener('keydown', start, true);
            }""")
        desk.send('key', 'Tab', 'key', 'Return')
        focused('Beta | video')
        wait(lambda: geometry(True, screen), 'the page video fills the output')
        samples = report['video_samples'] = []

        def presented(channel):
            frame = capture(video_session['display'], video_session['xauthority'], None,
                            video_session['host_window'])
            # Probe both sides of the output, away from the media controls.
            colors = [frame.getpixel((frame.width * i // 10, frame.height // 2)) for i in (1, 9)]
            if all(rgb[channel] > 200 and rgb[2-channel] < 50 for rgb in colors):
                samples.append(colors)
                return True
            return False

        for channel in (2, 0, 2):
            wait(lambda: presented(channel), 'Chrome presents successive fullscreen video colors', 6)
        if viewer:
            if link:
                report['preroll_bytes'] = link['sent_down'] - play_bytes
                start_bytes = link['sent_down']
                report['video_initial_queue'] = link['queued_down']
            motion = report['viewer_motion'] = canvas.evaluate("""c => new Promise(resolve => {
                const ctx = c.getContext('2d'), start = performance.now(), positions = [];
                function tick(now) {
                    const elapsed = Math.max(0, Math.round(now - start));
                    const row = ctx.getImageData(0, Math.floor(c.height * .4), c.width, 1).data;
                    let n = 0, sum = 0;
                    for (let i = 0; i < row.length; i += 4) {
                        if (row[i] > 200 && row[i+1] > 200 && row[i+2] > 200) {
                            n++;
                            sum += i/4;
                        }
                    }
                    if (n > c.width*.04 && n < c.width*.08) {
                        const x = Math.round(sum/n);
                        if (positions.at(-1)?.[1] !== x) positions.push([elapsed, x]);
                    }
                    if (elapsed < 5000) requestAnimationFrame(tick);
                    else resolve({positions, elapsed});
                }
                requestAnimationFrame(tick);
            })""")
            if link:
                report['video_bytes'] = link['sent_down'] - start_bytes
                report['video_final_queue'] = link['queued_down']
            report['viewer_start'] = viewer.evaluate('window.videoStart')
            assert 'ms' in report['viewer_start'], report['viewer_start']
            samples = motion['positions']
            width = report['viewer_size'][0]
            loops = sum(a[1] > width*.75 and b[1] < width*.25 for a, b in zip(samples, samples[1:]))
            times = [0, *(sample[0] for sample in samples), motion['elapsed']]
            gaps = sorted(b-a for a, b in zip(times, times[1:]))
            report['viewer_gaps_ms'] = dict(p95=gaps[int(len(gaps)*.95)], longest=gaps[-1])
            report['viewer_loops'] = loops
            report['video_first_ms'] = samples[0][0] if samples else None
            report['video_max_between_ms'] = max((b[0]-a[0] for a,b in zip(samples, samples[1:])), default=None)
            assert loops >= 2 and len(samples) >= 24, (loops, len(samples))
        report["fullscreen_exit"] = "mouse" if mouse_exit else "Escape"
        if mouse_exit:
            desk.send("mousemove", output["width"]//2, output["height"]//2, "click", 1)
        else:
            desk.send("key", "Escape")
        focused('Beta | exited b')
        wait(lambda: geometry(False, before), 'Leaving fullscreen restores Chrome and both desktop panels')
        desk.send('key', 'shift+Tab', 'key', 'End', 'key', 'x')
        focused('Beta | bx')
        if viewer:
            viewer.locator('body[data-state=connected]').wait_for(timeout=5000)
            from base64 import b64decode
            from io import BytesIO
            from PIL import Image, ImageChops

            # Compare the restored tab strip, excluding the blinking text caret and inline video.
            x, y, w, _ = before
            strip = (x+30, y+4, x+w-30, y+38)

            def restored_tabs():
                host = capture(video_session['display'], video_session['xauthority'], None,
                               video_session['host_window']).convert('RGB').crop(strip)
                data = canvas.evaluate('''(c, [x,y,right,bottom]) => {
                    const patch = document.createElement('canvas');
                    patch.width = right-x;
                    patch.height = bottom-y;
                    patch.getContext('2d').drawImage(c, -x, -y);
                    return patch.toDataURL().split(',')[1];
                }''', strip)
                received = Image.open(BytesIO(b64decode(data))).convert('RGB')
                received.save(desk.run/'viewer-tabs.png')
                host.save(desk.run/'host-tabs.png')
                diff = ImageChops.difference(host, received)
                report['tab_difference'] = diff.getbbox()
                return host.getextrema()[0][0] < 100 and not report['tab_difference']

            wait(restored_tabs, 'viewer restores the Chrome tab strip losslessly', 6)
        desk.send('key', 'BackSpace')
        focused('Beta | b')
    for key, title in [('ctrl+1', 'Alpha | a'), ('ctrl+2', 'Beta | b'), ('ctrl+w', 'Alpha | a')]:
        desk.send('key', key)
        focused(title)

    # Reopen the closed local tab through Chrome's own shortcut. A title
    # alone can be stale while reloading, so require fresh editable content.
    desk.send('key', 'ctrl+shift+T' if desk.remote else 'ctrl+shift+t')
    focused('Beta | ready')
    desk.send('key', 'ctrl+a', 'key', 'c')
    focused('Beta | c focus')

    def copy_selection(app):
        generation = desk.control.request('metrics')['clipboard_generation']
        trace = dict(app=app, before=generation, copy_ns=time.monotonic_ns())
        report.setdefault('clipboard_copies', []).append(trace)
        desk.send('key', 'ctrl+c')

        def changed():
            trace['after'] = desk.control.request('metrics')['clipboard_generation']
            trace['observed_ns'] = time.monotonic_ns()
            return trace['after'] > generation

        wait(changed, app + ' offers a new Wayland clipboard selection')

    files_slot = 1

    def state():
        return fixture['recovery'].files_state(desk.run, files_slot)

    for linked in (False, True):
        if linked:
            navigation = report['linked_navigation'] = dict(start_ns=time.monotonic_ns())
            desk.send('key', 'Escape', 'key', 'Tab', 'key', 'Return')
            focused('Beta | linked focus')
            navigation['focused_ns'] = time.monotonic_ns()
        # Round-trip the real omnibox selection. A literal %2F in the filename
        # must survive URI decoding without becoming a directory separator.
        desk.send('key', 'ctrl+l')
        # Ctrl+L and Ctrl+C can otherwise arrive in the same input burst.
        # Check the real URL after pasting into Files in both cases.
        focused('Beta | linked' if linked else 'Beta | c')
        if linked:
            navigation['blurred_ns'] = time.monotonic_ns()
        copy_selection('Chrome address bar')
        activate_window_menu(desk.control, desk.run, files['id'], desk.send)
        desk.send('key', 'ctrl+alt+l')
        fixture['recovery'].expect_tabs(desk.run, [home/DOWNLOADS], 0)

        desk.send('key', 'ctrl+shift+g')
        wait(lambda: state()['ui']['goFocused'], 'Files path input receives focus')
        desk.send('key', 'ctrl+v')
        pasted = wait(lambda: (text := state()['ui']['addressText']).startswith('file:') and text,
                      'Chrome provides a local file URL')
        report['linked_url' if linked else 'omnibox_url'] = pasted
        assert pasted == (home/report['pages'][1][0]).as_uri() + ('?view=full#chapter' if linked else ''), pasted
        desk.send('key', 'Return')
        selected = fixture['recovery'].expect_tabs(desk.run, [home], 0)
        assert [selected['rows'][i]['name'] for i in selected['selected_rows']] == [report['pages'][1][0]]
        wait(lambda: state()['ui']['listingFocused'], 'Files focuses the revealed HTML file')
        report['steps'].append('Chrome file URL selects the original HTML in Files')
        if linked:
            desk.send('key', 'ctrl+alt+l')
            fixture['recovery'].expect_tabs(desk.run, [home/DOWNLOADS], 0)
            desk.send('key', 'ctrl+l', 'key', 'ctrl+v')
            wait(lambda: state()['ui']['addressText'] == pasted, 'inline address receives the same Chrome URL')
            if report['reopen_download']:
                # A stray percent sign after the Chrome fragment must not
                # discard a long pasted URL or move focus to the file list.
                desk.send('type', '--clearmodifiers', '--', '%')
                desk.send('key', 'Return')
                wait(lambda: state()['ui']['addressError'] and state()['ui']['addressText'] == pasted + '%',
                     'Files preserves the invalid address for a keyboard correction')
                desk.send('key', 'BackSpace')
                wait(lambda: not state()['ui']['addressError'] and state()['ui']['addressText'] == pasted,
                     'Backspace restores the pasted Chrome URL without reopening the editor')
                report['steps'].append('Corrected the pasted Chrome URL in place')
            desk.send('key', 'Return')
            selected = fixture['recovery'].expect_tabs(desk.run, [home], 0)
            assert [selected['rows'][i]['name'] for i in selected['selected_rows']] == [report['pages'][1][0]]
            wait(lambda: state()['ui']['listingFocused'], 'the inline address returns focus to the revealed file')
            report['steps'].append('Ctrl+L also selects the original HTML for the linked Chrome URL')
        activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
        focused('Beta | linked' if linked else 'Beta | c')
    desk.send('key', 'ctrl+w')
    focused('Alpha | a')
    report['steps'].append('Reopened the closed Beta tab and edited it in the original window')

    # Files should open the next document in Chrome's most recent window.
    # Both windows have the same app ID and browser PID.
    original, pid = report['window_pid']
    desk.send('key', 'ctrl+n')

    def second_window():
        return next((w for w in desk.control.state()['state']['windows']
                     if w['mapped'] and w['active'] and w['app_id'] == 'google-chrome'
                     and w['id'] != original), None)

    other = wait(second_window, 'new Chrome window receives focus', 20)
    assert other['backend'] == 'wayland' and other['pid'] == pid
    second = report['second_window_pid'] = [other['id'], pid]
    fixture['documents'].launch_from_files(desk, files, home/report['pages'][1][0])
    focused('Beta | ready', count=2, expected=second)
    desk.send('key', 'd')
    focused('Beta | d', count=2, expected=second)
    if report['cycle_windows']:
        cycles = report['window_switches'] = []
        def switch(source, target, title, cancel=False, from_minimized=False, wrap=False):
            desk.send('keydown', 'Super_L')
            try:
                desk.send('key', 'grave')
                preview = wait(lambda: (s if (s := desk.state()['switcher'])['active'] else None),
                               'Chrome same-app window preview')
                assert preview['mode'] == 'windows'
                assert {entry['window'] for entry in preview['entries']} == {original, second[0]}
                entry = next(item for item in preview['entries'] if item['id'] == preview['selected'])
                selected = entry['window']
                assert selected == target[0] and entry['minimized'] == from_minimized, entry
                if from_minimized:
                    assert minimized(selected), 'Preview must not restore a minimized window'
                assert any(w['id'] == source[0] and w['active'] for w in desk.state()['windows'])
                if wrap:
                    desk.send('key', 'grave')
                    def wrapped():
                        view = desk.state()['switcher']
                        if view['active'] and view['mode'] == 'windows':
                            return next((item for item in view['entries'] if item['id'] == view['selected']
                                         and item['window'] == source[0]), None)
                    entry = wait(wrapped, 'Second grave selects the original Chrome window')
                    assert not entry['minimized']
                    if from_minimized:
                        assert minimized(selected), 'Passing over a minimized window must keep it hidden'
                if cancel:
                    desk.send('key', 'Escape')
            finally:
                desk.send('keyup', 'Super_L')
            wait(lambda: not desk.state()['switcher']['active'], 'Chrome switcher closes')
            expected = source if cancel or wrap else target
            focused(title, count=2, expected=expected)
            desk.send('key', 'x')
            focused(title + 'x', count=2, expected=expected)
            desk.send('key', 'BackSpace')
            focused(title, count=2, expected=expected)
            if from_minimized and (cancel or wrap):
                assert minimized(selected), 'Unconfirmed window must remain minimized'
            elif from_minimized:
                wait(lambda: selected in desk.control.request('metrics')['presented_windows'],
                     'Confirming the switch presents the restored Chrome window')
            cycles.append(dict(source=source[0], selected=selected, cancelled=cancel,
                               wrapped=wrap, minimized=from_minimized, focused=expected[0]))

        switch(second, report['window_pid'], 'Beta | d', cancel=True)
        switch(second, report['window_pid'], 'Beta | d', wrap=True)
        switch(second, report['window_pid'], 'Alpha | a')
        switch(report['window_pid'], second, 'Beta | d')
        activate_window_menu(desk.control, desk.run, second[0], desk.send, operation='minimize')
        wait(lambda: minimized(second[0]), 'Beta is minimized before switching')
        activate_window_menu(desk.control, desk.run, original, desk.send)
        focused('Alpha | a', count=2)
        switch(report['window_pid'], second, 'Alpha | a', cancel=True, from_minimized=True)
        switch(report['window_pid'], second, 'Alpha | a', wrap=True, from_minimized=True)
        # Cancelling the preview must preserve fullscreen and leave
        # the other window minimized.
        desk.send('mousemove', output['width']//2, output['height']//2)
        bounds = wait(lambda: geometry(False), 'Alpha and both panels are visible')
        desk.send('key', 'F11')
        wait(lambda: geometry(True, screen), 'Alpha enters fullscreen with Beta minimized')
        assert minimized(second[0])
        switch(report['window_pid'], second, 'Alpha | a', cancel=True, from_minimized=True)
        assert geometry(True) == screen, 'Cancelling the switch must preserve fullscreen'
        desk.send('key', 'F11')
        normal = wait(lambda: geometry(False, bounds), 'Alpha and both panels return after cancellation')
        assert minimized(second[0])
        report['fullscreen_switch_cancel'] = dict(before=bounds, full=screen, restored=normal,
                                                  focused=original, minimized=second[0])
        switch(report['window_pid'], second, 'Beta | d', from_minimized=True)
        beta = wait(lambda: geometry(False, window_id=second[0]), 'Beta resumes with both panels')
        activate_window_menu(desk.control, desk.run, second[0], desk.send, operation='minimize')
        wait(lambda: minimized(second[0]), 'Beta is minimized before fullscreen switching')
        activate_window_menu(desk.control, desk.run, original, desk.send)
        focused('Alpha | a', count=2)
        # Confirm the same selection. Beta must receive input and show the
        # desktop panels without taking Alpha out of fullscreen.
        desk.send('key', 'F11')
        wait(lambda: geometry(True, screen), 'Alpha returns to fullscreen before switching')
        switch(report['window_pid'], second, 'Beta | d', from_minimized=True)
        wait(lambda: geometry(False, beta, window_id=second[0]), 'Restored Beta shows both panels')
        inactive = next(w for w in desk.state()['windows'] if w['id'] == original)
        assert inactive['fullscreen'] and not inactive['active'] and not inactive['minimized']
        switch(second, report['window_pid'], 'Alpha | a')
        returned = wait(lambda: geometry(True, screen), 'Returning to Alpha hides both panels')
        desk.send('key', 'F11')
        restored = wait(lambda: geometry(False, bounds), 'Alpha returns to its pre-switch bounds')
        switch(report['window_pid'], second, 'Beta | d')
        wait(lambda: geometry(False, beta, window_id=second[0]), 'Beta retains its restored bounds')
        report['fullscreen_switch_confirm'] = dict(before=bounds, beta=beta, returned=returned,
                                                    restored=restored, focused=second[0])
        # Fullscreen belongs to each window, even when both have the same PID.
        desk.send('key', 'F11')
        wait(lambda: geometry(True, screen, window_id=second[0]), 'Beta enters fullscreen')
        switch(second, report['window_pid'], 'Alpha | a')
        wait(lambda: geometry(False, bounds), 'Alpha is still windowed')
        desk.send('key', 'F11')
        wait(lambda: geometry(True, screen), 'Alpha enters fullscreen independently')
        for source, target, title in ((report['window_pid'], second, 'Beta | d'),
                                      (second, report['window_pid'], 'Alpha | a')):
            switch(source, target, title)
            wait(lambda: geometry(True, screen, window_id=target[0]), 'Switched Chrome fills the output')
            inactive = next(w for w in desk.state()['windows'] if w['id'] == source[0])
            assert inactive['fullscreen'] and not inactive['active'] and not inactive['minimized']
        desk.send('key', 'F11')
        alpha_restored = wait(lambda: geometry(False, bounds), 'Alpha alone leaves fullscreen')
        switch(report['window_pid'], second, 'Beta | d')
        wait(lambda: geometry(True, screen, window_id=second[0]), 'Beta retained its fullscreen state')
        desk.send('key', 'F11')
        beta_restored = wait(lambda: geometry(False, beta, window_id=second[0]), 'Beta resumes its own bounds')
        report['dual_fullscreen'] = dict(screen=screen, alpha_restored=alpha_restored,
                                         beta_restored=beta_restored, focused=second[0])
    if report['one_minimized']:
        activate_window_menu(desk.control, desk.run, second[0], desk.send, operation='minimize')
        wait(lambda: minimized(second[0]) and original in desk.control.request('metrics')['presented_windows'],
             'Only the most recently edited Chrome window is minimized')
        report['focus_after_minimize'] = [
            [w['id'], w['app_id']] for w in desk.control.state()['state']['windows'] if w['active']]
        if report['refocus_visible']:
            activate_window_menu(desk.control, desk.run, original, desk.send)
            focused('Alpha | a', count=2)
            assert minimized(second[0])
        report['steps'].append('Beta is minimized and Alpha remains visible')
        fixture['documents'].launch_from_files(desk, files, home/report['pages'][1][0])
        def opened_window():
            return next(([w['id'], w['pid']] for w in desk.control.state()['state']['windows']
                         if w['active'] and w['mapped'] and w['app_id'] == 'google-chrome'
                         and w['title'].removesuffix(' - Google Chrome') == 'Beta | ready'), None)

        target = report['open_target'] = wait(opened_window, 'Chrome presents the selected page', 20)
        assert target in (report['window_pid'], second)
        focused('Beta | ready', count=2, expected=target)
        wait(lambda: target[0] in desk.control.request('metrics')['presented_windows'],
             'Chrome window presents the new document')
        if target[0] == original:
            assert minimized(second[0])
        desk.send('key', 'h')
        focused('Beta | h', count=2, expected=target)
        desk.send('key', 'ctrl+w')
        focused('Alpha | a' if target[0] == original else 'Beta | d', count=2, expected=target)
        if target[0] == original:
            assert minimized(second[0])
        activate_window_menu(desk.control, desk.run, original, desk.send)
        focused('Alpha | a', count=2)
        activate_window_menu(desk.control, desk.run, second[0], desk.send)
        focused('Beta | d', count=2, expected=second)
        report['steps'].append('The new tab received input and both original edits survived')
        if report['refocus_visible'] or report['require_visible']:
            assert target[0] == original, 'Chrome restored the minimized window instead of using the visible one'
    activate_window_menu(desk.control, desk.run, original, desk.send)
    focused('Alpha | a', count=2)
    if report['minimized_windows']:
        activate_window_menu(desk.control, desk.run, original, desk.send, operation='minimize')
        wait(lambda: minimized(original), 'Original Chrome window is minimized')
    activate_window_menu(desk.control, desk.run, other['id'], desk.send)
    focused('Beta | d', count=2, expected=second)
    if report['minimized_windows']:
        activate_window_menu(desk.control, desk.run, second[0], desk.send, operation='minimize')
        wait(lambda: minimized(original) and minimized(second[0]), 'Both Chrome windows are minimized')
        report['steps'].append('Both Chrome windows are minimized with independent edits')
        fixture['documents'].launch_from_files(desk, files, home/report['pages'][0][0])
        focused('Alpha', count=2, expected=second)
        wait(lambda: second[0] in desk.control.request('metrics')['presented_windows'],
             'Most recently used Chrome window is presented')
        assert minimized(original), 'Opening a document also restored the inactive window'
        desk.send('key', 'g')
        focused('Alpha | g', count=2, expected=second)
        desk.send('key', 'ctrl+w')
        focused('Beta | d', count=2, expected=second)
        assert minimized(original)
        activate_window_menu(desk.control, desk.run, original, desk.send)
        focused('Alpha | a', count=2)
        activate_window_menu(desk.control, desk.run, second[0], desk.send)
        focused('Beta | d', count=2, expected=second)
        report['steps'].append('Files restored only the last window and both windows retained their edits')
    if report['reopen_window']:
        fixture['documents'].launch_from_files(desk, files, home/report['pages'][0][0])
        focused('Alpha', count=2, expected=second)
        desk.send('key', 'j')
        focused('Alpha | j', count=2, expected=second)
        if not report['close_to_files']:
            # Files was last active after launching this page. Switch between
            # the two browser windows so closing one returns focus to the other.
            activate_window_menu(desk.control, desk.run, original, desk.send)
            focused('Alpha | a', count=2)
            activate_window_menu(desk.control, desk.run, second[0], desk.send)
            focused('Alpha | j', count=2, expected=second)
    if report['close_minimized']:
        activate_window_menu(desk.control, desk.run, second[0], desk.send, operation='minimize')
        wait(lambda: minimized(second[0]), 'Beta is minimized before closing from the Dock')
        activate_window_menu(desk.control, desk.run, original, desk.send)
        focused('Alpha | a', count=2)
        desk.send('key', 'x')
        focused('Alpha | ax', count=2)
        assert minimized(second[0])
        action = activate_window_menu(desk.control, desk.run, second[0], desk.send,
                                      operation='close', pointer=not desk.remote)['window_action']
        assert action['action_state'] == 'submitted', action
        focused('Alpha | ax')
        desk.send('key', 'BackSpace')
        focused('Alpha | a')
        report['closed_minimized'] = dict(closed=second[0], focused=original, action=action['action_state'])
        report['steps'].append('Closing minimized Beta from the Dock leaves Alpha editable')
    else:
        desk.send('key', 'ctrl+shift+W' if desk.remote else 'ctrl+shift+w')
    if report['close_to_files']:
        def files_after_close():
            windows = [w for w in desk.state()['windows'] if w['mapped'] and
                       w['id'] in (files['id'], original, second[0])]
            report['after_close'] = [{k: w[k] for k in ('id', 'app_id', 'active', 'title')} for w in windows]
            return ({w['id'] for w in windows} == {original, files['id']}
                    and any(w['id'] == files['id'] and w['active'] for w in windows))

        wait(files_after_close, 'Closing the browser returns focus to the launching Files window')
        desk.send('key', 'ctrl+l')
        wait(lambda: state()['ui']['address']['focused'], 'Files receives the first shortcut after close')
        desk.send('key', 'ctrl+a', 'key', 'z')
        wait(lambda: state()['ui']['addressText'] == 'z', 'Files receives text after close')
        desk.send('key', 'Escape')
        wait(lambda: state()['ui']['listingFocused'], 'Files cancels the address draft')
        report['steps'].append('Files received Ctrl+L and z after the launched Chrome window closed')
        activate_window_menu(desk.control, desk.run, original, desk.send)
    focused('Alpha | a')
    if report['reopen_window']:
        desk.send('key', 'ctrl+shift+T' if desk.remote else 'ctrl+shift+t')
        reopened = wait(second_window, 'Chrome restores the closed regular window', 20)
        assert reopened['id'] != second[0] and reopened['pid'] == pid
        restored_window = report['reopened_window_pid'] = [reopened['id'], pid]
        # Chrome may show a cached title first. Require both restored pages
        # to accept fresh edits rather than inferring readiness from the title.
        focused('Alpha', count=2, expected=restored_window)
        desk.send('key', 'ctrl+a', 'key', 'm')
        focused('Alpha | m', count=2, expected=restored_window)
        desk.send('key', 'ctrl+shift+Tab')
        focused('Beta | ready', count=2, expected=restored_window)
        desk.send('key', 'ctrl+a', 'key', 'n')
        focused('Beta | n', count=2, expected=restored_window)
        desk.send('key', 'ctrl+Tab')
        focused('Alpha | m', count=2, expected=restored_window)
        desk.send('key', 'ctrl+shift+W' if desk.remote else 'ctrl+shift+w')
        focused('Alpha | a')
        report['steps'].append('Both restored pages accept input and the original window keeps its edit')
    desk.send('key', 'e')
    focused('Alpha | ae')
    desk.send('key', 'BackSpace')
    focused('Alpha | a')
    report['steps'].append('Closed the second Chrome window and resumed editing the original')

    # The most recently focused browser window may be private. Chrome
    # chooses the regular target for external documents, even in one PID.
    desk.send('key', 'ctrl+shift+N' if desk.remote else 'ctrl+shift+n')

    def private_window():
        window = second_window()
        if window and 'Incognito' in window['title']:
            return window

    private = wait(private_window, 'focused Chrome Incognito window', 20)
    assert private['backend'] == 'wayland' and private['pid'] == pid
    report['private_window_pid'] = [private['id'], pid]
    fixture['documents'].launch_from_files(desk, files, home/report['pages'][1][0])
    focused('Beta | ready', count=2)
    desk.send('key', 'f')
    focused('Beta | f', count=2)
    activate_window_menu(desk.control, desk.run, private['id'], desk.send)
    restored = wait(private_window, 'return to the original Incognito window')
    assert restored['id'] == private['id'] and restored['title'] == private['title']
    desk.send('key', 'ctrl+shift+W' if desk.remote else 'ctrl+shift+w')
    focused('Beta | f')
    desk.send('key', 'g')
    focused('Beta | fg')
    desk.send('key', 'ctrl+w')
    focused('Alpha | a')
    report['steps'].append('External file opened in the regular window while Incognito stayed separate')

    # Keep the destination open before the transfer, so success depends on
    # Files observing Chrome's rename without navigating or reloading.
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    downloads = home/DOWNLOADS

    def visible(group, key, value):
        return next((row['geometry'] for row in state().get('ui', {}).get(group, [])
                     if row[key] == value), None)

    place = wait(lambda: visible('visiblePlaces', 'path', str(downloads)), 'configured Downloads location')
    desk.click(desk.window(fixture['recovery'].FILES), place)
    wait(lambda: state().get('path') == str(downloads) and visible('visibleRows', 'name', download_name),
         'Files lists the original download')
    desk.send('key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    desk.send('key', 'ctrl+alt+l')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    report['steps'].append('Home and Downloads shortcuts navigate the existing tab')
    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | a')
    desk.send('key', 'Tab', 'key', 'Return')
    focused('Alpha | downloaded')
    target = downloads/saved_name
    expected_names = set(existing) | {target.name}
    wait(lambda: target.is_file() and target.read_bytes() == content.encode(), 'Chrome saves a distinct download', 15)
    assert all((downloads/name).read_bytes() == data.encode() for name, data in existing.items())
    wait(lambda: {p.name for p in downloads.iterdir()} == expected_names, 'no partial download remains')
    wait(lambda: {r['name'] for r in state().get('rows', [])} == expected_names,
         'background Files lists all final names without temporary rows')
    report['download'] = dict(directory=downloads.name, original=download_name, preserved=list(existing),
                              saved=target.name, bytes=target.stat().st_size)
    if report['open_download']:
        desk.send('key', 'Escape', 'key', 'ctrl+t')
        focused('New Tab')
        desk.send('key', 'ctrl+o')
        dialog = wait(portal_chooser, 'Chrome Open File activates the portal chooser', 15)
        assert dialog['backend'] == 'wayland'
        log = wait(lambda: chooser_log(dialog), 'Open File chooser diagnostics')
        report['download']['chooser'] = dialog['id']

        def open_row(folder, name):
            def listing():
                data = helpers.read(log)
                if (data.get('path') == str(folder) and not data['browser_busy']
                        and data['ui']['listingFocused']):
                    return [row['name'] for row in data['rows']]

            names = wait(listing, 'Open File lists ' + str(folder))
            index = names.index(name)
            desk.send('key', 'Home', *(['key', 'Down'] * index), 'key', 'Return')

        desk.send('key', 'ctrl+l')
        wait(lambda: helpers.read(log)['ui']['addressFocused'], 'Open File address field is focused')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', str(home))
        desk.send('key', 'Return')
        open_row(home, DOWNLOADS)
        open_row(downloads, target.name)
        focused('Downloaded | 新文件')
        desk.send('key', 'ctrl+w')
        focused('Alpha | downloaded')
        report['steps'].append('Chrome Open File loads the new numbered download and returns to Alpha')

    if report.get('show_download'):
        from capture import capture

        desk.send('key', 'Escape', 'ctrl+j')
        focused('Download history')
        browser = desk.window('google-chrome')
        # Chrome 151 centers a fixed-width card. Check that the folder
        # outline has actually painted before clicking its center.
        scale = desk.state()['outputs'][0]['scale']
        x = round((browser['x'] + browser['width']/2 + 268)*scale)
        y = round((browser['y'] + 236)*scale)

        def folder_button():
            shot = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            radius = round(12*scale)
            crop = shot.crop((x-radius, y-radius, x+radius, y+radius)).convert('L')
            hist = crop.histogram()
            if sum(hist[:150]) > 25 and sum(hist[225:]) > radius*radius*2:
                return shot

        wait(folder_button, 'Chrome paints Show in folder').save(desk.run/'downloads.png')
        log = desk.run/'compositor.log'
        offset = log.stat().st_size
        authority_offset = (desk.run/'application-authority.jsonl').stat().st_size

        def activation_events():
            with log.open('rb') as stream:
                stream.seek(offset)
                lines = [line.decode().strip() for line in stream if b'client activation ' in line]
            report['download']['activation'] = lines
            return lines

        desk.send('mousemove', x, y, 'click', 1)
        if report['expire_reveal'] or report['switch_reveal']:
            def original_active():
                return any(w['id'] == files['id'] and w['active'] for w in desk.state()['windows'])

            with paused_reveal(desk, authority_offset) as delayed_pid:
                if report['switch_reveal']:
                    desk.send('keydown', 'Super_L')
                    try:
                        desk.send('key', 'Tab')
                        wait(lambda: desk.state()['switcher']['active'], 'app switcher opens')
                    finally:
                        desk.send('keyup', 'Super_L')
                    wait(original_active, 'Super+Tab switches to the original Files window')
                    events = activation_events()
                    assert any('client activation ' + reason in line for line in events
                               for reason in ('revoked', 'choice-changed', 'focus-changed')), events
                    assert not any('client activation expired' in line for line in events), events
                else:
                    wait(lambda: any('client activation expired' in line for line in activation_events()),
                         'original click expires before Files can request activation', 8)

            def background_selection():
                window = next((w for w in desk.state()['windows'] if w['mapped']
                               and w['pid'] == delayed_pid and not w['active']), None)
                if window:
                    current = fixture['recovery'].files_state(desk.run, delayed_pid)
                    if (current.get('path') == str(target.parent) and not current.get('busy')
                            and [current['rows'][i]['name'] for i in current['selected_rows']] == [target.name]):
                        return window

            delayed = wait(background_selection, 'delayed reveal selects the file in the background', 20)
            events = activation_events()
            assert any('client activation issued' in line for line in events), events
            assert not any('client activation ' + step in line for line in events
                           for step in ('requested', 'consumed', 'entered')), events
            if report['switch_reveal']:
                assert original_active()
                desk.send('key', 'ctrl+l', 'key', 'ctrl+a', 'key', 'k')
                wait(lambda: state()['ui'].get('addressText') == 'k' and original_active(),
                     'original Files window still receives keyboard input')
                desk.send('key', 'Escape')
                report['download']['chosen_window'] = files['id']
                report['steps'].append('Super+Tab overrides the pending Chrome reveal and preserves keyboard focus')
                activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
                focused('Download history')
            else:
                focused('Download history')
                report['steps'].append('Expired reveal left Chrome focused and selected the download in the background')
            activate_window_menu(desk.control, desk.run, delayed['id'], desk.send)

        def located():
            nonlocal files_slot
            window = next((w for w in desk.state()['windows'] if w['mapped'] and w['active']
                           and w['app_id'] == fixture['recovery'].FILES and w['id'] != files['id']), None)
            if not window:
                return None
            files_slot = window['pid']
            current = state()
            if (current.get('path') == str(target.parent) and not current.get('busy')
                    and current.get('ui', {}).get('listingFocused')
                    and [current['rows'][i]['name'] for i in current['selected_rows']] == [target.name]):
                return window

        try:
            revealed = wait(located, 'Show in folder focuses Files and selects the renamed download', 20)
        except AssertionError:
            activation_events()
            report['download']['windows_at_timeout'] = [
                {k: w[k] for k in ('id', 'pid', 'active', 'visible', 'mapped', 'title')}
                for w in desk.state()['windows'] if w['app_id'] == fixture['recovery'].FILES]
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'reveal-timeout.png',
                    desk.session['host_window'])
            raise
        if not (report['expire_reveal'] or report['switch_reveal']):
            activation_events()
        report['download'].update(revealed_window=revealed['id'], revealed_pid=revealed['pid'],
                                  original_pid=files['pid'])
        def selection_frame(row=None):
            # The worker reports selection before the compositor presents
            # the row. Check the light-theme highlight at the real row.
            row = row or visible('visibleRows', 'name', target.name)
            if not row:
                return None
            cx, cy = desk.hit_point(revealed, row)
            shot = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            radius = round(row['width'] * scale / 3)
            stripe = shot.crop((cx-radius, cy-1, cx+radius, cy+1))
            pixels = stripe.get_flattened_data() if hasattr(stripe, 'get_flattened_data') else stripe.getdata()
            if sum(b > r + 80 and b > g + 40 for r, g, b in pixels) > radius*2:
                return shot

        wait(selection_frame, 'the downloaded row is visibly selected').save(desk.run/'located.png')
        desk.send('key', 'space')
        wait(lambda: (s := state())['ui']['previewOpened'] and s['ui']['previewTextPrefix'] == content,
             'the revealed selection previews the new download without a click')
        desk.send('key', 'Escape')
        wait(lambda: not state()['ui']['previewVisible'], 'close the downloaded text preview')
        if report['reopen_download']:
            wait(located, 'the revealed download still has keyboard focus after Quick Look')
            if report['rename_download']:
                original = target
                inode = original.stat().st_ino
                desk.send('key', 'F2')
                editor = wait(lambda: ui if (ui := state()['ui'])['operationVisible']
                              and ui['destination']['focused'] else None, 'F2 focuses the Rename editor')
                assert editor['destinationText'] == original.name and editor['destinationSelection'] == original.stem
                target = downloads/'Review + #3 %2F.html'
                desk.send('type', '--clearmodifiers', '--', target.stem)
                wait(lambda: state()['ui']['destinationText'] == target.name,
                     'replacing the selected stem keeps the HTML extension')
                desk.send('key', 'Return')
                wait(lambda: target.is_file() and not state()['task_busy'] and not state()['ui']['operationVisible'],
                     'the download rename finishes')
                assert not original.exists() and target.stat().st_ino == inode and target.read_bytes() == content.encode()
                wait(located, 'the renamed file keeps keyboard focus without another click')
                wait(selection_frame, 'the renamed row is visibly selected').save(desk.run/'renamed.png')
                report['download']['renamed'] = target.name
                report['steps'].append('F2 preserves the downloaded HTML extension, file identity and selection')
            if report['move_download']:
                original = target
                inode = original.stat().st_ino
                generation = desk.control.request('metrics')['clipboard_generation']
                desk.send('key', 'ctrl+x')
                wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation
                     and state().get('task_message') == 'Cut 1 item.', 'the selected download is cut')
                target = home/original.name
                if report['keep_both']:
                    occupied = target
                    old_page = b'<title>Existing | old file</title>'
                    with occupied.open('xb') as old:
                        old.write(old_page)
                    old_inode = occupied.stat().st_ino
                    before_move = set(home.iterdir())
                desk.send('key', 'ctrl+shift+h')
                fixture['recovery'].expect_tabs(desk.run, [home], 0, slot=files_slot)
                wait(lambda: state()['ui']['listingFocused'] and state()['ui']['pasteFiles']['enabled'],
                     'Home accepts the cut download')
                desk.send('key', 'ctrl+v')
                if report['keep_both']:
                    button = wait(lambda: ui['keepBoth'] if (ui := state()['ui']).get('conflictOpened')
                                  and ui['keepBoth']['enabled'] else None, 'the move opens Keep Both')
                    desk.click(revealed, button)
                    target, = wait(lambda: set(home.iterdir()) - before_move,
                                   'Keep Both creates a separately named download')
                    report['download']['preserved_in_home'] = occupied.name
                moved_row = wait(lambda: target.is_file() and not state()['task_busy'] and not state()['busy']
                     and not state()['ui']['pasteFiles']['enabled'] and visible('visibleRows', 'name', target.name),
                     'pasting moves the file and consumes the cut')
                assert not original.exists() and target.stat().st_ino == inode and target.read_bytes() == content.encode()
                wait(located, 'the moved download is ready to open without another click', 5)
                wait(lambda: selection_frame(moved_row), 'the moved row is visibly selected').save(desk.run/'moved.png')
                report['download']['moved'] = str(target.relative_to(home))
                report['steps'].append('Cut and paste moves the downloaded HTML to Home and selects it')
            if report['restore_download']:
                def action(name):
                    invoke_file_action(name, lambda: state()['ui'], lambda box: desk.click(revealed, box),
                                       lambda key: desk.send('key', key))

                inode = target.stat().st_ino
                action('trashTask')
                confirm = wait(lambda: ui['operationAccept'] if (ui := state()['ui'])['operationVisible']
                               and ui['operationKind'] == 'trash' and ui['operationAccept']['enabled'] else None,
                               'Files asks to move the download to Trash')
                desk.click(revealed, confirm)
                wait(lambda: not target.exists() and not state()['busy'] and not state()['task_busy']
                     and not visible('visibleRows', 'name', target.name), 'the download leaves its folder')
                if report['undo_restore']:
                    receipt = wait(lambda: state()['task'].get('trash'), 'Files records the original Trash slot')
                    payload, info = Path(receipt['path']), Path(receipt['info'])
                    assert payload.stat().st_ino == inode and receipt['original'] == str(target)
                    metadata = info.read_bytes()
                if report['restore_keep_both']:
                    replacement = target
                    with replacement.open('xb') as old:
                        old.write(b'<title>Existing | original path</title>')
                    replacement_inode = replacement.stat().st_ino
                    before_restore = set(target.parent.iterdir())
                action('openTrash')
                restore = wait(lambda: next((row for row in state()['ui']['trashRows']
                                            if row['name'] == target.name and row['restore'].get('enabled')), None),
                               'the downloaded page is available to restore')
                desk.click(revealed, restore['restore'])
                if report['restore_keep_both']:
                    ui = wait(lambda: ui if (ui := state()['ui']).get('conflictOpened')
                              and ui['keepBoth']['enabled'] else None, 'Restore offers Keep Both')
                    assert not ui['replaceTask']['enabled']
                    desk.click(revealed, ui['keepBoth'])
                    target, = wait(lambda: set(replacement.parent.iterdir()) - before_restore,
                                   'Keep Both restores the download with a new name')
                    report['download']['restored'] = target.name
                restored = wait(lambda: target.is_file() and not state()['task_busy'] and not state()['busy']
                                and visible('visibleRows', 'name', target.name), 'the downloaded HTML returns')
                assert target.stat().st_ino == inode and target.read_bytes() == content.encode()
                wait(located, 'the restored download is ready to open without another click', 5)
                wait(lambda: selection_frame(restored), 'the restored row is selected').save(desk.run/'restored.png')
                report['steps'].append('Restore from Trash selects the original downloaded HTML')
            desk.send('key', 'Return')
            focused('Downloaded | 新文件')
            if report['restore_keep_both']:
                assert replacement.stat().st_ino == replacement_inode
                assert replacement.read_bytes() == b'<title>Existing | original path</title>'
                report['steps'].append('Keep Both preserves the occupied path and Enter opens the restored HTML')
            if report['keep_both']:
                assert occupied.stat().st_ino == old_inode and occupied.read_bytes() == old_page
                report['steps'].append('Keep Both preserves the old HTML and Enter opens the new page')
            desk.send('key', 'ctrl+w')
            focused('Download history')
            activate_window_menu(desk.control, desk.run, revealed['id'], desk.send)
            wait(located, 'switching back keeps the downloaded HTML selected')
            report['steps'].append('Enter opens the downloaded HTML in the original Chrome window')
            if report['undo_restore']:
                assert not payload.exists() and not info.exists()
                restore_id = state()['task']['id']
                action('undoTask')
                wait(lambda: not target.exists() and not (s := state())['task_busy']
                     and s['task'].get('id') == restore_id and s['task'].get('state') == 'undone',
                     'Undo returns only the restored download to Trash')
                assert set(target.parent.iterdir()) == before_restore
                assert replacement.stat().st_ino == replacement_inode
                assert replacement.read_bytes() == b'<title>Existing | original path</title>'
                assert payload.stat().st_ino == inode and payload.read_bytes() == content.encode()
                assert info.read_bytes() == metadata
                action('openTrash')
                returned = wait(lambda: next((row for row in state()['ui']['trashRows']
                                              if row['name'] == replacement.name and row['restore'].get('enabled')), None),
                                'the original name is available to restore again')
                assert returned['location'] == restore['location'] == str(replacement)
                assert returned['deleted'] == restore['deleted'] and returned['deleted']
                report['download']['undo'] = dict(slot=payload.name, deleted=returned['deleted'], task=restore_id)
                report['steps'].append('Undo preserves the occupied file and returns the same download and deletion record')
                desk.click(revealed, returned['restore'])
                ui = wait(lambda: ui if (ui := state()['ui']).get('conflictOpened') and ui['keepBoth']['enabled']
                          else None, 'the occupied path still requires an explicit choice')
                assert not ui['replaceTask']['enabled']
                desk.click(revealed, ui['keepBoth'])
                wait(lambda: target.is_file() and not state()['task_busy'] and located(),
                     'the restored entry is reusable after Undo')
                assert target.stat().st_ino == inode and not payload.exists() and not info.exists()
                assert replacement.stat().st_ino == replacement_inode
                assert replacement.read_bytes() == b'<title>Existing | original path</title>'
        desk.send('key', 'ctrl+w')
        focused('Download history')
        wait(lambda: not any(w['id'] == revealed['id'] and w['mapped'] for w in desk.state()['windows']),
             'the reveal window closes')
        files_slot = 1
        assert target.read_bytes() == content.encode()
        desk.send('key', 'ctrl+w')
        focused('Alpha | downloaded')
        report['steps'].append('Chrome Show in folder selects the new file and closing Files returns to Chrome')
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    if report['move_download']:
        wait(lambda: {r['name'] for r in state()['rows']} == set(existing),
             'the original Downloads window drops the moved file')
        desk.send('key', 'ctrl+shift+h')
        fixture['recovery'].expect_tabs(desk.run, [home], 0)
    row = wait(lambda: visible('visibleRows', 'name', target.name), 'Files shows the renamed download')
    desk.click(desk.window(fixture['recovery'].FILES), row)
    desk.send('key', 'space')
    wait(lambda: (s := state()).get('preview', {}).get('name') == target.name
         and s['ui']['previewOpened'] and s['ui']['previewTextPrefix'] == content, 'Quick Look shows the new text')
    report['steps'].append('Downloads collision preserved original and Files previewed ' + target.name)

    desk.send('key', 'space')
    wait(lambda: not state()['ui']['previewVisible'], 'Space closes Quick Look')
    desk.send('key', 'space')
    wait(lambda: (s := state())['ui']['previewOpened'] and s['ui']['previewTextPrefix'] == content,
         'Space reopens the same selection without another click')
    desk.send('key', 'Escape')
    wait(lambda: not state()['ui']['previewVisible'], 'Escape closes Quick Look')
    if report['move_download']:
        desk.send('key', 'alt+Left')
        fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    desk.send('key', 'alt+Left')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    report['steps'].append('Space toggles Quick Look and Back returns to Home')

    retained = downloads/(RICH_FOLDER if report['rich_copy'] else 'archive')
    retained.mkdir()
    # Pass a real path through both Wayland clipboard owners. The browser
    # must provide a fresh selection before Files navigates from Home.
    desk.send('key', 'ctrl+alt+l')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    desk.send('key', 'ctrl+l')
    wait(lambda: state()['ui'].get('addressLabel') == str(downloads), 'editable Downloads path')

    copy_selection('Files')
    desk.send('key', 'Escape', 'key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | downloaded')
    desk.send('key', 'shift+Tab', 'key', 'ctrl+a', 'key', 'ctrl+v')
    focused('Alpha | ' + str(downloads))
    desk.send('key', 'ctrl+z')
    focused('Alpha | a')
    desk.send('key', 'ctrl+shift+Z' if desk.remote else 'ctrl+shift+z')
    focused('Alpha | ' + str(downloads))
    desk.send('key', 'ctrl+a')
    copy_selection('Chrome')
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    desk.send('key', 'ctrl+l', 'key', 'ctrl+v', 'key', 'Return')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    report['steps'].append('Files → Chrome paste, undo, redo → Files opens the copied path')

    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | ' + str(downloads))
    # Only Chrome has ever offered this path. A stale Files clipboard or
    # the preceding Chrome copy must not satisfy the post-exit paste.
    if report['rich_copy']:
        desk.send('key', 'Tab', 'key', 'Tab')
        focused('Alpha | rich editor')
    else:
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', '/archive')
        focused('Alpha | ' + str(retained))
    desk.send('key', 'ctrl+a')
    copy_selection('Chrome before exit')
    wait(lambda: desk.control.request('metrics')['clipboard_snapshot_formats'] > 0,
         'the compositor captures the final Chrome selection')
    desk.send('key', 'ctrl+w')

    def returned_to_files():
        windows = [w for w in desk.control.state()['state']['windows'] if w['mapped']]
        return not any(w['app_id'] == 'google-chrome' for w in windows) and any(
            w['id'] == files['id'] and w['active'] for w in windows)

    wait(returned_to_files, 'closing the last Chrome tab restores Files focus')
    wait(lambda: state()['ui']['listingFocused'] and state()['ui']['rootActive'],
         'the Files list has received keyboard focus after Chrome closes')
    desk.send('key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    report['steps'].append('Closing the last Chrome tab returns keyboard focus to Files')
    chrome_pid = report['window_pid'][1]
    wait(lambda: not Path(f'/proc/{chrome_pid}').exists(), 'the Chrome clipboard owner exits')
    desk.send('key', 'ctrl+l', 'key', 'ctrl+v')
    wait(lambda: state()['ui'].get('addressText') == str(retained),
         'Files receives the final Chrome path after the browser process exits')
    desk.send('key', 'Return')
    fixture['recovery'].expect_tabs(desk.run, [retained], 0)
    report['steps'].append('Files opens the final clipboard path after the Chrome process exits')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--drag-text', action='store_true',
                        help='drag over part of a text line and paste the selection into another tab')
    parser.add_argument('--rich-copy', action='store_true',
                        help='copy a formatted path from a web editor before Chrome exits')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--live-default', action='store_true',
                        help='switch the PNG default to Chrome and back in one live Files window')
    parser.add_argument('--mixed-paths', action='store_true',
                        help='use literal escapes and real alternative paths for the Open With selection')
    parser.add_argument('--mixed', action='store_true', help='explicitly open HTML and PNG together in Chrome')
    parser.add_argument('--cold-open', action='store_true',
                        help='start a fresh browser profile by opening the first two HTML files together')
    parser.add_argument('--close-to-files', action='store_true',
                        help='close Chrome immediately after opening from Files and check focus before restoring')
    parser.add_argument('--close-minimized', action='store_true',
                        help='close the minimized Chrome window from the Dock while editing the other window')
    parser.add_argument('--cycle-windows', action='store_true',
                        help='cancel and confirm same-app window switches while editing in Chrome')
    parser.add_argument('--reopen-window', action='store_true',
                        help='restore a closed window with two local pages and type into each tab')
    parser.add_argument('--replace-selection', action='store_true',
                        help='replace a two-file selection with a single file and cancel the next request')
    parser.add_argument('--pick-multiple', action='store_true',
                        help='Ctrl-click non-adjacent files and verify both names and complete contents in Chrome')
    parser.add_argument('--click-open', action='store_true',
                        help='click the page file button, double-click its folder, select the file and click Open')
    parser.add_argument('--click-cancel', action='store_true',
                        help='click Cancel on the reopened chooser and check file retention and focus')
    parser.add_argument('--cancel-picker', action='store_true',
                        help='cancel a second file selection and verify the page keeps the original file')
    parser.add_argument('--pick-by-path', '--pick-file-path', action='store_true',
                        help='type the full folder path in the Chrome file chooser before selecting')
    parser.add_argument('--pick-file', action='store_true',
                        help='read a local file through the native chooser in a Chrome page')
    parser.add_argument('--nested-scroll', action='store_true',
                        help='reverse a nested wheel scroll and click the revealed button')
    parser.add_argument('--page-zoom', action='store_true',
                        help='zoom the Chrome document in and out and reset while editing a field')
    parser.add_argument('--find-in-page', action='store_true',
                        help='find page text and copy the selected match into a different tab')
    parser.add_argument('--cut-between-tabs', action='store_true',
                        help='cut part of one input, paste into another tab and undo both edits independently')
    parser.add_argument('--reorder-tabs', action='store_true',
                        help='move the edited tab left and right and check both tab positions and focus')
    parser.add_argument('--multi-open', action='store_true',
                        help='open two selected HTML files together alongside two edited Chrome tabs')
    parser.add_argument('--require-visible', action='store_true',
                        help='also require the visible window to receive the page after minimizing the other')
    parser.add_argument('--refocus-visible', action='store_true',
                        help='explicitly focus the remaining visible window before opening from Files')
    parser.add_argument('--one-minimized', action='store_true',
                        help='open a file while the last edited Chrome window alone is minimized')
    parser.add_argument('--minimized-windows', action='store_true',
                        help='open a file with both regular Chrome windows minimized')
    parser.add_argument('--minimized-open', action='store_true',
                        help='open the relative image page with two edited Chrome tabs minimized')
    parser.add_argument('--relative-image', action='store_true',
                        help='open a nested HTML document and verify its relative PNG loads in Chrome')
    parser.add_argument('--decoded-sibling', action='store_true',
                        help='place another real HTML page at the path produced by decoding the filename twice')
    parser.add_argument('--numbered-download', action='store_true',
                        help='download a name containing + and %%2F with the first numbered copy already present')
    parser.add_argument('--undo-restore', action='store_true',
                        help='undo a Keep Both restore after opening the page and check the original Trash record')
    parser.add_argument('--restore-keep-both', action='store_true',
                        help='restore a download when another HTML page occupies the original path')
    parser.add_argument('--restore-download', action='store_true',
                        help='move the downloaded HTML to Trash and restore it before reopening it')
    parser.add_argument('--keep-both', action='store_true',
                        help='move the download over a same-named HTML file and choose Keep Both')
    parser.add_argument('--move-download', action='store_true',
                        help='move the selected download to Home before opening it in Chrome')
    parser.add_argument('--rename-download', action='store_true',
                        help='rename a downloaded HTML file in Files before reopening it in Chrome')
    reveal = parser.add_mutually_exclusive_group()
    reveal.add_argument('--switch-reveal', action='store_true',
                        help='switch to the original Files window before the new reveal window maps')
    reveal.add_argument('--expire-reveal', action='store_true',
                        help='hold the new Files process until the Show in folder grant expires')
    parser.add_argument('--open-download', action='store_true',
                        help='open the saved HTML with Ctrl+O in Chrome before revealing it in Files')
    parser.add_argument('--reopen-download', action='store_true',
                        help='download HTML and open it in Chrome from the revealed Files selection')
    parser.add_argument('--show-download', action='store_true',
                        help='exercise Show in folder in the Chrome 151 download history via the system portal')
    parser.add_argument('--video', action='store_true', help='test HTML video fullscreen with FFmpeg and xwd')
    parser.add_argument("--mouse-exit", action="store_true", help="click fullscreen video to exit")
    parser.add_argument('--viewer', action='store_true', help='test video or window switching through the browser viewer')
    parser.add_argument('--standard', action='store_true',
                        help='probe standard viewer mode against the same lossless restoration requirement')
    parser.add_argument('--mbps', type=float, help='limit viewer WebSocket bandwidth with 90 ms round-trip delay')
    args = parser.parse_args()
    if args.drag_text and args.viewer:
        parser.error('--drag-text requires local or --remote-input pointer events')
    if args.nested_scroll and args.viewer:
        parser.error('--nested-scroll requires local or --remote-input wheel events')
    if args.close_minimized and (args.close_to_files or args.reopen_window):
        parser.error('--close-minimized requires a single page in the second window')
    if args.replace_selection:
        args.pick_multiple = args.click_cancel = True
    if args.pick_multiple:
        args.click_open = True
    if args.click_open and args.pick_by_path:
        parser.error('--click-open uses mouse navigation instead of --pick-by-path')
    if args.click_open:
        args.pick_file = True
    if args.click_cancel:
        args.cancel_picker = True
    if args.pick_by_path or args.cancel_picker:
        args.pick_file = True
    if args.live_default or args.mixed_paths:
        args.mixed = True
    if args.undo_restore:
        args.restore_keep_both = True
    if args.restore_keep_both:
        args.restore_download = True
    if args.keep_both:
        args.move_download = True
    if args.open_download or args.rename_download or args.move_download or args.restore_download:
        args.reopen_download = True
    if args.reopen_download or args.expire_reveal or args.switch_reveal:
        args.show_download = True
    if args.show_download and args.viewer:
        parser.error('--show-download uses the fixed native test viewport, with optional --remote-input')
    if args.mouse_exit and not args.video:
        parser.error("--mouse-exit requires --video")
    if args.mbps is not None and not (args.viewer and math.isfinite(args.mbps) and 0.01 <= args.mbps <= 1000):
        parser.error('--mbps requires --viewer and a rate from 0.01 to 1000')
    if args.standard and not args.viewer:
        parser.error('--standard requires --viewer')
    if args.viewer and (not (args.video or args.cycle_windows) or args.remote_input):
        parser.error('--viewer requires --video or --cycle-windows and owns the remote connection')
    base = Path(tempfile.mkdtemp(prefix='chrome-file-tabs-', dir=fixture['ROOT']/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()
    report = dict(passed=False, remote=args.remote_input or args.viewer, viewer=args.viewer, steps=[],
                  version=subprocess.check_output([chrome, '--version'], text=True).strip(),
                  pages=[('Alpha 中文 #1.html', 'Alpha', 'a'), ('Beta 中文 #2 ?100%2F.html', 'Beta', 'b')])
    if args.decoded_sibling:
        report['pages'][1] = ('Beta 中文 #2 ?100%2FReport%20%23%3F%2B.html', 'Beta', 'b')
    report['drag_text'] = args.drag_text
    report['rich_copy'] = args.rich_copy
    report['cold_open'] = args.cold_open
    report['cycle_windows'] = args.cycle_windows
    report['close_minimized'] = args.close_minimized
    report['close_to_files'] = args.close_to_files
    report['reopen_window'] = args.reopen_window or args.close_to_files
    report['nested_scroll'] = args.nested_scroll
    report['page_zoom'] = args.page_zoom
    report['find_in_page'] = args.find_in_page
    report['cut_between_tabs'] = args.cut_between_tabs
    report['reorder_tabs'] = args.reorder_tabs
    report['live_default'] = args.live_default
    report['numbered_download'] = args.numbered_download
    report['switch_reveal'] = args.switch_reveal
    report['expire_reveal'] = args.expire_reveal
    report['open_download'] = args.open_download
    report['reopen_download'] = args.reopen_download
    report['rename_download'] = args.rename_download
    report['move_download'] = args.move_download
    report['keep_both'] = args.keep_both
    report['restore_download'] = args.restore_download
    report['restore_keep_both'] = args.restore_keep_both
    report['undo_restore'] = args.undo_restore
    download_name, existing, _, content = download_case(args.numbered_download, args.reopen_download)
    (home/DOWNLOADS).mkdir()
    for name, data in existing.items():
        (home/DOWNLOADS/name).write_text(data, encoding='utf-8')
    if args.video:
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=blue:s=320x180:r=24:d=1[b];color=red:s=320x180:r=24:d=1[r];'
                        '[b][r]concat=n=2:v=1:a=0[base];color=white:s=20x32:r=24:d=2[bar];'
                        '[base][bar]overlay=x=150*t:y=48', '-c:v', 'libx264', '-threads', '1',
                        str(home/'video.mp4')], check=True)
    originals = {}
    if args.pick_file:
        report['click_open'] = args.click_open
        report['click_cancel'] = args.click_cancel
        report['cancel_picker'] = args.cancel_picker
        report['pick_by_path'] = args.pick_by_path
        report['pick_file'] = ('01 ' if args.pick_multiple else '') + '测试 文件 #1 + %2F.txt'
        files = report['picker_files'] = {report['pick_file']: TEXT}
        report['selected_files'] = [report['pick_file']]
        if args.pick_multiple:
            if args.replace_selection:
                report['replacement_file'] = '02 替换 #2.txt'
                files[report['replacement_file']] = 'Replacement · 新内容'
            else:
                files['02 Unselected.txt'] = 'Must not be included'
            files['03 资料 ?2 %20.txt'] = 'Second · 另一份内容'
            report['selected_files'].append('03 资料 ?2 %20.txt')
        (home/'pick').mkdir()
        for name, text in files.items():
            selected = home/'pick'/name
            selected.write_text(text, encoding='utf-8')
            originals[selected.relative_to(home)] = selected.read_bytes()
    report['refocus_visible'] = args.refocus_visible
    report['require_visible'] = args.require_visible
    report['one_minimized'] = args.one_minimized or args.refocus_visible or args.require_visible
    report['minimized_windows'] = args.minimized_windows
    report['minimized_open'] = args.minimized_open
    if args.relative_image or args.minimized_open:
        from PIL import Image
        page = home/'本地 网页 #1 + %2F'/'文档 首页 #1.html'
        image = page.parent/'资源 图片'/'插图 #2 %20.png'
        image.parent.mkdir(parents=True)
        Image.new('RGB', (31, 19), 'blue').save(image)
        # A second decoding of the literal %20 must not load a different image.
        other = image.with_name(unquote(image.name))
        Image.new('RGB', (11, 7), 'red').save(other)
        src = quote(image.relative_to(page.parent).as_posix())
        page.write_text(f'''<!doctype html><meta charset="utf-8"><title>Loading</title>
<img onload="document.title='Relative image | '+this.naturalWidth+'x'+this.naturalHeight"
     onerror="document.title='Missing image'" src="{src}">''', encoding='utf-8')
        report['relative_page'] = str(page.relative_to(home))
        originals.update((path.relative_to(home), path.read_bytes()) for path in (page, image, other))
    if args.mixed:
        from application_model import install_fixture_entry
        from session_profile import SessionProfile
        from PIL import Image
        SessionProfile(profile).close()
        report['mixed'] = ['Mixed 文档.html', 'Picture.png']
        if args.mixed_paths:
            report['mixed'] = ['Mixed 文档 #1 + 100%2FReport.html', 'Picture 图片 #2 + 100%2FPhoto.png']
            # Extra decoding would open two other valid files inside subfolders.
            alternate = [unquote(name) for name in report['mixed']]
            for name in alternate:
                (home/name).parent.mkdir()
            fixture['local_page'](home/alternate[0], 'Wrong document')
            Image.new('RGB', (41, 29), 'red').save(home/alternate[1])
            originals.update((n, (home/n).read_bytes()) for n in alternate)
            report['mixed_alternatives'] = alternate
        fixture['local_page'](home/report['mixed'][0], 'Mixed document')
        Image.new('RGB', (23, 17), 'blue').save(home/report['mixed'][1])
        originals.update((n, (home/n).read_bytes()) for n in report['mixed'])
        probe = base/'picture.py'
        probe.write_text(f'''import sys
from pathlib import Path
sys.path.insert(0, {str(fixture['ROOT']/'scripts')!r})
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtWidgets import QApplication, QLabel
from PySide6.QtGui import QPixmap, QShortcut, QKeySequence
app = QApplication([sys.argv[0]])
app.setDesktopFileName('org.luma.PictureProbe')
image = QPixmap(sys.argv[1])
window = QLabel()
window.setPixmap(image)
window.resize(360, 240)
app.focusWindowChanged.connect(lambda active: window.setWindowTitle(
    Path(sys.argv[1]).name + ' %dx%d' % (image.width(), image.height())) if active else None)
close = QShortcut(QKeySequence('Ctrl+Q'), window)
close.activated.connect(app.quit)
window.show()
raise SystemExit(app.exec())
''')
        install_fixture_entry(profile/'data', 'org.luma.PictureProbe.desktop', 'Picture Probe',
                              [sys.executable, probe], file_argument=True, mime_types=('image/png',))
    if args.multi_open:
        report['multi_open'] = [('Gamma 报告 #3 + %2F.html', 'Gamma'), ('Sigma 结果 ?4 %20.html', 'Sigma')]
        for name, title in report['multi_open']:
            fixture['local_page'](home/name, title)
            originals[name] = (home/name).read_bytes()
    if args.decoded_sibling:
        # One extra URL decode would turn the literal %2F into a path separator.
        sibling = unquote(report['pages'][1][0])
        (home/sibling).parent.mkdir()
        originals[sibling] = b'<title>Wrong file | decoded twice</title>'
        (home/sibling).write_bytes(originals[sibling])
        report['decoded_sibling'] = sibling
    for name, title, _ in report['pages']:
        fixture['local_page'](home/name, title)
        if title == 'Beta':
            # Chrome can display the saved title before the reopened page
            # receives input. Wait for the fixture's own focused frame.
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<script>
document.querySelector('input').addEventListener('input', event => {
    if (event.target.value !== 'c') return;
    addEventListener('blur', () => { document.title = 'Beta | c'; }, {once:true});
    document.title = 'Beta | c focus';
    const link = document.createElement('a');
    link.href = '?view=full#chapter';
    link.textContent = 'Chapter';
    event.target.after(link);
});
addEventListener('pageshow', () => {
    function ready() {
        if (document.activeElement !== document.querySelector('input') || !document.hasFocus()) {
            requestAnimationFrame(ready);
            return;
        }
        if (location.search === '?view=full' && location.hash === '#chapter') {
            // pageshow can precede autofocus. Signal the handoff to Chrome
            // separately so a late autofocus cannot race the copy shortcut.
            addEventListener('blur', () => { document.title = 'Beta | linked'; }, {once:true});
            document.title = 'Beta | linked focus';
        } else {
            document.title = 'Beta | ready';
        }
    }
    requestAnimationFrame(ready);
});
</script>""")
        if args.nested_scroll and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write('''<div id="pane" style="width:240px;height:80px;overflow:auto;overscroll-behavior:contain">
<div style="height:80px;background:#ff00ff">Scroll here</div>
<button style="width:100%;height:80px;display:block">Continue editing</button>
</div>
<script>
{
    const pane = document.querySelector('#pane');
    const field = document.querySelector('input');
    pane.addEventListener('scroll', () => {
        if (scrollY || document.activeElement !== field || field.value !== 'b') return;
        if (pane.scrollTop === 0) document.title = 'Beta | scroll top';
        if (pane.scrollTop === pane.scrollHeight - pane.clientHeight) document.title = 'Beta | scroll bottom';
    });
    pane.querySelector('button').addEventListener('click', event => {
        if (!event.isTrusted || scrollY || pane.scrollTop !== pane.scrollHeight - pane.clientHeight) return;
        pane.remove();
        field.focus();
        document.title = 'Beta | scrolled click';
    });
}
</script>''')
        if args.drag_text and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write('''<style>
#pane ~ #sample { display:none; }
#sample { font:40px/80px monospace; width:10ch; background:#ff00ff; }
</style><div id="sample">xxLuma42yy</div>
<script>
document.querySelector('#sample').addEventListener('mouseup', event => {
    if (event.isTrusted) document.title = 'Beta | selected ' + getSelection().toString();
});
</script>''')
        if args.page_zoom and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<script>
document.querySelector('input').addEventListener('input', event => {
    const field = event.target;
    const width = innerWidth, ratio = devicePixelRatio;
    function resized() {
        if (document.activeElement !== field || field.value !== 'b') return;
        if (devicePixelRatio > ratio && innerWidth < width) document.title = 'Beta | zoom larger';
        if (devicePixelRatio < ratio && innerWidth > width) document.title = 'Beta | zoom smaller';
        if (devicePixelRatio === ratio && innerWidth === width) document.title = 'Beta | zoom original';
    }
    addEventListener('resize', resized);
    field.addEventListener('input', () => removeEventListener('resize', resized), {once:true});
}, {once:true});
</script>""")
        if args.find_in_page and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<p><a href="#match">LumaSearch</a></p>
<script>
const field = document.querySelector('input');
const result = document.querySelector('a');
field.addEventListener('blur', () => {
    if (field.value === 'b') document.title = 'Beta | find';
});
result.addEventListener('focus', () => { document.title = 'Beta | match'; });
field.addEventListener('focus', () => {
    if (field.value === 'b') document.title = 'Beta | b';
});
</script>""")
        if args.pick_file and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                if args.click_open:
                    page.write('''<style>input[type=file]::file-selector-button {
    background: #ff00ff; color: black; width: 200px; height: 52px;
}</style>''')
                    page.write('<input type="file" multiple>' if args.pick_multiple else '<input type="file">')
                else:
                    page.write('<input type="file" hidden>')
                page.write('''<script>
const picker = document.querySelector('input[type=file]');
document.querySelector('input').addEventListener('keydown', event => {
    if (event.key === 'o' && event.isTrusted) {
        event.preventDefault();
        picker.click();
    }
});
let chosen;
async function readFiles(files) {
    const rows = await Promise.all(files.map(async file => file.name + ' | ' + await file.text()));
    return rows.join(' | ');
}
picker.onchange = async () => {
    chosen = Array.from(picker.files);
    document.title = 'Browser read | ' + await readFiles(chosen);
};
picker.oncancel = async event => {
    const files = Array.from(picker.files);
    if (event.isTrusted && files.length === chosen.length && files.every((f, i) => f === chosen[i])) {
        document.title = 'Cancelled | ' + await readFiles(files);
    } else {
        document.title = 'Unexpected selection after cancellation';
    }
};
</script>''')
        if args.video and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<button>Play fullscreen</button><video muted loop src="video.mp4"></video>
<script>
const video = document.querySelector('video');
video.onclick = event => {
    if (event.isTrusted && document.fullscreenElement === video) {
        document.exitFullscreen().then(() => document.querySelector('button').focus());
    }
};
document.querySelector('button').onclick = () => {
    video.requestFullscreen();
    video.play();
};
document.onfullscreenchange = () => {
    const full = document.fullscreenElement === video;
    document.title = full ? 'Beta | video' : 'Beta | exited ' + document.querySelector('input').value;
    if (!full) video.pause();
};
</script>""")
        if title == 'Alpha':
            with (home/name).open('a', encoding='utf-8') as page:
                mime = 'text/html' if args.reopen_download else 'text/plain'
                page.write(f"""<a download="{download_name}" href="data:{mime};charset=utf-8,{quote(content)}">Download</a>
<script>
document.querySelector('a').addEventListener('click', e => {{
    if (e.isTrusted) document.title = 'Alpha | downloaded';
}});
</script>""")
                if args.rich_copy:
                    page.write(f"""<div contenteditable="true"
onfocus="document.title='Alpha | rich editor'"><b>{escape(str(home/DOWNLOADS))}/</b><i>{escape(RICH_FOLDER)}</i></div>""")
        originals[name] = (home/name).read_bytes()
    try:
        options = ('--profile', 'release', '--chromium-executable', str(chrome))
        if args.show_download or args.pick_file:
            options += ('--with-portal',)
            report['show_download'] = True
        if args.viewer:
            options += ('--remote-fixed-size',)
        with helpers.launch(run, home, profile, remote=args.remote_input or args.viewer, demo=False,
                            extra_env={'LUMA_FILES_STATE_PER_PROCESS': '1',
                                       'LUMA_COMPOSITOR_LOG': 'info,luma_compositor::xdg_activation=debug'}
                            if report.get('show_download') else None,
                            extra_args=options) as (_, session), ControlClient(session['runtime']) as control, ExitStack() as stack:
            viewer = proxy = link = None
            if args.viewer:
                from playwright.sync_api import sync_playwright
                driver = stack.enter_context(sync_playwright())
                browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                viewer = browser.new_page(viewport=dict(width=1280, height=896))
                report['viewer_mode'] = 'standard' if args.standard else 'hd'
                mode = 'low-bandwidth' if args.standard else 'hd'
                url = (run/'remote-url').read_text().strip()
                if args.mbps:
                    proxy = stack.enter_context(closing(FaultProxy(urlsplit(url).port, delay=.045,
                        bits_per_second=round(args.mbps*1_000_000), path='/websocket')))
                    report['network'] = dict(mbps=args.mbps, rtt_ms=90)
                    url = proxy.url(url)
                    losses = report['connection_losses'] = []
                    def save_loss(event):
                        losses.append(event)
                        # A replacement socket overwrites the gateway's last
                        # transport report when the session shuts down.
                        transport = run/'remote-transport.json'
                        if transport.exists():
                            (base/f'transport-loss-{len(losses)}.json').write_bytes(transport.read_bytes())

                    viewer.expose_function('recordLoss', save_loss)
                    viewer.add_init_script("""new MutationObserver(changes => {
                        for (const {target} of changes) {
                            const {healthReason, healthDetails} = target.dataset;
                            if (healthReason) window.recordLoss({
                                ms: performance.now(), healthReason, healthDetails
                            });
                        }
                    }).observe(document, {subtree:true, attributes:true, attributeFilter:['data-health-reason']})""")
                # Close the browser before the relay so teardown cannot
                # manufacture a transport failure in the viewer.
                stack.callback(browser.close)
                viewer.goto(viewer_url(url, mode))
                viewer.locator('body[data-state=connected]').wait_for(timeout=25000)
                viewer.wait_for_function('''() => {const c = document.querySelector("#desktop canvas");
                    return c?.width === 1280 && c.height === 800}''')
                report['viewer_size'] = viewer.locator('#desktop canvas').first.evaluate('c => [c.width,c.height]')
                assert report['viewer_size'] == [1280,800], report['viewer_size']
                if proxy:
                    link = proxy.latest()
                    assert link['channel'] == '/websocket' and link['bits_per_second'] == round(args.mbps*1_000_000)
            (profile/'config/user-dirs.dirs').write_text(f'XDG_DOWNLOAD_DIR="$HOME/{DOWNLOADS}"\n')
            (profile/'config/mimeapps.list').write_text(
                '[Default Applications]\ntext/html=org.luma.Chromium.desktop;\n'
                + ('image/png=org.luma.PictureProbe.desktop;\n' if args.mixed else ''))
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(helpers.Desktop(run, session, control, ViewerInput(viewer) if viewer else remote), home, report,
                         session if args.video else None, viewer, link, args.mouse_exit)
                if proxy:
                    assert proxy.latest() is link and sum(c['websocket'] for c in proxy.connections) == 1
                    assert viewer.locator('body[data-state=connected]').is_visible() and not losses, losses
            except Exception:
                if viewer:
                    viewer.locator('#desktop canvas').first.screenshot(path=run/'viewer-failure.png', timeout=3000)
                raise
            finally:
                if proxy:
                    report['sockets'] = sum(c['websocket'] for c in proxy.connections)
                    report['peak_queue_bytes'] = link['peak_queued_down']
                if remote:
                    remote.close(control)
        assert all((home/DOWNLOADS/name).read_bytes() == data.encode() for name, data in existing.items())
        assert all((home/name).read_bytes() == data for name, data in originals.items())
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
