#!/usr/bin/env python3
"""Measure a receive-only VP8 WebRTC peer from an owned Luma desktop."""

import argparse
from contextlib import contextmanager
from functools import partial
import hashlib
import http.server
import json
import os
from pathlib import Path
import signal
import select
import shlex
import runpy
import subprocess
import threading

from playwright.sync_api import sync_playwright

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait
from webrtc_compare import compare_live
from webrtc_gateway import verify_gateway
from webrtc_network import ADDRESS, BROWSER_ADDRESS, DESKTOP_INTERFACE, queue_stats, shape_link, turn_test_config
from webrtc_runtime import worker_environment
from webrtc_switch import verify_switch

ROOT = Path(__file__).resolve().parents[1]

OFFER = """async (retransmission) => {
  const pc = window.peer = new RTCPeerConnection({iceServers: []});
  const inbound = pc.addTransceiver('video', {direction: 'recvonly'});
  const codecs = RTCRtpReceiver.getCapabilities('video').codecs;
  inbound.setCodecPreferences(codecs.filter(codec => codec.mimeType === 'video/VP8'
    || (retransmission && codec.mimeType.toLowerCase() === 'video/rtx')));
  pc.ontrack = event => {
    const video = document.querySelector('video');
    video.srcObject = new MediaStream([event.track]);
    video.play();
  };
  await pc.setLocalDescription(await pc.createOffer());
  if (pc.iceGatheringState !== 'complete') {
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(Error('browser ICE gathering timed out')), 8000);
      pc.addEventListener('icegatheringstatechange', () => {
        if (pc.iceGatheringState === 'complete') {
          clearTimeout(timeout);
          resolve();
        }
      });
    });
  }
  return pc.localDescription.sdp;
}"""

RECEIVE = """async () => {
  const video = document.querySelector('video');
  const canvas = document.createElement('canvas');
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const context = canvas.getContext('2d', {willReadFrequently: true});
  const frames = [];
  for (let i = 0; i < 24; i++) {
    const stamp = await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => reject(Error('video frame timed out')), 3000);
      video.requestVideoFrameCallback((now, meta) => {
        clearTimeout(deadline);
        resolve([now, meta.presentedFrames, meta.mediaTime]);
      });
    });
    context.drawImage(video, 0, 0);
    const rgba = context.getImageData(0, 0, canvas.width, canvas.height).data;
    let checksum = 2166136261;
    for (let j = 0; j < rgba.length; j += 16) checksum = Math.imul(checksum ^ rgba[j], 16777619);
    frames.push({stamp, checksum});
  }
  const stats = [...(await peer.getStats()).values()];
  const media = stats.find(row => row.type === 'inbound-rtp' && row.kind === 'video');
  const codec = stats.find(row => row.id === media.codecId);
  return {frames, size: [video.videoWidth, video.videoHeight], codec: codec.mimeType,
          connection: peer.connectionState, received: media.framesReceived,
          decoded: media.framesDecoded, bytes: media.bytesReceived};
}"""


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'<!doctype html><video autoplay muted playsinline></video>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@contextmanager
def launch(command, env, logfile):
    with logfile.open('wb') as log:
        child = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            yield child
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(8)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(5)


class VideoWorker:
    def __init__(self, process):
        self.process = process
        self.version = None

    def request(self, value):
        self.process.stdin.write(json.dumps(value) + '\n')
        self.process.stdin.flush()
        if not select.select([self.process.stdout], [], [], 16)[0]:
            raise TimeoutError('GStreamer worker response')
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('GStreamer worker closed its control pipe')
        return json.loads(line)

    def set_playing(self, playing):
        state = 'playing' if playing else 'paused'
        if self.request(state)['state'] != state:
            raise RuntimeError(f'GStreamer worker did not enter {state}')


@contextmanager
def video_peer(page, session, size, retransmission):
    offer = page.evaluate(OFFER, retransmission)
    assert 'a=candidate:' in offer, 'Chromium did not gather an ICE candidate'
    command = [ROOT / '.local/venv/bin/python', ROOT / 'scripts/webrtc_media_worker.py']
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        worker = VideoWorker(process)
        completed = False
        try:
            answer = worker.request({'offer': offer, 'display': session['display'],
                                     'window': session['host_window'], 'size': size,
                                     'retransmission': retransmission})
            worker.version = answer['gstreamer']
            page.evaluate("(sdp) => peer.setRemoteDescription({type:'answer', sdp})", answer['answer'])

            def decoded():
                if process.poll() is not None:
                    raise RuntimeError(f'GStreamer worker exited with status {process.returncode}')
                return page.evaluate("""size => {
                  const video = document.querySelector('video');
                  return video?.videoWidth === size[0] && video.videoHeight === size[1];
                }""", list(size))

            try:
                wait(decoded, 'decoded video matches the host window size', 12)
            except AssertionError as error:
                metrics = page.evaluate("""async () => {
                  const video = document.querySelector('video');
                  const stats = [...(await peer.getStats()).values()]
                    .find(item => item.type === 'inbound-rtp' && item.kind === 'video');
                  return {peer: peer.connectionState, size: [video?.videoWidth, video?.videoHeight],
                    packets: stats?.packetsReceived, decoded: stats?.framesDecoded,
                    playback: video?.readyState, error: video?.error?.message};
                }""")
                raise AssertionError(f'{error}: {metrics}') from error
            yield worker
            completed = True
        finally:
            process.stdin.close()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
            if completed and process.returncode != 0:
                raise RuntimeError(f'GStreamer worker exited with status {process.returncode}')


@contextmanager
def video_receiver(session, size, browser_env, retransmission):
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page) as server, sync_playwright() as playwright:
        web = threading.Thread(target=server.serve_forever, daemon=True)
        web.start()
        try:
            browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', env=browser_env,
                args=['--disable-features=WebRtcHideLocalIpsWithMdns', '--allow-loopback-in-peer-connection'])
            try:
                page = browser.new_page()
                page.goto(f'http://127.0.0.1:{server.server_port}')
                with video_peer(page, session, size, retransmission) as worker:
                    yield page, playwright, worker
            finally:
                browser.close()
        finally:
            server.shutdown()
            web.join()


def measure(output, compare_rfb, switch_presentation, gateway_signaling, retransmission, installed_bundle,
            split_network, turn_fixture, turn_transport, hold_seconds, control_blackhole, presentation_stall,
            owner_timeout, firefox_executable):
    use_rfb = compare_rfb or switch_presentation or gateway_signaling
    run = output / 'session'
    session_env = dict(os.environ)
    session_root, prepare_qt = ROOT, prepare
    media_runtime = Path(session_env.get('LUMA_WEBRTC_RUNTIME', ROOT / '.local/webrtc')).resolve()
    session_command = [ROOT / 'scripts/run-session.sh', '--profile', 'release',
                       '--output-dir', run, '--with-remote' if use_rfb else '--with-demo']
    if installed_bundle:
        from releasectl import Releases

        store, name = installed_bundle
        releases = Releases(Path(store))
        session_root, bundle_manifest = releases.validate(name)
        media_runtime = session_root / '.local/webrtc'
        session_env['LUMA_WEBRTC_RUNTIME'] = str(output / 'invalid-external-runtime')
        session_env.pop('LUMA_QT_RUNTIME_PREFIX', None)
        prepare_qt = runpy.run_path(str(session_root / 'scripts/qt_runtime.py'))['prepare']
        session_command = ['/usr/bin/python3', ROOT / 'scripts/releasectl.py', '--store', releases.store,
                           'launch', '--bundle', name, '--', '--output-dir', run, '--with-remote']
    if not gateway_signaling:
        os.environ.update(worker_environment(media_runtime, output / 'prototype-registry.bin'))
    turn_config = None
    if gateway_signaling:
        locker = runpy.run_path(str(ROOT / 'scripts/verify-session-lock.py'))['build_fixture'](output)[0]
        commands = output / 'locker-commands'
        commands.mkdir(mode=0o700)
        launcher = output / 'locker'
        launcher.write_text('#!/bin/sh\nexec ' + shlex.join([str(locker), str(commands)]) + '\n')
        launcher.chmod(0o700)
        session_command.extend(['--remote-video-address', ADDRESS, '--session-locker', launcher])
        if turn_fixture:
            turn_config = turn_test_config(output, turn_transport, browser_dns=bool(firefox_executable))
            session_command.extend(['--remote-video-turn-config', turn_config])
        elif split_network:
            session_command.extend(['--remote-video-client-address', BROWSER_ADDRESS])

    with launch(session_command, session_env, output / 'session.log') as supervisor:
        def started():
            assert supervisor.poll() is None, 'Luma session exited'
            manifest = run / 'session.json'
            if manifest.is_file():
                return json.loads(manifest.read_text())

        session = wait(started, 'independent Luma Wayland session', 60 if installed_bundle else 25)
        executable = Path('/proc', str(session['compositor_pid']), 'exe')
        with executable.open('rb') as running:
            binary = hashlib.file_digest(running, 'sha256').hexdigest()
        assert binary == session['compositor_build']['sha256']
        if installed_bundle:
            assert executable.resolve() == session_root / 'target' / bundle_manifest['profile'] / 'luma-compositor'
        qt_env, _ = prepare_qt(dict(session_env, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(output / 'qt-config'), XDG_CACHE_HOME=str(output / 'qt-cache')),
            'luma')
        load_command = [session_root / '.local/venv/bin/python', '-B', session_root / 'tests/clients/render_probe.py']
        if not use_rfb:
            load_command.append('--background-load')
        elif hold_seconds:
            load_command.append('--continuous-motion')
        with launch(load_command, qt_env, output / 'motion.log') as workload, ControlClient(session['runtime']) as control:
            def motion_windows():
                assert workload.poll() is None, 'native motion workload exited'
                state = control.state()['state']
                windows = [w for w in state['windows'] if w['pid'] == workload.pid and w['buffer']]
                return windows if len(windows) == (1 if use_rfb else 3) else None

            windows = wait(motion_windows, 'native Qt motion windows', 12)
            source_path = output / 'source.png'
            source = capture(session['display'], session['xauthority'], source_path, session['host_window'])
            os.environ['XAUTHORITY'] = session['xauthority']
            def geometry():
                window = next((w for w in control.state()['state']['windows']
                               if w['id'] == windows[0]['id'] and w['visible'] and w['buffer']), None)
                assert window is not None, 'original render fixture is no longer mapped'
                return window

            outcome = {'negotiated_rtx': retransmission}
            if gateway_signaling:
                with sync_playwright() as playwright:
                    outcome.update(verify_gateway(playwright, session_env, run, output, geometry, commands,
                                                  media_runtime, split_network, turn_fixture, turn_config,
                                                  hold_seconds, control.request if control_blackhole else None,
                                                  presentation_stall, control.request if owner_timeout else None,
                                                  firefox_executable))
            elif switch_presentation:
                with sync_playwright() as playwright:
                    open_video = partial(video_peer, session=session, size=source.size,
                                         retransmission=retransmission)
                    outcome.update(verify_switch(playwright, open_video, session_env, run, output,
                                                 geometry, source.size))
            else:
                with video_receiver(session, source.size, session_env, retransmission) as (page, playwright, worker):
                    outcome.update(browser=page.context.browser.version, gstreamer=worker.version)
                    if compare_rfb:
                        outcome['comparison'] = compare_live(
                            playwright, page, session_env, session, run, output, geometry, source.size)
                    else:
                        media = page.evaluate(RECEIVE)
                        assert media['size'] == list(source.size) and media['connection'] == 'connected', media
                        assert media['codec'] == 'video/VP8' and media['decoded'] >= 24, media
                        assert len({frame['checksum'] for frame in media['frames']}) >= 12, media
                        outcome['media'] = media
            outcome.update(compositor_sha256=binary, native_windows=len(windows),
                           source_png_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest())

    cleanup = json.loads((run / 'backend-display-cleanup.json').read_text())
    stopped = json.loads((run / 'session.json').read_text())
    assert cleanup['server_exit'] == 0 and not cleanup['preserved'], cleanup
    assert stopped['session_status'] == 'stopped' and stopped['session_failure'] is None
    if installed_bundle:
        assert releases.validate(name) == (session_root, bundle_manifest)
        outcome['installed_bundle'] = {'commit': bundle_manifest['commit'], 'name': name,
                                       'sealed_after_run': True, 'video': bundle_manifest['remote']['video']}
    return {**outcome, 'cleanup': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-dir', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--compare-rfb', action='store_true',
                        help='compare VP8 with the real authenticated lossless RFB viewer on the same desktop')
    mode.add_argument('--switch-presentation', action='store_true',
                      help='verify browser switching between video and the existing RFB canvas')
    mode.add_argument('--gateway-signaling', action='store_true',
                      help='verify the product direct video route on the private test link')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='exercise gateway signaling from an installed bundle')
    parser.add_argument('--split-network', action='store_true',
                        help='place the browser and desktop on separate isolated network endpoints')
    parser.add_argument('--turn-fixture', type=Path,
                        help='test through a private coturn extracted runtime with no direct route')
    parser.add_argument('--turn-transport', choices=('udp', 'tcp', 'tls'), default='udp',
                        help='client-to-TURN transport used by the private fixture')
    parser.add_argument('--video-hold-seconds', type=int, default=0,
                        help='sample sustained decoded video while the native fixture animates')
    parser.add_argument('--control-blackhole', action='store_true',
                        help='stall HTTP and RFB while media is active, then verify input and recovery')
    parser.add_argument('--presentation-stall', action='store_true',
                        help='withhold video frame callbacks while RTP keeps arriving')
    parser.add_argument('--owner-timeout', action='store_true',
                        help='withhold compositor replies through gateway timeout and verify supervised recovery')
    parser.add_argument('--firefox-executable', type=Path,
                        help='use this Playwright-compatible Firefox for the gateway checks')
    parser.add_argument('--without-rtx', action='store_true',
                        help='disable WebRTC RTP retransmission for a comparison run')
    args = parser.parse_args()
    if args.turn_fixture:
        args.turn_fixture = args.turn_fixture.resolve()
        if not (args.turn_fixture / 'usr/bin/turnserver').is_file():
            parser.error('--turn-fixture requires a runtime containing usr/bin/turnserver')
        args.split_network = True
    elif args.turn_transport != 'udp':
        parser.error('--turn-transport requires --turn-fixture')
    if args.installed_bundle and not args.gateway_signaling:
        parser.error('--installed-bundle requires --gateway-signaling')
    if args.split_network and not args.gateway_signaling:
        parser.error('--split-network requires --gateway-signaling')
    if args.video_hold_seconds < 0 or (args.video_hold_seconds and not args.gateway_signaling):
        parser.error('--video-hold-seconds requires a nonnegative duration and --gateway-signaling')
    if args.control_blackhole and not args.gateway_signaling:
        parser.error('--control-blackhole requires --gateway-signaling')
    if args.presentation_stall and not args.gateway_signaling:
        parser.error('--presentation-stall requires --gateway-signaling')
    if args.owner_timeout and (not args.gateway_signaling or args.control_blackhole):
        parser.error('--owner-timeout requires --gateway-signaling without --control-blackhole')
    if args.firefox_executable:
        args.firefox_executable = args.firefox_executable.resolve()
        if not args.gateway_signaling or not args.firefox_executable.is_file():
            parser.error('--firefox-executable requires a browser binary and --gateway-signaling')
    origin = os.environ.get('LUMA_ORIGIN_NETNS')
    namespace = os.readlink('/proc/self/ns/net')
    if not origin or namespace == origin:
        parser.error('run through scripts/measure-webrtc.sh in its private network namespace')
    output = args.report_dir.resolve()
    output.mkdir(mode=0o700, parents=True)
    result = {'passed': False, 'source': 'numbered Qt render fixture on the owned Luma output'
              if args.compare_rfb or args.switch_presentation or args.gateway_signaling else 'owned Luma host window with native Qt motion',
              'private_network_namespace': True}
    rate = os.environ.get('LUMA_WEBRTC_TEST_RATE_KBIT')
    interface = DESKTOP_INTERFACE if args.split_network else 'lo'
    try:
        if rate:
            shape_link(interface, rate)
        result.update(measure(output, args.compare_rfb, args.switch_presentation, args.gateway_signaling,
                              not args.without_rtx, args.installed_bundle, args.split_network, args.turn_fixture,
                              args.turn_transport, args.video_hold_seconds, args.control_blackhole,
                              args.presentation_stall, args.owner_timeout, args.firefox_executable),
                      passed=True)
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        if rate:
            qdisc = (result.get('split_network', {}).pop('desktop_qdisc', None) if args.split_network
                     else queue_stats(interface))
            result['test_link'] = {'one_way_delay_ms': 20, 'random_loss_percent': 1,
                                   'rate_kbit': int(rate), 'interface': interface,
                                   'qdisc': qdisc}
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
