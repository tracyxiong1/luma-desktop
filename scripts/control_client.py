"""Small synchronous client for the private M0 control socket."""
import json
from pathlib import Path
import select
import socket
import time

from control_frames import ControlFrames


class ControlClient:
    def __init__(self, runtime, *, periodic_poll=False):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(3)
        self.socket.connect(str(Path(runtime) / "control.sock"))
        self.frames = ControlFrames()
        self.sequence = 0
        self.epoch = None
        self.snapshot = None
        reply = self.request("hello", version=1, snapshot_streams=True,
                             token=(Path(runtime) / "control.token").read_text(),
                             **({"periodic_poll": True} if periodic_poll else {}))
        if reply["status"] != "accepted":
            raise RuntimeError("Control authentication failed")
        self.epoch = reply["epoch"]

    def request(self, command, *, check_cancel=None, **values):
        receive = self.socket.recv
        if check_cancel is not None:
            check_cancel()
            deadline = time.monotonic() + self.socket.gettimeout()

            def receive(size):
                while True:
                    check_cancel()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Control reply timed out')
                    if select.select([self.socket], [], [], min(.1, remaining))[0]:
                        return self.socket.recv(size)

        self.sequence += 1
        message = dict(command=command, epoch=self.epoch, id=self.sequence)
        message.update(values)
        self.socket.sendall((json.dumps(message) + "\n").encode())
        while True:
            try:
                reply = self.frames.read(receive)
            except ValueError as error:
                raise RuntimeError("Invalid control reply") from error
            if reply is None:
                raise RuntimeError("Control socket closed")
            if reply.get("event") == "snapshot":
                self.snapshot = reply
            if reply.get("event") == "reply" and reply.get("id") == self.sequence:
                return reply

    def state(self):
        reply = self.request("snapshot")
        if reply["status"] != "accepted":
            raise RuntimeError(reply)
        return self.snapshot

    def close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class SnapshotPoller(ControlClient):
    """A dedicated polling connection. Callers must treat its snapshots as read-only."""

    def __init__(self, runtime):
        super().__init__(runtime, periodic_poll=True)

    def state(self):
        previous = self.snapshot
        condition = {} if previous is None else {"if_revision": previous["revision"]}
        self.snapshot = None
        try:
            reply = self.request("snapshot", **condition)
        finally:
            current, self.snapshot = self.snapshot, None
        # Older compositors ignore the hint and always send a complete snapshot.
        # An absent frame alone never confirms that a revision is current.
        if reply.get("unchanged") is True and previous is not None and current is None:
            current = previous
        elif "unchanged" in reply:
            raise RuntimeError("Unexpected conditional desktop snapshot reply")
        revision = reply.get("revision")
        if (reply.get("status") != "accepted" or reply.get("epoch") != self.epoch
                or type(revision) is not int or not 0 <= revision < 2**64
                or (previous is not None and revision < previous["revision"])
                or current is None or current.get("epoch") != self.epoch
                or type(current.get("version")) is not int or current["version"] != 1
                or type(current.get("revision")) is not int or current["revision"] != revision
                or not isinstance(current.get("state"), dict)):
            raise RuntimeError("Invalid conditional desktop snapshot")
        self.snapshot = current
        return current
