#!/usr/bin/env python3
"""Exercise browser and system shortcuts on a real desktop with its own Chromium."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from validation import DesktopTarget, path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
VIEWER = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))['Viewer']
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CONTROL = 0xffe3
CANCEL = 0xffd5
SYSTEM = ['super+Tab', 'super+shift+Tab', 'super+F9', 'super+F10', 'super+Space', 'super+alt+d']


def paired(edges, *symbols):
    # Opening the dialog drains held input with paired F24 markers.
    # No marker or other key may split the actual chord.
    while edges[:2] == [(CANCEL, True), (CANCEL, False)]:
        edges = edges[2:]
    assert edges == [(k, True) for k in symbols] + [(k, False) for k in reversed(symbols)], edges


def check_system_keys(desk, frames, clean, guest_window, record):
    page = desk.page
    panel = page.locator('#shortcut-panel')

    def send(chord, *keys):
        start = len(frames)
        page.locator('#shortcut-open').click()
        if chord == 'Escape':
            panel.locator('#shortcut-keys').check()
            panel.locator('[data-key="Escape"]').click()
        else:
            panel.locator(f'[data-shortcut="{chord}"]').click()
        expect(panel).to_be_hidden()
        expect(page.locator('#desktop canvas')).to_be_focused()
        paired(frames[start:], *keys)
        wait(clean, 'all keys released after ' + chord)

    send('super+Tab', 0xffeb, 0xff09)
    wait(lambda: desk.window('org.luma.Probe')['active'], 'Super+Tab switches to Notes')
    send('super+shift+Tab', 0xffeb, 0xffe1, 0xff09)
    wait(lambda: guest_window()['active'], 'reverse switch returns to Chromium')
    for chord, sym, scope in [('super+F9', 0xffc6, 'workspace'), ('super+F10', 0xffc7, 'application')]:
        send(chord, 0xffeb, sym)
        scene = wait(lambda: desk.control.request('metrics')['overview'], 'open ' + scope + ' overview')
        assert scene['scope'] == scope
        send('Escape', 0xff1b)
        wait(lambda: not desk.control.request('metrics')['overview'] and guest_window()['active'],
             'remote Escape closes ' + scope + ' overview')
    send('super+Space', 0xffeb, 0x20)
    wait(lambda: SESSION['read'](desk.run/'shell-state.json')['switcher_ui']['catalog_popup_native_focused'],
         'search has native keyboard focus')
    send('Escape', 0xff1b)
    wait(lambda: not SESSION['read'](desk.run/'shell-state.json')['catalog_popup_visible'] and
         guest_window()['active'], 'remote Escape returns from Search')
    record('switch applications both ways, open each overview and Search, and dismiss them with remote Escape')


def check_keypad(desk, frames, clean, tab, record):
    page = desk.page
    opener, panel = page.locator('#shortcut-open'), page.locator('#shortcut-panel')
    keys = panel.locator('#shortcut-keys')
    ctrl = panel.locator('[data-modifier="ctrl"]')
    tab.evaluate("""() => {
        document.body.innerHTML = '<input value="one two"><input>';
        window.received = [];
        for (const type of ['keydown', 'keyup']) {
            addEventListener(type, e => {
                if (['ArrowLeft', 'F2', 'Tab'].includes(e.code))
                    received.push([type, e.code, e.ctrlKey, e.shiftKey]);
            });
        }
    }""")

    # A newly created Chromium tab can retain native omnibox focus even
    # after navigation. Give the synthetic document real input focus.
    field = tab.locator('input').first
    field.click()
    field.evaluate('field => field.setSelectionRange(7, 7)')
    assert tab.evaluate('document.hasFocus() && document.activeElement === document.querySelector("input")')

    def received(code, modified=False):
        tab.wait_for_function('received.length >= 2', timeout=5000)
        assert tab.evaluate('received.splice(0)') == [[kind, code, modified, modified]
                                                      for kind in ('keydown', 'keyup')]
        expect(page.locator('#desktop canvas')).to_be_focused()
        wait(clean, 'no held keys after ' + code)

    def open_panel():
        if not opener.is_visible():
            page.locator('#more-options').click()
        opener.click()
        expect(panel.locator('#shortcut-presets')).to_be_checked()
        expect(panel.locator('[data-modifier][aria-pressed=true]')).to_have_count(0)

    start = len(frames)
    open_panel()
    expect(panel.locator('[autofocus]')).to_be_focused()
    page.keyboard.press('Tab')
    expect(panel.locator('#shortcut-presets')).to_be_focused()
    page.keyboard.press('ArrowRight')
    expect(keys).to_be_checked()
    page.keyboard.press('Tab')
    expect(ctrl).to_be_focused()
    page.keyboard.down('Enter')
    try:
        page.keyboard.down('Enter')
    finally:
        page.keyboard.up('Enter')
    expect(ctrl).to_have_attribute('aria-pressed', 'true')
    page.keyboard.press('Tab')
    page.keyboard.press('Space')
    expect(panel.locator('[data-modifier="shift"]')).to_have_attribute('aria-pressed', 'true')
    for name in ['alt', 'super', 'Escape', 'Tab', 'Enter', 'Space', 'ArrowLeft']:
        page.keyboard.press('Tab')
        action = panel.locator(f'[data-modifier="{name}"], [data-key="{name}"]')
        expect(action).to_be_focused()
        expect(action).to_be_in_viewport(ratio=1)
    paired(frames[start:])
    assert clean() and panel.evaluate('p => p.scrollWidth === p.clientWidth')
    page.keyboard.press('Enter')
    expect(panel).to_be_hidden()
    paired(frames[start:], CONTROL, 0xffe1, 0xff51)
    received('ArrowLeft', True)
    assert tab.evaluate('[document.activeElement.selectionStart, document.activeElement.selectionEnd]') == [4, 7]
    record('390px keyboard navigation and held Enter select modifiers locally; one chord selects a word remotely')

    start = len(frames)
    open_panel()
    keys.check()
    panel.locator('[data-key="Tab"]').click()
    received('Tab')
    paired(frames[start:], 0xff09)
    expect(tab.locator('input').last).to_be_focused()

    start = len(frames)
    open_panel()
    keys.check()
    f2 = panel.locator('[data-key="F2"]')
    f2.evaluate('button => button.click()')
    f2.click(modifiers=['Shift'])
    expect(panel).to_be_visible()
    paired(frames[start:])
    touch = page.context.new_cdp_session(page)
    try:
        touch.send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        box = f2.bounding_box()
        point = dict(x=box['x'] + box['width']/2, y=box['y'] + box['height']/2)
        touch.send('Input.dispatchTouchEvent', dict(type='touchStart', touchPoints=[point]))
        touch.send('Input.dispatchTouchEvent', dict(type='touchEnd', touchPoints=[]))
        received('F2')
    finally:
        touch.detach()
    paired(frames[start:], 0xffbf)
    record('plain Tab moves focus in the guest and only the trusted unmodified touch sends F2')


def check_command_keys(page, frames, clean, *, viewer=None):
    # The same noVNC instance interprets events from both browser windows.
    viewer = viewer or page
    # Trusted Chromium events exercise noVNC's Mac translation on this Linux
    # fixture. An actual Mac can still reserve shortcuts before the viewer.
    def edges(start, expected):
        assert page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'")
        assert frames[start:] == expected, frames[start:]
        wait(clean, 'all physical and forwarded shortcut keys released')

    def chord(code, sym):
        start = len(frames)
        page.keyboard.press(f'{code}+i')
        edges(start, [(sym, True), (ord('i'), True), (ord('i'), False), (sym, False)])

    chord('MetaLeft', 0xffeb)
    chord('MetaRight', 0xffec)
    chord('AltLeft', 0xffe9)
    chord('AltRight', 0xffea)
    viewer.evaluate("Object.defineProperty(navigator, 'platform', {value:'MacIntel', configurable:true})")
    try:
        chord('MetaLeft', 0xffeb)
        chord('MetaRight', 0xffec)
        chord('AltLeft', 0xff7e)
        chord('AltRight', 0xfe03)
        # Option before Command must switch back to Mode_switch while
        # Option is still held. Right Option remains a level selector.
        start = len(frames)
        page.keyboard.down('AltLeft')
        page.keyboard.press('MetaRight+v')
        page.keyboard.press('i')
        page.keyboard.up('AltLeft')
        edges(start, [(0xff7e, True), (0xff7e, False), (0xffe9, True), (0xffec, True),
                      (ord('v'), True), (ord('v'), False), (0xffec, False), (0xffe9, False),
                      (0xff7e, True), (ord('i'), True), (ord('i'), False), (0xff7e, False)])
        for option, symbol in [('AltLeft', 0xffe9), ('AltRight', 0xfe03)]:
            start = len(frames)
            page.keyboard.press(f'MetaLeft+{option}+i')
            edges(start, [(0xffeb, True), (symbol, True), (ord('i'), True),
                          (ord('i'), False), (symbol, False), (0xffeb, False)])
        # Keep Command down between Copy and Move Here. Simulate the C
        # release omitted by the host until after Command has gone up.
        start = len(frames)
        page.keyboard.down('MetaLeft')
        page.keyboard.down('c')
        page.keyboard.press('AltLeft+v')
        page.keyboard.up('MetaLeft')
        page.keyboard.up('c')
        edges(start, [(0xffeb, True), (ord('c'), True), (0xffe9, True),
                      (ord('v'), True), (ord('v'), False), (0xffe9, False),
                      (CANCEL, True), (ord('c'), False), (CANCEL, False), (0xffeb, False)])
        # A trusted next character carries Option alone after a lost
        # Command release. The restore must be outside the cleanup pair.
        start = len(frames)
        page.keyboard.down('MetaLeft')
        page.keyboard.down('AltLeft')
        cdp = page.context.new_cdp_session(page)
        try:
            for kind in ('rawKeyDown', 'keyUp'):
                cdp.send('Input.dispatchKeyEvent', dict(type=kind, code='KeyI', key='i',
                                                       windowsVirtualKeyCode=73, modifiers=1))
        finally:
            cdp.detach()
            page.keyboard.up('MetaLeft')
            page.keyboard.up('AltLeft')
        edges(start, [(0xffeb, True), (0xffe9, True), (CANCEL, True), (0xffeb, False),
                      (CANCEL, False), (0xffe9, False), (0xff7e, True), (ord('i'), True),
                      (ord('i'), False), (0xff7e, False)])
        # Release Command before its companion. The companion keyup can be
        # absent on macOS. Late repeats and keyup must stay local.
        start = len(frames)
        page.keyboard.down('MetaLeft')
        page.keyboard.down('i')
        page.keyboard.up('MetaLeft')
        expected = [(0xffeb, True), (ord('i'), True), (CANCEL, True),
                    (ord('i'), False), (CANCEL, False), (0xffeb, False)]
        edges(start, expected)
        page.keyboard.down('i')
        page.keyboard.up('i')
        edges(start, expected)
        start = len(frames)
        page.keyboard.press('i')
        edges(start, [(ord('i'), True), (ord('i'), False)])
    finally:
        viewer.evaluate('delete navigator.platform')


def exercise(base, session, run, home, result, record, extended, command_support):
    direct = result['direct_desktop']
    english = result['viewer_language'] == 'en'
    profile = base/'remote-browser'
    env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
               WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'])
    env.pop('WAYLAND_SOCKET', None)
    arguments = ['/usr/bin/chromium', '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
                 '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                 '--password-store=basic', f'--user-data-dir={profile}', '--remote-debugging-port=0',
                 '--window-size=900,560', 'about:blank']
    with (base/'remote-chromium.log').open('wb') as log:
        guest = subprocess.Popen(arguments, env=env, stdout=log, stderr=log, start_new_session=True)
    try:
        def port():
            path = profile/'DevToolsActivePort'
            if path.exists():
                lines = path.read_text().splitlines()
                if len(lines) == 2:
                    return int(lines[0])

        with sync_playwright() as p, ControlClient(session['runtime']) as control:
            remote = p.chromium.connect_over_cdp(f'http://127.0.0.1:{wait(port, "remote Chromium CDP")}',
                                                 no_defaults=True)
            remote_context = remote.contexts[0]
            original_tab = remote_context.pages[0]
            viewer = BrowserFixture(base, p, device_scale_factor=2 if direct else 1, chromium_native_scale=direct)
            try:
                page = viewer.page
                # Keep the original tab so focus follows a real Ctrl+T. A new
                # Playwright context can emulate focus on the old background tab.
                display = page.context.new_cdp_session(page) if direct else None

                def viewport(width, height):
                    if display:
                        display.send('Emulation.setDeviceMetricsOverride', dict(
                            width=width, height=height, deviceScaleFactor=2, mobile=False))
                    else:
                        page.set_viewport_size(dict(width=width, height=height))

                desk = VIEWER(page, run, session, control)
                frames = []

                def observe(socket):
                    if urlsplit(socket.url).path == '/websocket':
                        def frame(payload):
                            if isinstance(payload, bytes) and len(payload) == 8 and payload[0] == 4:
                                frames.append((int.from_bytes(payload[4:], 'big'), bool(payload[1])))
                            elif isinstance(payload, bytes) and len(payload) == 12 and payload[:2] == b'\xff\0':
                                frames.append((int.from_bytes(payload[4:8], 'big'), bool(payload[3])))
                        socket.on('framesent', frame)

                def drive(*args):
                    subprocess.run(['xdotool', *args], env=viewer.env, check=True, timeout=5)

                def clean():
                    metrics = control.request('metrics')
                    keys = metrics['system_keys']
                    return (not keys['physical_keys'] and not keys['consumed_keys'] and not keys['pending_prefix']
                            and not metrics['keyboard_pressed_count'] and not metrics['keyboard_forwarded_pressed_count'])

                def focus():
                    page.bring_to_front()
                    viewer.focus()
                    page.locator('#desktop canvas').focus()
                    wait(lambda: page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'"),
                         'authenticated canvas has browser keyboard focus')
                    wait(lambda: guest_window()['active'], 'remote Chromium has window focus')

                def guest_window():
                    return next((w for w in control.state()['state']['windows']
                                 if w['pid'] == guest.pid and w['visible'] and w['buffer']), {})

                def sent(start, key, shift=False):
                    edges = [(sym, down) for sym, down in frames[start:] if sym != CANCEL]
                    symbol = 0xff09 if key == 'Tab' else ord(key)
                    keys = [CONTROL] + ([0xffe1] if shift else []) + [symbol]
                    assert edges == [(k, True) for k in keys] + [(k, False) for k in reversed(keys)], edges

                def shortcut(key, shift=False):
                    opener.click()
                    start = len(frames)
                    chord = ('shift+' if shift else '') + key
                    panel.locator(f'[data-shortcut="{chord}"]').click()
                    wait(clean, 'remote shortcut releases all keys')
                    sent(start, key, shift)
                    assert page.evaluate("document.activeElement.tagName === 'CANVAS'")

                page.on('websocket', observe)
                link = (run/'remote-url').read_text().strip()
                if direct:
                    assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
                    # Observe trusted events before the viewer can stop a repeat
                    # at window capture. Record only the explicit held-key test.
                    page.add_init_script("""(() => {
                        for (const type of ['keydown', 'keyup']) {
                            window.addEventListener(type, e => {
                                if (e.code === 'Enter') window.lumaTestEnter?.push(
                                    [type, e.target.id || e.target.tagName,
                                     document.activeElement.id || document.activeElement.tagName,
                                     e.repeat, e.isTrusted]);
                            }, {capture: true, passive: true});
                        }
                    })()""")
                    measure = ViewerMeasurement(page)
                if english:
                    url = urlsplit(link)
                    link = url._replace(query=url.query + '&lang=en').geturl()
                page.goto(link)
                desk.ready()
                expect(page.locator('html')).to_have_attribute('lang', result['viewer_language'])
                window = wait(guest_window, 'visible remote Chromium')
                desk.click_window(window['app_id'], window['width']//2, window['height']//2)
                focus()
                lease = desk.leases[-1]
                if direct:
                    result['hd'] = measure.hd_connection(session, control, desk.owner(), lease, scale=2)
                opener = page.locator('#shortcut-open')
                panel = page.locator('#shortcut-panel')
                result['browsers'] = dict(viewer=viewer.browser.version, remote=remote.version)
                # The real host keeps its privileged New Tab combination.
                with page.context.expect_page() as new:
                    start = len(frames)
                    drive('key', 'ctrl+t')
                host_extra = new.value
                try:
                    wait(clean, 'reserved host chord releases the remote Control press')
                finally:
                    result['host_tab'] = page.evaluate('() => ({hidden:document.hidden,focused:document.hasFocus()})')
                    result['host_keys'] = frames[start:]
                assert result['host_tab'] == {'hidden': True, 'focused': False}
                assert all(symbol != ord('t') for symbol, _ in frames[start:]) and len(remote_context.pages) == 1
                assert page.locator('body').get_attribute('data-state') == 'connected'
                host_extra.close()
                focus()
                record('physical Ctrl+T opens a local tab and retires remote modifiers without sending T')

                if command_support:
                    check_command_keys(page, frames, clean)
                    record('Linux and simulated Mac preserve left/right Super and Option mappings, cancel lost keyup')

                opener.focus()
                drive('key', 'Return')
                panel.wait_for(state='visible')
                assert page.evaluate("document.activeElement.textContent.trim()") == ('Cancel' if english else '取消')
                if command_support:
                    description = '以浏览器为例，操作因应用而异。'
                    if english:
                        description = 'These Ctrl shortcuts are for browsers. Actions vary by app.'
                    elif result['dock_shortcut']:
                        description = 'Ctrl 快捷键' + description
                    expect(panel).to_have_accessible_description(description)
                    expect(panel.locator('[data-shortcut="w"]')).to_have_accessible_name(
                        'Ctrl+W Close tab or window' if english else 'Ctrl+W 关闭标签页或窗口')
                    record('the viewer identifies the key sent and qualifies its browser-specific example')
                page.screenshot(path=base/'shortcuts.png')
                start = len(frames)
                drive('key', 'Escape')
                panel.wait_for(state='hidden')
                wait(clean, 'closing the dialog left the remote seat idle')
                assert all(x == CANCEL for x, _ in frames[start:]) and len(remote_context.pages) == 1
                record('keyboard opening and Escape are local to the viewer dialog')

                if result['dock_shortcut']:
                    dock = panel.locator('[data-shortcut="super+alt+d"]')
                    preference = run/'config/luma/appearance.json'

                    def dock_applied(hidden):
                        state = control.state()['state']
                        return (state.get('dock_auto_hide') is hidden and preference.exists()
                                and SESSION['read'](preference).get('dock_auto_hide', False) is hidden
                                and any(w['shell_panel'] == 'dock' and w['buffer'] and w['visible'] is not hidden
                                        for w in state['windows']))

                    assert not control.state()['state']['dock_auto_hide']
                    page.evaluate("Object.defineProperty(navigator, 'platform', {value:'MacIntel', configurable:true})")
                    try:
                        opener.click()
                        expect(dock).to_have_accessible_name(
                            'Super+Alt+D Toggle Dock auto-hide (⌥⌘D)' if english else 'Super+Alt+D 切换 Dock 自动隐藏（⌥⌘D）')
                        start = len(frames)
                        dock.evaluate('button => button.click()')
                        dock.click(modifiers=['Shift'])
                        expect(panel).to_be_visible()
                        assert all(sym == CANCEL for sym, _ in frames[start:]) and clean()
                        assert not control.state()['state']['dock_auto_hide']
                        record('Untrusted or modified clicks cannot send a Dock shortcut')
                        for hidden in (True, False):
                            start = len(frames)
                            if hidden:
                                # Only the simulated host platform changed. The shortcut
                                # must still reach the guest as left Super and left Alt.
                                panel.locator('[autofocus]').focus()
                                for _ in range(1 + len(SYSTEM) if result['keypad'] else 9):
                                    page.keyboard.press('Tab')
                                expect(dock).to_be_focused()
                                page.screenshot(path=base/'dock-focus.png')
                            else:
                                opener.click()
                            if hidden:
                                page.keyboard.press('Enter')
                            else:
                                dock.click()
                            expect(panel).to_be_hidden()
                            expect(page.locator('#desktop canvas')).to_be_focused()
                            wait(lambda: dock_applied(hidden) and clean(), 'Dock preference and visibility match')
                            paired(frames[start:], 0xffeb, 0xffe9, ord('d'))
                            assert desk.owner()['browser_lease'] == lease and guest_window()['active']
                            assert remote_context.pages == [original_tab] and not desk.errors
                        record('Simulated Mac Enter and click each toggle the Dock once through one paired Super+Alt+D')
                    finally:
                        page.evaluate('delete navigator.platform')

                if result['keypad']:
                    check_system_keys(desk, frames, clean, guest_window, record)
                    start = len(frames)
                    opener.click()
                    panel.locator('#shortcut-keys').check()
                    panel.locator('[data-modifier="alt"]').click()
                    with page.context.expect_page() as new:
                        drive('key', 'ctrl+t')
                    host_tab = new.value
                    page.wait_for_function('document.hidden && !document.hasFocus()', polling=100)
                    expect(panel).to_be_hidden()
                    host_tab.close()
                    page.bring_to_front()
                    viewer.focus()
                    page.wait_for_function('!document.hidden && document.hasFocus()')
                    desk.ready()
                    expect(panel.locator('[data-modifier][aria-pressed=true]')).to_have_count(0)
                    paired(frames[start:])
                    record('losing focus to a real host tab discards the pending Alt without sending it')

                opener.click()
                start = len(frames)
                with remote_context.expect_page() as new:
                    panel.locator('[data-shortcut="t"]').click()
                remote_extra = new.value
                assert len(page.context.pages) == 1 and page.context.pages[0] == page
                wait(clean, 'remote new-tab chord releases both keys')
                sent(start, 't')
                focus()
                record('the toolbar sends exactly Ctrl+T to remote Chromium and only its tab count increases')

                if extended:
                    remote_extra.goto('data:text/html,<title>Shortcut fixture</title>Remote')
                    shortcut('Tab')
                    wait(lambda: original_tab.evaluate('!document.hidden'), 'next remote tab is visible')
                    shortcut('Tab', shift=True)
                    wait(lambda: remote_extra.evaluate('!document.hidden'), 'previous remote tab is visible')
                    record('Ctrl+Tab and Ctrl+Shift+Tab change only the remote active tab')

                    if direct:
                        result['hd_after_tab'] = measure.hd_connection(
                            session, control, desk.owner(), lease, scale=2)
                        assert result['hd_after_tab'] == result['hd']

                    def resize_viewer(width, height):
                        with page.expect_response(lambda r: r.request.method == 'POST' and
                                                  urlsplit(r.url).path == '/output') as change:
                            viewport(width, height)
                        assert change.value.ok
                        desk.ready()
                        wait(lambda: guest_window()['active'], 'remote Chromium stays active after resize')
                        assert page.evaluate('[innerWidth, innerHeight]') == [width, height]
                        if direct:
                            output = measure.hd_connection(session, control, desk.owner(), lease, scale=2)
                            assert output['lease_generation'] == result['hd']['lease_generation']

                    wide = page.evaluate('[innerWidth, innerHeight]')
                    if result['keypad']:
                        resize_viewer(390, 844)
                        check_keypad(desk, frames, clean, remote_extra, record)
                    resize_viewer(220, 125)
                    start = len(frames)
                    if not opener.is_visible():
                        more = page.locator('#more-options')
                        more.focus()
                        page.keyboard.press('Enter')
                        expect(opener).to_be_visible()
                    opener.focus()
                    page.keyboard.press('Enter')
                    expect(panel.locator('[autofocus]')).to_be_focused()
                    expect(panel.locator('[autofocus]')).to_be_in_viewport(ratio=1)
                    result['compact_shortcuts'] = []
                    chords = ['t', 'w', 'Tab', 'shift+Tab', 'shift+t', 'l', 'f', 'r']
                    if result['keypad']:
                        page.keyboard.press('Tab')
                        expect(panel.locator('#shortcut-presets')).to_be_focused()
                        chords = SYSTEM + chords
                    elif result['dock_shortcut']:
                        chords.append('super+alt+d')
                    for chord in chords:
                        page.keyboard.press('Tab')
                        action = panel.locator(f'[data-shortcut="{chord}"]')
                        expect(action).to_be_focused()
                        bounds = action.evaluate("""node => {
                            const r = node.getBoundingClientRect(), body = node.parentElement;
                            const top = body.getBoundingClientRect().top + body.clientTop;
                            return {chord: node.dataset.shortcut, height: r.height, available: body.clientHeight,
                                    fully_visible: r.top >= top - 0.5 && r.bottom <= top + body.clientHeight + 0.5,
                                    overflow: body.scrollWidth - body.clientWidth};
                        }""")
                        result['compact_shortcuts'].append(bounds)
                        assert bounds['fully_visible'] and not bounds['overflow'], bounds
                        expect(action).to_be_in_viewport(ratio=1)
                    for _ in range(len(chords) - 1 - chords.index('shift+Tab')):
                        page.keyboard.press('Shift+Tab')
                    previous = panel.locator('[data-shortcut="shift+Tab"]')
                    expect(previous).to_be_focused()
                    expect(previous).to_be_in_viewport(ratio=1)
                    assert all(x == CANCEL for x, _ in frames[start:])
                    start = len(frames)
                    page.keyboard.down('Enter')
                    try:
                        expect(panel).to_be_hidden()
                        expect(page.locator('#desktop canvas')).to_be_focused()
                        page.keyboard.down('Enter')
                    finally:
                        page.keyboard.up('Enter')
                    wait(lambda: original_tab.evaluate('!document.hidden'), 'compact shortcut switches one remote tab')
                    wait(clean, 'compact shortcut releases all keys')
                    sent(start, 'Tab', shift=True)
                    assert desk.owner()['browser_lease'] == lease and not desk.errors
                    resize_viewer(*wide)
                    shortcut('Tab')
                    wait(lambda: remote_extra.evaluate('!document.hidden'), 'return to the second remote tab')
                    record(f'all {len(chords)} shortcuts are visible on focus at 220×125 and Enter sends one Ctrl+Shift+Tab')

                    # Enter activates a button on keydown. Keep it held when focus
                    # moves to the default Cancel button, then to the remote canvas.
                    opener.focus()
                    start = len(frames)
                    page.keyboard.down('Enter')
                    try:
                        expect(panel).to_be_visible()
                        expect(panel.locator('[autofocus]')).to_be_focused()
                        page.keyboard.down('Enter')
                    finally:
                        page.keyboard.up('Enter')
                    expect(panel).to_be_visible()
                    assert all(x == CANCEL for x, _ in frames[start:])
                    panel.locator('[data-shortcut="Tab"]').focus()
                    start = len(frames)
                    page.keyboard.down('Enter')
                    try:
                        expect(panel).to_be_hidden()
                        expect(page.locator('#desktop canvas')).to_be_focused()
                        page.keyboard.down('Enter')
                    finally:
                        page.keyboard.up('Enter')
                    wait(lambda: original_tab.evaluate('!document.hidden'), 'one remote tab switch')
                    wait(clean, 'Enter on a shortcut does not leave remote keys held')
                    sent(start, 'Tab')
                    assert desk.owner()['browser_lease'] == lease and not desk.errors
                    shortcut('Tab', shift=True)
                    wait(lambda: remote_extra.evaluate('!document.hidden'), 'fresh shortcut switches back')
                    record('held Enter cannot dismiss a newly opened panel or repeat into the desktop')

                opener.click()
                start = len(frames)
                with remote_extra.expect_event('close'):
                    panel.get_by_role('button', name='Ctrl+W').click()
                wait(clean, 'remote close-tab chord releases both keys')
                sent(start, 'w')
                assert remote_context.pages == [original_tab]
                assert page.context.pages == [page] and desk.owner()['browser_lease'] == lease
                assert page.evaluate("document.activeElement.tagName === 'CANVAS'") and not desk.errors
                record('the toolbar closes only the selected remote tab and returns focus on the original lease')

                if extended:
                    with remote_context.expect_page() as restored:
                        shortcut('t', shift=True)
                    tab = restored.value
                    wait(lambda: tab.title() == 'Shortcut fixture', 'closed remote document returns')
                    shortcut('l')
                    shortcut('f')
                    with tab.expect_event('load'):
                        shortcut('r')
                    with tab.expect_event('close'):
                        shortcut('w')
                    assert remote_context.pages == [original_tab] and page.context.pages == [page]
                    record('restore, address bar, find and reload chords reach the remote browser with no held modifiers')

                assert page.locator('#resize').is_checked()
                size = lambda: tuple(control.state()['state']['outputs'][0][axis] for axis in ('width', 'height'))
                opener.click()
                result['resize_focus'] = []
                for width, height in ((1210, 920), (520, 280)):
                    start = len(frames)
                    original_size = size()
                    viewport(width, height)
                    panel.wait_for(state='hidden')
                    desk.ready()
                    wait(lambda: size() != original_size and clean(), 'real output resized with the remote seat idle')
                    assert all(x == CANCEL for x, _ in frames[start:]) and remote_context.pages == [original_tab]
                    assert desk.owner()['browser_lease'] == lease and not desk.errors
                    if direct:
                        output = measure.hd_connection(session, control, desk.owner(), lease, scale=2)
                        assert output['lease_generation'] == result['hd']['lease_generation']
                    observed = page.evaluate('document.activeElement.id || document.activeElement.tagName')
                    result['resize_focus'].append(dict(viewport=[width, height], remote_size=size(), focus=observed))
                    expect(opener).to_be_focused()
                    expect(opener).to_be_in_viewport(ratio=1)
                    drive('key', 'Return')
                    panel.wait_for(state='visible')
                record('wide and narrow output negotiation return keyboard access to the shortcut dialog without sending keys')

                start = len(frames)
                if result['keypad']:
                    panel.locator('#shortcut-keys').check()
                    pending = panel.locator('[data-modifier="super"]')
                    pending.click()
                    expect(pending).to_have_attribute('aria-pressed', 'true')
                # Direct HD immediately schedules a reconnect. Capture the lost
                # state at the real focus event, before that state can advance.
                if direct:
                    measure.close()
                    measure = ViewerMeasurement(page)
                    loss = page.evaluate_handle("""() => {
                        const observed = {};
                        document.querySelector('#reconnect').addEventListener('focus', () => {
                            observed.focus = {
                                active: document.activeElement.id, has_focus: document.hasFocus(),
                                dialog_open: Boolean(document.querySelector('dialog[open]')),
                                shortcuts_disabled: document.querySelector('#shortcut-open').disabled,
                                state: document.body.dataset.state, reason: document.body.dataset.healthReason,
                            };
                            queueMicrotask(() => { observed.next = document.body.dataset.state; });
                        }, {once: true});
                        return observed;
                    }""")
                response = page.request.post(desk.base+'/disconnect', data={'lease': lease},
                                             headers={'Origin': desk.base})
                assert response.status == 202, response.status
                if direct:
                    wait(lambda: loss.json_value().get('next'), 'HD offers reconnect after the loss')
                    result['auto_loss'] = loss.json_value()
                    loss.dispose()
                    assert result['auto_loss'] == dict(next='retrying', focus=dict(
                        active='reconnect', has_focus=True, dialog_open=False, shortcuts_disabled=True,
                        state='lost', reason='transport_closed')), result['auto_loss']
                    # Drive the Playwright event loop while awaiting the new
                    # websocket. Sleeping on the Python list holds its events.
                    desk.ready()
                    assert len(desk.leases) == 2
                    result['auto_reconnected'] = measure.hd_connection(
                        session, control, desk.owner(), desk.leases[-1], scale=2)
                    assert result['auto_reconnected']['lease_generation'] > result['hd']['lease_generation']
                    assert desk.leases[-1] != lease and remote_context.pages == [original_tab]
                    assert guest_window()['active'] and not desk.errors
                    record('direct HD closes the dialog and automatically reconnects on a new lease')
                    # A deliberate disconnect suppresses automatic recovery.
                    # Require a second, keyboard-only reconnect on this path.
                    lease = desk.leases[-1]
                    disconnect = page.locator('#disconnect')
                    disconnect.focus()
                    expect(disconnect).to_be_focused()
                    drive('key', 'Return')
                    expect(page.locator('body')).to_have_attribute('data-state', 'disconnected')
                else:
                    expect(page.locator('body')).to_have_attribute('data-state', 'lost')
                    expect(page.locator('body')).to_have_attribute('data-health-reason', 'transport_closed')
                expect(panel).to_be_hidden()
                result['loss_focus'] = page.evaluate("""() => ({
                    active: document.activeElement.id || document.activeElement.tagName,
                    has_focus: document.hasFocus(),
                    dialog_open: Boolean(document.querySelector('dialog[open]')),
                })""")
                expect(page.locator('#reconnect')).to_be_focused()
                assert opener.is_disabled()
                if direct:
                    measure.close()
                    measure = ViewerMeasurement(page)
                drive('key', 'Return')
                desk.ready()
                if direct:
                    result['reconnected'] = measure.hd_connection(
                        session, control, desk.owner(), desk.leases[-1], scale=2)
                    measure.close()
                    assert result['reconnected']['lease_generation'] > result['auto_reconnected']['lease_generation']
                assert desk.owner()['browser_lease'] != lease
                if result['keypad']:
                    expect(pending).to_have_attribute('aria-pressed', 'false')
                    paired(frames[start:])
                    assert clean()
                assert not any(symbol in (ord('t'), ord('w')) for symbol, _ in frames[start:])
                assert remote_context.pages == [original_tab] and guest_window()['active'] and not desk.errors
                record('a closed connection dismisses the dialog and keyboard reconnect keeps the original remote tab')

                if direct:
                    # Keep the physical Return check above. Playwright marks
                    # the second down without an intervening up as a repeat.
                    before = desk.owner()
                    sockets = len(desk.leases)
                    start = len(frames)
                    measure = ViewerMeasurement(page)
                    disconnect.focus()
                    expect(disconnect).to_be_focused()
                    page.evaluate('() => { window.lumaTestEnter = []; }')
                    held = result['held_disconnect'] = dict(lease_generation=before['lease_generation'])
                    body = page.locator('body')
                    page.keyboard.down('Enter')
                    try:
                        expect(body).to_have_attribute('data-state', 'disconnected')
                        expect(page.locator('#reconnect')).to_be_focused()
                        fenced = wait(lambda: owner if (owner := desk.owner())['phase'] == 'fenced' else None,
                                      'HD disconnect retires the previous lease while Enter is held')
                        assert not fenced['allows_input'] and fenced['lease_generation'] == before['lease_generation']
                        assert fenced['terminal_count'] == before['expected_terminal']
                        page.keyboard.down('Enter')
                        held['while_held'] = body.get_attribute('data-state')
                    finally:
                        page.keyboard.up('Enter')
                        held['events'] = page.evaluate('window.lumaTestEnter')
                    held['after_release'] = body.get_attribute('data-state')
                    assert held['events'] == [
                        ['keydown', 'disconnect', 'disconnect', False, True],
                        ['keydown', 'reconnect', 'reconnect', True, True],
                        ['keyup', 'reconnect', 'reconnect', False, True],
                    ], held
                    assert held['while_held'] == held['after_release'] == 'disconnected', held
                    expect(page.locator('#reconnect')).to_be_focused()
                    current = desk.owner()
                    assert current['phase'] == 'fenced' and current['lease_generation'] == before['lease_generation']
                    assert len(desk.leases) == sockets
                    page.keyboard.press('Enter')
                    held['fresh_press'] = page.evaluate("""() => {
                        const press = window.lumaTestEnter[3];
                        delete window.lumaTestEnter;
                        return press;
                    }""")
                    assert held['fresh_press'] == ['keydown', 'reconnect', 'reconnect', False, True], held
                    desk.ready()
                    owner = desk.owner()
                    result['held_reconnected'] = measure.hd_connection(session, control, owner, desk.leases[-1], scale=2)
                    measure.close()
                    assert len(desk.leases) == sockets + 1 and owner['browser_lease'] != before['browser_lease']
                    assert owner['lease_generation'] == before['lease_generation'] + 1
                    assert all(sym == CANCEL for sym, _ in frames[start:]) and clean()
                    assert remote_context.pages == [original_tab] and guest_window()['active'] and not desk.errors
                    record('HD stays disconnected through held Enter and its release, then one new press reconnects')

                    if result.get('check_focus_return'):
                        focus()
                        before = desk.owner()
                        sockets = len(desk.leases)
                        held = result['held_focus_return'] = dict(lease_generation=before['lease_generation'])
                        witness = page.evaluate_handle("""() => {
                            window.lumaTestEnter = [];
                            const canvas = document.querySelector('#desktop canvas');
                            let count = 0;
                            const observer = new MutationObserver(entries => count += entries.length);
                            observer.observe(document.body, {attributeFilter: ['data-state']});
                            return () => {
                                count += observer.takeRecords().length;
                                observer.disconnect();
                                return {same: document.activeElement === canvas && canvas.isConnected, changes: count};
                            };
                        }""")
                        start = len(frames)
                        page.keyboard.down('Enter')
                        try:
                            wait(lambda: control.request('metrics')['keyboard_pressed_count'] == 1,
                                 'desktop receives Enter before losing canvas focus')
                            opener.focus()
                            expect(opener).to_be_focused()
                            wait(clean, 'focus change clears all remote keys')
                            canvas = page.locator('#desktop canvas')
                            canvas.focus()
                            expect(canvas).to_be_focused()
                            held['cleanup'] = frames[start:]
                            start = len(frames)
                            page.keyboard.down('Enter')
                        finally:
                            page.keyboard.up('Enter')
                            held['events'] = page.evaluate('window.lumaTestEnter')
                            held['canvas'] = witness.evaluate('read => read()')
                            witness.dispose()
                        held['old_key_edges'] = [e for e in frames[start:] if e[0] != CANCEL]
                        assert held['events'] == [
                            ['keydown', 'CANVAS', 'CANVAS', False, True],
                            ['keydown', 'CANVAS', 'CANVAS', True, True],
                            ['keyup', 'CANVAS', 'CANVAS', False, True],
                        ], held
                        assert held['canvas'] == dict(same=True, changes=0), held
                        cleanup = held['cleanup']
                        assert [e for e in cleanup if e[0] != CANCEL] == [(0xff0d, True), (0xff0d, False)], held
                        i = cleanup.index((0xff0d, False))
                        assert cleanup[i-1:i+2] == [(CANCEL, True), (0xff0d, False), (CANCEL, False)], held
                        assert not held['old_key_edges'] and clean(), held
                        page.keyboard.press('Enter')
                        expect(canvas).to_be_focused()
                        held['fresh_key_edges'] = [e for e in frames[start:] if e[0] != CANCEL]
                        assert held['fresh_key_edges'] == [(0xff0d, True), (0xff0d, False)], held
                        wait(clean, 'fresh Enter releases on the same HD canvas')
                        assert len(desk.leases) == sockets and desk.owner()['browser_lease'] == before['browser_lease']
                        record('held Enter stays cancelled across blur and refocus of the same HD canvas')

                    # This time Enter starts on the desktop. Disconnect with the
                    # mouse and keep the key down through an explicit reconnect.
                    focus()
                    before = desk.owner()
                    sockets = len(desk.leases)
                    held = result['held_canvas'] = dict(lease_generation=before['lease_generation'])
                    retry = page.locator('#reconnect')
                    measure = ViewerMeasurement(page)
                    page.evaluate('() => { window.lumaTestEnter = []; }')
                    page.keyboard.down('Enter')
                    try:
                        wait(lambda: control.request('metrics')['keyboard_pressed_count'] == 1,
                             'the first desktop actually received Enter')
                        disconnect.click()
                        expect(body).to_have_attribute('data-state', 'disconnected')
                        expect(retry).to_be_focused()
                        fenced = wait(lambda: owner if (owner := desk.owner())['phase'] == 'fenced' else None,
                                      'HD retires the desktop while Enter is still held')
                        assert not fenced['allows_input'] and fenced['lease_generation'] == before['lease_generation']
                        assert fenced['terminal_count'] == before['expected_terminal'] and clean()
                        page.keyboard.down('Enter')
                        held['while_held'] = body.get_attribute('data-state')
                        assert held['while_held'] == 'disconnected' and len(desk.leases) == sockets
                        retry.click()
                        desk.ready()
                        expect(page.locator('#desktop canvas')).to_be_focused()
                        owner = desk.owner()
                        held['reconnected'] = measure.hd_connection(session, control, owner, desk.leases[-1], scale=2)
                        assert len(desk.leases) == sockets + 1 and owner['browser_lease'] != before['browser_lease']
                        assert owner['lease_generation'] == before['lease_generation'] + 1
                        start = len(frames)
                        page.keyboard.down('Enter')
                    finally:
                        page.keyboard.up('Enter')
                        held['events'] = page.evaluate('window.lumaTestEnter')
                        measure.close()
                    assert held['events'] == [
                        ['keydown', 'CANVAS', 'CANVAS', False, True],
                        ['keydown', 'reconnect', 'reconnect', True, True],
                        ['keydown', 'CANVAS', 'CANVAS', True, True],
                        ['keyup', 'CANVAS', 'CANVAS', False, True],
                    ], held
                    held['old_key_edges'] = [e for e in frames[start:] if e[0] != CANCEL]
                    assert not held['old_key_edges'] and clean(), held
                    page.keyboard.press('Enter')
                    expect(page.locator('#desktop canvas')).to_be_focused()
                    held['fresh_key_edges'] = [e for e in frames[start:] if e[0] != CANCEL]
                    assert held['fresh_key_edges'] == [(0xff0d, True), (0xff0d, False)], held
                    wait(clean, 'only a fresh Enter is delivered to the replacement desktop')
                    assert remote_context.pages == [original_tab] and guest_window()['active'] and not desk.errors
                    record('held desktop Enter cannot reconnect or type on a replacement HD canvas')

                    if result.get('check_held_body'):
                        before = desk.owner()
                        sockets = len(desk.leases)
                        disconnect.click()
                        expect(body).to_have_attribute('data-state', 'disconnected')
                        wait(lambda: desk.owner()['phase'] == 'fenced', 'desktop stays fenced for local navigation')
                        page.locator('#status').click()
                        assert page.evaluate("""document.activeElement === document.body && document.hasFocus()
                            && document.querySelector('#desktop').inert""")
                        walk = result['held_body'] = dict(tab_order=[])
                        page.evaluate('() => { window.lumaTestEnter = []; }')
                        page.keyboard.down('Enter')
                        try:
                            # Hold Tab across local controls, starting on the body.
                            # No focus() call can mask a broken navigation step.
                            try:
                                for _ in range(page.locator('header :is(input, button, select)').count()):
                                    page.keyboard.down('Tab')
                                    target = page.evaluate('document.activeElement.id')
                                    assert target and target not in walk['tab_order'], walk
                                    walk['tab_order'].append(target)
                                    if target == 'reconnect':
                                        break
                                else:
                                    raise AssertionError(walk)
                            finally:
                                page.keyboard.up('Tab')
                            assert len(walk['tab_order']) >= 2, walk
                            page.keyboard.down('Enter')
                            walk['while_held'] = body.get_attribute('data-state')
                        finally:
                            page.keyboard.up('Enter')
                            walk['events'] = page.evaluate('window.lumaTestEnter')
                        assert walk['events'] == [
                            ['keydown', 'BODY', 'BODY', False, True],
                            ['keydown', 'reconnect', 'reconnect', True, True],
                            ['keyup', 'reconnect', 'reconnect', False, True],
                        ], walk
                        assert walk['while_held'] == body.get_attribute('data-state') == 'disconnected', walk
                        assert desk.owner()['phase'] == 'fenced' and len(desk.leases) == sockets
                        page.keyboard.press('Enter')
                        desk.ready()
                        assert len(desk.leases) == sockets + 1 and desk.owner()['browser_lease'] != before['browser_lease']
                        assert desk.owner()['lease_generation'] == before['lease_generation'] + 1 and clean()
                        assert remote_context.pages == [original_tab] and guest_window()['active'] and not desk.errors
                        record('Tab navigates from the page while held Enter cannot activate the reconnect button')
            finally:
                viewer.close()
                remote.close()
    finally:
        if guest.poll() is None:
            os.killpg(guest.pid, signal.SIGTERM)
            try:
                guest.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(guest.pid, signal.SIGKILL)
                guest.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--direct-desktop', action='store_true', help='exercise the 2x Headless HD link')
    parser.add_argument('--held-body', action='store_true',
                        help='check local Tab navigation while Enter is held on the disconnected page')
    parser.add_argument('--held-focus-return', action='store_true',
                        help='check a cancelled desktop key after returning to the same HD canvas')
    args = parser.parse_args()
    if args.held_body and not args.direct_desktop:
        parser.error('--held-body requires --direct-desktop')
    if args.held_focus_return and not args.direct_desktop:
        parser.error('--held-focus-return requires --direct-desktop')
    if not __debug__:
        parser.error('Assertions required')
    base = Path(tempfile.mkdtemp(prefix='browser-shortcut-send-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    files = ('remote/index.html', 'remote/style.css', 'remote/viewer.js', 'remote/text-input.js')
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    original = tuple(map(path_identity, reference))
    result = dict(passed=False, remote_input=True, direct_desktop=args.direct_desktop, checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  fixture_sha256=hashlib.sha256((ROOT/'scripts/browser_fixture.py').read_bytes()).hexdigest())
    target = DesktopTarget(SESSION, args.installed_bundle)
    if args.held_body:
        result['check_held_body'] = True
    if args.held_focus_return:
        result['check_focus_return'] = True
    product = target.root
    # Exercise longer English labels in the compact HD dialog. Older bundles
    # only provide the Chinese viewer.
    localized = not args.installed_bundle or (product/'remote/i18n.js').is_file()
    if localized:
        files += ('remote/i18n.js',)
    result['viewer_language'] = 'en' if args.direct_desktop and localized else 'zh-CN'
    result['keypad'] = not args.installed_bundle or (product/'remote/shortcuts.js').is_file()
    if result['keypad']:
        files += ('remote/shortcuts.js',)

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        result['viewer_sha256'] = target.sources([ROOT/file for file in files])
        extra = ['--profile', 'release']
        if args.direct_desktop:
            extra.append('--direct-desktop')
        with target.launch(run, home, None, remote=not args.direct_desktop, extra_args=extra) as (process, session):
            if args.direct_desktop:
                result['capture'] = check_capture(session, 'headless', product, target.manifest)
            result['compositor_sha256'] = session['compositor_build']['sha256']
            html = (product/'remote/index.html').read_text()
            result['dock_shortcut'] = not args.installed_bundle or 'data-shortcut="super+alt+d"' in html
            exercise(base, session, run, home, result, record, 'shift+Tab' in html,
                     not args.installed_bundle or 'shortcut-hint' in html)
        assert process.returncode == 0 and tuple(map(path_identity, reference)) == original
        record('both isolated browsers and the session stop with the reference display intact')
        assert not (run/'remote-url').exists()
        result['passed'] = True
    finally:
        try:
            target.check_seal(result)
            if target.manifest:
                result['bundle']['profile'] = target.manifest['profile']
            assert result['verifier_sha256'] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            assert result['fixture_sha256'] == hashlib.sha256((ROOT/'scripts/browser_fixture.py').read_bytes()).hexdigest()
            assert result['viewer_sha256'] == target.sources([ROOT/file for file in files])
        except BaseException:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
