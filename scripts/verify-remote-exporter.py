#!/usr/bin/env python3
"""Verify an opt-in exporter build on private Xvfb; no compositor/lease claims."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
import traceback

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / 'dependencies/remote-exporter'
sys.path.insert(0, str(ROOT / 'scripts'))
from display_lease import DisplayLease, wait_xserver


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def wait(predicate, description, seconds=4):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('Timeout: ' + description)


def rows(path):
    if not path.exists():
        return []
    result = []
    for line in path.read_text().splitlines():
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return result


def receive(peer, length):
    data = bytearray()
    while len(data) < length:
        block = peer.recv(length - len(data))
        if not block:
            raise EOFError(f'EOF {len(data)}/{length}')
        data.extend(block)
    return bytes(data)


def handshake(path):
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.settimeout(8)
    peer.connect(str(path))
    try:
        assert receive(peer, 12) == b'RFB 003.008\n'
        peer.sendall(b'RFB 003.008\n')
        assert 1 in receive(peer, receive(peer, 1)[0])
        peer.sendall(b'\x01')
        assert receive(peer, 4) == bytes(4)
        peer.sendall(b'\x01')
        initial = receive(peer, 24)
        receive(peer, struct.unpack('!I', initial[20:24])[0])
        peer.sendall(struct.pack('!BBHi', 2, 0, 1, 0))
        return peer
    except BaseException:
        peer.close()
        raise


def key(symbol, down):
    return struct.pack('!BBHI', 4, bool(down), 0, symbol)


def pointer(mask, x, y):
    return struct.pack('!BBHH', 5, mask, x, y)


def keymap(display):
    lib = ctypes.CDLL('libX11.so.6')
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    handle = lib.XOpenDisplay(display.encode())
    assert handle
    try:
        keys = (ctypes.c_ubyte * 32)()
        lib.XQueryKeymap(handle, keys)
        return [k for k in range(8, 256) if keys[k // 8] & (1 << (k % 8))]
    finally:
        lib.XCloseDisplay(handle)


def scenario(name, run, build, manifest):
    folder = run / name
    folder.mkdir()
    processes, peers = [], []
    lease = None
    endpoint = ROOT / '.local' / f'exporter-rfb-{os.getpid()}.sock'
    assert not os.path.lexists(endpoint)
    assert len(str(endpoint).encode()) < 108
    result = dict(name=name, passed=False, checks=[], started_monotonic=time.monotonic())
    observer_log = folder / 'observer.jsonl'
    exporter_log = folder / 'exporter.log'

    def spawn(command, log, env, pass_fds=()):
        with log.open('wb') as stream:
            item = subprocess.Popen(command, env=env, stdout=stream, stderr=stream,
                                    start_new_session=True, pass_fds=pass_fds)
        processes.append(item)
        return item

    def events():
        return [r for r in rows(observer_log) if 'seq' in r]

    def marks():
        return [r for r in events() if r.get('kind') == 'key' and r.get('code') == 201]

    try:
        lease = DisplayLease(350, 400)
        display = f':{lease.number}'
        env = dict(os.environ, DISPLAY=display, XAUTHORITY=str(folder / 'Xauthority'),
                   LD_LIBRARY_PATH=str(build / 'sysroot/usr/lib/x86_64-linux-gnu'))
        for variable in list(env):
            if variable.startswith('LUMA_FENCE_') or variable == 'LD_PRELOAD':
                env.pop(variable)
        os.environ['XAUTHORITY'] = env['XAUTHORITY']
        subprocess.run(['xauth', '-f', env['XAUTHORITY'], 'add', display, '.', secrets.token_hex(16)],
                       check=True, capture_output=True)
        xvfb = spawn(['Xvfb', display, '-screen', '0', '640x480x24', '-noreset', '-nolisten', 'tcp',
                      '-auth', env['XAUTHORITY']], folder / 'xvfb.log', env, (lease.fd,))
        wait_xserver(xvfb, lease.number)
        subprocess.run(['xmodmap', '-e', 'keycode 201 = F23'], env=env, check=True,
                       capture_output=True)
        observer = spawn([str(run / 'observe')], observer_log, env)
        ready = wait(lambda: next((r for r in rows(observer_log) if r.get('ready')), None), 'X observer')
        assert ready['f23_keycode'] == 201
        prototype = name != 'baseline'
        # Source-matched control uses the same build with the fence disabled.
        binary = build / manifest['binary']['path']
        if prototype:
            env['LUMA_FENCE_PROTO'] = '1'
        if name == 'lib-deferred':
            env['LUMA_FENCE_LIB_DEFER'] = '1'
        if name == 'x11-deferred':
            env['LUMA_FENCE_HOLD_POINTER'] = '1'
        argv = [str(binary), '-display', display, '-auth', env['XAUTHORITY'],
                '-unixsock', str(endpoint), '-id', str(ready['window']),
                '-rfbport', '0', '-rfbportv6', '0', '-forever', '-shared', '-nopw',
                '-speeds', '0,100000,1', '-nosel', '-noxrecord', '-nowireframe',
                '-noscrollcopyrect', '-noxdamage', '-clear_all', '-nomodtweak', '-noremote']
        exporter = spawn(argv, exporter_log, env)
        wait(lambda: endpoint.exists() or exporter.poll() is not None, 'exporter Unix socket')
        assert exporter.poll() is None, exporter_log.read_text()
        peer = handshake(endpoint)
        peers.append(peer)
        result.update(display=display, exporter_pid=exporter.pid, exporter_argv=argv,
                      binary_sha256=sha(f'/proc/{exporter.pid}/exe'), observer_pid=observer.pid,
                      fixture_env={k:v for k,v in env.items() if k.startswith('LUMA_FENCE_')})
        assert result['binary_sha256'] == manifest['binary']['sha256']
        maps = Path(f'/proc/{exporter.pid}/maps').read_text()
        (folder / 'exporter-maps.txt').write_text(maps)
        libraries = sorted({line.split()[-1] for line in maps.splitlines()
                            if '/' in line and ('libvnc' in line or 'libX11' in line or 'libXtst' in line)})
        result['loaded_libraries'] = {p:sha(p) for p in libraries}
        lock = json.loads((SOURCES / 'source.json').read_text())
        for row in lock['runtime_packages'][1:]:
            expected = (build / 'sysroot' / row['member'].removeprefix('./')).resolve()
            loaded = [p for p in libraries if Path(p).resolve() == expected]
            assert loaded and all(sha(p) == row['member_sha256'] for p in loaded), row['file']
        peer.sendall(pointer(0, 50, 50) + key(0xffeb, True) + key(0xff09, True))
        wait(lambda: {r.get('code') for r in events() if r.get('down')} >= {133, 23}, 'held keys')

        if name == 'forged-marker':
            peer.sendall(key(0xffd4, True) + key(0xffd4, False))
            wait(lambda: exporter_log.read_text().count('rejected reserved client key') >= 2,
                 'reserved injection rejected')
            assert not marks()
            result['checks'].append('client F23 cannot generate a terminal marker')
        if name == 'second-client':
            extra = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            peers.append(extra)
            extra.settimeout(2)
            extra.connect(str(endpoint))
            wait(lambda: 'refused: existing input owner' in exporter_log.read_text(), 'second owner rejected')
            rejection = bytearray()
            while True:
                chunk = extra.recv(32)
                if not chunk:
                    break
                rejection.extend(chunk)
                assert len(rejection) <= 12
            assert bytes(rejection) in (b'', b'RFB 003.008\n')
            result['refused_peer_bytes_hex'] = rejection.hex()
            assert not marks()
            result['checks'].append('second connection refused without terminal counter')

        if name == 'lib-deferred':
            peer.sendall(pointer(0, 311, 209))
        elif name == 'x11-deferred':
            peer.sendall(pointer(0, 91, 89) + pointer(1, 212, 117) + pointer(0, 311, 209))
            wait(lambda: 'queued_pointer count=' in exporter_log.read_text(), 'existing pointer queue held')
        else:
            peer.sendall(pointer(1, 50, 50))
            wait(lambda: any(r.get('kind') == 'button' and r.get('down') for r in events()), 'held button')

        result['before_close_keys'] = keymap(display)
        if name.startswith('truncated-'):
            count = int(name.partition('-')[2])
            fragment = key(ord('z'), True)[:count]
            peer.sendall(fragment)
            result['fragment_hex'] = fragment.hex()
        result['socket_close_monotonic'] = time.monotonic()
        peer.close()
        peers.remove(peer)
        if not prototype:
            time.sleep(.35)
            result['keys_after_close'] = keymap(display)
            assert not marks() and 133 in result['keys_after_close']
            result['checks'].append('baseline client close leaves held keys and has no terminal marker')
        else:
            wait(lambda: len(marks()) >= 2, 'observer consumes terminal down/up')
            result['terminal_observed_monotonic'] = time.monotonic()
            time.sleep(.35)
            observed = events()
            marker = marks()
            assert len(marker) == 2 and marker[0]['down'] and not marker[1]['down'], marker
            assert all(r['seq'] <= marker[1]['seq'] for r in observed), observed
            for code in (133, 23):
                released = next(r for r in observed if r.get('kind') == 'key' and r.get('code') == code and not r['down'])
                assert released['seq'] < marker[0]['seq']
            if name not in ('lib-deferred', 'x11-deferred'):
                released_button = next(r for r in observed if r.get('kind') == 'button'
                                       and r.get('code') == 1 and not r['down'])
                assert released_button['seq'] < marker[0]['seq']
                result['checks'].append('held button released before terminal marker')
            result['keys_after_close'] = keymap(display)
            assert result['keys_after_close'] == []
            assert 'terminal serial=1' in exporter_log.read_text()
            closed = re.search(r'closing lib_pointer=(\d+) x11_pointer=(\d+)', exporter_log.read_text())
            assert closed
            result['discarded_queues'] = dict(libvncserver=int(closed[1]), x11vnc=int(closed[2]))
            if name == 'lib-deferred':
                assert result['discarded_queues']['libvncserver'] > 0
            if name == 'x11-deferred':
                assert result['discarded_queues']['x11vnc'] > 0
            result['checks'].append('held keys released before exactly one terminal down/up; no later input observed for 350 ms')
            if name.startswith('truncated-'):
                assert not any(r.get('kind') == 'key' and r.get('code') == 52 for r in observed)
                result['checks'].append('incomplete z KeyEvent discarded without appending bytes')
            if name == 'normal':
                again = handshake(endpoint)
                peers.append(again)
                again.sendall(key(ord('a'), True) + key(ord('a'), False))
                wait(lambda: any(r.get('code') == 38 and r.get('down') for r in events()), 'next raw connection input')
                again.close()
                peers.remove(again)
                wait(lambda: len(marks()) == 4, 'second terminal marker')
                assert 'terminal serial=2' in exporter_log.read_text()
                result['checks'].append('second sequential raw client yields exactly the next terminal serial')
        result['events'] = events()
        result['passed'] = True
    except BaseException:
        result['traceback'] = traceback.format_exc()
        result['events'] = events()
        print(result['traceback'], flush=True)
    finally:
        for peer in peers:
            peer.close()
        for process in reversed(processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        endpoint.unlink(missing_ok=True)
        result['cleanup_detail'] = dict(
            processes=[dict(pid=p.pid, returncode=p.returncode, absent=not Path(f'/proc/{p.pid}').exists()) for p in processes],
            rfb_socket_absent=not endpoint.exists(),
            display_socket_absent=not lease or not os.path.lexists(f'/tmp/.X11-unix/X{lease.number}'),
            display_lock_absent=not lease or not os.path.lexists(f'/tmp/.X{lease.number}-lock'))
        result['cleanup'] = (all(row['absent'] for row in result['cleanup_detail']['processes'])
            and all(result['cleanup_detail'][name] for name in ('rfb_socket_absent', 'display_socket_absent', 'display_lock_absent')))
        if lease:
            lease.close()
        (folder / 'Xauthority').unlink(missing_ok=True)
        result['owned_pids'] = [p.pid for p in processes]
        result['passed'] = result['passed'] and result['cleanup']
        result['ended_monotonic'] = time.monotonic()
        (folder / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(name, result['passed'], folder, flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, default=ROOT / '.local/remote-exporter')
    parser.add_argument('--cases', default='normal,lib-deferred,x11-deferred,forged-marker,second-client')
    args = parser.parse_args()
    names = args.cases.split(',')
    allowed = {'baseline', 'normal', *[f'truncated-{n}' for n in range(1, 8)],
               'lib-deferred', 'x11-deferred', 'forged-marker', 'second-client'}
    if not names or any(name not in allowed for name in names) or len(names) != len(set(names)):
        parser.error('Choose distinct supported cases: ' + ','.join(sorted(allowed)))
    build = args.build_dir.resolve()
    if not build.is_relative_to((ROOT / '.local').resolve()):
        parser.error('--build-dir must be under this repository .local')
    run = ROOT / '.local/verification' / f'remote-exporter-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True)
    summary = dict(scope='exporter-to-raw-X11 observer ordering only; no compositor, gateway, lease or IME guarantee',
                   command=[sys.executable, *sys.argv], build=str(build), cases=[], passed=False,
                   started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    before = {}
    try:
        manifest = json.loads((build / 'build.json').read_text())
        assert manifest['passed'] and manifest['inputs_unchanged']
        for name, expected in manifest['inputs'].items():
            assert sha(ROOT / name) == expected, f'Build input changed: {name}'
        for name, expected in manifest['built_sources'].items():
            assert sha(build / name) == expected, f'Built source changed: {name}'
        assert sha(build / manifest['binary']['path']) == manifest['binary']['sha256']
        sources = [Path(__file__), ROOT / 'scripts/display_lease.py', SOURCES / 'observer.c',
                   build / 'build.json', build / manifest['binary']['path'],
                   *[ROOT / name for name in manifest['inputs']],
                   *[build / name for name in manifest['built_sources']]]
        before = {str(path.relative_to(ROOT)):sha(path) for path in sources}
        summary['sources'] = before
        compile_command = ['gcc', '-O0', '-g', '-I' + str(build / 'sysroot/usr/include'),
                           str(SOURCES / 'observer.c'), '-o', str(run / 'observe'),
                           '-L' + str(build / 'sysroot/usr/lib/x86_64-linux-gnu'), '-lX11']
        summary['observer_compile_command'] = compile_command
        with (run / 'observer-build.log').open('wb') as stream:
            subprocess.run(compile_command, check=True, stdout=stream, stderr=subprocess.STDOUT)
        summary['observer_binary_sha256'] = sha(run / 'observe')
        summary['build_binary_sha256'] = manifest['binary']['sha256']
        for name in names:
            result = scenario(name, run, build, manifest)
            summary['cases'].append(dict(name=name, passed=result['passed'], result=f'{name}/result.json'))
            if not result['passed']:
                break
        summary['passed'] = len(summary['cases']) == len(names) and all(row['passed'] for row in summary['cases'])
    except BaseException:
        summary['traceback'] = traceback.format_exc()
        print(summary['traceback'], flush=True)
    finally:
        summary['source_changes'] = [name for name,value in before.items() if sha(ROOT / name) != value]
        summary['sources_unchanged'] = not summary['source_changes']
        summary['passed'] = summary['passed'] and summary['sources_unchanged']
        summary['ended_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        (run / 'result.json').write_text(json.dumps(summary, indent=2) + '\n')
        print(run, flush=True)
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
