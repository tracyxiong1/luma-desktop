"""Test-only loopback TCP relay; never changes host routes or firewall rules."""
from collections import deque
from contextlib import nullcontext
import select
import socket
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit


def viewer_url(link, mode):
    """Override only the viewer mode when the test explicitly asks for one."""
    url = urlsplit(link)
    other = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True)
             if key not in ('lite', 'hd')]
    if mode in ('hd', 'low-bandwidth'):
        other.extend([('lite', '1'), ('hd', '1' if mode == 'hd' else '0')])
    elif mode != 'rfb':
        raise ValueError('Unknown viewer mode')
    return url._replace(query=urlencode(other)).geturl()


class _StreamingRequest:
    """Find a watched HTTP request even when the browser reuses a connection."""

    def __init__(self, path):
        self.path = path
        self.headers = bytearray()
        self.remaining = 0

    def feed(self, data):
        self.headers.extend(data)
        while self.path and self.headers:
            if self.remaining:
                consumed = min(len(self.headers), self.remaining)
                del self.headers[:consumed]
                self.remaining -= consumed
                continue
            header, separator, rest = self.headers.partition(b'\r\n\r\n')
            if not separator:
                if len(header) > 65536:
                    self.path = None
                    self.headers.clear()
                return None
            self.headers = rest
            request, *fields = bytes(header).split(b'\r\n')
            parts = request.split()
            if len(parts) != 3 or not parts[2].startswith(b'HTTP/1.'):
                self.path = None
                break
            values = dict(line.lower().split(b':', 1) for line in fields if b':' in line)
            length = values.get(b'content-length', b'0').strip()
            if (b'transfer-encoding' in values or not length.isdigit() or len(length) > 16):
                self.path = None
                break
            self.remaining = int(length)
            if parts[1].split(b'?', 1)[0] == self.path:
                path, self.path = self.path, None
                self.headers.clear()
                return path.decode('ascii')
        if not self.path:
            self.headers.clear()
        return None


class _SharedQueueTrace:
    """Bounded metadata only. FIFO reservations and actual TCP writes use one clock."""

    LIMIT = 4096

    def __init__(self):
        self.reservations = []
        self.writes = []
        self.marks = {}
        self.truncated = False

    def mark(self, name):
        self.marks[name] = time.monotonic_ns() // 1000

    def reserve(self, index, direction, arrival, previous, end, delay, size):
        # Called with the shared clock lock held, once per recv, even before the microphone opens.
        if len(self.reservations) >= self.LIMIT:
            self.truncated = True
            return
        self.reservations.append([index, direction, round(arrival * 1e6), round(previous * 1e6),
                                  round(end * 1e6), round(delay * 1e6), size, time.monotonic_ns() // 1000])

    def sent(self, index, direction, due, sent_at, size):
        if len(self.writes) >= self.LIMIT:
            self.truncated = True
            return
        self.writes.append([index, direction, round(due * 1e6), sent_at, size])

    def snapshot(self, connections):
        channels = []
        for state in connections:
            name = state['channel']
            channels.append(name if state['websocket'] and name in ('/microphone', '/websocket') else 'other')
        return dict(clock='monotonic_us', marks=self.marks.copy(), channels=channels,
                    reservation_fields=['connection', 'direction', 'arrival', 'prior_end', 'end', 'delay', 'bytes', 'reserved'],
                    reservations=self.reservations.copy(),
                    write_fields=['connection', 'direction', 'due', 'sent', 'bytes'],
                    writes=self.writes.copy(), truncated=self.truncated)


class FaultProxy:
    def __init__(self, target_port, *, delay=0, bits_per_second=None, path=None, shared_rate=False,
                 watch_stream=None, observe_viewer=False, observe_stream=None, trace_shared=False,
                 backpressure=False):
        if shared_rate and not (bits_per_second and bits_per_second > 0):
            raise ValueError('a shared relay requires a positive bit rate')
        self.target_port = target_port
        self.backpressure = backpressure
        self.observe_viewer = observe_viewer
        self.observe_stream = observe_stream
        self.delay = delay
        self.bits_per_second = bits_per_second
        self.path = path.encode('ascii') if path else None
        self.watch_stream = watch_stream.encode('ascii') if watch_stream else None
        self.shared_clock = {'up': 0, 'down': 0} if shared_rate else None
        if trace_shared and not shared_rate:
            raise ValueError('queue timing requires a shared relay')
        self.shared_trace = _SharedQueueTrace() if trace_shared else None
        self.block_http = False
        self.reject_websocket = False
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(16)
        self.listener.settimeout(.1)
        self.port = self.listener.getsockname()[1]
        self.connections = []
        self.threads = []
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.acceptor = threading.Thread(target=self.accept, daemon=True)
        self.acceptor.start()

    def queue_snapshot(self):
        with self.lock:
            return self.shared_trace.snapshot(self.connections) if self.shared_trace else None

    def url(self, link):
        url = urlsplit(link)
        return url._replace(scheme='http', netloc=f'127.0.0.1:{self.port}', path=url.path or '/').geturl()

    def accept(self):
        while not self.stopped.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self.relay, args=(client,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def latest(self):
        with self.lock:
            return next(item for item in reversed(self.connections) if item['websocket'] and not item['closed'])

    def set_shared_rate(self, bits_per_second, *, delay=None):
        if self.shared_clock is None or bits_per_second <= 0:
            raise ValueError('a positive bit rate is required on a shared relay')
        if delay is not None and delay < 0:
            raise ValueError('link delay must be nonnegative')
        with self.lock:
            # Do not reset the FIFO or change due dates of already queued data.
            self.bits_per_second = bits_per_second
            if delay is not None:
                self.delay = delay
                for state in self.connections:
                    if state['bits_per_second']:
                        state['delay'] = delay
            return time.monotonic_ns() // 1000

    def relay(self, client):
        server = None
        state = {'websocket': False, 'closed': False, 'blocked': set(), 'delay': self.delay,
                 'bits_per_second': self.bits_per_second,
                 'downstream_limit': None,
                 'queued_up': 0, 'queued_down': 0, 'sent_up': 0, 'sent_down': 0,
                 'peak_queued_up': 0, 'peak_queued_down': 0,
                 'late_write_attempted': 0, 'server_eof': False}
        try:
            client.settimeout(3)
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            request = bytearray()
            while b'\r\n\r\n' not in request:
                chunk = client.recv(4096)
                if not chunk or len(request) > 65536:
                    return
                request.extend(chunk)
            state['websocket'] = b'upgrade: websocket' in request.lower()
            request_line = request.split(b'\r\n', 1)[0].split()
            path = request_line[1].split(b'?', 1)[0] if len(request_line) == 3 else b''
            state['channel'] = path.decode('ascii', errors='replace')
            if self.observe_viewer and state['websocket'] and path == b'/websocket':
                from remote_measurement import negotiation
                # Keep only the same non-sensitive flags as the headed viewer measurements.
                state['viewer'] = negotiation(request_line[1].decode('ascii'))
            if self.path and path != self.path:
                state['delay'], state['bits_per_second'] = 0, None
            # Tests can also blackhole new HTTP control requests while the
            # existing WebSocket is stalled. Keep bytes on the client side;
            # forwarding the request header first could already revoke a lease.
            with self.lock:
                if self.shared_clock is not None and state['bits_per_second']:
                    state['delay'] = self.delay
                index = len(self.connections)
                self.connections.append(state)
            shared_trace = self.shared_trace if state['bits_per_second'] else None
            if state['websocket'] and self.reject_websocket:
                state['rejected'] = True
                client.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            while not state['websocket'] and self.block_http and not self.stopped.is_set():
                state['http_blocked'] = True
                readable, _, _ = select.select([client], [], [], .05)
                if readable:
                    data = client.recv(4096)
                    if not data or len(request) + len(data) > 65536:
                        return
                    request.extend(data)
            if self.stopped.is_set():
                return
            watcher = _StreamingRequest(self.watch_stream) if self.watch_stream and not state['websocket'] else None
            stream_offset = observer = None

            def watch(data):
                nonlocal stream_offset, observer
                if watcher and watcher.path and (path := watcher.feed(data)):
                    # The streaming response closes the HTTP connection. Account
                    # for any earlier response bytes already delivered or queued.
                    stream_offset = state['sent_down'] + state['queued_down']
                    state.update(stream_path=path, stream_sent_down=0)
                    if self.observe_stream:
                        observer = self.observe_stream()

            watch(request)
            server = socket.create_connection(('127.0.0.1', self.target_port), timeout=3)
            server.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            queues = {'up': deque(), 'down': deque()}
            available_at = self.shared_clock if self.shared_clock is not None else {'up': 0, 'down': 0}
            clock_lock = self.lock if self.shared_clock is not None else nullcontext()

            def enqueue(direction, data):
                queued = 'queued_' + direction
                peak = 'peak_' + queued
                state[queued] += len(data)
                state[peak] = max(state[peak], state[queued])
                if state[queued] > 4 * 1024 * 1024:
                    raise RuntimeError('test relay buffer limit')
                trace = state.get('downlink_trace' if direction == 'down' else 'uplink_queue_trace')
                if trace is not None or shared_trace is not None:
                    arrival = time.monotonic()
                if not state['bits_per_second']:
                    if trace is not None:
                        trace.append((arrival, len(data), 0, 0))
                    queues[direction].append((data, time.monotonic() + state['delay']))
                    return
                # Reserve serialization before propagation. In a shared
                # relay, simultaneous TCP connections use the same timeline.
                with clock_lock:
                    rate = self.bits_per_second if self.shared_clock is not None else state['bits_per_second']
                    if trace is not None:
                        ahead = max(0, available_at[direction] - arrival)
                    if shared_trace is not None:
                        previous = available_at[direction]
                    for offset in range(0, len(data), 4096):
                        part = data[offset:offset + 4096]
                        available_at[direction] = max(time.monotonic(), available_at[direction]) + len(part) * 8 / rate
                        queues[direction].append((part, available_at[direction] + state['delay']))
                    if trace is not None:
                        trace.append((arrival, len(data), ahead, available_at[direction] - arrival))
                    if shared_trace is not None:
                        shared_trace.reserve(index, direction, arrival, previous, available_at[direction],
                                             state['delay'], len(data))

            if self.shared_clock is not None and state['bits_per_second']:
                enqueue('up', request)
            else:
                server.sendall(request)
            client.setblocking(False)
            server.setblocking(False)
            while not self.stopped.is_set():
                now = time.monotonic()
                blocked = set(state['blocked'])
                reads = [client]
                # A push-based desktop can produce data faster than the
                # shaped link. Stop reading until TCP flow control catches up
                # instead of disconnecting one peer at the relay's hard cap.
                if not state['server_eof'] and (not self.backpressure or state['queued_down'] < 256 * 1024):
                    reads.append(server)
                writes = []
                for direction, destination in (('up', server), ('down', client)):
                    queue = queues[direction]
                    limit = state['downstream_limit'] if direction == 'down' else None
                    if limit is not None and state['sent_down'] >= limit:
                        continue
                    if queue and direction not in blocked and queue[0][1] <= now:
                        # Keep the old browser socket alive during a blackhole,
                        # even when the gateway has already closed its end.
                        if not state['server_eof'] or not blocked:
                            writes.append(destination)
                timeout = .01
                for direction, queue in queues.items():
                    if queue and direction not in blocked and queue[0][1] > now:
                        timeout = min(timeout, queue[0][1] - now)
                readable, writable, _ = select.select(reads, writes, [], timeout)
                for direction, source in (('up', client), ('down', server)):
                    if source not in readable:
                        continue
                    data = source.recv(65536)
                    if not data:
                        if direction == 'down':
                            state['server_eof'] = True
                            continue
                        return
                    if direction == 'up':
                        watch(data)
                    if (packet_times := state.get('packet_times')) is not None:
                        packet_times.append((time.time_ns() // 1000000, direction, len(data)))
                    enqueue(direction, data)
                for direction, destination in (('up', server), ('down', client)):
                    if destination not in writable:
                        continue
                    data, due = queues[direction][0]
                    if direction == 'up' and state['server_eof']:
                        # Attempt the entire retained input, including typed
                        # text, against the retired gateway TCP connection.
                        data = b''.join(item[0] for item in queues[direction])
                        state['late_write_attempted'] = len(data)
                        destination.send(data)
                        return
                    limit = state['downstream_limit'] if direction == 'down' else None
                    remaining = len(data) if limit is None else limit - state['sent_down']
                    if remaining <= 0:
                        continue
                    sent = destination.send(data[:remaining])
                    if shared_trace is not None:
                        sent_at = time.monotonic_ns() // 1000
                        with self.lock:
                            shared_trace.sent(index, direction, due, sent_at, sent)
                    writes_log = state.get('delivery_trace' if direction == 'down' else 'uplink_trace')
                    if writes_log is not None:
                        writes_log.append((time.time_ns() // 1000, sent))
                    state['queued_' + direction] -= sent
                    state['sent_' + direction] += sent
                    if direction == 'down' and stream_offset is not None:
                        state['stream_sent_down'] = max(0, state['sent_down'] - stream_offset)
                        if observer and (size := min(sent, state['stream_sent_down'])):
                            # Only the watched response's bytes accepted by send().
                            observer(data[sent-size:sent])
                    if sent == len(data):
                        queues[direction].popleft()
                    else:
                        queues[direction][0] = (data[sent:], due)
                if state['server_eof'] and not blocked and not queues['up'] and not queues['down']:
                    return
        except OSError:
            pass
        except Exception as error:
            state['error'] = repr(error)
        finally:
            state['closed'] = True
            client.close()
            if server:
                server.close()

    def close(self):
        self.stopped.set()
        self.listener.close()
        self.acceptor.join(2)
        for thread in self.threads:
            thread.join(4)
        assert all(not thread.is_alive() for thread in self.threads), 'fault proxy thread leak'
        assert not any('error' in item for item in self.connections), self.connections
