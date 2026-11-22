"""Authenticate TLS to the TURN server for the pinned libnice runtime."""

import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
import ssl
import threading
from urllib.parse import urlsplit


async def copy_stream(source, destination):
    while data := await source.read(65536):
        destination.write(data)
        await destination.drain()


@contextmanager
def tls_turn_url(url, address, ca):
    target = urlsplit(url)
    context = ssl.create_default_context(cafile=ca)
    ready = Future()

    async def forward(reader, writer):
        remote = None
        tasks = []
        try:
            if writer.get_extra_info('peername')[0] not in ('127.0.0.1', address):
                return
            incoming, remote = await asyncio.open_connection(
                target.hostname, target.port, ssl=context, server_hostname=target.hostname,
                local_addr=(address, 0), ssl_handshake_timeout=3)
            tasks = [asyncio.create_task(copy_stream(reader, remote)),
                     asyncio.create_task(copy_stream(incoming, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            pass
        finally:
            for task in tasks:
                task.cancel()
            writer.close()
            if remote is not None:
                remote.close()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def serve():
        stop = asyncio.Event()
        async with await asyncio.start_server(forward, '127.0.0.1', 0) as server:
            ready.set_result((asyncio.get_running_loop(), stop, server.sockets[0].getsockname()[1]))
            await stop.wait()

    def worker():
        try:
            asyncio.run(serve())
        except Exception as error:
            if not ready.done():
                ready.set_exception(error)

    thread = threading.Thread(target=worker, name='turn-tls', daemon=True)
    thread.start()
    loop, stop, port = ready.result(timeout=5)
    try:
        userinfo = target.netloc.rsplit('@', 1)[0]
        yield target._replace(netloc=f'{userinfo}@127.0.0.1:{port}').geturl()
    finally:
        loop.call_soon_threadsafe(stop.set)
        thread.join(timeout=3)
