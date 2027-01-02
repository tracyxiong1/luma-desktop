"""Identity and negotiation checks shared by remote desktop measurements."""
import base64
import hashlib
from pathlib import Path
import re
from statistics import median
from urllib.parse import parse_qs, urlsplit


MODES = ('rfb', 'hd', 'low-bandwidth')
LOAD_TITLES = ('Luma Notes', 'Luma GTK Probe', 'Luma Chromium Probe', 'Luma X11 Probe',
               'Luma Render Probe', 'Latency load motion A', 'Latency load motion B', 'Latency load static')
DEFAULT_LINKS = ('direct-loopback', 'relay-loopback', 'rtt20-50mbps', 'rtt80-5mbps')
NETWORK_PROFILES = {
    'direct-loopback': (0, None), 'relay-loopback': (0, None),
    'rtt20-50mbps': (.01, 50_000_000), 'rtt80-5mbps': (.04, 5_000_000),
    'rtt20-unlimited': (.01, None), 'rtt0-50mbps': (0, 50_000_000),
}
FRAME_ENCODING_LOG = re.compile(rb'(?:Using (hextile|tight) encoding| to (hextile|tight) Encoding) for client')

SOLID_CANVAS = """(c, [r, g, b]) => {
    const p = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    for (let i = 0; i < p.length; i += 4) {
        if (p[i] !== r || p[i+1] !== g || p[i+2] !== b || p[i+3] !== 255) return false;
    }
    return p.length > 0;
}"""


def grid_motion(ticks, inputs, *, callbacks=None):
    """Use only successive visible changes during input, even in raw summaries."""
    active = [t for t in ticks if inputs[0] <= t <= inputs[-1]]
    gaps = [b - a for a, b in zip(active, active[1:])]
    ordered = sorted(gaps)
    result = dict(changes=len(active), first_ms=active[0] - inputs[0] if active else None,
                  active_ms=inputs[-1] - inputs[0], active_gaps_ms=gaps,
                  median_ms=median(ordered) if ordered else None,
                  p95_ms=ordered[(95 * len(ordered) - 1) // 100] if ordered else None,
                  max_gap_ms=ordered[-1] if ordered else None)
    if gaps and callbacks is not None:
        # Measure both clocks inside the same interval. A delayed callback
        # elsewhere in the run says nothing about this particular gap.
        index = gaps.index(ordered[-1])
        start, end = active[index:index+2]

        def longest_pause(times):
            bounds = [start, *(t for t in times if start < t < end), end]
            return max(b - a for a, b in zip(bounds, bounds[1:]))

        result['longest_gap'] = dict(start_ms=start - inputs[0], callback_pause_ms=longest_pause(callbacks),
                                     input_pause_ms=longest_pause(inputs))
    return result


def launch_flags(backend, mode):
    if backend == 'headless' and mode in ('hd', 'low-bandwidth'):
        return ['--direct-desktop'] + (['--low-bandwidth'] if mode == 'low-bandwidth' else [])
    if mode == 'rfb' and backend in ('headless', 'x11'):
        return ['--with-remote'] + (['--headless'] if backend == 'headless' else [])
    raise ValueError('Direct viewer modes require the headless backend')


def link_mode(link):
    params = parse_qs(urlsplit(link).query, keep_blank_values=True)
    if 'lite' not in params and 'hd' not in params:
        return 'rfb'
    if params.get('lite') == ['1']:
        if params.get('hd') == ['1']:
            return 'hd'
        if params.get('hd', ['0']) == ['0']:
            return 'low-bandwidth'
    raise ValueError('Ambiguous viewer mode in launch link')


def check_capture(session, backend, product, manifest=None):
    """Check the running binary, not just its recorded name or the package default."""
    if session.get('host_backend') != backend:
        raise ValueError('Unexpected compositor host backend')
    exporter = session['remote_exporter']
    if backend == 'headless':
        if any(session.get(field) is not None for field in ('display', 'xauthority', 'host_window')):
            raise ValueError('Headless session has a host display')
        path = '.local/remote/headless-capture'
        kind, key = 'headless-capture', 'headless_capture_sha256'
    else:
        stock = '-viewonly' in exporter['argv']
        if manifest and (manifest['remote'].get('capture') == 'stock') != stock:
            raise ValueError('Unexpected X11 capture runtime')
        path = '.local/remote/usr/bin/x11vnc' if stock else '.local/remote-exporter/bin/x11vnc'
        kind, key = ('stock-x11vnc' if stock else 'x11vnc'), 'exporter_sha256'
    running = Path('/proc', str(exporter['pid']), 'exe')
    if running.resolve(strict=True) != (product/path).resolve(strict=True):
        raise ValueError('Running exporter is outside the selected runtime')
    with running.open('rb') as binary:
        digest = hashlib.file_digest(binary, 'sha256').hexdigest()
    if digest != exporter['binary_sha256'] or (manifest and digest != manifest['remote'].get(key)):
        raise ValueError('Running exporter digest mismatch')
    return dict(backend=backend, kind=kind, sha256=digest)


def negotiation(url):
    # Only retain non-sensitive protocol flags. Never persist the lease or the URL.
    parts = urlsplit(url)
    if parts.path != '/websocket':
        return None
    fields = parse_qs(parts.query, keep_blank_values=True)
    images = fields.get('images', ['0'])
    return dict(interactive=fields.get('interactive') == ['1'], receipt=fields.get('receipt') == ['1'],
                images=int(images[0]) if images in (['0'], ['1'], ['2'], ['3']) else -1)


ECHO_FLAGS = {'images': '3', 'receipt': '1', 'interactive': '1', 'echo': '1'}


def compact_echo(url):
    """A binary control tag is meaningful only on the negotiated desktop socket."""
    parts = urlsplit(url)
    if parts.scheme not in ('ws', 'wss') or parts.path != '/websocket':
        return False
    params = parse_qs(parts.query, keep_blank_values=True)
    return all(params.get(key) == [value] for key, value in ECHO_FLAGS.items())


def health_reply(frame, compact=False):
    """Return the original text for watchdog matching, never a pixel response."""
    if isinstance(frame, str):
        return frame if frame.startswith(('luma-health:', 'h:')) else None
    if compact and isinstance(frame, bytes) and frame.startswith(b'\x42'):
        if len(frame) != 17:
            raise ValueError('Invalid compact health reply')
        return 'h:' + base64.b64encode(frame[1:]).decode('ascii').rstrip('=')
    return None


def check_viewer(mode, state, handshakes):
    if mode not in MODES or len(handshakes) != 1 or state['connected'] is not True:
        raise ValueError('Expected one connected desktop socket during measurement')
    observed = handshakes[0]
    direct = mode != 'rfb'
    if (state['interactive'] is not direct or state['hd'] is not (mode == 'hd')
            or observed['interactive'] is not direct or observed['receipt'] is not True
            or type(observed['images']) is not int
            or observed['images'] not in ((1, 2, 3) if direct else (0,))):
        raise ValueError('Viewer mode or WebSocket negotiation mismatch')
    if direct and state['bandwidth_mode'] != 'automatic':
        raise ValueError('Direct viewer encoding was manually overridden')
    return dict(mode=mode, handshake=observed, **state)


def wait_connected(page, timeout=20000):
    """Observe viewer readiness on animation frames, without locator retry backoff."""
    page.wait_for_function("() => document.body?.dataset.state === 'connected'", timeout=timeout)
    canvas = page.locator('body[data-state=connected] #desktop canvas').first
    assert canvas.is_visible(), 'Connected viewer has no visible canvas'
    return canvas


class IdleRecoveryPhase:
    """Observe both watchdogs without inserting traffic or reading the viewer's state."""
    # RFB FramebufferUpdateRequest, non-incremental, 1 x 1 at the origin.
    pixel_request = bytes((3, 0, 0, 0, 0, 0, 0, 1, 0, 1))

    def __init__(self, *, compact=False):
        self.compact = compact
        self.probe = self.echo = self.pixel = self.frame = -float('inf')
        self._pending = None

    def record(self, frame, sent, now):
        text = health_reply(frame, self.compact and not sent)
        if text is not None:
            if sent:
                self._pending = text
                self.probe = now
                self.echo = -float('inf')
            elif text == self._pending:
                self._pending = None
                self.echo = now
        elif sent:
            if frame == self.pixel_request:
                self.pixel = now
        elif isinstance(frame, bytes):
            self.frame = now

    def ready(self, now):
        # The first quiet cycle with both replies back is a conservative cut.
        # The 100 ms JS timer may send the two probes one tick apart.
        return (self.probe <= self.echo <= now and self.pixel <= self.frame <= now
                and now - min(self.probe, self.pixel) <= .250)

    def snapshot(self, now):
        return {key + '_age_ms': round((now - getattr(self, key)) * 1000, 1)
                for key in ('probe', 'echo', 'pixel', 'frame') if getattr(self, key) >= 0}


class ViewerMeasurement:
    """Record only connection metadata and DOM state, without touching the RFB parser."""
    def __init__(self, page):
        self.page = page
        self.handshakes = []
        self.page.on('websocket', self.on_socket)

    def on_socket(self, socket):
        flags = negotiation(socket.url)
        if flags is not None:
            self.handshakes.append(flags)

    def close(self):
        self.page.remove_listener('websocket', self.on_socket)

    def read(self, mode):
        state = self.page.evaluate("""() => {
            const canvas = document.querySelector('#desktop canvas');
            return {
                connected: document.body.dataset.state === 'connected',
                interactive: document.body.classList.contains('interactive-preview'),
                hd: Boolean(document.querySelector('#preview-hd')?.checked),
                bandwidth_mode: document.querySelector('#bandwidth-saving').dataset.mode,
                dpr: devicePixelRatio, width: canvas.width, height: canvas.height,
            };
        }""")
        return check_viewer(mode, state, self.handshakes)

    def hd_connection(self, session, control, owner, lease, *, scale):
        """Match the authenticated viewer to the actual presented single output."""
        assert owner['phase'] == 'active' and owner['delivery'] == 'control'
        assert owner['source_epoch'] == session['remote_input_source']
        assert owner['owner_pid'] == session['remote']['pid']
        assert lease and owner['browser_lease'] == lease
        assert link_mode(self.page.url) == 'hd' and not urlsplit(self.page.url).fragment
        state = self.read('hd')
        output, = control.state()['state']['outputs']
        assert output['configuration_id'] == output['presented_configuration_id']
        assert state['dpr'] == output['scale'] == scale
        assert state['width'] == output['physical_width'] == scale * output['width'] > 0
        assert state['height'] == output['physical_height'] == scale * output['height'] > 0
        return dict(viewer=state, scale=scale, owner_generation=owner['owner_generation'],
                    lease_generation=owner['lease_generation'])


def set_fixed_viewer_size(page, width, height):
    from playwright.sync_api import expect

    page.locator('#fixed-size-open').click()
    page.locator('#fixed-width').fill(str(width))
    page.locator('#fixed-height').fill(str(height))
    page.locator('#fixed-size-apply').click()
    expect(page.locator('#desktop-size')).to_have_text(f'桌面 {width}×{height}', timeout=15000)


def framebuffer_update_mode(page):
    return page.evaluate('''() => {
        const control = document.querySelector('#continuous-updates-control');
        const checkbox = document.querySelector('#continuous-updates');
        if (!control || !checkbox || document.body.dataset.state !== 'connected') return null;
        if (control.hidden) return 'pull';
        if (checkbox.disabled) return null;
        return checkbox.checked ? 'continuous' : 'pull';
    }''')


def frame_encoding_history(exporter_log, offset):
    with exporter_log.open('rb') as stream:
        stream.seek(offset)
        return [(initial or switched).decode('ascii') for initial, switched in
                FRAME_ENCODING_LOG.findall(stream.read())]
