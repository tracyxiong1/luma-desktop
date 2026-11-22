#!/usr/bin/env python3
"""Measure a receive-only VP8 WebRTC peer from an owned Luma desktop."""

import argparse
from contextlib import contextmanager
from functools import partial
import ctypes
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading

import gi
from playwright.sync_api import sync_playwright

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait
from webrtc_compare import compare_live
from webrtc_switch import verify_switch

gi.require_version('Gst', '1.0')
gi.require_version('GstSdp', '1.0')
gi.require_version('GstWebRTC', '1.0')
from gi.repository import Gst, GstSdp, GstWebRTC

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


def request(peer, signal, *arguments):
    changed = threading.Event()
    promise = Gst.Promise.new_with_change_func(lambda *_: changed.set(), None)
    peer.emit(signal, *arguments, promise)
    if not changed.wait(8):
        raise TimeoutError(signal)
    if promise.wait() != Gst.PromiseResult.REPLIED:
        raise RuntimeError(signal)
    result = promise.get_reply()
    if result is not None and result.has_field('error'):
        raise RuntimeError(str(result.get_value('error')))
    return result.copy() if result is not None else None


def signal_answer(peer, offer):
    code, message = GstSdp.SDPMessage.new()
    assert code == GstSdp.SDPResult.OK
    assert GstSdp.sdp_message_parse_buffer(offer.encode(), message) == GstSdp.SDPResult.OK
    remote = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, message)
    request(peer, 'set-remote-description', remote)
    reply = request(peer, 'create-answer', None)
    answer = reply.get_value('answer').copy()
    assert answer is not None
    gathered = threading.Event()
    handle = peer.connect('notify::ice-gathering-state', lambda peer, _:
        gathered.set() if peer.get_property('ice-gathering-state') == GstWebRTC.WebRTCICEGatheringState.COMPLETE else None)
    try:
        request(peer, 'set-local-description', answer)
        assert gathered.wait(8), 'GStreamer ICE gathering timed out'
        description = peer.get_property('local-description')
        return description.sdp.as_text()
    finally:
        peer.disconnect(handle)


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


@contextmanager
def video_peer(page, session, size, retransmission):
    display, window = session['display'], session['host_window']
    width, height = size
    offer = page.evaluate(OFFER, retransmission)
    assert 'a=candidate:' in offer, 'Chromium did not gather an ICE candidate'
    payload = int(re.search(r'a=rtpmap:(\d+) VP8/90000', offer)[1])
    pipeline = Gst.parse_launch(
        f'ximagesrc display-name={display} xid={window} show-pointer=false use-damage=false ! '
        f'video/x-raw,width={width},height={height},framerate=24/1 ! videoconvert ! '
        'vp8enc deadline=1 cpu-used=8 target-bitrate=600000 keyframe-max-dist=24 ! '
        f'rtpvp8pay pt={payload} ! '
        f'application/x-rtp,media=video,encoding-name=VP8,clock-rate=90000,payload={payload} ! '
        'webrtcbin name=peer bundle-policy=max-bundle')
    try:
        peer = pipeline.get_by_name('peer')
        transceiver = peer.get_static_pad('sink_0').get_property('transceiver')
        transceiver.set_property('do-nack', retransmission)
        assert pipeline.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE
        answer = signal_answer(peer, offer)
        rtx_payloads = re.findall(r'a=rtpmap:(\d+) rtx/90000', answer, flags=re.IGNORECASE)
        has_rtx = any(re.search(rf'a=fmtp:{pt} apt={payload}\b', answer) for pt in rtx_payloads)
        assert has_rtx == retransmission, f'requested RTX={retransmission}, negotiated RTX={has_rtx}'
        assert 'a=candidate:' in answer, 'GStreamer did not gather an ICE candidate'
        page.evaluate("(sdp) => peer.setRemoteDescription({type:'answer', sdp})", answer)
        wait(lambda: page.evaluate("width => document.querySelector('video').videoWidth === width", width),
             'decoded video matches the host window width', 12)
        yield pipeline
    finally:
        pipeline.set_state(Gst.State.NULL)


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
                with video_peer(page, session, size, retransmission):
                    yield page, playwright
            finally:
                browser.close()
        finally:
            server.shutdown()
            web.join()


def measure(output, compare_rfb, switch_presentation, retransmission):
    use_rfb = compare_rfb or switch_presentation
    run = output / 'session'
    session_env = dict(os.environ)
    for name in ('LD_LIBRARY_PATH', 'GI_TYPELIB_PATH', 'PYTHONPATH', 'GST_PLUGIN_PATH',
                 'GST_PLUGIN_SYSTEM_PATH', 'GST_REGISTRY'):
        session_env.pop(name, None)
    session_command = [ROOT / 'scripts/run-session.sh', '--profile', 'release',
                       '--output-dir', run, '--with-remote' if use_rfb else '--with-demo']

    with launch(session_command, session_env, output / 'session.log') as supervisor:
        def started():
            assert supervisor.poll() is None, 'Luma session exited'
            manifest = run / 'session.json'
            if manifest.is_file():
                return json.loads(manifest.read_text())

        session = wait(started, 'independent Luma Wayland session', 25)
        executable = Path('/proc', str(session['compositor_pid']), 'exe')
        with executable.open('rb') as running:
            binary = hashlib.file_digest(running, 'sha256').hexdigest()
        assert binary == session['compositor_build']['sha256']
        qt_env, _ = prepare(dict(session_env, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(output / 'qt-config'), XDG_CACHE_HOME=str(output / 'qt-cache')),
            'luma')
        load_command = [ROOT / '.local/venv/bin/python', ROOT / 'tests/clients/render_probe.py']
        if not use_rfb:
            load_command.append('--background-load')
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

            outcome = {'gstreamer': Gst.version_string(), 'negotiated_rtx': retransmission}
            if switch_presentation:
                with sync_playwright() as playwright:
                    open_video = partial(video_peer, session=session, size=source.size,
                                         retransmission=retransmission)
                    outcome.update(verify_switch(playwright, open_video, Gst.State.PLAYING, Gst.State.PAUSED,
                                                 session_env, run, output, geometry, source.size))
            else:
                with video_receiver(session, source.size, session_env, retransmission) as (page, playwright):
                    outcome['browser'] = page.context.browser.version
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
    return {**outcome, 'cleanup': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-dir', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--compare-rfb', action='store_true',
                        help='compare VP8 with the real authenticated lossless RFB viewer on the same desktop')
    mode.add_argument('--switch-presentation', action='store_true',
                      help='verify browser switching between video and the existing RFB canvas')
    parser.add_argument('--without-rtx', action='store_true',
                        help='disable WebRTC RTP retransmission for a comparison run')
    args = parser.parse_args()
    origin = os.environ.get('LUMA_ORIGIN_NETNS')
    namespace = os.readlink('/proc/self/ns/net')
    if not origin or namespace == origin:
        parser.error('run through scripts/measure-webrtc.sh in its private network namespace')
    assert ctypes.CDLL('libX11.so.6').XInitThreads() != 0
    Gst.init(None)
    output = args.report_dir.resolve()
    output.mkdir(mode=0o700, parents=True)
    result = {'passed': False, 'source': 'numbered Qt render fixture on the owned Luma output'
              if args.compare_rfb or args.switch_presentation else 'owned Luma host window with native Qt motion',
              'private_network_namespace': True}
    try:
        result.update(measure(output, args.compare_rfb, args.switch_presentation, not args.without_rtx), passed=True)
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        rate = os.environ.get('LUMA_WEBRTC_TEST_RATE_KBIT')
        if rate:
            qdisc = subprocess.run(['tc', '-s', '-j', 'qdisc', 'show', 'dev', 'lo'],
                                   capture_output=True, text=True, check=False)
            result['test_link'] = {'one_way_delay_ms': 20, 'random_loss_percent': 1,
                                   'rate_kbit': int(rate), 'qdisc': json.loads(qdisc.stdout)
                                   if qdisc.returncode == 0 else None}
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
