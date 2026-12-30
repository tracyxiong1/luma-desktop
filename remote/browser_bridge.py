"""Relay a bounded managed-browser request without exporting the controller's lease."""
import json
import re
import secrets
import socket
import threading
import time

from input_owner import OwnerError


class BrowserBridge:
    def __init__(self, fd):
        self.channel = socket.socket(fileno=fd)
        self.channel.settimeout(1)
        self.limit = threading.BoundedSemaphore(16)
        self.generation = secrets.token_hex(16)

    def invalidate(self):
        self.generation = secrets.token_hex(16)

    def request(self, server, data):
        worker = data.get('worker')
        request = data.get('browser')
        if (not isinstance(request, dict) or not isinstance(request.get('action'), str)
                or set(data) != {'browser', 'worker' if worker else 'lease'}
                or worker and (not isinstance(worker, str) or not re.fullmatch('[a-f0-9]{64}', worker))):
            raise OwnerError('invalid_request', 400)
        with server.state_lock:
            connection = server.connection
            generation = self.generation
            if (connection is None or not connection.lease
                    or not worker and data['lease'] != connection.browser_lease):
                raise OwnerError('no_control', 409)

        def current():
            with server.state_lock:
                if (generation != self.generation or connection is not server.connection or connection.stop.is_set()
                        or connection.expired() or server.room.controller != connection.viewer
                        or server.room.handoff or server.room.assistance):
                    raise OwnerError('stale_connection', 409)

        def check():
            # The compositor round trip runs outside state_lock and may
            # overlap a handoff. Check both sides before releasing a result.
            current()
            lock = server.input_owner.video_state(connection.lease)[0]
            current()
            return lock

        if not self.limit.acquire(blocking=False):
            raise OwnerError('browser_busy', 409)
        try:
            lock = check()
            scope = [generation, connection.lease.owner_generation, connection.lease.lease_generation, lock]
            body = json.dumps(dict(scope=scope, worker=worker, request=request), ensure_ascii=False).encode()
            if len(body) > 16384:
                raise OwnerError('invalid_request', 400)
            sock, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with sock:
                with peer:
                    if socket.send_fds(self.channel, [body], [peer.fileno()]) != len(body):
                        raise OwnerError('browser_unavailable')
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    sock.settimeout(max(.001, deadline - time.monotonic()))
                    packet = sock.recv(65536)
                    if not packet:
                        break
                    if check() != lock:
                        raise OwnerError('stale_connection', 409)
                    if packet == b'check':
                        # The worker checks again immediately before starting
                        # a side effect after any asynchronous preparation.
                        sock.sendall(b'ok')
                        continue
                    result = json.loads(packet)
                    if isinstance(result, dict):
                        # Neither read-only inspection nor a delegated worker
                        # demonstrates activity by the desktop controller.
                        if not worker and 'error' not in result and request['action'] in (
                                'browser.open', 'browser.navigate', 'browser.activate', 'browser.close',
                                'browser.reload', 'browser.back', 'browser.forward',
                                'worker.allow', 'worker.revoke', 'worker.continue'):
                            server.activity(connection)
                        return result
                    break
            raise OwnerError('check_result')
        except (OSError, ValueError, RecursionError):
            raise OwnerError('check_result') from None
        finally:
            self.limit.release()
