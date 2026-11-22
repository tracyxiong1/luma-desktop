"""Verify the product WebRTC controls and lease-owned worker on a private link."""

import json
import os
from pathlib import Path
import re
import signal
import socket
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from validation import wait
from video_metrics import barcode
from webrtc_compare import browser_frame

ADDRESS = '198.18.0.1'


def bound_udp_addresses(pid):
    process = Path('/proc', str(pid))
    sockets = set()
    for fd in (process / 'fd').iterdir():
        try:
            name = os.readlink(fd)
        except FileNotFoundError:
            continue
        if name.startswith('socket:['):
            sockets.add(name[8:-1])
    return {row[1].split(':', 1)[0] for table in ('udp', 'udp6')
            for line in (process / 'net' / table).read_text().splitlines()[1:]
            if (row := line.split())[9] in sockets}


def process_live(pid):
    try:
        return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1][0] != 'Z'
    except FileNotFoundError:
        return False


def verify_media_runtime(pid, runtime, registry):
    maps = Path(f'/proc/{pid}/maps').read_text().splitlines()
    library_names = ('libgstreamer-1.0.so.', 'libgstwebrtc.so', 'libgstcoreelements.so', 'libnice.so.')
    for name in library_names:
        paths = {Path(fields[-1]) for line in maps if len(fields := line.split(maxsplit=5)) == 6
                 and Path(fields[-1]).name.startswith(name)}
        assert len(paths) == 1 and all(path.is_relative_to(runtime) for path in paths), (name, paths)
    env = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    assert b'GST_REGISTRY=' + os.fsencode(registry) in env and registry.is_file()


def verify_gateway(playwright, env, run, output, get_geometry, commands, runtime):
    browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', env=env)
    try:
        page = browser.new_page(viewport={'width': 1440, 'height': 920})
        link = (run / 'remote-url').read_text().strip()
        base = link.split('/#', 1)[0]
        offers, replies, leases = [], [], []
        gate_events = run / 'remote-input.jsonl'

        def post(path, payload, origin=base):
            return page.request.post(base + path, headers={'Origin': origin}, data=payload)

        assert post('/video/offer', {}).status == 403
        assert post('/video/watch', {}).status == 403
        assert post('/video/offer', {}, 'https://example.invalid').status == 403
        assert 'video' not in page.request.get(base + '/session').json()

        def socket_opened(socket):
            url = urlsplit(socket.url)
            if url.path == '/websocket':
                leases.append(parse_qs(url.query)['lease'][0])

        def request_sent(request):
            if urlsplit(request.url).path == '/video/offer':
                offers.append(request.post_data_json)

        def response_received(response):
            if urlsplit(response.url).path == '/video/offer':
                replies.append(response.status)

        page.on('websocket', socket_opened)
        page.on('request', request_sent)
        page.on('response', response_received)
        page.goto(link)
        canvas = page.locator('body[data-state=connected] #desktop canvas')
        canvas.wait_for()
        button = page.locator('#video-mode')
        assert button.is_visible()
        assert page.request.get(base + '/session').json()['video'] == {'address': ADDRESS}
        assert post('/video/offer', {'lease': str(uuid4())}).status == 409

        def events(name):
            return [item for line in gate_events.read_text().splitlines()
                    if (item := json.loads(line))['event'] == name]

        workers = []

        def start():
            button.click()
            try:
                wait(lambda: button.get_attribute('aria-pressed') == 'true', 'visible direct video', 12)
            except AssertionError as error:
                raise AssertionError(f'{error}; HTTP statuses={replies}; '
                                     f'status={page.locator("#video-status").text_content()}') from error
            worker = events('video_started')[-1]['pid']
            assert worker not in workers and Path(f'/proc/{worker}').exists()
            addresses = bound_udp_addresses(worker)
            assert addresses == {socket.inet_aton(ADDRESS)[::-1].hex().upper()}, addresses
            verify_media_runtime(worker, runtime, run / 'remote-video-registry.bin')
            workers.append(worker)

        def stopped(worker):
            wait(lambda: not Path(f'/proc/{worker}').exists()
                 and any(event['pid'] == worker for event in events('video_stopped')), 'video worker reaped')
            wait(lambda: not page.locator('video').count(), 'browser withdraws the video plane')

        def key(sequence, with_video):
            geometry = get_geometry()
            box = canvas.bounding_box()
            width, height = canvas.evaluate('node => [node.width, node.height]')
            point = (box['x'] + (geometry['x'] + 400) * box['width'] / width,
                     box['y'] + (geometry['y'] + 60) * box['height'] / height)
            assert page.evaluate('([x, y]) => document.elementFromPoint(x, y)?.tagName', point) == 'CANVAS'
            page.mouse.click(*point)
            page.keyboard.press('Space')
            wait(lambda: barcode(browser_frame(page, False), get_geometry(), 1) == sequence, 'RFB frame from real input')
            if with_video:
                wait(lambda: barcode(browser_frame(page, True), get_geometry(), 1) == sequence, 'VP8 frame from real input')

        key(1, False)
        original = get_geometry()
        start()
        key(2, True)
        page.screenshot(path=str(output / '01-direct-video.png'))
        initial = offers[0]
        rejected = {**initial, 'id': str(uuid4()),
                    'offer': re.sub(r'(a=candidate:[^\r\n]* )' + re.escape(ADDRESS) + r' ',
                                    r'\g<1>192.0.2.1 ', initial['offer'])}
        assert rejected['offer'] != initial['offer']
        forbidden = post('/video/offer', rejected)
        assert forbidden.status == 400 and forbidden.json()['error'] == 'video_candidate'

        button.click()
        stopped(workers[-1])
        start()
        obsolete = {key: initial[key] for key in ('lease', 'id', 'sequence')}
        assert post('/video/stop', obsolete).status == 200
        assert Path(f'/proc/{workers[-1]}').exists()
        assert post('/video/offer', initial).json()['error'] == 'stale_video'
        key(3, True)

        page.set_viewport_size({'width': 1120, 'height': 920})
        page.locator('#resize').check()
        stopped(workers[-1])
        wait(lambda: canvas.count() == 1 and canvas.evaluate('node => node.width') == 1120
             and button.is_visible(), 'real remote output resize')
        key(4, False)
        start()
        assert page.locator('video').evaluate('node => node.videoWidth') == 1120
        key(5, True)
        assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
        assert len(leases) == 1
        page.screenshot(path=str(output / '02-resized-direct-video.png'))

        canvas.focus()
        locked_at = time.monotonic()
        page.keyboard.press('Meta+l')
        wait(lambda: (commands / 'locked').exists(), 'session locked with the media worker active')
        wait(lambda: page.locator('#video-status').text_content() == '实时画面已结束，继续显示无损画面。'
             and not page.locator('video').count(), 'lease notification withdraws the video plane')
        lock_notice_ms = round((time.monotonic() - locked_at) * 1000, 1)
        (commands / 'draw').touch()
        wait(lambda: (commands / 'keyboard').exists(), 'locker receives the original input focus')
        stopped(workers[-1])
        locked = {**offers[-1], 'id': str(uuid4()), 'sequence': offers[-1]['sequence'] + 1}
        rejection = post('/video/offer', locked)
        assert rejection.status == 409 and rejection.json()['error'] == 'video_locked'
        with page.expect_response(lambda response: urlsplit(response.url).path == '/video/offer') as rejected:
            button.click()
        assert rejected.value.status == 409
        wait(lambda: not page.locator('video').count(), 'locked viewer keeps the lossless fallback')
        canvas.focus()
        page.keyboard.press('a')
        page.keyboard.press('Enter')
        wait(lambda: (commands / 'unlocked').exists(), 'actual locker authorizes unlock')
        assert len(events('video_started')) == len(workers)
        start()
        key(6, True)

        canceled = {**offers[-1], 'id': str(uuid4()), 'sequence': offers[-1]['sequence'] + 1}
        assert post('/video/stop', {key: canceled[key] for key in ('lease', 'id', 'sequence')}).status == 200
        assert post('/video/offer', canceled).json()['error'] == 'stale_video'
        assert Path(f'/proc/{workers[-1]}').exists()
        page.locator('#disconnect').click()
        stopped(workers[-1])
        assert post('/video/offer', offers[-1]).status == 409
        assert button.is_disabled()

        page.locator('#reconnect').click()
        canvas.wait_for()
        start()
        key(7, True)
        gateway = json.loads((run / 'remote.json').read_text())['pid']
        cmdline = Path(f'/proc/{gateway}/cmdline').read_bytes().split(b'\0')
        assert b'remote/gateway.py' in cmdline
        assert cmdline[cmdline.index(b'--run') + 1] == os.fsencode(run)
        os.kill(gateway, signal.SIGKILL)
        wait(lambda: not process_live(workers[-1]), 'media worker exits with its crashed gateway')
        page.locator('body[data-state=disconnected], body[data-state=lost]').wait_for()
        wait(lambda: not page.locator('video').count(), 'browser withdraws video after gateway failure')
        assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
        return {'browser': browser.version, 'wire_signaling': {'workers_started': len(workers),
                'worker_exit_after_stop_resize_and_disconnect': True, 'one_rfb_websocket': True,
                'trusted_input_markers': [1, 2, 3, 4, 5, 6, 7], 'resized_width': 1120,
                'lock_reaps_worker_and_blocks_offers': True,
                'lock_notice_to_rfb_ms': lock_notice_ms,
                'worker_exits_on_gateway_crash': True, 'udp_bound_only_to_configured_address': True,
                'worker_uses_selected_media_runtime_and_session_registry': True,
                'authentication_origin_candidate_and_stale_attempt_checks': True}}
    finally:
        browser.close()
