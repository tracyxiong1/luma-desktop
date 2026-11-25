"""Lease-owned media workers for the opt-in WebRTC video path."""

import base64
from contextlib import contextmanager, suppress
import hashlib
import hmac
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import threading
import time
from urllib.parse import quote

from input_owner import OwnerError
from webrtc_runtime import worker_environment

MAX_OFFER = 16384
DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def request_identity(data):
    attempt, sequence = data.get('id'), data.get('sequence')
    if (not isinstance(attempt, str) or not UUID.fullmatch(attempt)
            or type(sequence) is not int or not 0 < sequence < 2**53):
        raise OwnerError('video_request', 400)
    return attempt, sequence


def private_video_address(value):
    address = IPv4Address(value)
    if (not (address.is_loopback or address.is_private) or address.packed[0] == 0
            or address.is_multicast or address.is_reserved):
        raise ValueError('Video ICE requires a private IPv4 unicast address')
    return address


def video_addresses(local, client):
    local = private_video_address(local)
    client = local if client is None else private_video_address(client)
    if local != client and (local.is_loopback or client.is_loopback):
        raise ValueError('Video ICE requires network addresses on both ends when the addresses differ')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((str(local), 0))
    return str(local), str(client)


class TurnRelay:
    def __init__(self, path):
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Use a TURN config file owned by this user with private permissions')
            try:
                content = stream.read(4097)
                if len(content) > 4096:
                    raise ValueError()
                config = json.loads(content)
                required = {'address', 'ports', 'desktop', 'browser', 'secret'}
                if (not isinstance(config, dict) or not required <= config.keys()
                        or config.keys() - required - {'transport', 'desktop_ca'}):
                    raise ValueError()
                address = private_video_address(config['address'])
                if address.is_loopback:
                    raise ValueError()
                self.address = str(address)
                first, last = config['ports']
                if (type(first) is not int or type(last) is not int or not 1024 <= first <= last <= 65535
                        or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', config['secret'])):
                    raise ValueError()
                self.ports = first, last
                self.transport = config.get('transport', 'udp')
                if self.transport not in ('udp', 'tcp', 'tls'):
                    raise ValueError()
                self.desktop = self.endpoint(config['desktop'])
                self.browser = self.endpoint(config['browser'], allow_dns=self.transport == 'tls')
                self.secret = config['secret'].encode('ascii')
                self.desktop_ca = None
                if 'desktop_ca' in config:
                    if self.transport != 'tls' or not config['desktop_ca']:
                        raise ValueError()
                    self.desktop_ca = path.parent / Path(config['desktop_ca']).expanduser()
                    if not self.desktop_ca.is_file():
                        raise ValueError()
            except (ValueError, TypeError, RecursionError, KeyError):
                raise ValueError('Invalid private TURN config') from None

    @staticmethod
    def endpoint(value, *, allow_dns=False):
        if not isinstance(value, str):
            raise ValueError()
        host, port = value.split(':')
        if not re.fullmatch(r'[0-9]{1,5}', port) or not 1 <= int(port) <= 65535:
            raise ValueError()
        name = host.removesuffix('.').lower()
        labels = name.split('.')
        if (allow_dns and host.isascii() and len(name) <= 253 and len(labels) > 1
                and not labels[-1].isdigit() and labels[-1] != 'localhost'
                and all(DNS_LABEL.fullmatch(label) for label in labels)):
            return f'{name}:{int(port)}'
        address = private_video_address(host)
        if address.is_loopback:
            raise ValueError()
        return f'{address}:{int(port)}'

    def credentials(self, lease, role):
        # Use the same account during a time window so relay quotas apply to
        # repeated negotiations on this lease.
        expires = (int(time.time()) // 900 + 2) * 900
        name = hashlib.sha256(lease.encode()).hexdigest()[:24]
        username = f'{expires}:luma-{role}-{name}'
        password = base64.b64encode(hmac.digest(self.secret, username.encode(), 'sha1')).decode('ascii')
        return username, password

    def ice_server(self, lease):
        username, credential = self.credentials(lease, 'browser')
        scheme, transport = ('turns', 'tcp') if self.transport == 'tls' else ('turn', self.transport)
        return {'urls': f'{scheme}:{self.browser}?transport={transport}',
                'username': username, 'credential': credential}

    def worker_config(self, lease):
        username, password = self.credentials(lease, 'desktop')
        transport = 'tcp' if self.transport == 'tls' else self.transport
        credentials = f'{quote(username, safe="")}:{quote(password, safe="")}'
        config = {'url': f'turn://{credentials}@{self.desktop}?transport={transport}',
                  'address': self.address, 'ports': self.ports}
        if self.transport == 'tls':
            config['tls'] = {'ca': str(self.desktop_ca) if self.desktop_ca else None}
        return config


def check_offer(offer, address, relay_ports=None):
    if (not isinstance(offer, str) or not offer.isascii() or len(offer) > MAX_OFFER or
            re.search(r'[^\x20-\x7e\r\n]|\r(?!\n)', offer)):
        raise OwnerError('video_offer', 400)
    lines = offer.splitlines()
    media = [line for line in lines if line.startswith('m=')]
    candidates = [line.split() for line in lines if line.startswith('a=candidate:')]
    if (len(media) != 1 or not re.fullmatch(r'm=video 9 UDP/TLS/RTP/SAVPF(?: [0-9]+)+', media[0])
            or not {'v=0', 'a=recvonly', 'a=rtcp-mux'} <= set(lines)
            or any(line in ('a=sendrecv', 'a=sendonly', 'a=inactive', 'a=ice-lite') or
                   line.startswith('a=remote-candidates:') or
                   (line.startswith('c=') and line != 'c=IN IP4 0.0.0.0') or
                   (line.startswith('a=rtcp:') and line != 'a=rtcp:9 IN IP4 0.0.0.0') for line in lines)
            or not 1 <= len(candidates) <= 8):
        raise OwnerError('video_offer', 400)
    first, last = relay_ports or (1024, 65535)
    candidate_type = 'relay' if relay_ports else 'host'
    for fields in candidates:
        if (len(fields) < 8 or not re.fullmatch(r'a=candidate:[A-Za-z0-9+/]{1,32}', fields[0])
                or fields[1] != '1' or fields[2].lower() != 'udp' or fields[4] != address
                or not re.fullmatch(r'[0-9]{1,10}', fields[3]) or not re.fullmatch(r'[0-9]{1,5}', fields[5])
                or not first <= int(fields[5]) <= last or fields[6:8] != ['typ', candidate_type]):
            raise OwnerError('video_candidate', 400)
    lines = [' '.join(line.split()[:8]) if line.startswith('a=candidate:') else line for line in lines]
    return '\r\n'.join(lines) + '\r\n'


class VideoJob:
    def __init__(self, runtime, connection, identity, stamp, config):
        self.runtime, self.connection, self.identity = runtime, connection, identity
        self.stamp, self.config = stamp, config
        self.cancel = threading.Event()
        self.ready = threading.Event()
        self.ending = threading.Event()
        self.done = threading.Event()
        self.watch_lock = threading.Lock()
        self.answer = None
        self.error = OwnerError('video_unavailable', 503)

    def still_active(self):
        return (not self.cancel.is_set() and not self.connection.stop.is_set()
                and not self.runtime.stopping.is_set()
                and self.runtime.owner.video_state(self.connection.lease) == self.stamp)

    def run(self):
        runtime = self.runtime
        process = None
        reason = 'ended'
        try:
            if not self.still_active():
                raise OwnerError('stale_connection', 409)
            process = subprocess.Popen(runtime.command, env=runtime.env, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            process.stdin.write(json.dumps(self.config) + '\n')
            process.stdin.flush()
            deadline = time.monotonic() + 10
            while self.still_active() and process.poll() is None:
                if not select.select([process.stdout], [], [], .1)[0]:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    continue
                answer = json.loads(process.stdout.readline())['answer']
                if not isinstance(answer, str) or not self.still_active():
                    raise OwnerError('stale_connection', 409)
                runtime.record('video_started', pid=process.pid, configuration_id=self.stamp[1])
                self.answer = answer
                self.ready.set()
                while process.poll() is None and self.still_active():
                    if self.cancel.wait(.2):
                        break
                return
            reason = 'inactive' if self.cancel.is_set() or self.connection.stop.is_set() else 'startup'
        except OwnerError as error:
            self.error = error
            reason = error.reason
        except (OSError, ValueError, KeyError, TypeError):
            reason = 'worker_error'
        finally:
            self.ending.set()
            if process is not None:
                with suppress(OSError):
                    process.stdin.close()
                try:
                    process.wait(1.0 if 'turn' in self.config else .4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()
                runtime.record('video_stopped', pid=process.pid, reason=reason)
            self.done.set()
            self.ready.set()


class RemoteVideo:
    def __init__(self, root, runtime, registry, address, client_address, turn, display, window, owner, stopping, record):
        self.address, self.client_address = video_addresses(address, client_address)
        self.turn = turn
        self.capability = {'address': turn.address, 'turn': True} if turn else {'address': self.address}
        if not turn and self.client_address != self.address:
            self.capability['client_address'] = self.client_address
        self.display, self.window = display, window
        self.owner, self.stopping, self.record = owner, stopping, record
        self.command = [root / '.local/venv/bin/python', root / 'scripts/webrtc_media_worker.py']
        self.env = dict(os.environ, **worker_environment(runtime, registry))
        self.lock = threading.Lock()
        self.job = None

    def checked_layout(self, connection, sequence, revision, lock_generation=None):
        if (type(revision) is not int
                or (lock_generation is not None and (type(lock_generation) is not int or lock_generation < 0))):
            raise OwnerError('video_request', 400)
        if sequence <= connection.video_sequence:
            raise OwnerError('stale_video', 409)
        if self.job and not self.job.done.is_set():
            raise OwnerError('video_busy', 409)
        stamp = self.owner.video_state(connection.lease)
        if lock_generation is not None and lock_generation != stamp[0]:
            raise OwnerError('video_lock_changed', 409)
        topology = self.owner.output(connection.lease)
        output = topology['canvas'] or topology['output']
        if revision != stamp[1] or output['configuration_id'] != revision or connection.stop.is_set():
            raise OwnerError('video_layout_pending', 409)
        return stamp, output

    def prepare(self, connection, data):
        if not self.turn:
            raise OwnerError('video_turn_disabled', 403)
        _, sequence = request_identity(data)
        with self.lock:
            self.checked_layout(connection, sequence, data.get('configuration_id'), data.get('lock_generation'))
            return {'ice_server': self.turn.ice_server(connection.browser_lease)}

    def start(self, connection, data):
        attempt, sequence = request_identity(data)
        revision = data.get('configuration_id')
        if type(revision) is not int:
            raise OwnerError('video_request', 400)
        offer = check_offer(data.get('offer'), self.turn.address if self.turn else self.client_address,
                            self.turn.ports if self.turn else None)
        with self.lock:
            stamp, output = self.checked_layout(connection, sequence, revision, data.get('lock_generation'))
            config = {'offer': offer, 'display': self.display, 'window': self.window,
                      'size': [output['physical_width'], output['physical_height']],
                      'ice_address': self.address, 'retransmission': True, 'parent_pid': os.getpid()}
            if self.turn:
                config['turn'] = self.turn.worker_config(connection.browser_lease)
            connection.video_sequence = sequence
            self.job = job = VideoJob(self, connection, (attempt, sequence), stamp, config)
            threading.Thread(target=job.run, name='remote-video', daemon=True).start()
        if not job.ready.wait(11):
            job.cancel.set()
            raise OwnerError('video_unavailable', 503)
        with self.lock:
            if job.done.is_set() or job.answer is None:
                raise job.error
            if job is not self.job or not job.still_active():
                job.cancel.set()
                raise OwnerError('stale_connection', 409)
            return {'answer': job.answer, 'configuration_id': revision, 'lock_generation': stamp[0]}

    def stop(self, connection):
        with self.lock:
            self._stop_locked(connection, None)

    def stop_attempt(self, connection, data):
        attempt, sequence = request_identity(data)
        with self.lock:
            connection.video_sequence = max(sequence, connection.video_sequence)
            self._stop_locked(connection, (attempt, sequence))

    def _stop_locked(self, connection, identity):
        job = self.job
        if job is None or job.connection is not connection or (identity is not None and job.identity != identity):
            return
        job.cancel.set()
        job.ending.set()
        if not job.done.wait(1.5):
            raise OwnerError('video_stopping', 409)
        self.job = None

    def wait_for_stop(self, connection, data):
        attempt, sequence = request_identity(data)
        with self.lock:
            job = self.job
            if job is None or job.connection is not connection or job.identity != (attempt, sequence):
                return
            if not job.watch_lock.acquire(blocking=False):
                raise OwnerError('video_watch_busy', 409)
        try:
            while not connection.stop.is_set() and not self.stopping.is_set():
                if job.ending.wait(.2):
                    break
        finally:
            job.watch_lock.release()

    @contextmanager
    def output_change(self, connection):
        with self.lock:
            self._stop_locked(connection, None)
            yield
