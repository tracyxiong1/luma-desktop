"""Exercise browser presentation switching with a real authenticated RFB input lease."""

import base64
from contextlib import contextmanager, ExitStack
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

from validation import wait
from video_metrics import barcode
from webrtc_compare import browser_frame

PROTOTYPE = Path(__file__).with_name('webrtc-presentation.js')
STALL_MS = 850


@contextmanager
def capture_browser_frames(browser_page, point):
    """Sample actual Chromium compositor output at a point inside the Qt fixture."""
    cdp = browser_page.context.new_cdp_session(browser_page)
    viewport = browser_page.viewport_size
    sampled = []

    def frame(event):
        with Image.open(BytesIO(base64.b64decode(event['data']))) as image:
            x = round(point[0] * image.width / viewport['width'])
            y = round(point[1] * image.height / viewport['height'])
            sampled.append(min(image.convert('RGB').getpixel((x, y))))
        cdp.send('Page.screencastFrameAck', {'sessionId': event['sessionId']})

    cdp.on('Page.screencastFrame', frame)
    cdp.send('Page.startScreencast', {'format': 'jpeg', 'quality': 70, 'maxWidth': 720, 'maxHeight': 520})
    try:
        yield sampled
    finally:
        cdp.send('Page.stopScreencast')
        cdp.detach()


def pixel_stripe(shot, canvas_box, geometry):
    x = round(canvas_box['x'] + geometry['x'] + 30)
    y = round(canvas_box['y'] + geometry['y'] + 362)
    return sum(abs(red - blue) for red, _, blue in
               shot.convert('RGB').crop((x, y, x + 32, y + 1)).getdata()) / 32


def exercise(page, media, playing, paused, output, get_geometry, size, sockets):
    canvas = page.locator('#desktop canvas')
    canvas_box = canvas.bounding_box()
    geometry = get_geometry()

    def point(x, y):
        box = canvas.bounding_box()
        return (box['x'] + (geometry['x'] + x) * box['width'] / size[0],
                box['y'] + (geometry['y'] + y) * box['height'] / size[1])

    def key():
        location = point(400, 60)
        assert page.evaluate('([x, y]) => document.elementFromPoint(x, y)?.tagName', location) == 'CANVAS'
        page.mouse.click(*location)
        page.keyboard.press('Space')

    def marker(number, video=False):
        path = 'VP8' if video else 'RFB'
        wait(lambda: barcode(browser_frame(page, video), geometry, 1) == number, f'{path} marker {number}')

    def snapshot():
        return page.evaluate('presentation.snapshot()')

    def shot(label):
        png = page.screenshot(path=str(output / f'{label}.png'))
        return pixel_stripe(Image.open(BytesIO(png)), canvas_box, geometry)

    key()
    marker(1)
    page.evaluate(PROTOTYPE.read_text(), STALL_MS)
    page.evaluate('presentation.select()')
    assert snapshot() == {'mode': 'rfb', 'requested': True, 'lastFrame': None,
                          'closed': False, 'transitions': []}
    key()
    marker(2)
    stripe_rfb = shot('01-rfb-before-video')

    with ExitStack() as active_media:
        with capture_browser_frames(page, point(650, 100)) as samples:
            pipeline = active_media.enter_context(media(page))
            wait(lambda: snapshot()['mode'] == 'video', 'VP8 presentation is visible', 5)
            marker(2, video=True)
            stripe_video = shot('02-video')
            assert stripe_rfb >= 200 and stripe_video <= stripe_rfb / 2, (stripe_rfb, stripe_video)

            key()
            marker(3)
            marker(3, video=True)
            page.evaluate('presentation.showRfb()')
            assert snapshot()['mode'] == 'rfb'
            stripe_restored = shot('03-rfb-restored')
            assert stripe_restored == stripe_rfb
            assert get_geometry()['id'] == geometry['id'] and len(sockets) == 1

            page.evaluate('presentation.select()')
            wait(lambda: snapshot()['mode'] == 'video', 'VP8 presentation is visible', 5)
            assert pipeline.set_state(paused).value_nick != 'failure'
            wait(lambda: snapshot()['mode'] == 'rfb', 'stalled video falls back to RFB', 3.5)
            fallback = snapshot()
            fell_back_ms = fallback['transitions'][-1]['at'] - fallback['lastFrame']
            assert fallback['transitions'][-1]['reason'] == 'video-stalled'
            assert STALL_MS <= fell_back_ms < STALL_MS + 400, fallback
            key()
            marker(4)
            assert shot('04-rfb-after-stall') == stripe_rfb

            assert pipeline.set_state(playing).value_nick != 'failure'
            marker(4, video=True)
            assert snapshot()['mode'] == 'rfb' and not snapshot()['requested']

        assert len(samples) >= 4 and min(samples) >= 190, samples

        page.evaluate('presentation.select()')
        wait(lambda: snapshot()['mode'] == 'video', 'VP8 presentation is visible', 5)
        page.set_viewport_size({'width': size[0] - 160, 'height': size[1] + 120})
        page.locator('#fit').check()
        wait(lambda: page.evaluate("""width => {
          const a = document.querySelector('#desktop canvas').getBoundingClientRect();
          const v = document.querySelector('video').getBoundingClientRect();
          return Math.abs(a.width - v.width) < 0.1 && Math.abs(a.left - v.left) < 0.1 &&
            Math.abs(a.height - v.height) < 0.1 && Math.abs(a.top - v.top) < 0.1 && a.width < width;
        }""", size[0]), 'video fits the same bounds as the RFB canvas')
        key()
        marker(5)
        marker(5, video=True)
        final_geometry = get_geometry()
        assert final_geometry['id'] == geometry['id'] and final_geometry['pid'] == geometry['pid']
        assert len(sockets) == 1 and page.locator('body').get_attribute('data-state') == 'connected'
        page.locator('#disconnect').click()
        wait(lambda: page.evaluate("presentation.snapshot().closed && peer.connectionState === 'closed'"),
             'video peer closes with the original RFB lease')
        terminal = snapshot()
        assert terminal['mode'] == 'rfb' and terminal['transitions'][-1]['reason'] == 'rfb-unavailable'
        assert page.locator('video').count() == 0

    return {'canvas': list(size), 'trusted_marker_inputs': [2, 3, 4, 5], 'same_rfb_socket': True,
            'same_window_process': True, 'fit_alignment': True, 'peer_retired_with_rfb': True,
            'video_stall_ms': fell_back_ms, 'browser_frames_sampled': len(samples),
            'minimum_background_rgb': min(samples), 'stripe_rgb_separation': {
                'rfb': stripe_rfb, 'vp8': stripe_video, 'restored_rfb': stripe_restored},
            'transitions': terminal['transitions']}


def verify_switch(playwright, media, playing, paused, browser_env, run, output, get_geometry, size):
    browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', env=browser_env,
        args=['--disable-features=WebRtcHideLocalIpsWithMdns', '--allow-loopback-in-peer-connection'])
    try:
        page = browser.new_page(viewport={'width': size[0] + 160, 'height': size[1] + 120})
        sockets = []

        def connected(socket):
            if urlsplit(socket.url).path == '/websocket':
                sockets.append(socket)

        page.on('websocket', connected)
        page.goto((run / 'remote-url').read_text().strip())
        page.locator('body[data-state=connected] #desktop canvas').wait_for()
        wait(lambda: len(sockets) == 1, 'authenticated RFB input lease')
        return {'browser': browser.version,
                'switch': exercise(page, media, playing, paused, output, get_geometry, size, sockets)}
    finally:
        browser.close()
