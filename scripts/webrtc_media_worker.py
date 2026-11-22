"""Own one isolated GStreamer video session for the WebRTC measurement."""

import ctypes
import json
import re
import sys
import threading

import gi

gi.require_version('Gst', '1.0')
gi.require_version('GstSdp', '1.0')
gi.require_version('GstWebRTC', '1.0')
from gi.repository import Gst, GstSdp, GstWebRTC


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


def run(config):
    offer = config['offer']
    payload = int(re.search(r'a=rtpmap:(\d+) VP8/90000', offer)[1])
    width, height = config['size']
    display, window = config['display'], config['window']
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
        retransmission = config['retransmission']
        transceiver.set_property('do-nack', retransmission)
        set_state(pipeline, Gst.State.PLAYING)
        answer = signal_answer(peer, offer)
        rtx_payloads = re.findall(r'a=rtpmap:(\d+) rtx/90000', answer, flags=re.IGNORECASE)
        has_rtx = any(re.search(rf'a=fmtp:{pt} apt={payload}\b', answer) for pt in rtx_payloads)
        assert has_rtx == retransmission, f'requested RTX={retransmission}, negotiated RTX={has_rtx}'
        assert 'a=candidate:' in answer, 'GStreamer did not gather an ICE candidate'
        print(json.dumps({'answer': answer, 'gstreamer': Gst.version_string()}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            state = {'playing': Gst.State.PLAYING, 'paused': Gst.State.PAUSED}[command]
            set_state(pipeline, state)
            print(json.dumps({'state': command}), flush=True)
    finally:
        pipeline.set_state(Gst.State.NULL)


def set_state(pipeline, state):
    if pipeline.set_state(state) == Gst.StateChangeReturn.FAILURE:
        raise RuntimeError(f'GStreamer failed to enter {state.value_nick}')


def main():
    assert ctypes.CDLL('libX11.so.6').XInitThreads() != 0
    Gst.init(None)
    run(json.loads(sys.stdin.readline()))


if __name__ == '__main__':
    main()
