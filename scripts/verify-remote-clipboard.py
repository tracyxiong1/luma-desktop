#!/usr/bin/env python3
"""Verify explicit clipboard transfers in isolated authenticated browser sessions."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture, clipboard_action_layout, read_clipboard_with_keyboard
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window_menu
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
LAUNCH = LOCK['HELPERS']['launch']
READ = LOCK['HELPERS']['read']
MIME = 'text/plain;charset=utf-8'
UPLOADED = '浏览器 → 桌面\nManual clipboard'
NATIVE = 'Text copied from Notes'
TEXT_LIMIT = 256 * 1024
LONG_TEXT = ''.join(f'\tprint("中文\\\\🙂") # {line:06d}\n' for line in range(8192))


class Viewer:
    def __init__(self, page, run, session, control):
        self.page = page
        self.run = run
        self.session = session
        self.control = control
        self.base = session['remote']['url'].rstrip('/')
        self.leases = []
        self.errors = []
        self.panel = page.locator('#clipboard-panel')
        self.field = page.locator('#clipboard-text')
        self.status = page.locator('#clipboard-status')
        self.button = page.locator('#clipboard-open')
        page.on('websocket', self.socket_opened)
        page.on('pageerror', lambda error: self.errors.append(str(error)))

    def socket_opened(self, socket):
        leases = parse_qs(urlsplit(socket.url).query).get('lease')
        if leases:
            self.leases.append(leases[0])

    def owner(self):
        return self.control.request('remote_input_status')['remote_input']

    def ready(self):
        self.page.wait_for_selector('body[data-state=connected] canvas', timeout=15000)
        assert self.leases
        return wait(lambda: self.owner()['phase'] == 'active' and
                    self.owner()['browser_lease'] == self.leases[-1], 'real browser lease')

    def post(self, sequence, operation='receive', text=None, lease=None, origin=None, client=None, html=None):
        response = (client or self.page.request).post(self.base+'/clipboard', data=dict(
            lease=lease or self.leases[-1], sequence=sequence, operation=operation, text=text, html=html),
            headers={'Origin': origin or self.base})
        return response.status, response.json()

    def generation(self):
        return self.control.request('metrics')['clipboard_generation']

    def window(self, name):
        return wait(lambda: next((w for w in self.control.state()['state']['windows']
                                 if name in (w['app_id'],w['title']) and w['visible'] and w['buffer']), None),
                    'visible window '+name)

    def click_window(self, name, x, y):
        window = self.window(name)
        state = self.control.state()['state']
        output = state['outputs'][0]
        scale = output['scale']
        offset = window['geometry_offset']
        canvas = self.page.locator('canvas')
        box = canvas.bounding_box()
        width, height = canvas.evaluate('c => [c.width, c.height]')
        self.page.mouse.click(box['x'] + (window['x']-offset['x']+x)*scale*box['width']/width,
                              box['y'] + (window['y']-offset['y']+y)*scale*box['height']/height)

    def focus_window(self, name):
        window = self.window(name)
        self.page.locator('canvas').focus()
        if window['active']:
            return

        def dock_key(*args):
            if args == ('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L'):
                self.page.keyboard.press('Meta+F6')
                return
            action, key = args
            assert action == 'key'
            self.page.keyboard.press({'Right':'ArrowRight', 'Down':'ArrowDown', 'Return':'Enter'}[key])

        activate_window_menu(self.control, self.run, window['id'], dock_key)

    def close_panel(self):
        self.panel.get_by_role('button', name='关闭').click()
        expect(self.panel).to_be_hidden()
        expect(self.field).to_have_value('')

    def send_text(self, text, message='已发送'):
        self.button.click()
        self.field.fill(text)
        self.panel.locator('#clipboard-send').click()
        expect(self.status).to_contain_text(message)

    def receive_text(self, message='已读取'):
        self.button.click()
        self.panel.locator('#clipboard-receive').click()
        expect(self.status).to_contain_text(message)
        return self.field.input_value()


def check_long_panel(desk):
    page = desk.page
    limit = desk.panel.locator('#clipboard-limit')
    send = desk.panel.locator('#clipboard-send')

    def paste(text, html=''):
        # Supply CRLF directly. Browser and system clipboards may normalize
        # line endings before the paste event reaches the viewer.
        desk.field.evaluate('''(field, [text, html]) => {
            field.select();
            const data = new DataTransfer();
            data.setData('text/plain', text);
            if (html) data.setData('text/html', html);
            field.dispatchEvent(new ClipboardEvent('paste', {clipboardData:data, cancelable:true}));
        }''', [text, html])

    desk.button.click()
    viewport = page.viewport_size
    page.set_viewport_size({'width':390, 'height':740})
    expect(desk.panel).to_have_accessible_name('剪贴板')
    expect(desk.field).to_have_accessible_name('文本')
    paste('中文', '<b>中文</b>')
    expect(limit).to_have_text('19 / 3072 字节（含格式）')
    paste('中文', 'x'*3072)
    expect(desk.status).to_contain_text('格式超出限额')
    expect(limit).to_have_text(f'6 / {TEXT_LIMIT} 字节')
    expect(send).to_be_enabled()
    text = ('中' * 169 + '\t"\\\r\n') * (TEXT_LIMIT // 512)
    paste(text + 'x')
    expect(limit).to_have_text(f'{TEXT_LIMIT+1} / {TEXT_LIMIT} 字节')
    expect(desk.status).to_have_text(f'文本超出 {TEXT_LIMIT} 字节限额。')
    expect(desk.field).to_have_accessible_description(f'{TEXT_LIMIT+1} / {TEXT_LIMIT} 字节')
    expect(desk.field).to_have_attribute('aria-invalid', 'true')
    expect(send).to_be_disabled()
    paste(text)
    expect(limit).to_have_text(f'{TEXT_LIMIT} / {TEXT_LIMIT} 字节')
    expect(desk.status).to_be_empty()
    expect(desk.field).to_have_attribute('aria-invalid', 'false')
    layout = clipboard_action_layout(desk.panel)
    assert not layout['horizontalOverflow'] and all(action['hit'] for action in layout['actions'])
    send.click()
    expect(desk.status).to_contain_text('已发送')
    desk.panel.locator('#clipboard-receive').click()
    expect(desk.status).to_contain_text('已读取')
    expect(limit).to_have_text(f'{TEXT_LIMIT} / {TEXT_LIMIT} 字节')
    assert desk.field.input_value() == text.replace('\r\n', '\n')
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_have_text('已复制到本机。')
    assert page.evaluate('navigator.clipboard.readText()') == text
    desk.field.fill('edited')
    expect(limit).to_have_text(f'6 / {TEXT_LIMIT} 字节')
    desk.close_panel()
    page.set_viewport_size(viewport)


def paste_on_private_display(browser, text):
    if not browser.display_lease or browser.env['DISPLAY'] != f':{browser.display_lease.number}':
        raise RuntimeError('No private browser display')
    argv = ['xclip', '-display', browser.env['DISPLAY'], '-selection', 'clipboard', '-target', 'UTF8_STRING']
    payload = text.encode()
    writer = subprocess.Popen([*argv, '-in', '-quiet'], env=browser.env, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    browser.children.append(writer)
    with writer.stdin:
        writer.stdin.write(payload)
    wait(lambda: subprocess.run([*argv, '-out'], env=browser.env, capture_output=True, timeout=5).stdout == payload,
         'private X11 clipboard has the complete UTF-8 draft')
    browser.page.keyboard.press('Control+v')


def check_paged_draft(desk, text):
    previous = desk.panel.locator('#clipboard-previous')
    following = desk.panel.locator('#clipboard-next')
    position = desk.panel.locator('#clipboard-page-position')
    expect(following).to_be_disabled()
    expect(previous).to_be_enabled()
    expect(position).to_be_visible()
    total = (text.count('\n') + 4095) // 4096
    tail = desk.field.input_value()
    assert tail.count('\n') == 4096 and text.endswith(tail)
    assert desk.field.evaluate('e => e.selectionStart === e.value.length && e.selectionEnd === e.value.length')
    parts = [tail]
    # Use the real page controls without moving keyboard focus off the
    # editor between the over-limit paste and Backspace or Select All.
    for number in range(total, 0, -1):
        assert position.evaluate(r'el => el.textContent.match(/\d+/g).map(Number)') == [number, total]
        if number > 1:
            previous.evaluate('button => button.click()')
            parts.append(desk.field.input_value())
    expect(previous).to_be_disabled()
    assert ''.join(reversed(parts)) == text
    assert all(part.count('\n') <= 4096 for part in parts)
    for part in reversed(parts[:-1]):
        following.evaluate('button => button.click()')
        assert desk.field.input_value() == part
    expect(following).to_be_disabled()
    expect(desk.field).to_be_focused()
    assert desk.field.evaluate('e => e.selectionStart === e.value.length && e.selectionEnd === e.value.length')


def check_long_edits(desk, browser, fixture, language, record):
    page = desk.page
    lease = desk.leases[-1]
    chinese = '汉\n' * (TEXT_LIMIT // 4)
    digits = '12\n' * (TEXT_LIMIT // 3) + '!'
    chromium = browser.browser.browser_type.name == 'chromium'
    # Distinguish consecutive pages even at 131072 line breaks.
    dense = ''.join((letter + '\n') * 4096 for letter in 'abcdefghijklmnopqrstuvwxyz012345')
    send = desk.panel.locator('#clipboard-send')
    units = 'bytes' if language == 'en' else '字节'
    requests = []

    def track(request):
        if urlsplit(request.url).path == '/clipboard':
            requests.append(request)

    def connected():
        state, reason = page.evaluate('() => [document.body.dataset.state, document.body.dataset.healthReason]')
        assert state == 'connected', (state, reason)
        assert desk.leases == [lease] and desk.owner()['browser_lease'] == lease

    def check_draft(draft):
        paged = chromium and draft.count('\n') >= 32768
        expect(desk.panel.locator('#clipboard-pages')).to_be_visible(visible=paged)
        if paged:
            check_paged_draft(desk, draft)
        else:
            connected()
            assert desk.field.input_value() == draft, (len(desk.field.input_value()), len(draft))

    page.on('request', track)
    cases = [('fill', chinese), ('paste-edit', chinese), ('paste', chinese), ('paste-replace', digits),
             ('dense-replace', dense)]
    for index, (method, text) in enumerate(cases):
        # Exercise Chromium's non-paged multiline insertText path as well
        # as the denser drafts pasted from the private X11 clipboard.
        if method == 'fill' and chromium:
            text = ('汉' * 85 + '\n') * (TEXT_LIMIT // 256)
        excess = 'xx' if method == 'dense-replace' else 'x'
        generation = desk.generation()
        previous = fixture.command('sync')['offer_generation']
        if not desk.button.is_visible():
            page.locator('#more-options').click()
        desk.button.click()
        expect(desk.field).to_be_focused()
        if method == 'fill':
            desk.field.fill('abc')
            desk.field.evaluate('e => e.setSelectionRange(1, 2)')
            paste_on_private_display(browser, '中文')
            assert desk.field.input_value() == 'a中文c'
            page.keyboard.press('Control+z')
            assert desk.field.input_value() == 'abc'
            if chromium:
                desk.field.evaluate('''field => {
                    let count = 0;
                    const input = () => count++;
                    field.addEventListener('input', input);
                    window.finishCountingEdits = () => {
                        field.removeEventListener('input', input);
                        return count;
                    };
                }''')
            desk.field.fill(text + 'x')
        else:
            paste_on_private_display(browser, text if method == 'paste' else text + excess)
        if method != 'paste':
            connected()
            expect(desk.panel.locator('#clipboard-limit')).to_have_text(
                f'{TEXT_LIMIT + len(excess)} / {TEXT_LIMIT} {units}')
            expect(send).to_be_disabled()
            assert desk.field.evaluate('e => e.selectionStart === e.value.length && e.selectionEnd === e.value.length')
            check_draft(text + excess)
            assert len(requests) == index and desk.generation() == generation
            if method == 'paste-edit' and chromium:
                page.keyboard.press('Control+a')
                desk.field.evaluate('e => e.setSelectionRange(e.value.length - 1, e.value.length)')
            if method == 'fill':
                desk.field.fill(text)
            elif method in ('paste-replace', 'dense-replace'):
                page.keyboard.press('Control+a')
                paste_on_private_display(browser, text)
            else:
                page.keyboard.press('Backspace')
        connected()
        expect(desk.panel.locator('#clipboard-limit')).to_have_text(f'{TEXT_LIMIT} / {TEXT_LIMIT} {units}')
        expect(send).to_be_enabled()
        check_draft(text)
        if method == 'fill' and chromium:
            # A single native insertText used to dispatch thousands of input
            # events, blocking frame receipts even before pressing Send.
            assert page.evaluate('finishCountingEdits()') <= 2
            expect(desk.field).to_be_focused()
            page.keyboard.press('Control+z')
            check_draft(text + excess)
            expect(send).to_be_disabled()
            page.keyboard.press('Control+a')
            replacement = '测' + text[1:]
            paste_on_private_display(browser, replacement)
            check_draft(replacement)
            # The final Wayland read must verify the bulk insert itself.
            desk.field.fill(text)
            check_draft(text)
            expect(send).to_be_enabled()
        if method == 'paste' and chromium:
            page.keyboard.press('Control+a')
            page.keyboard.press('Control+c')
            copied = subprocess.check_output(['xclip', '-selection', 'clipboard', '-out', '-target', 'UTF8_STRING'],
                                             env=browser.env, timeout=5)
            assert copied == text.encode()
            page.keyboard.press('Backspace')
            expect(send).to_be_disabled()
            expect(desk.field).to_have_value('')
            page.keyboard.press('Control+z')
            check_draft(text)
        assert len(requests) == index and desk.generation() == generation
        with page.expect_response(lambda r: urlsplit(r.url).path == '/clipboard') as response:
            send.click()
        assert response.value.ok
        expect(desk.status).to_contain_text('Sent.' if language == 'en' else '已发送')
        expect(desk.field).to_have_value('')
        fixture.wait(lambda v: v['offer_generation'] > previous and MIME in v['mimes'], 'new Wayland text offer')
        destination = desk.run / f'{method}.txt'
        fixture.command('receive', MIME, destination, '0')
        fixture.wait(lambda v: v['receive']['eof'], 'Wayland read completes')
        assert destination.read_bytes() == text.encode()
        assert len(requests) == index + 1 and desk.generation() == generation + 1
        page.keyboard.press('Escape')
        expect(desk.panel).to_be_hidden()
        if method == 'paste' and chromium:
            desk.button.click()
            page.keyboard.press('Control+z')
            expect(desk.field).to_have_value('')
            expect(send).to_be_disabled()
            page.keyboard.press('Escape')
        connected()
        record(f'{language} {method} keeps the original connection and sends 256 KiB to Wayland exactly once')
    assert not desk.errors


def running_digest(session):
    digest = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
    assert digest == session['compositor_build']['sha256']
    return digest


def long_edit_session(root, playwright, record, *, session_root, profile, launch, firefox):
    client = build_client(root/'fixture')
    flags = ['--profile', profile, '--headless', '--with-virtual-dual-output', '--virtual-secondary-scale', '1',
             '--with-remote-file-upload', '--with-remote-clipboard-send']
    builds = set()
    for language in ('en', 'zh-CN'):
        home, run = root/language/'home', root/language/'session'
        home.mkdir(parents=True)
        with launch(run, home, None, remote=True, demo=False, extra_args=flags, session_root=session_root) as (_, session), \
                ControlClient(session['runtime']) as control, closing(BrowserFixture(
                    run, playwright, size=(1366, 820), firefox=firefox is not None, firefox_executable=firefox)) as browser:
            desk = Viewer(browser.page, run, session, control)
            link = urlsplit((run/'remote-url').read_text().strip())
            desk.page.goto(link._replace(query='&'.join(filter(None, (link.query, 'lang=' + language)))).geturl())
            desk.ready()
            browser.focus()
            expect(desk.page.locator('html')).to_have_attribute('lang', language)
            assert len(control.state()['state']['outputs']) == 2
            with SelectionFixture(client, session, run) as fixture:
                desk.focus_window('org.luma.SelectionProtocol')
                fixture.wait(lambda v: v.get('keyboard_focus'), 'Wayland recipient has keyboard focus')
                check_long_edits(desk, browser, fixture, language, record)
            builds.add((running_digest(session), browser.browser.version))
    assert len(builds) == 1
    return builds.pop()


def default_session(root, playwright, record, *, session_root=ROOT, profile='debug', launch=LAUNCH):
    home, run = root/'home', root/'session'
    home.mkdir(parents=True)
    with launch(run, home, None, remote=True, extra_args=['--profile', profile],
                session_root=session_root) as (_, session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright)
        try:
            desk = Viewer(browser.page, run, session, control)
            desk.page.goto((run/'remote-url').read_text().strip())
            desk.ready()
            expect(desk.button).to_be_disabled()
            for direction in ('send', 'receive'):
                expect(desk.page.locator('#clipboard-quick-' + direction)).to_be_hidden()
            assert desk.page.request.get(desk.base+'/session').json()['clipboard'] is None
            assert desk.post(1, 'send', 'fixture') == (403, {'error':'clipboard_disabled'})
            response = desk.page.request.post(desk.base+'/clipboard/png', headers={'Origin': desk.base})
            assert (response.status, response.json()) == (403, {'error':'clipboard_disabled'})
            assert not desk.errors
            record('default browser toolbar and HTTP route keep text transfer disabled')
        finally:
            browser.close()


def exercise(desk, browser, playwright, commands, fixture_binary, record, *, check_one_shot):
    page, run, control = desk.page, desk.run, desk.control
    browser.focus()
    desk.ready()
    expect(desk.button).to_be_enabled()
    assert page.request.get(desk.base+'/session').json()['clipboard'] == {
        'max_bytes':TEXT_LIMIT, 'send':True, 'receive':True, 'html_max_bytes':3072, 'html_send':True, 'html_receive':True,
        'png_max_bytes':4194304
    }
    anonymous = playwright.request.new_context()
    try:
        assert desk.post(1, client=anonymous) == (403, {'error':'authentication'})
    finally:
        anonymous.dispose()
    assert desk.post(1, origin='http://localhost:1') == (403, {'error':'origin'})
    assert desk.post(0) == (400, {'error':'sequence'})
    assert len(LONG_TEXT.encode()) == TEXT_LIMIT
    assert desk.post(1, 'send', LONG_TEXT + 'x') == (413, {'error':'clipboard_text_size'})
    assert desk.post(1, 'send', '\0') == (400, {'error':'clipboard_text'})
    assert desk.post(1, 'send', 'plain', html='x'*3072) == (400, {'error':'clipboard_text'})
    assert desk.post(1, 'send', 'plain', html=['text/html']) == (400, {'error':'clipboard_text'})
    direct = control.request('remote_clipboard', operation='receive', **{
        k:desk.owner()[k] for k in ('source_epoch','owner_generation','lease_generation','browser_lease')})
    assert direct['status'] == 'rejected' and direct['reason'] == 'remote_owner_mismatch', direct
    record('clipboard capability requires consent, same origin, authenticated browser lease and validated text')

    def notes():
        text = run/'input.txt'
        return text.read_text() if text.exists() else ''

    def focus_notes():
        desk.focus_window('org.luma.Probe')
        desk.click_window('org.luma.Probe', 100, 180)
        wait(lambda: READ(run/'qt-ime.json').get('focused'), 'Notes text editor focus')

    def output_reply(response):
        return response.request.method == 'POST' and urlsplit(response.url).path == '/output'

    resize = page.locator('#resize')
    viewport = page.viewport_size
    if not resize.is_checked():
        with page.expect_response(output_reply) as pending:
            resize.check()
        assert pending.value.ok
    desk.ready()
    old_lease = desk.leases[-1]
    initial_width = control.state()['state']['outputs'][0]['physical_width']
    generation = desk.generation()
    desk.button.click()
    desk.field.fill(UPLOADED)
    with page.expect_response(output_reply) as pending:
        page.set_viewport_size({'width':1120, 'height':850})
    assert pending.value.ok
    desk.ready()
    assert control.state()['state']['outputs'][0]['physical_width'] < initial_width
    assert desk.leases[-1] == old_lease
    expect(desk.panel).to_be_visible()
    expect(desk.field).to_be_focused()
    expect(desk.field).to_have_value(UPLOADED)
    assert desk.generation() == generation
    desk.panel.locator('#clipboard-send').click()
    expect(desk.status).to_contain_text('已发送')
    assert desk.generation() > generation
    record('a clipboard draft survives actual output resizing and sends only on explicit confirmation')
    expect(desk.field).to_have_value('')
    desk.close_panel()
    assert not notes()
    focus_notes()
    page.keyboard.press('Control+v')
    try:
        wait(lambda: notes() == UPLOADED, 'real Wayland Notes pastes UTF-8 text from browser')
    except AssertionError:
        page.screenshot(path=str(run/'clipboard-paste-failure.png'))
        print('paste diagnostics', page.evaluate('document.activeElement.tagName'),
              repr(notes()), desk.generation(), flush=True)
        raise
    record('browser send publishes the text without typing and Wayland Notes can explicitly paste it')

    focus_notes()
    page.keyboard.press('Control+a')
    for character in NATIVE:
        page.keyboard.press(character)
    wait(lambda: notes() == NATIVE, 'replacement native text entered via RFB')
    before = desk.generation()
    page.keyboard.press('Control+a')
    page.keyboard.press('Control+c')
    wait(lambda: desk.generation() > before, 'ordinary application Ctrl+C')
    read_clipboard_with_keyboard(page, NATIVE)
    desk.close_panel()
    record('the keyboard can go directly from reading the remote clipboard to the copy action')
    # Gate the browser's two fetches without pausing a Playwright route that a
    # newer output negotiation can cancel. Both endpoints still run normally.
    page.evaluate('''() => {
      const fetchNormally = window.fetch;
      let signalResize, releaseOutput;
      const resizing = new Promise(resolve => { signalResize = resolve; });
      const resume = new Promise(resolve => { releaseOutput = resolve; });
      window.finishClipboardResize = () => {
        window.fetch = fetchNormally;
        releaseOutput();
      };
      window.fetch = async (path, options) => {
        if (path === '/clipboard') {
          const response = await fetchNormally(path, options);
          await resizing;
          return response;
        }
        if (path === '/output' && options?.method === 'POST') {
          signalResize();
          await resume;
        }
        return fetchNormally(path, options);
      };
    }''')
    desk.button.click()
    desk.panel.locator('#clipboard-receive').click()
    expect(desk.status).to_have_text('正在传输…')
    page.set_viewport_size(viewport)
    expect(desk.field).to_have_value(NATIVE)
    expect(page.locator('body')).to_have_attribute('data-state', 'resizing')
    expect(desk.panel.locator('#clipboard-send')).to_be_disabled()
    expect(desk.panel.locator('#clipboard-receive')).to_be_disabled()
    with page.expect_response(lambda reply: output_reply(reply) and reply.ok):
        page.evaluate('window.finishClipboardResize()')
    desk.ready()
    expect(desk.field).to_have_value(NATIVE)
    expect(desk.field).to_be_focused()
    expect(desk.panel.locator('#clipboard-receive')).to_be_enabled()
    assert desk.leases[-1] == old_lease
    record('a real downstream clipboard reply arriving during a resize stays in the same open panel')
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=desk.base)
    assert page.evaluate('navigator.clipboard.readText()') == ''
    expect(desk.panel.locator('#clipboard-limit')).to_contain_text('含格式')
    page.screenshot(path=str(run/'rich-clipboard.png'))
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_have_text('已复制到本机，保留格式。')
    assert page.evaluate('navigator.clipboard.readText()') == NATIVE
    markup = page.evaluate('''async () => {
        const [item] = await navigator.clipboard.read();
        return (await item.getType('text/html')).text();
    }''')
    assert NATIVE in markup
    page.screenshot(path=str(run/'clipboard-panel.png'))
    desk.close_panel()
    with page.expect_response(output_reply) as pending:
        resize.uncheck()
    assert pending.value.ok
    desk.ready()
    assert NATIVE not in json.dumps(control.state())
    record('Wayland Notes rich text is read on request and only an explicit Copy writes both browser system formats')

    quick_status = page.locator('#clipboard-quick-status')
    quick_send = page.locator('#clipboard-quick-send')
    quick_receive = page.locator('#clipboard-quick-receive')
    canvas = page.locator('canvas')
    focus_notes()
    page.keyboard.press('Control+End')
    incoming = '手动粘贴🙂'
    page.evaluate('text => navigator.clipboard.writeText(text)', incoming)
    before = desk.generation()
    # Simulate a slow link beyond the original 3.5 s timeout. Keep the
    # viewer's real abort signal and count every attempted delivery.
    page.evaluate('''() => {
        const original = window.fetch;
        window.quickSends = 0;
        window.fetch = async (path, options) => {
            if (path === '/clipboard') {
                window.quickSends++;
                await new Promise(resolve => setTimeout(resolve, 4000));
            }
            return original(path, options);
        };
        window.restoreFetch = () => { window.fetch = original; return window.quickSends; };
    }''')
    page.keyboard.down('Control')
    page.keyboard.down('Alt')
    page.keyboard.down('Shift')
    page.keyboard.down('KeyV')
    expect(quick_status).to_contain_text('已发送', timeout=13000)
    page.keyboard.up('Shift')
    page.keyboard.up('Alt')
    page.keyboard.down('KeyV')  # held repeat after releasing two modifiers
    page.keyboard.up('KeyV')
    assert page.evaluate('restoreFetch()') == 1
    assert desk.generation() > before and notes() == NATIVE
    expect(canvas).to_be_focused()
    page.keyboard.press('v')
    page.keyboard.up('Control')
    pasted = NATIVE + incoming
    wait(lambda: notes() == pasted, 'one ordinary paste after the shortcut stages plain text')
    record('without text input support the shortcut only stages text, then Ctrl+V pastes once in Notes')

    before = desk.generation()
    page.keyboard.press('Control+a')
    page.keyboard.press('Control+c')
    wait(lambda: desk.generation() > before, 'new selection from Notes')
    assert page.evaluate('navigator.clipboard.readText()') == incoming
    page.set_viewport_size({'width': 390, 'height': 650})
    quick_receive.click()
    expect(quick_status).to_contain_text('已复制')
    assert page.evaluate('navigator.clipboard.readText()') == pasted
    assert page.evaluate('async () => (await navigator.clipboard.read())[0].types') == ['text/plain']
    page.set_viewport_size(viewport)
    record('ordinary Ctrl+C stays remote until the 390 px viewer button copies only plain text to Chromium')

    # Delay an actual browser read until focus has moved away and back.
    page.evaluate("""() => {
        const clipboard = navigator.clipboard;
        const read = clipboard.readText;
        clipboard.readText = async () => {
            const text = await read.call(clipboard);
            return new Promise(resolve => {
                window.finishQuickRead = () => { clipboard.readText = read; resolve(text); };
            });
        };
    }""")
    before = desk.generation()
    quick_send.click()
    page.wait_for_function('() => !!window.finishQuickRead')
    desk.button.focus()
    canvas.focus()
    page.evaluate('window.finishQuickRead()')
    page.evaluate('() => navigator.clipboard.writeText("local")')
    page.keyboard.press('Meta+Alt+Shift+KeyC')
    expect(quick_status).to_contain_text('已复制')
    assert page.evaluate('navigator.clipboard.readText()') == pasted
    assert desk.generation() == before and notes() == pasted
    record('refocusing cannot resume a pending send and a fresh Command shortcut can receive the remote text')

    for replace_lease in (False, True):
        desk.button.click()
        desk.field.fill(NATIVE)
        page.evaluate('''() => {
          const clipboard = navigator.clipboard;
          const write = clipboard.writeText;
          let finish;
          const completing = new Promise(resolve => { finish = resolve; });
          window.oldCopyWritten = false;
          window.finishOldCopy = () => { clipboard.writeText = write; finish(); };
          clipboard.writeText = async text => {
            await write.call(clipboard, text);
            window.oldCopyWritten = true;
            await completing;
          };
        }''')
        desk.panel.locator('#clipboard-copy').click()
        page.wait_for_function('() => window.oldCopyWritten === true')
        if replace_lease:
            previous = desk.leases[-1]
            reply = page.request.post(desk.base+'/disconnect', data={'lease':previous}, headers={'Origin':desk.base})
            assert reply.status == 202
            expect(desk.panel).to_be_hidden()
            wait(lambda: desk.owner()['phase'] == 'fenced', 'old clipboard connection retired')
            page.locator('#reconnect').click()
            desk.ready()
            assert desk.leases[-1] != previous
        else:
            desk.close_panel()
        desk.button.click()
        desk.field.fill(NATIVE)
        page.evaluate('''async () => {
          window.finishOldCopy();
          await new Promise(resolve => setTimeout(resolve, 0));
        }''')
        assert desk.status.text_content() == '', 'old copy updated the new clipboard dialog'
        expect(desk.field).to_have_value(NATIVE)
        desk.close_panel()
    record('completed local clipboard writes cannot update replacement dialogs or a new lease')

    check_long_panel(desk)
    record('390 px clipboard panel preserves 256 KiB CRLF text, drops excessive HTML and blocks oversize sends')

    with SelectionFixture(fixture_binary, desk.session, run) as fixture:
        rich_text = '中文加粗'
        markup = '<strong>中文加粗</strong>'

        def paste_rich():
            page.evaluate('''([text, markup]) => navigator.clipboard.write([new ClipboardItem({
                'text/plain': new Blob([text], {type:'text/plain'}),
                'text/html': new Blob([markup], {type:'text/html'}),
            })])''', [rich_text, markup])
            desk.button.click()
            page.keyboard.press('Control+v')
            expect(desk.field).to_have_value(rich_text)
            expect(desk.panel.locator('#clipboard-limit')).to_contain_text('含格式')

        def send_open_dialog():
            desk.panel.locator('#clipboard-send').click()
            expect(desk.status).to_contain_text('已发送')
            desk.close_panel()

        def selection_data(mime, name):
            destination = run / name
            fixture.command('receive', mime, destination, '0')
            fixture.wait(lambda value: value['receive']['eof'], 'selection data received')
            return destination.read_bytes()

        desk.focus_window('org.luma.SelectionProtocol')
        paste_rich()
        send_open_dialog()
        fixture.wait(lambda value: {MIME, 'text/html'} <= set(value['mimes']), 'Wayland sees both clipboard formats')
        assert selection_data(MIME, 'rich-fallback.txt').decode() == rich_text
        assert markup in selection_data('text/html', 'rich-clipboard.html').decode()
        record('a real Chromium system paste sends HTML formatting and the plain UTF-8 fallback to Wayland')

        paste_rich()
        desk.field.fill('edited plain text')
        expect(desk.panel.locator('#clipboard-limit')).not_to_contain_text('含格式')
        send_open_dialog()
        fixture.wait(lambda value: MIME in value['mimes'] and 'text/html' not in value['mimes'],
                     'editing the draft revokes its old formatting')
        assert selection_data(MIME, 'edited-plain.txt') == b'edited plain text'
        record('editing formatted clipboard text sends only the updated plain-text representation')

        def offer(text, *markers, key='Shift'):
            desk.focus_window('org.luma.SelectionProtocol')
            focused = fixture.wait(lambda v:v if v.get('keyboard_focus') else None,
                                   'focused Wayland foreground clipboard owner')
            page.keyboard.press(key)
            fixture.wait(lambda v:v.get('input_serial') not in (0, focused['input_serial']),
                         'fresh RFB input serial for clipboard owner')
            item = run/'wayland-source.txt'
            item.write_bytes(text.encode())
            before = desk.generation()
            fixture.command('offer', MIME, item, *markers)
            wait(lambda: desk.generation() > before, 'published Wayland clipboard selection')
            fixture.command('sync')

        def offer_long(text):
            offer(text)
            # The desktop first probes ordinary text for its smaller local
            # snapshot. Wait for that pipe to close before asking for a live read.
            generation = fixture.state()['source']['generation']
            fixture.wait(lambda v: any(job['source_generation'] == generation and not job['active']
                                       for job in v['send']['transfers']), 'snapshot probe finished')

        offer('sensitive fixture', 'x-kde-passwordManagerHint')
        assert desk.receive_text('没有可传输') == ''
        desk.close_panel()
        focus_notes()
        page.keyboard.press('Control+a')
        page.keyboard.press('Control+v')
        wait(lambda: notes() == 'sensitive fixture', 'sensitive clipboard still pastes locally')

        desk.focus_window('org.luma.SelectionProtocol')
        page.evaluate('text => navigator.clipboard.writeText(text)', LONG_TEXT)
        previous = fixture.command('sync')['offer_generation']
        desk.button.click()
        page.keyboard.press('Control+v')
        assert desk.field.input_value() == LONG_TEXT
        send_open_dialog()
        fixture.wait(lambda v: v['offer_generation'] > previous and MIME in v['mimes'], 'new long text offer')
        assert selection_data(MIME, 'long-text.txt') == LONG_TEXT.encode()
        native = LONG_TEXT[::-1]
        offer_long(native)
        assert desk.receive_text() == native
        desk.panel.locator('#clipboard-copy').click()
        expect(desk.status).to_contain_text('已复制到本机')
        assert page.evaluate('navigator.clipboard.readText()') == native
        desk.close_panel()
        record('the real Chromium clipboard exchanges 256 KiB of UTF-8 code with Wayland byte for byte')

        quick_send.click()
        expect(quick_status).to_contain_text('已发送')
        assert selection_data(MIME, 'quick.txt') == native.encode()
        offer_long(LONG_TEXT)
        quick_receive.click()
        expect(quick_status).to_contain_text('已复制')
        assert page.evaluate('navigator.clipboard.readText()') == LONG_TEXT
        offer_long(LONG_TEXT + 'x')
        quick_receive.click()
        expect(quick_status).to_contain_text('文本超出')
        assert page.evaluate('navigator.clipboard.readText()') == LONG_TEXT
        record('quick transfers share the 256 KiB limit and leave the local clipboard intact on overflow')
        assert desk.receive_text('文本超出') == ''
        desk.close_panel()
        dense = '汉\n' * (TEXT_LIMIT // 4)
        offer_long(dense)
        desk.receive_text()
        viewport = page.viewport_size
        page.set_viewport_size({'width':390, 'height':740})
        for button in ('previous', 'next'):
            action = desk.panel.locator('#clipboard-' + button)
            expect(action).to_be_in_viewport()
            action.click()
        check_paged_draft(desk, dense)
        desk.panel.locator('#clipboard-copy').click()
        expect(desk.status).to_contain_text('已复制到本机')
        assert page.evaluate('navigator.clipboard.readText()') == dense
        desk.close_panel()
        page.set_viewport_size(viewport)
        record('the 390 px panel pages a dense Wayland draft and copies the full selection')
        offer(' \n\t')
        assert desk.receive_text() == ' \n\t'
        desk.close_panel()
        record('sensitive offers remain session-local, oversized offers fail and whitespace transfers byte for byte')

        paste_rich()
        send_open_dialog()
        fixture.wait(lambda v: {MIME, 'text/html'} <= set(v['mimes']), 'fixture receives rich browser clipboard offer')
        fixture.command('hold-offer')
        before = desk.generation()
        desk.focus_window('org.luma.SelectionProtocol')
        page.keyboard.press('Meta+l')
        wait(lambda: (commands/'locked').exists(), 'session lock confirmed')
        wait(lambda: desk.generation() > before, 'lock withdraws imported clipboard')
        (commands/'draw').touch()
        wait(lambda: (commands/'painted').exists() and (commands/'keyboard').exists(),
             'locker paints and receives keyboard focus')
        before = desk.generation()
        quick_send.click()
        expect(quick_status).to_contain_text('已锁定')
        assert desk.generation() == before
        assert desk.receive_text('桌面已锁定') == ''
        desk.close_panel()
        page.evaluate('text => navigator.clipboard.writeText(text)', LONG_TEXT)
        desk.button.click()
        expect(desk.field).to_be_focused()
        page.keyboard.press('Control+v')
        assert desk.field.input_value() == LONG_TEXT
        desk.panel.locator('#clipboard-send').click()
        expect(desk.status).to_contain_text('桌面已锁定')
        desk.close_panel()
        page.locator('canvas').focus()
        page.keyboard.press('a')
        page.keyboard.press('Enter')
        wait(lambda: (commands/'unlocked').exists(), 'locker confirms unlock')
        wait(lambda: control.request('metrics')['session_lock']=='unlocked', 'desktop resumes')
        assert desk.receive_text('没有可传输') == ''
        desk.close_panel()
        desk.focus_window('org.luma.SelectionProtocol')
        for mime, name in ((MIME, 'stale-offer.txt'), ('text/html', 'stale-offer.html')):
            stale = run/name
            fixture.command('receive-held', mime, stale, '0')
            fixture.wait(lambda v: v['receive']['eof'], 'stale Wayland offer completes without data')
            assert stale.read_bytes() == b''
        record('lock blocks both transfer directions and revokes the live and previously retained imported offer')

        max_text = '中文' * 512
        assert desk.post(100, 'send', max_text) == (200, {})
        assert desk.post(100) == (409, {'error':'stale_clipboard_request'})
        assert desk.post(101) == (200, {'text':max_text})
        assert desk.post(102, 'send', '\n' * 3072) == (200, {})
        assert desk.post(103) == (200, {'text':'\n' * 3072})
        record('3 KiB of UTF-8 and JSON-escaped text fit the control channel, and replay is rejected')

        assert desk.post(104, 'send', '汉' * 1025) == (200, {})
        assert desk.post(105) == (200, {'text':'汉' * 1025})
        escaped = '\r\n' * (TEXT_LIMIT // 2)
        previous = fixture.command('sync')['offer_generation']
        assert desk.post(106, 'send', escaped) == (200, {})
        assert desk.post(107) == (200, {'text':escaped})
        assert desk.post(108, 'send', escaped + 'x') == (413, {'error':'clipboard_text_size'})
        fixture.wait(lambda v: v['offer_generation'] > previous and MIME in v['mimes'], 'CRLF offer')
        assert selection_data(MIME, 'long-crlf.txt') == escaped.encode()
        record('1025 Chinese characters and fully escaped 256 KiB CRLF text survive transport and rejected replacement')

        # A paused Wayland receiver can drain its existing pipe after revocation,
        # but the compositor must stop producing new bytes for it.
        paused = run/'disconnected.txt'
        capacity = fixture.command('receive', MIME, paused, '1', 'page')['receive']['pipe_capacity']
        fixture.command('sync')
        former = desk.leases[-1]
        before = desk.generation()
        page.locator('#disconnect').click()
        wait(lambda: desk.owner()['phase'] == 'fenced', 'gateway retires browser lease')
        wait(lambda: desk.generation() > before, 'disconnect withdraws imported text')
        fixture.command('read')
        fixture.wait(lambda v: v['receive']['eof'], 'revoked long offer stops writing')
        partial = paused.read_bytes()
        assert 0 < len(partial) <= capacity < TEXT_LIMIT and escaped.encode().startswith(partial)
        page.locator('#reconnect').click()
        desk.ready()
        assert desk.leases[-1] != former
        assert desk.post(109, lease=former) == (409, {'error':'stale_connection'})
        assert desk.post(110, 'send', LONG_TEXT, lease=former) == (409, {'error':'stale_connection'})
        assert desk.receive_text('没有可传输') == ''
        desk.close_panel()
        desk.send_text('new lease owns this')
        desk.close_panel()
        fixture.wait(lambda v: MIME in v.get('mimes', []), 'new lease Clipboard offer')
        record('disconnect cancels a blocked long write, rejects stale sends and leaves the new lease empty')

        offer('native clipboard survives reconnect')
        page.locator('#disconnect').click()
        wait(lambda: desk.owner()['phase'] == 'fenced', 'native selection owner session fenced')
        page.locator('#reconnect').click()
        desk.ready()
        assert desk.receive_text('没有可传输') == ''
        desk.close_panel()
        focus_notes()
        page.keyboard.press('Control+a')
        page.keyboard.press('Control+v')
        wait(lambda: notes() == 'native clipboard survives reconnect', 'ordinary clipboard still pastes')
        record('new browser lease cannot read the earlier native selection, which still pastes inside the desktop')

        selected = 'Prepared text stays with the original browser lease'
        offer(selected, key='Control+c')
        wait(lambda: control.request('metrics')['clipboard_snapshot_formats'] == 1, 'the text snapshot is ready')
        fixture.command('retire-source')
        fixture.command('sync')
        assert desk.receive_text() == selected
        desk.close_panel()
        record('the original browser lease can receive the completed text after its source retires')

        if check_one_shot:
            fixture.command('hold-send', MIME)
            offer(selected)
            fixture.wait(lambda v: v['send']['active'], 'the one-shot source receives the preparation request')
            fixture.command('send-and-retire')
            fixture.command('sync')
            assert desk.receive_text() == selected
            desk.close_panel()
            record('a one-shot source that finishes on exit is exported to its original browser lease')

        for delayed in (False, True):
            if delayed:
                fixture.command('hold-send', MIME)
            offer(selected, key='Control+c')
            if delayed:
                fixture.wait(lambda v: v['send']['active'], 'snapshot is waiting for the paused producer')
            else:
                wait(lambda: control.request('metrics')['clipboard_snapshot_formats'] == 1, 'snapshot is ready')
            earlier = desk.leases[-1]
            page.locator('#disconnect').click()
            wait(lambda: desk.owner()['phase'] == 'fenced', 'previous browser lease disconnected')
            page.locator('#reconnect').click()
            desk.ready()
            assert desk.leases[-1] != earlier
            if delayed and check_one_shot:
                fixture.command('send-and-retire')
            else:
                if delayed:
                    fixture.command('resume-send')
                    wait(lambda: control.request('metrics')['clipboard_snapshot_formats'] == 1,
                         'paused source completes its copy after reconnection')
                fixture.command('retire-source')
            fixture.command('sync')
            assert desk.receive_text('没有可传输') == ''
            desk.close_panel()
            focus_notes()
            page.keyboard.press('Control+a')
            page.keyboard.press('Control+v')
            wait(lambda: notes() == selected, 'retained clipboard is still available inside the desktop')
        record('new browser leases cannot export an earlier prepared or delayed copy after source retirement')

    assert not desk.errors, desk.errors


def enabled_session(root, playwright, record, *, session_root=ROOT, profile='debug', check_one_shot=False,
                    launch=LAUNCH):
    home, run, commands = root/'home', root/'session', root/'commands'
    home.mkdir(parents=True)
    commands.mkdir()
    locker, _ = LOCK['build_fixture'](root)
    launcher = root/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(locker),str(commands)])+'\n')
    launcher.chmod(0o700)
    fixture = build_client(root/'fixture')
    flags = ['--profile', profile, '--with-remote-clipboard', '--session-locker', str(launcher)]
    with launch(run, home, None, remote=True, extra_args=flags,
                session_root=session_root) as (_, session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright)
        try:
            desk = Viewer(browser.page, run, session, control)
            desk.page.goto((run/'remote-url').read_text().strip())
            exercise(desk, browser, playwright, commands, fixture, record, check_one_shot=check_one_shot)
            return session['compositor_build']['sha256']
        finally:
            browser.close()


def read_xwayland(desk, client, record, *, firefox=False):
    source_text = 'XWayland → 浏览器\n文本方向验证'

    def start_offer():
        owner = client.create('Remote clipboard source')
        client.own(owner)
        targets = wait(lambda: client.take(30, lambda event: event.owner == owner and
                                          event.target == client.atom('TARGETS')), 'XWayland source TARGETS')
        return owner, targets

    def finish_offer(targets, mimes):
        generation = desk.generation()
        client.targets(targets, mimes)
        wait(lambda: desk.generation() > generation, 'XWayland selection reaches compositor')

    def offer(mimes=('UTF8_STRING',)):
        owner, targets = start_offer()
        finish_offer(targets, mimes)
        return owner

    def read_request(owner, mime):
        return wait(lambda: client.take(30, lambda event: event.owner == owner and
                                        event.target == client.atom(mime)), 'browser requests X11 '+mime)

    def begin_read(owner):
        desk.button.click()
        desk.panel.locator('#clipboard-receive').click()
        return read_request(owner, 'UTF8_STRING')

    owner = offer()
    client.data(begin_read(owner), source_text.encode())
    expect(desk.status).to_contain_text('已读取')
    assert desk.field.input_value() == source_text
    desk.close_panel()
    record('the browser reads UTF-8 text copied by an actual XWayland selection owner')

    def send_incremental(request, data):
        client.start_incr(request, len(data))
        # Deliberately split UTF-8 code points across X11 properties.
        for offset in range(0, len(data), 65531):
            wait(lambda: client.deleted(request), 'previous X11 property consumed')
            client.change(request.requestor, request.property, request.target, data[offset:offset+65531])
        wait(lambda: client.deleted(request), 'final X11 property consumed')
        client.change(request.requestor, request.property, request.target, b'')

    native = LONG_TEXT[::-1]
    send_incremental(begin_read(owner), native.encode())
    expect(desk.status).to_contain_text('已读取')
    assert desk.field.input_value() == native
    desk.close_panel()
    record('the browser receives all 256 KiB from an incremental UTF-8 XWayland owner')

    owner = offer(('UTF8_STRING', 'text/html'))
    plain = '远端富文本'
    markup = '<strong>远端富文本</strong>'
    request = begin_read(owner)
    html_request = read_request(owner, 'text/html')
    client.data(request, plain.encode())
    client.data(html_request, markup.encode())
    expect(desk.status).to_contain_text('已读取')
    expect(desk.field).to_have_value(plain)
    expect(desk.panel.locator('#clipboard-limit')).to_contain_text('含格式')
    page = desk.page
    if not firefox:
        page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=desk.base)
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_contain_text('保留格式')
    desk.close_panel()
    page.evaluate('''() => {
        const probe = document.createElement('textarea');
        probe.id = 'clipboard-paste-probe';
        probe.addEventListener('paste', event => {
            event.preventDefault();
            probe.dataset.plain = event.clipboardData.getData('text/plain');
            probe.dataset.html = event.clipboardData.getData('text/html');
        });
        document.body.append(probe);
    }''')
    paste_probe = page.locator('#clipboard-paste-probe')
    paste_probe.focus()
    page.keyboard.press('Control+v')
    expect(paste_probe).to_have_attribute('data-plain', plain)
    assert markup in paste_probe.get_attribute('data-html')
    paste_probe.evaluate('node => node.remove()')
    record('remote XWayland rich text reaches the real browser system clipboard in both formats')

    request = begin_read(owner)
    html_request = read_request(owner, 'text/html')
    client.data(request, plain.encode())
    client.data(html_request, b'x'*3072)
    expect(desk.status).to_contain_text('已读取')
    expect(desk.field).to_have_value(plain)
    expect(desk.panel.locator('#clipboard-limit')).not_to_contain_text('含格式')
    desk.close_panel()

    request = begin_read(owner)
    html_request = read_request(owner, 'text/html')
    client.data(request, plain.encode())
    expect(desk.status).to_contain_text('已读取')
    expect(desk.field).to_have_value(plain)
    expect(desk.panel.locator('#clipboard-limit')).not_to_contain_text('含格式')
    desk.close_panel()
    client.notify(html_request, success=False)
    record('oversized and stalled rich representations leave the original plain text available')

    generation = desk.generation()
    owner, targets = start_offer()
    wait(lambda: desk.generation() > generation, 'old XWayland offer retired at owner change')
    assert desk.receive_text('没有可传输') == ''
    desk.close_panel()
    finish_offer(targets, ('UTF8_STRING',))
    client.data(begin_read(owner), source_text.encode())
    expect(desk.status).to_contain_text('已读取')
    desk.close_panel()
    record('replacing an XWayland owner suspends browser reads while the new owner advertises formats')

    send_incremental(begin_read(owner), LONG_TEXT.encode() + b'x')
    expect(desk.status).to_have_text(f'文本超出 {TEXT_LIMIT} 字节限额。')
    expect(desk.field).to_have_accessible_description(f'0 / {TEXT_LIMIT} 字节')
    expect(desk.field).to_have_value('')
    desk.close_panel()
    client.data(begin_read(owner), b'\xff\x00')
    expect(desk.status).to_contain_text('没有可传输')
    expect(desk.field).to_have_value('')
    desk.close_panel()
    offer(('UTF8_STRING', 'application/x-luma-sensitive'))
    assert desk.receive_text('没有可传输') == ''
    desk.close_panel()
    record('XWayland text enforces UTF-8, byte limits and the sensitive MIME filter')

    owner = offer()
    pending = begin_read(owner)
    client.start_incr(pending, TEXT_LIMIT)
    wait(lambda: client.deleted(pending), 'X11 INCR request acknowledged')
    client.change(pending.requestor, pending.property, pending.target, LONG_TEXT.encode()[:65536])
    wait(lambda: client.deleted(pending), 'partial clipboard bytes consumed')
    generation = desk.generation()
    client.own(0)
    wait(lambda: desk.generation() > generation, 'XWayland selection cleared')
    expect(desk.status).to_contain_text('读取未完成')
    expect(desk.field).to_have_value('')
    desk.close_panel()
    assert desk.receive_text('没有可传输') == ''
    desk.close_panel()
    record('clearing an XWayland selection invalidates a pending browser read')

    owner = offer()
    desk.page.locator('#disconnect').click()
    wait(lambda: desk.owner()['phase'] == 'fenced', 'XWayland source lease fenced')
    desk.page.locator('#reconnect').click()
    desk.ready()
    assert client.owner() == owner
    assert desk.receive_text('没有可传输') == ''
    desk.close_panel()
    desk.focus_window('Luma X11 Probe')
    owner = offer()
    client.data(begin_read(owner), source_text.encode())
    expect(desk.status).to_contain_text('已读取')
    assert desk.field.input_value() == source_text
    desk.close_panel()
    record('XWayland selection survives reconnect locally and requires a fresh copy for the new browser lease')


def xwayland_session(root, playwright, record, *, session_root=ROOT, profile='debug', firefox=None, launch=LAUNCH):
    home, run = root/'home', root/'session'
    home.mkdir(parents=True)
    flags = ['--profile', profile, '--with-remote-clipboard', '--with-x11']
    with launch(run, home, None, remote=True, demo=False, extra_args=flags, session_root=session_root) as (_, session):
        with ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright, firefox=firefox is not None, firefox_executable=firefox)
            try:
                desk = Viewer(browser.page, run, session, control)
                desk.page.goto((run/'remote-url').read_text().strip())
                desk.ready()
                verify_close_during_resize(desk, browser, record)
                desk.send_text(UPLOADED)
                desk.close_panel()
                desk.focus_window('Luma X11 Probe')
                wait(lambda: desk.window('Luma X11 Probe')['active'], 'actual XWayland client focus')
                client = X11Selection(session['xwayland_display'], session['xwayland_authority'])
                try:
                    requestor = client.create('Remote clipboard requestor')

                    def read_mime(mime):
                        client.convert(requestor, mime)
                        reply = wait(lambda: client.take(31, lambda e: e.requestor == requestor
                                             and e.target == client.atom(mime)), 'real X11 selection conversion')
                        assert reply.property
                        return client.property_value(requestor, reply.property)[2]

                    assert read_mime('UTF8_STRING') == UPLOADED.encode()
                    record('a real XWayland client receives browser text through the X11 selection bridge')

                    text = '格式发送'
                    markup = '<strong>格式发送</strong>'
                    desk.button.click()
                    desk.field.evaluate('''(field, [text, markup]) => {
                        const data = new DataTransfer();
                        data.setData('text/plain', text);
                        data.setData('text/html', markup);
                        const paste = new Event('paste', {bubbles:true, cancelable:true});
                        Object.defineProperty(paste, 'clipboardData', {value:data});
                        field.dispatchEvent(paste);
                    }''', [text, markup])
                    expect(desk.field).to_have_value(text)
                    desk.panel.locator('#clipboard-send').click()
                    expect(desk.status).to_contain_text('已发送')
                    desk.close_panel()
                    desk.focus_window('Luma X11 Probe')
                    assert read_mime('UTF8_STRING') == text.encode()
                    assert read_mime('text/html') == markup.encode()
                    record('an injected browser paste sends both original representations to a real XWayland client')

                    desk.button.click()
                    expect(desk.field).to_be_focused()
                    # Avoid synthesizing thousands of editor commands through
                    # the browser automation protocol. The Wayland check above
                    # separately pastes the same text from the system clipboard.
                    desk.field.evaluate('''(field, text) => {
                        field.value = text;
                        field.dispatchEvent(new Event('input', {bubbles:true}));
                    }''', LONG_TEXT)
                    assert desk.field.input_value() == LONG_TEXT
                    desk.panel.locator('#clipboard-send').click()
                    expect(desk.status).to_contain_text('已发送')
                    desk.close_panel()
                    desk.focus_window('Luma X11 Probe')
                    transfer = runpy.run_path(str(ROOT/'scripts/verify-selection-requestor-close.py'))
                    client.convert(requestor, 'UTF8_STRING', property_name='_LUMA_LONG_TEXT')
                    reply = wait(lambda: transfer['notice_for'](client, requestor, 'CLIPBOARD', 'UTF8_STRING'),
                                 'X11 request for long browser text')
                    prop = client.atom('_LUMA_LONG_TEXT')
                    assert reply.property == prop
                    assert client.property_value(requestor, prop)[:2] == (client.atom('INCR'), 32)
                    wait(lambda: transfer['property_event'](client, requestor, prop), 'X11 INCR header')
                    transfer['finish_transfer'](client, requestor, 'UTF8_STRING', prop, LONG_TEXT.encode())
                    record('XWayland receives all 256 KiB of browser text through X11 incremental conversion')

                    read_xwayland(desk, client, record, firefox=firefox is not None)
                finally:
                    client.close()
                assert not desk.errors, desk.errors
                return running_digest(session), browser.browser.version
            finally:
                browser.close()


def verify_close_during_resize(desk, browser, record):
    page = desk.page
    browser.focus()
    viewport = page.viewport_size
    clip_generation = desk.generation()
    lease = desk.leases[-1]
    # Let the user dismiss the dialog while the resize is waiting for its real response.
    page.evaluate('''() => {
      const fetchNormally = window.fetch;
      let finish;
      const resume = new Promise(resolve => { finish = resolve; });
      window.finishResize = () => { window.fetch = fetchNormally; finish(); };
      window.fetch = async (path, options) => {
        const response = await fetchNormally(path, options);
        if (path === '/output' && options?.method === 'POST') await resume;
        return response;
      };
    }''')
    desk.button.focus()
    page.keyboard.press('Enter')
    expect(desk.field).to_be_focused()
    desk.field.fill('discard this draft')
    page.set_viewport_size({'width': 800, 'height': 650})
    expect(page.locator('body')).to_have_attribute('data-state', 'resizing')
    expect(desk.button).to_be_disabled()
    page.keyboard.press('Escape')
    expect(desk.panel).to_be_hidden()
    expect(desk.field).to_have_value('')
    page.evaluate('window.finishResize()')
    desk.ready()
    expect(desk.button).to_be_focused()
    page.keyboard.press('Enter')
    expect(desk.field).to_be_focused()
    expect(desk.field).to_have_value('')
    desk.close_panel()
    assert desk.leases[-1] == lease and desk.generation() == clip_generation
    with page.expect_response(lambda reply: reply.request.method == 'POST' and
                              urlsplit(reply.url).path == '/output') as restored:
        page.set_viewport_size(viewport)
    assert restored.value.ok
    desk.ready()
    record('Escape during a real resize returns focus to the clipboard button and clears the draft')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--session-root', type=Path, default=ROOT)
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--firefox-executable', type=Path, help='use Firefox for the XWayland or editing checks')
    parser.add_argument('--long-text-edit', action='store_true',
                        help='only check 256 KiB drafts in both viewer languages on a private Xvfb with xclip')
    parser.add_argument('--check-one-shot', action='store_true',
                        help='verify exporting a source that finishes and retires before publication')
    args = parser.parse_args()
    if args.long_text_edit and (args.check_one_shot or not __debug__):
        parser.error('--long-text-edit requires assertions and cannot be combined with --check-one-shot')
    product, manifest, launch = args.session_root.resolve(strict=True), None, LAUNCH
    if args.installed_bundle:
        product, manifest, launch = LOCK['HELPERS']['installed_launch'](*args.installed_bundle)
        if args.profile and args.profile != manifest['profile']:
            parser.error('--profile must match the installed bundle')
    profile = manifest['profile'] if manifest else args.profile or 'debug'
    options = dict(session_root=product, profile=profile, launch=launch)
    verification = ROOT / '.local/verification'
    verification.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='remote-clipboard-', dir=verification))
    print(base, flush=True)
    source_paths = (
        'crates/luma-compositor/src/clipboard_history.rs',
        'crates/luma-compositor/src/clipboard_snapshot.rs',
        'crates/luma-compositor/src/handlers/mod.rs',
        'crates/luma-compositor/src/main.rs',
        'crates/luma-compositor/src/remote_clipboard.rs',
        'crates/luma-compositor/src/remote_clipboard_png.rs',
        'crates/luma-compositor/src/xwayland.rs',
        'dependencies/smithay/0034-x11-clipboard-owner-transition.patch',
        'dependencies/smithay/source.json',
        'remote/clipboard_buffer.py',
        'remote/clipboard-pages.js',
        'remote/connection-health.js',
        'remote/i18n.js',
        'remote/gateway.py',
        'remote/input_owner.py',
        'remote/transfer_permissions.py',
        'remote/viewer.js',
        'remote/quick-clipboard.js',
        'remote/index.html',
        'remote/style.css',
    )
    result = dict(checks=[], passed=False, source_sha256={
        name: hashlib.sha256((product/name).read_bytes()).hexdigest()
        for name in source_paths
    })
    if manifest:
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}

    def record(message):
        result['checks'].append(message)
        print(message, flush=True)
    try:
        with sync_playwright() as playwright:
            if args.long_text_edit:
                digest, version = long_edit_session(base/'edit', playwright, record,
                                                    firefox=args.firefox_executable, **options)
                result.update(running_core_sha256=digest, edit_browser=version)
            else:
                if args.firefox_executable is None:
                    default_session(base/'default', playwright, record, **options)
                    result['running_core_sha256'] = enabled_session(base/'enabled', playwright, record,
                                                                   check_one_shot=args.check_one_shot, **options)
                digest, version = xwayland_session(base/'xwayland', playwright, record,
                                                  firefox=args.firefox_executable, **options)
                result.update(xwayland_core_sha256=digest, xwayland_browser=version)
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
