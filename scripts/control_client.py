"""Small synchronous client for the private M0 control socket."""
import json
from pathlib import Path
import select
import socket
import time

from control_frames import ControlFrames


class ControlClient:
    def __init__(self, runtime):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(3)
        self.socket.connect(str(Path(runtime) / "control.sock"))
        self.frames = ControlFrames()
        self.sequence = 0
        self.epoch = None
        self.snapshot = None
        reply = self.request("hello", version=1, snapshot_streams=True,
                             token=(Path(runtime) / "control.token").read_text())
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
