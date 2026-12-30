#!/usr/bin/env python3
"""Verify actual browser system clipboard and desktop PNG transfers."""
import argparse
import hashlib
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import random
import runpy
import shlex
import tempfile
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture, clipboard_action_layout
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
CLIPBOARD = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
PNG = 'image/png'


def image(path, width, height):
    pattern = Image.frombytes('RGB', (width, height), random.Random(width).randbytes(width*height*3))
    pattern.save(path)
    return pattern.convert('RGBA').tobytes()


def png_api(desk, sequence, *, lease=None, data=None, origin=None):
    response = desk.page.request.post(desk.base+'/clipboard/png', data=data, headers={
        'Origin': origin or desk.base,
        'X-Luma-Lease': lease or desk.leases[-1],
        'X-Luma-Clipboard-Sequence': str(sequence),
        'X-Luma-Clipboard-Operation': 'receive' if data is None else 'send',
        **({'Content-Type': PNG} if data is not None else {}),
    })
    return response.status, response.json() if response.status != 200 or data is not None else response.body()


def reject_announced_size(desk, size):
    url = urlsplit(desk.base)
    session = HTTPConnection(url.hostname, url.port, timeout=3)
    try:
        session.request('POST', '/clipboard/png', headers={
            'Origin': desk.base,
            'Cookie': '; '.join(cookie['name']+'='+cookie['value'] for cookie in desk.page.context.cookies(desk.base)),
            'X-Luma-Lease': desk.leases[-1], 'X-Luma-Clipboard-Sequence': '1',
            'X-Luma-Clipboard-Operation': 'send',
            'Content-Type': PNG, 'Content-Length': str(size),
        })
        response = session.getresponse()
        assert (response.status, json.loads(response.read())) == (413, {'error':'clipboard_image_size'})
    finally:
        session.close()


def read_image(desk, width=None, error=None):
    desk.button.click()
    desk.panel.locator('#clipboard-receive-image').click()
    if error:
        expect(desk.status).to_contain_text(error)
        expect(desk.panel.locator('#clipboard-image')).to_be_hidden()
    else:
        expect(desk.status).to_contain_text('已读取图片')
        wait(lambda: desk.panel.locator('#clipboard-image').evaluate('image => image.naturalWidth') == width,
             'real browser decodes PNG')


def clipboard_pixels(page, expected):
    page.evaluate('''() => {
        const probe = document.createElement('textarea');
        probe.id = 'png-paste-probe';
        probe.addEventListener('paste', async event => {
            event.preventDefault();
            const file = Array.from(event.clipboardData.items)
                .find(item => item.kind === 'file' && item.type === 'image/png')?.getAsFile();
            if (!file) return;
            const bitmap = await createImageBitmap(file);
            const canvas = document.createElement('canvas');
            canvas.width = bitmap.width;
            canvas.height = bitmap.height;
            const context = canvas.getContext('2d');
            context.drawImage(bitmap, 0, 0);
            const bytes = context.getImageData(0, 0, canvas.width, canvas.height).data;
            const hash = await crypto.subtle.digest('SHA-256', bytes);
            probe.dataset.image = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
            bitmap.close();
        });
        document.body.append(probe);
    }''')
    probe = page.locator('#png-paste-probe')
    probe.focus()
    page.keyboard.press('Control+v')
    expect(probe).to_have_attribute('data-image', hashlib.sha256(expected).hexdigest(), timeout=8000)
    probe.evaluate('node => node.remove()')


def paste_and_send(desk, width):
    desk.button.click()
    desk.page.keyboard.press('Control+v')
    wait(lambda: desk.panel.locator('#clipboard-image').evaluate('image => image.naturalWidth') == width,
         'system clipboard PNG reached the draft')
    desk.panel.locator('#clipboard-send').click()
    expect(desk.status).to_contain_text('已发送')
    desk.close_panel()


def fixture_offer(desk, fixture, path, *mimes):
    desk.focus_window('org.luma.SelectionProtocol')
    old = fixture.wait(lambda state: state if state.get('keyboard_focus') else None, 'actual Wayland selection focus')
    desk.page.keyboard.press('Shift')
    fixture.wait(lambda state: state.get('input_serial') not in (0, old['input_serial']), 'fresh input serial')
    generation = desk.generation()
    fixture.command('offer', PNG, path, *mimes)
    wait(lambda: desk.generation() > generation, 'Wayland publishes PNG selection')


def wayland(desk, fixture, root, commands, record):
    page = desk.page
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=desk.base)
    path = root/'full.png'
    pixels = image(path, 960, 720)
    payload = path.read_bytes()
    assert 2_000_000 < len(payload) <= 4*1024*1024
    assert png_api(desk, 1, data=payload[:64], origin='http://localhost:1') == (403, {'error':'origin'})
    broken = payload[:-1]
    assert png_api(desk, 1, data=broken) == (400, {'error':'clipboard_image_format'})
    wide = root/'wide.png'
    Image.new('RGB', (4097, 1)).save(wide)
    assert png_api(desk, 1, data=wide.read_bytes()) == (400, {'error':'clipboard_image_format'})
    reject_announced_size(desk, 4*1024*1024+1)
    record('image uploads enforce the origin, PNG framing, dimensions and byte cap')

    fixture_offer(desk, fixture, path)
    page.evaluate('''() => {
        const create = URL.createObjectURL;
        URL.createObjectURL = blob => {
            URL.createObjectURL = create;
            window.previewPngDigest = blob.arrayBuffer().then(data => crypto.subtle.digest('SHA-256', data))
                .then(hash => Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join(''));
            return create(blob);
        };
    }''')
    read_image(desk, width=960)
    assert page.evaluate('previewPngDigest') == hashlib.sha256(payload).hexdigest()
    page.screenshot(path=str(root/'png-clipboard.png'))
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_contain_text('图片已复制到本机')
    desk.close_panel()
    clipboard_pixels(page, pixels)
    record('Wayland transfers a full-size PNG to the real Chromium system clipboard')

    paste_and_send(desk, 960)
    fixture.wait(lambda state: PNG in state.get('mimes', []), 'Wayland can paste browser PNG')
    destination = root/'imported.png'
    fixture.command('receive', PNG, destination, '0')
    fixture.wait(lambda state: state['receive']['eof'], 'full-size imported PNG ends', timeout=8)
    with Image.open(destination) as result:
        assert result.size == (960, 720) and result.convert('RGBA').tobytes() == pixels
    record('Chromium system paste delivers every decoded pixel to the Wayland client')

    fixture_offer(desk, fixture, path, 'application/x-luma-sensitive')
    read_image(desk, error='没有可传输的 PNG')
    desk.close_panel()
    record('a sensitive Wayland MIME marker suppresses browser PNG export')

    paste_and_send(desk, 960)
    fixture.wait(lambda state: PNG in state.get('mimes', []), 'retained browser image offer available')
    fixture.command('hold-offer')
    old_generation = desk.generation()
    desk.focus_window('org.luma.SelectionProtocol')
    page.keyboard.press('Meta+l')
    wait(lambda: (commands/'locked').exists(), 'real compositor lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locker owns keyboard')
    wait(lambda: desk.generation() > old_generation, 'lock removes browser image')
    read_image(desk, error='桌面已锁定')
    desk.close_panel()
    page.locator('canvas').focus()
    page.keyboard.press('a')
    page.keyboard.press('Enter')
    wait(lambda: (commands/'unlocked').exists(), 'real compositor unlock')
    read_image(desk, error='没有可传输的 PNG')
    desk.close_panel()
    desk.focus_window('org.luma.SelectionProtocol')
    destination = root/'revoked.png'
    fixture.command('receive-held', PNG, destination, '0')
    fixture.wait(lambda state: state['receive']['eof'], 'retained offer receives no PNG')
    assert destination.read_bytes() == b''
    record('lock revokes imported PNGs including the Wayland client’s retained offer')

    paste_and_send(desk, 960)
    old = desk.leases[-1]
    page.locator('#disconnect').click()
    wait(lambda: desk.owner()['phase'] == 'fenced', 'PNG browser lease retires')
    page.locator('#reconnect').click()
    desk.ready()
    assert desk.leases[-1] != old
    assert png_api(desk, 50, lease=old) == (409, {'error':'stale_connection'})
    read_image(desk, error='没有可传输的 PNG')
    desk.close_panel()
    record('a replacement lease cannot read the retired browser’s PNG')


def xwayland(desk, browser, session, root, record, firefox):
    path = root/'x11.png'
    pixels = image(path, 120, 80)
    data = path.read_bytes()
    if not firefox:
        desk.page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=desk.base)
    desk.focus_window('Luma X11 Probe')
    client = X11Selection(session['xwayland_display'], session['xwayland_authority'])
    read = desk.panel.locator('#clipboard-receive-image')
    copy = desk.panel.locator('#clipboard-copy')
    page = desk.page
    viewport = page.viewport_size
    body = desk.panel.locator('.dialog-body')
    layouts = []
    try:
        def request_png(short=False):
            source = client.create('PNG clipboard source')
            client.own(source)
            targets = wait(lambda: client.take(30, lambda event: event.owner == source and
                                            event.target == client.atom('TARGETS')), 'X11 advertises clipboard types')
            generation = desk.generation()
            client.targets(targets, [PNG])
            wait(lambda: desk.generation() > generation, 'XWayland PNG is published')
            desk.button.click()
            expect(desk.panel).to_be_visible()
            layout = clipboard_action_layout(desk.panel) if short else None
            if layout:
                assert len(layout['actions']) == 5 and all(button['hit'] for button in layout['actions']), layout
            read.focus()
            expect(read).to_be_focused()
            page.keyboard.press('Enter')
            request = wait(lambda: client.take(30, lambda event: event.owner == source and
                                                event.target == client.atom(PNG)), 'X11 reader requests PNG')
            return request, layout

        for width, height in ((220, 125), (320, 150)):
            page.set_viewport_size({'width': width, 'height': height})
            request, before = request_png(short=True)
            client.data(request, data)
            expect(desk.status).to_contain_text('已读取图片')
            expect(read).to_be_focused()
            preview = desk.panel.locator('#clipboard-image')
            wait(lambda: preview.evaluate('image => image.naturalWidth') == 120, 'PNG preview loads')
            body.evaluate('body => { body.scrollTop = 0; }')
            box = body.bounding_box()
            page.mouse.move(box['x'] + 2, box['y'] + box['height']/2)
            page.mouse.wheel(0, 480)
            after = wait(lambda: layout if (layout := clipboard_action_layout(desk.panel))['scroll'] > 0 else None,
                         'the short PNG clipboard scrolls with the wheel', 3)
            assert after['actions'] == before['actions'] and not after['horizontalOverflow'], (before, after)
            layouts.append(dict(viewport=[width, height], before=before, after=after))
            page.keyboard.press('Tab')
            expect(copy).to_be_focused()
            page.keyboard.press('Enter')
            expect(desk.status).to_contain_text('图片已复制到本机')
            desk.close_panel()
            clipboard_pixels(page, pixels)
            record(f'{width}×{height} clipboard keeps all actions reachable while scrolling and copies the real PNG')

        page.set_viewport_size({'width': 220, 'height': 125})
        paste_and_send(desk, 120)
        page.set_viewport_size(viewport)
        requestor = client.create('PNG clipboard requestor')
        desk.focus_window('Luma X11 Probe')
        client.convert(requestor, PNG)
        reply = wait(lambda: client.take(31, lambda event: event.requestor == requestor and
                                       event.target == client.atom(PNG)), 'X11 client reads browser PNG')
        assert reply.property
        image_data = client.property_value(requestor, reply.property)[2]
        with Image.open(BytesIO(image_data)) as received:
            assert received.convert('RGBA').tobytes() == pixels
        record('the real system clipboard PNG sends from the 220×125 panel back to XWayland')

        request_png()
        close = desk.panel.get_by_role('button', name='关闭')
        desk.page.keyboard.press('Shift+Tab')
        expect(close).to_be_focused()
        generation = desk.generation()
        client.own(0)
        wait(lambda: desk.generation() > generation, 'source is withdrawn during the PNG transfer')
        expect(desk.status).to_contain_text('读取未完成')
        expect(desk.panel.locator('#clipboard-image')).to_be_hidden()
        expect(close).to_be_focused()
        desk.close_panel()
        record('withdrawing the actual XWayland selection cancels the unfinished PNG transfer without stealing later focus')
    finally:
        client.close()
    return layouts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--session-root', type=Path, default=ROOT)
    scope.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    source, manifest, launch = args.session_root.resolve(strict=True), None, CLIPBOARD['LAUNCH']
    if args.installed_bundle:
        source, manifest, launch = CLIPBOARD['LOCK']['HELPERS']['installed_launch'](*args.installed_bundle)
        if args.profile and args.profile != manifest['profile']:
            parser.error('--profile must match the installed bundle')
    profile = manifest['profile'] if manifest else args.profile or 'debug'
    verification = ROOT / '.local/verification'
    verification.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='remote-clipboard-png-', dir=verification))
    print(root, flush=True)
    paths = ['crates/luma-compositor/src/'+name for name in ('clipboard_history.rs', 'control.rs', 'main.rs',
             'remote_clipboard.rs', 'remote_clipboard_png.rs')]
    paths += ['remote/'+name for name in ('clipboard_png.py', 'clipboard_buffer.py', 'gateway.py', 'input_owner.py',
              'index.html', 'style.css', 'viewer.js')]
    result = dict(passed=False, checks=[], source_sha256={
        name: hashlib.sha256((source/name).read_bytes()).hexdigest() for name in paths})
    if manifest:
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    home, run, commands = [root/name for name in ('home', 'session', 'commands')]
    home.mkdir()
    commands.mkdir()
    locker, _ = CLIPBOARD['LOCK']['build_fixture'](root)
    locker_entry = root/'locker'
    locker_entry.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
    locker_entry.chmod(0o700)
    flags = ['--profile', profile, '--with-remote-clipboard', '--remote-fixed-size', '--with-x11',
             '--session-locker', str(locker_entry)]
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    try:
        with sync_playwright() as playwright, launch(
            run, home, None, remote=True, extra_args=flags, session_root=source
        ) as (_, session), ControlClient(session['runtime']) as control:
            firefox = args.firefox_executable
            browser = BrowserFixture(run, playwright, firefox=bool(firefox), firefox_executable=firefox)
            try:
                result['browser'] = browser.browser.version
                desk = CLIPBOARD['Viewer'](browser.page, run, session, control)
                desk.page.goto((run/'remote-url').read_text().strip())
                desk.ready()
                browser.focus()
                if not firefox:
                    fixture_bin = build_client(root/'fixture')
                    with SelectionFixture(fixture_bin, session, run) as fixture:
                        wayland(desk, fixture, root, commands, record)
                result['short_layouts'] = xwayland(desk, browser, session, root, record, bool(firefox))
                assert not desk.errors, desk.errors
                digest = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
                assert digest == session['compositor_build']['sha256']
                result['running_core_sha256'] = digest
                result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            finally:
                browser.close()
        assert [path_identity(path) for path in refs] == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
