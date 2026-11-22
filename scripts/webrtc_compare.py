"""Compare live VP8 and lossless RFB using the same numbered Qt frames."""

import base64
from io import BytesIO
import os
import subprocess
import time

from PIL import Image

from capture import capture
from validation import wait
from validation_remote import wait_for_frame_encoding
from video_metrics import barcode, compare

READ_FRAME = """(fromVideo) => {
  const input = document.querySelector(fromVideo ? 'video' : '#desktop canvas');
  if (!fromVideo) return input.toDataURL();
  const canvas = document.createElement('canvas');
  canvas.width = input.videoWidth;
  canvas.height = input.videoHeight;
  canvas.getContext('2d').drawImage(input, 0, 0);
  return canvas.toDataURL();
}"""

COUNT_RFB = """() => {
  window.comparisonRfbBytes = 0;
  window.WebSocket = new Proxy(WebSocket, {
    construct(target, args) {
      const socket = new target(...args);
      socket.addEventListener('message', event => {
        if (typeof event.data !== 'string') {
          window.comparisonRfbBytes += event.data.byteLength ?? event.data.size;
        }
      });
      return socket;
    }
  });
}"""

VIDEO_STATS = """async () => {
  const row = [...(await peer.getStats()).values()]
    .find(entry => entry.type === 'inbound-rtp' && entry.kind === 'video');
  const fields = ['bytesReceived', 'framesDecoded', 'keyFramesDecoded', 'packetsReceived',
    'packetsLost', 'nackCount', 'pliCount', 'retransmittedPacketsReceived'];
  return Object.fromEntries(fields.filter(key => typeof row[key] === 'number')
    .map(key => [key, row[key]]));
}"""

WATCH_MARKER = """({video, x, y, deadline}) => {
  const source = document.querySelector(video ? 'video' : '#desktop canvas');
  const target = video ? document.createElement('canvas') : source;
  if (video) {
    target.width = 181;
    target.height = 1;
  }
  const context = target.getContext('2d', video ? {willReadFrequently: true} : undefined);
  const observed = [];
  window.finishMarkerWatch = new Promise(resolve => {
    const timer = setTimeout(() => resolve(observed), Math.max(0, deadline - Date.now()));
    function sample() {
      if (Date.now() >= deadline) {
        clearTimeout(timer);
        resolve(observed);
        return;
      }
      if (video) context.drawImage(source, x, y, 181, 1, 0, 0, 181, 1);
      const row = context.getImageData(video ? 0 : x, video ? 0 : y, 181, 1).data;
      let frame = 0;
      for (let bit = 0; bit < 16; bit++) {
        const index = bit * 12 * 4;
        if (row[index] + row[index + 1] + row[index + 2] > 384) frame |= 1 << bit;
      }
      if (!observed.length || observed.at(-1).frame !== frame) {
        observed.push({frame, at_ms: performance.timeOrigin + performance.now()});
      }
      next();
    }
    function next() {
      if (video) source.requestVideoFrameCallback(sample);
      else requestAnimationFrame(sample);
    }
    sample();
  });
}"""


def browser_frame(page, video):
    png = page.evaluate(READ_FRAME, video).split(',', 1)[1]
    return Image.open(BytesIO(base64.b64decode(png))).convert('RGB')


def motion_stats(observed, first, last, payload_bytes):
    frames = [item['frame'] for item in observed]
    assert frames and frames[0] == first and frames[-1] == last, frames
    assert frames == sorted(set(frames)), frames
    assert payload_bytes > 0
    return {'source_updates': last - first, 'observed_updates': len(frames) - 1,
            'omitted_updates': sorted(set(range(first + 1, last + 1)) - set(frames)),
            'payload_bytes': payload_bytes,
            'observations': observed}


def compare_paths(rfb, video, session, output, get_geometry, size):
    geometry = get_geometry()
    x, y = geometry['x'], geometry['y']
    assert geometry['geometry_offset'] == {'x': 0, 'y': 0}, geometry
    assert x >= 0 and y >= 0 and x + 900 <= size[0] and y + 540 <= size[1], geometry
    canvas = rfb.locator('#desktop canvas')
    box = canvas.bounding_box()
    rfb.mouse.click(box['x'] + (x + 400) * box['width'] / size[0],
                    box['y'] + (y + 60) * box['height'] / size[1])
    rfb.keyboard.press('Space')

    def source_frame(name):
        return capture(session['display'], session['xauthority'], output / name, session['host_window'])

    def read_marker(frame, expected):
        return frame if frame.size == size and barcode(frame, geometry, 1) == expected else None

    def static_source():
        current = get_geometry()
        frame = source_frame('static-source.png')
        if frame.size == size and barcode(frame, current, 1) == 1:
            return frame, current

    source, geometry = wait(static_source, 'source static marker')
    x, y = geometry['x'], geometry['y']
    lossless = wait(lambda: read_marker(browser_frame(rfb, False), 1), 'RFB static marker')
    encoded = wait(lambda: read_marker(browser_frame(video, True), 1), 'VP8 static marker')
    lossless.save(output / 'static-rfb.png')
    encoded.save(output / 'static-webrtc.png')
    regions = {'text': (24, 72, 560, 275), 'monochrome_12px': (24, 72, 106, 92),
               'one_pixel_red_blue': (24, 348, 824, 380)}
    regions = {name: (x + left, y + top, x + right, y + bottom)
               for name, (left, top, right, bottom) in regions.items()}
    static = {name: {'box': region, 'rfb': compare(source, lossless, region),
                     'webrtc': compare(source, encoded, region)}
              for name, region in regions.items()}
    assert all(item['rfb']['exact'] for item in static.values()), static

    count = 60
    rfb_before = rfb.evaluate('window.comparisonRfbBytes')
    video_before = video.evaluate(VIDEO_STATS)
    start = time.time_ns() // 1_000_000
    settings = {'x': x + 30, 'y': y + 28, 'deadline': start + 4500}
    rfb.evaluate(WATCH_MARKER, {**settings, 'video': False})
    video.evaluate(WATCH_MARKER, {**settings, 'video': True})
    # Give both independent browser processes time to sample the static
    # baseline before sending real native X11 keys on the owned display.
    video.wait_for_timeout(200)
    x11 = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
    subprocess.run(['xdotool', 'key', '--repeat', str(count), '--delay', '33', 'space'],
                   env=x11, check=True, timeout=5, capture_output=True)
    terminal = count + 1
    wait(lambda: read_marker(source_frame('motion-final-source.png'), terminal), 'native terminal motion marker')
    rfb_observed = rfb.evaluate('window.finishMarkerWatch')
    video_observed = video.evaluate('window.finishMarkerWatch')
    video_after = video.evaluate(VIDEO_STATS)
    rtp = {key: value - video_before[key] for key, value in video_after.items() if key in video_before}
    motion = {
        'rfb': motion_stats(rfb_observed, 1, terminal, rfb.evaluate('window.comparisonRfbBytes') - rfb_before),
        'webrtc': motion_stats(video_observed, 1, terminal, rtp['bytesReceived']),
    }
    assert not rfb.evaluate('document.hidden') and not video.evaluate('document.hidden')
    assert rfb.evaluate("document.body.dataset.state === 'connected'")
    assert video.evaluate("peer.connectionState === 'connected'")
    return {'size': list(size), 'window_origin': [x, y], 'rfb_encoding': 'hextile',
            'webrtc_codec': 'VP8', 'static_regions': static,
            'motion_input_interval_ms': 33, 'sample_window_ms': 4500, 'motion': motion,
            'webrtc_rtp_statistics': rtp}


def compare_live(playwright, video, browser_env, session, run, output, get_geometry, size):
    # Use independently visible browser pages. The normal product RFB
    # viewer is opened as its own authenticated top-level page.
    browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', env=browser_env)
    try:
        rfb = browser.new_page(viewport={'width': size[0] + 160, 'height': size[1] + 200})
        rfb.add_init_script('(' + COUNT_RFB + ')()')
        rfb.goto((run / 'remote-url').read_text().strip())
        rfb.locator('body[data-state=connected] #desktop canvas').wait_for()
        exporter = run / 'remote-exporter-1.log'
        quality = rfb.locator('#bandwidth-saving')
        quality.check()
        wait_for_frame_encoding(exporter, 'tight')
        offset = exporter.stat().st_size
        quality.uncheck()
        wait_for_frame_encoding(exporter, 'hextile', offset)
        return compare_paths(rfb, video, session, output, get_geometry, size)
    finally:
        browser.close()
