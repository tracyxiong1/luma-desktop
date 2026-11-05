#!/usr/bin/env python3
"""M0 offline codec comparison using real native output and browser decoders.

This measures encoded fixtures, not a live video transport or input-to-photon.
"""
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import resource
import signal
import socket
import subprocess
import time

from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
VIDEO = ROOT / '.local/video/usr/bin'
VIDEO_ENV = dict(os.environ, LD_LIBRARY_PATH=str(VIDEO.parent / 'lib/x86_64-linux-gnu'))
PROFILES = {
    'h264-420': ['-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency',
                 '-crf', '18', '-pix_fmt', 'yuv420p', '-movflags', '+faststart'],
    'vp9-420': ['-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-cpu-used', '4',
                '-lag-in-frames', '0', '-row-mt', '1', '-crf', '18', '-b:v', '0', '-pix_fmt', 'yuv420p'],
    'vp9-444': ['-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-cpu-used', '4',
                '-lag-in-frames', '0', '-row-mt', '1', '-crf', '18', '-b:v', '0', '-pix_fmt', 'yuv444p'],
}


def compare(source, decoded, box=None):
    assert source.size == decoded.size
    if box:
        source, decoded = source.crop(box), decoded.crop(box)
    difference = ImageChops.difference(source.convert('RGB'), decoded.convert('RGB'))
    stats = ImageStat.Stat(difference)
    mse = sum(value * value for value in stats.rms) / 3
    red, green, blue = difference.split()
    maximum = ImageChops.lighter(red, ImageChops.lighter(green, blue))
    differing = source.width * source.height - maximum.histogram()[0]
    return {'pixels': source.width * source.height, 'differing_pixels': differing,
            'mean_absolute_rgb_error': sum(stats.mean) / 3,
            'max_channel_error': max(high for low, high in difference.getextrema()),
            'psnr_db': 10 * math.log10(255 ** 2 / mse) if mse else None,
            'exact': differing == 0}


def barcode(image, geometry, scale):
    return sum((1 << bit) if sum(image.getpixel((round((geometry['x'] + 30 + bit * 12) * scale),
                                                round((geometry['y'] + 28) * scale)))[:3]) > 384 else 0
               for bit in range(16))


def unhex_dump(value):
    return bytes.fromhex(''.join(line.partition(':')[2].strip().split('  ')[0].replace(' ', '')
                                for line in value.splitlines() if ':' in line))


def encode(run, inputs, profile, label):
    output = run / (label + ('.mp4' if profile.startswith('h264') else '.webm'))
    command = [str(VIDEO / 'ffmpeg'), '-hide_banner', '-nostdin', '-y', '-threads', '4',
               *inputs, '-frames:v', '30', '-an', '-vf', 'scale=out_color_matrix=bt709:out_range=tv',
               '-filter_threads', '1', *PROFILES[profile], '-threads', '4', '-g', '30',
               '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
               '-color_range', 'tv', str(output)]
    trials = []
    for trial in range(3):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        started = time.monotonic()
        with (run / f'{label}-encode-{trial}.log').open('wb') as log:
            subprocess.run(command, env=VIDEO_ENV, stdout=log, stderr=log, check=True, timeout=120)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        trials.append({'wall_seconds': time.monotonic() - started,
                       'cpu_seconds': after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime})
    info = json.loads(subprocess.check_output([str(VIDEO / 'ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                                              '-show_streams', '-show_packets', '-show_data', '-of', 'json', str(output)],
                                             env=VIDEO_ENV, timeout=30))
    stream = info['streams'][0]
    config = {'codedWidth': stream['width'], 'codedHeight': stream['height'],
              'hardwareAcceleration': 'prefer-software'}
    if stream['codec_name'] == 'h264':
        extra = unhex_dump(stream['extradata'])
        config.update(codec='avc1.' + extra[1:4].hex(), description=base64.b64encode(extra).decode())
    else:
        config['codec'] = 'vp09.' + ('01' if stream['pix_fmt'] == 'yuv444p' else '00') + '.10.08'
    packets = [{'timestamp': round(float(packet['pts_time']) * 1e6),
                'type': 'key' if 'K' in packet['flags'] else 'delta',
                'data': base64.b64encode(unhex_dump(packet['data'])).decode()}
               for packet in info['packets']]
    assert len(packets) == 30
    return {'name': profile, 'file': output.name, 'bytes': output.stat().st_size,
            'sha256': hashlib.sha256(output.read_bytes()).hexdigest(), 'trials': trials,
            'command': command, 'stream': {k: stream.get(k) for k in
                ('codec_name', 'profile', 'width', 'height', 'pix_fmt', 'color_range', 'color_space',
                 'color_transfer', 'color_primaries')}, 'config': config}, packets


DECODE = """async ({config, packets, marker, samples}) => {
  function bytes(value) { return Uint8Array.from(atob(value), c => c.charCodeAt(0)); }
  if (config.description) config.description = bytes(config.description);
  const support = await VideoDecoder.isConfigSupported(config);
  if (!support.supported) return {supported: false};
  const canvas = document.createElement('canvas');
  canvas.width = config.codedWidth; canvas.height = config.codedHeight;
  const ctx = canvas.getContext('2d', {willReadFrequently: true});
  const frames = [], images = [];
  let failure = null;
  const start = performance.now();
  const decoder = new VideoDecoder({error: e => { failure = String(e); }, output: frame => {
    try {
      ctx.drawImage(frame, 0, 0);
      let sequence = 0;
      for (let bit = 0; bit < 16; bit++) {
        const rgb = ctx.getImageData(Math.round((marker.x + 30 + bit * 12) * marker.scale),
          Math.round((marker.y + 28) * marker.scale), 1, 1).data;
        if (rgb[0] + rgb[1] + rgb[2] > 384) sequence += 1 << bit;
      }
      if (samples.includes(frames.length)) images.push({index: frames.length, png: canvas.toDataURL()});
      frames.push({timestamp: frame.timestamp, sequence});
    } catch (e) { failure = String(e); } finally { frame.close(); }
  }});
  try {
    decoder.configure(config);
    for (const packet of packets) {
      while (decoder.decodeQueueSize > 4 && !failure) await new Promise(resolve => setTimeout(resolve, 1));
      if (failure) throw new Error(failure);
      decoder.decode(new EncodedVideoChunk({...packet, data: bytes(packet.data)}));
    }
    await decoder.flush();
    if (failure) throw new Error(failure);
    return {supported: true, frames, images, decode_and_readback_ms: performance.now() - start};
  } finally { if (decoder.state !== 'closed') decoder.close(); }
}"""


def main():
    run = ROOT / '.local/verification' / f"encoding-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'offline encoding of native Qt/Smithay output, software browser decoding',
              'gpu_validation': False, 'live_video_transport': False, 'input_to_photon': False, 'cases': []}
    process = fixture = browser = session = None
    link = ''
    try:
        result['ffmpeg'] = subprocess.check_output([str(VIDEO / 'ffmpeg'), '-version'], env=VIDEO_ENV,
                                                  text=True).splitlines()[0]
        assert result['ffmpeg'].startswith('ffmpeg version 5.1.9-0+deb12u1 ')
        result['source_sha256'] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            'scripts/measure-encoding.py', 'scripts/browser_fixture.py', 'tests/clients/render_probe.py',
            'tests/clients/RenderProbe.qml', 'dependencies/video-packages.txt', 'dependencies/video-packages.sha256')}
        result['media_binary_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [VIDEO / 'ffmpeg', VIDEO / 'ffprobe', *sorted((VIDEO.parent / 'lib/x86_64-linux-gnu').glob('libvpx.so.*')),
                      *sorted((VIDEO.parent / 'lib/x86_64-linux-gnu').glob('libx264.so.*'))] if not p.is_symlink()}
        result['environment'] = {'cpu_model': next(line.split(':', 1)[1].strip() for line in
            Path('/proc/cpuinfo').read_text().splitlines() if line.startswith('model name')),
            'encoder_threads': 4, 'render_nodes': [p.name for p in Path('/dev/dri').glob('renderD*')],
            'fonts': subprocess.check_output(['fc-match', '-f', '%{family}: %{file}\n', 'sans:lang=zh-cn'], text=True)}
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-remote', '--output-dir', str(run)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def startup():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(startup, 'encoding session', 40)
        session = json.loads((run / 'session.json').read_text())
        qt_env, _ = prepare(dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
            WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
            QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
            QT_IM_MODULE='none', XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache')),
            'luma')
        with (run / 'render-probe.log').open('wb') as log:
            fixture = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), str(ROOT / 'tests/clients/render_probe.py')],
                                       env=qt_env, stdout=log, stderr=log, start_new_session=True)
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright)
            page = browser.page
            result['browser'] = browser.browser.version
            link = (run / 'remote-url').read_text().strip()
            page.goto(link)
            page.locator('body[data-state="connected"]').wait_for()
            browser.focus()
            def geometry():
                return next((w for w in control.state()['state']['windows'] if w['pid'] == fixture.pid), None)
            geom = wait(geometry, 'native rendering fixture')
            cdp = page.context.new_cdp_session(page)
            sequence = 0
            for name, scale, motion in [('static-1x', 1, False), ('static-2x', 2, False), ('motion-1x', 1, True)]:
                print('capture', name, flush=True)
                cdp.send('Emulation.setDeviceMetricsOverride', {'width': 1440 + scale * 4, 'height': 1040,
                                                               'deviceScaleFactor': scale, 'mobile': False})
                def settled():
                    output = control.state()['state']['outputs'][0]
                    return output['scale'] == scale and page.evaluate('document.body.dataset.state') == 'connected'
                wait(settled, 'native output scaling')
                page.wait_for_timeout(400)
                geom = geometry()
                canvas = page.locator('#desktop canvas')
                box = canvas.bounding_box()
                page.mouse.click(box['x'] + geom['x'] + 400, box['y'] + geom['y'] + 60)
                path = run / name
                path.mkdir()
                sources = []
                count = 30 if motion else 1
                for index in range(count):
                    if motion:
                        page.keyboard.press('Space')
                        sequence += 1
                    destination = path / f'{index:03}.png'
                    def captured():
                        source = capture(session['display'], session['xauthority'], destination, session['host_window'])
                        return source if barcode(source, geom, scale) == sequence else None
                    source = wait(captured, 'source frame ' + str(sequence))
                    sources.append(destination)
                # Compare the last actual native frame with the live lossless browser canvas.
                def decoded_reference():
                    png = canvas.evaluate('c => c.toDataURL()').split(',', 1)[1]
                    decoded = Image.open(io.BytesIO(base64.b64decode(png))).convert('RGB')
                    return decoded if compare(source, decoded)['exact'] else None
                decoded = wait(decoded_reference, 'pixel-exact live reference', 15)
                decoded.save(path / 'lossless-browser.png')
                case = {'name': name, 'scale': scale, 'geometry': geom, 'frame_count': 30,
                        'source_frames': len(sources), 'source_sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},
                        'lossless_reference': compare(source, decoded), 'codecs': []}
                result['cases'].append(case)
                inputs = ['-framerate', '30', '-i', str(path / '%03d.png')] if motion else [
                    '-loop', '1', '-framerate', '30', '-i', str(sources[0])]
                for profile in PROFILES:
                    print('encode/decode', name, profile, flush=True)
                    encoded, packets = encode(path, inputs, profile, profile)
                    case['codecs'].append(encoded)
                    decoded = page.evaluate(DECODE, {'config': encoded['config'], 'packets': packets,
                                                    'marker': dict(x=geom['x'], y=geom['y'], scale=scale),
                                                    'samples': [0, 15, 29]})
                    encoded['browser_decode'] = {k: v for k, v in decoded.items() if k != 'images'}
                    if not decoded['supported']:
                        continue
                    assert len(decoded['frames']) == 30
                    assert [f['sequence'] for f in decoded['frames']] == (list(range(1, 31)) if motion else [sequence] * 30)
                    assert [f['timestamp'] for f in decoded['frames']] == sorted(p['timestamp'] for p in packets)
                    encoded['comparisons'] = []
                    for item in decoded['images']:
                        image = Image.open(io.BytesIO(base64.b64decode(item['png'].split(',', 1)[1]))).convert('RGB')
                        image.save(path / f"{profile}-{item['index']:02}.png")
                        reference = Image.open(sources[item['index'] if motion else 0]).convert('RGB')
                        def region(x, y, width, height):
                            return tuple(round(v * scale) for v in (geom['x'] + x, geom['y'] + y,
                                                                   geom['x'] + x + width, geom['y'] + y + height))
                        encoded['comparisons'].append({'frame': item['index'], 'full': compare(reference, image),
                            'text': compare(reference, image, region(24, 72, 850, 258)),
                            'chroma_lines': compare(reference, image, region(24, 348, 800, 32))})
                (run / 'partial-result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
            browser.close()
            browser = None
        result['passed'] = all(c['lossless_reference']['exact'] and any(v['browser_decode']['supported'] for v in c['codecs'])
                               for c in result['cases'])
    except Exception as error:
        result.update(passed=False, error=str(error).replace(link.split('#token=')[-1], '<redacted>') if link else str(error))
    finally:
        if browser:
            browser.close()
        if fixture and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            owned = [session['session_pid'], session['compositor_pid'], session['shell_pid'],
                     *session['remote_pids'], *([fixture.pid] if fixture else [])]
            with socket.socket() as probe:
                port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                'credentials_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned)}
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'measurement failed'))


if __name__ == '__main__':
    main()
