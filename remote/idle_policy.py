"""One controller's idle deadline, retained across automatic transport recovery.

The gateway serializes changes with its state lock. Keep only the latest
connection digest so an earlier viewer cannot resume a successor's timer.
"""
import hashlib
import math
import time


def connection_digest(lease):
    return hashlib.sha256(lease.encode()).hexdigest()


class IdlePolicy:
    def __init__(self, timeout, warning, clock=time.monotonic):
        self.timeout = timeout
        self.warning = warning
        self.now = clock
        self.deadline = 0
        self.digest = self.viewer = None

    def start(self, lease, viewer, recovery=None):
        now = self.now()
        if recovery is None:
            self.deadline = now + self.timeout
        elif recovery != self.digest or viewer != self.viewer or now >= self.deadline:
            return False
        self.viewer = viewer
        self.digest = connection_digest(lease)
        return True

    def session(self, previous):
        unknown = bool(previous and previous != self.digest)
        return dict(timeout=self.timeout, warning=self.warning, unknown=unknown,
                    expired=unknown or bool(previous and self.expired()))

    def expired(self):
        return self.now() >= self.deadline

    def remaining(self, active=False):
        now = self.now()
        if now >= self.deadline:
            return 0
        if active:
            self.deadline = now + self.timeout
        return math.ceil((self.deadline - now) * 1000)
