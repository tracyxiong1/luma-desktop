"""Verify the product WebRTC controls and lease-owned worker on a private link."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import Error as BrowserError

from network_fault import FaultProxy
from validation import wait
from video_metrics import barcode
from webrtc_compare import browser_frame
from webrtc_network import (ADDRESS, BROWSER_ADDRESS, TURN_DESKTOP, TURN_LISTENER_PORT, TURN_PORTS,
                            TURN_TLS_PORT, browser_network, install_turn_test_ca, interrupted_media_link)


def process_sockets(pid, *tables):
    process = Path('/proc', str(pid))
    sockets = set()
    for fd in (process / 'fd').iterdir():
        try:
            name = os.readlink(fd)
        except FileNotFoundError:
            continue
        if name.startswith('socket:['):
            sockets.add(name[8:-1])
    return [row for table in tables for line in (process / 'net' / table).read_text().splitlines()[1:]
            if (row := line.split())[9] in sockets]


def bound_udp_addresses(pid):
    return {row[1].split(':', 1)[0] for row in process_sockets(pid, 'udp', 'udp6')}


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


def sustained_video(page, button, geometry, worker, output, seconds):
    start = time.monotonic()
    expiry = page.evaluate("""() => {
        const username = measuredPeer.getConfiguration().iceServers[0]?.username;
        return username ? Number(username.split(':', 1)[0]) : null;
    }""")
    samples = []
    with (output / 'sustained-video.jsonl').open('x', buffering=1) as report:
        while True:
            assert process_live(worker) and button.get_attribute('aria-pressed') == 'true', (
                page.locator('#video-status').text_content())
            stats = page.evaluate("""async () => {
                const reports = await measuredPeer.getStats();
                const video = [...reports.values()].find(item => item.type === 'inbound-rtp' && item.kind === 'video');
                return {decoded: video.framesDecoded, dropped: video.framesDropped, bytes: video.bytesReceived};
            }""")
            x, y = geometry()['x'] + 24, geometry()['y'] + 404
            row = browser_frame(page, True).crop((x, y, x + 852, y + 2))
            sample = {**stats, 'elapsed_seconds': round(time.monotonic() - start, 3), 'unix_seconds': int(time.time()),
                      'motion_sha256': hashlib.sha256(row.tobytes()).hexdigest()}
            if expiry is not None:
                sample['turn_credential_expires_at'] = expiry
            if samples:
                assert sample['decoded'] > samples[-1]['decoded'] and sample['bytes'] > samples[-1]['bytes']
            samples.append(sample)
            report.write(json.dumps(sample) + '\n')
            remaining = start + seconds - time.monotonic()
            if remaining <= 0:
                break
            page.wait_for_timeout(1000 * min(10, remaining))
    assert len({sample['motion_sha256'] for sample in samples}) > 1, 'Native animation did not reach the browser'
    result = {'seconds': samples[-1]['elapsed_seconds'], 'samples': len(samples),
              'decoded': samples[-1]['decoded'] - samples[0]['decoded'],
              'dropped': samples[-1]['dropped'] - samples[0]['dropped']}
    if expiry is not None:
        result['crossed_turn_credential_expiry'] = samples[0]['unix_seconds'] < expiry <= samples[-1]['unix_seconds']
    return result


def held_controls(request):
    metrics = request('metrics')
    assert metrics['status'] == 'accepted'
    return metrics['keyboard_ctrl'], bool(metrics['pointer_internal_pressed_count'])


def stop_control_traffic(page, proxy, request, worker, events, old_lease, freeze, output):
    socket_state = proxy.latest()
    page.keyboard.down('Control')
    page.mouse.down()
    wait(lambda: held_controls(request) == (True, True), 'old lease holds real core inputs')
    video = page.locator('video')
    frames = video.evaluate('node => node.getVideoPlaybackQuality().totalVideoFrames')
    started = time.monotonic_ns()
    with proxy.lock:
        proxy.block_http = True
        for connection in proxy.connections:
            if not connection['closed']:
                connection['blocked'] = {'up', 'down'}
    try:
        page.keyboard.up('Control')
        page.mouse.up()
        page.keyboard.press('Space')
        wait(lambda: socket_state['queued_up'] > 0, 'old control bytes retained by the blackout')
        page.wait_for_timeout(220)
        live_frames = video.evaluate('node => node.getVideoPlaybackQuality().totalVideoFrames') - frames
        assert live_frames > 0 and held_controls(request) == (True, True)
        if freeze:
            os.kill(worker, signal.SIGSTOP)
        page.locator('body[data-state=lost]').wait_for(timeout=5000)
        browser_loss = time.monotonic_ns()
        reason = page.locator('body').get_attribute('data-health-reason')
        assert reason in ('probe_timeout', 'graphics_timeout')
        assert page.locator('#desktop').evaluate('node => node.inert') and page.locator('#video-mode').is_disabled()
        wait(lambda: held_controls(request) == (False, False), 'core releases old lease inputs', 4)
        wait(lambda: not process_live(worker), 'media worker reaped after control loss', 4)
        wait(lambda: not video.count(), 'browser withdraws media plane')
        pump = wait(lambda: next((item for item in events('pump_stopped') if item['browser_lease'] == old_lease), None),
                    'gateway records the expired control pump', 4)
        quarantine = wait(lambda: next((item for item in events('core_quarantined')
                                        if item['monotonic_ns'] >= pump['monotonic_ns']), None),
                          'gateway records compositor retirement acknowledgement', 4)
        reaped = wait(lambda: next((item for item in events('video_stopped') if item['pid'] == worker), None),
                      'gateway records media worker cleanup', 4)
        assert pump['reason'] in ('pong_timeout', 'output_timeout'), pump['reason']
        observation = {
            'frozen_media_worker': freeze, 'frames_while_control_blocked': live_frames,
            'browser_loss_ms': round((browser_loss - started) / 1e6, 1), 'browser_reason': reason,
            'gateway_reason': pump['reason'],
            'core_quarantine_ms': round((quarantine['monotonic_ns'] - started) / 1e6, 1),
            'worker_exit_ms': round((reaped['monotonic_ns'] - started) / 1e6, 1),
            'retirement_before_media_exit': quarantine['monotonic_ns'] < reaped['monotonic_ns'],
        }
        with (output / 'control-blackholes.jsonl').open('a') as diagnostics:
            diagnostics.write(json.dumps(observation) + '\n')
        if freeze:
            assert observation['retirement_before_media_exit'], observation
        return observation, socket_state
    finally:
        if freeze and process_live(worker):
            os.kill(worker, signal.SIGCONT)
        with proxy.lock:
            proxy.block_http = False
            for connection in proxy.connections:
                if connection is not socket_state:
                    connection['blocked'].clear()


def expire_gateway_control(page, run, request, events, worker, link, proxy):
    before = json.loads((run / 'session.json').read_text())
    old_gateway = json.loads((run / 'remote.json').read_text())
    old = request('remote_input_status')['remote_input']
    assert old['phase'] == 'active' and old['owner_pid'] == old_gateway['pid']
    page.keyboard.down('Control')
    page.mouse.down()
    wait(lambda: held_controls(request) == (True, True), 'old owner holds real key and button')
    pidfd = os.pidfd_open(before['compositor_pid'])
    started = time.monotonic()
    try:
        signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
        loss = wait(lambda: next((entry for entry in events('owner_closed')
                                  if entry['gateway_pid'] == old_gateway['pid']
                                  and entry['reason'] == 'control_unavailable'), None),
                    'gateway times out its private compositor connection', 4.2)
    finally:
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        finally:
            os.close(pidfd)
    pause_ms = (time.monotonic() - started) * 1000
    page.keyboard.up('Control')
    page.mouse.up()
    wait(lambda: held_controls(request) == (False, False), 'core clears the old gateway inputs', 4)
    wait(lambda: not process_live(worker), 'old gateway releases its media worker', 5)

    def replacement():
        current = json.loads((run / 'session.json').read_text())
        if current['remote'] and current['remote']['pid'] != old_gateway['pid']:
            return current

    after = wait(replacement, 'supervisor replaces gateway after private control timeout', 8)
    failure = next(entry for entry in events('control_rpc_failed') if entry['gateway_pid'] == old_gateway['pid'])
    assert failure['error'] == 'TimeoutError'
    assert any(entry['gateway_pid'] == old_gateway['pid'] for entry in events('gateway_control_lost'))
    for key in ('compositor_pid', 'shell_pid', 'remote_exporter', 'remote_input_source'):
        assert after[key] == before[key], key
    assert after['remote_status'] == 'running' and after['remote_restarts'] == before['remote_restarts'] + 1
    new_link = (run / 'remote-url').read_text().strip()
    assert urlsplit(new_link).port == after['remote']['port']
    previous_document = page.evaluate('performance.timeOrigin')
    if proxy:
        proxy.target_port = after['remote']['port']
        new_link = proxy.url(new_link)
    assert new_link != link
    base = new_link.split('/#', 1)[0]
    if proxy:
        assert base == link.split('/#', 1)[0]
    old_token = parse_qs(urlsplit(link).fragment)['token'][0]
    assert page.request.get(base + '/session').json()['authenticated'] is False
    stale = page.request.post(base + '/session', headers={'Origin': base}, data={'token': old_token})
    assert stale.status == 403
    page.goto(new_link)
    same_document = page.evaluate('performance.timeOrigin') == previous_document
    if proxy:
        assert same_document

    def registered():
        return next((entry for entry in events('owner_registered')
                     if entry['gateway_pid'] == after['remote']['pid']), None)

    ready = wait(registered, 'replacement waits for the real compositor fence', 5)['remote_input']
    assert ready['phase'] == 'fenced' and ready['terminal_count'] == old['expected_terminal']
    assert ready['owner_generation'] > old['owner_generation'] and ready['owner_pid'] == after['remote']['pid']
    return {'compositor_pause_ms': round(pause_ms, 1),
            'control_timeout_ms': round((loss['monotonic_ns']/1e9 - started) * 1000, 1),
            'failed_operation': failure['operation'], 'control_error': failure['error'],
            'original_exporter_and_core': True, 'old_credentials_rejected': True,
            'same_browser_document': same_document,
            'terminal_count_before': old['terminal_count'], 'terminal_count_at_replacement': ready['terminal_count'],
            'owner_generation_advanced': True}


def verify_gateway(playwright, env, run, output, get_geometry, commands, runtime, split_network=False,
                   turn_fixture=None, turn_config=None, hold_seconds=0, control_request=None, presentation_stall=False,
                   owner_timeout_request=None, firefox_executable=None):
    with ExitStack() as stack:
        link = (run / 'remote-url').read_text().strip()
        fault_proxy = None
        if control_request or (owner_timeout_request and split_network):
            fault_proxy = FaultProxy(urlsplit(link).port)
            stack.callback(fault_proxy.close)
            link = fault_proxy.url(link)
        executable = firefox_executable or '/usr/bin/chromium'
        expected_video = {'address': ADDRESS}
        network_report = None
        turn_transport = json.loads(turn_config.read_text())['transport'] if turn_config else None
        if split_network:
            executable, browser_pid_file, namespace, network_report = stack.enter_context(
                browser_network(link, output, executable, turn_fixture, turn_config))
            if turn_fixture:
                expected_video = {'address': TURN_DESKTOP, 'turn': True}
                network_report['turn_transport'] = turn_transport
            else:
                expected_video['client_address'] = BROWSER_ADDRESS
        client_address = expected_video.get('client_address', expected_video['address'])
        start_route = '/video/prepare' if turn_fixture else '/video/offer'
        candidate_type = 'relay' if turn_fixture else 'host'
        browser_env = {key: value for key, value in env.items() if not key.lower().endswith('_proxy')}
        firefox_profile = None
        if turn_transport == 'tls':
            home = output / 'tls-browser-home'
            firefox_profile = home / 'firefox-profile' if firefox_executable else None
            install_turn_test_ca(output, firefox_profile or home / '.pki/nssdb')
            browser_env = dict(browser_env, HOME=str(home), XDG_DATA_HOME=str(home / '.local/share'),
                               XDG_CONFIG_HOME=str(home / '.config'), XDG_CACHE_HOME=str(home / '.cache'))
        browser_type = playwright.firefox if firefox_executable else playwright.chromium
        viewport = {'width': 1440, 'height': 920}
        if firefox_profile:
            context = browser_type.launch_persistent_context(firefox_profile, executable_path=executable,
                                                             env=browser_env, viewport=viewport, locale='zh-CN')
            stack.callback(context.close)
            browser = context.browser
            page = context.pages[0] if context.pages else context.new_page()
        else:
            browser = browser_type.launch(executable_path=executable, env=browser_env)
            stack.callback(browser.close)
            page = browser.new_page(viewport=viewport, locale='zh-CN')
        if split_network:
            browser_pid = int(browser_pid_file.read_text())
            assert os.readlink(f'/proc/{browser_pid}/ns/net') == namespace
        if split_network or hold_seconds or presentation_stall:
            page.add_init_script("""globalThis.RTCPeerConnection = new Proxy(RTCPeerConnection, {
                construct(target, args, newTarget) {
                    const peer = globalThis.measuredPeer = Reflect.construct(target, args, newTarget);
                    globalThis.iceDiagnostics = [];
                    peer.addEventListener('icecandidateerror', event => {
                        iceDiagnostics.push({code: event.errorCode, message: event.errorText});
                    });
                    peer.addEventListener('icecandidate', event => {
                        const candidate = event.candidate;
                        if (candidate) iceDiagnostics.push({type: candidate.type, protocol: candidate.protocol,
                                                            address: candidate.address});
                    });
                    return peer;
                }
            });""")
        if presentation_stall:
            page.add_init_script("""(() => {
                const request = HTMLVideoElement.prototype.requestVideoFrameCallback;
                HTMLVideoElement.prototype.requestVideoFrameCallback = function(callback) {
                    const present = (now, info) => {
                        if (globalThis.holdVideoPresentation) request.call(this, present);
                        else callback(now, info);
                    };
                    return request.call(this, present);
                };
                globalThis.videoPresentationCanBeHeld = true;
            })();""")
        base = link.split('/#', 1)[0]
        offers, replies, leases = [], [], []
        offer_responses = []
        watched = set()
        gate_events = run / 'remote-input.jsonl'

        def post(path, payload, origin=base):
            return page.request.post(base + path, headers={'Origin': origin}, data=payload)

        def prepare(offer):
            payload = {key: offer[key] for key in ('lease', 'id', 'sequence', 'configuration_id')}
            return post('/video/prepare', payload)

        assert post('/video/offer', {}).status == 403
        assert post('/video/watch', {}).status == 403
        assert post('/video/prepare', {}).status == 403
        assert post('/video/offer', {}, 'https://example.invalid').status == 403
        assert post('/video/prepare', {}, 'https://example.invalid').status == 403
        assert 'video' not in page.request.get(base + '/session').json()

        def socket_opened(socket):
            url = urlsplit(socket.url)
            if url.path == '/websocket':
                leases.append(parse_qs(url.query)['lease'][0])

        def request_sent(request):
            path = urlsplit(request.url).path
            if path == '/video/offer':
                offers.append(request.post_data_json)
            elif path == '/video/watch':
                watched.add(request.post_data_json['id'])

        def response_received(response):
            if urlsplit(response.url).path == '/video/offer':
                replies.append(response.status)
                offer_responses.append(response)

        page.on('websocket', socket_opened)
        page.on('request', request_sent)
        page.on('response', response_received)
        page.goto(link)
        canvas = page.locator('body[data-state=connected] #desktop canvas')
        try:
            canvas.wait_for()
        except BrowserError as error:
            viewer = page.evaluate("""() => ({
                state: document.body.dataset.state, input: document.body.dataset.inputState,
                status: document.querySelector('#status')?.textContent
            })""")
            raise AssertionError(f'Initial RFB canvas unavailable: {viewer}') from error
        button = page.locator('#video-mode')
        assert button.is_visible()
        assert page.request.get(base + '/session').json()['video'] == expected_video
        assert post('/video/offer', {'lease': str(uuid4())}).status == 409
        assert post('/video/prepare', {'lease': str(uuid4())}).status == 409
        if not turn_fixture:
            assert post('/video/prepare', {'lease': leases[-1]}).status == 403

        def events(name):
            return [item for line in gate_events.read_text().splitlines()
                    if (item := json.loads(line))['event'] == name]

        workers = []

        def start(automatic=False):
            response_count = len(offer_responses)
            if not automatic:
                button.click()
            try:
                wait(lambda: button.get_attribute('aria-pressed') == 'true', 'visible WebRTC video', 12)
            except AssertionError as error:
                if len(offer_responses) > response_count and offer_responses[-1].status >= 400:
                    lines = offers[-1]['offer'].splitlines()
                    response = offer_responses[-1]
                    try:
                        rejection = response.json()
                    except BrowserError:
                        rejection = {'status': response.status}
                    detail = {'response': rejection,
                              'media': [line for line in lines if line.startswith('m=')],
                              'directions': [line for line in lines if line in
                                             ('a=recvonly', 'a=sendrecv', 'a=sendonly', 'a=inactive')],
                              'candidate_foundations': [line.split()[0] for line in lines
                                                        if line.startswith('a=candidate:')]}
                    (output / 'rejected-offer.json').write_text(json.dumps(detail) + '\n')
                raise AssertionError(f'{error}; HTTP statuses={replies}; '
                                     f'status={page.locator("#video-status").text_content()}; '
                                     f'ICE={page.evaluate("globalThis.iceDiagnostics || []")}') from error
            worker = events('video_started')[-1]['pid']
            assert worker not in workers and Path(f'/proc/{worker}').exists()
            addresses = bound_udp_addresses(worker)
            local_hex = socket.inet_aton(ADDRESS)[::-1].hex().upper()
            assert addresses <= {local_hex}, addresses
            if turn_transport in ('tcp', 'tls'):
                port = TURN_TLS_PORT if turn_transport == 'tls' else TURN_LISTENER_PORT
                relay_hex = socket.inet_aton(TURN_DESKTOP)[::-1].hex().upper()
                tcp = process_sockets(worker, 'tcp', 'tcp6')
                assert any(row[1].startswith(local_hex + ':') and row[2] == f'{relay_hex}:{port:04X}'
                           and row[3] == '01' for row in tcp)
                if turn_transport == 'tls':
                    loopback = socket.inet_aton('127.0.0.1')[::-1].hex().upper()
                    assert {row[1].split(':', 1)[0] for row in tcp if row[3] == '0A'} == {loopback}
                    network_report['desktop_tls_bridge_loopback_only'] = True
            else:
                assert addresses == {local_hex}, addresses
            verify_media_runtime(worker, runtime, run / 'remote-video-registry.bin')
            offer_candidates = [line.split() for line in offers[-1]['offer'].splitlines()
                                if line.startswith('a=candidate:')]
            assert {(fields[4], fields[7]) for fields in offer_candidates} == {(client_address, candidate_type)}
            if turn_fixture:
                assert all(TURN_PORTS[0] <= int(fields[5]) <= TURN_PORTS[1] for fields in offer_candidates)
                answer = offer_responses[-1].json()['answer']
                relay_candidates = [line.split() for line in answer.splitlines() if line.startswith('a=candidate:')]
                assert relay_candidates and all(fields[8:] == ['raddr', '0.0.0.0', 'rport', '9']
                                                for fields in relay_candidates)
            if split_network:
                def selected_path():
                    return page.evaluate("""async () => {
                        const reports = await measuredPeer.getStats();
                        const transport = [...reports.values()].find(item => item.selectedCandidatePairId);
                        const pair = reports.get(transport?.selectedCandidatePairId);
                        if (pair?.state !== 'succeeded' || pair.bytesReceived <= 0) return null;
                        const candidate = reports.get(pair.remoteCandidateId);
                        const local = reports.get(pair.localCandidateId);
                        return {state: pair.state, received: pair.bytesReceived, address: candidate.address,
                                type: candidate.candidateType, protocol: candidate.protocol,
                                localType: local.candidateType, relayProtocol: local.relayProtocol};
                    }""")

                path = wait(selected_path, 'Chromium reports a selected and successful media path', 5)
                expected_address = TURN_DESKTOP if turn_fixture else ADDRESS
                assert (path['address'], path['type'], path['protocol']) == (expected_address, candidate_type, 'udp'), path
                if turn_fixture:
                    assert (path['localType'], path['relayProtocol']) == ('relay', turn_transport), path
                network_report.setdefault('selected_paths', []).append(path)
            workers.append(worker)

        def reaped(worker):
            wait(lambda: not Path(f'/proc/{worker}').exists()
                 and any(event['pid'] == worker for event in events('video_stopped')), 'video worker reaped')

        def stopped(worker):
            reaped(worker)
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
                try:
                    wait(lambda: barcode(browser_frame(page, True), get_geometry(), 1) == sequence,
                         'VP8 frame from real input')
                except (AssertionError, BrowserError) as error:
                    status = page.locator('#video-status').text_content()
                    raise AssertionError(f'Video input marker {sequence} was not visible; status={status}') from error

        key(1, False)
        original = get_geometry()
        start()
        key(2, True)
        page.screenshot(path=str(output / '01-direct-video.png'))
        initial = offers[0]
        sending = initial['offer'].replace('a=recvonly', 'a=sendrecv')
        assert sending != initial['offer']
        forbidden = post('/video/offer', {**initial, 'id': str(uuid4()), 'offer': sending})
        assert forbidden.status == 400 and forbidden.json()['error'] == 'video_offer'
        forbidden_addresses = ('192.0.2.1', ADDRESS) if split_network else ('192.0.2.1',)
        for address in forbidden_addresses:
            replaced = re.sub(r'(a=candidate:[^\r\n]* )' + re.escape(client_address) + r' ',
                              lambda match: f'{match.group(1)}{address} ', initial['offer'])
            assert replaced != initial['offer']
            forbidden = post('/video/offer', {**initial, 'id': str(uuid4()), 'offer': replaced})
            assert forbidden.status == 400 and forbidden.json()['error'] == 'video_candidate'
        if turn_fixture:
            for invalid in (
                initial['offer'].replace(' typ relay', ' typ host'),
                re.sub(r'(' + re.escape(TURN_DESKTOP) + r') \d+ typ relay', r'\1 54000 typ relay', initial['offer']),
            ):
                assert invalid != initial['offer']
                forbidden = post('/video/offer', {**initial, 'id': str(uuid4()), 'offer': invalid})
                assert forbidden.status == 400 and forbidden.json()['error'] == 'video_candidate'

        button.click()
        stopped(workers[-1])
        start()
        obsolete = {key: initial[key] for key in ('lease', 'id', 'sequence')}
        assert post('/video/stop', obsolete).status == 200
        assert Path(f'/proc/{workers[-1]}').exists()
        assert post('/video/offer', initial).json()['error'] == 'stale_video'
        if turn_fixture:
            assert prepare(initial).json()['error'] == 'stale_video'
        key(3, True)

        page.set_viewport_size({'width': 1120, 'height': 920})
        old_video = page.locator('video').element_handle()
        old_worker = workers[-1]
        page.locator('#resize').check()
        wait(lambda: canvas.count() == 1 and canvas.evaluate('node => node.width') == 1120
             and button.is_visible(), 'real remote output resize')
        assert not old_video.evaluate('video => video.isConnected')
        start(automatic=True)
        reaped(old_worker)
        assert page.locator('video').evaluate('node => node.videoWidth') == 1120
        key(4, True)
        key(5, True)
        assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
        assert len(leases) == 1
        page.screenshot(path=str(output / '02-resized-direct-video.png'))
        resumed = offers[-1]
        assert resumed['lease'] == initial['lease']
        assert resumed['configuration_id'] != initial['configuration_id']
        assert type(resumed.get('lock_generation')) is int

        pending_output = []

        def defer_output(route):
            if route.request.method == 'POST':
                pending_output.append(route)
            else:
                route.continue_()

        offers_before_cancel = len(offers)
        page.route('**/output', defer_output)
        try:
            page.set_viewport_size({'width': 1144, 'height': 920})
            wait(lambda: page.locator('body').get_attribute('data-state') == 'resizing' and pending_output,
                 'viewer waits for the intercepted output request')
            assert not page.locator('video').count()
            assert button.inner_text() == '停止实时画面'
            button.click(timeout=1500)
            assert button.is_disabled()
        finally:
            for route in pending_output:
                route.continue_()
            page.unroute('**/output', defer_output)
        wait(lambda: canvas.count() == 1 and canvas.evaluate('node => node.width') == 1144,
             'output settles after the user cancels video resumption')
        stopped(workers[-1])
        assert len(offers) == offers_before_cancel and button.inner_text() == '实时画面'
        page.set_viewport_size({'width': 1120, 'height': 920})
        wait(lambda: canvas.count() == 1 and canvas.evaluate('node => node.width') == 1120,
             'viewer returns to the original resized output')
        assert len(offers) == offers_before_cancel and len(leases) == 1
        start()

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
        if turn_fixture:
            def released_allocations():
                log = (output / 'coturn.log').read_text()
                return len(re.findall(r': refreshed,[^\n]*username=<[^>]*:luma-desktop-[^>]+>, lifetime=0(?:,|$)', log,
                                      flags=re.MULTILINE))

            wait(lambda: released_allocations() >= len(workers),
                 'the relay confirms each stopped desktop allocation before unlock')
            turn_released = released_allocations()
        locked = {**offers[-1], 'id': str(uuid4()), 'sequence': offers[-1]['sequence'] + 1}
        rejection = post('/video/offer', locked)
        assert rejection.status == 409 and rejection.json()['error'] == 'video_locked'
        if turn_fixture:
            assert prepare(locked).json()['error'] == 'video_locked'
        with page.expect_response(lambda response: urlsplit(response.url).path == start_route) as rejected:
            button.click()
        assert rejected.value.status == 409
        wait(lambda: not page.locator('video').count(), 'locked viewer keeps the lossless fallback')
        canvas.focus()
        page.keyboard.press('a')
        page.keyboard.press('Enter')
        wait(lambda: (commands / 'unlocked').exists(), 'actual locker authorizes unlock')
        assert len(events('video_started')) == len(workers)
        old_generation = {**resumed, 'id': str(uuid4()), 'sequence': offers[-1]['sequence'] + 1}
        rejection = post('/video/offer', old_generation)
        assert rejection.status == 409 and rejection.json()['error'] == 'video_lock_changed'
        if turn_fixture:
            payload = {key: old_generation[key] for key in ('lease', 'id', 'sequence', 'configuration_id', 'lock_generation')}
            rejection = post('/video/prepare', payload)
            assert rejection.status == 409 and rejection.json()['error'] == 'video_lock_changed'
        start()
        key(6, True)

        canceled = {**offers[-1], 'id': str(uuid4()), 'sequence': offers[-1]['sequence'] + 1}
        assert post('/video/stop', {key: canceled[key] for key in ('lease', 'id', 'sequence')}).status == 200
        assert post('/video/offer', canceled).json()['error'] == 'stale_video'
        assert Path(f'/proc/{workers[-1]}').exists()
        page.locator('#disconnect').click()
        stopped(workers[-1])
        assert post('/video/offer', offers[-1]).status == 409
        if turn_fixture:
            assert prepare(offers[-1]).status == 409
        assert button.is_disabled()

        page.locator('#reconnect').click()
        canvas.wait_for()
        start()
        key(7, True)
        if split_network:
            with interrupted_media_link():
                interrupted_at = time.monotonic()
                stopped(workers[-1])
                network_report['media_link_loss_to_rfb_ms'] = round((time.monotonic() - interrupted_at) * 1000, 1)
                assert canvas.is_visible()
                key(8, False)
            start()
            key(9, True)
            network_report['original_rfb_connection_used_during_media_outage'] = len(leases) == 2
            assert network_report['original_rfb_connection_used_during_media_outage']
        sustained = sustained_video(page, button, get_geometry, workers[-1], output, hold_seconds) if hold_seconds else None
        last_marker = 9 if split_network else 7
        control_faults = []
        if control_request:
            for freeze in (False, True):
                old_lease = leases[-1]
                wait(lambda: button.get_attribute('aria-pressed') == 'true'
                     and offers[-1]['id'] in watched, 'browser started watching the active media attempt')
                observation, old_socket = stop_control_traffic(
                    page, fault_proxy, control_request, workers[-1], events, old_lease, freeze, output)
                page.locator('#reconnect').click()
                canvas.wait_for()
                assert leases[-1] != old_lease
                key(last_marker + 1, False)
                page.keyboard.down('Control')
                page.mouse.down()
                wait(lambda: held_controls(control_request) == (True, True), 'new lease owns the test inputs')
                old_socket['blocked'].clear()
                wait(lambda: old_socket['closed'], 'retained old socket was closed')
                assert old_socket['late_write_attempted'] > 0
                assert held_controls(control_request) == (True, True), 'old release affected the replacement lease'
                page.keyboard.up('Control')
                page.mouse.up()
                wait(lambda: held_controls(control_request) == (False, False), 'new lease inputs released normally')
                assert post('/video/offer', offers[-1]).status == 409
                start()
                last_marker += 2
                key(last_marker, True)
                assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
                control_faults.append(observation | {'late_old_bytes_attempted': old_socket['late_write_attempted']})
        presentation = None
        if presentation_stall:
            assert page.evaluate('globalThis.videoPresentationCanBeHeld') is True
            worker = workers[-1]
            lease_count = len(leases)
            initial_offer_count = len(offers)
            def packets():
                return page.evaluate("""async () => {
                    const stats = await measuredPeer.getStats();
                    return [...stats.values()].find(item => item.type === 'inbound-rtp'
                                                   && item.kind === 'video')?.packetsReceived;
                }""")

            video = page.locator('video')
            def covered_by_rfb():
                if not video.count():
                    raise AssertionError('browser retired the peer during a presentation-only stall')
                return video.evaluate("node => node.style.opacity === '0'")

            before = packets()
            started = time.monotonic()
            page.evaluate('globalThis.holdVideoPresentation = true')
            try:
                wait(covered_by_rfb, 'lossless canvas shown while RTP continues to arrive', 1.6)
                hidden_ms = (time.monotonic() - started) * 1000
                last_marker += 1
                key(last_marker, False)
                short_packets = packets() - before
                assert short_packets > 0 and process_live(worker)
            finally:
                page.evaluate('globalThis.holdVideoPresentation = false')
            wait(lambda: button.get_attribute('aria-pressed') == 'true', 'fresh frame restores the same peer', 2)
            recovered_ms = (time.monotonic() - started) * 1000
            last_marker += 1
            key(last_marker, True)
            assert len(leases) == lease_count and len(offers) == initial_offer_count and process_live(worker)

            before = packets()
            started = time.monotonic()
            page.evaluate('globalThis.holdVideoPresentation = true')
            try:
                wait(covered_by_rfb, 'lossless canvas shown on the second presentation stall', 1.6)
                long_packets = packets() - before
                assert long_packets > 0
                stopped(worker)
                retired_ms = (time.monotonic() - started) * 1000
                assert 1750 < retired_ms < 3000
                last_marker += 1
                key(last_marker, False)
            finally:
                page.evaluate('globalThis.holdVideoPresentation = false')
            assert len(leases) == lease_count
            start()
            last_marker += 1
            key(last_marker, True)
            presentation = {'hide_ms': round(hidden_ms, 1), 'same_peer_recovery_ms': round(recovered_ms, 1),
                            'bounded_retirement_ms': round(retired_ms, 1),
                            'rtp_packets_during_short_stall': short_packets,
                            'rtp_packets_before_bounded_retirement': long_packets}
            if split_network:
                worker = workers[-1]
                page.evaluate('globalThis.holdVideoPresentation = true')
                try:
                    wait(covered_by_rfb, 'lossless canvas shown before cutting the recovering media link', 1.6)
                    with interrupted_media_link():
                        interrupted_at = time.monotonic()
                        stopped(worker)
                        elapsed_ms = (time.monotonic() - interrupted_at) * 1000
                        assert elapsed_ms < 1100, elapsed_ms
                        presentation['cut_during_recovery_to_retirement_ms'] = round(elapsed_ms, 1)
                        last_marker += 1
                        key(last_marker, False)
                finally:
                    page.evaluate('globalThis.holdVideoPresentation = false')
                assert len(leases) == lease_count
                start()
                last_marker += 1
                key(last_marker, True)
        owner_recovery = None
        if owner_timeout_request:
            prior_lease = leases[-1]
            owner_recovery = expire_gateway_control(page, run, owner_timeout_request,
                                                     events, workers[-1], link, fault_proxy)
            canvas.wait_for()
            assert leases[-1] != prior_lease
            last_marker += 1
            key(last_marker, False)
            start()
            last_marker += 1
            key(last_marker, True)
            assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
        gateway = json.loads((run / 'remote.json').read_text())['pid']
        cmdline = Path(f'/proc/{gateway}/cmdline').read_bytes().split(b'\0')
        assert b'remote/gateway.py' in cmdline
        assert cmdline[cmdline.index(b'--run') + 1] == os.fsencode(run)
        os.kill(gateway, signal.SIGKILL)
        wait(lambda: not process_live(workers[-1]), 'media worker exits with its crashed gateway')
        page.locator('body[data-state=disconnected], body[data-state=lost]').wait_for()
        wait(lambda: not page.locator('video').count(), 'browser withdraws video after gateway failure')
        assert (get_geometry()['id'], get_geometry()['pid']) == (original['id'], original['pid'])
        outcome = {'browser': browser.version, 'wire_signaling': {'workers_started': len(workers),
                'worker_exit_after_stop_resize_and_disconnect': True, 'one_rfb_websocket': True,
                'automatic_video_resume_after_resize': True, 'resume_after_lock_generation_change_rejected': True,
                'pending_video_resume_can_be_canceled': True,
                'trusted_input_markers': list(range(1, last_marker + 1)), 'resized_width': 1120,
                'lock_reaps_worker_and_blocks_offers': True,
                'lock_notice_to_rfb_ms': lock_notice_ms,
                'worker_exits_on_gateway_crash': True, 'udp_bound_only_to_configured_address': True,
                'worker_uses_selected_media_runtime_and_session_registry': True,
                'sending_media_rejected': True,
                'authentication_origin_candidate_and_stale_attempt_checks': True}}
        if network_report is not None:
            outcome['split_network'] = network_report
        if turn_fixture:
            outcome['wire_signaling']['credentials_require_active_unlocked_lease'] = True
            outcome['wire_signaling']['desktop_allocations_released_before_unlock'] = turn_released
        if sustained is not None:
            outcome['sustained_video'] = sustained
        if control_faults:
            outcome['control_blackholes'] = control_faults
        if presentation is not None:
            outcome['presentation_stall'] = presentation
        if owner_recovery is not None:
            outcome['gateway_owner_timeout'] = owner_recovery
        return outcome
