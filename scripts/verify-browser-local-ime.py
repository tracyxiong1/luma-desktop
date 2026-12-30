#!/usr/bin/env python3
"""Verify browser-side composition through the active remote Wayland text input."""
import argparse
from contextlib import ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from browser_fixture import BrowserFixture, dialog_action_layout
from control_client import ControlClient
from releasectl import Releases
from validation import PRIVATE_BROWSER_IME_COMMAND, path_identity, wait
from validation_dock import activate_window
from validation_remote import _transport

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
SUPPORT = CLIPBOARD['LOCK']['HELPERS']
QT_NOTE = 'org.luma.Probe'
GTK_EDITOR = 'Luma GTK Probe'
X11_EDITOR = 'Luma X11 Probe'
CHROMIUM_EDITOR = 'Luma Chromium Probe'


class Viewer(CLIPBOARD['Viewer']):
    def __init__(self, *args):
        super().__init__(*args)
        self.dock_activations = []

    def focus_window(self, name):
        window = self.window(name)
        canvas = self.page.locator('canvas')
        canvas.focus()
        if window['active']:
            return

        def dock_input(*args):
            actions = iter(args)
            for action in actions:
                if action == 'mousemove':
                    x, y = next(actions), next(actions)
                    box = canvas.bounding_box()
                    width, height = canvas.evaluate('c => [c.width, c.height]')
                    position = box['x'] + x*box['width']/width, box['y'] + y*box['height']/height
                    self.page.mouse.move(*position)
                else:
                    assert next(actions)==1
                    if action == 'click':
                        self.page.mouse.click(*position)
                    else:
                        {'mousedown': self.page.mouse.down, 'mouseup': self.page.mouse.up}[action]()

        self.dock_activations.append(activate_window(self.control, self.run, window['id'], dock_input))

    def text_input(self, operation, *, ticket=None, text=None, lease=None):
        response = self.page.request.post(self.base+'/text-input',
            data=dict(lease=lease or self.leases[-1], operation=operation, ticket=ticket, text=text),
            headers={'Origin': self.base})
        return response.status, response.json()

    def open_editor(self):
        self.page.locator('#local-text-open').click()
        field = self.page.locator('#local-text')
        expect(field).to_be_focused()
        return field

    def submit(self):
        self.page.locator('#local-text-submit').click()
        expect(self.page.locator('#local-text-panel')).to_be_hidden()
        expect(self.page.locator('#local-text-result')).to_have_text('已插入远端输入框。')

    def submit_with_changed_ticket(self):
        # Preparing a fresh ticket supersedes the open dialog's ticket.
        assert self.text_input('prepare')[0] == 200
        with self.page.expect_response(lambda reply: reply.request.method == 'POST' and
                                       reply.url.endswith('/text-input')) as response:
            self.page.locator('#local-text-submit').click()
        reply = response.value
        assert (reply.status, reply.json()) == (409, {'error': 'text_input_changed'})


def desktop_process(stack, command, environment, log):
    with log.open('wb') as stream:
        process = subprocess.Popen(command, env=environment, stdout=stream, stderr=stream)

    def stop():
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    stack.callback(stop)
    return process


def browser_with_ime(stack, browser_run, driver, profile, firefox):
    runtime = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='luma-browser-ime-')))
    home, config = browser_run/'home', browser_run/'config'
    home.mkdir()
    (config/'fcitx5').mkdir(parents=True)
    (config/'fcitx5/profile').write_bytes(profile.read_bytes())
    bus = 'unix:path='+str(runtime/'bus')
    environment = dict(HOME=str(home), XDG_CONFIG_HOME=str(config), XDG_RUNTIME_DIR=str(runtime),
                       XDG_DATA_HOME=str(browser_run/'data'), XDG_CACHE_HOME=str(browser_run/'cache'),
                       GTK_IM_MODULE='fcitx', XMODIFIERS='@im=fcitx', DBUS_SESSION_BUS_ADDRESS=bus)
    process_environment = dict(os.environ, **environment)
    desktop_process(stack, ['/usr/bin/dbus-daemon','--session','--nofork', '--address='+bus],
                    process_environment, browser_run/'bus.log')
    wait((runtime/'bus').is_socket, 'private Chromium input-method bus')
    browser = BrowserFixture(browser_run, driver, environment=environment, firefox=firefox is not None,
                             firefox_executable=firefox)
    stack.callback(browser.close)
    ime_env = browser.env.copy()
    ime_env.pop('WAYLAND_DISPLAY', None)
    ime_env.pop('WAYLAND_SOCKET', None)
    ime = desktop_process(stack, PRIVATE_BROWSER_IME_COMMAND, ime_env, browser_run/'fcitx.log')

    def registered():
        assert ime.poll() is None
        info = subprocess.run(['xprop','-root','XIM_SERVERS'], env=browser.env,
                              capture_output=True, text=True, timeout=3, check=True)
        return '@server=fcitx' in info.stdout
    wait(registered, 'Fcitx XIM on the private browser display')
    return browser, ime


def exercise(view, browser, record, use_system_ime):
    page = view.page
    submit = page.locator('#local-text-submit')
    resize = page.locator('#resize')
    qt_log = view.run/'qt-ime.json'
    gtk_log = view.run/'gtk-state.json'

    def read(path, expected, field='text'):
        return wait(lambda: SUPPORT['read'](path).get(field) == expected, 'actual application text')

    def focus(name, geometry):
        view.focus_window(name)
        if geometry is None:
            view.click_window(name, 95, 170)
            return
        data = wait(lambda: SUPPORT['read'](view.run/geometry[0]).get(geometry[1]), 'GTK field position')
        x, y, width, height = data
        view.click_window(name, x+width/2, y+height/2)
        if name == GTK_EDITOR:
            read(gtk_log, geometry[1], 'focused_entry')

    def physical(*values):
        subprocess.run(['xdotool',*values], env=browser.env, check=True, timeout=5)

    def resize_output(action):
        with page.expect_response(lambda reply: reply.request.method == 'POST' and reply.url.endswith('/output'),
                                  timeout=10000) as response:
            action()
        assert response.value.ok
        view.ready()
        return output_size()

    def output_size():
        output = view.control.state()['state']['outputs'][0]
        return [output['physical_width'], output['physical_height']]

    viewport = page.viewport_size
    original_size = output_size() if resize.is_checked() else resize_output(resize.check)
    focus(QT_NOTE, None)
    original_window = view.window(QT_NOTE)['id']
    original_lease = view.leases[-1]
    clipboard_generation = view.generation()
    delay = page.evaluate('''async (keyRelease) => {
      const { ConnectionHealth } = await import('/connection-health.js');
      const health = await new Promise(resolve => {
        const check = ConnectionHealth.prototype.check;
        ConnectionHealth.prototype.check = function () {
          if (this.requestFrame) {
            ConnectionHealth.prototype.check = check;
            resolve(this);
          }
          return check.call(this);
        };
      });
      health.socket.send(new Uint8Array(keyRelease));
      const queuedRelease = health.sendQueue.at(-1);
      const start = performance.now();
      const duration = health.limits.send_age_s * 1000 + 50;
      while (performance.now() - start < duration) {
        // Keep bufferedAmount in the task that queued the real RFB release.
      }
      const buffered = health.socket.bufferedAmount;
      const healthy = health.check();
      while (health.sendAgeRecheck != null) {
        await new Promise(resolve => setTimeout(resolve, 10));
      }
      return { buffered, healthy, stopped: health.stopped, remaining: health.socket.bufferedAmount,
        releaseDrained: Boolean(queuedRelease && !health.sendQueue.includes(queuedRelease)) };
    }''', list(_transport.key(0xffd5, False)))  # An unused key release changes no editor text.
    assert delay['buffered'] >= 8 and delay['healthy'] and not delay['stopped'], delay
    assert delay['releaseDrained'], delay
    view.ready()
    assert view.leases[-1] == original_lease
    record('a late browser check resamples a real drained send buffer without losing its lease', **delay)

    field = view.open_editor()
    page.evaluate("""() => {
        window.compositionEvents = [];
        const input = document.querySelector('#local-text');
        for (const type of ['compositionstart', 'compositionupdate', 'compositionend']) {
            input.addEventListener(type, e => window.compositionEvents.push([type, e.data, e.isTrusted]));
        }
    }""")
    if use_system_ime:
        physical('key','ctrl+space')
        physical('type','--clearmodifiers','--delay','75','--','nihao')
    else:
        devtools = page.context.new_cdp_session(page)
        devtools.send('Input.imeSetComposition', dict(text='nihao', selectionStart=5, selectionEnd=5))
    ready = wait(lambda: page.evaluate(r"""() => {
        const events = window.compositionEvents;
        const [type, text, trusted] = events.at(-1) ?? [];
        const value = document.querySelector('#local-text').value;
        if (type === 'compositionupdate' && trusted && text.replace(/\s/g, '') === 'nihao'
            && value.replace(/\s/g, '') === 'nihao') {
            return {value, events};
        }
        return null;
    }"""), 'the complete trusted browser composition is visible')
    expect(submit).to_be_disabled()
    read(qt_log, '')
    preedit, composition = ready['value'], ready['events']
    assert not any(event[0] == 'compositionend' for event in composition)
    shrunk = resize_output(lambda: page.set_viewport_size({'width':1120, 'height':850}))
    assert shrunk[0] < original_size[0], (original_size, shrunk)
    expect(field).to_be_focused()
    expect(field).to_have_value(preedit)
    assert page.evaluate('window.compositionEvents') == composition
    expect(submit).to_be_disabled()
    if use_system_ime:
        physical('key','space')
    else:
        devtools.send('Input.insertText', {'text':'你好'})
        devtools.detach()
    expect(field).to_have_value('你好')
    read(qt_log, '')
    page.evaluate('''() => {
      const button = document.querySelector('#local-text-submit');
      window.localInputDuringResize = [];
      new MutationObserver(() => {
        if (document.body.dataset.state === 'resizing') {
          window.localInputDuringResize.push({disabled: button.disabled,
            value: document.querySelector('#local-text').value});
        }
      }).observe(document.body, {attributeFilter:['data-state']});
    }''')

    def focus_field_during_resize(route):
        expect(submit).to_be_disabled()
        field.click()
        route.continue_()

    page.keyboard.press('Tab')
    expect(submit).to_be_focused()
    page.route('**/output', focus_field_during_resize, times=1)
    restored = resize_output(lambda: page.set_viewport_size(viewport))
    observations = page.evaluate('window.localInputDuringResize')
    assert restored == original_size and observations, (restored, original_size, observations)
    assert all(item == {'disabled':True, 'value':'你好'} for item in observations), observations
    expect(field).to_be_focused()
    record('resizing respects a later user focus choice within the dialog')
    expect(submit).to_be_enabled()
    assert view.leases[-1] == original_lease and view.window(QT_NOTE)['id'] == original_window
    read(qt_log, '')
    page.keyboard.press('Tab')
    expect(submit).to_be_focused()
    resize_output(lambda: page.set_viewport_size({'width':320, 'height':150}))
    expect(submit).to_be_focused()
    expect(field).to_have_value('你好')
    read(qt_log, '')
    record('a temporarily disabled Insert button regains keyboard focus after resizing')
    short_panel = dialog_action_layout(submit)
    assert short_panel['actionHit'] and short_panel['closeHit'], short_panel
    pending = {}

    def try_to_dismiss_while_submitting(route):
        assert route.request.post_data_json['operation'] == 'commit'
        reply = route.fetch()
        assert reply.ok
        read(qt_log, '你好')
        page.keyboard.press('Escape')
        pending.update(page.evaluate('''() => ({
            open: document.querySelector('#local-text-panel').open,
            value: document.querySelector('#local-text').value,
            closeDisabled: document.querySelector('#local-text-close').disabled,
            status: document.querySelector('#local-text-status').textContent
        })'''))
        route.fulfill(response=reply)

    page.route('**/text-input', try_to_dismiss_while_submitting, times=1)
    page.keyboard.press('Enter')
    expect(field).not_to_be_visible()
    read(qt_log, '你好')
    assert pending == {'open': True, 'value': '你好', 'closeDisabled': True, 'status': '正在插入…'}, pending
    expect(page.locator('#local-text-result')).to_have_text('已插入远端输入框。')
    assert view.leases[-1] == original_lease and view.window(QT_NOTE)['id'] == original_window
    record('Escape keeps the dialog and draft while the original Notes commit awaits its reply',
           layout=short_panel, pending=pending)
    resize_output(lambda: page.set_viewport_size(viewport))
    assert view.generation() == clipboard_generation
    record('trusted browser composition commits only after Insert, with no clipboard mutation',
           system_ime=use_system_ime, browser_events=page.evaluate('window.compositionEvents'))
    record('resizing preserves preedit and a selected candidate, and suspends Insert until the same lease is ready',
           sizes=[original_size,shrunk,restored], during_resize=observations)
    resize_output(resize.uncheck)

    field = view.open_editor()
    field.fill('只在浏览器')
    page.keyboard.press('Escape')
    expect(page.locator('#keep-text')).to_be_focused()
    page.keyboard.press('Escape')
    expect(field).to_be_focused()
    expect(field).to_have_value('只在浏览器')
    page.locator('#local-text-close').click()
    page.locator('#discard-text-confirm').click()
    expect(field).to_have_value('')
    read(qt_log, '你好')
    record('Escape protects a draft and only explicit discard clears unsent text')

    focus(GTK_EDITOR, ('gtk-geometry.json','entry'))
    field = view.open_editor()
    field.fill('文字🙂')
    view.submit()
    read(gtk_log, '文字🙂')
    assert view.generation()==clipboard_generation
    record('the actual GTK editor receives the exact Unicode commit')

    status, match = view.text_input('prepare')
    assert status==200
    ticket = match['ticket']
    assert view.text_input('commit',ticket=ticket,text='x'*2049)[0]==400
    committed = view.text_input('commit',ticket=ticket,text='好')
    assert committed == (200,{}), committed
    read(gtk_log,'文字🙂好')
    assert view.text_input('commit',ticket=ticket,text='好') == (409,{'error':'text_input_changed'})
    read(gtk_log,'文字🙂好')
    record('commit is bounded, and a ticket inserts its text only once')

    _, original = view.text_input('prepare')
    focus(GTK_EDITOR, ('gtk-geometry.json','second_entry'))
    wait(lambda: view.text_input('prepare') == (409,{'error':'text_input_unavailable'}),
         'the compositor sees the password input context')
    assert view.text_input('commit', ticket=original['ticket'], text='旧输入')[0] == 409
    read(gtk_log,'',field='second_text')
    focus(GTK_EDITOR, ('gtk-geometry.json','entry'))
    assert view.text_input('commit', ticket=original['ticket'], text='旧输入') == (
        409, {'error':'text_input_changed'})
    read(gtk_log,'文字🙂好')
    record('changing fields on the same surface revokes the old ticket and protects the password field')

    _, earlier_window = view.text_input('prepare')
    focus(QT_NOTE, None)
    focus(GTK_EDITOR, ('gtk-geometry.json','entry'))
    assert view.text_input('commit', ticket=earlier_window['ticket'], text='旧输入') == (
        409, {'error':'text_input_changed'})
    read(gtk_log,'文字🙂好')
    record('switching away and back does not reactivate an old text ticket')

    focus(QT_NOTE, None)
    field = view.open_editor()
    field.fill('改选🙂')
    view.submit_with_changed_ticket()
    expect(field).to_have_value('改选🙂')
    expect(submit).to_be_disabled()
    read(qt_log, '你好')
    reselect = page.locator('#local-text-reselect')
    expect(reselect).to_be_visible()
    reselect.focus()
    page.keyboard.press('Enter')
    expect(page.locator('#local-text-panel')).to_be_hidden()
    expect(page.locator('canvas')).to_be_focused()

    focus(GTK_EDITOR, ('gtk-geometry.json','second_entry'))
    page.locator('#local-text-open').click()
    expect(page.locator('#local-text-status')).to_contain_text('当前远端控件不支持本机输入')
    expect(field).to_have_value('改选🙂')
    expect(submit).to_be_disabled()
    reselect.click()
    read(gtk_log, '', field='second_text')

    focus(GTK_EDITOR, ('gtk-geometry.json','entry'))
    page.keyboard.press('End')
    field = view.open_editor()
    expect(field).to_have_value('改选🙂')
    read(gtk_log, '文字🙂好')
    view.submit()
    read(gtk_log, '文字🙂好改选🙂')
    read(qt_log, '你好')
    expect(field).to_have_value('')
    record('a rejected browser draft survives reselecting a target and inserts only after explicit confirmation')

    focus(X11_EDITOR, ('x11-geometry.json','entry'))
    assert view.text_input('prepare') == (409,{'error':'text_input_unavailable'})
    record('an XWayland editor leaves local composition on the browser side')

    view.focus_window(CHROMIUM_EDITOR)
    view.click_window(CHROMIUM_EDITOR, 120, 150)
    field = view.open_editor()
    field.fill('浏览器输入🙂')
    view.submit()
    committed_window = view.window('Luma Chromium | 浏览器输入🙂')
    assert committed_window['pid']==view.session['chromium_pid']
    record('a Wayland Chromium application receives its exact document input')

    # Select the final emoji through the viewer. A new text-input commit
    # must replace both UTF-16 units in the same document, without pasting.
    page.locator('canvas').focus()
    page.keyboard.press('Shift+ArrowLeft')
    field = view.open_editor()
    if use_system_ime:
        physical('type','--clearmodifiers','--delay','75','--','nihao')
        wait(lambda: field.input_value().replace(' ', '') == 'nihao', 'second local Pinyin preedit')
        expect(submit).to_be_disabled()
        physical('key','space')
        expect(field).to_have_value('你好')
        page.keyboard.insert_text('🚀')
    else:
        field.fill('你好🚀')
    expect(field).to_have_value('你好🚀')
    page.keyboard.press('Enter')
    expect(field).to_have_value('你好🚀\n')
    page.keyboard.press('Backspace')
    expect(field).to_have_value('你好🚀')
    modifier = 'Control' if use_system_ime else 'Meta'
    log = view.run/'chromium.log'
    start = log.stat().st_size
    page.keyboard.down(modifier)
    page.keyboard.down('Enter')
    expect(page.locator('#local-text-panel')).to_be_hidden()
    expect(page.locator('canvas')).to_be_focused()
    page.keyboard.up(modifier)
    # The held local Enter now repeats over the newly focused canvas.
    page.keyboard.down('Enter')
    page.keyboard.up('Enter')
    expect(page.locator('#local-text-result')).to_have_text('已插入远端输入框。')
    original = 'Luma Chromium | 浏览器输入🙂'
    updated = 'Luma Chromium | 浏览器输入你好🚀'
    assert view.window(updated)['id'] == committed_window['id']
    page.locator('canvas').focus()
    for key, title in (('Control+z', original), ('Control+Shift+z', updated)):
        page.keyboard.press(key)
        assert view.window(title)['id'] == committed_window['id']
    events = [line for line in log.read_bytes()[start:].splitlines() if b'LUMA_PROBE_INPUT' in line]
    assert any(b'KeyZ' in line for line in events), events
    assert not any(b'Enter' in line for line in events), events
    page.keyboard.press('Enter')
    wait(lambda: any(b'LUMA_PROBE_INPUT' in line and b'Enter' in line
                     for line in log.read_bytes()[start:].splitlines()), 'a fresh Enter reaches the document')
    record('holding the Insert shortcut across refocus does not send Enter to the browser')
    assert view.generation() == clipboard_generation
    record('selection replacement, undo and redo preserve Unicode and the clipboard in the same browser window')

    focus(QT_NOTE, None)
    page.keyboard.press('Control+Space')
    page.keyboard.type('ceshi', delay=60)
    wait(lambda: SUPPORT['read'](qt_log).get('preedit'), 'native remote composition is in progress')
    assert view.text_input('prepare') == (409,{'error':'text_input_busy'})
    page.keyboard.press('Escape')
    read(qt_log, '', field='preedit')
    read(qt_log,'你好')
    record('browser text input leaves the remote input method in control of its own preedit')

    field = view.open_editor()
    field.fill('断开前的草稿')
    old_lease = view.leases[-1]
    # The viewer reconnect action is outside the modal. Use its normal lease
    # retirement endpoint to model transport loss while the dialog is open.
    reply = page.request.post(view.base+'/disconnect', data={'lease':old_lease},
                              headers={'Origin':view.base})
    assert reply.status==202
    expect(page.locator('#local-text-panel')).to_be_hidden(timeout=10000)
    expect(field).to_have_value('')
    page.locator('#reconnect').click()
    view.ready()
    assert view.leases[-1]!=old_lease
    assert view.text_input('prepare',lease=old_lease)==(409,{'error':'stale_connection'})
    read(qt_log,'你好')
    field = view.open_editor()
    field.fill('返回桌面后的草稿')
    view.submit_with_changed_ticket()
    reselect.click()
    expect(page.locator('#local-text-panel')).to_be_hidden()
    old_lease = view.leases[-1]
    page.locator('#disconnect').click()
    expect(page.locator('#reconnect')).to_be_visible()
    page.locator('#reconnect').click()
    view.ready()
    assert view.leases[-1] != old_lease
    field = view.open_editor()
    expect(field).to_have_value('')
    page.keyboard.press('Escape')
    read(qt_log, '你好')
    record('retiring a lease discards a draft held while selecting a new remote field')

    # The compositor accepts the commit, but the browser loses the reply.
    submitted = {}

    def lose_commit_reply(route):
        submitted.update(route.request.post_data_json)
        assert submitted['operation'] == 'commit' and route.fetch().ok
        read(qt_log, '你好核对🙂')
        route.fulfill(status=503, json={'error': 'text_input_unavailable'})

    page.keyboard.press('End')
    field = view.open_editor()
    field.fill('核对🙂')
    page.route('**/text-input', lose_commit_reply, times=1)
    view.submit()
    read(qt_log, '你好核对🙂')
    ticket = submitted['ticket']
    assert view.text_input('receipt', ticket=ticket) == (200, {'committed': True})
    assert view.text_input('commit', ticket=ticket, text='核对🙂') == (409, {'error': 'text_input_changed'})
    read(qt_log, '你好核对🙂')
    record('a lost reply is resolved by the original receipt and does not replay the insertion')

    focus(GTK_EDITOR, ('gtk-geometry.json','entry'))
    assert view.text_input('receipt', ticket=ticket) == (200, {'committed': True})
    status, newer = view.text_input('prepare')
    assert status == 200 and view.text_input('receipt', ticket=newer['ticket']) == (200, {'committed': False})
    assert view.text_input('cancel', ticket=newer['ticket']) == (200, {})
    record('a receipt confirms the accepted insertion after refocus but cannot confirm an unused ticket')

    replies = []

    def lose_both_replies(route):
        body = route.request.post_data_json
        reply = route.fetch()
        assert reply.ok
        replies.append((body['operation'], body['ticket']))
        if body['operation'] == 'receipt':
            assert reply.json() == {'committed': True} and 'text' not in body
            page.keyboard.press('Escape')
            expect(field).to_have_value('保留🙂')
            expect(page.locator('#local-text-close')).to_be_disabled()
        route.fulfill(status=503, json={'error': 'text_input_unavailable'})

    focus(QT_NOTE, None)
    page.keyboard.press('End')
    field = view.open_editor()
    field.fill('保留🙂')
    page.route('**/text-input', lose_both_replies, times=2)
    submit.click()
    expect(page.locator('#local-text-status')).to_have_text('无法确认是否已插入，请核对远端文本。')
    expect(field).to_have_value('保留🙂')
    expect(submit).to_be_disabled()
    expect(reselect).to_be_hidden()
    receipt_ticket = replies[0][1]
    assert replies == [('commit', receipt_ticket), ('receipt', receipt_ticket)], replies
    page.locator('#local-text-close').click()
    page.locator('#discard-text-confirm').click()
    read(qt_log, '你好核对🙂保留🙂')
    assert view.text_input('receipt', ticket=ticket) == (200, {'committed': False})
    assert view.text_input('receipt', ticket=receipt_ticket) == (200, {'committed': True})
    record('when both replies are lost the original draft remains and no duplicate commit is sent')

    old_lease = view.leases[-1]
    page.locator('#disconnect').click()
    expect(page.locator('#reconnect')).to_be_visible()
    page.locator('#reconnect').click()
    view.ready()
    assert view.leases[-1] != old_lease
    assert view.text_input('receipt', ticket=receipt_ticket, lease=old_lease) == (409, {'error': 'stale_connection'})
    assert view.text_input('receipt', ticket=receipt_ticket) == (200, {'committed': False})
    read(qt_log, '你好核对🙂保留🙂')
    record('a new connection cannot claim the old connection receipt')

    expected = '你好核对🙂保留🙂'
    focus(QT_NOTE, None)
    page.keyboard.press('Control+End')
    panel = page.locator('#local-text-panel')
    body = panel.locator('.dialog-body')
    count = panel.locator('#local-text-count')

    def pointer_reachable(element):
        return element.evaluate('''element => {
            const box = element.getBoundingClientRect();
            return element.contains(document.elementFromPoint(box.x + box.width/2, box.y + box.height/2));
        }''')

    for width, height in ((220, 125), (320, 150)):
        page.set_viewport_size({'width': width, 'height': height})
        field = view.open_editor()
        draft = ''.join(f'\n第 {line} 行 🙂' for line in range(1, 11))
        field.fill(draft)
        expect(count).to_contain_text(f'{len(draft.encode())} / ')
        expect(submit).to_be_enabled()
        before = dialog_action_layout(submit)
        assert before['actionHit'] and before['closeHit'] and pointer_reachable(count), before

        field.hover()
        field.evaluate('field => { field.scrollTop = 0; }')
        page.mouse.wheel(0, 480)
        scroll = wait(lambda: field.evaluate('field => field.scrollTop'),
                      'the multiline textarea scrolls in the short viewer', 3)
        assert dialog_action_layout(submit) == before

        if width == 220:
            view.submit_with_changed_ticket()
            status = page.locator('#local-text-status')
            expect(status).to_have_text('远端输入框已失效。')
            expect(field).to_have_value(draft)
            expect(submit).to_be_disabled()
            assert pointer_reachable(status) and pointer_reachable(reselect)
            reselect.click()
            expect(panel).to_be_hidden()
            read(qt_log, expected)
            field = view.open_editor()
            expect(field).to_have_value(draft)
            expect(submit).to_be_enabled()
            assert dialog_action_layout(submit) == before
            record('the 220×125 dialog keeps a multiline draft while reselecting the remote field')

        body.evaluate('body => { body.scrollTop = 0; }')
        box = body.bounding_box()
        page.mouse.move(box['x'] + 3, box['y'] + box['height'] / 2)
        page.mouse.wheel(0, 480)
        panel_scroll = wait(lambda: body.evaluate('body => body.scrollTop'),
                            'the dialog content scrolls in the short viewer', 3)
        assert body.evaluate('body => body.scrollWidth === body.clientWidth')
        assert dialog_action_layout(submit) == before
        assert pointer_reachable(count)
        view.submit()
        expected += draft
        read(qt_log, expected)
        record('a short dialog keeps Insert, Close and the byte count reachable during multiline editing',
               viewport=[width, height], textarea_scroll=scroll, dialog_scroll=panel_scroll, layout=before)
    page.set_viewport_size(viewport)
    assert view.window(QT_NOTE)['id'] == original_window

    assert view.generation()==clipboard_generation and not view.errors, view.errors
    record('retirement clears the browser draft and the new lease preserves the original editor')

    if not use_system_ime:
        page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=view.base)
        pasted = '快捷粘贴🙂'
        page.evaluate('text => navigator.clipboard.writeText(text)', pasted)
        canvas = page.locator('canvas')
        canvas.focus()
        page.keyboard.press('Control+End')
        operations = []

        def track_input(request):
            if request.url.endswith('/text-input') and request.method == 'POST':
                operations.append(request.post_data_json['operation'])

        page.on('request', track_input)
        page.keyboard.press('Meta+Alt+Shift+KeyV')
        expect(page.locator('#clipboard-quick-status')).to_contain_text('已插入')
        expect(canvas).to_be_focused()
        read(qt_log, expected + pasted)
        page.remove_listener('request', track_input)
        assert operations == ['prepare', 'commit'] and view.generation() == clipboard_generation
        assert not view.errors
        record('quick paste commits once to the focused Notes field and leaves the remote clipboard intact')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--cdp', action='store_true', help='exercise Chromium composition without local Fcitx')
    mode.add_argument('--firefox-executable', type=Path, help='exercise system IME in Playwright Firefox')
    parser.add_argument('--profile', choices=('debug','release'), default='debug')
    parser.add_argument('--desktop-browser', type=Path, metavar='BINARY',
                        help='verify the actual Wayland target process against the installed browser binary')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target_args = ()
    if args.desktop_browser:
        target = args.desktop_browser.resolve(strict=True)
        target_args = ('--chromium-executable', str(target))
    if args.cdp:
        target_args += ('--with-remote-clipboard',)
    product, launcher, manifest = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    profile = manifest['profile'] if manifest else args.profile
    base = Path(tempfile.mkdtemp(prefix='browser-local-ime-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, browser_run = (base/name for name in ('home','session','chromium'))
    home.mkdir(mode=0o700)
    browser_run.mkdir(mode=0o700)
    ref = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in ref]
    harness = ('scripts/verify-browser-local-ime.py','scripts/browser_fixture.py','scripts/validation.py',
               'scripts/validation_dock.py','scripts/verify-remote-input-integration.py')
    sources = ('remote/quick-clipboard.js','remote/text-input.js','remote/index.html','remote/style.css',
               'remote/viewer.js','remote/connection-health.js','remote/gateway.py','remote/input_owner.py',
               'crates/luma-compositor/src/remote_text_input.rs','crates/luma-compositor/src/handlers/text_input.rs')
    result = dict(passed=False, checks=[], sources={
        **{file: hashlib.sha256((ROOT/file).read_bytes()).hexdigest() for file in harness},
        **{file: hashlib.sha256((product/file).read_bytes()).hexdigest() for file in sources},
    })
    if manifest:
        result['bundle'] = manifest

    def record(name, **more):
        result['checks'].append(dict(name=name, **more))
        print(name, flush=True)

    try:
        with SUPPORT['launch'](run, home, None, remote=True, extra_env={'LUMA_GTK_SECOND_ENTRY':'password', 'LUMA_CHROMIUM_INPUT_TRACE':'1'},
                               session_root=product, launcher=launcher,
                               extra_args=('--with-gtk','--with-x11','--with-chromium','--with-ime',
                                           '--profile',profile,*target_args)) as (
            process, session
        ):
            result['core_sha256'] = session['compositor_build']['sha256']
            if args.desktop_browser:
                executable = Path('/proc', str(session['chromium_pid']), 'exe').resolve(strict=True)
                assert executable == target, executable
                with executable.open('rb') as stream:
                    result['desktop_browser'] = dict(path=str(target), sha256=hashlib.file_digest(stream, 'sha256').hexdigest())
            if manifest:
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert core == product/'target'/profile/'luma-compositor'
            with sync_playwright() as driver, ControlClient(session['runtime']) as control, ExitStack() as stack:
                if args.cdp:
                    browser = BrowserFixture(browser_run, driver)
                    stack.callback(browser.close)
                else:
                    browser, ime = browser_with_ime(stack, browser_run, driver, run/'config/fcitx5/profile',
                                                    args.firefox_executable and args.firefox_executable.resolve())
                    assert ime.poll() is None and str(ime.pid) not in _transport.reference_processes()
                    record('the live private browser input method is excluded from the reference desktop')
                result['browser_family'] = 'Firefox' if args.firefox_executable else 'Chromium'
                result['browser'] = browser.browser.version
                viewer = Viewer(browser.page, run, session, control)
                result['dock_activations'] = viewer.dock_activations
                try:
                    browser.page.goto((run/'remote-url').read_text().strip())
                    viewer.ready()
                    if manifest:
                        files = {'/': 'remote/index.html', '/text-input.js': 'remote/text-input.js',
                                 '/style.css': 'remote/style.css'}
                        for route, file in files.items():
                            response = browser.page.request.get(viewer.base+route)
                            assert response.ok and hashlib.sha256(response.body()).hexdigest() == result['sources'][file]
                        record('the browser receives the exact input assets from the installed bundle')
                    browser.focus()
                    exercise(viewer, browser, record, not args.cdp)
                except Exception:
                    failure = result['live_failure'] = {}
                    with suppress(BrowserError):
                        failure.update(browser.page.evaluate("""() => ({
                            connection: document.body?.dataset.state ?? null,
                            health: document.body?.dataset.healthReason ?? null,
                            health_details: JSON.parse(document.body?.dataset.healthDetails || 'null')
                        })"""))
                    with suppress(OSError, RuntimeError, KeyError):
                        failure['phase'] = viewer.owner()['phase']
                    raise
        assert process.returncode==0 and [path_identity(path) for path in ref]==identities
        if manifest:
            assert releases.validate(name) == (product, manifest)
        record('owned browser, input method and session clean up and preserve the reference display')
        result['passed']=True
    except Exception as error:
        result['error']=repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')


if __name__ == '__main__':
    main()
