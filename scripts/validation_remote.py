"""Authenticated RFB input for isolated end-to-end desktop validators."""
import importlib.util
import json
from pathlib import Path
import time
import urllib.error
import urllib.request
import uuid

from validation import wait

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('_rfb_validation_transport', ROOT/'scripts/verify-remote-input-integration.py')
_transport = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_transport)


class RemoteInput:
    """Use the ordinary gateway and its owner-bound HTTP output endpoint."""
    def __init__(self, session, run, control):
        self.run = run
        self.base = session['remote']['url'].rstrip('/')
        self.cookie = ''
        self.lease = str(uuid.uuid4())
        self.socket = None
        self.position = (0, 0)
        self.buttons = 0
        self.sequence = 0
        secret = (run/'remote-url').read_text().strip().split('#token=',1)[1]
        status, headers, body = self.http('/session', {'token': secret})
        assert status==200 and body['authenticated']
        self.cookie = headers['Set-Cookie'].split(';',1)[0]
        wait(lambda: self.http('/session')[2].get('input_ready'), 'gateway input ready')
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
                 'alt':0xffe9, 'Super_L':0xffeb, 'Return':0xff0d, 'Escape':0xff1b,
                 'BackSpace':0xff08, 'Tab':0xff09, 'Right':0xff53, 'Left':0xff51,
                 'Down':0xff54, 'Up':0xff52, 'Home':0xff50, 'End':0xff57, 'space':0x20,
                 'F2':0xffbf, 'F3':0xffc0, 'F6':0xffc3, 'F8':0xffc5, 'F9':0xffc6, 'F10':0xffc7, 'F11':0xffc8, 'F12':0xffc9}
        if name in names:
            return names[name]
        assert len(name)==1 and ord(name)<128, 'Unsupported validation key '+name
        return ord(name)

    def send(self, payload, label):
        self.socket.send(payload,label)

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
                assert 1<=button<=3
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
