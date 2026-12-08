#!/usr/bin/env python3
"""Verify the real loopback viewer in headed Firefox and hand off to Chromium."""
import argparse
import base64
from contextlib import contextmanager
from functools import partial
from html import unescape
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from PIL import Image, ImageChops
from playwright.sync_api import expect, sync_playwright

from browser_fixture import (
    BrowserFixture, apply_short_preview_size, clipboard_action_layout, dialog_action_layout, file_archive_selection_on_refresh,
    file_transfer_keyboard_focus, focus_window_menu_action, read_clipboard_with_keyboard, return_from_window_menu,
    scroll_toolbar_with_wheel, upload_long_folder_in_short_preview,
)
from capture import capture
from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from releasectl import Releases
from validation import wait
from validation_remote import _transport, supports_remote_fixed_size, verify_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
LAUNCH = CLIPBOARD['LAUNCH']
READ = CLIPBOARD['READ']
VIEWER = CLIPBOARD['Viewer']
APP = 'org.luma.Probe'
DPR = 1.5


def display_state(desk, width, height, scale):
    page = desk.page

    def ready():
        state = desk.control.state()['state']
        canvas = state['output_canvas'] or state['outputs'][0]
        if (canvas['width'],canvas['height'],canvas['scale']) != (width,height,scale):
            return None
        physical = [round(width*scale),round(height*scale)]
        browser = page.evaluate('''() => {
          const canvas = document.querySelector("canvas");
          return {state: document.body.dataset.state, size: canvas && [canvas.width, canvas.height]};
        }''')
        if browser != {'state':'connected','size':physical}:
            return None
        assert page.locator('#desktop-size').inner_text() == f'桌面 {width}×{height}'
        return canvas

    return wait(ready,'actual Firefox and compositor geometry',20)


def frame_match(desk, evidence):
    session = desk.session
    page = desk.page

    def capture_frames():
        frame = page.locator('canvas').evaluate("c => c.toDataURL('image/png').split(',')[1]")
        browser = Image.open(BytesIO(base64.b64decode(frame))).convert('RGB')
        source = capture(session['display'],session['xauthority'],evidence/'firefox-source.png',session['host_window'])
        browser.save(evidence/'firefox-decoded.png')
        region = (90,100,980,640)
        if ImageChops.difference(browser.crop(region), source.crop(region)).getbbox() is not None:
            return None
        return {'equal_region':region,'framebuffer':list(browser.size)}

    return wait(capture_frames,'pixel-exact Qt and desktop sample in Firefox',15)


def observe_releases(page):
    # Install ahead of the viewer so a trusted release can be omitted without
    # changing the browser's physical input state or the RFB transport.
    source = '''
      window.releaseProbe = { omit: [], omitted: [] };
      window.addEventListener('pointerdown', event => {
        if (event.isTrusted && event.target.tagName === 'CANVAS') {
          window.releaseProbe.canvasPoint = [event.clientX, event.clientY];
        }
      }, true);
      window.addEventListener('wheel', event => {
        if (event.isTrusted) window.releaseProbe.wheel = {
          target: event.target.tagName, control: event.ctrlKey, buttons: event.buttons,
          delta: [event.deltaX, event.deltaY]
        };
      }, true);
      for (const type of ['keyup', 'pointerup', 'mouseup']) {
        window.addEventListener(type, event => {
          const probe = window.releaseProbe;
          if (event.isTrusted && probe.omit.includes(type)) {
            probe.omitted.push([type, event.code ?? event.button]);
            event.stopImmediatePropagation();
          }
        }, true);
      }
    '''

    def prepend(route):
        response = route.fetch()
        route.fulfill(response=response, body=source+response.text())

    page.route('**/viewer.js', prepend, times=1)


def recover_missed_releases(page, held, notes, defer_resize, input_frames, record):
    x, y = page.evaluate('window.releaseProbe.canvasPoint')
    first_omission = page.evaluate('window.releaseProbe.omitted.length')
    # Keep the held press in the editor, away from the preceding focus click.
    x += 24
    original_text = notes()['text']

    def omit(types):
        page.evaluate('(types) => { window.releaseProbe.omit = types; }', types)

    def expect_held(keys, buttons, description):
        return wait(lambda: counts if (counts := held()) == [keys, buttons] else None, description)

    def roll_with_left_held():
        start = len(input_frames)
        page.evaluate('window.releaseProbe.wheel = null')
        page.mouse.wheel(0, 120)

        def forwarded():
            wheel = page.evaluate('window.releaseProbe.wheel')
            frames = input_frames[start:]
            return (frames, wheel) if wheel and any(frame.startswith('0511') for frame in frames) else None

        try:
            return wait(forwarded, 'the real vertical wheel reaches RFB while the left button stays held')
        except AssertionError as error:
            raise AssertionError(dict(frames=input_frames[start:], held=held(),
                                      wheel=page.evaluate('window.releaseProbe.wheel'))) from error

    page.mouse.move(x, y)
    page.keyboard.down('Control')
    page.mouse.down()
    initial = expect_held(1, 1, 'Core sees the actual Control and left button')
    page.mouse.move(x+4, y)
    page.keyboard.down('Alt')
    chord = expect_held(2, 1, 'movement and a second modifier preserve the original chord')
    page.keyboard.up('Alt')
    expect_held(1, 1, 'explicit Alt release preserves Control and the button')

    omit(['keyup'])
    page.keyboard.up('Control')
    omit([])
    before_key_repair = held()
    assert before_key_repair == [1, 1], before_key_repair
    frames, wheel = roll_with_left_held()
    assert wheel['target'] == 'CANVAS' and not wheel['control'], wheel
    marker_down, marker_up = (_transport.key(0xffd5, down).hex() for down in (True, False))
    assert marker_down in frames and marker_up in frames, dict(frames=frames, held=held(), wheel=wheel)
    cancel_start, cancel_end = frames.index(marker_down), frames.index(marker_up)
    assert any(frame == _transport.key(0xffe3, False).hex() or frame.startswith('ff0000000000ffe3')
               for frame in frames[cancel_start+1:cancel_end]), frames
    assert _transport.key(0xffd3, True).hex() not in frames[:cancel_end], frames
    assert not any(frame.startswith('0511') for frame in frames[:cancel_end]), frames
    key_repaired = expect_held(0, 1, 'a real wheel repairs Control and preserves the held button')

    finish_resize = defer_resize()
    omit(['pointerup', 'mouseup'])
    page.mouse.up()
    omit([])
    before_pointer_repair = held()
    assert before_pointer_repair == [0, 1], before_pointer_repair
    page.mouse.move(x+12, y)
    pointer_repaired = expect_held(0, 0, 'a real move clears the stale button')
    resized = finish_resize()
    omitted = page.evaluate('start => window.releaseProbe.omitted.slice(start)', first_omission)
    assert omitted == [['keyup', 'ControlLeft'], ['pointerup', 0], ['mouseup', 0]], omitted

    assert notes().get('focused') and notes().get('text') == original_text
    page.keyboard.press('z')
    wait(lambda: notes().get('text') == original_text+'z', 'first plain key reaches the original editor')
    page.keyboard.press('Backspace')
    wait(lambda: notes().get('text') == original_text, 'ordinary input restored before the rest of the test')
    record('Firefox repairs omitted modifier and button releases independently and preserves a live chord',
           initial=initial, chord=chord, before_key_repair=before_key_repair, key_repaired=key_repaired,
           before_pointer_repair=before_pointer_repair, pointer_repaired=pointer_repaired,
           wheel=wheel, wheel_frames=frames, omitted=omitted)
    return resized


def exercise_firefox(desk, browser, run, browser_home, record, *, encoding_preferences_reload=False):
    page, control = desk.page, desk.control
    link = (run/'remote-url').read_text().strip()
    anonymous = page.context.new_page()
    try:
        anonymous.goto(desk.base+'/')
        expect(anonymous.locator('body')).to_have_attribute('data-state','unauthorized')
    finally:
        anonymous.close()
    encodings = []
    input_frames = []

    def track(ws):
        if urlsplit(ws.url).path != '/websocket':
            return
        def sent(frame):
            if isinstance(frame,bytes) and frame and frame[0] in (4,5,255):
                input_frames.append(frame.hex())
            if isinstance(frame,bytes) and len(frame)>=4 and frame[0]==2:
                count = int.from_bytes(frame[2:4],'big')
                if len(frame)==4+count*4:
                    encodings.append([int.from_bytes(frame[i:i+4],'big',signed=True)
                                      for i in range(4,len(frame),4)])
        ws.on('framesent',sent)

    page.on('websocket',track)
    observe_releases(page)
    initial_viewport = page.viewport_size
    page.set_viewport_size({'width':900, 'height':700})
    page.goto(link)
    desk.ready()
    browser.focus()
    assert page.locator('#fit').is_checked() and not page.locator('#resize').is_checked()
    fixed = display_state(desk, 1280, 800, DPR)
    fitted = page.locator('canvas').evaluate("""canvas => {
        const view = document.querySelector('#desktop').getBoundingClientRect();
        const frame = canvas.getBoundingClientRect();
        return {area: [view.width, view.height], css: [frame.width, frame.height],
                pixels: [canvas.width, canvas.height]};
    }""")
    assert fitted['pixels'] == [1920, 1200] and fitted['css'][0] < 1280
    assert all(css <= area + 1 for css, area in zip(fitted['css'], fitted['area'])), fitted
    page.locator('#fit').focus()
    page.keyboard.press('Tab')
    short_views = []
    for width, height in ((640, 180), (360, 150), (320, 180), (256, 150), (240, 180)):
        page.set_viewport_size({'width': width, 'height': height})
        short = page.wait_for_function("""() => {
            const bounds = selector => document.querySelector(selector).getBoundingClientRect();
            const desktop = bounds('#desktop');
            const canvas = bounds('canvas');
            if (canvas.height <= 0 || Math.abs(canvas.height - desktop.height) > 1 ||
                canvas.width > desktop.width) return;
            const tools = bounds('.actions');
            const fullscreen = bounds('#preview-fullscreen');
            const label = document.querySelector('#resize').closest('label').getBoundingClientRect();
            const focused = document.activeElement.id;
            const resizeVisible = label.left >= tools.left && label.right <= tools.right;
            if (innerWidth < 280 && (focused !== 'resize' || !resizeVisible)) return;
            return { area: [desktop.width, desktop.height], css: [canvas.width, canvas.height],
                     documentSize: [document.body.scrollWidth, document.body.scrollHeight],
                     rowsOverlap: fullscreen.top < tools.bottom && tools.top < fullscreen.bottom,
                     focused, resizeVisible };
        }""").json_value()
        assert short['area'][1] >= height - 100 and short['rowsOverlap'], short
        assert short['documentSize'] == [width, height], short
        assert display_state(desk, 1280, 800, DPR)['configuration_id'] == fixed['configuration_id']
        short_views.append(short)
    record('Firefox fits the fixed desktop below a single toolbar row in short wide and narrow previews',
           views=short_views)
    page.set_viewport_size({'width': 320, 'height': 240})
    wheel = scroll_toolbar_with_wheel(page)
    assert display_state(desk, 1280, 800, DPR)['configuration_id'] == fixed['configuration_id']
    record('Firefox scrolls to the Disconnect button with a vertical wheel and preserves the fixed desktop', toolbar=wheel)
    page.set_viewport_size(initial_viewport)
    assert display_state(desk, 1280, 800, DPR)['configuration_id'] == fixed['configuration_id']
    record('Firefox fits the entire fractional-DPR desktop by default without changing the fixed output', view=fitted)
    page.evaluate('''() => {
      window.focusEvents = [];
      for (const name of ['blur', 'focus', 'visibilitychange']) {
        window.addEventListener(name, e => {
          window.focusEvents.push([name, e.target.tagName || null, document.hasFocus(), document.hidden]);
        }, true);
      }
    }''')
    assert urlsplit(page.url).fragment == '' and page.evaluate('document.cookie') == ''
    assert page.evaluate('devicePixelRatio') == DPR
    exporter_log = run/'remote-exporter-1.log'
    verify_frame_encoding(encodings, exporter_log)
    offset = exporter_log.stat().st_size
    offer_count = len(encodings)
    page.locator('#bandwidth-saving').check()
    updated = wait(lambda: encodings[offer_count:] or None, 'Firefox updates its encoding list')
    offered = verify_frame_encoding(updated, exporter_log, bandwidth_saving=True, offset=offset)
    display_state(desk,1280,800,DPR)
    record('Firefox rejects anonymous use, authenticates from the link and decodes a lossless fractional-DPR framebuffer',
           encodings=offered,**frame_match(desk,run))
    first_window = desk.window(APP)['id']

    def notes():
        return READ(run/'qt-ime.json')

    def editor(x=100):
        desk.click_window(APP,x,180)
        wait(lambda:notes().get('focused'),'actual Notes editor receives browser click')

    editor()
    page.keyboard.type('fox',delay=45)
    wait(lambda:notes().get('text')=='fox','physical Firefox keystrokes')
    page.keyboard.press('Control+a')
    page.keyboard.press('Backspace')
    page.locator('#ime').click()
    page.keyboard.type('nihao',delay=80)
    wait(lambda:notes().get('preedit','').replace(' ','')=='nihao','Fcitx preedit through Firefox')
    popup = wait(lambda:desk.window(APP)['input_popups'],'actual Fcitx candidate buffer')
    page.screenshot(path=str(run/'firefox-ime.png'))
    page.keyboard.press('Space')
    wait(lambda:notes().get('text')=='你好' and not notes().get('preedit'),'actual Fcitx commit in Qt')
    page.locator('#ime').click()
    page.keyboard.type('-fox',delay=45)
    wait(lambda:notes().get('text')=='你好-fox','mixed input after returning to Latin')
    record('Firefox pointer and key events drive real Qt text and candidate-backed Fcitx Pinyin',candidate=popup[0])

    def held():
        info = control.request('metrics')
        return [info['keyboard_pressed_count'],info['pointer_buttons_pressed']]
    editor()
    page.keyboard.down('Control')
    page.mouse.down()
    wait(lambda:all(held()),'compositor sees pressed Firefox modifier and button')
    first_frame = len(input_frames)
    try:
        page.locator('#fit').focus()
        expect(page.locator('#fit')).to_be_focused()
        wait(lambda:held()==[0,0],'leaving the Firefox canvas releases actual compositor input')
    finally:
        focus_trace = dict(held=held(), events=page.evaluate('window.focusEvents'),
                           frames=input_frames[first_frame:first_frame+32])
        (run/'firefox-focus-trace.json').write_text(json.dumps(focus_trace,indent=2)+'\n')
    page.mouse.up()
    page.keyboard.up('Control')
    assert desk.window(APP)['id']==first_window
    record('moving Firefox focus from the canvas to the toolbar clears the real held modifier and pointer button')

    def shell_state():
        return READ(run/'shell-state.json')

    def window_menu():
        return shell_state()['top_panel']['menu']

    def focus_window_action(label):
        editor()
        return focus_window_menu_action(page, shell_state, first_window, label)

    def leave_window_menu():
        return_from_window_menu(page, shell_state, lambda: desk.window(APP)['active'] and notes()['focused'])

    def hold_fill(key):
        opening = focus_window_action('Fill')
        page.keyboard.down(key)
        action_state = wait(lambda: state if (state := shell_state()['window_actions'])['pending'] == 1
                            and held() == [1, 0] else None, f'{key} holds the Firefox window action')
        return opening, action_state['last']

    def wait_for_cancellation(previous):
        wait(lambda: held() == [0, 0] and shell_state()['window_actions']['pending'] == 0,
             'Firefox clears the held key and the pending window confirmation')
        assert shell_state()['window_actions']['last'] == previous, shell_state()['window_actions']['last']
        current = desk.window(APP)
        assert current['id'] == first_window and not current['maximized'] and not current['layout_pending']
        assert notes()['text'] == '你好-fox'

    lease_before_blur = desk.leases[-1]
    opening, previous = hold_fill('Space')
    page.locator('#fit').focus()
    wait_for_cancellation(previous)
    assert desk.owner()['browser_lease'] == lease_before_blur and desk.leases[-1] == lease_before_blur
    assert window_menu()['visible'] and window_menu()['opening'] == opening
    page.keyboard.up('Space')
    page.locator('canvas').focus()
    page.keyboard.press('Space')
    wait(lambda: not window_menu()['visible'] and desk.window(APP)['maximized'] and not desk.window(APP)['layout_pending'],
         'a fresh Space fills the original window in the same Firefox menu')
    leave_window_menu()
    focus_window_action('Restore from Fill')
    page.keyboard.press('NumpadEnter')
    wait(lambda: not window_menu()['visible'] and not desk.window(APP)['maximized']
         and not desk.window(APP)['layout_pending'], 'numeric Enter restores the original window from Firefox')
    leave_window_menu()
    assert desk.window(APP)['id'] == first_window and notes()['text'] == '你好-fox'
    record('Firefox blur cancels held Space and a fresh Space still confirms in the same Window menu')

    opening, previous = hold_fill('Enter')
    page.locator('#disconnect').click()
    expect(page.locator('body')).to_have_attribute('data-state', 'disconnected')
    wait(lambda: not window_menu()['visible'] and desk.owner()['phase'] == 'fenced',
         'Firefox disconnect dismisses its menu and retires the original connection')
    wait_for_cancellation(previous)
    page.locator('#reconnect').click()
    desk.ready()
    assert desk.leases[-1] != lease_before_blur
    assert focus_window_action('Fill') != opening
    page.keyboard.up('Enter')
    wait_for_cancellation(previous)
    assert window_menu()['visible']
    leave_window_menu()
    record('Firefox disconnect clears held Enter and reconnect returns to the original Notes and its menu')

    def pointer_center(box):
        canvas = page.locator('canvas').bounding_box()
        output = control.state()['state']['outputs'][0]
        return (canvas['x'] + (box['x'] + box['width']/2) * canvas['width']/output['width'],
                canvas['y'] + (box['y'] + box['height']/2) * canvas['height']/output['height'])

    def fill_geometry():
        row = next(row for row in window_menu()['actions'] if row['name'] == 'Fill')
        assert row['visible'] and row['enabled']
        return row['geometry']

    def restore_from_fill(actor):
        wait(lambda: not window_menu()['visible'] and desk.window(APP)['maximized']
             and not desk.window(APP)['layout_pending'], 'a fresh pointer release fills the original window')
        accepted = shell_state()['window_actions']['last']
        assert accepted['status'] == 'accepted' and accepted['actor'] == actor and accepted['window'] == str(first_window)
        leave_window_menu()
        focus_window_action('Restore from Fill')
        page.keyboard.press('Enter')
        wait(lambda: not window_menu()['visible'] and not desk.window(APP)['maximized']
             and not desk.window(APP)['layout_pending'], 'restore the original floating window after the pointer check')
        leave_window_menu()

    pointer_lease = desk.leases[-1]
    opening = focus_window_action('Fill')
    position = pointer_center(fill_geometry())
    page.mouse.move(*position)
    page.mouse.down()
    pressed = wait(lambda: state if (state := shell_state()['window_actions'])['pending'] == 1
                   and held() == [0, 1] else None, 'Firefox holds the original Window menu button')
    page.locator('#fit').focus()
    wait_for_cancellation(pressed['last'])
    assert window_menu()['visible'] and window_menu()['opening'] == opening
    page.mouse.up()
    page.locator('canvas').focus()
    page.mouse.click(*position)
    restore_from_fill('input')
    assert desk.leases[-1] == pointer_lease and notes()['text'] == '你好-fox'
    record('Firefox toolbar focus cancels a held Window menu click, and a fresh click confirms')

    private_display = dict(os.environ, DISPLAY=desk.session['display'], XAUTHORITY=desk.session['xauthority'])

    def x11_position(*command):
        info = subprocess.check_output(['xdotool', *command], env=private_display, text=True, timeout=5)
        fields = dict(line.split('=', 1) for line in info.splitlines() if '=' in line)
        return int(fields['X']), int(fields['Y'])

    host_x, host_y = x11_position('getwindowgeometry', '--shell', str(desk.session['host_window']))

    def drag_to_fill():
        editor()
        header = pointer_center(shell_state()['top_panel']['window_button'])
        page.mouse.move(*header)
        trace_start = len(input_frames)
        page.mouse.down()
        wait(lambda: (menu := window_menu())['visible'] and menu['native_focused']
             and menu['pointer_gesture'] and menu['page'] == 'window'
             and any(action['name'] == 'Fill' for action in menu['actions']),
             'the real header press arms a Window menu drag')
        box = fill_geometry()
        position = pointer_center(box)
        page.mouse.move(*position, steps=3)

        def reached_target():
            x, y = x11_position('getmouselocation', '--shell')
            scale = control.state()['state']['outputs'][0]['scale']
            x, y = (x-host_x)/scale, (y-host_y)/scale
            return (box['x'] <= x < box['x']+box['width'] and box['y'] <= y < box['y']+box['height']
                    and window_menu()['pointer_gesture'] and held() == [0, 1])

        try:
            wait(reached_target, 'the original held header gesture reaches Fill in the private display')
        except AssertionError:
            trace = dict(header=header, target=position, held=held(), menu=window_menu(),
                         browser_focus=page.evaluate('document.activeElement.tagName'),
                         events=page.evaluate('window.focusEvents.slice(-20)'), frames=input_frames[trace_start:])
            (run/'firefox-menu-drag-trace.json').write_text(json.dumps(trace,indent=2)+'\n')
            raise

    drag_to_fill()
    previous = shell_state()['window_actions']['last']
    page.locator('#fit').focus()
    wait_for_cancellation(previous)
    wait(lambda: not window_menu()['visible'], 'cancelling the held header gesture dismisses its popup')
    page.mouse.up()
    drag_to_fill()
    page.mouse.up()
    restore_from_fill('pointer_menu_release')
    assert desk.leases[-1] == pointer_lease and notes()['text'] == '你好-fox'
    record('Firefox toolbar focus cancels a header-to-Fill drag, and a fresh drag confirms')

    editor()
    entry = wait(lambda: next((row for row in shell_state()['switcher_ui']['dock_buttons']
                               if row['desktop_id'] == 'org.luma.Notes.desktop' and row['geometry']['visible']), None),
                 'the active Notes icon is visible in the Dock')
    dock_entry = entry['geometry']

    def dock_menu():
        return next(row for row in shell_state()['switcher_ui']['window_menus'] if row['application'] == entry['application'])

    dock = wait(lambda: next((window for window in control.state()['state']['windows']
                             if window['shell_panel'] == 'dock' and window['visible'] and window['buffer']), None),
                'the original Dock is presented')
    icon = dict(dock_entry, x=dock_entry['x']+dock['x']-dock['geometry_offset']['x'],
                y=dock_entry['y']+dock['y']-dock['geometry_offset']['y'])
    position = pointer_center(icon)

    def hold_dock_right():
        page.mouse.move(*position)
        wait(lambda: control.request('metrics')['pointer_window'] == dock['id'],
             'the real pointer reaches the visible Dock')
        page.mouse.down(button='right')
        wait(lambda: held() == [0, 1],
             'Firefox holds a real secondary press on the Notes Dock icon')
        assert not dock_menu()['visible']

    def expect_dock_right_cancelled(frame_start):
        wait(lambda: held() == [0, 0], 'browser cleanup clears the held secondary button')
        page.keyboard.press('End')
        page.keyboard.type('z')
        wait(lambda: notes()['text'] == '你好-foxz' or dock_menu()['visible'],
             'the original editor receives the next key or the old press opens its menu')
        assert not dock_menu()['visible'], dock_menu()
        assert notes()['text'] == '你好-foxz'
        page.keyboard.press('Backspace')
        wait(lambda: notes()['text'] == '你好-fox', 'restore the original Notes content')
        frames = input_frames[frame_start:]
        start = frames.index(_transport.key(0xffd5, True).hex())
        end = frames.index(_transport.key(0xffd5, False).hex(), start+1)
        assert any(frame.startswith('0500') for frame in frames[start+1:end]), frames
        assert _transport.key(0xffd3, True).hex() not in frames
        return frames[start:end+1]

    hold_dock_right()
    frame_start = len(input_frames)
    page.locator('#fit').focus()
    page.mouse.up(button='right')
    page.locator('canvas').focus()
    blur_frames = expect_dock_right_cancelled(frame_start)

    hold_dock_right()
    page.evaluate("window.releaseProbe.omit = ['pointerup', 'mouseup']")
    page.mouse.up(button='right')
    assert held() == [0, 1] and not dock_menu()['visible']
    page.evaluate("window.releaseProbe.omit = []")
    assert page.evaluate('window.releaseProbe.omitted.slice(-2)') == [['pointerup', 2], ['mouseup', 2]]
    frame_start = len(input_frames)
    page.mouse.move(position[0]+3, position[1])
    repair_frames = expect_dock_right_cancelled(frame_start)

    page.mouse.click(*position, button='right')
    wait(lambda: (menu := dock_menu())['visible'] and menu['native_focused']
         and any(row['window'] == str(first_window) for row in menu['items']),
         'a fresh secondary click opens the actual Notes Dock menu')
    page.keyboard.press('Escape')
    wait(lambda: not dock_menu()['visible'], 'Escape closes the new Dock menu')
    assert desk.leases[-1] == pointer_lease and desk.window(APP)['id'] == first_window and notes()['text'] == '你好-fox'
    record('Firefox blur and missed-release repair cancel a held Dock right click, and a fresh click opens the original menu',
           blur_frames=blur_frames, repair_frames=repair_frames)

    def viewport_geometry():
        return page.locator('#desktop').evaluate('''desktop => {
          const r=desktop.getBoundingClientRect();
          return [Math.floor(r.width / 4) * 4, Math.floor(r.height / 4) * 4];
        }''')

    page.locator('#resize').check()
    before_resize = display_state(desk, *viewport_geometry(), DPR)
    active_lease = desk.leases[-1]
    editor()
    page.keyboard.down('Control')
    try:
        wait(lambda: held() == [1, 0], 'compositor sees Ctrl with no pointer button')
        with page.expect_response(lambda response: response.request.method == 'GET'
                                  and urlsplit(response.url).path == '/output'):
            page.set_viewport_size({'width': 984, 'height': 736})
        page.wait_for_timeout(300)
        state = control.state()['state']['outputs'][0]
        assert state['configuration_id'] == before_resize['configuration_id'] and held() == [1, 0], state
        assert page.locator('body').get_attribute('data-state') == 'connected'
    finally:
        page.keyboard.up('Control')
    wait(lambda: held() == [0, 0], 'normal release of the Firefox key')
    key_resize = display_state(desk, *viewport_geometry(), DPR)
    assert key_resize['configuration_id'] > before_resize['configuration_id']
    assert desk.leases[-1] == active_lease and desk.window(APP)['id'] == first_window
    record('Firefox preserves a held key until release before applying a fractional viewport resize',
           previous_configuration=before_resize['configuration_id'], configuration=key_resize['configuration_id'],
           resized=[key_resize['width'], key_resize['height'], key_resize['physical_width'], key_resize['physical_height']])

    before_resize = key_resize
    editor(240)

    def defer_resize():
        with page.expect_response(lambda response: response.request.method == 'GET'
                                  and urlsplit(response.url).path == '/output'):
            page.set_viewport_size({'width':1044,'height':756})
        page.wait_for_timeout(300)
        state = control.state()['state']['outputs'][0]
        assert state['configuration_id'] == before_resize['configuration_id'] and held() == [0, 1], state
        assert page.locator('body').get_attribute('data-state') == 'connected'
        return lambda: display_state(desk, *viewport_geometry(), DPR)

    resized = recover_missed_releases(page, held, notes, defer_resize, input_frames, record)
    assert resized['configuration_id'] > before_resize['configuration_id']
    width, height = resized['width'], resized['height']
    assert (width,height)!=(1280,800)
    page.locator('#resize').uncheck()
    display_state(desk,1280,800,DPR)
    editor()
    page.keyboard.press('Control+End')
    page.keyboard.type('-resized',delay=45)
    wait(lambda:notes().get('text')=='你好-fox-resized','post-resize pointer and input')
    record('Firefox applies its pending fractional viewport resize after reconciling an omitted release',
           previous_configuration=before_resize['configuration_id'], configuration=resized['configuration_id'],
           resized=[width,height,resized['physical_width'],resized['physical_height']])

    transferred = 'Firefox 手动剪贴板\nsecond line'
    active_lease = desk.leases[-1]
    viewport = page.viewport_size
    resize = page.locator('#resize')

    def applied_output(reply):
        return reply.request.method == 'POST' and urlsplit(reply.url).path == '/output'

    with page.expect_response(applied_output) as output:
        resize.check()
    assert output.value.ok
    desk.ready()
    before_width = control.state()['state']['outputs'][0]['physical_width']
    desk.button.click()
    desk.field.fill(transferred)
    with page.expect_response(applied_output) as output:
        page.set_viewport_size({'width':220, 'height':125})
    assert output.value.ok
    desk.ready()
    after_width = control.state()['state']['outputs'][0]['physical_width']
    assert after_width < before_width and desk.leases[-1] == active_lease
    expect(desk.field).to_be_focused()
    expect(desk.field).to_have_value(transferred)
    clipboard_start = clipboard_action_layout(desk.panel)
    assert all(button['hit'] for button in clipboard_start['actions']), clipboard_start
    send = desk.panel.locator('#clipboard-send')
    page.keyboard.press('Tab')
    expect(send).to_be_focused()
    short_clipboard = dialog_action_layout(send)
    assert short_clipboard['actionHit'] and short_clipboard['closeHit'], short_clipboard
    assert clipboard_action_layout(desk.panel)['actions'] == clipboard_start['actions']
    page.keyboard.press('Enter')
    expect(desk.status).to_contain_text('已发送')
    desk.close_panel()
    with page.expect_response(applied_output) as output:
        resize.uncheck()
    assert output.value.ok
    display_state(desk,1280,800,DPR)
    page.set_viewport_size(viewport)
    editor()
    page.keyboard.press('Control+a')
    page.keyboard.press('Control+v')
    wait(lambda:notes().get('text')==transferred,'Firefox clipboard upload reaches actual Qt paste')
    editor()
    generation = desk.generation()
    page.keyboard.press('Control+a')
    page.keyboard.press('Control+c')
    wait(lambda:desk.generation()>generation,'Qt owns a fresh native text clipboard')
    read_clipboard_with_keyboard(page, transferred)
    page.keyboard.press('Enter')
    expect(desk.status).to_have_text(re.compile(r'^已复制到本机(?:，保留格式)?。$'))
    clipboard = ['xclip', '-selection', 'clipboard', '-o', '-t']
    received = subprocess.check_output([*clipboard, 'UTF8_STRING'], env=browser.env, timeout=3)
    assert received.decode() == transferred
    rich = '保留格式' in desk.status.inner_text()
    if rich:
        markup = subprocess.check_output([*clipboard, 'text/html'], env=browser.env, timeout=3)
        decoded_markup = unescape(markup.decode())
        assert all(line in decoded_markup for line in transferred.splitlines())
    desk.close_panel()
    record('Firefox keeps its clipboard draft across resize to 220×125 and transfers text through Qt and X11',
           physical_widths=[before_width,after_width], copied_html=rich, layout=clipboard_start)

    binary = bytes(range(256))*64
    root = run/'remote-files'
    page.set_viewport_size({'width':320, 'height':150})
    page.locator('#files-open').click()
    status = page.locator('#files-status')
    expect(status).to_contain_text('没有可下载')
    source = 'Firefox 二进制.bin'
    page.locator('#files-input').set_input_files(
        {'name':source,'mimeType':'application/octet-stream','buffer':binary})
    page.locator('#files-upload').click()
    expect(status).to_contain_text('已存入远端')
    assert (root/'Inbox'/source).read_bytes()==binary
    (root/'Outbox'/source).write_bytes(binary)
    page.locator('#files-refresh').click()
    download = page.locator('#files-outbox').get_by_role('button',name=source,exact=True)
    download.focus()
    short_files = dialog_action_layout(download)
    assert short_files['actionHit'] and short_files['closeHit'], short_files
    with page.expect_download(timeout=12000) as event:
        page.keyboard.press('Enter')
    actual = event.value
    assert actual.suggested_filename==source
    target = browser_home/'firefox-download.bin'
    actual.save_as(target)
    assert target.read_bytes()==binary
    page.locator('#files-panel').get_by_role('button',name='关闭').click()
    page.set_viewport_size(viewport)
    record('Firefox file picker and download preserve a real binary file and Unicode filename',
           downloaded_sha256=hashlib.sha256(binary).hexdigest())
    record('Firefox short clipboard and file dialogs keep Close reachable from their transfer actions',
           clipboard=short_clipboard, files=short_files)

    active_lease = desk.leases[-1]
    long_folder = upload_long_folder_in_short_preview(page, run, root/'Inbox')
    assert desk.leases[-1] == active_lease and desk.window(APP)['id'] == first_window
    record('Firefox uploads a long folder in the short preview without horizontal scrolling', layout=long_folder)
    file_transfer_keyboard_focus(page, root/'Inbox', root/'Outbox')
    assert desk.leases[-1] == active_lease
    record('Firefox restores file action focus after a real reply and preserves a later focus choice')
    file_archive_selection_on_refresh(page, root/'Outbox')
    assert desk.leases[-1] == active_lease
    record('Firefox refresh retains unchanged selections and saves a ZIP with those exact files')

    old_lease = desk.leases[-1]
    page.set_viewport_size({'width':900, 'height':700})
    page.locator('#fit').uncheck()
    assert not page.locator('#resize').is_checked()
    screen = page.locator('#desktop > div')
    def current_scroll():
        return screen.evaluate('screen => [screen.scrollLeft, screen.scrollTop]')
    scroll = screen.evaluate('screen => { screen.scrollTo(192, 140); return [screen.scrollLeft, screen.scrollTop]; }')
    assert scroll == [192, 140], scroll
    output = display_state(desk, 1280, 800, DPR)
    page.set_viewport_size({'width':1440, 'height':1040})
    wait(lambda:current_scroll()==[0, 0], 'Firefox clamps native pan in the larger viewport')
    page.set_viewport_size({'width':900, 'height':700})
    wait(lambda:current_scroll()==scroll, 'Firefox restores both offsets in the original viewport')
    assert display_state(desk, 1280, 800, DPR)['configuration_id'] == output['configuration_id']
    assert desk.leases[-1] == old_lease
    page.set_viewport_size({'width':1440, 'height':1040})
    wait(lambda:current_scroll()==[0, 0], 'Firefox is clamped before reloading')
    offer_count = len(encodings)
    offset = exporter_log.stat().st_size
    page.reload(wait_until='domcontentloaded')
    desk.ready()
    display_state(desk, 1280, 800, DPR)
    if encoding_preferences_reload:
        bandwidth = page.locator('#bandwidth-saving')
        expect(bandwidth).to_have_attribute('data-mode', 'manual')
        expect(bandwidth).to_be_checked()
        verify_frame_encoding(encodings[offer_count:offer_count + 1], exporter_log,
                              bandwidth_saving=True, offset=offset)
        record('Firefox offers lossless Tight on its first connection after reloading the manual preference')
    assert not page.locator('#fit').is_checked() and not page.locator('#resize').is_checked()
    assert current_scroll() == [0, 0]
    page.set_viewport_size({'width':900, 'height':700})
    wait(lambda:current_scroll()==scroll, 'Firefox restores the saved scroll after reloading while clamped')
    assert desk.leases[-1] != old_lease and desk.window(APP)['id'] == first_window
    assert notes().get('text') == transferred
    page.locator('canvas').focus()
    page.keyboard.press('Control+Alt+Shift+P')
    assert page.evaluate('document.activeElement.id') == 'fit'
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.id') == 'resize'
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.id') == 'preview-pan'
    frame_index = len(input_frames)
    page.keyboard.press('Space')
    assert screen.evaluate('element => document.activeElement === element')
    page.keyboard.press('ArrowRight')
    wait(lambda:current_scroll()[0]>scroll[0], 'Right pans the Firefox preview')
    page.keyboard.press('ArrowDown')
    wait(lambda:current_scroll()[1]>scroll[1], 'Down pans the Firefox preview')
    panned = current_scroll()
    page.keyboard.press('Escape')
    assert page.locator('canvas').evaluate('element => document.activeElement === element')
    keys = [frame for frame in input_frames[frame_index:] if frame.startswith(('04', 'ff'))]
    cancel = {_transport.key(0xffd5, pressed).hex() for pressed in (True, False)}
    assert set(keys) <= cancel, keys
    page.set_viewport_size(viewport)
    record('Firefox keeps native scroll after resizing and reloading while clamped, with the original Notes', scroll=scroll)
    record('Firefox pans the native preview with local arrows and returns to the canvas on Escape',
           initial=scroll,panned=panned)

    page.locator('#fit').check()
    opener = page.get_by_role('button', name='桌面尺寸')
    panel = page.get_by_role('dialog', name='固定桌面尺寸')
    opener.click()
    panel.get_by_label('宽度').fill('2240')
    panel.get_by_label('高度').fill('1760')
    panel.get_by_role('button', name='应用').click()
    custom = display_state(desk, 2240, 1760, 1.25)
    assert page.locator('#desktop-size').inner_text() == '桌面 2240×1760'
    assert page.locator('#render-scale').inner_text() == '1.25×'
    assert desk.window(APP)['id'] == first_window and notes().get('text') == transferred
    opener.click()
    width, height = panel.get_by_label('宽度'), panel.get_by_label('高度')
    width.fill('1024')
    height.fill('600')
    panel.get_by_role('button', name='使用当前尺寸').click()
    assert [width.input_value(), height.input_value()] == ['2240', '1760']
    panel.get_by_role('button', name='应用').click()
    page.wait_for_timeout(450)
    assert display_state(desk, 2240, 1760, 1.25)['configuration_id'] == custom['configuration_id']
    record('Firefox fills the presented logical dimensions rather than the HiDPI canvas size', output=custom)

    page.set_viewport_size({'width': 220, 'height': 125})
    active_lease = desk.leases[-1]
    short = apply_short_preview_size(page, 760, 548)
    display_state(desk, 760, 548, DPR)
    expect(panel).to_be_hidden()
    expect(opener).to_be_focused()
    assert desk.leases[-1] == active_lease and desk.window(APP)['id'] == first_window
    assert notes().get('text') == transferred
    record('Firefox can edit and apply fixed dimensions in the short preview', layout=short)

    page.set_viewport_size(viewport)
    opener.click()
    panel.get_by_role('button', name='恢复默认').click()
    panel.get_by_role('button', name='应用').click()
    display_state(desk, 1280, 800, DPR)
    record('Firefox keeps the selected logical size at a render scale within the server limits', output=custom)
    return first_window


def handoff(firefox, chromium, run, record, original):
    page = chromium.page
    control = firefox.control
    previous = firefox.leases[-1]
    adopted = VIEWER(page,run,firefox.session,control)
    page.goto((run/'remote-url').read_text().strip())
    expect(page.locator('body')).to_have_attribute('data-state','busy')
    assert not adopted.leases and firefox.owner()['browser_lease']==previous
    firefox.page.locator('#disconnect').click()
    wait(lambda:firefox.owner()['phase']=='fenced','Firefox lease withdraws and reaches fence')
    page.locator('#reconnect').click()
    adopted.ready()
    chromium.focus()
    assert adopted.leases[-1]!=previous and adopted.window(APP)['id']==original
    reply = adopted.post(1,lease=previous)
    assert reply==(409,{'error':'stale_connection'})
    adopted.click_window(APP,100,180)
    page.keyboard.press('Control+End')
    page.keyboard.type('-chromium',delay=45)
    wait(lambda:READ(run/'qt-ime.json').get('text','').endswith('-chromium'),
         'Chromium sends fresh input to the original Qt Notes')
    page.locator('#disconnect').click()
    wait(lambda:firefox.owner()['phase']=='fenced','Chromium generation retires')
    firefox.page.locator('#reconnect').click()
    firefox.ready()
    assert firefox.leases[-1] not in (previous,adopted.leases[-1])
    assert firefox.window(APP)['id']==original
    assert not firefox.errors and not adopted.errors
    record('exclusive control and keyboard ownership hand off from Firefox to Chromium and back to the same Qt window')


@contextmanager
def owned_process(argv, environment, log=subprocess.DEVNULL, *, pass_fds=()):
    process = subprocess.Popen(argv, env=environment, stdout=log, stderr=log,
                               start_new_session=True, pass_fds=pass_fds)
    try:
        yield process
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def standalone_switcher(run, control, directory, environment, xdotool, wid, record, expect_blur):
    def input_owner():
        current = control.request('remote_input_status')['remote_input']
        assert current['phase'] == 'active', current['phase']
        return current['source_epoch'], current['browser_lease']

    def observe():
        state = control.state()['state']
        metrics = control.request('metrics')
        return dict(switcher=state['switcher'], active=[w['id'] for w in state['windows'] if w['active']],
                    pressed=metrics['keyboard_pressed_count'], system_keys=metrics['system_keys'],
                    text=READ(run/'qt-ime.json')['text'])

    windows = control.state()['state']['windows']
    notes = next(w['id'] for w in windows if w['app_id']==APP and w['active'])
    before = observe()
    assert before['pressed'] == 0 and not before['system_keys']['physical_keys'] and not before['switcher']['active'], before
    owner = input_owner()
    samples = {'notes_id': notes, 'before': before}

    def selected_preview():
        current = observe()
        switcher = current['switcher']
        if switcher['active'] and current['system_keys']['physical_keys'] == 1 and current['pressed'] == 0:
            assert switcher['keyboard']
            selected = next(e['window'] for e in switcher['entries'] if e['id']==switcher['selected'])
            assert selected != notes and current['active'] == [notes], current
            return dict(current, selected_window=selected)

    with owned_process(['xmessage', '-title', 'Luma Switcher Focus Target',
                        '-geometry', '168x72+1428+1110', 'Separate focus target'], environment):
        target = wait(lambda: xdotool('search','--onlyvisible','--name','^Luma Switcher Focus Target',
                                     check=False), 'owned switcher focus target')

        def focus_external(release_key='Super_L'):
            xdotool('windowraise', target, 'mousemove', '--window', target, 15, 15, 'click', 1)
            wait(lambda: xdotool('getwindowfocus') == target, 'physical click focuses the external X11 window')
            xdotool('keyup', release_key)

        def ordinary_key_repress():
            log = run/'demo.log'

            def events(offset, key):
                with log.open('rb') as source:
                    source.seek(offset)
                    wire = source.read().decode(errors='replace')
                return [int(edge) for edge in re.findall(
                    rf'wl_keyboard[#@]\d+\.key\(\d+, \d+, {key}, ([01])\)', wire)]

            # evdev KEY_Q = 16 and KEY_W = 17 in the default X11 US fixture.
            offset = log.stat().st_size
            xdotool('keydown', 'q')
            wait(lambda: events(offset, 16) == [1] and observe()['pressed'] == 1,
                 'the original Notes receives an ordinary key press')
            focus_external('q')
            assert observe()['pressed'] == 1, 'the external key release is absent from the viewer'
            assert events(offset, 16) == [1]
            xdotool('windowactivate', '--sync', wid, 'key', 'q')
            wait(lambda: observe()['pressed'] == 0 and events(offset, 16)[-1:] == [0],
                 'the real release after returning clears the ordinary key')
            edges = samples['ordinary_key_repress'] = events(offset, 16)
            assert edges == [1, 0, 1, 0], edges
            assert observe()['active'] == [notes] and input_owner() == owner
            record('a new ordinary key press replaces the missed-release state before reaching Notes', edges=edges)

            before_repeat = observe()['text']
            offset = log.stat().st_size
            xdotool('keydown', 'w')
            wait(lambda: observe()['text'].startswith(before_repeat+'ww'), 'holding an ordinary key repeats in Notes')
            assert events(offset, 17) and 0 not in events(offset, 17)
            xdotool('keyup', 'w')
            wait(lambda: observe()['pressed'] == 0 and events(offset, 17)[-1:] == [0],
                 'the held key ends at the real release')
            repeated = samples['ordinary_key_repeat'] = events(offset, 17)
            assert repeated.count(0) == 1, repeated
            record('the foreground held key repeats and has only its real release', edges=repeated)

        def observe_outside():
            current = observe()
            assert xdotool('getwindowfocus') == target
            assert current['active'] == [notes], current
            if expect_blur == 'delivered':
                if not current['switcher']['active'] and not current['system_keys']['physical_keys']:
                    assert current['pressed'] == 0 and input_owner() == owner, current
                    return current
                return None
            return current

        try:
            xdotool('windowactivate','--sync',wid,'keydown','Super_L','key','Tab')
            samples['preview'] = wait(selected_preview, 'standalone Firefox opens a held Super switcher')
            started = time.monotonic()
            focus_external()
            if expect_blur == 'delivered':
                samples['outside'] = wait(observe_outside, 'blur cancels the preview while Firefox is outside focus', 2)
                record('standalone Firefox clears the held preview before returning to the viewer',
                       elapsed_seconds=time.monotonic() - started, same_input_owner=True)
            else:
                if expect_blur == 'missed':
                    time.sleep(2)
                samples['outside'] = observe_outside()
                if expect_blur == 'missed':
                    assert samples['outside']['switcher']['active'], samples['outside']
                    assert samples['outside']['system_keys']['physical_keys'] == 1, samples['outside']
            xdotool('windowactivate','--sync',wid)
            assert xdotool('getwindowfocus')==wid
            xdotool('key','z')

            def first_input():
                current = observe()
                if current['text'] == before['text']+'z' and not current['switcher']['active']:
                    assert current['active'] == [notes] and current['pressed'] == 0, current
                    assert not current['system_keys']['physical_keys'], current
                    return current

            samples['after'] = wait(first_input, 'first real key after return types once in the original Notes', 5)
            samples['elapsed_seconds'] = time.monotonic() - started
            assert input_owner() == owner
            record('standalone Firefox cancels the preview and types in the original window on return',
                   notes_id=notes, selected_window=samples['preview']['selected_window'],
                   preview_active_outside=samples['outside']['switcher']['active'],
                   physical_keys_outside=samples['outside']['system_keys']['physical_keys'], first_input='z',
                   elapsed_seconds=samples['elapsed_seconds'], same_input_owner=True)

            xdotool('keydown','Super_L','key','Tab')
            samples['before_repress'] = wait(selected_preview, 'a second held Super opens the switcher')
            focus_external()
            if expect_blur == 'delivered':
                samples['outside_repress'] = wait(observe_outside, 'the second external blur clears the preview', 2)
            else:
                samples['outside_repress'] = observe_outside()
                if expect_blur == 'missed':
                    assert samples['outside_repress']['switcher']['active'], samples['outside_repress']
            xdotool('windowactivate','--sync',wid,'keydown','Super_L')
            assert xdotool('getwindowfocus') == wid

            def fresh_super():
                current = observe()
                if not current['switcher']['active'] and current['system_keys']['physical_keys'] == 1:
                    assert current['active'] == [notes] and current['text'] == samples['after']['text'], current
                    assert current['system_keys']['pending_prefix'] == 1, current
                    return current

            samples['fresh_super'] = wait(fresh_super, 'a fresh Super press cancels the old preview without activating it', 5)
            xdotool('keyup','Super_L')
            wait(lambda: not observe()['system_keys']['physical_keys'], 'the fresh Super release clears the modifier', 5)
            assert observe()['active'] == [notes] and input_owner() == owner
            record('standalone Firefox starts a fresh Super gesture after external focus',
                   preview_active_outside=samples['outside_repress']['switcher']['active'], same_input_owner=True)

            if expect_blur == 'missed':
                ordinary_key_repress()

            xdotool('keydown','Super_L','key','Tab')
            normal = wait(selected_preview, 'a fresh held Super opens the original switcher')
            if expect_blur:
                time.sleep(2)
                samples['foreground_held'] = selected_preview()
                assert samples['foreground_held'] is not None, observe()
                assert samples['foreground_held']['selected_window'] == normal['selected_window']
            xdotool('keyup','Super_L')

            def confirmed():
                current = observe()
                if not current['switcher']['active']:
                    assert current['active'] == [normal['selected_window']], current
                    assert current['pressed'] == 0 and not current['system_keys']['physical_keys'], current
                    return current

            samples['normal_release'] = wait(confirmed, 'physical Super release confirms the selected window')
            assert samples['normal_release']['text'] == normal['text'] and input_owner() == owner
            record('normal Super release in the foreground activates the selected window',
                   selected_window=normal['selected_window'], same_input_owner=True)
        finally:
            xdotool('keyup','Super_L','q','w',check=False)
            samples['final'] = observe()
            (directory/'switcher-focus.json').write_text(json.dumps(samples,ensure_ascii=False,indent=2)+'\n')


def standalone_background(run, control, directory, environment, xdotool, wid, record):
    def owner():
        status = control.request('remote_input_status')['remote_input']
        assert status['phase'] == 'active', status
        return status['source_epoch'], status['browser_lease']

    def notes_identity():
        notes = next(window for window in control.state()['state']['windows'] if window['app_id'] == APP)
        return notes['id'], notes['pid']

    def bidi_address():
        log = (directory/'firefox.log').read_text(errors='replace')
        found = re.search(r'WebDriver BiDi listening on (ws://127\.0\.0\.1:\d+)', log)
        return found.group(1) if found else None

    initial_owner = owner()
    original_window = notes_identity()
    before = READ(run/'qt-ime.json')['text']
    address = wait(bidi_address, 'standalone Firefox announces its private loopback endpoint')
    probe = ROOT/'scripts/verify-native-firefox-background.mjs'
    completed = subprocess.run(['node', str(probe), address, wid], env=environment,
                               text=True, capture_output=True, timeout=32)
    (directory/'background-bidi.log').write_text(completed.stdout + completed.stderr)
    assert completed.returncode == 0, completed.stderr
    states = json.loads(completed.stdout)
    assert owner() == initial_owner and notes_identity() == original_window
    record('native Firefox suspends hidden continuous frames, resumes in front and keeps manual pull',
           states=states, same_input_owner=True)

    xdotool('mousemove','--window',wid,410,400,'click',1,'key','z')
    wait(lambda:READ(run/'qt-ime.json').get('text') == before + 'z',
         'native Firefox returns input to the original editor')
    assert owner() == initial_owner and notes_identity() == original_window
    record('native Firefox returns keyboard input to the same Notes window and lease')


def standalone_focus(run, control, environment, directory, binary, record, recover_missed_focus=False,
                     *, switcher_focus=False, expect_blur=None, background_updates=False):
    profile = directory/'profile'
    profile.mkdir(mode=0o700)
    (profile/'user.js').write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("browser.startup.homepage_override.mstone", "ignore");\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("browser.preonboarding.enabled", false);\n'
        'user_pref("termsofuse.bypassNotification", true);\n'
        'user_pref("browser.translations.automaticallyPopup", false);\n')
    connection = directory/'connect.html'
    connection.write_text('<script>location.replace('+
                          json.dumps((run/'remote-url').read_text().strip())+')</script>')
    connection.chmod(0o600)
    environment = environment.copy()
    environment.pop('DBUS_SESSION_BUS_ADDRESS',None)
    environment.pop('SESSION_MANAGER',None)

    def xdotool(*arguments, check=True):
        return subprocess.run(['xdotool',*map(str,arguments)], env=environment,
                              capture_output=True, text=True, check=check, timeout=4).stdout.strip()

    def window(process, title):
        output = xdotool('search','--all','--onlyvisible','--pid',process.pid,'--name',title,check=False)
        return next(iter(output.splitlines()),None)

    def pressed():
        metrics = control.request('metrics')
        return [metrics['keyboard_pressed_count'],metrics['pointer_buttons_pressed']]

    try:
        with owned_process(['dbus-run-session','--','xfwm4','--compositor=off'],environment):
            wait(lambda:'_NET_SUPPORTING_WM_CHECK(WINDOW)' in subprocess.check_output(
                ['xprop','-root','_NET_SUPPORTING_WM_CHECK'],env=environment,text=True,timeout=3),
                'private X11 window manager')
            remote_agent = ('--remote-debugging-port','0') if background_updates else ()
            with (directory/'firefox.log').open('wb') as log, owned_process(
                    [str(binary),'--no-remote','--new-instance','--profile',str(profile),
                     '--width','1440','--height','1040',*remote_agent,connection.as_uri()],environment,log) as firefox:
                wid = wait(lambda:window(firefox,'^Luma Desktop'),'standalone Firefox window')
                wait(lambda:control.request('remote_input_status')['remote_input']['phase']=='active',
                     'standalone Firefox owns a real remote lease')
                xdotool('windowactivate','--sync',wid)

                def notes_frame():
                    frame = capture(environment['DISPLAY'],environment['XAUTHORITY'],
                                    directory/'firefox-window.png',wid)
                    return frame.width>410 and frame.height>400 and min(frame.getpixel((410,400)))>185
                wait(notes_frame,'browser window displays the actual Notes surface')

                def notes_input():
                    if READ(run/'qt-ime.json').get('text','').endswith('x'):
                        return True
                    xdotool('mousemove','--window',wid,410,400,'click',1,'key','x')
                    return False

                wait(notes_input,'standalone viewer has enabled actual Notes input')
                if background_updates:
                    standalone_background(run,control,directory,environment,xdotool,wid,record)
                    return
                if switcher_focus:
                    standalone_switcher(run, control, directory, environment, xdotool, wid, record, expect_blur)
                    return
                try:
                    xdotool('mousemove','--window',wid,410,400,'click',1,'keydown','Control_L','mousedown',1)
                    before = wait(lambda: held if all(held:=pressed()) else None,
                                  'standalone Firefox holds both remote inputs')
                    with owned_process(['xmessage','-title','Luma Native Focus Target','Separate focus target'],
                                       environment) as other:
                        def target_window():
                            if other.poll() is not None:
                                raise AssertionError('Native focus target exited early')
                            names = xdotool('search','--onlyvisible','--name',
                                            '^Luma Native Focus Target',check=False).splitlines()
                            return names[0] if names else None
                        target = wait(target_window,'owned native focus target')
                        xdotool('windowactivate','--sync',target)
                        assert xdotool('getwindowfocus')==target
                        if recover_missed_focus:
                            # Release the actual X11 input in the other window, before returning.
                            xdotool('mousemove','--window',target,12,16,'keyup','Control_L','mouseup',1)
                            outside = pressed()
                            assert outside[0]==1, 'Firefox delivered the Ctrl release rather than missing it'
                            observation = {'pressed':before,'while_outside':outside}
                            try:
                                xdotool('windowactivate','--sync',wid,'mousemove','--window',wid,420,420)
                                wait(lambda:pressed()==[0,0],
                                     'first real pointer movement repairs state after missing blur',5)
                                xdotool('key','z')
                                wait(lambda:READ(run/'qt-ime.json').get('text','').endswith('z'),
                                     'the first key reaches the original Notes as plain text')
                            finally:
                                observation['after_return'] = pressed()
                                (directory/'missed-focus.json').write_text(json.dumps(observation,indent=2)+'\n')
                            name = 'Firefox returning to the canvas recovers input after missing native blur'
                        else:
                            wait(lambda:pressed()==[0,0],'actual native window focus clears both remote inputs',8)
                            name = 'standalone Firefox releases held keyboard and pointer after a real X11 window switch'
                        record(name,runtime=subprocess.check_output([binary,'--version'],env=environment,text=True).strip(),
                               executable_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                               pressed_before=before,pressed_after=pressed())
                finally:
                    xdotool('mouseup',1,'keyup','Control_L',check=False)
    finally:
        connection.unlink(missing_ok=True)


def native_firefox_display(run, control, directory, binary, record, expect_blur, *, background_updates=False):
    config = directory/'browser-config'
    shortcuts = config/'xfce4/xfconf/xfce-perchannel-xml/xfce4-keyboard-shortcuts.xml'
    shortcuts.parent.mkdir(parents=True)
    # XFWM normally owns Super+Tab on this host. Let the isolated viewer receive it.
    shortcuts.write_text('''
<channel name="xfce4-keyboard-shortcuts" version="1.0">
  <property name="xfwm4" type="empty">
    <property name="custom" type="empty">
      <property name="override" type="bool" value="true"/>
    </property>
  </property>
</channel>
''')
    with DisplayLease(300, 400) as lease:
        environment = dict(os.environ, DISPLAY=f':{lease.number}',
                           XAUTHORITY=str(directory/'browser-Xauthority'),
                           MOZ_ENABLE_WAYLAND='0', GDK_BACKEND='x11',
                           XDG_CONFIG_HOME=str(config),
                           XDG_CACHE_HOME=str(directory/'browser-cache'))
        if background_updates:
            environment['HOME'] = str(directory)
        subprocess.run(['xauth','-f',environment['XAUTHORITY'],'add',environment['DISPLAY'],
                        '.',secrets.token_hex(16)], env=environment, check=True, capture_output=True)
        with (directory/'browser-xvfb.log').open('wb') as log, owned_process(
                ['Xvfb',environment['DISPLAY'],'-screen','0','1600x1200x24','-nolisten','tcp',
                 '-auth',environment['XAUTHORITY']],environment,log,pass_fds=(lease.fd,)) as xvfb:
            wait_xserver(xvfb, lease.number)
            standalone_focus(run, control, environment, directory, binary, record,
                             switcher_focus=not background_updates, expect_blur=expect_blur,
                             background_updates=background_updates)
        assert not Path(f'/tmp/.X11-unix/X{lease.number}').exists()
        assert not Path(f'/tmp/.X{lease.number}-lock').exists()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox-executable',type=Path,help='use this explicitly selected Playwright-patched Firefox')
    parser.add_argument('--native-firefox',type=Path,help='also test physical X11 focus in this standalone Firefox')
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--recover-missed-focus',action='store_true',
                       help='validate return input after a standalone browser misses native blur')
    modes.add_argument('--native-switcher-focus',action='store_true',
                       help='verify a held window switcher across an external X11 focus change')
    modes.add_argument('--native-background-updates',action='store_true',
                       help='verify continuous updates across real standalone Firefox tabs')
    parser.add_argument('--expect-switcher-blur', choices=('delivered', 'missed'),
                        help='require either immediate cancellation or recovery after a missed blur')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--encoding-preferences-reload', action='store_true',
                        help='require the manual lossless preference to survive Firefox’s viewer reload')
    args=parser.parse_args()
    if args.recover_missed_focus and not args.native_firefox:
        parser.error('--recover-missed-focus requires --native-firefox')
    native_only = args.native_switcher_focus or args.native_background_updates
    if native_only and not args.native_firefox:
        parser.error('the standalone Firefox check requires --native-firefox')
    if args.expect_switcher_blur and not args.native_switcher_focus:
        parser.error('--expect-switcher-blur requires --native-switcher-focus')
    if args.encoding_preferences_reload and native_only:
        parser.error('--encoding-preferences-reload requires the viewer exercise')
    verification = ROOT / '.local/verification'
    verification.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=verification, prefix='remote-firefox-'))
    print(base,flush=True)
    home, browser_home, chrome_home, run = (base/name for name in
        ('desktop-home','firefox-home','chromium-home','session'))
    for directory in (home,browser_home,chrome_home):
        directory.mkdir(mode=0o700)
    result={'passed':False,'checks':[]}
    if native_only:
        references = _transport.reference_processes()
    launch = LAUNCH
    product_root = ROOT
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(bundle_name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
        launch = partial(launch, session_root=product_root, launcher=launcher)
        result['installed_bundle'] = dict(name=bundle_name, commit=bundle['commit'], profile=bundle['profile'])
    result['viewer_sha256'] = hashlib.sha256((product_root/'remote/viewer.js').read_bytes()).hexdigest()
    result['clipboard_layout_sha256'] = {
        file: hashlib.sha256((product_root/file).read_bytes()).hexdigest()
        for file in ('remote/index.html', 'remote/style.css')
    }
    result['files_js_sha256'] = hashlib.sha256((product_root/'remote/files.js').read_bytes()).hexdigest()
    result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result['browser_fixture_sha256'] = hashlib.sha256((ROOT/'scripts/browser_fixture.py').read_bytes()).hexdigest()

    def record(name,**values):
        result['checks'].append(dict(name=name,**values))
        print(name,flush=True)
    try:
        profile_args = ['--profile', args.profile] if args.profile else []
        if native_only:
            flags = [*profile_args, '--with-gtk']
        else:
            flags = [*profile_args, '--with-ime', '--with-remote-clipboard', '--with-remote-files']
            if supports_remote_fixed_size(product_root):
                flags.append('--remote-fixed-size')
        trace = {'WAYLAND_DEBUG': 'client'} if args.expect_switcher_blur == 'missed' else None
        if args.native_background_updates:
            trace = {'LUMA_RFB_CONTINUOUS_UPDATES': '1'}
        with launch(run,home,None,remote=True,extra_args=flags,extra_env=trace) as (_,session), \
                ControlClient(session['runtime']) as control:
            if native_only:
                binary = args.native_firefox.resolve(strict=True)
                result['firefox_version'] = subprocess.check_output([binary,'--version'],text=True,timeout=5).strip()
                result['firefox_executable_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
                if args.native_switcher_focus:
                    result['expected_switcher_blur'] = args.expect_switcher_blur
                else:
                    probe = ROOT/'scripts/verify-native-firefox-background.mjs'
                    result['background_probe_sha256'] = hashlib.sha256(probe.read_bytes()).hexdigest()
                native_firefox_display(run,control,browser_home,binary,record,args.expect_switcher_blur,
                                       background_updates=args.native_background_updates)
            else:
                with sync_playwright() as p:
                    executable = args.firefox_executable or Path(p.firefox.executable_path)
                    result['firefox_executable_sha256']=hashlib.sha256(executable.read_bytes()).hexdigest()
                    browser=BrowserFixture(run,p,firefox=True,firefox_executable=args.firefox_executable,
                                           device_scale_factor=DPR,environment={'HOME':str(browser_home)})
                    try:
                        result['firefox_version']=browser.browser.version
                        desk=VIEWER(browser.page,run,session,control)
                        original = exercise_firefox(desk, browser, run, browser_home, record,
                                                    encoding_preferences_reload=args.encoding_preferences_reload)
                        second_run = base/'chromium'
                        second_run.mkdir()
                        chrome=BrowserFixture(second_run,p,environment={'HOME':str(chrome_home)})
                        try:
                            result['chromium_version']=chrome.browser.version
                            handoff(desk,chrome,run,record,original)
                        finally:
                            chrome.close()
                        if args.native_firefox:
                            directory=base/'native-firefox'
                            native_home=directory/'home'
                            native_home.mkdir(parents=True,mode=0o700)
                            with launch(directory/'session',native_home,None,remote=True,extra_args=profile_args) as (_,native), \
                                    ControlClient(native['runtime']) as native_control:
                                standalone_focus(directory/'session',native_control,browser.env,directory,
                                                 args.native_firefox.resolve(),record,args.recover_missed_focus)
                                assert native['compositor_build']==session['compositor_build']
                    finally:
                        browser.close()
            running_core = Path('/proc', str(session['compositor_pid']), 'exe')
            if args.installed_bundle:
                assert running_core.resolve().is_relative_to(product_root)
            result['running_core_sha256'] = hashlib.sha256(running_core.read_bytes()).hexdigest()
            assert result['running_core_sha256']==session['compositor_build']['sha256']
        if args.installed_bundle:
            assert releases.validate(bundle_name) == (product_root, bundle)
            result['installed_bundle']['sealed_after_run'] = True
        if native_only:
            assert READ(run/'session.json')['session_status'] == 'stopped'
            assert all((_transport.identity(int(pid)) or {}).get('start_ticks') == value['start_ticks']
                       for pid, value in references.items())
            result['cleanup'] = dict(session='stopped', runtime_removed=not Path(session['runtime']).exists(),
                                     private_browser_display_removed=True, reference_processes_unchanged=True)
        result['passed']=True
    finally:
        (base/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':
    main()
