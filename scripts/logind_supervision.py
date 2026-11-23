"""Replace a failed logind bridge on a fresh, private Core connection."""
import socket
import time


RESTART_LIMIT = 3
RESTART_WINDOW = 30


class LogindMonitor:
    def __init__(self, channel, core_pid, bus, report, features, launch, children):
        self.channel, self.core_pid, self.bus = channel, core_pid, bus
        self.report, self.features = report, features
        self.launch, self.children = launch, children
        self.process = None
        self.generation = 0
        self.last_exit = None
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
            fd = monitor_end.fileno()
            self.process = self.launch([
                'setpriv', '--pdeathsig', 'TERM', '/usr/bin/python3', 'scripts/logind-lock.py',
                str(fd), str(self.core_pid), self.bus, self.report, *self.features,
            ], name, pass_fds=(fd,))
        self.generation = generation
        self.status = 'running'

    def snapshot(self):
        return dict(logind_lock_pid=self.process.pid if self.process else None,
                    logind_lock_status=self.status, logind_lock_restarts=self.generation-1,
                    logind_lock_exit_code=self.last_exit)

    def tick(self):
        if self.process is not None:
            exit_code = self.process.poll()
            if exit_code is None:
                return False
            self.last_exit = exit_code
            self.children.remove(self.process)
            self.process = None
            self.status = 'recovering'
        if self.status != 'recovering':
            return False
        now = time.monotonic()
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
