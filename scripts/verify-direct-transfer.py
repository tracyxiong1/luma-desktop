#!/usr/bin/env python3
"""Verify the clipboard and file panels on the daily --direct-desktop HD path."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import traceback
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_remote import wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
PNG = runpy.run_path(str(ROOT / 'scripts/verify-remote-clipboard-png.py'))
CLIPBOARD = PNG['CLIPBOARD']
SESSION = CLIPBOARD['LOCK']['HELPERS']


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def connection(desk, viewer):
    owner, session = desk.owner(), desk.session
    assert owner['phase'] == 'active' and owner['delivery'] == 'control'
    assert owner['source_epoch'] == session['remote_input_source']
    assert owner['owner_pid'] == session['remote']['pid']
    assert owner['browser_lease'] and desk.leases == [owner['browser_lease']]
    assert link_mode(desk.page.url) == 'hd' and not urlsplit(desk.page.url).fragment
    state = viewer.read('hd')
    output, = desk.control.state()['state']['outputs']
    assert output['configuration_id'] == output['presented_configuration_id']
    assert state['dpr'] == output['scale'] == 2
    assert state['width'] == output['physical_width'] == 2 * output['width'] > 0
    assert state['height'] == output['physical_height'] == 2 * output['height'] > 0
    return dict(viewer=state, scale=output['scale'], owner_generation=owner['owner_generation'],
                lease_generation=owner['lease_generation'])


def receive(fixture, mime, destination, generation):
    # Sending must replace the original offer. Reading that same offer back
    # would incorrectly pass even if nothing arrived from the browser.
    fixture.wait(lambda s: s['offer_generation'] > generation and not s['source']['offered']
                 and mime in s['mimes'], 'replacement selection from the browser')
    fixture.command('receive', mime, destination, '0')
    fixture.wait(lambda s: s['receive']['eof'], 'complete Wayland selection')
    transfer = fixture.state()['receive']
    assert not transfer['error'] and transfer['bytes'] == destination.stat().st_size


def clipboard(desk, fixture, root, checks):
    text = 'Direct HD → 浏览器\n回到 Wayland'
    plain, png = root/'offer.txt', root/'offer.png'
    plain.write_bytes(text.encode())
    pixels = PNG['image'](png, 320, 180)
    mime = CLIPBOARD['MIME']
    page = desk.page

    # Publish both representations with a real keyboard serial. The browser
    # must select the requested format each time.
    PNG['fixture_offer'](desk, fixture, png, mime, plain)
    assert desk.receive_text() == text
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_contain_text('已复制到本机')
    desk.close_panel()
    previous = fixture.command('sync')['offer_generation']
    desk.button.click()
    page.keyboard.press('Control+v')
    expect(desk.field).to_have_value(text)
    desk.panel.locator('#clipboard-send').click()
    expect(desk.status).to_contain_text('已发送')
    desk.close_panel()
    destination = root/'received.txt'
    receive(fixture, mime, destination, previous)
    assert destination.read_bytes() == text.encode()
    checks['utf8_round_trip'] = dict(bytes=len(text.encode()), sha256=digest(destination))

    PNG['fixture_offer'](desk, fixture, png, mime, plain)
    PNG['read_image'](desk, width=320)
    desk.panel.locator('#clipboard-copy').click()
    expect(desk.status).to_contain_text('图片已复制到本机')
    desk.close_panel()
    previous = fixture.command('sync')['offer_generation']
    PNG['paste_and_send'](desk, 320)
    destination = root/'received.png'
    receive(fixture, 'image/png', destination, previous)
    with Image.open(destination) as received:
        assert received.format == 'PNG' and received.size == (320, 180)
        assert received.convert('RGBA').tobytes() == pixels
    checks['png_round_trip'] = dict(width=320, height=180, rgba_sha256=hashlib.sha256(pixels).hexdigest())

    PNG['fixture_offer'](desk, fixture, png, mime, plain, 'application/x-luma-sensitive')
    assert desk.receive_text('没有可传输') == ''
    desk.close_panel()
    PNG['read_image'](desk, error='没有可传输的 PNG')
    desk.close_panel()
    checks['sensitive_formats_blocked'] = True


def files(page, root, run, checks):
    inbox, outbox, staging = (run/'remote-files'/part for part in ('Inbox', 'Outbox', '.staging'))
    assert not any(inbox.iterdir()) and not any(outbox.iterdir())
    source = root/'本机上传.bin'
    source.write_bytes(bytes(range(256)) * 400)
    page.locator('#files-open').click()
    panel = page.locator('#files-panel')
    status = panel.locator('#files-status')
    expect(status).to_contain_text('没有可下载')
    panel.locator('#files-input').set_input_files(source)
    assert not any(inbox.iterdir())
    panel.locator('#files-upload').click()
    expect(status).to_contain_text('已存入远端 Remote Inbox')
    incoming = inbox/source.name
    assert incoming.read_bytes() == source.read_bytes() and not any(staging.iterdir())
    checks['upload'] = dict(bytes=incoming.stat().st_size, sha256=digest(incoming))

    # Use a distinct name and content so a cached upload cannot pass.
    outgoing = outbox/'远端下载.bin'
    outgoing.write_bytes(b'Luma HD\x00' + incoming.read_bytes()[::-1])
    panel.locator('#files-refresh').click()
    button = panel.locator('#files-outbox').get_by_role('button', name=outgoing.name, exact=True)
    expect(button).to_be_enabled()
    with page.expect_download(timeout=15000) as pending:
        button.click()
    download = pending.value
    assert download.suggested_filename == outgoing.name
    saved = root/download.suggested_filename
    download.save_as(saved)
    assert saved.read_bytes() == outgoing.read_bytes()
    checks['download'] = dict(bytes=saved.stat().st_size, sha256=digest(saved))
    page.keyboard.press('Escape')
    expect(panel).to_be_hidden()


def exercise(driver, args, root, report):
    product, manifest, launch = ROOT, None, SESSION['launch']
    flags = ['--direct-desktop', '--with-remote-clipboard', '--with-remote-files']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
        profile = manifest['profile']
        report['installed_bundle'] = {k: manifest[k] for k in ('name', 'commit', 'profile', 'payload')}
    else:
        profile = args.profile
        flags += ['--profile', profile]
    home, run, browser_home = root/'home', root/'session', root/'browser-home'
    home.mkdir(mode=0o700)
    (browser_home/'Downloads').mkdir(parents=True)
    client = build_client(root/'fixture')
    headless = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))
    with launch(run, home, None, demo=False, extra_args=flags) as (process, session), \
            ControlClient(session['runtime']) as control:
        assert process.pid == session['session_pid']
        core = Path('/proc', str(session['compositor_pid']), 'exe')
        assert core.resolve(strict=True) == (product/'target'/profile/'luma-compositor').resolve(strict=True)
        report['running_core_sha256'] = digest(core)
        assert report['running_core_sha256'] == session['compositor_build']['sha256']
        report['render_backend'] = headless['check_backend'](run, session, control)
        report['capture'] = check_capture(session, 'headless', product, manifest)
        link = (run/'remote-url').read_text().strip()
        assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
        firefox = args.firefox_executable
        with closing(BrowserFixture(run, driver, size=(1024, 768), device_scale_factor=2,
                                    environment={'HOME': str(browser_home)}, firefox=bool(firefox),
                                    firefox_executable=firefox)) as browser, \
                closing(ViewerMeasurement(browser.page)) as viewer:
            assert browser.browser.browser_type.name == report['browser']
            binary = firefox or Path('/proc', str(browser.children[-1].pid), 'exe')
            report.update(version=browser.browser.version, browser_sha256=digest(binary))
            desk = CLIPBOARD['Viewer'](browser.page, run, session, control)
            desk.page.goto(link)
            desk.ready()
            browser.focus()
            report['connection'] = connection(desk, viewer)
            wait_for_frame_encoding(run/'remote-exporter-1.log', 'tight')
            report['encoding'] = 'tight'
            with SelectionFixture(client, session, run) as fixture:
                clipboard(desk, fixture, root, report['checks'])
            files(desk.page, root, run, report['checks'])
            assert connection(desk, viewer) == report['connection'] and not desk.errors
            report['same_lease'] = True
    assert process.returncode == 0 and not (run/'remote-url').exists()
    report['cleanup'] = True
    if manifest:
        from releasectl import Releases
        store, name = args.installed_bundle
        assert Releases(Path(store)).validate(name) == (product, manifest)
        report['sealed_after_run'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    target.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--firefox-executable', type=Path, help='use the M4 Playwright Firefox fixture')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.firefox_executable:
        args.firefox_executable = args.firefox_executable.resolve(strict=True)
    root = ROOT/'.local/verification'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='direct-transfer-', dir=root)).resolve(strict=True)
    print(base, flush=True)
    report = dict(passed=False, gpu_validation=False, browser='firefox' if args.firefox_executable else 'chromium',
                  checks={}, verifier_sha256=digest(Path(__file__)))
    try:
        with sync_playwright() as driver:
            exercise(driver, args, base, report)
        report['passed'] = True
    except Exception as error:
        # Browser and session exceptions may include a private URL or lease.
        report['failure'] = dict(kind=type(error).__name__,
                                 frames=[f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)])
        print(report['failure'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2) + '\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
