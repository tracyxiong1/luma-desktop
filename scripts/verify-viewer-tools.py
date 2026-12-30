#!/usr/bin/env python3
"""Verify viewer login, network stats and spectator overlays in a disposable desktop."""
import argparse
import json
import os
from pathlib import Path
import runpy
import secrets
import socket
import tempfile
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from remote_password import default_path, set_password
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def rotate(path):
    value = secrets.token_urlsafe(24)
    with patch('getpass.getpass', return_value=value):
        set_password(path)
    return value


def login(page, password, accepted=True):
    field = page.locator('#access-password')
    expect(field).to_be_visible(timeout=10000)
    field.fill(password)
    field.press('Enter')
    if accepted:
        expect(page.locator('body')).to_have_attribute('data-state', 'connected', timeout=18000)
    else:
        expect(page.locator('#password-feedback')).to_contain_text('Incorrect password')
        expect(field).to_have_value('')
        expect(field).to_have_attribute('type', 'password')
        expect(field).to_have_attribute('aria-invalid', 'true')
    assert password not in page.url


def fits(page, *selectors):
    for selector in selectors:
        control = page.locator(selector)
        expect(control).to_be_in_viewport(ratio=1)
        assert control.evaluate("""el => {
            const rect = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2));
        }"""), selector
    assert page.evaluate("""() => document.documentElement.scrollWidth <= innerWidth""")


def exercise(browser, run, path, password, base):
    errors = []
    owner = browser.new_page(locale='en-US', viewport=dict(width=1440, height=900), device_scale_factor=2)
    viewer = browser.new_page(locale='zh-CN', viewport=dict(width=780, height=570), has_touch=True)
    for page in (owner, viewer):
        page.set_default_timeout(10000)
        page.on('pageerror', lambda error: errors.append(error.name))
    metadata = json.loads((run/'remote.json').read_text())
    url = metadata['password_url']
    assert '#' not in url
    assert (run/'session.json').stat().st_mode & 0o077 == 0
    viewer.goto(url.split('?')[0] + '?lang=en')
    expect(viewer.locator('html')).to_have_attribute('lang', 'en')
    expect(viewer.locator('#access-password')).to_have_attribute('placeholder', 'Enter desktop password')
    # Also exercise the regular viewer, without the direct-desktop options.
    viewer.goto(url.split('?')[0])
    field = viewer.locator('#access-password')
    expect(field).to_be_focused()
    expect(viewer.locator('html')).to_have_attribute('lang', 'zh-CN')
    viewer.set_viewport_size(dict(width=360, height=640))
    fits(viewer, '#access-password', '#reveal-password', '#password-form button[type=submit]')
    viewer.screenshot(path=base/'login-phone.png', scale='css')
    field.fill('test')
    field.press('Tab')
    expect(viewer.get_by_label('显示密码')).to_be_focused()
    viewer.keyboard.press('Enter')
    expect(field).to_have_attribute('type', 'text')
    viewer.get_by_label('隐藏密码').click()
    expect(field).to_have_attribute('type', 'password')
    field.fill('')
    viewer.set_viewport_size(dict(width=320, height=240))
    fits(viewer, '#access-password', '#reveal-password', '#password-form button[type=submit]')
    viewer.screenshot(path=base/'login-short.png', scale='css')
    viewer.set_viewport_size(dict(width=780, height=570))
    owner.goto(url)
    expect(owner.locator('#access-password')).to_be_focused()
    expect(owner.locator('html')).to_have_attribute('lang', 'en')
    expect(owner.locator('#access-password')).to_have_attribute('placeholder', 'Enter desktop password')
    owner.screenshot(path=base/'login.png', scale='css')
    owner.get_by_label('Show password').click()
    login(owner, secrets.token_urlsafe(18), False)
    owner.screenshot(path=base/'login-error.png', scale='css')
    login(owner, password)
    print('Private verifier and password-only URL work', flush=True)
    owner.locator('#quality-open').click()
    owner.wait_for_function("""() => ['rtt', 'rate', 'fps', 'size'].every(
        name => /[0-9]/.test(document.getElementById('quality-' + name).textContent))""")
    owner.wait_for_function("""() => document.getElementById('quality-trend')
        .getAttribute('d').split('L').length >= 5""")
    owner.screenshot(path=base/'quality-wide.png', scale='css')
    owner.locator('#quality-panel').screenshot(path=base/'quality.png')
    expect(owner.get_by_label('Close network quality')).to_be_focused()
    owner.keyboard.press('Escape')
    expect(owner.locator('#quality-panel')).to_be_hidden()
    expect(owner.locator('#quality-open')).to_be_focused()
    viewer.goto((run/'remote-url').read_text().strip())
    expect(viewer.locator('#request-watch')).to_be_visible()
    fits(viewer, '#request-watch', '#request-control', '#reconnect')
    viewer.screenshot(path=base/'busy.png', scale='css')
    viewer.locator('#request-watch').click()
    expect(owner.locator('#allow-request')).to_be_visible()
    fits(owner, '#decline-request', '#allow-request')
    expect(owner.locator('#allow-request')).to_have_text('Allow viewing')
    expect(viewer.locator('#withdraw-request')).to_have_text('取消请求')
    expect(viewer.locator('#join-context')).to_contain_text(owner.locator('#request-number').inner_text())
    owner.screenshot(path=base/'request.png', scale='css')
    owner.locator('#allow-request').click()
    ink = viewer.locator('#shared-view .ink-layer')
    expect(ink).to_be_visible()
    expect(viewer.locator('#desktop canvas')).to_have_count(0)
    box = ink.bounding_box()
    canvas = owner.locator('#desktop canvas')
    desktop = canvas.bounding_box()
    assert abs(box['width']/box['height'] - desktop['width']/desktop['height']) < .01
    ink.click(position=dict(x=box['width']*.35, y=box['height']*.4))
    spot = owner.locator('#desktop .ink-strokes.peer .ink-spot')
    expect(spot).to_be_visible()
    point = spot.bounding_box()
    for axis, size, ratio in [('x', 'width', .35), ('y', 'height', .4)]:
        assert abs((point[axis]+point[size]/2-desktop[axis])/desktop[size] - ratio) < .01
    expect(spot).to_be_hidden(timeout=4000)
    viewer.locator('#pen-tool').click()
    owner_ink = owner.locator('#desktop .ink-layer')

    def draw():
        # Clearing a board replaces both layers asynchronously. Measure the
        # current viewer layer after the translated controls have settled.
        expect(ink).to_be_visible()
        box = ink.bounding_box()
        x, y = box['x']+box['width']*.36, box['y']+box['height']*.4
        viewer.mouse.move(x, y)
        viewer.mouse.down()
        viewer.mouse.move(x+85, y+56, steps=12)
        viewer.mouse.move(x+160, y-20, steps=12)
        viewer.mouse.up()
        stroke = ink.locator('.local path').first.get_attribute('d')
        assert stroke and len(stroke) > 80, 'the viewer drew a complete stroke'
        expect(owner_ink.locator('.peer path').first).to_have_attribute('d', stroke, timeout=10000)

    draw()
    fits(viewer, '#point-tool', '#pen-tool', '#undo-ink', '#clear-ink', '#request-control', '#stop-watching')
    fits(owner, '#clear-shared-ink', '#stop-sharing')
    viewer.screenshot(path=base/'spectator.png', scale='css')
    owner.screenshot(path=base/'owner.png', scale='css')
    assert owner.locator('#desktop .ink-layer').evaluate("e => getComputedStyle(e).pointerEvents === 'none'")
    viewer.locator('#undo-ink').click()
    expect(owner.locator('#desktop .ink-strokes.peer path').last).to_have_attribute('d', '')
    draw()
    revision = ink.get_attribute('data-revision')
    owner_revision = owner_ink.get_attribute('data-revision')
    viewer.locator('#clear-ink').click()
    expect(ink).not_to_have_attribute('data-revision', revision)
    expect(owner_ink).not_to_have_attribute('data-revision', owner_revision)
    expect(ink).to_be_visible()
    expect(owner.locator('#desktop .ink-strokes.peer path').last).to_have_attribute('d', '')
    draw()
    viewer.set_viewport_size(dict(width=360, height=640))
    fits(viewer, '#point-tool', '#pen-tool', '#undo-ink', '#clear-ink', '#request-control', '#stop-watching')
    viewer.screenshot(path=base/'narrow.png', scale='css')
    viewer.set_viewport_size(dict(width=640, height=320))
    fits(viewer, '#point-tool', '#pen-tool', '#undo-ink', '#clear-ink', '#request-control', '#stop-watching')
    assert viewer.locator('#shared-view').bounding_box()['height'] >= 260
    viewer.screenshot(path=base/'landscape.png', scale='css')
    owner.locator('#clear-shared-ink').click()
    expect(owner.locator('#clear-shared-ink')).to_be_hidden()
    expect(viewer.locator('#clear-ink')).to_be_disabled()
    expect(viewer.locator('#annotation-tools')).to_be_visible()
    expect(viewer.locator('#shared-view .local path').last).to_have_attribute('d', '')
    # Exercise touch input and keep the owner's stop and clear buttons reachable
    # when both viewers are narrow and sharing the new output layout.
    owner.set_viewport_size(dict(width=320, height=640))
    viewer.set_viewport_size(dict(width=320, height=640))
    # Luma enforces a minimum logical width, so even a portrait phone can
    # have a landscape output. Check the actual desktop rather than the viewport.
    owner.wait_for_function("""() => {
        const canvas = document.querySelector('#desktop canvas');
        return document.body.dataset.state === 'connected' && canvas && canvas.width/canvas.height < 1.25;
    }""", timeout=15000)
    resized = canvas.bounding_box()
    viewer.wait_for_function("""ratio => {
        const image = document.getElementById('shared-frame');
        return image.complete && image.naturalWidth > 0 && Math.abs(image.naturalWidth/image.naturalHeight - ratio) < .01;
    }""", arg=resized['width']/resized['height'], timeout=15000)
    viewer.locator('#pen-tool').tap()
    ink.tap(position=dict(x=95, y=110))
    expect(owner.locator('#clear-shared-ink')).to_be_visible()
    owner.screenshot(path=base/'owner-phone.png', scale='css')
    fits(owner, '#clear-shared-ink', '#stop-sharing', '#disconnect', '#display-options', '#more-options')
    assert owner.locator('header .actions').evaluate('el => el.scrollWidth === el.clientWidth')
    fits(viewer, '#point-tool', '#pen-tool', '#undo-ink', '#clear-ink', '#request-control', '#stop-watching')
    viewer.locator('#undo-ink').tap()
    expect(owner.locator('#clear-shared-ink')).to_be_hidden()
    owner.locator('#stop-sharing').click()
    expect(viewer.locator('#annotation-tools')).to_be_hidden()
    expect(owner.locator('.ink-layer')).to_have_count(0)
    expect(viewer.locator('.ink-layer')).to_have_count(0)
    print('Network stats, cross-DPR pointing, ink, undo, clear and stop passed', flush=True)
    viewer.close()
    new_password = rotate(path)
    wait(lambda: SESSION['read'](run/'remote.json').get('pid') not in (None, metadata['pid']),
         'new gateway after password rotation', 12)
    owner.goto(url)
    login(owner, password, False)
    login(owner, new_password)
    owner.set_viewport_size(dict(width=360, height=640))
    owner.locator('#more-options').click()
    owner.locator('#quality-open').click()
    expect(owner.locator('#quality-panel')).to_be_in_viewport()
    owner.wait_for_function("() => /[0-9]/.test(document.getElementById('quality-rate').textContent)")
    owner.screenshot(path=base/'quality-phone.png', scale='css')
    owner.get_by_label('Close network quality').click()
    expect(owner.locator('#more-options')).to_be_focused()
    assert not errors, errors
    print('Rotation signs out the old browser; only the updated password works', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox', action='store_true')
    parser.add_argument('--hosted', action='store_true', help='use the release desktop without XWayland or IME')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    base = Path(tempfile.mkdtemp(prefix='viewer-tools-', dir=parent))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    with patch.dict(os.environ, HOME=str(home)):
        path = base/'verifier.json' if args.firefox else default_path()
    launcher = [str(ROOT/'luma'), 'desktop']
    login_args = ['--password-file', str(path)] if args.firefox else ['--password']
    if args.hosted:
        launcher = None
        login_args = ['--direct-desktop', '--profile', 'release', '--remote-password-file', str(path)]
    password = rotate(path)
    with socket.create_server(('127.0.0.1', 0)) as listener:
        port = listener.getsockname()[1]
    try:
        with (SESSION['launch'](run, home, None, demo=False, launcher=launcher,
                                extra_args=[*login_args, '--remote-port', str(port)]),
              sync_playwright() as driver,
              (driver.firefox.launch() if args.firefox else driver.chromium.launch(
                  executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'))) as browser):
            exercise(browser, run, path, password, base)
    finally:
        path.unlink(missing_ok=True)
    (base/'result.json').write_text(json.dumps(dict(passed=True, firefox=args.firefox)) + '\n')
    print('CI_VIEWER_TOOLS password network annotation rotation', flush=True)


if __name__ == '__main__':
    main()
