#!/usr/bin/env python3
"""Verify real Luma screen sharing with a nested display and a private PipeWire graph."""
from array import array
import asyncio
from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture as capture_x11
from control_client import ControlClient
from display_lease import DisplayLease, cleanup_xserver_paths, snapshot_xserver_paths, wait_xserver
from qt_runtime import prepare
from screencast_capture import ScreencastCapture
from screencast_runtime import ROOT, compile_client, digest, environment, extract_packages, verify
from validation import wait

TRANSPORT = runpy.run_path(str(ROOT/'scripts/verify-screencast-transport.py'))
WindowAdmission = runpy.run_path(str(ROOT/'scripts/verify-pointer-gestures.py'))['WindowAdmission']
build_locker = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))['build_fixture']
PYTHON = ROOT/'.local/venv/bin/python'
COMPOSITOR = ROOT/'target/release/luma-compositor'
SCENE = """
import sys
from pathlib import Path
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPixmap, QRasterWindow

class Scene(QRasterWindow):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(0, 0, self.width(), self.height(), QColor(color.read_text()))

color = Path(sys.argv[1])
app = QGuiApplication([])
app.setDesktopFileName('org.luma.ScreencastFixture')
scene = Scene()
scene.setTitle('Live Cast Fixture')
scene.resize(460, 240)
cursor = QPixmap(23, 17)
cursor.fill(QColor('#db239d'))
scene.setCursor(QCursor(cursor, 7, 9))
scene.show()
timer = QTimer()
timer.timeout.connect(scene.update)
timer.start(30)
sys.exit(app.exec())
"""


def slot(stack, kind=socket.SOCK_SEQPACKET):
    first, second = socket.socketpair(socket.AF_UNIX, kind)
    return stack.enter_context(first), stack.enter_context(second)


def send_descriptor(channel, command, descriptor):
    channel.sendmsg([command], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array('i', [descriptor]))])


async def rejects_frame(capture, generation):
    descriptor = os.memfd_create('luma-cast-negative', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    with os.fdopen(descriptor, 'rb') as frame:
        try:
            await capture.exchange(b'S'+generation, descriptor, reply_sizes=(1, 8))
        except TimeoutError:
            raise AssertionError('A revoked or unapproved request stayed pending') from None
        except OSError:
            assert os.fstat(frame.fileno()).st_size == 0
        else:
            raise AssertionError('A revoked or unapproved request returned a frame')


async def verify_desktop(run, work, runtime, report):
    socket_dir, media_dir = work/'display', work/'media'
    lock_state = work/'lock-state'
    for path in (socket_dir, media_dir, work/'home', work/'cache', lock_state):
        path.mkdir(mode=0o700)
    extract_packages(work/'sdk', work/'cache', sdk_only=True)
    compile_client(ROOT/'tests/clients/screencast_frames.c', work/'probe', work/'sdk')
    locker, protocol = build_locker(work)
    report.update(locker_sha256=digest(locker), lock_protocol_sha256=digest(protocol))
    lock_command = work/'lock-command'
    lock_command.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(lock_state)])+'\n')
    lock_command.chmod(0o700)
    color = work/'color'
    color.write_text('#bd314a')

    def record(name):
        report['checks'].append(name)
        print(name, flush=True)

    with ExitStack() as stack:
        processes = []
        xserver = paths = None

        def cleanup():
            for process in reversed(processes):
                TRANSPORT['retire'](process)
            if paths is not None:
                report['display_cleanup'] = cleanup_xserver_paths(xserver, paths)
            report['processes_reaped'] = all(process.poll() is not None for process in processes)

        lease = stack.enter_context(DisplayLease(100, 200))
        stack.callback(cleanup)
        launch_logs = {}

        def launch(name, arguments, env, *, pipe=False, pass_fds=()):
            log = (run/f'{name}.log').open('wb')
            try:
                process = subprocess.Popen(arguments, env=env, stdout=subprocess.PIPE if pipe else log,
                                           stderr=log, bufsize=0, pass_fds=pass_fds)
            finally:
                log.close()
            processes.append(process)
            launch_logs[name] = run/f'{name}.log'
            return process

        display = f':{lease.number}'
        auth = work/'xauth'
        auth.touch(mode=0o600)
        subprocess.run(['xauth', '-f', auth, 'add', display, '.', secrets.token_hex(16)], check=True)
        env = {key: os.environ[key] for key in ('PATH', 'LANG') if key in os.environ}
        env.update(HOME=str(work/'home'), PATH=env.get('PATH', os.defpath), DISPLAY=display,
                   XAUTHORITY=str(auth), XDG_RUNTIME_DIR=str(socket_dir),
                   XDG_CONFIG_HOME=str(work/'config'), XDG_CACHE_HOME=str(work/'xdg-cache'),
                   XDG_DATA_HOME=str(work/'data'), XDG_STATE_HOME=str(work/'state'),
                   LUMA_THEME_STATE_DIR=str(work/'appearance'), LIBGL_ALWAYS_SOFTWARE='1',
                   WINIT_UNIX_BACKEND='x11', RUST_LOG='info', QT_QPA_PLATFORM='wayland',
                   QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
                   LUMA_FONT_PROFILE=str((ROOT/'.local/fonts-current').resolve()),
                   LD_LIBRARY_PATH=str(ROOT/'.local/sysroot/usr/lib/x86_64-linux-gnu'))
        xserver = launch('xvfb', ['Xvfb', display, '-screen', '0', '1600x900x24',
                                 '-nolisten', 'tcp', '-auth', auth], env, pass_fds=(lease.fd,))
        wait_xserver(xserver, lease.number)
        paths = snapshot_xserver_paths(xserver, lease.number)

        private, inherited = slot(stack)
        lock, inherited_lock = slot(stack)
        monitor, monitor_peer = slot(stack)
        token = socket_dir/'control.token'
        token.touch(mode=0o600)
        token.write_text(secrets.token_hex(32))
        core_env = dict(env, LUMA_SCREENCAST_FD=str(inherited.fileno()),
                        LUMA_LOGIND_LOCK_FD=str(inherited_lock.fileno()), LUMA_SESSION_LOCKER=str(lock_command),
                        LUMA_PRIVATE_SHM_PRESENT='1',
                        LUMA_CONTROL_TOKEN=token.read_text(), LUMA_APPLICATION_WORKER_PID=str(os.getpid()),
                        LUMA_APPLICATION_WORKER_CAPABILITY=secrets.token_hex(32))
        core = launch('compositor', [COMPOSITOR], core_env,
                      pass_fds=(inherited.fileno(), inherited_lock.fileno()))
        inherited.close()
        inherited_lock.close()
        send_descriptor(lock, b'M', monitor_peer.fileno())
        monitor_peer.close()

        def ready():
            if core.poll() is not None:
                raise RuntimeError('The compositor exited, see compositor.log')
            return next((line.split()[1] for line in launch_logs['compositor'].read_text().splitlines()
                         if line.startswith('LUMA_READY ')), None)

        env['WAYLAND_DISPLAY'] = wait(ready, 'compositor ready')
        qt_env, report['qt'] = prepare(env, 'luma')
        scene = launch('scene', [PYTHON, '-c', SCENE, str(color)], dict(qt_env, PYTHONPATH=str(ROOT/'scripts')))
        control = stack.enter_context(ControlClient(socket_dir))
        worker = stack.enter_context(ControlClient(socket_dir))
        scene_window = WindowAdmission(worker, core_env).window(scene.pid, 'Live Cast Fixture')

        def state():
            return control.state()['state']

        def window(app_id, active=False):
            return any(item.get('app_id') == app_id and item['mapped'] and item['visible']
                       and (not active or item['active'])
                       for item in state()['windows'])

        wait(lambda: window('org.luma.ScreencastFixture'), 'fixture mapped')
        host = subprocess.check_output(['xdotool', 'search', '--name', '^Luma Desktop$'],
                                       env=env, text=True, timeout=5).strip()

        def input_event(*arguments):
            subprocess.run(['xdotool', *arguments], env=env, check=True, timeout=5)

        input_event('windowfocus', '--sync', host)
        capture = ScreencastCapture(private)
        await rejects_frame(capture, b'\0'*8)
        record('an unapproved request cannot fill a frame')

        async def review(allow):
            prompt = asyncio.create_task(capture.review(qt_env, 'org.luma.ScreencastFixture'))
            try:
                await asyncio.to_thread(wait, lambda: window('org.luma.ScreencastConsent', active=True),
                                        'screen sharing dialog presented and focused')
                input_event('key', *(['Tab', 'space'] if allow else ['Escape']))
                return await asyncio.wait_for(prompt, 10)
            finally:
                if not prompt.done():
                    prompt.cancel()
                    await asyncio.gather(prompt, return_exceptions=True)

        assert await review(False) is None
        await rejects_frame(capture, (1).to_bytes(8, 'little'))
        record('canceling the real consent dialog produces no frame')

        grant = await review(True)
        assert grant is not None
        stack.callback(grant.close)
        width, height = grant.size
        report['initial_size'] = grant.size
        frame_size = width * height * 4

        async def scene_hash(grant, pixel):
            for _ in range(48):
                with os.fdopen(await grant.frame(), 'rb') as image:
                    rgba = image.read()
                assert len(rgba) == frame_size
                if pixel*32 in rgba:
                    return await asyncio.to_thread(TRANSPORT['checksum'], rgba)
            colors = Counter(rgba[offset:offset+4].hex() for offset in range(0, len(rgba), 4))
            report['frame_most_common_pixels'] = colors.most_common(8)
            report['presented_windows'] = control.request('metrics')['presented_windows']
            raise AssertionError(f'Application color {pixel.hex()} did not reach the compositor frame')

        red_hash = await scene_hash(grant, bytes.fromhex('bd314aff'))
        record('the approved grant captures real rendered application pixels')

        point = (scene_window['x']+100, scene_window['y']+100)
        input_event('mousemove', '--window', host, *map(str, (1, 1)))
        input_event('mousemove', '--window', host, *map(str, point))

        def host_cursor_visible():
            frame = capture_x11(display, auth, None, host)
            return frame.getpixel(point) == (219, 35, 157)

        wait(host_cursor_visible, 'custom Wayland cursor rendered on the owned host window')
        with os.fdopen(await grant.frame(), 'rb') as image:
            rgba = image.read()
        offset = (point[1]*width+point[0])*4
        assert rgba[offset:offset+4] == bytes.fromhex('bd314aff')
        assert bytes.fromhex('db239dff')*8 not in rgba
        assert host_cursor_visible()
        assert await asyncio.to_thread(TRANSPORT['checksum'], rgba) == red_hash
        record('the local custom cursor stays visible and never appears in the shared pixels')

        media = environment(env, runtime, media_dir)
        launch('pipewire', [runtime/'usr/bin/pipewire', '-c', 'pipewire.conf'], media)
        wait(lambda: (media_dir/'luma-screencast').is_socket(), 'private PipeWire socket', 5)

        def graph():
            return json.loads(subprocess.check_output([runtime/'usr/bin/pw-dump'], env=media, timeout=5))

        async def start_stream(grant, name):
            channel, peer = slot(stack)
            dimensions = list(map(str, grant.size))
            publisher = launch(f'publisher-{name}', [runtime/'bin/publish', str(peer.fileno()), *dimensions],
                               media, pipe=True, pass_fds=(peer.fileno(),))
            peer.close()
            node = int(TRANSPORT['line'](publisher))
            subscriber = launch(f'subscriber-{name}', [work/'probe', *dimensions], media, pipe=True)
            sink = int(TRANSPORT['line'](subscriber).removeprefix('node '))
            ports = graph()

            def port(owner, direction):
                return str(next(row['id'] for row in ports if row['type'] == 'PipeWire:Interface:Port'
                                and row['info']['props'].get('node.id') == owner
                                and row['info']['direction'] == direction))

            subprocess.run([runtime/'usr/bin/pw-link', port(node, 'output'), port(sink, 'input')],
                           env=media, check=True, timeout=5)
            return asyncio.create_task(grant.publish(channel)), publisher, subscriber, node

        async def received(stream, expected):
            async with asyncio.timeout(8):
                while True:
                    result = await asyncio.to_thread(TRANSPORT['line'], stream[2])
                    length, stride, checksum = result.split()[1:]
                    assert (int(length), int(stride)) == (frame_size, width*4)
                    if checksum == expected:
                        return result

        async def retired(stream, grant, *, owner_closed=False):
            if not owner_closed:
                grant.lifetime.setblocking(False)
                assert await asyncio.wait_for(asyncio.get_running_loop().sock_recv(grant.lifetime, 1), 5) == b''
            task = stream[0]
            done, _ = await asyncio.wait({task}, timeout=5)
            assert task in done, 'Capture did not stop after revocation'
            try:
                task.result()
            except OSError:
                pass
            else:
                raise AssertionError('Revoked stream kept accepting capture requests')
            assert stream[1].wait(timeout=5) == 0
            assert not any(row['id'] == stream[3] and row['type'] == 'PipeWire:Interface:Node' for row in graph())
            await rejects_frame(capture, grant.generation)

        stream = await start_stream(grant, 'owner')
        report['received'] = [await received(stream, red_hash)]
        color.write_text('#2e9a81')
        green_hash = await scene_hash(grant, bytes.fromhex('2e9a81ff'))
        assert green_hash != red_hash
        report['received'].append(await received(stream, green_hash))
        record('the PipeWire consumer receives both real color states byte for byte')
        wait(lambda: capture_x11(display, auth, None, host).getpixel((point[0]+35, point[1])) == (46, 154, 129),
             'the retained host publishes the new application pixels during cursor-free capture')
        assert host_cursor_visible()
        record('the host displays the new application pixels alongside its local cursor during capture')
        grant.close()
        await retired(stream, grant, owner_closed=True)
        record('closing the grant removes the node and rejects further capture')

        grant = await review(True)
        assert grant is not None and grant.size == (width, height)
        stack.callback(grant.close)
        stream = await start_stream(grant, 'resize')
        await received(stream, green_hash)
        input_event('windowsize', '--sync', host, str(width-128), str(height-96))
        await retired(stream, grant)
        record('resizing the output removes the old node and rejects further capture')

        grant = await review(True)
        assert grant is not None and grant.size != (width, height)
        stack.callback(grant.close)
        width, height = grant.size
        report['resized_size'] = grant.size
        frame_size = width*height*4
        fresh_hash = await scene_hash(grant, bytes.fromhex('2e9a81ff'))
        stream = await start_stream(grant, 'lock')
        await received(stream, fresh_hash)
        monitor.send(b'L')
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'protected desktop locked', 10)
        report['lock_status'] = 'locked'
        await retired(stream, grant)
        record('session lock removes the approved node and rejects further capture')


def main():
    run = ROOT/'.local/verification'/f'screencast-capture-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, mode=0o700)
    runtime = verify()
    report = dict(checks=[], passed=False, runtime=runtime.name, binary_sha256=digest(COMPOSITOR),
                  publisher_sha256=digest(runtime/'bin/publish'))
    try:
        with tempfile.TemporaryDirectory(prefix='luma-live-cast-', dir='/tmp') as temporary:
            work = Path(temporary)
            asyncio.run(verify_desktop(run, work, runtime, report))
        report['passed'] = report['processes_reaped'] and not report['display_cleanup']['preserved'] and not work.exists()
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], file=sys.stderr)
    finally:
        (run/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        print(run, flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
