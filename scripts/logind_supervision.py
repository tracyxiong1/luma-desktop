"""Replace a failed logind bridge on a fresh, private Core connection."""
from contextlib import suppress
import socket
import time


RESTART_LIMIT = 3
RESTART_WINDOW = 30
PROBE_INTERVAL = 1
PROBE_TIMEOUT = 5


class MonitorHealth:
    def __init__(self, channel):
        self.channel = channel
        self.observed_at = time.monotonic()
        self.next_probe = self.observed_at
        self.sent_at = None
        self.sequence = 0
        self.deadline = None
        self.observation_gap = None

    def check(self, now):
        gap = now - self.observed_at
        self.observed_at = now
        if self.sent_at is None:
            if now >= self.next_probe:
                self.sequence += 1
                with suppress(OSError):
                    self.channel.send(self.sequence.to_bytes(8, 'big'))
                self.sent_at = now
                self.deadline = now + PROBE_TIMEOUT
            return None
        response = None
        with suppress(OSError):
            response = self.channel.recv(8)
        if response == self.sequence.to_bytes(8, 'big'):
            self.sent_at = None
            self.observation_gap = None
            self.next_probe = now + PROBE_INTERVAL
        elif gap >= PROBE_INTERVAL and self.observation_gap is None:
            # A paused supervisor missed an observation window. Keep this
            # probe outstanding and give the same process an observed window.
            self.observation_gap = gap
            self.deadline = now + PROBE_TIMEOUT
        elif now >= self.deadline:
            return dict(probe_sent=self.sent_at, detected=now, observation_gap=self.observation_gap)
        return None


class LogindMonitor:
    def __init__(self, channel, core_pid, bus, report, features, launch, children):
        self.channel, self.core_pid, self.bus = channel, core_pid, bus
        self.report, self.features = report, features
        self.launch, self.children = launch, children
        self.process = None
        self.generation = 0
        self.last_exit = None
        self.last_exit_reason = None
        self.health = None
        self.health_failure = None
        self.attempts = []
        self.retry_at = 0
        self.status = 'starting'
        self.start()

    def start(self):
        generation = self.generation + 1
        name = 'logind-lock' if generation == 1 else f'logind-lock-{generation}'
        core_end, monitor_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with core_end, monitor_end:
            socket.send_fds(self.channel, [b'M'], [core_end.fileno()], socket.MSG_DONTWAIT)
            health, health_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_NONBLOCK)
            try:
                with health_child:
                    fd, health_fd = monitor_end.fileno(), health_child.fileno()
                    self.process = self.launch([
                        'setpriv', '--pdeathsig', 'TERM', '/usr/bin/python3', 'scripts/logind-lock.py',
                        str(fd), str(self.core_pid), self.bus, self.report, str(health_fd), *self.features,
                    ], name, pass_fds=(fd, health_fd))
            except BaseException:
                health.close()
                raise
            self.health = MonitorHealth(health)
        self.generation = generation
        self.status = 'running'

    def snapshot(self):
        return dict(logind_lock_pid=self.process.pid if self.process else None,
                    logind_lock_status=self.status, logind_lock_restarts=self.generation-1,
                    logind_lock_exit_code=self.last_exit, logind_lock_exit_reason=self.last_exit_reason,
                    logind_lock_health_failure=self.health_failure)

    def close(self):
        if self.health is not None:
            self.health.channel.close()
            self.health = None

    def tick(self, *, retry_requested=False):
        if retry_requested and self.status == 'restart_limited':
            self.attempts.clear()
            self.retry_at = 0
            self.status = 'recovering'
        now = time.monotonic()
        if self.process is not None:
            exit_code = self.process.poll()
            if exit_code is None:
                if self.status == 'terminating':
                    return False
                failure = self.health.check(now)
                if failure is None:
                    return False
                self.health_failure = dict(pid=self.process.pid, **failure)
                self.last_exit_reason = 'health_timeout'
                self.status = 'terminating'
                self.process.kill()
                return True
            self.last_exit = exit_code
            if self.status != 'terminating':
                self.last_exit_reason = 'process_exit'
            self.children.remove(self.process)
            self.process = None
            self.close()
            self.status = 'recovering'
        if self.status != 'recovering':
            return False
        if now < self.retry_at:
            return False
        self.attempts = [stamp for stamp in self.attempts if now - stamp < RESTART_WINDOW]
        if len(self.attempts) >= RESTART_LIMIT:
            self.status = 'restart_limited'
            return True
        self.attempts.append(now)
        try:
            self.start()
        except OSError as error:
            print(f'Cannot replace logind monitor: {error}', flush=True)
            self.retry_at = now + .5
        return True
