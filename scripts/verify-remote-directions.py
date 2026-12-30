#!/usr/bin/env python3
"""Check one-way file and clipboard permissions on two disposable headless desktops."""
import argparse
from base64 import b64encode
from contextlib import closing
from pathlib import Path
import runpy
import shlex
import tempfile
import traceback
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
FILES = runpy.run_path(str(ROOT/'scripts/verify-remote-files.py'))
PNG = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard-png.py'))
CLIPBOARD = PNG['CLIPBOARD']
MIME = CLIPBOARD['MIME']
TEXT = 'Luma 中文'
HTML = f'<strong>{TEXT}</strong>'
UPLOAD = ('upload', 'upload-directory', 'upload/resume', 'upload/progress', 'reveal')
DOWNLOAD = ('list', 'download', 'archive', 'archive-directory')


def permissions(files, incoming, png):
    state = files.page.request.get(files.base+'/session').json()
    assert state['file_reveal'] is incoming
    for key in ('send', 'html_send', 'receive', 'html_receive'):
        assert state['clipboard'][key] is (incoming if key.endswith('send') else not incoming)
    assert state['files']['upload'] is incoming and state['files']['download'] is (not incoming)
    for route in DOWNLOAD if incoming else UPLOAD:
        assert files.post('/files/'+route) == (403, {'error': 'files_disabled'}), route
    request = dict(operation='receive', include_html=True) if incoming else dict(operation='send', text=TEXT, html=HTML)
    denied = (403, {'error': 'clipboard_disabled'})
    assert files.post('/clipboard', dict(request, sequence=50)) == denied
    if not incoming:
        assert files.post('/clipboard', dict(operation='send', text=CLIPBOARD['LONG_TEXT'], sequence=51)) == denied
    assert PNG['png_api'](files, 51, data=None if incoming else png.read_bytes()) == denied


def quick_controls(page, incoming):
    # A forbidden chord must not even ask for browser permission, fetch
    # remote text or prepare a direct insertion.
    page.evaluate("""() => {
        const clip = navigator.clipboard;
        const {readText, writeText} = clip;
        let calls = 0;
        clip.readText = clip.writeText = async () => { calls++; };
        window.restoreClipboard = () => { Object.assign(clip, {readText, writeText}); return calls; };
    }""")
    requests = []

    def track(request):
        if urlsplit(request.url).path in ('/clipboard', '/text-input'):
            requests.append(request.method)

    page.on('request', track)
    page.locator('#desktop canvas').focus()
    denied = 'KeyC' if incoming else 'KeyV'
    for modifier in ('Control', 'Meta'):
        page.keyboard.press(f'{modifier}+Alt+Shift+{denied}')
    assert page.evaluate('restoreClipboard()') == 0
    expect(page.locator('#clipboard-quick-status')).to_be_empty()
    allowed = page.locator('#clipboard-quick-' + ('send' if incoming else 'receive'))
    blocked = page.locator('#clipboard-quick-' + ('receive' if incoming else 'send'))
    if not allowed.is_visible():
        page.locator('#more-options').click()
    allowed.scroll_into_view_if_needed()
    expect(allowed).to_be_in_viewport()
    expect(allowed).to_be_enabled()
    expect(blocked).to_be_hidden()
    page.remove_listener('request', track)
    assert not requests


def narrow_panels(files, clip, incoming):
    page = files.page
    original = page.viewport_size
    page.set_viewport_size(dict(width=390, height=844))
    quick_controls(page, incoming)
    for viewer, controls in (
        (files, {'files-upload': incoming, 'files-folder-upload': incoming, 'files-folder-drop': incoming,
                 'files-search': not incoming, 'files-archive': not incoming, 'files-refresh': not incoming}),
        (clip, {'clipboard-quick-send-hint': incoming, 'clipboard-quick-receive-hint': not incoming,
                'clipboard-send': incoming, 'clipboard-copy': not incoming,
                'clipboard-receive': not incoming, 'clipboard-receive-image': not incoming}),
    ):
        if not viewer.button.is_visible():
            page.locator('#more-options').click()
        viewer.button.click()
        expect(viewer.panel).to_be_visible()
        for name, visible in controls.items():
            expect(page.locator('#'+name)).to_be_visible(visible=visible)
        assert viewer.panel.evaluate('el => el.scrollWidth === el.clientWidth')
        if viewer is clip:
            expect(clip.field).to_be_editable(editable=incoming)
            expect(clip.field if incoming else page.locator('#clipboard-receive')).to_be_focused()
        viewer.close_panel()
    page.set_viewport_size(original)
    files.ready()


def clipboard(clip, fixture, incoming, png, pixels):
    page, run = clip.page, clip.run
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=clip.base)
    if incoming:
        clip.focus_window('org.luma.SelectionProtocol')
        page.evaluate("""([text, html]) => navigator.clipboard.write([new ClipboardItem({
            'text/plain': new Blob([text], {type:'text/plain'}),
            'text/html': new Blob([html], {type:'text/html'})
        })])""", [TEXT, HTML])
        clip.button.click()
        page.keyboard.press('Control+v')
        expect(clip.field).to_have_value(TEXT)
        clip.panel.locator('#clipboard-send').click()
        expect(clip.status).to_contain_text('已发送')
        clip.close_panel()

        def receive(mime, path):
            fixture.wait(lambda s: mime in s.get('mimes', []), 'Wayland receives '+mime)
            fixture.command('receive', mime, path, '0')
            fixture.wait(lambda s: s['receive']['eof'] and not s['receive']['error'], 'selection complete')
            return path

        assert receive(MIME, run/'received.txt').read_text() == TEXT
        assert HTML in receive('text/html', run/'received.html').read_text()
        page.evaluate('text => navigator.clipboard.writeText(text)', CLIPBOARD['LONG_TEXT'])
        clip.button.click()
        page.keyboard.press('Control+v')
        clip.panel.locator('#clipboard-send').click()
        expect(clip.status).to_contain_text('已发送')
        clip.close_panel()
        assert receive(MIME, run/'long.txt').read_bytes() == CLIPBOARD['LONG_TEXT'].encode()
        page.evaluate("""data => navigator.clipboard.write([new ClipboardItem({'image/png':
            new Blob([Uint8Array.from(atob(data), c => c.charCodeAt(0))], {type:'image/png'})})])""",
                      b64encode(png.read_bytes()).decode())
        PNG['paste_and_send'](clip, 96)
        with Image.open(receive('image/png', run/'received.png')) as received:
            assert received.convert('RGBA').tobytes() == pixels
    else:
        plain, rich = run/'source.txt', run/'source.html'
        plain.write_text(TEXT)
        rich.write_text(HTML)
        PNG['fixture_offer'](clip, fixture, png, MIME, plain, 'text/html', rich)
        assert clip.receive_text() == TEXT
        clip.panel.locator('#clipboard-copy').click()
        expect(clip.status).to_contain_text('保留格式')
        assert HTML in page.evaluate("""async () => {
            const [item] = await navigator.clipboard.read();
            return (await item.getType('text/html')).text();
        }""")
        clip.close_panel()
        PNG['read_image'](clip, width=96)
        clip.panel.locator('#clipboard-copy').click()
        expect(clip.status).to_contain_text('图片已复制')
        clip.close_panel()
        PNG['clipboard_pixels'](page, pixels)
        long_text = run/'long.txt'
        long_text.write_bytes(CLIPBOARD['LONG_TEXT'].encode())
        PNG['fixture_offer'](clip, fixture, png, MIME, long_text)
        assert clip.receive_text() == CLIPBOARD['LONG_TEXT']
        clip.close_panel()


def ownership(files, commands, incoming, former):
    page = files.page
    route = '/files/upload/progress' if incoming else '/files/list'
    payload = dict(sequence=100, operation='send', text=TEXT) if incoming else dict(sequence=100, operation='receive')
    stale = (409, {'error': 'stale_connection'})
    assert former != files.leases[-1]
    assert files.post(route, lease=former) == stale
    assert files.post('/clipboard', payload, lease=former) == stale

    page.locator('#desktop canvas').focus()
    page.keyboard.press('Meta+l')
    wait(lambda: (commands/'locked').exists(), 'session lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locker owns the keyboard')
    assert files.post(route) == (409, {'error': 'files_locked'})
    assert files.post('/clipboard', payload) == (409, {'error': 'clipboard_locked'})
    page.locator('#desktop canvas').focus()
    page.keyboard.press('a')
    page.keyboard.press('Enter')
    wait(lambda: (commands/'unlocked').exists(), 'session unlock')

    with closing(page.context.browser.new_page()) as watcher:
        watcher.goto((files.run/'remote-url').read_text().strip())
        watcher.locator('#request-watch').click()
        page.locator('#allow-request').click()
        expect(watcher.locator('#shared-frame')).to_be_visible(timeout=15000)
        for button in ('#clipboard-open', '#files-open', '#clipboard-quick-send', '#clipboard-quick-receive'):
            expect(watcher.locator(button)).to_be_disabled()
        for path, data in ((route, {}), ('/clipboard', payload)):
            response = watcher.request.post(files.base+path, headers={'Origin': files.base}, data=data)
            assert (response.status, response.json()) == stale
        page.locator('#stop-sharing').click()
        expect(watcher.locator('#shared-frame')).to_be_hidden()
    assert files.owner()['browser_lease'] == files.leases[-1]


def exercise(driver, root, profile, incoming, client, locker):
    home, run, commands = root/'home', root/'session', root/'commands'
    home.mkdir(parents=True)
    commands.mkdir()
    downloads = root/'browser-home/Downloads'
    downloads.mkdir(parents=True)
    launcher = root/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
    launcher.chmod(0o700)
    flags = ['--headless', '--with-remote', '--remote-fixed-size', '--profile', profile, '--session-locker', str(launcher)]
    flags += (['--with-remote-file-upload', '--with-remote-clipboard-send'] if incoming else
              ['--with-remote-file-download', '--with-remote-clipboard-receive'])
    png = root/'pattern.png'
    pixels = PNG['image'](png, 96, 64)
    with FILES['LAUNCH'](run, home, None, demo=False, extra_args=flags) as (process, session), \
            ControlClient(session['runtime']) as control, closing(BrowserFixture(
                run, driver, device_scale_factor=1 if incoming else 2,
                environment={'HOME': str(downloads.parent)})) as browser:
        page = browser.page
        requests = []
        page.on('request', lambda r: requests.append(urlsplit(r.url).path))
        clip = CLIPBOARD['Viewer'](page, run, session, control)
        files = FILES['Viewer'](run, session, control, page)
        browser.focus()
        former = files.leases[-1]
        permissions(files, incoming, png)
        narrow_panels(files, clip, incoming)
        inbox, outbox, staging = (run/'remote-files'/name for name in ('Inbox', 'Outbox', '.staging'))
        if incoming:
            FILES['exercise_resumable_upload'](files, inbox, staging, print)
            FILES['exercise_resumable_folder_upload'](files, inbox, staging, print)
        else:
            for name in ('exercise_resumable_download', 'exercise_resumable_archive', 'exercise_folder_download'):
                FILES[name](files, outbox, downloads, print, download_event=True)
            assert not any(inbox.iterdir())
        assert not any('/files/'+route in requests for route in (DOWNLOAD if incoming else UPLOAD))
        permissions(files, incoming, png)
        with SelectionFixture(client, session, run) as fixture:
            clipboard(clip, fixture, incoming, png, pixels)
        ownership(files, commands, incoming, former)
        assert not files.errors
        print(root.name, browser.browser.version, 'clipboard, lock, reconnect and read-only checks passed', flush=True)
    assert process.returncode == 0 and not (run/'remote-url').exists()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions required')
    parent = ROOT/'.local/verification'
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='remote-directions-', dir=parent))
    try:
        client = build_client(root/'fixture')
        locker, _ = FILES['LOCK']['build_fixture'](root)
        with sync_playwright() as driver:
            exercise(driver, root/'upload-send', args.profile, True, client, locker)
            exercise(driver, root/'download-receive', args.profile, False, client, locker)
    except Exception as error:
        # Browser exceptions can contain private URLs, leases or clipboard data.
        frames = [f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)]
        print(type(error).__name__, frames, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
