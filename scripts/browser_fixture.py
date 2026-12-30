"""Owned browsers on a separate authenticated Xvfb for measurements."""
from contextlib import ExitStack, contextmanager
import ctypes
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import time
from zipfile import ZipFile

from playwright.sync_api import expect

from validation import wait
from display_lease import DisplayLease, wait_xserver


def pan_native_preview(screen, x, y):
    # scrollTo changes offsets immediately. Wait for the browser to deliver
    # that scroll before a larger viewport can clamp both axes to zero.
    return screen.evaluate("""(view, point) => new Promise(resolve => {
        view.scrollTo(...point);
        requestAnimationFrame(() => requestAnimationFrame(() => resolve([view.scrollLeft, view.scrollTop])));
    })""", [x, y])


def focus_window_menu_action(page, shell_state, window_id, label):
    page.keyboard.press('Meta+F2')
    wait(lambda: (panel := shell_state()['top_panel'])['native_focused'] and panel['desktop_focused'],
         'the real browser shortcut focuses the desktop menu bar')
    page.keyboard.press('ArrowRight')
    wait(lambda: shell_state()['top_panel']['window_focused'], 'the Window menu button has focus')
    page.keyboard.press('Space')

    def window_menu():
        return shell_state()['top_panel']['menu']

    menu = wait(lambda: current if (current := window_menu())['visible'] and current['native_focused']
                and current['page'] == 'window' and current['focused_action'] == 'Activate Window' else None,
                'the desktop Window menu opens with its actual keyboard focus')
    assert menu['window'] == str(window_id)
    for _ in menu['actions']:
        current = window_menu()
        assert current['opening'] == menu['opening']
        if current['focused_action'] == label:
            return current['opening']
        page.keyboard.press('Tab')
        wait(lambda: window_menu()['focused_action'] != current['focused_action'],
             'the desktop Window menu advances to its next action')
    raise AssertionError(f'Desktop Window menu cannot reach {label}')


def return_from_window_menu(page, shell_state, editor_focused):
    if shell_state()['top_panel']['menu']['visible']:
        page.keyboard.press('Escape')

    def focus_returned():
        panel = shell_state()['top_panel']
        return not panel['menu']['visible'] and (panel['native_focused'] or editor_focused())

    wait(focus_returned, 'the menu closes and hands keyboard focus back')
    if shell_state()['top_panel']['native_focused']:
        page.keyboard.press('Escape')
    wait(editor_focused, 'keyboard focus returns to the original Notes editor')


def dialog_action_layout(action):
    close = action.locator('xpath=ancestor::dialog[1]').get_by_role('button', name='关闭', exact=True)
    return action.evaluate("""(action, close) => {
        function hit(control) {
            const {left, top, width, height} = control.getBoundingClientRect();
            return control.contains(document.elementFromPoint(left + width / 2, top + height / 2));
        }
        return { actionHit: hit(action), closeHit: hit(close),
                 actionTop: Math.round(action.getBoundingClientRect().top),
                 closeTop: Math.round(close.getBoundingClientRect().top) };
    }""", close.element_handle())


def clipboard_action_layout(panel):
    return panel.evaluate('''panel => {
        const body = panel.querySelector('.dialog-body');
        const actions = [...panel.querySelectorAll('.dialog-heading button, .clipboard-actions button')]
            .filter(button => !button.hidden);
        return {
            scroll: body.scrollTop,
            horizontalOverflow: body.scrollWidth - body.clientWidth,
            actions: actions.map(button => {
                const {left, top, width, height} = button.getBoundingClientRect();
                return {
                    label: button.textContent,
                    top: Math.round(top),
                    hit: button.contains(document.elementFromPoint(left + width/2, top + height/2))
                };
            })
        };
    }''')


def apply_short_preview_size(page, width, height):
    page.get_by_role('button', name='桌面尺寸').click()
    panel = page.get_by_role('dialog', name='固定桌面尺寸')
    body = panel.locator('.dialog-body')
    cancel = panel.get_by_role('button', name='取消', exact=True)
    apply = panel.get_by_role('button', name='应用', exact=True)

    def pointer_reachable(control):
        return control.evaluate('''element => {
          const box = element.getBoundingClientRect();
          const x = box.left + box.width / 2;
          return [box.top + 3, box.bottom - 3].every(y => document.elementFromPoint(x, y) === element);
        }''')

    def wheel(delta):
        box = body.bounding_box()
        page.mouse.move(box['x'] + 3, box['y'] + box['height']/2)
        page.mouse.wheel(0, delta)

    def layout():
        return panel.evaluate('''panel => {
          const body = panel.querySelector('.dialog-body');
          const top = id => Math.round(panel.querySelector(id).getBoundingClientRect().top);
          return {viewport: [innerWidth, innerHeight], scroll: body.scrollTop, panelScroll: panel.scrollTop,
                  cancelTop: top('#fixed-size-cancel'), applyTop: top('#fixed-size-apply'),
                  horizontalOverflow: body.scrollWidth - body.clientWidth};
        }''')

    before = layout()
    assert pointer_reachable(cancel) and pointer_reachable(apply), before
    for label, value in (('宽度', width), ('高度', height)):
        field = panel.get_by_label(label)
        field.scroll_into_view_if_needed()
        assert pointer_reachable(field), f'{label} is clipped in the short preview'
        field.click()
        field.fill(str(value))
    body.evaluate('body => { body.scrollTop = 0; }')
    wheel(480)
    after = wait(lambda: value if (value := layout())['scroll'] > 0 else None,
                 'the wheel scrolls the fields in the short preview', 3)
    assert after['horizontalOverflow'] == after['panelScroll'] == 0, after
    assert [after[name] for name in ('cancelTop', 'applyTop')] == [before[name] for name in ('cancelTop', 'applyTop')]
    assert pointer_reachable(cancel) and pointer_reachable(apply), after
    apply.click()
    return after


def upload_long_folder_in_short_preview(page, staging, inbox):
    folder = staging / ('LongProjectName' * 13)
    folder.mkdir()
    contents = b'short preview folder upload\x00\xff'
    (folder / 'payload.bin').write_bytes(contents)
    viewport = page.viewport_size
    page.set_viewport_size({'width': 220, 'height': 125})
    opener = page.locator('#files-open')
    panel = page.locator('#files-panel')
    opener.click()
    picker = panel.locator('#files-folder-input')
    action = panel.locator('#files-folder-upload')
    wait(picker.is_enabled, 'folder picker is ready in the short preview')
    picker.set_input_files(str(folder))
    wait(action.is_enabled, 'the long folder is ready to upload')
    action.scroll_into_view_if_needed()
    layout = panel.locator('.dialog-body').evaluate('''body => {
      const action = body.querySelector('#files-folder-upload');
      const r = action.getBoundingClientRect();
      return {width: body.clientWidth, scrollWidth: body.scrollWidth, scrollLeft: body.scrollLeft,
              actionHit: action.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2))};
    }''')
    assert layout['scrollWidth'] == layout['width'] and layout['scrollLeft'] == 0 and layout['actionHit'], layout
    assert action.get_attribute('title') == folder.name
    action.click()
    status = panel.locator('#files-status')
    wait(lambda: '文件夹已存入' in status.inner_text(), 'long folder upload finishes')
    target = inbox / folder.name / 'payload.bin'
    assert target.read_bytes() == contents
    assert panel.locator('.dialog-body').evaluate('body => body.scrollWidth === body.clientWidth')
    panel.get_by_role('button', name='关闭').click()
    wait(panel.is_hidden, 'the short file transfer panel closes')
    assert opener.evaluate('element => document.activeElement === element')
    expect(page.locator('body')).to_have_attribute('data-state', 'connected')
    page.set_viewport_size(viewport)
    target.unlink()
    target.parent.rmdir()
    return layout


def file_archive_selection_on_refresh(page, outbox, *, download_dir=None):
    names = ('归档甲.txt', '归档乙.bin', '将替换.txt', '将移除.txt', '新到文件.txt')
    paths = [outbox / name for name in names]
    contents = (b'alpha', b'beta\x00\xff', b'old version', b'removed version')
    for path, content in zip(paths, contents):
        assert not path.exists()
        path.write_bytes(content)
    assert not paths[-1].exists()
    panel = page.locator('#files-panel')
    refresh = panel.locator('#files-refresh')
    archive = panel.locator('#files-archive')
    saved = download_dir / 'Luma Outbox.zip' if download_dir is not None else None

    def choice(path):
        return panel.get_by_role('checkbox', name=f'选择 {path.name}', exact=True)

    def reload_outbox():
        with page.expect_response('**/files/list') as response:
            refresh.click()
        assert response.value.ok
        expect(refresh).to_be_enabled()

    try:
        page.locator('#files-open').click()
        expect(refresh).to_be_enabled()
        for path in paths[:-1]:
            choice(path).check()
        reload_outbox()
        for path in paths[:-1]:
            expect(choice(path)).to_be_checked()
        expect(archive).to_have_text('下载 ZIP（4）')

        paths[2].write_bytes(b'a new version of the same name')
        paths[3].unlink()
        paths[4].write_bytes(b'new entry')
        reload_outbox()
        for path in paths[:2]:
            expect(choice(path)).to_be_checked()
        expect(choice(paths[2])).not_to_be_checked()
        expect(choice(paths[3])).to_have_count(0)
        expect(choice(paths[4])).not_to_be_checked()
        expect(panel.locator('#files-status')).to_contain_text('已取消选择 2 项')
        expect(archive).to_have_text('下载 ZIP（2）')
        if saved is None:
            with page.expect_download(timeout=12000) as pending:
                archive.click()
            assert pending.value.suggested_filename == 'Luma Outbox.zip'
            archive_path = pending.value.path()
        else:
            assert not saved.exists()
            archive.click()
            archive_path = wait(lambda: saved if saved.is_file() else None,
                                'the actual browser saves the refreshed archive')
        with ZipFile(archive_path) as zipped:
            assert set(zipped.namelist()) == set(names[:2])
            assert zipped.testzip() is None
            for name, content in zip(names, contents[:2]):
                assert zipped.read(name) == content
    finally:
        if panel.is_visible():
            panel.get_by_role('button', name='关闭').click()
        if saved is not None:
            saved.unlink(missing_ok=True)
        for path in paths:
            path.unlink(missing_ok=True)


def read_clipboard_with_keyboard(page, expected):
    open_button = page.locator('#clipboard-open')
    field = page.locator('#clipboard-text')
    read = page.locator('#clipboard-receive')
    read_image = page.locator('#clipboard-receive-image')
    copy = page.locator('#clipboard-copy')
    open_button.focus()
    page.keyboard.press('Enter')
    expect(field).to_be_focused()
    page.keyboard.press('Tab')
    expect(read).to_be_focused()
    page.keyboard.press('Enter')
    expect(page.locator('#clipboard-status')).to_contain_text('已读取')
    expect(field).to_have_value(expected)
    expect(read).to_be_focused()
    if read_image.is_visible():
        page.keyboard.press('Tab')
        expect(read_image).to_be_focused()
    page.keyboard.press('Tab')
    expect(copy).to_be_focused()


def file_transfer_keyboard_focus(page, inbox, outbox, *, download_dir=None, resize_during_download=False):
    payload = b'keyboard focus\x00\xff'
    fixture = 'keyboard-focus.bin'
    incoming, outgoing = inbox / fixture, outbox / fixture
    opener = page.locator('#files-open')
    panel = page.locator('#files-panel')
    refresh = panel.locator('#files-refresh')
    upload = panel.locator('#files-upload')
    picker = panel.locator('#files-input')
    download = panel.get_by_role('button', name=fixture, exact=True)
    close = panel.get_by_role('button', name='关闭')
    status = panel.locator('#files-status')
    opener.click()
    expect(refresh).to_be_enabled()
    outgoing.write_bytes(payload)
    page.evaluate("""() => {
      const realFetch = window.fetch;
      const test = {pending: null, restore() {
        const pending = test.pending;
        test.pending = null;
        pending?.release?.();
        window.fetch = realFetch;
        delete window.fileFocusProbe;
      }};
      window.fileFocusProbe = test;
      window.fetch = async (path, options) => {
        const pending = test.pending;
        if (pending?.path !== path || pending.released) return realFetch(path, options);
        pending.requests++;
        const signal = options.signal;
        let response;
        try {
          response = await realFetch(path, options);
          signal.throwIfAborted();
          if (!response.ok || pending !== test.pending) return response;
          await new Promise((resolve, reject) => {
            const finish = () => {
              signal.removeEventListener('abort', abort);
              pending.release = null;
            };
            const abort = () => {
              finish();
              reject(signal.reason);
            };
            pending.release = () => {
              finish();
              pending.released = true;
              resolve();
            };
            signal.addEventListener('abort', abort, {once: true});
          });
        } catch (error) {
          if (signal.aborted) pending.aborts++;
          throw error;
        }
        return response;
      };
    }""")

    def held_response():
        page.wait_for_function('() => Boolean(window.fileFocusProbe.pending?.release)')

    def hold(action, path):
        page.evaluate('path => { window.fileFocusProbe.pending = {path, requests: 0, aborts: 0}; }', path)
        expect(action).to_be_enabled()
        action.press('Enter')
        held_response()
        expect(action).to_be_disabled()
        # Let the browser process the native blur while the real reply is still on hold.
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')

    def release():
        # A resize can cancel a held reply between Playwright calls. Release
        # the next available reply in the same browser task that finds it.
        page.wait_for_function('''() => {
            const release = window.fileFocusProbe.pending?.release;
            if (!release) return false;
            release();
            return true;
        }''')

    viewport = page.viewport_size if resize_during_download else None
    assert not resize_during_download or viewport
    requests = None
    try:
        hold(refresh, '/files/list')
        release()
        expect(download).to_be_enabled()
        expect(refresh).to_be_focused()

        hold(download, '/files/download')
        if viewport:
            page.set_viewport_size({'width': viewport['width'] - 128, 'height': viewport['height'] - 64})
            page.wait_for_function('() => window.fileFocusProbe.pending.aborts > 0')
            expect(download).to_be_disabled()
        if download_dir is None:
            with page.expect_download(timeout=12000) as pending:
                release()
            saved = pending.value
            assert saved.suggested_filename == fixture and saved.path().read_bytes() == payload
        else:
            release()
            saved = download_dir / fixture
            wait(lambda: saved.is_file() and saved.read_bytes() == payload, 'browser saves the focused download')
            saved.unlink()
        expect(download).to_be_focused()
        if viewport:
            requests = page.evaluate('''() => {
                const {requests, aborts} = window.fileFocusProbe.pending;
                return {requests, aborts};
            }''')
            assert requests['requests'] >= requests['aborts'] + 1 and requests['aborts'] >= 1, requests

        hold(refresh, '/files/list')
        close.focus()
        release()
        expect(refresh).to_be_enabled()
        expect(close).to_be_focused()

        picker.set_input_files({'name': fixture, 'mimeType': 'application/octet-stream', 'buffer': payload})
        hold(upload, '/files/upload/resume')
        release()
        expect(status).to_contain_text('已存入远端')
        expect(picker).to_be_focused()
        assert incoming.read_bytes() == payload
        close.click()
        expect(opener).to_be_focused()
    finally:
        page.evaluate('() => window.fileFocusProbe.restore()')
        if viewport:
            page.set_viewport_size(viewport)
        outgoing.unlink(missing_ok=True)
        incoming.unlink(missing_ok=True)
    return requests


def scroll_toolbar_with_wheel(page):
    toolbar = page.locator('header .actions')
    toolbar.evaluate('element => element.scrollLeft = 0')
    viewport = page.locator('#desktop').bounding_box()
    focus = 'document.activeElement.id || document.activeElement.tagName'
    focused = page.evaluate(focus)
    box = toolbar.bounding_box()
    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
    def scroll_left():
        return toolbar.evaluate('element => element.scrollLeft')

    def disconnect_bounds():
        return toolbar.evaluate("""toolbar => {
            const area = toolbar.getBoundingClientRect();
            const button = document.querySelector('#disconnect');
            const box = button.getBoundingClientRect();
            const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
            if (box.left < area.right || box.right > innerWidth || !button.contains(hit)) return null;
            return [box.left, box.right];
        }""")

    pinned = wait(disconnect_bounds, 'Disconnect is visible before scrolling', 2)
    page.mouse.wheel(0, 120)
    wait(lambda: scroll_left() > 0, 'vertical wheel scrolls the local toolbar', 2)
    assert disconnect_bounds() == pinned
    page.mouse.wheel(0, 4096)
    end = wait(lambda: toolbar.evaluate("""bar => bar.scrollWidth - bar.clientWidth - bar.scrollLeft <= 1
               && bar.scrollLeft"""), 'wheel reaches the last local tool', 2)
    assert disconnect_bounds() == pinned
    page.mouse.wheel(0, -4096)
    wait(lambda: scroll_left() == 0, 'reverse wheel returns the toolbar to its first control', 2)
    assert disconnect_bounds() == pinned
    assert page.locator('#desktop').bounding_box() == viewport
    assert page.evaluate(focus) == focused
    return {'scroll_end': end, 'desktop': viewport}


@contextmanager
def chromium_profile(path):
    """Create a private disposable profile without adopting an existing directory."""
    path = path.absolute()
    path.mkdir(mode=0o700)
    identity = path.lstat()
    try:
        yield path
    finally:
        try:
            current = path.lstat()
        except FileNotFoundError:
            current = None
        if current is not None:
            if not os.path.samestat(identity, current):
                raise OSError(f'Refusing to remove a replaced browser profile: {path}')
            shutil.rmtree(path)


class BrowserFixture:
    def __init__(self, run, playwright, size=(1440, 1040), *, environment=None,
                 firefox=False, firefox_executable=None, firefox_prefs=None, device_scale_factor=1,
                 firefox_native_viewport=False, chromium_executable=None, chromium_native_scale=False):
        self.children = []
        self.browser = None
        self.display_lease = None
        self.profiles = ExitStack()
        try:
            self.display_lease = DisplayLease(300, 400)
            display = self.display_lease.number
            self.env = dict(os.environ, **(environment or {}))
            self.env.update(DISPLAY=f':{display}', XAUTHORITY=str(run / 'browser-Xauthority'))
            subprocess.run(['xauth', '-f', self.env['XAUTHORITY'], 'add', self.env['DISPLAY'],
                            '.', secrets.token_hex(16)], check=True, capture_output=True)
            with (run / 'browser-xvfb.log').open('wb') as log:
                self.children.append(subprocess.Popen(['Xvfb', self.env['DISPLAY'], '-screen', '0',
                                                       '3200x2400x24', '-nolisten', 'tcp', '-auth', self.env['XAUTHORITY']],
                                                      stdout=log, stderr=log, start_new_session=True,
                                                      pass_fds=(self.display_lease.fd,)))
            wait_xserver(self.children[-1], display)
            # Viewer checks assert the localized controls by their Chinese accessible names.
            if firefox:
                self.env.update(MOZ_ENABLE_WAYLAND='0', GDK_BACKEND='x11')
                self.browser = playwright.firefox.launch(headless=False, env=self.env,
                    executable_path=firefox_executable, firefox_user_prefs=firefox_prefs)
                if firefox_native_viewport:
                    context = self.browser.new_context(locale='zh-CN', no_viewport=True, accept_downloads=True)
                else:
                    context = self.browser.new_context(
                        locale='zh-CN', viewport={'width':size[0], 'height':size[1]},
                        device_scale_factor=device_scale_factor, accept_downloads=True)
                self.page = context.new_page()
                return
            # Keep Chromium's original CDP context when real tab focus loss is under test.
            # New Playwright contexts can emulate focus even after the tab is hidden.
            scale_flags = [f'--force-device-scale-factor={device_scale_factor}'] if chromium_native_scale else []
            profile = self.profiles.enter_context(chromium_profile(run / 'browser-profile'))
            with (run / 'browser.log').open('wb') as log:
                self.children.append(subprocess.Popen([
                    str(chromium_executable or '/usr/bin/chromium'), '--ozone-platform=x11', '--disable-gpu', '--no-first-run',
                    '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                    '--accept-lang=zh-CN', '--password-store=basic', '--user-data-dir=' + str(profile), '--remote-debugging-port=0',
                    *scale_flags, f'--window-size={size[0]},{size[1]}', 'about:blank'], env=self.env,
                    stdout=log, stderr=log, start_new_session=True))
            wait(lambda: (profile / 'DevToolsActivePort').exists(), 'measurement browser endpoint')
            port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
            # The browser above shares this filesystem. Pass large file selections by path.
            self.browser = playwright.chromium.connect_over_cdp(
                f'http://127.0.0.1:{port}', no_defaults=True, is_local=True)
            viewport = {'width': size[0], 'height': size[1]}
            if device_scale_factor != 1 and not chromium_native_scale:
                self.page = self.browser.new_context(locale='zh-CN', viewport=viewport, device_scale_factor=device_scale_factor).new_page()
            else:
                self.page = self.browser.contexts[0].pages[0]
                if not chromium_native_scale:
                    self.page.set_viewport_size(viewport)
        except BaseException:
            self.close()
            raise

    def focus(self, title='Luma Desktop'):
        wait(lambda: subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', '^' + title,
                                     'windowfocus', '--sync'], env=self.env, capture_output=True).returncode == 0,
             'measurement browser focus')

    def tap_x11_keys(self, keys, interval=0):
        """Send each press and release together on the fixture's private display."""
        x11 = ctypes.CDLL('libX11.so.6')
        xtst = ctypes.CDLL('libXtst.so.6')
        pointer = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = pointer
        x11.XCloseDisplay.argtypes = [pointer]
        x11.XFlush.argtypes = [pointer]
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        x11.XKeysymToKeycode.argtypes = [pointer, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        xtst.XTestFakeKeyEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]

        if not self.display_lease or self.env['DISPLAY'] != f':{self.display_lease.number}':
            raise RuntimeError('Browser fixture does not own the input display')
        previous = os.environ.get('XAUTHORITY')
        os.environ['XAUTHORITY'] = self.env['XAUTHORITY']
        try:
            display = x11.XOpenDisplay(self.env['DISPLAY'].encode())
        finally:
            if previous is None:
                os.environ.pop('XAUTHORITY', None)
            else:
                os.environ['XAUTHORITY'] = previous
        if not display:
            raise RuntimeError('Cannot open the browser fixture display')
        try:
            for index, key in enumerate(keys):
                code = x11.XKeysymToKeycode(display, x11.XStringToKeysym(key.encode('ascii')))
                if not code:
                    raise ValueError(f'No X11 keycode for {key!r}')
                if index and interval:
                    time.sleep(interval)
                for pressed in (1, 0):
                    if not xtst.XTestFakeKeyEvent(display, code, pressed, 0):
                        raise RuntimeError(f'XTest rejected {key!r}')
                x11.XFlush(display)
        finally:
            x11.XCloseDisplay(display)

    def close(self):
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        for child in reversed(self.children):
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
        self.children.clear()
        if self.display_lease:
            self.display_lease.close()
            self.display_lease = None
        self.profiles.close()
