#!/usr/bin/env python3
"""Exercise Chromium text-field paste with an unfinished Wayland copy."""
import argparse
from contextlib import contextmanager
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import runpy
import signal
import subprocess
import tempfile
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import record_bundle_seal, source_digests, wait
from validation_dock import activate_window
from validation_ime import chromium_input_events, editor_state
from validation_remote import ViewerInput, desktop_input, headless_viewer

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MIME = 'text/plain;charset=utf-8'
PLAIN = 'text/plain'
OFFER = re.compile(r'wl_data_device[@#]\d+\.selection\((nil|wl_data_offer[@#]\d+)\)')
POPUP = re.compile(r'(xdg_popup[@#]\d+)\.configure\((-?\d+), (-?\d+), (\d+), (\d+)\)')
REQUEST = re.compile(r'wl_data_offer[@#]\d+\.receive\(')
KEYBOARD_LEAVE = re.compile(r'wl_keyboard[@#]\d+\.leave\(')


def withdrawn_menu_result(preserved, menu_trace, transfers, publication):
    # The menu can already be gone by the time we measure a possible stale click.
    requests = len(REQUEST.findall(menu_trace))
    sends = sum(row['source_generation'] == publication for row in transfers)
    return dict(passed=preserved and requests == sends == 0, editor_text_preserved=preserved,
                requests_since_menu_open=requests, source_sends=sends)


def report_paste_error(result, error):
    """Report observed failures even when the first assertion or a later probe aborts."""
    result['error'] = str(error)
    if not result.get('require_sensitive_menu_preservation'):
        return
    failed = []
    if result.get('transfer', {}).get('editor_text_preserved') is False:
        failed.append('live_empty' if result['sensitive_menu_live_empty'] else 'withdrawn_during_read')
    for name, case in result.get('menu_boundaries', {}).items():
        if case.get('passed') is False:
            failed.append(name)
    if result.get('source_exit', {}).get('editor_text_preserved') is False:
        failed.append('source_exit')
    if failed:
        result['menu_preservation_failures'] = failed
        details = 'Failed selection checks: ' + ', '.join(failed)
        result['error'] += f' ({details})'
        error.add_note(details)


def paste_events_from_trace(trace):
    events = []
    for item in chromium_input_events(trace.splitlines()):
        if item['type'] != 'paste' and item.get('inputType') != 'insertFromPaste':
            continue
        row = {key: item.get(key) for key in ('type', 'entryFocused', 'documentFocused', 'inputType')}
        if 'pasteSelection' in item:
            length, start, end = item['pasteSelection']
            assert all(type(x) is int for x in (length, start, end)) and 0 <= start <= end <= length
            row['pasteSelection'] = [length, start, end]
        events.append(row)
    return events


def launch_desktop_browser(desk, desktop_id, binary, page, result, *, pointer_geometry=False):
    """Start a packaged browser through the session's normal application launcher."""
    query = '?luma-input-trace=1'
    if result.get('paste_probe'):
        query += '&luma-paste-probe=' + result['paste_probe']
    if pointer_geometry:
        query += '&luma-pointer-geometry=1'
    argv = [
        '/usr/bin/env', 'WAYLAND_DEBUG=client', str(binary),
        '--ozone-platform=wayland', '--disable-gpu', '--enable-logging=stderr',
        '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
        '--disable-component-update', '--password-store=basic', '--window-size=640,480',
        '--user-data-dir=' + str(desk.run / 'chromium-profile'),
        '--app=' + page.as_uri() + query,
    ]
    install_fixture_entry(desk.run / 'data', desktop_id, 'Luma Browser Clipboard Probe', argv, visible=True)
    desk.request_app(desktop_id)

    def owned_window():
        for window in desk.state()['windows']:
            if (window['role'] != 'application' or window['backend'] != 'wayland'
                    or not window['mapped'] or not window['title'].startswith('Luma Chromium')
                    or not window.get('launch_instance_generation')):
                continue
            launches = SESSION['read'](desk.run / 'application-service-state.json').get('launches', [])
            for launch in launches:
                if (launch['desktop_id'] == desktop_id and launch['pid'] == window['pid']
                        and launch['instance_generation'] == window['launch_instance_generation']):
                    return window, launch

    window, launch = wait(owned_window, 'the Launcher-owned browser window maps on Wayland', 15)
    assert Path('/proc', str(window['pid']), 'exe').resolve(strict=True) == binary
    trace = desk.run / 'applications' / launch['instance'] / 'output.log'
    assert trace.is_file()
    (desk.run / 'chromium.log').symlink_to(trace.relative_to(desk.run))

    def dock_row():
        diagnostic = SESSION['read'](desk.run / 'shell-state.json')
        return next((row for row in diagnostic.get('dock_applications', [])
                     if window['id'] in row['window_ids']), None)

    row = wait(dock_row, 'the launched browser appears in the Dock')
    result['launcher'] = dict(desktop_id=desktop_id, window=window['id'],
                              instance_generation=window['launch_instance_generation'],
                              dock_id=row['id'], binary_sha256=hashlib.file_digest(binary.open('rb'), 'sha256').hexdigest())
    result['checks'].append({'name': 'the normal Launcher starts the selected packaged browser and the Dock owns its window'})


def exercise(desk, source, result, exposed_control, late_copy, retirement_control, ordinary_publication,
             sensitive_menu_control=False, require_sensitive_menu_preservation=False,
             sensitive_menu_live_empty=False, sensitive_menu_streaming=False,
             sensitive_menu_alternate=False, sensitive_menu_source_exit=False,
             sensitive_menu_one_shot=False, sensitive_menu_boundaries=False,
             sensitive_menu_pointer=False):
    run, session, control = desk.run, desk.session, desk.control
    trace = run / 'chromium.log'
    payload = run / 'copy.txt'
    text = 'Text provided after capture'
    payload.write_text(text)
    original = 'Selected text before paste'
    pointer_origin = None

    def events(offset):
        with trace.open('rb') as log:
            log.seek(offset)
            return log.read().decode(errors='replace')

    def offered(offset):
        matches = OFFER.findall(events(offset))
        return matches[-1] if matches else None

    def window(prefix):
        return next((w for w in desk.state()['windows'] if w['title'].startswith(prefix)
                     and w['mapped'] and w['visible'] and w['buffer']), None)

    def activate(target):
        activate_window(control, run, target['id'], desk.send)

    def clipboard_generation():
        return control.request('metrics')['clipboard_generation']

    def publish(contents=payload, *, plain_fallback=None):
        shortcut = 'Tab' if ordinary_publication else 'ctrl+c'
        activate(probe)
        focused = source.wait(lambda s: s if s['keyboard_focus'] else None, 'source has keyboard focus', 3)
        desk.send('key', shortcut)
        source.wait(lambda s: s['input_serial'] != focused['input_serial'], 'copy receives a real keyboard serial', 3)
        before = clipboard_generation()
        source.command('hold-send', MIME)
        marker = ('application/x-luma-sensitive', contents) if sensitive_menu_control else ()
        fallback = (PLAIN, plain_fallback) if plain_fallback else ()
        publication = source.command('offer', MIME, contents, *marker, *fallback)['source']['generation']
        generation = wait(lambda: current if (current := clipboard_generation()) > before else None,
                          'current source is accepted')
        if not (ordinary_publication and exposed_control):
            source.wait(lambda s: any(job['source_generation'] == publication and job['active']
                                      for job in s['send']['transfers']),
                        'compositor starts reading the new clipboard', 3)
        return generation

    def publish_ready():
        generation = publish()
        source.command('resume-send')
        offset = trace.stat().st_size
        activate(chrome)
        offer = wait(lambda: (selected := offered(offset)) not in (None, 'nil') and selected,
                     'an available copy is advertised before the menu opens')
        return generation, offer

    def seed_editor():
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', original)
        wait(lambda: window('Luma Chromium | ' + original), 'the editor has a fresh selection for the next paste')

    def open_menu(screenshot):
        nonlocal pointer_origin
        offset = trace.stat().st_size
        if sensitive_menu_pointer:
            desk.send('key', 'ctrl+a')
            geometry = next(event['entryBounds']
                            for event in chromium_input_events(reversed(events(0).splitlines()))
                            if event.get('entryBounds'))
            x, y, width, height = geometry
            point = (x + min(48, width / 2), y + height / 2)
            if pointer_origin is None:
                inset = chrome['geometry_offset']
                probe = (round(chrome['x'] - inset['x'] + point[0]),
                         round(chrome['y'] - inset['y'] + point[1]))
                desk.send('mousemove', *probe)
                motion = wait(lambda: next((event['pointerPoint']
                                            for event in chromium_input_events(events(offset).splitlines())
                                            if event.get('pointerPoint')), None),
                              'the browser reports the pointer position in its content')
                pointer_origin = tuple(a - b for a, b in zip(probe, motion, strict=True))
            target = (round(a + b) for a, b in zip(point, pointer_origin, strict=True))
            desk.send('mousemove', *target, 'click', 3)
            wait(lambda: any(event['type'] == 'pointerdown' and event['target'] == 'entry'
                             for event in chromium_input_events(events(offset).splitlines())),
                 'the right click reaches the editor')
        else:
            desk.send('key', 'ctrl+a')
            desk.send('key', 'shift+F10')
        def geometry():
            matches = POPUP.findall(events(offset))
            return matches[-1] if matches else None
        popup, x, y, width, height = wait(geometry, 'the native Chromium menu has a configured popup', 3)
        assert int(width) > 120 and int(height) > 125
        if screenshot is not None:
            if isinstance(desk.remote, ViewerInput):
                desk.remote.canvas.screenshot(path=str(run / screenshot))
            else:
                capture(session['display'], session['xauthority'], run / screenshot, session['host_window'])
        return offset, popup, int(x), int(y)

    def click_paste(menu):
        _, _, x, y = menu
        chrome = window('Luma Chromium |')
        offset = chrome['geometry_offset']
        # In the English Chromium text-field menu, Paste is the third row after Cut and Copy.
        # The completed-transfer control asserts that this exact row inserts the expected bytes.
        assert desk.state()['outputs'][0]['scale'] == 1
        desk.send('mousemove', chrome['x'] - offset['x'] + x + 38,
                  chrome['y'] - offset['y'] + y + 90, 'click', 1)

    def close_menu(menu):
        offset, popup, _, _ = menu
        if f'{popup}.destroy()' not in events(offset):
            desk.send('key', 'Escape')
        wait(lambda: f'{popup}.destroy()' in events(offset), 'the native menu is dismissed', 3)

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    def prepare_sensitive_menu(contents=payload, screenshot=None):
        generation = publish(contents)
        publication = source.state()['source']['generation']
        offset = trace.stat().st_size
        activate(chrome)
        offer = wait(lambda: (selection := offered(offset)) not in (None, 'nil') and selection,
                     'the browser gets the sensitive source')
        seed_editor()
        return generation, publication, offer, open_menu(screenshot)

    def wait_empty_read(publication, menu):
        sends = source.wait(lambda state: [row for row in state['send']['transfers']
                                           if row['source_generation'] == publication and row['active']],
                            'the browser requests clipboard data before the source finishes', 3)
        assert all(row['bytes'] == 0 and row['mime'] == MIME for row in sends), sends
        assert REQUEST.search(events(menu[0]))
        return sends

    def document_paste_events(offset):
        return paste_events_from_trace(events(offset))

    def observe_preserved_selection():
        current = window('Luma Chromium |')
        assert current['id'] == chrome['id']
        observed = editor_state(run, 'chromium', current)['text']
        assert observed is not None, 'the browser input trace contains an editor value'
        if observed == original:
            desk.send('key', 'v')
            wait(lambda: (current := window('Luma Chromium | v')) and current['id'] == chrome['id'],
                 'a real key replaces the still-selected original text', 3)
        return observed == original, len(observed)

    def exercise_sensitive_boundaries():
        boundaries = result['menu_boundaries'] = {}
        generation, publication, offer, menu = prepare_sensitive_menu()
        source.command('retire-source')
        source.command('sync')
        wait(lambda: clipboard_generation() > generation and offered(menu[0]) == 'nil'
             and f'{offer}.destroy()' in events(menu[0]), 'the source is withdrawn before Paste is chosen', 3)
        dismissed_by_compositor = f'{menu[1]}.popup_done()' in events(menu[0])
        if dismissed_by_compositor:
            wait(lambda: f'{menu[1]}.destroy()' in events(menu[0]),
                 'the browser closes the withdrawn menu', 3)
        dismissed = f'{menu[1]}.destroy()' in events(menu[0])
        command_offset = trace.stat().st_size
        if not dismissed:
            click_paste(menu)
            # Disabled commands can leave a native menu open.
            time.sleep(.35)
            close_menu(menu)
        restored, length = observe_preserved_selection()
        transfers = source.command('sync')['send']['transfers']
        boundaries['withdrawn_before_action'] = dict(
            **withdrawn_menu_result(restored, events(menu[0]), transfers, publication),
            editor_text_length=length, menu_dismissed_by_withdrawal=dismissed,
            popup_done=dismissed_by_compositor,
            requests=len(REQUEST.findall(events(command_offset))), paste_events=document_paste_events(command_offset))
        if boundaries['withdrawn_before_action']['passed']:
            record('withdrawing the source before Paste preserves the editor without a read or source send')

        empty = run / 'empty-after-focus-change.txt'
        empty.touch()
        generation, publication, _, menu = prepare_sensitive_menu(empty)
        command_offset = trace.stat().st_size
        click_paste(menu)
        wait_empty_read(publication, menu)
        focus_offset = trace.stat().st_size
        activate(probe)
        wait(lambda: KEYBOARD_LEAVE.search(events(focus_offset)), 'Chromium loses Wayland keyboard focus', 3)
        source.command('resume-send')
        source.wait(lambda s: (rows := [row for row in s['send']['transfers']
                                       if row['source_generation'] == publication])
                    and all(not row['active'] and row['bytes'] == 0 for row in rows),
                    'the original source finishes empty after focus changes', 3)
        time.sleep(.35)
        assert clipboard_generation() == generation
        before_refocus = document_paste_events(command_offset)
        activate(chrome)
        time.sleep(.35)
        restored, length = observe_preserved_selection()
        boundaries['focus_changed_before_eof'] = dict(
            passed=restored, editor_text_length=length, paste_events_before_refocus=before_refocus,
            paste_events=document_paste_events(command_offset))
        if restored:
            record('the native Paste command preserves the editor when focus changes before an empty read ends')

    def exercise_sensitive_source_exit():
        generation, publication, offer, menu = prepare_sensitive_menu(screenshot='source-exit-menu.png')
        click_paste(menu)
        sends = wait_empty_read(publication, menu)

        source.process.terminate()
        assert source.process.wait(timeout=3) == -signal.SIGTERM
        wait(lambda: clipboard_generation() > generation, 'the compositor clears the departed source')
        wait(lambda: offered(menu[0]) == 'nil' and f'{offer}.destroy()' in events(menu[0]),
             'the browser drops the clipboard offer from the departed source')
        time.sleep(.35)
        current = window('Luma Chromium |')
        assert current['id'] == chrome['id']
        observed = editor_state(run, 'chromium', current)['text']
        assert observed is not None, 'the browser input trace contains an editor value'
        exit_result = result['source_exit'] = {
            'returncode': source.process.returncode,
            'pending_sends': sends,
            'offer_destroyed': True,
            'editor_text_length': len(observed),
            'editor_text_preserved': observed == original,
        }
        if result.get('paste_probe'):
            exit_result['paste_events'] = document_paste_events(menu[0])
        if exit_result['editor_text_preserved']:
            desk.send('key', 'v')
            wait(lambda: (current := window('Luma Chromium | v')) and current['id'] == chrome['id'],
                 'a real key replaces the original selection after the source exits', 3)
            record('the original selection survives when the source process exits during a menu paste')
        return exit_result['editor_text_preserved']

    def exercise_sensitive_alternate():
        empty = run / 'empty-preferred.txt'
        empty.touch()
        alternate = run / 'sensitive-alternate.txt'
        checks = result['alternate_formats'] = []
        sample = '备用剪贴板文本 Luma. '.encode()
        for stalled, content in ((False, sample), (False, sample * 5200),
                                 (True, sample), (True, sample * 5200)):
            alternate.write_bytes(content)
            generation = publish(payload if stalled else empty, plain_fallback=alternate)
            publication = source.state()['source']['generation']
            offset = trace.stat().st_size
            activate(chrome)
            wait(lambda: offered(offset) not in (None, 'nil'), 'the sensitive text representations are offered')
            seed_editor()
            menu = open_menu(f'alternate-menu-{len(content)}-held-{stalled}.png')
            click_paste(menu)
            started = time.monotonic()

            def transfers():
                return [row for row in source.state()['send']['transfers']
                        if row['source_generation'] == publication]

            source.wait(lambda _: any(row['mime'] == MIME and row['active'] for row in transfers()),
                        'the real browser requests the held preferred representation', 3)
            assert not any(row['mime'] == PLAIN for row in transfers())
            if not stalled:
                source.command('resume-send')
            marker = f'LUMA_PROBE_LARGE_TEXT {len(content)} {hashlib.sha256(content).hexdigest()}'

            def paste_outcome():
                editor = window('Luma Chromium |')
                if not editor or editor['id'] != chrome['id']:
                    return None
                if len(content) >= 65536 and marker in events(menu[0]):
                    return 'complete'
                if editor['title'] == 'Luma Chromium |':
                    return 'cleared'
                if (len(content) < 65536 and editor['title'] != 'Luma Chromium | ' + original
                        and editor_state(run, 'chromium', editor)['text'] == content.decode()):
                    return 'complete'

            try:
                outcome = wait(paste_outcome, 'the original editor processes the alternate-format paste', 4)
            except AssertionError:
                if not stalled:
                    raise
                outcome = 'pending'
            elapsed_ms = round((time.monotonic() - started) * 1000)
            sizes = [row['bytes'] for row in transfers() if row['mime'] == PLAIN]
            passed = outcome == 'complete' and len(content) in sizes
            checks.append(dict(passed=passed, outcome=outcome, bytes=len(content), fallback_transfers=sizes,
                               primary_stalled=stalled, elapsed_ms=elapsed_ms))
            assert clipboard_generation() == generation and source.state()['source']['offered']
            if stalled:
                source.command('resume-send')
                if outcome == 'pending':
                    wait(lambda: window('Luma Chromium | ' + text), 'the old read completes when its source resumes')
                if passed:
                    send_sizes = source.wait(lambda _: [(row['mime'], row['bytes']) for row in rows]
                                             if (rows := transfers()) and all(not row['active'] for row in rows)
                                             else None, 'the original source closes both sends')
                    send_counts = Counter(send_sizes)
                    assert (set(send_counts) == {(MIME, 0), (PLAIN, len(content))}
                            and send_counts[MIME, 0] == send_counts[PLAIN, len(content)]), send_sizes
                    checks[-1]['source_sends'] = send_sizes
            if passed:
                record('a sensitive menu paste accepts the nonempty alternate text representation',
                       bytes=len(content), primary_stalled=stalled)
        assert all(check['passed'] for check in checks), checks

    def exercise_sensitive_menu_finish(menu, publication, offer):
        def transfers():
            return [row for row in source.state()['send']['transfers']
                    if row['source_generation'] == publication and row['mime'] == MIME]

        source.wait(lambda _: any(row['active'] for row in transfers()),
                    'the source holds a real browser read open', 3)
        if not sensitive_menu_live_empty:
            source.command('retire-source')
            source.command('sync')
            wait(lambda: offered(menu[0]) == 'nil' and f'{offer}.destroy()' in events(menu[0]),
                 'Chromium processes offer withdrawal before the pending read completes', 3)
        started = time.monotonic()
        time.sleep(.30)
        assert any(row['active'] for row in transfers())
        finished = source.command('resume-send' if sensitive_menu_live_empty else 'abort-send')
        source.wait(lambda _: (rows := transfers()) and all(not row['active'] and row['bytes'] == 0 for row in rows),
                    'the held payload finishes with zero bytes', 3)
        result['transfer'] = dict(browser_requests=len(REQUEST.findall(events(menu[0]))),
                                  withdrawal_before_eof=not sensitive_menu_live_empty,
                                  hold_ms=round((time.monotonic() - started) * 1000),
                                  fixture_still_offering=finished['source']['offered'])
        selection_preserved = False
        if require_sensitive_menu_preservation:
            # Give the already closed pipe time to reach the renderer, then
            # prove that the original selection is still editable in place.
            time.sleep(.35)
            current = window('Luma Chromium |')
            assert current['id'] == chrome['id']
            observed = editor_state(run, 'chromium', current)['text']
            assert observed is not None, 'the browser input trace contains an editor value'
            selection_preserved = observed == original
            result['transfer']['editor_text_preserved'] = selection_preserved
            result['transfer']['editor_text_length'] = len(observed)
            assert 'nil' in OFFER.findall(events(menu[0]))
            assert f'{offer}.destroy()' in events(menu[0])
            if sensitive_menu_live_empty:
                assert source.state()['source']['offered']
                assert clipboard_generation() == generation
                wait(lambda: any(selection != 'nil' for selection in
                                 OFFER.findall(events(menu[0]).partition(f'{offer}.destroy()')[2])),
                     'the selected source remains available after the empty transfer')
            if selection_preserved:
                desk.send('key', 'v')
                wait(lambda: (current := window('Luma Chromium | v')) and current['id'] == chrome['id'],
                     'a real key replaces the still-selected original text', 3)
                record('the native Paste command leaves the original selection intact after an empty read')
        else:
            wait(lambda: (current := window('Luma Chromium |')) and current['id'] == chrome['id']
                 and current['title'] == 'Luma Chromium |', 'the empty read clears the selected text', 4)
            record('the native Paste command clears selected text after an empty read')
        result['transfer']['paste_events'] = document_paste_events(menu[0])

        publish()
        offset = trace.stat().st_size
        activate(chrome)
        wait(lambda: offered(offset) not in (None, 'nil'), 'the next sensitive copy is offered')
        seed_editor()
        menu = open_menu('completed-menu.png')
        click_paste(menu)
        wait(lambda: REQUEST.search(events(menu[0])), 'the same native Paste row reads a working copy')
        source.command('resume-send')
        current = wait(lambda: window('Luma Chromium | ' + text), 'completed sensitive text pastes normally')
        assert current['id'] == chrome['id'] and editor_state(run, 'chromium', current)['text'] == text
        if result.get('paste_probe'):
            positive = result['complete_paste_events'] = document_paste_events(menu[0])
            assert any(e['type'] == 'paste' and e.get('pasteSelection') == [len(original), 0, len(original)]
                       for e in positive), 'the probe must observe the full selection before the valid paste'
            assert any(e['type'] == 'input' and e['pasteSelection'][0] == len(text)
                       for e in positive), 'the probe must observe the successful replacement'
        record('the same native Paste command inserts complete text into the original window')
        if sensitive_menu_streaming:
            large = run / 'large-sensitive-copy.txt'
            content = b'Large sensitive clipboard test payload. ' * 2600
            large.write_bytes(content)
            large_generation = publish(large)
            publication = source.state()['source']['generation']
            if sensitive_menu_one_shot:
                source.command('send-once')
            offset = trace.stat().st_size
            activate(chrome)
            wait(lambda: offered(offset) not in (None, 'nil'), 'the larger sensitive copy is offered')
            menu = open_menu('streaming-menu.png')
            click_paste(menu)
            wait(lambda: REQUEST.search(events(menu[0])), 'the menu starts reading the large sensitive copy')
            source.command('resume-send')
            digest = hashlib.sha256(content).hexdigest()
            marker = f'LUMA_PROBE_LARGE_TEXT {len(content)} {digest}'
            try:
                wait(lambda: marker in events(menu[0]), 'the original browser editor receives the full large copy')
            finally:
                if sensitive_menu_one_shot:
                    sends = [row for row in source.state()['send']['transfers']
                             if row['source_generation'] == publication]
                    result['menu_one_shot'] = dict(bytes=len(content), sha256=digest, sends=sends,
                                                   browser_requests=len(REQUEST.findall(events(menu[0]))),
                                                   editor_digest_matches=marker in events(menu[0]),
                                                   generation_preserved=clipboard_generation() == large_generation)
            if sensitive_menu_one_shot:
                assert len(sends) == 1 and sends[0]['done'] and sends[0]['bytes'] == len(content), sends
                assert result['menu_one_shot']['browser_requests'] >= 2, result['menu_one_shot']
            assert window('Luma Chromium |')['id'] == chrome['id']
            record('a sensitive menu paste streams beyond the clipboard snapshot size without losing bytes',
                   bytes=len(content))
            if sensitive_menu_one_shot:
                started = time.monotonic()
                seed_editor()
                click_paste(open_menu(None))
                fresh = source.wait(lambda state: next((row for row in state['send']['transfers']
                                                       if row['id'] > sends[0]['id'] and row['done']
                                                       and row['source_generation'] == publication), None),
                                    'the next menu action requests the same source again', 3)
                result['menu_one_shot']['next_action'] = fresh
                result['menu_one_shot']['next_action_elapsed_ms'] = round((time.monotonic() - started) * 1000)
                assert fresh['bytes'] == 0 and clipboard_generation() == large_generation
                record('another native Paste reads independently from the same source')
        if sensitive_menu_alternate:
            exercise_sensitive_alternate()
        if sensitive_menu_boundaries:
            exercise_sensitive_boundaries()
        source_exit_preserved = exercise_sensitive_source_exit() if sensitive_menu_source_exit else True
        if require_sensitive_menu_preservation:
            assert selection_preserved, 'the native Paste command changed selected text after a zero-byte read'
            assert source_exit_preserved, 'the native Paste command changed selected text after the source exited'
            if sensitive_menu_boundaries:
                failures = [name for name, case in result['menu_boundaries'].items() if not case['passed']]
                assert not failures, f'the native Paste command failed boundary checks at {", ".join(failures)}'

    chrome = wait(lambda: window('Luma Chromium'), 'original Chromium editor maps')
    probe = wait(lambda: window('Luma Selection Probe'), 'Wayland source maps')
    activate(chrome)
    desk.send('type', '--clearmodifiers', original)
    chrome = wait(lambda: window('Luma Chromium | ' + original), 'original editor contains its selection text')

    contents = payload
    if sensitive_menu_live_empty:
        contents = run / 'empty-copy.txt'
        contents.touch()
    generation = publish(contents)
    publication = source.state()['source']['generation']
    offset = trace.stat().st_size
    activate(chrome)
    before = wait(lambda: offered(offset), 'browser sees the selection state before opening its menu')
    if late_copy:
        assert before == 'nil', before
        time.sleep(1.25)
        before = offered(offset)
        assert clipboard_generation() == generation
    menu = open_menu('pending-menu.png')
    click_paste(menu)
    if exposed_control:
        assert before != 'nil', before
        wait(lambda: REQUEST.search(events(menu[0])), 'the menu starts reading the unprepared source')
        if sensitive_menu_control:
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            exercise_sensitive_menu_finish(menu, publication, before)
            return
        source.command('retire-source')
        source.command('sync')
        source.command('abort-send')
        wait(lambda: window('Luma Chromium |') and window('Luma Chromium |')['title'] == 'Luma Chromium |',
             'the original editor is emptied after the source exits')
        record('the advertised incomplete selection enables Paste and can clear the text field')
        return

    assert before == 'nil', before
    close_menu(menu)
    assert not REQUEST.search(events(menu[0]))
    assert clipboard_generation() == generation
    assert window('Luma Chromium | ' + original)['active']
    assert source.state()['send']['active'] and source.state()['send']['bytes'] == 0
    record('the menu cannot start a transfer while the compositor reads the copy')

    offset = trace.stat().st_size
    source.command('resume-send')
    wait(lambda: (offer := offered(offset)) is not None and offer != 'nil', 'the completed copy is advertised')
    menu = open_menu('ready-menu.png')
    click_paste(menu)
    chrome = wait(lambda: window('Luma Chromium | ' + text), 'the same Paste row inserts the exact prepared text')
    assert REQUEST.search(events(menu[0]))
    close_menu(menu)
    record('the reopened menu pastes the completed copy into the original editor', window=chrome['id'])

    generation = publish()
    offset = trace.stat().st_size
    activate(chrome)
    wait(lambda: offered(offset) == 'nil', 'the replacement remains private while it is incomplete')
    if late_copy:
        time.sleep(1.25)
        assert offered(offset) == 'nil'
        assert clipboard_generation() == generation
    source.command('retire-source')
    source.command('sync')
    source.command('abort-send')
    assert clipboard_generation() > generation
    menu = open_menu('withdrawn-menu.png')
    click_paste(menu)
    close_menu(menu)
    assert not REQUEST.search(events(menu[0]))
    assert window('Luma Chromium | ' + text)['active']
    record('withdrawing an incomplete copy leaves pasted text intact on a later menu click')

    seed_editor()
    generation, old_offer = publish_ready()
    menu = open_menu('menu-before-withdrawal.png')
    source.command('retire-source')
    source.command('sync')
    assert clipboard_generation() > generation
    if retirement_control:
        wait(lambda: offered(menu[0]) == 'nil', 'the advertised copy is withdrawn with its menu open')
    else:
        wait(lambda: offered(menu[0]) not in (None, 'nil', old_offer),
             'the compositor takes over the selection with no empty offer')
        assert 'nil' not in OFFER.findall(events(menu[0]))
    click_paste(menu)
    close_menu(menu)
    expected = 'Luma Chromium |' if retirement_control else 'Luma Chromium | ' + text
    current = wait(lambda: (editor := window('Luma Chromium |')) and editor['title'] == expected and editor,
                   'the original editor receives the paste outcome after the source retires')
    assert current['id'] == chrome['id']
    if retirement_control:
        record('the existing menu clears selected text after the advertised source retires')
        return
    assert editor_state(run, 'chromium', current)['text'] == text
    record('the existing menu pastes the completed copy after the source retires')

    activate(probe)
    desk.send('key', 'F6')
    source.wait(lambda s: s['input_serial'], 'fixture receives a key before clearing the selection', 3)
    generation = clipboard_generation()
    source.command('clear-selection')
    source.command('sync')
    assert clipboard_generation() > generation
    offset = trace.stat().st_size
    activate(chrome)
    wait(lambda: offered(offset) == 'nil', 'an explicit clear discards the retained copy')
    seed_editor()
    menu = open_menu('explicit-clear-menu.png')
    click_paste(menu)
    close_menu(menu)
    assert not REQUEST.search(events(menu[0]))
    assert editor_state(run, 'chromium', window('Luma Chromium |'))['text'] == original
    record('explicitly clearing the clipboard removes the completed copy')

    if ordinary_publication:
        generation = publish()
        offset = trace.stat().st_size
        activate(chrome)
        wait(lambda: offered(offset) == 'nil', 'the incomplete source stays private')
        source.command('abort-send')
        wait(lambda: clipboard_generation() > generation, 'a confirmed empty selection is cleared')
        assert offered(offset) == 'nil' and source.state()['send']['active'] == 0
        menu = open_menu('empty-source-menu.png')
        click_paste(menu)
        close_menu(menu)
        assert not REQUEST.search(events(menu[0]))
        assert editor_state(run, 'chromium', window('Luma Chromium |'))['text'] == original
        record('a live source that finishes with no bytes never advertises a Paste action')

        empty = run / 'empty-utf8.txt'
        empty.touch()
        generation = publish(empty, plain_fallback=payload)
        offset = trace.stat().st_size
        activate(chrome)
        wait(lambda: offered(offset) == 'nil', 'the mixed text copy stays private during capture')
        source.command('resume-send')
        offer = wait(lambda: (value := offered(offset)) not in (None, 'nil') and value,
                     'the nonempty text fallback becomes available')
        mimes = re.findall(rf'{re.escape(offer)}\.offer\("([^"]+)"\)', events(offset))
        menu = open_menu('plain-fallback-menu.png')
        click_paste(menu)
        close_menu(menu)
        current = wait(lambda: (editor := window('Luma Chromium |'))
                       and editor['title'] in ('Luma Chromium |', 'Luma Chromium | ' + text) and editor,
                       'the original editor processes the native Paste command')
        observed = editor_state(run, 'chromium', current)['text']
        result['mixed_text_formats'] = {'advertised': mimes, 'pasted_fallback': observed == text}
        assert current['id'] == chrome['id'] and clipboard_generation() == generation
        assert PLAIN in mimes and MIME not in mimes and observed == text, result['mixed_text_formats']
        record('the menu pastes nonempty plain text when the preferred UTF-8 representation is empty')
        seed_editor()

        generation = publish()
        offset = trace.stat().st_size
        activate(chrome)
        wait(lambda: offered(offset) == 'nil', 'the one-shot offer is initially private')
        source.command('send-and-retire')
        source.command('sync')
        wait(lambda: clipboard_generation() > generation and offered(offset) not in (None, 'nil'),
             'bytes delivered in the same dispatch as retirement become available')
        menu = open_menu('one-shot-menu.png')
        click_paste(menu)
        close_menu(menu)
        wait(lambda: window('Luma Chromium | ' + text), 'the editor pastes the exact one-shot copy')
        record('the one-shot source can finish its send and retire in the same dispatch')
        seed_editor()

    if late_copy:
        stale = publish()
        stale_source = source.state()['source']['generation']
        time.sleep(1.25)
        replacement = run / 'replacement.txt'
        newer_text = 'New copy replaces the paused source'
        replacement.write_text(newer_text)
        current_generation = publish(replacement)
        assert current_generation > stale
        source.command('resume-send')
        source.wait(lambda s: any(job['source_generation'] == stale_source and not job['active']
                                  and job['bytes'] == 0 for job in s['send']['transfers']),
                    'the previous capture closes without transferring bytes', 3)
        offset = trace.stat().st_size
        activate(chrome)
        wait(lambda: (offer := offered(offset)) is not None and offer != 'nil',
             'the replacement copy is advertised')
        menu = open_menu('replacement-menu.png')
        click_paste(menu)
        updated = wait(lambda: window('Luma Chromium | ' + newer_text), 'Paste inserts only the new copy')
        close_menu(menu)
        assert updated['id'] == chrome['id'] and clipboard_generation() == current_generation
        record('a new copy supersedes a source still paused after the former deadline')

    seed_editor()
    generation, old_offer = publish_ready()
    menu = open_menu('menu-before-exit.png')
    assert source.close() == 0
    wait(lambda: not window('Luma Selection Probe'), 'the copy source process and window have exited')
    wait(lambda: offered(menu[0]) not in (None, 'nil', old_offer),
         'the completed copy remains advertised after the process exits')
    assert clipboard_generation() > generation and 'nil' not in OFFER.findall(events(menu[0]))
    click_paste(menu)
    close_menu(menu)
    current = wait(lambda: window('Luma Chromium | ' + text), 'Paste inserts the completed copy after process exit')
    assert current['id'] == chrome['id'] and editor_state(run, 'chromium', current)['text'] == text
    record('the original browser menu can paste the completed copy after the source process exits')


def exercise_protected_shortcut(desk, source, result, exposed_control, *, quick=False):
    trace = desk.run / 'chromium.log'
    payload = desk.run / 'protected-copy.txt'
    marker = 'application/x-luma-sensitive'
    copied = 'User requested paste'
    original = 'Selected text before paste'
    payload.write_text(copied)
    def window(prefix):
        return next((w for w in desk.state()['windows'] if w['title'].startswith(prefix)
                     and w['mapped'] and w['visible'] and w['buffer']), None)

    probe = wait(lambda: window('Luma Selection Probe'), 'Wayland source maps')
    chrome = wait(lambda: window('Luma Chromium'), 'Chromium editor maps')

    def activate(target):
        activate_window(desk.control, desk.run, target['id'], desk.send)

    def editor():
        return next((w for w in desk.state()['windows'] if w['id'] == chrome['id']), None)

    def expect_text(text):
        title = 'Luma Chromium | ' + text if text else 'Luma Chromium |'
        return wait(lambda: (w := editor()) and w['title'] == title and w,
                    'the original Chromium editor contains the expected text', 4)

    def events(offset):
        with trace.open('rb') as log:
            log.seek(offset)
            return log.read().decode(errors='replace')

    def transfers(generation):
        return [transfer for transfer in source.state()['send']['transfers']
                if transfer['source_generation'] == generation]

    def publish(preferred=payload, *, alternate=None, held_mime=MIME, sensitive=True):
        activate(probe)
        last = source.wait(lambda s: s if s['keyboard_focus'] else None, 'Wayland source has focus', 3)
        desk.send('key', 'Tab')
        source.wait(lambda s: s['input_serial'] != last['input_serial'], 'source receives a real key', 3)
        source.command('hold-send', held_mime)
        formats = (marker, payload) if sensitive else ()
        if alternate is not None:
            formats += (PLAIN, alternate)
        generation = source.command('offer', MIME, preferred, *formats)['source']['generation']
        source.command('sync')
        offset = trace.stat().st_size
        activate(chrome)
        if sensitive:
            wait(lambda: any(value != 'nil' for value in OFFER.findall(events(offset))),
                 'browser receives the sensitive offer', 4)
        else:
            source.wait(lambda _: any(item['active'] for item in transfers(generation)),
                        'a pending ordinary text snapshot', 3)
        desk.send('key', 'ctrl+a')
        # A cancelled paste leaves the same title as the next seed. Observe
        # the transition so a deferred title update cannot satisfy this wait.
        if editor()['title'] == 'Luma Chromium | ' + original:
            desk.send('key', 'BackSpace')
            expect_text('')
        desk.send('type', '--clearmodifiers', original)
        expect_text(original)
        desk.send('key', 'ctrl+a')
        if sensitive:
            assert not transfers(generation)
        assert not REQUEST.search(events(offset))
        assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
        return generation

    def blocked():
        return desk.control.request('metrics')['ime_gate']['counters']['chromium_paste_blocked']

    def paste(generation, shortcut):
        offset = trace.stat().st_size
        desk.send('key', shortcut)
        source.wait(lambda _: any(item['active'] for item in transfers(generation)),
                    'the paste starts reading the held source', 3)
        return offset

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    if quick:
        # Exercise a live owner, not just a retired offer. Observe the
        # selection itself by replacing it with a subsequent real keystroke.
        empty = desk.run / 'empty-shortcut.txt'
        empty.touch()
        for shortcut in ('ctrl+v', 'ctrl+shift+V'):
            generation = publish(empty, alternate=empty)
            offset = paste(generation, shortcut)
            source.command('resume-send')
            source.wait(lambda _: len(sends := transfers(generation)) == 2
                        and all(item['done'] and item['bytes'] == 0 for item in sends),
                        'both empty representations reach EOF')
            assert source.state()['source']['offered']
            desk.send('key', 'v')
            expect_text('v')
            assert not REQUEST.search(events(offset))
            generation = publish()
            offset = paste(generation, shortcut)
            assert not REQUEST.search(events(offset))
            source.command('resume-send')
            expect_text(copied)
            assert len(transfers(generation)) == 1 and REQUEST.search(events(offset))
            record('live empty source preserves selection and the next paste replaces it', shortcut=shortcut)
            # Ordinary text is read at publication. Hold the snapshot until
            # the compositor has actually seen the paste, even on a slow link.
            generation = publish(sensitive=False)
            before = blocked()
            offset = paste(generation, shortcut)
            wait(lambda: blocked() > before, 'paste waits for the pending snapshot', 3)
            assert not REQUEST.search(events(offset))
            source.command('resume-send')
            expect_text(copied)
            assert len(transfers(generation)) == 1 and REQUEST.search(events(offset))
            record('delayed ordinary text replaces the original selection', shortcut=shortcut)
        return

    generation = publish()
    offset = paste(generation, 'ctrl+v')
    if exposed_control:
        wait(lambda: REQUEST.search(events(offset)), 'the browser itself starts receiving the source')
    source.command('retire-source')
    source.command('sync')
    source.command('abort-send')
    if exposed_control:
        expect_text('')
        record('the original browser selection is erased by a revoked, zero-byte paste')
        return
    wait(lambda: 'nil' in OFFER.findall(events(offset)), 'browser receives selection withdrawal')
    assert not REQUEST.search(events(offset))
    assert editor_state(desk.run, 'chromium', expect_text(original))['text'] == original
    assert all(item['bytes'] == 0 for item in transfers(generation))
    desk.send('key', 'v')
    expect_text('v')
    record('withdrawal preserves the original selection and the next ordinary v replaces it')

    shortcuts = [('ctrl+v', 'v')]
    if desk.remote:
        # With view-only capture the compositor owns input. It preserves
        # Shift for Ctrl shortcuts even when RFB sends a lowercase keysym.
        # The legacy XKB exporter temporarily releases Shift in that case.
        direct = isinstance(desk.remote, ViewerInput) or '-viewonly' in desk.session['remote_exporter']['argv']
        shortcuts.extend([('ctrl+shift+V', 'V'), ('ctrl+shift+v', 'V' if direct else 'v')])
    else:
        shortcuts.append(('ctrl+shift+v', 'V'))
    for shortcut, expected_key in shortcuts:
        generation = publish()
        offset = paste(generation, shortcut)
        time.sleep(.18)
        assert not REQUEST.search(events(offset))
        assert editor()['title'] == 'Luma Chromium | ' + original
        source.command('resume-send')
        assert editor_state(desk.run, 'chromium', expect_text(copied))['text'] == copied
        pasted = events(offset)
        assert REQUEST.search(pasted)
        assert f'"key":"{expected_key}","code":"KeyV"' in pasted
        sends = transfers(generation)
        assert len(sends) == 1 and sends[0]['bytes'] == len(copied.encode()), sends
        assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
        record('complete text reaches the original editor only after the paste data is ready',
               shortcut=shortcut, sends=len(sends))

    generation = publish()
    offset = paste(generation, 'ctrl+v')
    desk.send('key', 'Left')
    wait(lambda: re.search(r'"type":"keydown"[^\n]*"code":"ArrowLeft"', events(offset)),
         'Chromium receives the intervening caret movement before the held source resumes', 3)
    source.command('resume-send')
    time.sleep(1.1)
    assert not REQUEST.search(events(offset))
    expect_text(original)
    desk.send('key', 'ctrl+a')
    desk.send('key', 'ctrl+v')
    expect_text(copied)
    assert len(transfers(generation)) == 2
    record('an intervening caret move cancels the delayed paste and a fresh shortcut still works')

    generation = publish()
    offset = paste(generation, 'ctrl+v')
    time.sleep(1.15)
    source.command('resume-send')
    desk.send('key', 'v')
    expect_text('v')
    assert not REQUEST.search(events(offset)) and len(transfers(generation)) == 1
    record('a timed-out read cannot be replayed when its source becomes ready')

    for sensitive in (True, False):
        generation = publish(sensitive=sensitive)
        before = blocked()
        offset = paste(generation, 'ctrl+v')
        wait(lambda: blocked() > before, 'shortcut intercepted before focus changes', 3)
        activate(probe)
        source.command('resume-send')
        if not sensitive:
            wait(lambda: desk.control.request('metrics')['clipboard_snapshot_formats'] > 0,
                 'snapshot completes away from the destination')
        activate(chrome)
        assert not REQUEST.search(events(offset))
        assert len(transfers(generation)) == 1
        expect_text(original)
        record('switching windows cancels the reading shortcut before returning to the same editor',
               sensitive=sensitive)

    empty = desk.run / 'empty-shortcut.txt'
    empty.touch()
    alternate = desk.run / 'alternate-shortcut.txt'
    alternate_text = '快捷键备用文本'
    alternate.write_text(alternate_text, encoding='utf-8')
    checks = result['shortcut_alternate'] = []
    for shortcut, expected_key in shortcuts:
        generation = publish(empty, alternate=alternate)
        offset = paste(generation, shortcut)
        source.wait(lambda _: any(item['mime'] == PLAIN and item['done'] for item in transfers(generation)),
                    'the full alternate representation is ready before the preferred pipe closes')
        assert not REQUEST.search(events(offset)) and editor()['title'] == 'Luma Chromium | ' + original
        source.command('resume-send')
        try:
            delivered = editor_state(desk.run, 'chromium', expect_text(alternate_text))['text']
        except AssertionError:
            delivered = editor_state(desk.run, 'chromium', editor())['text']
        passed = delivered == alternate_text
        checks.append(dict(shortcut=shortcut, passed=passed, editor_preserved=delivered == original))
        if passed:
            assert f'"key":"{expected_key}","code":"KeyV"' in events(offset)
            assert sorted((item['mime'], item['bytes']) for item in transfers(generation)) == [
                (PLAIN, len(alternate_text.encode())), (MIME, 0),
            ]
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            record('the shortcut inserts the captured alternate text after the preferred format ends empty',
                   shortcut=shortcut)

    generation = publish(alternate=empty)
    offset = paste(generation, 'ctrl+v')
    source.command('resume-send')
    assert editor_state(desk.run, 'chromium', expect_text(copied))['text'] == copied
    assert REQUEST.search(events(offset))
    assert sorted((item['mime'], item['bytes']) for item in transfers(generation)) == [
        (PLAIN, 0), (MIME, len(copied.encode())),
    ]
    record('an empty alternate representation leaves the captured preferred text usable')

    invalid_utf8 = desk.run / 'invalid-utf8-shortcut.txt'
    invalid_utf8.write_bytes(b'broken \xff UTF-8')
    invalid_nul = desk.run / 'invalid-nul-shortcut.txt'
    invalid_nul.write_bytes(b'embedded\x00null')
    result['shortcut_invalid_text'] = invalid_checks = []
    for label, preferred, fallback, expected in (
        ('invalid preferred UTF-8', invalid_utf8, alternate, alternate_text),
        ('invalid alternate with NUL', payload, invalid_nul, copied),
    ):
        generation = publish(preferred, alternate=fallback)
        offset = paste(generation, 'ctrl+v')
        source.command('resume-send')
        try:
            observed = editor_state(desk.run, 'chromium', expect_text(expected))['text']
        except AssertionError:
            observed = editor_state(desk.run, 'chromium', editor())['text']
        passed = observed == expected
        invalid_checks.append(dict(case=label, passed=passed, editor_preserved=observed == original))
        if passed:
            assert REQUEST.search(events(offset))
            assert sorted((item['mime'], item['bytes']) for item in transfers(generation)) == [
                (PLAIN, fallback.stat().st_size), (MIME, preferred.stat().st_size),
            ]
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            record('an invalid text representation leaves the valid one usable', case=label)

    for fallback in (None, invalid_nul):
        generation = publish(invalid_utf8, alternate=fallback)
        offset = paste(generation, 'ctrl+v')
        source.command('resume-send')
        source.wait(lambda _: len(items := transfers(generation)) == (2 if fallback else 1)
                    and all(not item['active'] for item in items), 'the invalid transfers have finished')
        desk.send('key', 'v')
        expect_text('v')
        assert not REQUEST.search(events(offset))
        record('invalid-only text leaves the original selection available for editing',
               formats=2 if fallback else 1)

    large = desk.run / 'large-alternate-shortcut.txt'
    data = alternate_text.encode('utf-8') * 10000
    large.write_bytes(data)
    marker_text = f'LUMA_PROBE_LARGE_TEXT {len(data)} {hashlib.sha256(data).hexdigest()}'
    for label, preferred, fallback, streamed in (
        ('empty preferred', empty, large, PLAIN),
        ('invalid preferred', invalid_utf8, large, PLAIN),
        ('invalid alternate', large, invalid_nul, MIME),
    ):
        generation = publish(preferred, alternate=fallback)
        offset = paste(generation, 'ctrl+shift+v')
        source.command('resume-send')
        try:
            wait(lambda: marker_text in events(offset), 'the editor gets the full streamed text', 3)
        except AssertionError:
            invalid_checks.append(dict(case=label + ' with large text', passed=False))
        else:
            source.wait(lambda _: any(item['mime'] == streamed and item['done'] and item['bytes'] == len(data)
                                      for item in transfers(generation)),
                        'the producer accounts for the complete streamed transfer')
            record('a large valid representation reaches the editor without truncation',
                   case=label, bytes=len(data))

    one_shot_cases = result['shortcut_one_shot'] = []
    for preferred, fallback, mime, shortcut in (
        (large, None, MIME, 'ctrl+v'),
        (empty, large, PLAIN, 'ctrl+shift+v'),
    ):
        generation = publish(preferred, alternate=fallback)
        source.command('send-once')
        offset = paste(generation, shortcut)
        source.command('resume-send')
        try:
            wait(lambda: marker_text in events(offset), 'the editor pastes the complete one-shot transfer', 3)
        except AssertionError:
            delivered = False
        else:
            delivered = True
            source.wait(lambda _: all(not item['active'] for item in transfers(generation)),
                        'the one-shot producer reports its final transfer state')
        sends = [item for item in transfers(generation) if item['mime'] == mime]
        complete = len(sends) == 1 and sends[0]['done'] and sends[0]['bytes'] == len(data)
        passed = delivered and complete
        one_shot_cases.append(dict(shortcut=shortcut, mime=mime, expected_bytes=len(data),
                                   editor_digest_matches=delivered, sends=sends, passed=passed))
        if passed:
            assert REQUEST.search(events(offset))
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            record('the same one-shot pipe delivers the complete text to the editor', shortcut=shortcut)

    oversized = desk.run / 'over-paste-capture-limit.txt'
    stream_text = data * 6
    oversized.write_bytes(stream_text)
    generation = publish(oversized, alternate=alternate)
    source.command('send-in-order')
    offset = paste(generation, 'ctrl+v')
    source.command('resume-send')
    stream_marker = f'LUMA_PROBE_LARGE_TEXT {len(stream_text)} {hashlib.sha256(stream_text).hexdigest()}'
    wait(lambda: stream_marker in events(offset), 'the editor receives the serialized text above the capture limit', 5)
    source.wait(lambda _: all(not item['active'] for item in transfers(generation)),
                'the oversized transfer reaches EOF')
    first_send = min(transfers(generation), key=lambda item: item['id'])
    result['shortcut_over_capture_limit'] = dict(first_send=first_send,
                                                 expected_bytes=len(stream_text),
                                                 editor_digest_matches=True)
    assert first_send['done'] and first_send['bytes'] == len(stream_text), first_send
    record('the first source pipe continues streaming above the capture limit', bytes=len(stream_text))

    streamed_once = result['shortcut_one_shot_stream'] = []
    for preferred, fallback, mime, shortcut in (
        (oversized, None, MIME, 'ctrl+v'),
        (empty, oversized, PLAIN, 'ctrl+shift+v'),
    ):
        generation = publish(preferred, alternate=fallback)
        source.command('send-once')
        offset = paste(generation, shortcut)
        source.command('resume-send')
        try:
            wait(lambda: stream_marker in events(offset), 'the browser receives the complete one-shot stream', 4)
        except AssertionError:
            delivered = False
        else:
            delivered = True
            source.wait(lambda _: all(not item['active'] for item in transfers(generation)),
                        'the one-shot stream source finishes')
        sends = [item for item in transfers(generation) if item['mime'] == mime]
        receives = REQUEST.findall(events(offset))
        passed = (delivered and len(sends) == 1 and sends[0]['done']
                  and sends[0]['bytes'] == len(stream_text) and len(receives) >= 2)
        streamed_once.append(dict(shortcut=shortcut, mime=mime, expected_bytes=len(stream_text),
                                  editor_digest_matches=delivered, receiver_reads=len(receives),
                                  sends=sends, passed=passed))
        if passed:
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            record('repeated browser reads share one complete source stream',
                   shortcut=shortcut, bytes=len(stream_text), reads=len(receives))

    # Keep Shift held with the uppercase RFB keysym even on legacy XKB exporters.
    for shortcut in ('ctrl+v', 'ctrl+shift+V' if desk.remote else 'ctrl+shift+v'):
        generation = publish(empty, alternate=empty)
        offset = paste(generation, shortcut)
        source.command('resume-send')
        source.wait(lambda _: len(items := transfers(generation)) == 2
                    and all(item['done'] and item['bytes'] == 0 for item in items),
                    'both offered representations are confirmed empty')
        assert {item['mime'] for item in transfers(generation)} == {MIME, PLAIN}
        source.command('sync')
        wait(lambda: not desk.control.request('metrics')['keyboard_pressed_count'],
             'the paste shortcut is fully released')
        # Typing v also yields v in an editor already cleared by an empty paste.
        assert editor_state(desk.run, 'chromium', expect_text(original))['text'] == original
        desk.send('key', 'v')
        expect_text('v')
        trace_after = events(offset)
        assert not REQUEST.search(trace_after)
        assert not paste_events_from_trace(trace_after)
        record('a shortcut with two empty formats preserves the original selection',
               shortcut=shortcut, source_generation=generation)

    format_timeouts = result['shortcut_format_timeouts'] = []
    for held_mime, ready_mime, expected in (
        (PLAIN, MIME, copied),
        (MIME, PLAIN, alternate_text),
    ):
        generation = publish(alternate=alternate, held_mime=held_mime)
        started = time.monotonic()
        offset = paste(generation, 'ctrl+v')
        source.wait(lambda _: any(item['mime'] == ready_mime and item['done']
                                  and item['bytes'] == len(expected.encode())
                                  for item in transfers(generation)),
                    'one complete representation is ready while its peer is held')
        delivered = False
        try:
            delivered = editor_state(desk.run, 'chromium', expect_text(expected))['text'] == expected
        except AssertionError:
            expect_text(original)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        source.command('resume-send')
        source.wait(lambda _: len(items := transfers(generation)) == 2
                    and all(not item['active'] for item in items),
                    'both original sends terminate after the timeout')
        sends = sorted((item['mime'], item['bytes']) for item in transfers(generation))
        passed = (delivered and bool(REQUEST.search(events(offset)))
                  and sends == sorted([(held_mime, 0), (ready_mime, len(expected.encode()))]))
        format_timeouts.append(dict(held_mime=held_mime, ready_mime=ready_mime, elapsed_ms=elapsed_ms,
                                    delivered=delivered, sends=sends, passed=passed))
        if passed:
            assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
            record('a stalled representation leaves the completed text usable at the capture deadline',
                   held_mime=held_mime, elapsed_ms=elapsed_ms)

    assert all(check['passed'] for check in checks), checks
    assert all(check['passed'] for check in invalid_checks), invalid_checks
    assert all(check['passed'] for check in one_shot_cases), one_shot_cases
    assert all(check['passed'] for check in streamed_once), streamed_once
    assert all(check['passed'] for check in format_timeouts), format_timeouts


def paste_sources(product):
    drivers = ('scripts/verify-chromium-paste-menu.py', 'scripts/verify-session-profile.py',
               'scripts/selection_fixture.py', 'scripts/validation_protocols.py',
               'scripts/validation_ime.py', 'scripts/validation_dock.py',
               'scripts/validation_remote.py', 'scripts/validation.py', 'scripts/remote_measurement.py',
               'scripts/browser_fixture.py', 'scripts/application_model.py', 'scripts/control_client.py',
               'scripts/releasectl.py', 'scripts/verify-remote-input-integration.py',
               'tests/clients/chromium.html', 'tests/clients/selection_protocol.c')
    runtime = ('scripts/run-session.py', 'scripts/run-session.sh', 'remote/viewer.js')
    return source_digests(ROOT, product, drivers=drivers, runtime=runtime)


@contextmanager
def paste_input(args, run, session, directory, bundle, control, result):
    if not args.headless_viewer:
        with desktop_input(args, run, session, directory, bundle, control, result) as remote:
            yield remote
        return
    from playwright.sync_api import sync_playwright
    with sync_playwright() as driver, headless_viewer(driver, 'chromium', (1360, 934), 1) as (page, focus):
        try:
            page.goto((run / 'remote-url').read_text().strip())
        except Exception:
            raise RuntimeError('Could not open the isolated HD viewer') from None
        page.locator('body[data-state=connected] #desktop canvas').wait_for(timeout=25000)
        focus()
        yield ViewerInput(page)


def paste_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--remote-input', action='store_true')
    transport.add_argument('--direct-desktop', action='store_true',
                           help='drive a Headless session through an isolated HD Chromium viewer')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    browser_choice = parser.add_mutually_exclusive_group()
    browser_choice.add_argument('--desktop-browser', nargs=2, metavar=('DESKTOP_ID', 'EXECUTABLE'),
                                help='launch a packaged Chrome or Chromium from the private session Launcher')
    browser_choice.add_argument('--bundled-browser', action='store_true',
                                help='use the selected sealed bundle Chromium through --with-chromium')
    parser.add_argument('--exposed-control', action='store_true',
                        help='reproduce the unprepared paste on an older build')
    parser.add_argument('--late-copy', action='store_true',
                        help='keep the source paused past the former one-second snapshot deadline')
    parser.add_argument('--retirement-control', action='store_true',
                        help='reproduce empty Paste after source retirement on an older build')
    parser.add_argument('--ordinary-publication', action='store_true',
                        help='publish text without using a clipboard shortcut in the source')
    parser.add_argument('--protected-shortcut', action='store_true',
                        help='verify Ctrl+V and Ctrl+Shift+V with a sensitive Wayland source')
    parser.add_argument('--shortcut-smoke', action='store_true',
                        help='check live empty and successful shortcut pastes in a fresh desktop')
    parser.add_argument('--with-ime', action='store_true', help='include the session input method')
    parser.add_argument('--headless-viewer', action='store_true',
                        help='drive --direct-desktop from Chromium without a host X server')
    parser.add_argument('--sensitive-menu-control', action='store_true',
                        help='exercise the direct menu path with a sensitive source that ends without bytes')
    parser.add_argument('--require-sensitive-menu-preservation', action='store_true',
                        help='require the empty menu paste to preserve the selected text')
    parser.add_argument('--sensitive-menu-live-empty', action='store_true',
                        help='return an empty payload without withdrawing the source first')
    parser.add_argument('--sensitive-menu-streaming', action='store_true',
                        help='also paste a sensitive selection larger than a pipe and verify its digest')
    parser.add_argument('--sensitive-menu-alternate', action='store_true',
                        help='also paste mixed sensitive text with an empty preferred representation')
    parser.add_argument('--sensitive-menu-source-exit', action='store_true',
                        help='also exit the source process after Paste requests data and before any bytes arrive')
    parser.add_argument('--sensitive-menu-one-shot', action='store_true',
                        help='only let the source send the large menu paste once per format')
    parser.add_argument('--sensitive-menu-boundaries', action='store_true',
                        help='also observe source withdrawal before Paste and keyboard focus loss during a read')
    parser.add_argument('--sensitive-menu-pointer', action='store_true',
                        help='open the real packaged browser context menu with a right click')
    parser.add_argument('--paste-probe', choices=('with-files', 'without-files'),
                        help='trace selection lengths with or without the test page image paste handler')
    return parser


def main():
    parser = paste_parser()
    args = parser.parse_args()
    if args.headless_viewer and not args.direct_desktop:
        parser.error('--headless-viewer requires --direct-desktop')
    if args.paste_probe and not (args.desktop_browser and args.require_sensitive_menu_preservation):
        parser.error('--paste-probe requires --desktop-browser and --require-sensitive-menu-preservation')
    if args.bundled_browser and not args.installed_bundle:
        parser.error('--bundled-browser requires --installed-bundle')
    if args.shortcut_smoke:
        if args.exposed_control:
            parser.error('--shortcut-smoke cannot run the exposed control')
        args.protected_shortcut = True
    if args.sensitive_menu_control and args.protected_shortcut:
        parser.error('--sensitive-menu-control and --protected-shortcut require separate sessions')
    if args.sensitive_menu_pointer and not (args.sensitive_menu_control and args.desktop_browser):
        parser.error('--sensitive-menu-pointer requires --sensitive-menu-control and --desktop-browser')
    if (args.require_sensitive_menu_preservation or args.sensitive_menu_live_empty
            or args.sensitive_menu_streaming or args.sensitive_menu_alternate
            or args.sensitive_menu_boundaries) and not args.sensitive_menu_control:
        parser.error('sensitive menu outcome and source options require --sensitive-menu-control')
    if args.sensitive_menu_source_exit and not args.require_sensitive_menu_preservation:
        parser.error('--sensitive-menu-source-exit requires --require-sensitive-menu-preservation')
    if args.sensitive_menu_one_shot and not args.sensitive_menu_streaming:
        parser.error('--sensitive-menu-one-shot requires --sensitive-menu-streaming')
    desktop_id = None
    browser = 'chromium'
    if args.desktop_browser:
        desktop_id, executable = args.desktop_browser
        if desktop_id not in ('chromium.desktop', 'google-chrome.desktop', 'microsoft-edge.desktop'):
            parser.error('--desktop-browser requires a supported Chrome, Chromium or Edge desktop file')
        browser = Path(executable).resolve()
        if not browser.is_file():
            parser.error('--desktop-browser executable does not exist')
    base = Path(tempfile.mkdtemp(prefix='chromium-paste-menu-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    directory, bundle, launch = ROOT, None, SESSION['launch']
    result = {'passed': False, 'checks': [], 'remote_input': args.remote_input, 'direct_desktop': args.direct_desktop,
              'ordinary_publication': args.ordinary_publication or args.sensitive_menu_control,
              'protected_shortcut': args.protected_shortcut, 'sensitive_menu_control': args.sensitive_menu_control,
              'require_sensitive_menu_preservation': args.require_sensitive_menu_preservation,
              'sensitive_menu_live_empty': args.sensitive_menu_live_empty,
              'menu_trigger': 'pointer' if args.sensitive_menu_pointer else 'keyboard'}
    if args.paste_probe:
        result['paste_probe'] = args.paste_probe
    if args.installed_bundle:
        directory, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        if args.bundled_browser:
            if 'chromium' not in bundle:
                parser.error('the selected release does not contain Chromium')
            browser = directory/'.local/chromium/chrome'
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    try:
        result['browser'] = subprocess.check_output([browser, '--version'], text=True).strip()
        binary = build_client(base / 'build')
        extra_args = ('--profile', args.profile)
        if args.with_ime:
            extra_args += ('--with-ime',)
        if desktop_id is None:
            extra_args += ('--with-chromium',)
        if args.direct_desktop:
            result['source_sha256'] = paste_sources(directory)
            extra_args += ('--direct-desktop', '--remote-fixed-size')
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_args=extra_args,
                    extra_env={'LUMA_CHROMIUM_INPUT_TRACE': '1'}) as (process, session):
            result['compositor'] = session['compositor_build']
            if args.bundled_browser:
                assert Path('/proc', str(session['chromium_pid']), 'exe').resolve(strict=True) == browser
                with browser.open('rb') as stream:
                    result['browser_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as source:
                with paste_input(args, run, session, directory, bundle, control, result) as remote:
                    desktop = SESSION['Desktop'](run, session, control, remote)
                    if desktop_id:
                        launch_desktop_browser(desktop, desktop_id, browser,
                                               ROOT / 'tests/clients/chromium.html', result,
                                               pointer_geometry=args.sensitive_menu_pointer)
                    if args.protected_shortcut:
                        exercise_protected_shortcut(desktop, source, result, args.exposed_control,
                                                    quick=args.shortcut_smoke)
                    else:
                        exercise(desktop, source, result, args.exposed_control or args.sensitive_menu_control,
                                 args.late_copy, args.retirement_control, result['ordinary_publication'],
                                 sensitive_menu_control=args.sensitive_menu_control,
                                 require_sensitive_menu_preservation=args.require_sensitive_menu_preservation,
                                 sensitive_menu_live_empty=args.sensitive_menu_live_empty,
                                 sensitive_menu_streaming=args.sensitive_menu_streaming,
                                 sensitive_menu_alternate=args.sensitive_menu_alternate,
                                 sensitive_menu_source_exit=args.sensitive_menu_source_exit,
                                 sensitive_menu_one_shot=args.sensitive_menu_one_shot,
                                 sensitive_menu_boundaries=args.sensitive_menu_boundaries,
                                 sensitive_menu_pointer=args.sensitive_menu_pointer)
        assert process.returncode == 0
        result['passed'] = True
    except Exception as error:
        report_paste_error(result, error)
        raise
    finally:
        if 'source_sha256' in result:
            try:
                result['sources_unchanged'] = result['source_sha256'] == paste_sources(directory)
            except OSError as error:
                result.update(sources_unchanged=False, source_error=str(error))
            result['passed'] &= result['sources_unchanged']
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, directory, bundle)
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    if not result['passed']:
        raise SystemExit('Paste verification sources or installed bundle changed during the run')


if __name__ == '__main__':
    main()
