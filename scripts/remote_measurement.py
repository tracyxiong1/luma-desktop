"""Identity and negotiation checks shared by remote desktop measurements."""
import hashlib
from pathlib import Path
import re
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
