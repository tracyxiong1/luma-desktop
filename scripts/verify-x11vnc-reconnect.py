#!/usr/bin/env python3
"""Bounded RFB regression for x11vnc auto-rate probing starving Unix accept.

Default verifies the production fixed scheduling hints. --baseline reproduces
the prior failure without those hints; both keep the banner deadline at 8 s.
Uses private Xvfb/window/raw RFB, not a browser or performance benchmark.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from display_lease import DisplayLease, wait_xserver

ap = argparse.ArgumentParser()
ap.add_argument('--baseline', action='store_true', help='expect the pre-fix 8 s banner timeout')
ap.add_argument('--read-delay', type=float, default=.4)
ap.add_argument('--after-full-delay', type=float, default=.5)
ap.add_argument('--warmup', type=float, default=4.2)
args = ap.parse_args()
run = ROOT / '.local/verification' / f"x11vnc-banner-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
run.mkdir(mode=0o700)
runtime = Path(tempfile.mkdtemp(prefix='luma-rfb-investigation-'))
result = {'scope': 'private Xvfb + owned window + pinned x11vnc + raw RFB client, no browser',
          'command': sys.argv, 'fixed_speeds': not args.baseline, 'events': [], 'passed': False,
          'performance_acceptance': False}
processes = []
connections = []
exporter_pid = None
exporter_start_ticks = None
lease = None
display = None
t0 = time.monotonic()


def record(event, **kw):
    item = {'event': event, 'elapsed_s': time.monotonic() - t0, 'unix_s': time.time(), **kw}
    result['events'].append(item)
    print(json.dumps(item), flush=True)


def owned_exporter_running():
    if exporter_pid is None:
        return False
    try:
        fields = Path(f'/proc/{exporter_pid}/stat').read_text().split(') ', 1)[1].split()
        return fields[19] == exporter_start_ticks and fields[0] != 'Z'
    except FileNotFoundError:
        return False


def receive(s, length):
    data = bytearray()
    while len(data) < length:
        part = s.recv(length - len(data))
        if not part:
            raise EOFError(f'closed at {len(data)}/{length} bytes')
        data.extend(part)
    return bytes(data)


def connect():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    s.settimeout(8)
    s.connect(str(runtime / 'rfb.sock'))
    connections.append(s)
    return s


def handshake(s):
    banner = receive(s, 12)
    assert banner == b'RFB 003.008\n', banner
    s.sendall(banner)
    security = receive(s, 1)[0]
    kinds = receive(s, security)
    assert 1 in kinds
    s.sendall(b'\x01')
    assert receive(s, 4) == b'\0' * 4
    s.sendall(b'\x01')
    init = receive(s, 24)
    width, height = struct.unpack('!HH', init[:4])
    bpp = init[4]
    name = receive(s, struct.unpack('!I', init[20:24])[0])
    record('handshake', width=width, height=height, bpp=bpp, name=name.decode(errors='replace'))
    assert bpp == 32
    encodings = [0, -239, -223, -224]
    s.sendall(struct.pack('!BBH', 2, 0, len(encodings)) + b''.join(struct.pack('!i', x) for x in encodings))
    return width, height


def frame(s):
    header = receive(s, 4)
    assert header[0] == 0, header.hex()
    rects = []
    for _ in range(struct.unpack('!H', header[2:])[0]):
        x, y, w, h, encoding = struct.unpack('!HHHHi', receive(s, 12))
        assert encoding in (0, -239, -223, -224), encoding
        size = w * h * 4 if encoding == 0 else w * h * 4 + ((w + 7) // 8) * h if encoding == -239 else 0
        data = receive(s, size)
        rects.append({'x': x, 'y': y, 'width': w, 'height': h,
                      'encoding': encoding, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    record('frame', rects=rects)
    return rects


try:
    lease = DisplayLease(100, 200)
    env = dict(os.environ, DISPLAY=f':{lease.number}', XAUTHORITY=str(runtime / 'Xauthority'))
    env.pop('WAYLAND_DISPLAY', None)
    env.pop('LUMA_CONTROL_TOKEN', None)
    env['LD_LIBRARY_PATH'] = str(ROOT / '.local/remote/usr/lib/x86_64-linux-gnu')
    subprocess.run(['xauth', '-f', env['XAUTHORITY'], 'add', env['DISPLAY'], '.', secrets.token_hex(16)],
                   check=True, capture_output=True)
    with (run / 'xvfb.log').open('wb') as log:
        xvfb = subprocess.Popen(['Xvfb', env['DISPLAY'], '-screen', '0', '3200x2400x24', '-nolisten', 'tcp',
                                 '-auth', env['XAUTHORITY'], '-noreset'], env=env, stdout=log, stderr=log,
                                start_new_session=True, pass_fds=(lease.fd,))
    processes.append(xvfb)
    wait_xserver(xvfb, lease.number)
    os.environ['XAUTHORITY'] = env['XAUTHORITY']
    x11 = ctypes.CDLL('libX11.so.6')
    P, U, I = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]; x11.XOpenDisplay.restype = P
    x11.XDefaultRootWindow.argtypes = [P]; x11.XDefaultRootWindow.restype = U
    x11.XCreateSimpleWindow.argtypes = [P,U,I,I,ctypes.c_uint,ctypes.c_uint,ctypes.c_uint,U,U]
    x11.XCreateSimpleWindow.restype = U
    x11.XMapWindow.argtypes = [P,U]
    x11.XSetWindowBackground.argtypes = [P,U,U]
    x11.XClearWindow.argtypes = [P,U]
    x11.XSync.argtypes = [P,I]
    x11.XCloseDisplay.argtypes = [P]
    display = x11.XOpenDisplay(env['DISPLAY'].encode())
    assert display
    win = x11.XCreateSimpleWindow(display, x11.XDefaultRootWindow(display), 0, 0, 1280, 800, 0, 0, 0x547090)
    x11.XMapWindow(display, win)
    x11.XSync(display, 0)
    executable = ROOT / '.local/remote/usr/bin/x11vnc'
    argv = [str(executable), '-display', env['DISPLAY'], '-auth', env['XAUTHORITY'],
            '-unixsock', str(runtime / 'rfb.sock'), '-id', str(win), '-xrandr', 'resize',
            '-rfbport', '0', '-rfbportv6', '0', '-forever', '-shared', '-nopw',
            '-nosel', '-noxrecord', '-nowireframe', '-noscrollcopyrect', '-noxdamage', '-clear_all']
    if not args.baseline:
        argv += ['-speeds', '0,100000,1']
    result['exporter_command'] = argv
    result['binary_sha256'] = hashlib.sha256(executable.read_bytes()).hexdigest()
    lib = ROOT / '.local/remote/usr/lib/x86_64-linux-gnu/libvncserver.so.0.9.14'
    result['libvncserver_sha256'] = hashlib.sha256(lib.read_bytes()).hexdigest()
    result['script_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    with (run / 'exporter.log').open('wb') as log:
        trace = subprocess.Popen(['strace', '-ff', '-ttt', '-T', '-s', '64', '-o', str(run / 'strace'),
                                  '-e', 'trace=network,close,pselect6,select,poll', *argv], env=env,
                                 stdout=log, stderr=log, start_new_session=True)
    processes.append(trace)
    end = time.monotonic() + 8
    while not (runtime / 'rfb.sock').exists():
        assert trace.poll() is None
        if time.monotonic() >= end:
            raise TimeoutError('private exporter startup')
        time.sleep(.02)
    children = Path(f'/proc/{trace.pid}/task/{trace.pid}/children').read_text().split()
    exporter_pid = next(int(pid) for pid in children
                        if Path(f'/proc/{pid}/exe').resolve() == executable.resolve())
    exporter_start_ticks = Path(f'/proc/{exporter_pid}/stat').read_text().split(') ', 1)[1].split()[19]
    with Path(f'/proc/{exporter_pid}/exe').open('rb') as running:
        result['running_exporter_sha256'] = hashlib.file_digest(running, 'sha256').hexdigest()
    assert result['running_exporter_sha256'] == result['binary_sha256']
    result['exporter_pid'] = exporter_pid
    result['exporter_start_ticks'] = exporter_start_ticks
    record('started', display=env['DISPLAY'], window=win, exporter_trace_pid=trace.pid,
           exporter_pid=exporter_pid, exporter_start_ticks=exporter_start_ticks)
    s = connect()
    width, height = handshake(s)
    s.sendall(struct.pack('!BBHHHH', 3, 0, 0, 0, width, height))
    frame(s)
    time.sleep(args.warmup)
    record('warmup_finished')
    # Drain cursor/initial auxiliary updates before placing a pending full
    # incremental request. The real repaint must be found by screen polling,
    # rather than arrive after an incidental small update consumed the request.
    s.sendall(struct.pack('!BBHHHH', 3, 0, 0, 0, 1, 1))
    frame(s)
    s.sendall(struct.pack('!BBHHHH', 3, 1, 0, 0, width, height))
    time.sleep(.2)
    x11.XSetWindowBackground(display, win, 0xa05060)
    x11.XClearWindow(display, win)
    x11.XSync(display, 0)
    record('real_x11_repaint')
    time.sleep(args.read_delay)
    for attempt in range(4):
        rects = frame(s)
        if sum(r['bytes'] for r in rects if r['encoding'] == 0) >= 10000:
            break
        s.sendall(struct.pack('!BBHHHH', 3, 1, 0, 0, width, height))
        record('incremental_after_small_update', attempt=attempt)
        time.sleep(args.read_delay)
    else:
        raise AssertionError('real repaint did not produce the target payload')
    time.sleep(args.after_full_delay)
    s.sendall(struct.pack('!BBHHHH', 3, 0, 0, 0, width, height))
    record('followup_full_request_sent')
    frame(s)
    time.sleep(.1)
    record('old_socket_close')
    s.close()
    start = time.monotonic()
    new = connect()
    record('new_socket_connected')
    try:
        banner = receive(new, 12)
        record('new_banner', wait_s=time.monotonic() - start, banner=banner.decode(errors='replace'))
        result['banner_received_within_8s'] = banner == b'RFB 003.008\n'
    except TimeoutError:
        record('new_banner_timeout', wait_s=time.monotonic() - start)
        result['banner_received_within_8s'] = False
    finally:
        new.close()
        record('new_socket_close')
    # Observation only after the failed attempt has closed; never retry or extend the 8 s deadline.
    observe_end = time.monotonic() + (9 if not result['banner_received_within_8s'] else .3)
    while time.monotonic() < observe_end:
        time.sleep(.1)
    assert result['banner_received_within_8s'] == (not args.baseline), result['events']
    result['passed'] = True
except BaseException:
    result['error'] = traceback.format_exc()
    print(result['error'], flush=True)
finally:
    for s in connections:
        s.close()
    if display:
        x11.XCloseDisplay(display)
    for p in reversed(processes):
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait(timeout=3)
    cleanup_deadline = time.monotonic() + 3
    while owned_exporter_running() and time.monotonic() < cleanup_deadline:
        time.sleep(.02)
    if owned_exporter_running():
        os.kill(exporter_pid, signal.SIGKILL)
        cleanup_deadline = time.monotonic() + 3
        while owned_exporter_running() and time.monotonic() < cleanup_deadline:
            time.sleep(.02)
    if lease:
        lease.close()
    shutil.rmtree(runtime)
    result['cleanup'] = {'processes_exited': all(p.poll() is not None for p in processes),
                         'exporter_exited': not owned_exporter_running(),
                         'exporter_proc_present': exporter_pid is not None and Path(f'/proc/{exporter_pid}').exists(),
                         'runtime_removed': not runtime.exists()}
    result['passed'] = (result['passed'] and result['cleanup']['processes_exited']
                        and result['cleanup']['exporter_exited'] and result['cleanup']['runtime_removed'])
    (run / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
    (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(run, flush=True)
sys.exit(0 if result['passed'] else 1)
