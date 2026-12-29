#!/usr/bin/env python3
"""Cancel a pending browser connection without changing the running desktop."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from network_fault import FaultProxy
from validation import path_identity, wait
from validation_dock import activate_window_menu, open_window_menu
from validation_ime import editor_state
from validation_launch import build_fixture
from validation_shell_supervision import replace_shell

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
APP = 'org.luma.Probe'


def browser_dock_key(page, *args):
    if args == ('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L'):
        page.keyboard.press('Meta+F6')
        return
    action, key = args
    assert action == 'key', args
    page.keyboard.press({'Down': 'ArrowDown', 'Right': 'ArrowRight', 'Return': 'Enter'}[key])


def paused_retirement(desk, lease):
    # A view-only exporter cannot delay the compositor's input fence. A
    # legacy exporter owns input until it sends its terminal after resuming.
    control = lease['delivery'] == 'control'
    phase = 'fenced' if control else 'draining'
    retired = wait(lambda: value if (value := desk.owner())['phase'] == phase else None,
                   f'input reaches {phase} while capture remains stopped', 2)
    assert not retired['allows_input'] and retired['lease_generation'] == lease['lease_generation']
    assert retired['terminal_count'] == lease['expected_terminal' if control else 'previous_terminal']
    return retired


def exercise(desk, browser, proxy, link, result, *, paused_exporter=False):
    page = desk.page
    body = page.locator('body')
    cancel, reconnect = page.locator('#disconnect'), page.locator('#reconnect')

    def report(name, **details):
        result['checks'].append(dict(case=name, **details))

    def cancel_with_keyboard(stage):
        result['stage'] = stage
        result['before_cancel'] = dict(state=body.get_attribute('data-state'), enabled=cancel.is_enabled())
        assert cancel.is_enabled(), result['before_cancel']
        assert cancel.inner_text() == '取消连接'
        for _ in range(14):
            if cancel.evaluate('element => element === document.activeElement'):
                break
            page.keyboard.press('Tab')
        expect(cancel).to_be_focused()
        page.keyboard.press('Enter')
        expect(body).to_have_attribute('data-state', 'disconnected')
        expect(reconnect).to_be_focused()
        assert cancel.is_disabled() and page.locator('#desktop').evaluate('element => element.inert')

    # Delay the browser's handling after the actual server response has set
    # the cookie. This delivers a successful result even after cancellation.
    page.add_init_script("""(() => {
        const request = window.fetch.bind(window);
        window.fetch = async (path, options) => {
            const response = await request(path, options);
            if (path === '/session' && options?.method === 'POST' && !window.heldValidation) {
                window.heldValidation = response.status;
                await new Promise(resolve => { window.releaseValidation = resolve; });
            }
            return response;
        };
    })();""")
    page.goto(link, wait_until='commit')
    browser.focus()
    page.wait_for_function('() => window.heldValidation === 200 && window.releaseValidation')
    cancel_with_keyboard('link_validation')
    page.evaluate('window.releaseValidation()')
    page.wait_for_timeout(350)
    assert not desk.leases and body.get_attribute('data-state') == 'disconnected'
    report('cancel_link_validation_discards_late_success', status=200, leases=len(desk.leases))

    page.keyboard.press('Enter')
    desk.ready()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before')
    note = desk.run/'input.txt'
    wait(lambda: note.exists() and note.read_text() == 'before', 'first input in the original Notes')
    exporter = desk.session['remote_exporter']['pid']
    previous = desk.owner()
    control = previous['delivery'] == 'control'
    try:
        os.kill(exporter, signal.SIGSTOP)
        reconnect.click()
        if control:
            expect(body).to_have_attribute('data-state', 'connecting')
            current = wait(lambda: value if (value := desk.owner())['phase'] == 'active'
                           and value['lease_generation'] > previous['lease_generation'] else None,
                           'input is retired independently of paused capture')
            assert current['previous_terminal'] == previous['expected_terminal']
            assert current['browser_lease'] != previous['browser_lease']
            assert page.locator('#desktop').evaluate('element => element.inert')
            cancel_with_keyboard('reconnecting_with_paused_capture')
            paused_retirement(desk, current)
        else:
            current = previous
            expect(body).to_have_attribute('data-state', 'draining')
            paused_retirement(desk, current)
            cancel_with_keyboard('old_connection_draining')
    finally:
        os.kill(exporter, signal.SIGCONT)
    fenced = wait(lambda: value if (value := desk.owner())['phase'] == 'fenced' else None,
                  'the cancelled connection is fenced after capture resumes')
    assert fenced['terminal_count'] == current['expected_terminal']
    page.wait_for_timeout(350)
    assert body.get_attribute('data-state') == 'disconnected' and desk.leases[-1] == current['browser_lease']
    report('cancel_reconnect_fences_input_before_capture_resumes' if control else
           'cancel_drain_stops_polling_and_never_claims_a_new_lease')

    observed = len(proxy.connections)
    if paused_exporter:
        os.kill(exporter, signal.SIGSTOP)
    try:
        proxy.delay = 1.2
        page.keyboard.press('Enter')
        pending = wait(lambda: next((item for item in proxy.connections[observed:] if item['websocket']), None),
                       'a real new WebSocket handshake reaches the relay')
        pending['downstream_limit'] = 0
        proxy.delay = 0
        assert pending['sent_down'] == 0
        owner = wait(lambda: status if (status := desk.owner())['phase'] == 'active' else None,
                     'the gateway owns the pending handshake lease')
        expect(body).to_have_attribute('data-state', 'connecting')
        cancel_with_keyboard('pending_websocket_handshake')
        if paused_exporter:
            paused_retirement(desk, owner)
            # Exceed the previous exporter's first-byte timeout before resuming it.
            page.wait_for_timeout(3800)
            current = paused_retirement(desk, owner)
            assert body.get_attribute('data-state') == 'disconnected'
            result['cancelled_while_paused'] = {key:current[key] for key in
                ('phase', 'allows_input', 'terminal_count', 'expected_terminal', 'lease_generation')}
    finally:
        if paused_exporter:
            os.kill(exporter, signal.SIGCONT)
    fenced = wait(lambda: status if (status := desk.owner())['phase'] == 'fenced' else None,
                  'the exporter terminal fences the cancelled handshake lease')
    assert fenced['lease_generation'] == owner['lease_generation']
    assert fenced['terminal_count'] == owner['expected_terminal']
    assert pending['sent_down'] == 0
    pending['downstream_limit'] = None
    wait(lambda: pending['closed'], 'the relay closes the cancelled browser socket')
    page.wait_for_timeout(350)
    assert body.get_attribute('data-state') == 'disconnected'
    report('cancel_pending_handshake_retires_its_real_lease', lease_generation=owner['lease_generation'],
           terminal_count=fenced['terminal_count'])

    page.keyboard.press('Enter')
    desk.ready()
    current = desk.window(APP)
    assert (current['id'], current['pid']) == (original['id'], original['pid'])
    assert note.read_text() == 'before'
    desk.click_window(APP, 100, 180)
    page.keyboard.press('End')
    page.keyboard.type(' after')
    wait(lambda: note.read_text() == 'before after', 'keyboard retry resumes editing the original Notes')
    assert desk.owner()['lease_generation'] > owner['lease_generation'] and not desk.errors, desk.errors
    report('keyboard_retry_resumes_the_original_window_with_a_new_lease')

    if paused_exporter:
        result['stage'] = 'automatic_timeout'
        cancel.click()
        wait(lambda: desk.owner()['phase'] == 'fenced', 'the working lease is retired before the timeout case')
        try:
            os.kill(exporter, signal.SIGSTOP)
            page.keyboard.press('Enter')
            active = wait(lambda: value if (value := desk.owner())['phase'] == 'active' else None,
                          'the browser waits for the paused exporter')
            expect(body).to_have_attribute('data-state', 'lost', timeout=12000)
            assert body.get_attribute('data-health-reason') == 'connect_timeout'
            paused_retirement(desk, active)
        finally:
            os.kill(exporter, signal.SIGCONT)
        fenced = wait(lambda: value if (value := desk.owner())['phase'] == 'fenced' else None,
                      'the exporter completes the timed-out attempt after resuming')
        assert fenced['terminal_count'] == active['expected_terminal']
        expect(reconnect).to_be_focused()
        page.keyboard.press('Enter')
        desk.ready()
        current = desk.window(APP)
        assert (current['id'], current['pid']) == (original['id'], original['pid'])
        desk.click_window(APP, 100, 180)
        page.keyboard.press('End')
        page.keyboard.type(' again')
        wait(lambda: note.read_text() == 'before after again', 'original Notes accepts input after browser timeout')
        assert not desk.errors, desk.errors
        report('browser_timeout_retires_input_and_reconnect_recovers_after_exporter_resume',
               lease_generation=active['lease_generation'], terminal_count=fenced['terminal_count'])


def crash_during_handshake(desk, browser, playwright, proxy, link, result):
    page = desk.page
    page.goto(link)
    desk.ready()
    browser.focus()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before browser crash')
    note = desk.run/'input.txt'
    wait(lambda: note.exists() and note.read_text() == 'before browser crash', 'the original Notes receives input')
    page.locator('#disconnect').click()
    wait(lambda: desk.owner()['phase'] == 'fenced', 'the working lease is retired')

    exporter = desk.session['remote_exporter']['pid']
    observed = len(proxy.connections)
    result['stage'] = 'browser_crash_before_exporter_banner'
    try:
        os.kill(exporter, signal.SIGSTOP)
        wait(lambda: Path(f'/proc/{exporter}/stat').read_text().rsplit(') ', 1)[1].startswith('T'),
             'the owned exporter is stopped')
        page.keyboard.press('Enter')
        pending = wait(lambda: next((item for item in proxy.connections[observed:] if item['websocket']), None),
                       'the new browser socket reaches the proxy')
        lease = wait(lambda: state if (state := desk.owner())['phase'] == 'active' else None,
                     'the Core acknowledges the handshake lease')
        expect(page.locator('body')).to_have_attribute('data-state', 'connecting')
        browser_process = browser.children[-1]
        command = Path(f'/proc/{browser_process.pid}/cmdline').read_bytes()
        assert b'--remote-debugging-port=0' in command and b'--no-sandbox' not in command
        control_calls = sum(item['channel'] == '/disconnect' for item in proxy.connections)
        browser_process.kill()
        browser_process.wait(timeout=5)
        assert browser_process.returncode == -signal.SIGKILL
        wait(lambda: pending['closed'], 'the relay observes the real browser TCP close')
        try:
            paused_retirement(desk, lease)
        finally:
            latest = desk.owner()
            result['after_socket_close'] = {key:latest[key] for key in
                ('phase', 'allows_input', 'terminal_count', 'expected_terminal', 'lease_generation')}
        assert sum(item['channel'] == '/disconnect' for item in proxy.connections) == control_calls
        result['checks'].append(dict(case='browser_crash_quarantines_pending_input_without_http_disconnect'))
    finally:
        os.kill(exporter, signal.SIGCONT)

    fenced = wait(lambda: state if (state := desk.owner())['phase'] == 'fenced' else None,
                  'the resumed exporter publishes the same lease terminal')
    assert fenced['lease_generation'] == lease['lease_generation']
    assert fenced['terminal_count'] == lease['expected_terminal']
    def current_transport():
        path = desk.run/'remote-transport.json'
        if path.exists():
            state = json.loads(path.read_text())
            if state['input']['remote_input']['lease_generation'] == lease['lease_generation']:
                return state

    transport = wait(current_transport, 'the transport report is written for the cancelled handshake')
    assert transport['reason'] == 'peer_closed' and transport['retire_acknowledged']
    result['transport_reason'] = transport['reason']
    result['checks'].append(dict(case='crashed_browser_lease_stays_fenced_after_capture_resumes', terminal=fenced['terminal_count']))

    fresh = desk.run/'reconnect-browser'
    fresh.mkdir(mode=0o700)
    new_browser = BrowserFixture(fresh, playwright, size=(520, 520))
    try:
        viewer = CLIPBOARD['Viewer'](new_browser.page, desk.run, desk.session, desk.control)
        viewer.page.goto(link)
        viewer.ready()
        new_browser.focus()
        current = viewer.window(APP)
        assert (current['id'], current['pid']) == (original['id'], original['pid'])
        viewer.click_window(APP, 100, 180)
        viewer.page.keyboard.press('End')
        viewer.page.keyboard.type(' and after')
        wait(lambda: note.read_text() == 'before browser crash and after', 'the new browser edits the original Notes')
        assert viewer.owner()['lease_generation'] > lease['lease_generation'] and not viewer.errors
    finally:
        new_browser.close()
    result['checks'].append(dict(case='new_browser_reconnects_to_the_original_notes_after_the_crash'))


def lose_active_connection(desk, browser, proxy, link, result):
    page = desk.page
    page.goto(link)
    desk.ready()
    browser.focus()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    note = desk.run/'input.txt'
    page.keyboard.type('before')
    wait(lambda: note.exists() and note.read_text() == 'before', 'the original editor receives input')

    def seat():
        metrics = desk.control.request('metrics')
        state = dict(modifiers=metrics['keyboard_modifiers'], keys=metrics['keyboard_pressed_count'],
                     buttons=metrics['pointer_buttons_pressed'], grab=metrics['pointer_grabbed'])
        result['last_seat'] = state
        return state

    def neutral():
        observed = seat()
        modifiers = observed['modifiers']
        return observed if (not any(observed[k] for k in ('keys', 'buttons', 'grab'))
                            and not any(modifiers[k] for k in ('caps_lock', 'num_lock', 'ctrl', 'alt', 'shift', 'logo'))
                            and not any(modifiers['serialized'].values())) else None

    page.keyboard.press('CapsLock')
    wait(lambda: seat()['modifiers']['caps_lock'], 'Caps Lock is active on the remote seat')
    page.keyboard.down('Control')
    page.mouse.down()
    held = wait(lambda: current if (current := seat())['keys'] == 1 and current['buttons'] == 1
                and current['modifiers']['ctrl'] and current['modifiers']['caps_lock'] else None,
                'the remote seat holds Control and the left button while Caps Lock is active')
    result['held_seat'] = held
    active = desk.owner()
    relay = proxy.latest()
    relay['blocked'] = {'up', 'down'}
    try:
        expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=10000)
        fenced = wait(lambda: current if (current := desk.owner())['phase'] == 'fenced' else None,
                      'the interrupted connection reaches its terminal')
        assert fenced['terminal_count'] == active['expected_terminal']
        cleaned = wait(neutral, 'the retired seat has no held input or lock state')
        assert note.read_text() == 'before'
        result['checks'].append(dict(case='transport_loss_clears_held_input_and_caps_lock',
                                     terminal_count=fenced['terminal_count'], seat=cleaned))
    finally:
        relay['blocked'] = set()

    page.keyboard.up('Control')
    page.mouse.up()
    expect(page.locator('#reconnect')).to_be_focused()
    page.keyboard.press('Enter')
    desk.ready()
    assert desk.owner()['lease_generation'] > active['lease_generation']
    restored = wait(lambda: window if (window := desk.window(APP))['active'] else None,
                    'the new lease restores the original window before clicking')
    assert (restored['id'], restored['pid']) == (original['id'], original['pid'])
    page.keyboard.press('Control+End')
    page.keyboard.type(' fresh')
    wait(lambda: note.read_text() == 'before fresh', 'the new lease types lowercase into the original editor')
    wait(neutral, 'the new lease releases its input normally')
    result['checks'].append(dict(case='keyboard_reconnect_restores_the_original_editor_with_lowercase_input'))


def lose_preedit(desk, browser, proxy, link, result):
    page, run, session, control = desk.page, desk.run, desk.session, desk.control
    page.goto(link)
    desk.ready()
    browser.focus()
    page.locator('#resize').check()

    def fractional_output():
        state = control.state()['state']
        output = state['output_canvas'] or state['outputs'][0]
        pixels = page.locator('canvas').evaluate('c => [c.width, c.height]')
        result['output'] = dict(scale=output['scale'], pixels=pixels, configuration=output['configuration_id'])
        return (output['scale'] == 1.5 and pixels == [output['physical_width'], output['physical_height']]
                and output['configuration_id'] == output['presented_configuration_id'])

    wait(fractional_output, 'the browser presents the fractional scale', 15)
    assert page.evaluate('devicePixelRatio') == result['output']['scale']

    ime_env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                   XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'])

    def mode():
        return subprocess.check_output(['/usr/bin/fcitx5-remote'], env=ime_env, timeout=3, text=True).strip()

    def select_mode(wanted):
        previous = wait(lambda: value if (value := mode()) in ('1', '2') else None, 'Fcitx reports an input mode')
        if previous != wanted:
            page.locator('#ime').click()
            wait(lambda: mode() == wanted, 'the browser IME control selects the requested mode')

    def identity(window):
        return (window['id'], window['pid'], window['window_generation'])

    def keyboard_released():
        metrics = control.request('metrics')
        gate = metrics['ime_gate']
        return (not metrics['keyboard_pressed_count'] and not metrics['keyboard_ctrl']
                and not gate['pending_keys'] and not gate['suppressed_keys'])

    for toolkit, key, point in (('qt', 'demo_pid', (100, 180)), ('gtk', 'gtk_pid', None),
                                ('chromium', 'chromium_pid', (120, 150))):
        result['toolkit_in_progress'] = toolkit
        pid = session[key]

        def window():
            return next((row for row in control.state()['state']['windows']
                         if row['pid'] == pid and row['mapped'] and row['buffer']), None)

        def editor():
            return editor_state(run, toolkit, window())

        def snapshot():
            target = window()
            observed = {'editor': editor(), 'active': target['active'], 'popups': target['input_popups']}
            result['last_editor'] = observed
            return observed

        def clean(text):
            observed = snapshot()
            return (observed['editor'].get('text') == text and not observed['editor'].get('preedit')
                    and not observed['popups'])

        original = wait(window, f'the original {toolkit} window maps')
        assert original['backend'] == 'wayland'
        name = original['app_id'] or original['title']
        desk.focus_window(name)
        if toolkit == 'gtk':
            x, y, width, height = wait(lambda: CLIPBOARD['READ'](run/'gtk-geometry.json').get('entry'),
                                       'the main GTK editor publishes its geometry')
            point = (x + width / 2, y + height / 2)
        desk.click_window(name, *point)
        wait(lambda: window()['active'] and control.state()['state']['input_method_keyboard_grabbed'],
             f'{toolkit} focuses the editor and Fcitx grabs the keyboard')
        select_mode('1')
        page.keyboard.press('Control+a')
        page.keyboard.type('before')
        wait(lambda: clean('before'), f'{toolkit} receives the initial committed text')
        select_mode('2')
        page.keyboard.type('ceshi', delay=40)
        candidate = wait(lambda: observed if (observed := snapshot())['editor'].get('preedit', '').replace(' ', '')
                         == 'ceshi' and observed['popups'] else None, f'{toolkit} displays real Chinese candidates')
        wait(keyboard_released, 'the old connection has delivered the composition key releases')

        active = desk.owner()
        relay = proxy.latest()
        relay['blocked'] = {'up', 'down'}
        try:
            expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=12000)
            fenced = wait(lambda: state if (state := desk.owner())['phase'] == 'fenced' else None,
                          'transport loss retires the old browser lease')
            assert fenced['terminal_count'] == active['expected_terminal']
            wait(lambda: clean('before') and keyboard_released(),
                 f'{toolkit} drops the abandoned composition while still disconnected')
            assert identity(window()) == identity(original)
        finally:
            relay['blocked'] = set()

        expect(page.locator('#reconnect')).to_be_focused()
        page.keyboard.press('Enter')
        desk.ready()
        owner = desk.owner()
        assert owner['lease_generation'] > active['lease_generation'] and owner['terminal_count'] == fenced['terminal_count']
        wait(lambda: window()['active'] and clean('before'), f'{toolkit} restores clean focus to the original editor')
        expect(page.locator('canvas')).to_be_focused()
        page.keyboard.press('Space')
        wait(lambda: clean('before '), f'{toolkit} inserts one space without accepting the abandoned candidate')
        select_mode('2')
        page.keyboard.type('nihao', delay=40)
        wait(lambda: editor().get('preedit', '').replace(' ', '') == 'nihao' and window()['input_popups'],
             f'{toolkit} produces a new composition in the original editor')
        page.keyboard.press('Space')
        wait(lambda: clean('before 你好') and keyboard_released(), f'{toolkit} commits the new candidate exactly once')
        assert identity(window()) == identity(original)
        assert CLIPBOARD['READ'](run/'session.json')['ime_pid'] == session['ime_pid']
        result['checks'].append(dict(case='transport_loss_discards_preedit_in_the_original_editor', toolkit=toolkit,
                                     original=identity(original), abandoned=candidate['editor']['preedit'],
                                     old_lease=active['lease_generation'], new_lease=owner['lease_generation'],
                                     terminal_count=fenced['terminal_count'], text=editor()['text']))
    result.pop('toolkit_in_progress')
    assert not desk.errors


def lose_window_menu(desk, browser, proxy, link, result):
    page = desk.page
    read = CLIPBOARD['READ']
    notes = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
    create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']

    class Desktop(CLIPBOARD['LOCK']['HELPERS']['Desktop']):
        def viewer_point(self, x, y):
            # Desktop.hit_point already includes output and presentation scale.
            image = canvas.bounding_box()
            width, height = canvas.evaluate('c => [c.width, c.height]')
            return image['x'] + x*image['width']/width, image['y'] + y*image['height']/height

        def click(self, window, box, *, button="left"):
            page.mouse.click(*self.viewer_point(*self.hit_point(window, box)), button=button)

        def send(self, *args):
            if args[0] == 'type':
                page.keyboard.type(args[-1])
            elif args == ('key', 'ctrl+a'):
                page.keyboard.press('Control+A')
            elif args[0] == 'mousemove':
                page.mouse.move(*self.viewer_point(*args[1:]))
            elif args == ('click', 1):
                page.mouse.down()
                page.mouse.up()
            else:
                dock_keys(*args)

    desktop = Desktop(desk.run, desk.session, desk.control, remote=True)
    canvas = page.locator('canvas')

    def shell():
        return read(desk.run/'shell-state.json')

    def assert_drafts(second_text='second draft'):
        notes['note_state'](desk.run, first, 'first draft', dirty=True)
        notes['note_state'](desk.run, second, second_text, dirty=True, slot=2)

    def window(identity):
        return next(w for w in desktop.state()['windows'] if w['id'] == identity)

    def dock_keys(*args):
        browser_dock_key(page, *args)

    page.goto(link)
    desk.ready()
    browser.focus()
    first = desktop.open_app('Notes', notes['APP'], desktop_id=notes['DESKTOP'])
    notes['click_button'](desktop, first, 'noteEditor')
    page.keyboard.type('first draft')
    notes['note_state'](desk.run, first, 'first draft', dirty=True)
    notes['click_button'](desktop, first, 'newNoteWindow')
    second = wait(lambda: next((w for w in desktop.state()['windows']
                                if w['id'] != first['id'] and w['pid'] == first['pid']
                                and w['role'] == 'application' and w['visible'] and w['buffer']), None),
                  'the same Notes process presents a second window')
    assert first['title'] == second['title']
    notes['click_button'](desktop, second, 'noteEditor', slot=2)
    page.keyboard.type('second draft')
    assert_drafts()
    create_workspace(desktop, after_activation=second['id'])
    page.keyboard.press('Meta+ArrowLeft')
    wait(lambda: desktop.state()['workspaces']['active'] == '1', 'return to the first desktop')
    if not window(second['id'])['active']:
        activate_window_menu(desk.control, desk.run, second['id'], dock_keys)
    page.keyboard.press('Meta+Shift+ArrowRight')
    wait(lambda: window(second['id'])['workspace'] == '2', 'only the second Notes moves to Desktop 2')
    page.keyboard.press('Meta+ArrowRight')
    wait(lambda: desktop.state()['workspaces']['active'] == '2' and window(second['id'])['active'],
         'the original editor on Desktop 2 has keyboard focus')
    assert not window(first['id'])['visible']

    def interrupt(menu, opening, entry, prior_text):
        for _ in opening['items']:
            row = wait(lambda: next((r for r in menu()['items'] if r['focused']), None), 'a window row is focused')
            if row['window'] == str(first['id']):
                break
            dock_keys('key', 'Down')
            wait(lambda: any(r['focused'] and r['window'] != row['window'] for r in menu()['items']),
                 'the real keyboard focuses a different row')
        else:
            raise AssertionError('the Dock cannot reach the original first window')
        dock_keys('key', 'Right')
        for _ in opening['state_controls']:
            selected = wait(lambda: next((r for r in menu()['state_controls'] if r['focused']), None),
                            'the selected window has an actionable control')
            assert selected['window'] == str(first['id'])
            if selected['operation'] == 'close':
                break
            dock_keys('key', 'Right')
            wait(lambda: any(r['focused'] and r['operation'] != selected['operation']
                             for r in menu()['state_controls']), 'the real keyboard focuses the next action')
        else:
            raise AssertionError('the Dock cannot reach Close Window')
        page.keyboard.down('Enter')
        wait(lambda: shell()['window_actions']['pending'] == 1, 'Close Window is armed for the other draft')
        assert desk.control.request('metrics')['keyboard_pressed_count'] == 1
        lease = desk.owner()
        relay = proxy.latest()
        relay['blocked'] = {'up', 'down'}
        try:
            expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=12000)
            fenced = wait(lambda: status if (status := desk.owner())['phase'] == 'fenced' else None,
                          'the input lease becomes neutral after the network interruption')
            assert fenced['terminal_count'] == lease['expected_terminal']
            wait(lambda: shell()['window_actions']['pending'] == 0 and not menu(),
                 'the old menu and confirmation are retired')
            assert desk.control.request('metrics')['keyboard_pressed_count'] == 0
            assert_drafts(prior_text)
            result['checks'].append(dict(case='network_loss_withdraws_a_held_close_for_another_workspace',
                                         entry=entry, terminal_count=fenced['terminal_count'], target=first['id'], return_window=second['id']))
        finally:
            relay['blocked'] = set()

        page.keyboard.up('Enter')
        expect(page.locator('#reconnect')).to_be_focused()
        page.keyboard.press('Enter')
        desk.ready()
        assert desk.owner()['lease_generation'] > lease['lease_generation']
        wait(lambda: window(second['id'])['active'] and notes['diagnostic'](desk.run, second, 2)[1].get('focused'),
             'the new lease restores the exact editor without any click')
        assert desktop.state()['workspaces']['active'] == '2' and not window(first['id'])['visible']
        assert all(window(w['id'])['window_generation'] == w['window_generation']
                   and window(w['id'])['pid'] == w['pid'] for w in (first, second))
        expect(canvas).to_be_focused()
        page.keyboard.press('Control+End')
        new_text = prior_text + ' ' + entry
        page.keyboard.type(' ' + entry)
        assert_drafts(new_text)
        result['checks'].append(dict(case='keyboard_reconnect_restores_only_the_original_editor_on_desktop_2',
                                     entry=entry, previous_generation=lease['lease_generation'],
                                     new_generation=desk.owner()['lease_generation'], window=second['id']))
        return new_text

    def pointer_menu():
        app = window(first['id'])['application']

        def dock_button():
            diagnostic = shell()
            panel = next((w for w in desktop.state()['windows'] if w['shell_panel'] == 'dock'
                          and w['visible'] and w['buffer']), None)
            button = next((r['geometry'] for r in diagnostic['switcher_ui']['dock_buttons']
                           if r['application'] == app and r['geometry']['visible']), None)
            return (panel, button) if panel and button else None

        panel, button = wait(dock_button, 'the original application button is visible')
        desktop.click(panel, button, button='right')

        def current():
            return next((row for row in shell()['switcher_ui']['window_menus']
                         if row['visible'] and row['opening'] and row['application'] == app), None)

        opened = wait(lambda: (view if (view := current()) and view['native_focused'] else None),
                      'the right-click window menu receives native keyboard focus')
        return current, opened

    menu, opened, _ = open_window_menu(desk.control, desk.run, first['id'], dock_keys)
    assert desktop.state()['dock_keyboard']['return_window'] == second['id']
    text = interrupt(menu, opened, 'keyboard', 'second draft')
    menu, opened = pointer_menu()
    assert not desktop.state()['dock_keyboard']['active']
    interrupt(menu, opened, 'pointer', text)


def prepare_offline_locker(base, resources):
    logind = runpy.run_path(str(ROOT/'scripts/verify-logind-lock.py'))
    short = resources.enter_context(tempfile.TemporaryDirectory(prefix='luma-logind-'))
    bus = logind['FixtureBus'](Path(short))
    resources.callback(bus.close)
    bus.start_daemon()
    bus.thread.start()
    owner = bus.add(owner=True)
    path = logind['FIRST']
    commands = base/'locker-commands'
    commands.mkdir(mode=0o700)
    fixture, _ = logind['LOCK']['build_fixture'](base)
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(fixture), str(commands)])+'\n')
    locker.chmod(0o700)

    def seal(desk):
        bus.bindings[(owner.unique_name, desk.session['compositor_pid'])] = path
        wait(lambda: CLIPBOARD['READ'](desk.run/'logind-lock.json').get('session_path') == path,
             'the private login manager resolves the actual compositor session')
        for marker in commands.iterdir():
            marker.unlink()
        assert desk.owner()['phase'] == 'fenced'
        bus.signal(owner, path)
        wait(lambda: (commands/'locked').is_file()
             and desk.control.request('metrics')['session_lock'] == 'locked',
             'the matched login manager locks the disconnected session')
        assert desk.control.request('metrics')['presented_windows'] == []

    def authenticate(desk):
        assert desk.owner()['phase'] == 'active'
        assert desk.control.request('metrics')['session_lock'] == 'locked'
        assert desk.control.request('metrics')['presented_windows'] == []
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').is_file(), 'the locker receives the new lease keyboard focus')
        desk.page.keyboard.press('Enter')
        wait(lambda: (commands/'rejected').is_file(), 'empty credentials are rejected while the desktop is locked')
        assert desk.control.request('metrics')['presented_windows'] == []
        desk.page.keyboard.press('a')
        desk.page.keyboard.press('Enter')
        wait(lambda: (commands/'unlocked').is_file()
             and desk.control.request('metrics')['session_lock'] == 'unlocked',
             'ordinary fixture credentials unlock the original session')

    flags = ('--session-locker', str(locker), '--with-logind-lock', '--logind-lock-socket', str(bus.socket))
    return flags, (seal, authenticate)


def lose_focus_target(desk, browser, proxy, link, result, *, offline_lock=None):
    page = desk.page
    canvas = page.locator('canvas')
    fixture, _ = build_fixture(desk.run.parent/'client-build')
    state_file = desk.run/'focus-probe.json'
    environment = dict(os.environ, WAYLAND_DISPLAY=desk.session['wayland_display'],
                       XDG_RUNTIME_DIR=desk.session['runtime'], LUMA_MODAL_PROTOCOL_LOG=str(state_file))
    page.goto(link)
    desk.ready()
    browser.focus()

    with (desk.run/'focus-probe.log').open('wb') as log, subprocess.Popen(
        [fixture], env=environment, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        sequence = 0

        def state():
            assert process.poll() is None, process.returncode
            return CLIPBOARD['READ'](state_file)

        def command(line):
            nonlocal sequence
            sequence += 1
            process.stdin.write((line+'\n').encode())
            process.stdin.flush()
            wait(lambda: state().get('sequence') == sequence, 'fixture command '+line)

        def windows():
            return desk.control.state()['state']['windows']

        def by_index(index):
            return next((w for w in windows() if w['pid'] == process.pid and w['mapped']
                         and w['visible'] and w['buffer'] and w['title'] == f'Luma Protocol {index}'), None)

        def activate(index):
            original = wait(lambda: by_index(index), 'mapped focus fixture window')
            activate_window_menu(desk.control, desk.run, original['id'], lambda *a: browser_dock_key(page, *a))
            wait(lambda: state().get('keyboard') == index, 'original client receives keyboard focus')
            return original

        def counts():
            return [w['keys'] for w in state()['windows'][:2]]

        try:
            wait(lambda: state().get('sequence') == 0, 'the fixture owns its first Wayland role')
            command('create 1 -1 0')
            other = wait(lambda: by_index(1), 'a second real window is available to choose explicitly')
            for change in ('unchanged', 'remapped', 'destroyed'):
                original = activate(0)
                before = counts()
                old_lease = desk.owner()
                relay = proxy.latest()
                relay['blocked'] = {'up', 'down'}
                try:
                    expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=12000)
                    fenced = wait(lambda: (owner if (owner := desk.owner())['phase'] == 'fenced' else None),
                                  'the old input lease is completely retired')
                    assert fenced['terminal_count'] == old_lease['expected_terminal']
                    wait(lambda: state().get('keyboard') == -1, 'the old client keyboard focus is withdrawn')
                    if offline_lock:
                        offline_lock[0](desk)
                    if change != 'unchanged':
                        command('hide 0' if change == 'remapped' else 'destroy 0')
                        wait(lambda: not any(w['id'] == original['id'] and w['mapped'] for w in windows()),
                             'the original top-level stops presenting')
                        if change == 'remapped':
                            command('show 0 -1 0')
                            remapped = wait(lambda: by_index(0), 'the same xdg role presents a new mapping')
                            assert remapped['id'] == original['id'] and remapped['pid'] == original['pid']
                    assert not any(w['active'] for w in windows()), 'no window may gain focus under the fenced lease'
                finally:
                    relay['blocked'] = set()

                expect(page.locator('#reconnect')).to_be_focused()
                page.keyboard.press('Enter')
                desk.ready()
                expect(canvas).to_be_focused()
                assert desk.owner()['lease_generation'] > old_lease['lease_generation']
                if offline_lock:
                    assert state()['keyboard'] == -1 and counts() == before
                    offline_lock[1](desk)
                    assert counts() == before, 'authentication keys must stay in the locker'
                if change == 'unchanged':
                    wait(lambda: state()['keyboard'] == 0 and by_index(0)['active'],
                         'an uninterrupted mapping resumes its original keyboard focus')
                    index = 0
                else:
                    active = [(w['id'], w['title']) for w in windows() if w['active']]
                    assert not active, f'{change} old target must not focus on reconnect: {active}'
                    assert state()['keyboard'] == -1
                    page.keyboard.press('x')
                    index = 0 if change == 'remapped' else 1
                    chosen = activate(index)
                    assert chosen['id'] == (original['id'] if index == 0 else other['id'])
                    assert counts() == before, 'the key sent before the user chose a window must not leak'
                page.keyboard.press('y')
                expected = before.copy()
                expected[index] += 1
                wait(lambda: counts() == expected, 'only the intended window receives fresh key input')
                result['checks'].append(dict(case=change, original=original['id'], window=by_index(index)['id'],
                                             locked_after_retirement=bool(offline_lock),
                                             previous_generation=old_lease['lease_generation'],
                                             new_generation=desk.owner()['lease_generation'],
                                             keys_before=before, keys_after=expected))
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


def lose_xwayland_target(desk, browser, proxy, link, result):
    page, run = desk.page, desk.run
    notes = run/'input.txt'
    title = 'Luma X11 Probe'
    page.goto(link)
    desk.ready()
    browser.focus()
    original_note = desk.window(APP)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before')
    wait(lambda: notes.exists() and notes.read_text() == 'before', 'the original Wayland editor receives input')

    desk.focus_window(title)
    original_x11 = wait(lambda: w if (w := desk.window(title))['active'] else None,
                        'the X11 window has focus before the network fault')
    assert original_x11['backend'] == 'x11'
    gx, gy, width, height = wait(lambda: CLIPBOARD['READ'](run/'x11-geometry.json').get('entry'), 'X11 entry geometry')
    desk.click_window(title, gx + width/2, gy + height/2)
    page.keyboard.type('old x11 text')
    wait(lambda: CLIPBOARD['READ'](run/'x11-state.json').get('text') == 'old x11 text',
         'the original X11 editor receives the browser input')
    page.keyboard.down('Shift')

    def seat():
        current = desk.control.request('metrics')
        return dict(keys=current['keyboard_pressed_count'], forwarded=current['keyboard_forwarded_pressed_count'],
                    modifiers=current['keyboard_modifiers'])

    held = wait(lambda: state if (state := seat())['keys'] == 1 and state['modifiers']['shift'] else None,
                'the original browser holds Shift on the X11 window')
    original_lease = desk.owner()

    def windows():
        return desk.control.state()['state']['windows']

    relay = proxy.latest()
    relay['blocked'] = {'up', 'down'}
    try:
        expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=12000)
        expect(page.locator('#reconnect')).to_be_focused()
        page.screenshot(path=str(run/'xwayland-reconnect.png'))
        fenced = wait(lambda: state if (state := desk.owner())['phase'] == 'fenced' else None,
                      'the old input lease reaches its terminal')
        assert fenced['terminal_count'] == original_lease['expected_terminal']
        assert desk.window(title)['id'] == original_x11['id']
        original_server = CLIPBOARD['READ'](run/'session.json')
        assert original_server['xwayland_status'] == 'running'
        assert original_server['xwayland_pid'] == desk.session['xwayland_pid']
        fd = os.pidfd_open(original_server['xwayland_pid'])
        try:
            stat = Path('/proc', str(original_server['xwayland_pid']), 'stat').read_text().rsplit(') ', 1)[1].split()
            assert int(stat[1]) == desk.session['compositor_pid']
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)

        def replacement():
            current = CLIPBOARD['READ'](run/'session.json')
            return current if (current['xwayland_status'] == 'running'
                               and current['xwayland_generation'] > original_server['xwayland_generation']) else None

        replaced = wait(replacement, 'the private XWayland is replaced before the browser reconnects')
        assert replaced['xwayland_generation'] == original_server['xwayland_generation'] + 1
        assert replaced['xwayland_pid'] != original_server['xwayland_pid']
        for key in ('compositor_pid', 'xwayland_display', 'xwayland_authority'):
            assert replaced[key] == original_server[key]
        assert desk.owner()['phase'] == 'fenced'
        assert not any(w['id'] == original_x11['id'] or w['active'] for w in windows())
    finally:
        relay['blocked'] = set()

    page.keyboard.up('Shift')
    expect(page.locator('#reconnect')).to_be_focused()
    expect(page.locator('#reconnect')).to_be_enabled()
    page.keyboard.press('Enter')
    desk.ready()
    expect(page.locator('canvas')).to_be_focused()
    owner = desk.owner()
    assert owner['lease_generation'] > original_lease['lease_generation']
    assert owner['terminal_count'] == fenced['terminal_count']
    current = seat()
    assert not (current['keys'] or current['forwarded'] or current['modifiers']['shift']
                or current['modifiers']['serialized']['depressed'])
    assert not any(w['active'] for w in windows())
    result['checks'].append(dict(case='keyboard_reconnect_after_xwayland_loss', held=held, seat=current,
                                 previous_lease=original_lease['lease_generation'], new_lease=owner['lease_generation'],
                                 retired_window=original_x11['id'], previous_server=original_server['xwayland_generation'],
                                 new_server=replaced['xwayland_generation']))

    page.keyboard.press('x')
    desk.focus_window(APP)
    restored_note = wait(lambda: w if (w := desk.window(APP))['active'] else None, 'choose the surviving Wayland window')
    assert (restored_note['id'], restored_note['pid']) == (original_note['id'], original_note['pid'])
    assert notes.read_text() == 'before'
    assert CLIPBOARD['READ'](run/'x11-state.json').get('text') == 'old x11 text'
    page.keyboard.press('Control+End')
    page.keyboard.type(' after')
    wait(lambda: notes.read_text() == 'before after', 'the new input lease edits the original Notes')
    assert not desk.errors
    result['checks'].append(dict(case='only_explicitly_selected_window_receives_new_typing', window=restored_note['id']))


def resize_while_disconnected(desk, browser, proxy, link, result):
    page, control = desk.page, desk.control
    body, canvas = page.locator('body'), page.locator('canvas')
    reconnect = page.locator('#reconnect')
    notes = desk.run/'input.txt'
    writes = []
    def viewport(width, height):
        page.set_viewport_size({'width': width, 'height': height})
        result['last_viewport'] = page.evaluate('() => [innerWidth, innerHeight, devicePixelRatio]')
        assert result['last_viewport'] == [width, height, 1.5], result['last_viewport']

    def watch_output(request):
        if request.method == 'POST' and urlsplit(request.url).path == '/output':
            sent = request.post_data_json
            writes.append(sent)
            result.setdefault('requested_dimensions', []).append([sent[key] for key in ('width', 'height', 'scale')])

    def output():
        state = control.state()['state']
        return state['output_canvas'] or state['outputs'][0]

    def settled():
        def observe():
            current = output()
            view = page.evaluate('''() => {
                const desktop = document.querySelector('#desktop').getBoundingClientRect();
                const frame = document.querySelector('canvas');
                const align = length => Math.floor(length / 4) * 4;
                return {state: document.body.dataset.state, ratio: devicePixelRatio,
                        logical: [align(desktop.width), align(desktop.height)],
                        pixels: frame && [frame.width, frame.height]};
            }''')
            expected = [max(current.get('min_width', 640), view['logical'][0]), max(480, view['logical'][1])]
            result['last_view'] = dict(browser=view, output=current, expected=expected)
            if (view['state'] == 'connected' and view['ratio'] == 1.5 and [current['width'], current['height']] == expected
                    and current['scale'] == 1.5
                    and view['pixels'] == [current['physical_width'], current['physical_height']]
                    and current['configuration_id'] == current['presented_configuration_id']):
                return current

        current = wait(observe, 'the connected browser presents the current viewport at fractional scale', 15)
        expect(page.locator('#desktop-size')).to_have_text(f"桌面 {current['width']}×{current['height']}")
        return current

    page.on('request', watch_output)
    page.goto(link)
    desk.ready()
    browser.focus()
    viewport(960, 740)
    page.locator('#resize').check()
    settled()
    original = desk.window(APP)
    desk.click_window(APP, 100, 180)
    expected_text = 'before'
    page.keyboard.type(expected_text)
    wait(lambda: notes.exists() and notes.read_text() == expected_text, 'the original Notes receives text')

    for width, height in ((320, 240), (1088, 780)):
        before = settled()
        if width == 320:
            desk.click_window(APP, 100, 180)
        old_owner = desk.owner()
        relay = proxy.latest()
        relay['blocked'] = {'up', 'down'}
        try:
            expect(body).to_have_attribute('data-state', 'lost', timeout=12000)
            fenced = wait(lambda: view if (view := desk.owner())['phase'] == 'fenced' else None,
                          'the previous browser input lease is retired')
            assert fenced['terminal_count'] == old_owner['expected_terminal']
            expect(reconnect).to_be_focused()
            mark = len(writes)
            viewport(width, height)
            # Observe beyond the viewport resize debounce while the connection is fenced.
            page.wait_for_timeout(350)
            assert len(writes) == mark and output()['configuration_id'] == before['configuration_id']
            expect(body).to_have_attribute('data-state', 'lost')
            expect(reconnect).to_be_focused()
            visible = reconnect.evaluate('''button => {
                const box = button.getBoundingClientRect();
                const toolbar = button.closest('header').getBoundingClientRect();
                return {
                    button: [box.left, box.right],
                    toolbar: [toolbar.left, toolbar.right],
                    focusVisible: button.matches(':focus-visible'),
                    hit: button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))
                };
            }''')
            result['offline_toolbar'] = visible
            assert visible['button'][0] >= visible['toolbar'][0] and visible['button'][1] <= visible['toolbar'][1] + 1
            assert visible['hit']
            assert page.locator('#desktop').evaluate('element => element.inert') and notes.read_text() == expected_text
            expect(page.locator('#desktop-size')).to_be_empty()
            if width == 320:
                page.screenshot(path=str(desk.run/'offline-narrow-viewport.png'))
        finally:
            relay['blocked'] = set()

        page.keyboard.press('Enter')
        desk.ready()
        assert page.evaluate('() => [innerWidth, innerHeight, devicePixelRatio]') == [width, height, 1.5]
        current = settled()
        expect(canvas).to_be_focused()
        owner = desk.owner()
        assert owner['lease_generation'] > old_owner['lease_generation']
        assert owner['terminal_count'] == fenced['terminal_count']
        assert current['configuration_id'] != before['configuration_id']
        current_writes = writes[mark:]
        assert current_writes and all(write['lease'] == owner['browser_lease'] for write in current_writes)
        active = wait(lambda: w if (w := desk.window(APP))['active'] else None, 'the original Notes focus is restored')
        assert (active['id'], active['pid']) == (original['id'], original['pid'])
        assert notes.read_text() == expected_text
        page.keyboard.press('Control+End')
        page.keyboard.type(f' {width}')
        expected_text += f' {width}'
        wait(lambda: notes.read_text() == expected_text, 'the original Notes receives input at the new size')
        result['checks'].append(dict(case='resize_viewport_during_network_loss', viewport=[width, height],
                                     logical=[current['width'], current['height']], scale=current['scale'],
                                     pixels=[current['physical_width'], current['physical_height']],
                                     configuration=current['configuration_id'], output_writes=len(current_writes),
                                     previous_lease=old_owner['lease_generation'], new_lease=owner['lease_generation'],
                                     window=original['id'], offline_toolbar=visible))
    assert not desk.errors


def reconnect_during_shell_restart(desk, browser, proxy, link, result, *, product):
    page, control, run = desk.page, desk.control, desk.run
    notes = run/'input.txt'
    gtk = 'Luma GTK Probe'
    reconnect = page.locator('#reconnect')
    page.goto(link)
    desk.ready()
    browser.focus()
    original = desk.window(APP)
    other = desk.window(gtk)
    desk.click_window(APP, 100, 180)
    page.keyboard.type('before')
    wait(lambda: notes.exists() and notes.read_text() == 'before', 'the original Notes receives input')
    page.keyboard.down('Shift')

    def keys():
        state = control.request('metrics')
        return (state['keyboard_pressed_count'], state['keyboard_forwarded_pressed_count'],
                state['keyboard_modifiers']['shift'])

    wait(lambda: keys() == (1, 1, True), 'the remote keyboard holds Shift in the original Notes')
    original_lease = desk.owner()
    relay = proxy.latest()
    relay['blocked'] = {'up', 'down'}
    try:
        expect(page.locator('body')).to_have_attribute('data-state', 'lost', timeout=12000)
        fenced = wait(lambda: owner if (owner := desk.owner())['phase'] == 'fenced' else None,
                      'the input lease is fenced before Shell replacement')
        assert fenced['terminal_count'] == original_lease['expected_terminal']
        expect(reconnect).to_be_focused()
        page.keyboard.up('Shift')

        def reconnect_now():
            relay['blocked'] = set()
            page.keyboard.press('Enter')
            desk.ready()
            expect(page.locator('canvas')).to_be_focused()
            owner = desk.owner()
            assert owner['lease_generation'] > original_lease['lease_generation']
            assert owner['terminal_count'] == fenced['terminal_count']
            assert keys() == (0, 0, False)
            active = desk.window(APP)
            assert active['active'] and (active['id'], active['pid']) == (original['id'], original['pid'])
            assert notes.read_text() == 'before'
            page.keyboard.press('Control+End')
            page.keyboard.type(' during')
            wait(lambda: notes.read_text() == 'before during', 'Notes accepts input while replacement Shell is stopped', 3)
            current = CLIPBOARD['READ'](run/'session.json')
            assert current['shell_status'] == 'restarting'
            panels = [w for w in control.state()['state']['windows']
                      if w.get('shell_panel') in ('dock', 'menu_bar') and w['visible'] and w['buffer']]
            assert not panels
            page.screenshot(path=str(run/'reconnected-before-shell-panels.png'))
            result['checks'].append(dict(case='reconnect_and_edit_during_shell_startup', window=original['id'],
                                         before_lease=original_lease['lease_generation'], after_lease=owner['lease_generation'],
                                         pending_shell=current['shell_pid'], presented_panels=len(panels)))

        replacement = replace_shell(control, run, product=product, while_starting=reconnect_now)
    finally:
        relay['blocked'] = set()

    assert replacement['new_pid'] == result['checks'][-1]['pending_shell']
    desk.focus_window(gtk)
    chosen = wait(lambda: w if (w := desk.window(gtk))['active'] else None, 'replacement Dock activates the original GTK')
    assert (chosen['id'], chosen['pid']) == (other['id'], other['pid'])
    desk.focus_window(APP)
    chosen = wait(lambda: w if (w := desk.window(APP))['active'] else None, 'replacement Dock activates the original Notes')
    assert (chosen['id'], chosen['pid']) == (original['id'], original['pid'])
    page.keyboard.press('Control+End')
    page.keyboard.type(' after')
    wait(lambda: notes.read_text() == 'before during after', 'Notes still accepts input after both panels present')
    assert not desk.errors
    result['checks'].append(dict(case='replacement_dock_switches_the_surviving_windows', gtk=other['id'],
                                 notes=original['id'], replacement=replacement))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    browser_choice = parser.add_mutually_exclusive_group()
    browser_choice.add_argument('--firefox', action='store_true')
    browser_choice.add_argument('--firefox-executable', type=Path,
                                help='use the selected Playwright-compatible Firefox binary')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    source.add_argument('--remote-exporter-build', type=Path, help='exercise the selected workspace exporter')
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument('--paused-exporter', action='store_true',
                       help='hold the exporter through cancellation before releasing its RFB banner')
    cases.add_argument('--browser-crash', action='store_true',
                       help='kill the owned Chromium before the exporter can send its banner')
    cases.add_argument('--active-loss', action='store_true',
                       help='interrupt an active browser with Caps Lock, Control and a pointer button held')
    cases.add_argument('--preedit-loss', action='store_true',
                       help='interrupt an active browser while Qt, GTK or Chromium has an Fcitx candidate')
    cases.add_argument('--window-menu-loss', action='store_true',
                       help='interrupt the browser with Close Window held for a draft on another desktop')
    cases.add_argument('--withdrawn-target', action='store_true',
                       help='change an original target mapping while the browser input lease is retired')
    cases.add_argument('--xwayland-loss', action='store_true',
                       help='replace XWayland while a browser with an original X11 target is disconnected')
    cases.add_argument('--offline-resize', action='store_true',
                       help='change the follow-mode viewport while the browser is disconnected')
    cases.add_argument('--shell-loss', action='store_true',
                       help='reconnect while the replacement Shell is still starting')
    cases.add_argument('--offline-lock', action='store_true',
                       help='reconnect and authenticate after the session locks while disconnected')
    args = parser.parse_args()
    firefox = args.firefox or args.firefox_executable is not None
    if args.browser_crash and firefox:
        parser.error('--browser-crash requires the owned Chromium process')
    base = Path(tempfile.mkdtemp(prefix='remote-connect-cancel-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    product, manifest, launch = ROOT, None, CLIPBOARD['LAUNCH']
    if args.installed_bundle:
        product, manifest, launch = CLIPBOARD['LOCK']['HELPERS']['installed_launch'](*args.installed_bundle)
    sources = ('remote/index.html', 'remote/viewer.js', 'remote/gateway.py',
               'scripts/verify-remote-connect-cancel.py', 'scripts/browser_fixture.py', 'scripts/network_fault.py')
    if args.shell_loss:
        sources += ('scripts/validation_shell_supervision.py',)
    if args.offline_lock:
        sources += ('scripts/verify-logind-lock.py', 'scripts/verify-session-lock.py',
                    'tests/clients/session-lock.c', 'crates/luma-compositor/src/session_lock.rs')
    if args.preedit_loss:
        sources += ('scripts/validation_ime.py',)
    result = dict(passed=False, checks=[], sources={name: hashlib.sha256(
                      ((product if name.startswith(('remote/', 'crates/')) else ROOT)/name).read_bytes()).hexdigest()
                                                  for name in sources})
    if manifest:
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}
    resources = ExitStack()
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in references]
    try:
        profile = base/'profile' if args.window_menu_loss else None
        env = {'LUMA_VERIFY_NOTE_DIGEST': '1'} if args.window_menu_loss else None
        flags = ('--profile', manifest['profile'] if manifest else 'release')
        if args.remote_exporter_build:
            flags += ('--remote-exporter-build', str(args.remote_exporter_build))
        if args.xwayland_loss:
            flags += ('--with-x11',)
        if args.shell_loss:
            flags += ('--with-gtk',)
        if args.preedit_loss:
            flags += ('--with-ime', '--with-gtk', '--with-chromium')
            env = {'LUMA_CHROMIUM_INPUT_TRACE': '1'}
        offline_lock = None
        if args.offline_lock:
            lock_flags, offline_lock = prepare_offline_locker(base, resources)
            flags += lock_flags
        with launch(run, home, profile, remote=True, demo=not args.window_menu_loss, extra_env=env,
                    extra_args=flags) as (_, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as playwright:
            result['core'] = session['compositor_build']
            if manifest:
                executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert executable == product/'target'/manifest['profile']/'luma-compositor'
            proxy = FaultProxy(session['remote']['port'], path='/websocket')
            browser = None
            try:
                fractional = args.offline_resize or args.preedit_loss
                size = (960, 740) if fractional else (520, 520)
                browser = BrowserFixture(run, playwright, size=size, firefox=firefox,
                                         firefox_executable=args.firefox_executable,
                                         device_scale_factor=1.5 if fractional else 1)
                result['browser'] = browser.browser.version
                desk = CLIPBOARD['Viewer'](browser.page, run, session, control)
                link = proxy.url((run/'remote-url').read_text().strip())
                if args.browser_crash:
                    crash_during_handshake(desk, browser, playwright, proxy, link, result)
                elif args.active_loss:
                    lose_active_connection(desk, browser, proxy, link, result)
                elif args.preedit_loss:
                    lose_preedit(desk, browser, proxy, link, result)
                elif args.window_menu_loss:
                    lose_window_menu(desk, browser, proxy, link, result)
                elif args.withdrawn_target or args.offline_lock:
                    lose_focus_target(desk, browser, proxy, link, result, offline_lock=offline_lock)
                elif args.xwayland_loss:
                    lose_xwayland_target(desk, browser, proxy, link, result)
                elif args.offline_resize:
                    resize_while_disconnected(desk, browser, proxy, link, result)
                elif args.shell_loss:
                    reconnect_during_shell_restart(desk, browser, proxy, link, result, product=product if manifest else None)
                else:
                    exercise(desk, browser, proxy, link, result, paused_exporter=args.paused_exporter)
            finally:
                if browser:
                    browser.close()
                proxy.close()
        if args.xwayland_loss:
            terminal = CLIPBOARD['READ'](run/'session.json')
            assert terminal['session_status'] == terminal['xwayland_status'] == 'stopped' and terminal['xwayland_pid'] is None
            result['cleanup'] = dict(session=terminal['session_status'], xwayland=terminal['xwayland_status'])
        if args.preedit_loss:
            terminal = CLIPBOARD['READ'](run/'session.json')
            result['cleanup'] = dict(session=terminal['session_status'], runtime_removed=not Path(session['runtime']).exists(),
                                     reference_unchanged=[path_identity(path) for path in references] == reference)
            assert result['cleanup'] == dict(session='stopped', runtime_removed=True, reference_unchanged=True)
        if manifest:
            from releasectl import Releases

            assert Releases(Path(args.installed_bundle[0])).validate(manifest['name']) == (product, manifest)
            result['bundle']['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        try:
            resources.close()
        finally:
            (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
