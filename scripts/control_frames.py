"""Read Core's JSON frames and negotiated length-prefixed snapshots."""
import json


FRAME_BYTES = 65536
SNAPSHOT_BYTES = 4 * 1024 * 1024


class ControlFrames:
    def __init__(self):
        self.clear()

    def clear(self):
        self.buffer = bytearray()
        self.header = None

    @staticmethod
    def decode(data):
        message = json.loads(data)
        if not isinstance(message, dict):
            raise ValueError('Expected a control message object')
        return message

    def read(self, receive):
        """Return a complete message, or None when receive has no more data."""
        while True:
            if self.header is None:
                end = self.buffer.find(b'\n') + 1
                if end:
                    message = self.decode(self.buffer[:end])
                    del self.buffer[:end]
                    if message.get('event') != 'snapshot_stream':
                        return message
                    size = message.get('bytes')
                    if (type(size) is not int or not FRAME_BYTES < size <= SNAPSHOT_BYTES
                            or message.get('version') != 1 or not isinstance(message.get('epoch'), str)
                            or type(message.get('revision')) is not int or message['revision'] < 0):
                        raise ValueError('Invalid streamed snapshot header')
                    self.header = message
                    continue
                remaining = FRAME_BYTES - len(self.buffer)
                if not remaining:
                    raise ValueError('Control frame exceeds its size limit')
            else:
                size = self.header['bytes']
                remaining = size - len(self.buffer)
                if remaining <= 0:
                    if self.buffer[size - 1] != ord('\n'):
                        raise ValueError('Streamed snapshot lacks its delimiter')
                    message = self.decode(self.buffer[:size])
                    if (message.get('event') != 'snapshot' or message.get('version') != 1
                            or message.get('epoch') != self.header['epoch']
                            or type(message.get('revision')) is not int
                            or message['revision'] != self.header['revision']
                            or not isinstance(message.get('state'), dict)):
                        raise ValueError('Streamed snapshot does not match its header')
                    del self.buffer[:size]
                    self.header = None
                    return message
            chunk = receive(min(FRAME_BYTES, remaining))
            if not chunk:
                return None
            self.buffer.extend(bytes(chunk))
