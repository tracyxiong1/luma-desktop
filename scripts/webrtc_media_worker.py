"""Own one isolated GStreamer video session for the WebRTC measurement."""

import ctypes
import json
import os
import re
import select
import signal
import sys
import threading
import time

import gi

gi.require_version('Gst', '1.0')
gi.require_version('GstSdp', '1.0')
gi.require_version('GstWebRTC', '1.0')
from gi.repository import GLib, Gst, GstSdp, GstWebRTC

from webrtc_turn_tls import tls_turn_url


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


def close_turn(agent):
    # The relay refresh runs on libnice's ICE context. This context receives
    # the completion callback, with a bound if the relay is already gone.
    context = GLib.MainContext.new()
    loop = GLib.MainLoop.new(context, False)

    def finished(*_):
        loop.quit()
        return GLib.SOURCE_REMOVE

    timeout = GLib.timeout_source_new(650)
    timeout.set_callback(finished)
    timeout.attach(context)
    context.push_thread_default()
    try:
        agent.close_async(finished)
        loop.run()
    finally:
        context.pop_thread_default()
        timeout.destroy()


def run(config):
    offer = config['offer']
    payload = int(re.search(r'a=rtpmap:(\d+) VP8/90000', offer)[1])
    width, height = config['size']
    display, window = config['display'], config['window']
    # At 24 fps the encoder schedules a keyframe at least every 500 ms,
    # within the browser's 850 ms presentation stall timeout.
    pipeline = Gst.parse_launch(
        f'ximagesrc display-name={display} xid={window} show-pointer=false use-damage=false ! '
        f'video/x-raw,width={width},height={height},framerate=24/1 ! videoconvert ! '
        'vp8enc deadline=1 cpu-used=8 target-bitrate=600000 keyframe-max-dist=12 ! '
        f'rtpvp8pay pt={payload} ! '
        f'application/x-rtp,media=video,encoding-name=VP8,clock-rate=90000,payload={payload} ! '
        'webrtcbin name=peer bundle-policy=max-bundle')
    turn_agent = None
    try:
        peer = pipeline.get_by_name('peer')
        address = config.get('ice_address')
        turn = config.get('turn')
        if turn:
            gi.require_version('Nice', '0.1')
            from gi.repository import Nice
        if address:
            ice = peer.get_property('ice-agent')
            agent = ice.get_property('agent')
            agent.set_property('upnp', False)
            if not ice.emit('add-local-ip-address', address):
                raise RuntimeError('GStreamer refused the configured ICE address')
            ice.set_property('ice-tcp', False)
        if turn:
            if not isinstance(agent, Nice.Agent):
                raise RuntimeError('GStreamer did not provide the configured TURN agent')
            turn_agent = agent
            peer.set_property('ice-transport-policy', GstWebRTC.WebRTCICETransportPolicy.RELAY)
            if not peer.emit('add-turn-server', turn['url']):
                raise RuntimeError('GStreamer refused the configured TURN endpoint')
        transceiver = peer.get_static_pad('sink_0').get_property('transceiver')
        retransmission = config['retransmission']
        transceiver.set_property('do-nack', retransmission)
        set_state(pipeline, Gst.State.PLAYING)
        answer = signal_answer(peer, offer)
        rtx_payloads = re.findall(r'a=rtpmap:(\d+) rtx/90000', answer, flags=re.IGNORECASE)
        has_rtx = any(re.search(rf'a=fmtp:{pt} apt={payload}\b', answer) for pt in rtx_payloads)
        assert has_rtx == retransmission, f'requested RTX={retransmission}, negotiated RTX={has_rtx}'
        assert 'a=candidate:' in answer, 'GStreamer did not gather an ICE candidate'
        candidates = [line.split() for line in answer.splitlines() if line.startswith('a=candidate:')]
        if turn:
            first, last = turn['ports']
            for fields in candidates:
                if (fields[2].lower() != 'udp' or fields[4] != turn['address']
                        or not first <= int(fields[5]) <= last or fields[6:8] != ['typ', 'relay']):
                    raise RuntimeError('Unexpected TURN ICE candidate')
            # Firefox needs related-address fields to accept a relay candidate.
            # Use placeholders so the answer exposes only the relay endpoint.
            answer = '\r\n'.join(' '.join(line.split()[:8]) + ' raddr 0.0.0.0 rport 9'
                                 if line.startswith('a=candidate:') else line
                                 for line in answer.splitlines()) + '\r\n'
        elif address and any(fields[4] != address for fields in candidates):
            raise RuntimeError('Unexpected local ICE candidate')
        print(json.dumps({'answer': answer, 'gstreamer': Gst.version_string()}), flush=True)
        connect_deadline = time.monotonic() + 12
        connected = False
        while True:
            if address:
                state = peer.get_property('connection-state').value_nick
                connected = connected or state == 'connected'
                if state in ('failed', 'closed') or (not connected and time.monotonic() >= connect_deadline):
                    return
                if not select.select([sys.stdin], [], [], .25)[0]:
                    continue
            line = sys.stdin.readline()
            if not line:
                break
            command = json.loads(line)
            state = {'playing': Gst.State.PLAYING, 'paused': Gst.State.PAUSED}[command]
            set_state(pipeline, state)
            print(json.dumps({'state': command}), flush=True)
    finally:
        try:
            if turn_agent is not None:
                pipeline.set_state(Gst.State.PAUSED)
                close_turn(turn_agent)
        finally:
            pipeline.set_state(Gst.State.NULL)


def set_state(pipeline, state):
    if pipeline.set_state(state) == Gst.StateChangeReturn.FAILURE:
        raise RuntimeError(f'GStreamer failed to enter {state.value_nick}')


def main():
    config = json.loads(sys.stdin.readline())
    parent = config.get('parent_pid')
    if parent is not None:
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        pr_set_pdeathsig = 1
        if libc.prctl(pr_set_pdeathsig, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
            raise RuntimeError('Media worker lost its owning gateway')
    assert ctypes.CDLL('libX11.so.6').XInitThreads() != 0
    Gst.init(None)
    turn = config.get('turn')
    if turn and 'tls' in turn:
        with tls_turn_url(turn['url'], config['ice_address'], turn['tls']['ca']) as url:
            turn['url'] = url
            run(config)
    else:
        run(config)


if __name__ == '__main__':
    main()
