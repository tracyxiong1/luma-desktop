"""Native, authenticated RFB and HD viewer input for isolated desktop validators."""
from contextlib import ExitStack, contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import time
import urllib.error
import urllib.request
import uuid

from validation import display_retired, pin_paths, wait, x11_display_paths

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('_rfb_validation_transport', ROOT/'scripts/verify-remote-input-integration.py')
_transport = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_transport)


def supports_remote_fixed_size(product_root):
    python = str(product_root/'.local/venv/bin/python') if (product_root/'bundle.json').is_file() else '/usr/bin/python3'
    help_text = subprocess.check_output(
        [python, '-B', str(product_root/'scripts/run-session.py'), '--help'],
        text=True, timeout=15,
    )
    return '--remote-fixed-size' in help_text


def wait_for_frame_encoding(exporter_log, encoding, offset=0):
    initial = f'Using {encoding} encoding for client'.encode()
    switched = f' to {encoding} Encoding for client'.encode()

    def active():
        with exporter_log.open('rb') as stream:
            stream.seek(offset)
            log = stream.read()
            return initial in log or switched in log

    wait(active, f'exporter uses {encoding}')


def verify_frame_encoding(offers, exporter_log, *, bandwidth_saving=False, offset=0):
    assert offers, 'browser did not offer an RFB encoding list'
    chosen = offers[-1]
    assert {0, 1, 5} <= set(chosen), chosen
    if bandwidth_saving:
        assert 7 in chosen and -255 in chosen and chosen.index(7) < chosen.index(5), chosen
    else:
        assert 7 not in chosen, chosen
    # The pinned exporter leaves JPEG disabled without either quality range.
    assert not any(-32 <= code <= -23 or -512 <= code <= -412 for code in chosen), chosen
    wait_for_frame_encoding(exporter_log, 'tight' if bandwidth_saving else 'hextile', offset)
    return chosen


class RemoteInput:
    """Use the ordinary gateway and its owner-bound HTTP output endpoint."""
    def __init__(self, session, run, control, *, cookie=None):
        self.run = run
        self.base = session['remote']['url'].rstrip('/')
        self.cookie = ''
        self.lease = str(uuid.uuid4())
        self.socket = None
        self.position = (0, 0)
        self.buttons = 0
        self.sequence = 0
        if cookie is None:
            secret = (run/'remote-url').read_text().strip().split('#token=',1)[1]
            status, headers, body = self.http('/session', {'token': secret})
            assert status==200 and body['authenticated']
            cookie = headers['Set-Cookie'].split(';',1)[0]
        self.cookie = cookie
        # The compositor may retire input before the old WebSocket handler
        # releases the connection. Match the viewer's admission checks.
        wait(lambda: (state := self.http('/session')[2])['authenticated']
             and not state['busy'] and state.get('input_ready') and state['input_state'] == 'fenced',
             'authenticated gateway ready for a new input lease')
        try:
            self.socket = _transport.RfbWebSocket(self.base, self.cookie, self.lease, self.event)
            self.handshake = self.socket.handshake()
            self.active = wait(lambda: (r if (r:=control.request('remote_input_status')['remote_input'])['phase']=='active'
                               and r['browser_lease']==self.lease else None), 'actual RFB input lease')
        except BaseException:
            if self.socket:
                self.socket.close()
            raise

    def event(self, kind, **values):
        with (self.run/'rfb-input.jsonl').open('a') as log:
            log.write(json.dumps(dict(time_ns=time.monotonic_ns(), kind=kind, **values))+'\n')

    def http(self, path, data=None):
        headers = {'Origin': self.base}
        if self.cookie:
            headers['Cookie'] = self.cookie
        if data is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base+path, headers=headers,
            data=None if data is None else json.dumps(data).encode())
        try:
            response = urllib.request.urlopen(request,timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            content = response.read()
            return response.status, dict(response.headers), json.loads(content) if content else None

    @staticmethod
    def symbol(name):
        names = {'ctrl':0xffe3, 'Control_L':0xffe3, 'shift':0xffe1, 'Shift_L':0xffe1,
                 'XF86Forward':0x1008ff27, 'alt':0xffe9, 'Super_L':0xffeb, 'Return':0xff0d, 'KP_Enter':0xff8d, 'Escape':0xff1b,
                 'BackSpace':0xff08, 'Tab':0xff09, 'Menu':0xff67, 'Right':0xff53, 'Left':0xff51,
                 'Down':0xff54, 'Up':0xff52, 'Home':0xff50, 'End':0xff57, 'Insert':0xff63, 'Delete':0xffff,
                 'KP_Home':0xff95, 'KP_End':0xff9c,
                 'Page_Up':0xff55, 'Page_Down':0xff56, 'space':0x20,
                 'bracketleft':0x5b, 'bracketright':0x5d,
                 'equal':0x3d, 'minus':0x2d, 'slash':0x2f, 'grave':0x60,
                 'F1':0xffbe, 'F2':0xffbf, 'F3':0xffc0, 'F4':0xffc1, 'F5':0xffc2,
                 'F6':0xffc3, 'F7':0xffc4, 'F8':0xffc5, 'F9':0xffc6, 'F10':0xffc7,
                 'F11':0xffc8, 'F12':0xffc9}
        if name in names:
            return names[name]
        assert len(name)==1 and ord(name)<128, 'Unsupported validation key '+name
        return ord(name)

    def send(self, payload, label):
        self.socket.send(payload,label)

    def scroll_pixels(self, dy):
        """Send a vertical wheel delta at the current physical pointer position."""
        self.send(struct.pack('!BHHhh', 254, *self.position, 0, round(dy * 16)), 'vertical pixel scroll')

    def cancel_pointer(self):
        self.send(_transport.key(0xffd3, True) + _transport.key(0xffd3, False),
                  'the browser pointer-cancel marker')

    def input(self, *arguments):
        """Execute the small explicit input vocabulary used by these validators."""
        args = list(arguments)
        while args:
            command = args.pop(0)
            if command=='mousemove':
                self.position = (int(args.pop(0)),int(args.pop(0)))
                self.send(_transport.pointer(self.buttons,*self.position),'actual RFB pointer motion')
            elif command in ('click','mousedown','mouseup'):
                button = int(args.pop(0))
                if 4<=button<=7:
                    assert command=='click', 'RFB wheel steps must be complete pulses'
                    bit=1<<(button-1)
                    self.send(_transport.pointer(self.buttons|bit,*self.position),'actual RFB wheel step')
                    self.send(_transport.pointer(self.buttons,*self.position),'actual RFB wheel release')
                    continue
                assert 1<=button<=3 or button==8
                bit = 1<<(button-1)
                if command!='mouseup':
                    self.buttons |= bit
                    self.send(_transport.pointer(self.buttons,*self.position),'actual RFB button down')
                if command!='mousedown':
                    self.buttons &= ~bit
                    self.send(_transport.pointer(self.buttons,*self.position),'actual RFB button up')
            elif command in ('keydown','keyup'):
                self.send(_transport.key(self.symbol(args.pop(0)),command=='keydown'),'actual RFB held key')
            elif command=='key':
                assert args
                # The validator sends key operations last in each input batch.
                while args and args[0] not in ('mousemove','click','mousedown','mouseup','key','keydown','keyup','type','sleep'):
                    keys = [self.symbol(k) for k in str(args.pop(0)).split('+')]
                    self.send(b''.join(_transport.key(k,True) for k in keys)
                              +b''.join(_transport.key(k,False) for k in reversed(keys)), 'actual RFB key pair')
            elif command=='type':
                if args and args[0]=='--clearmodifiers':
                    args.pop(0)
                if args and args[0]=='--':
                    args.pop(0)
                assert len(args)==1
                text = args.pop(0);assert text.isascii()
                for char in text:
                    self.send(_transport.key(ord(char),True)+_transport.key(ord(char),False),'actual RFB text character')
                    time.sleep(.01)
            elif command=='sleep':
                time.sleep(float(args.pop(0)))
            else:
                raise AssertionError('Unsupported remote validation input '+str(command))

    def configure_output(self, width, height, scale):
        self.sequence += 1
        code, _, body = self.http('/output',dict(lease=self.lease,sequence=self.sequence,
                                               width=width,height=height,scale=scale))
        assert code==202, body
        return dict(status='accepted',**body)

    def set_secondary_connected(self, connected):
        self.sequence += 1
        code, _, body = self.http('/output/secondary', dict(lease=self.lease, sequence=self.sequence,
                                                            connected=connected))
        assert code == 202, body
        return dict(status='accepted', **body)

    def set_secondary_rotation(self, rotation):
        self.sequence += 1
        code, _, body = self.http('/output/secondary/rotation',
                                  dict(lease=self.lease, sequence=self.sequence, rotation=rotation))
        assert code == 202, body
        return dict(status='accepted', **body)

    def close(self, control):
        if self.socket is None:
            return None
        try:
            code, _, body = self.http('/disconnect',dict(lease=self.lease))
            assert code==202,body
            retired = wait(lambda: (r if (r:=control.request('remote_input_status')['remote_input'])['phase']=='fenced'
                            and r['terminal_count']>self.active['terminal_count'] else None), 'actual RFB terminal fence')
            self.event('actual_terminal',remote_input=retired)
            return retired
        finally:
            self.socket.close()
            self.socket = None


class ViewerInput:
    def __init__(self, page):
        self.page = page
        self.canvas = page.locator('#desktop canvas').first
        self.canvas.wait_for()
        self.canvas.focus()

    def input(self, *args):
        keys = {'ctrl': 'Control', 'shift': 'Shift', 'alt': 'Alt', 'Super_L': 'Meta',
                'Shift_L': 'Shift', 'Menu': 'ContextMenu', 'grave': 'Backquote',
                'Return': 'Enter', 'space': 'Space', 'BackSpace': 'Backspace',
                'Down': 'ArrowDown', 'Right': 'ArrowRight', 'Left': 'ArrowLeft', 'Up': 'ArrowUp'}
        keyboard = self.page.keyboard
        commands = iter(args)
        for op in commands:
            if op == 'mousemove':
                box = self.canvas.evaluate('''canvas => {
                    const rect = canvas.getBoundingClientRect();
                    return [rect.x, rect.y, rect.width / canvas.width, rect.height / canvas.height];
                }''')
                self.page.mouse.move(box[0] + next(commands)*box[2], box[1] + next(commands)*box[3])
            elif op in ('click', 'mousedown', 'mouseup'):
                button = {1: 'left', 3: 'right'}[next(commands)]
                if op != 'mouseup':
                    self.page.mouse.down(button=button)
                if op != 'mousedown':
                    self.page.mouse.up(button=button)
            elif op == 'sleep':
                self.page.wait_for_timeout(float(next(commands)) * 1000)
            elif op == 'type':
                assert next(commands) == '--clearmodifiers'
                value = next(commands)
                for char in (next(commands) if value == '--' else value):
                    keyboard.press('Shift+' + char if char.isupper() else char, delay=15)
            else:
                key = '+'.join(keys.get(k, k) for k in next(commands).split('+'))
                {'key': keyboard.press, 'keydown': keyboard.down, 'keyup': keyboard.up}[op](key)


class HDViewer(ViewerInput):
    """Only the viewing browser uses the fixture's X server. Luma runs Headless."""

    def __init__(self, stack, run, session, product, bundle, control, result):
        from browser_fixture import BrowserFixture
        from playwright.sync_api import sync_playwright
        from remote_measurement import ViewerMeasurement, check_capture, link_mode

        assert control.request('metrics')['render_backend']['kind'] == 'headless'
        assert not (run/'backend-display.json').exists()
        result['capture'] = check_capture(session, 'headless', product, bundle)
        result['host_backend'] = 'headless'
        browser = BrowserFixture(run, stack.enter_context(sync_playwright()))
        stack.callback(browser.close)
        self.display = browser.env['DISPLAY']
        self.pids = [child.pid for child in browser.children]
        with Path('/proc', str(self.pids[-1]), 'exe').open('rb') as binary:
            result['browser'] = dict(version=browser.browser.version,
                                     sha256=hashlib.file_digest(binary, 'sha256').hexdigest())
        page = browser.page
        # A drag check may open another viewer in the same desktop.
        exporter = run/'remote-exporter-1.log'
        offset = exporter.stat().st_size
        self.viewer = ViewerMeasurement(page)
        stack.callback(self.viewer.close)
        link = (run/'remote-url').read_text().strip()
        assert link_mode(link) == 'hd'
        try:
            page.goto(link)
        except Exception:
            # The navigation target contains a one-use login fragment.
            raise RuntimeError('Could not open the isolated HD viewer') from None
        page.locator('body[data-state=connected] #desktop canvas').wait_for(timeout=20000)
        browser.focus()
        wait_for_frame_encoding(exporter, 'tight', offset)
        super().__init__(page)
        self.run = run
        self.session = session
        active = control.request('remote_input_status')['remote_input']
        self.lease = active['browser_lease']
        self.terminal_count = active['terminal_count']
        self.connection = self.viewer.hd_connection(session, control, active, self.lease, scale=1)
        result['hd_connection'] = self.connection

    def check(self, control):
        active = control.request('remote_input_status')['remote_input']
        assert self.viewer.hd_connection(self.session, control, active, self.lease, scale=1) == self.connection
        assert active['terminal_count'] == self.terminal_count

    def close(self, control):
        self.check(control)
        self.page.close()

        def terminal():
            current = control.request('remote_input_status')['remote_input']
            if current['phase'] == 'fenced' and current['terminal_count'] == self.terminal_count + 1:
                return current

        retired = wait(terminal, 'HD viewer input retirement')
        # Normal retirement keeps the last owner and terminal identity for
        # duplicate notices. It must not permit further input or change owner.
        assert not retired['allows_input'] and retired['browser_lease'] == self.lease
        assert retired['expected_terminal'] == retired['terminal_count']
        assert all(retired[key] == self.connection[key] for key in ('owner_generation', 'lease_generation'))
        return {key: retired[key] for key in ('phase', 'allows_input', 'terminal_count')}


@contextmanager
def headless_viewer(driver, kind, size, scale):
    if kind == 'firefox':
        browser = driver.firefox.launch(executable_path=os.getenv('LUMA_TEST_FIREFOX'))
    else:
        # Equal native and emulated DPR keeps wheel deltas in CSS pixels.
        browser = driver.chromium.launch(
            executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
            chromium_sandbox=True, args=['--disable-gpu', '--disable-background-networking',
                                          f'--force-device-scale-factor={scale}'])
    try:
        page = browser.new_page(viewport={'width': size[0], 'height': size[1]}, device_scale_factor=scale)
        yield page, page.bring_to_front
    finally:
        browser.close()


@contextmanager
def desktop_input(args, run, session, product, bundle, control, result):
    """Preserve the browser assertion even if retiring the input also fails."""
    with ExitStack() as pins, ExitStack() as clients:
        if args.direct_desktop:
            detail = result['direct_viewer'] = {}
            remote = HDViewer(clients, run, session, product, bundle, control, detail)
            paths = pins.enter_context(pin_paths(x11_display_paths(remote.display)))
        elif args.remote_input:
            remote = RemoteInput(session, run, control)
        else:
            remote = None
        failure = None
        try:
            yield remote
        except BaseException as error:
            failure = error
            raise
        finally:
            try:
                if remote:
                    retirement = remote.close(control)
                if args.direct_desktop:
                    detail['retirement'] = retirement
                    clients.close()
                    retired, detail['display_paths'] = display_retired(paths)
                    detail['cleanup'] = retired and all(not Path('/proc', str(pid)).exists() for pid in remote.pids)
                    assert detail['cleanup'], 'HD viewer processes or display still active'
            except Exception as error:
                if failure is None:
                    raise
                result['input_cleanup_error'] = repr(error)
                failure.add_note(f'Input cleanup also failed: {error!r}')
