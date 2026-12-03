#!/usr/bin/env python3
"""Exercise the real Chromium text-field Paste menu with an unfinished Wayland copy."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
from validation_ime import editor_state
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MIME = 'text/plain;charset=utf-8'
OFFER = re.compile(r'wl_data_device[@#]\d+\.selection\((nil|wl_data_offer[@#]\d+)\)')
POPUP = re.compile(r'(xdg_popup[@#]\d+)\.configure\((-?\d+), (-?\d+), (\d+), (\d+)\)')
REQUEST = re.compile(r'wl_data_offer[@#]\d+\.receive\(')


def exercise(desk, source, result, exposed_control, late_copy):
    run, session, control = desk.run, desk.session, desk.control
    trace = run / 'chromium.log'
    payload = run / 'copy.txt'
    text = 'Text provided after capture'
    payload.write_text(text)
    original = 'Selected text before paste'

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

    def publish(shortcut, contents=payload):
        activate(probe)
        focused = source.wait(lambda s: s if s['keyboard_focus'] else None, 'source has keyboard focus', 3)
        desk.send('key', shortcut)
        source.wait(lambda s: s['input_serial'] != focused['input_serial'], 'copy receives a real keyboard serial', 3)
        before = clipboard_generation()
        source.command('hold-send', MIME)
        publication = source.command('offer', MIME, contents)['source']['generation']
        generation = wait(lambda: current if (current := clipboard_generation()) > before else None,
                          'current source is accepted')
        if shortcut == 'ctrl+c':
            source.wait(lambda s: any(job['source_generation'] == publication and job['active']
                                      for job in s['send']['transfers']),
                        'compositor starts reading the new clipboard', 3)
        return generation

    def open_menu(screenshot):
        offset = trace.stat().st_size
        desk.send('key', 'ctrl+a', 'shift+F10')
        def geometry():
            matches = POPUP.findall(events(offset))
            return matches[-1] if matches else None
        popup, x, y, width, height = wait(geometry, 'the native Chromium menu has a configured popup', 3)
        assert int(width) > 120 and int(height) > 125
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

    chrome = wait(lambda: window('Luma Chromium'), 'original Chromium editor maps')
    probe = wait(lambda: window('Luma Selection Probe'), 'Wayland source maps')
    activate(chrome)
    desk.send('type', '--clearmodifiers', original)
    chrome = wait(lambda: window('Luma Chromium | ' + original), 'original editor contains its selection text')

    generation = publish('ctrl+c')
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

    generation = publish('ctrl+c')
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

    publish('ctrl+c')
    source.command('resume-send')
    offset = trace.stat().st_size
    activate(chrome)
    wait(lambda: (offer := offered(offset)) is not None and offer != 'nil',
         'an available copy is advertised before the menu opens')
    menu = open_menu('menu-before-withdrawal.png')
    source.command('retire-source')
    source.command('sync')
    wait(lambda: offered(menu[0]) == 'nil', 'the advertised copy is withdrawn with its menu open')
    click_paste(menu)
    close_menu(menu)
    end_offset = trace.stat().st_size
    desk.send('key', 'End')
    wait(lambda: '"key":"End"' in events(end_offset), 'the editor handles input after the menu click', 3)
    current = window('Luma Chromium |')
    assert current['id'] == chrome['id']
    record('Paste in a menu already open when the source retires',
           selected_text_preserved=editor_state(run, 'chromium', current)['text'] == text)

    if late_copy:
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', original)
        wait(lambda: window('Luma Chromium | ' + original), 'the editor has a fresh selection for the next paste')
        stale = publish('ctrl+c')
        stale_source = source.state()['source']['generation']
        time.sleep(1.25)
        replacement = run / 'replacement.txt'
        newer_text = 'New copy replaces the paused source'
        replacement.write_text(newer_text)
        current_generation = publish('ctrl+c', replacement)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--exposed-control', action='store_true',
                        help='reproduce the unprepared paste on an older build')
    parser.add_argument('--late-copy', action='store_true',
                        help='keep the source paused past the former one-second snapshot deadline')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='chromium-paste-menu-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    launch = SESSION['launch']
    result = {'passed': False, 'checks': [], 'remote_input': args.remote_input}
    if args.installed_bundle:
        _, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    try:
        result['browser'] = subprocess.check_output(['chromium', '--version'], text=True).strip()
        binary = build_client(base / 'build')
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_args=('--profile', args.profile, '--with-chromium'),
                    extra_env={'LUMA_CHROMIUM_INPUT_TRACE': '1'}) as (process, session):
            result['compositor'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as source:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), source, result,
                             args.exposed_control, args.late_copy)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
