"""Lease-owned media workers for the opt-in direct video path."""

from contextlib import contextmanager, suppress
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import threading
import time

from input_owner import OwnerError
from webrtc_runtime import worker_environment

MAX_OFFER = 16384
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


def check_offer(offer, address):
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
    for fields in candidates:
        if (len(fields) < 8 or not re.fullmatch(r'a=candidate:[A-Za-z0-9+/]{1,32}', fields[0])
                or fields[1] != '1' or fields[2].lower() != 'udp' or fields[4] != address
                or not re.fullmatch(r'[0-9]{1,10}', fields[3]) or not re.fullmatch(r'[0-9]{1,5}', fields[5])
                or not 1024 <= int(fields[5]) <= 65535 or fields[6:8] != ['typ', 'host']):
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
                    process.wait(.4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()
                runtime.record('video_stopped', pid=process.pid, reason=reason)
            self.done.set()
            self.ready.set()


class RemoteVideo:
    def __init__(self, root, runtime, registry, address, client_address, display, window, owner, stopping, record):
        self.address, self.client_address = video_addresses(address, client_address)
        self.capability = {'address': self.address}
        if self.client_address != self.address:
            self.capability['client_address'] = self.client_address
        self.display, self.window = display, window
        self.owner, self.stopping, self.record = owner, stopping, record
        self.command = [root / '.local/venv/bin/python', root / 'scripts/webrtc_media_worker.py']
        self.env = dict(os.environ, **worker_environment(runtime, registry))
        self.lock = threading.Lock()
        self.job = None

    def start(self, connection, data):
        attempt, sequence = request_identity(data)
        revision = data.get('configuration_id')
        if type(revision) is not int:
            raise OwnerError('video_request', 400)
        offer = check_offer(data.get('offer'), self.client_address)
        with self.lock:
            if sequence <= connection.video_sequence:
                raise OwnerError('stale_video', 409)
            if self.job and not self.job.done.is_set():
                raise OwnerError('video_busy', 409)
            stamp = self.owner.video_state(connection.lease)
            topology = self.owner.output(connection.lease)
            output = topology['canvas'] or topology['output']
            if revision != stamp[1] or output['configuration_id'] != revision or connection.stop.is_set():
                raise OwnerError('video_layout_pending', 409)
            config = {'offer': offer, 'display': self.display, 'window': self.window,
                      'size': [output['physical_width'], output['physical_height']],
                      'ice_address': self.address, 'retransmission': True, 'parent_pid': os.getpid()}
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
            return {'answer': job.answer, 'configuration_id': revision}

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
