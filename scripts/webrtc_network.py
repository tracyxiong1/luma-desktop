"""Run the browser on a separate private link with a loopback HTTP forward."""

import asyncio
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


ADDRESS = '198.18.0.1'
BROWSER_ADDRESS = '198.18.0.2'
DESKTOP_INTERFACE = 'luma-media'
BROWSER_INTERFACE = 'luma-peer'


def shape_link(interface, rate, prefix=()):
    subprocess.run([*prefix, 'tc', 'qdisc', 'add', 'dev', interface, 'root', 'netem',
                    'delay', '20ms', 'loss', '1%', 'rate', f'{rate}kbit'], check=True)


def queue_stats(interface, prefix=()):
    result = subprocess.run([*prefix, 'tc', '-s', '-j', 'qdisc', 'show', 'dev', interface],
                            capture_output=True, text=True, check=False)
    return json.loads(result.stdout) if result.returncode == 0 else None


@contextmanager
def interrupted_media_link():
    subprocess.run(['ip', 'link', 'set', DESKTOP_INTERFACE, 'down'], check=True)
    try:
        yield
    finally:
        subprocess.run(['ip', 'link', 'set', DESKTOP_INTERFACE, 'up'], check=True)


@contextmanager
def relay_process(command, log):
    with log.open('wb') as diagnostics:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=diagnostics, text=True)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdin.close()
            process.stdout.close()


def relay_ready(process, expected):
    if (not select.select([process.stdout], [], [], 5)[0]
            or process.stdout.readline().strip() != expected):
        raise RuntimeError(f'HTTP forwarding process did not signal {expected}')


@contextmanager
def browser_network(run, output):
    link = (run / 'remote-url').read_text().strip()
    port = str(urlsplit(link).port)
    rate = os.environ.get('LUMA_WEBRTC_TEST_RATE_KBIT')
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='luma-webrtc-')))
        tunnel = str(directory / 'http.sock')
        command = [sys.executable, str(Path(__file__).resolve())]
        desktop = stack.enter_context(relay_process([*command, 'desktop', tunnel, port],
                                                    output / 'desktop-forward.log'))
        relay_ready(desktop, 'listening')
        peer = stack.enter_context(relay_process(['unshare', '--net', *command, 'browser', tunnel, port],
                                                 output / 'browser-forward.log'))
        relay_ready(peer, 'namespace')
        desktop_ns = os.readlink('/proc/self/ns/net')
        peer_ns = os.readlink(f'/proc/{peer.pid}/ns/net')
        assert peer_ns != desktop_ns
        prefix = ['nsenter', '-t', str(peer.pid), '-n']
        subprocess.run(['ip', 'link', 'set', BROWSER_INTERFACE, 'netns', str(peer.pid)], check=True)
        for args in (('link', 'set', 'lo', 'up'),
                     ('addr', 'add', f'{BROWSER_ADDRESS}/30', 'dev', BROWSER_INTERFACE),
                     ('link', 'set', BROWSER_INTERFACE, 'up'),
                     ('route', 'add', 'default', 'dev', BROWSER_INTERFACE)):
            subprocess.run([*prefix, 'ip', *args], check=True)
        if rate:
            shape_link(BROWSER_INTERFACE, rate, prefix)
        peer.stdin.write('listen\n')
        peer.stdin.flush()
        relay_ready(peer, 'listening')
        chromium = output / 'chromium-peer'
        chromium.write_text('#!/bin/sh\nexec ' + shlex.join([*prefix, '/usr/bin/chromium']) + ' "$@"\n')
        chromium.chmod(0o700)
        report = {'desktop': ADDRESS, 'browser': BROWSER_ADDRESS, 'separate_namespaces': True,
                  'http_forwarded_between_loopbacks': True}
        try:
            yield chromium, peer_ns, report
        finally:
            if rate:
                report['desktop_qdisc'] = queue_stats(DESKTOP_INTERFACE)
                report['browser_qdisc'] = queue_stats(BROWSER_INTERFACE, prefix)


async def forward(reader, writer, connect):
    async def pipe(source, destination):
        while chunk := await source.read(65536):
            destination.write(chunk)
            await destination.drain()
        destination.write_eof()

    other = None
    tasks = []
    try:
        incoming, other = await connect()
        tasks = [asyncio.create_task(pipe(reader, other)), asyncio.create_task(pipe(incoming, writer))]
        await asyncio.gather(*tasks)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        writer.close()
        if other is not None:
            other.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(side, tunnel, port):
    if side == 'desktop':
        server = await asyncio.start_unix_server(
            lambda reader, writer: forward(reader, writer, lambda: asyncio.open_connection('127.0.0.1', port)),
            path=tunnel)
    else:
        server = await asyncio.start_server(
            lambda reader, writer: forward(reader, writer, lambda: asyncio.open_unix_connection(tunnel)),
            host='127.0.0.1', port=port)
    async with server:
        print('listening', flush=True)
        await server.serve_forever()


if __name__ == '__main__':
    name, path, local_port = sys.argv[1:]
    if name == 'browser':
        print('namespace', flush=True)
        if sys.stdin.readline() != 'listen\n':
            raise SystemExit(1)
    asyncio.run(serve(name, path, int(local_port)))
