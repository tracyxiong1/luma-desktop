"""Keep a launched process-group leader reserved until its group is stopped.

A non-reaping status query prevents an exited leader PID from being reused before
its still-running same-group children are signalled. Children which create a new
session/process group are outside this launcher's supported ownership scope.
"""
import os
import signal
import time


class OwnedApplicationProcess:
    def __init__(self, process):
        self.process = process
        self.pid = process.pid
        self.returncode = None
        self.stop_deadline = None
        self.closed = False

    def poll(self):
        if self.returncode is None and not self.closed:
            status = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if status is not None:
                self.returncode = status.si_status if status.si_code == os.CLD_EXITED else -status.si_status
        return self.returncode

    def stop(self, grace=.25):
        if self.closed or self.stop_deadline is not None:
            return
        self.stop_deadline = time.monotonic()+grace
        try:
            os.killpg(self.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def maintain(self):
        if self.closed:
            return
        if self.poll() is not None:
            self.stop()
        if self.stop_deadline is not None and time.monotonic() >= self.stop_deadline:
            self.finish()

    def finish(self):
        if self.closed:
            return
        # The direct child is still unreaped here, even if it exited long before
        # another group member. Always signal the group before releasing its PID.
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.returncode = self.process.wait(timeout=2)
        self.closed = True
