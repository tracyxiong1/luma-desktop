"""Session supervision and the fixed, declarative desktop widget provider."""
import json
import os
from pathlib import Path
import re
import resource
import socket
import stat
import subprocess
import sys
import time


CAPABILITIES = {'clock': 'read_clock', 'uptime': 'read_uptime'}
DEFAULT_WIDGETS = [
    {'id': 'clock', 'type': 'clock', 'label': 'Local time', 'permissions': ['read_clock']},
    {'id': 'uptime', 'type': 'uptime', 'label': 'System uptime', 'permissions': ['read_uptime']},
]
MAX_MANIFEST = 4096
MAX_FRAME = 96
MAX_VALUE = 253402300799
MAX_RESTARTS = 2
STALE_NS = 4_000_000_000
MIN_FRAME_INTERVAL_NS = 500_000_000
SNAPSHOT_NAME = 'desktop-widgets.json'


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Widget manifest repeats a field')
    return fields


def load_widgets(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError('Widget manifest must be a regular file')
        data = source.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise ValueError('Widget manifest must fit in 4096 bytes')
    document = json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)
    if (not isinstance(document, dict) or document.keys() != {'version', 'widgets'}
            or type(document['version']) is not int or document['version'] != 1):
        raise ValueError('Expected a version 1 widget manifest')
    widgets = document['widgets']
    if not isinstance(widgets, list) or not 1 <= len(widgets) <= 4:
        raise ValueError('Widget manifest must contain one to four widgets')
    ids = set()
    for widget in widgets:
        if not isinstance(widget, dict) or widget.keys() != {'id', 'type', 'label', 'permissions'}:
            raise ValueError('Widget fields must be id, type, label and permissions')
        identifier, kind, label = (widget[name] for name in ('id', 'type', 'label'))
        if (not isinstance(identifier, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,23}', identifier)
                or identifier in ids):
            raise ValueError('Widget ids must be unique lowercase identifiers')
        if not isinstance(kind, str) or kind not in CAPABILITIES:
            raise ValueError('Unknown widget type')
        if widget['permissions'] != [CAPABILITIES[kind]]:
            raise ValueError(f'Widget {identifier} requires exactly {CAPABILITIES[kind]}')
        if not isinstance(label, str) or not 1 <= len(label) <= 32 or not label.strip() or not label.isprintable():
            raise ValueError('Widget labels must contain 1 to 32 printable characters')
        ids.add(identifier)
    return widgets


class WidgetHost:
    """Bound a provider to one value packet and publish only validated data."""

    def __init__(self, runtime, widgets):
        self.path = runtime / SNAPSHOT_NAME
        self.pending_path = self.path.with_suffix('.tmp')
        self.widgets = widgets
        self.process = self.channel = None
        self.status = 'starting'
        self.restarts = 0
        self.failure = None
        self.started_ns = self.published_ns = 0

    def state(self):
        return dict(status=self.status, pid=self.process.pid if self.process else None,
                    restarts=self.restarts, last_failure=self.failure)

    def start(self, now_ns):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with child:
            try:
                parent.setblocking(False)
                self.process = subprocess.Popen(
                    [sys.executable, '-IB', str(Path(__file__).resolve()),
                     *(widget['type'] for widget in self.widgets)],
                    cwd='/', env={'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
                    stdout=child, stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except BaseException:
                parent.close()
                raise
        self.channel = parent
        self.started_ns = now_ns
        self.published_ns = 0
        self.status = 'starting'

    def clear(self):
        for path in (self.path, self.pending_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # The Shell also expires old data independently.
                pass

    def stop_provider(self):
        self.clear()
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.process is not None and self.process.poll() is None:
            self.process.kill()

    def fail(self, reason, *, retry=True):
        self.stop_provider()
        self.failure = reason
        if not retry:
            self.status = 'unavailable'
        elif self.restarts >= MAX_RESTARTS:
            self.status = 'restart_limited'
        else:
            self.status = 'restarting'

    def receive(self, now_ns):
        try:
            packet = self.channel.recv(MAX_FRAME + 1)
        except BlockingIOError:
            if now_ns - (self.published_ns or self.started_ns) >= STALE_NS:
                self.fail('no_snapshot')
            return
        except OSError:
            self.fail('channel_closed')
            return
        if not packet:
            self.fail('channel_closed')
            return
        if self.published_ns and now_ns - self.published_ns < MIN_FRAME_INTERVAL_NS:
            self.fail('frame_rate')
            return
        try:
            values = json.loads(packet) if len(packet) <= MAX_FRAME else None
            if (not isinstance(values, list) or len(values) != len(self.widgets)
                    or any(type(value) is not int or not 0 <= value <= MAX_VALUE for value in values)):
                raise ValueError('Invalid values')
        except (ValueError, RecursionError):
            self.fail('invalid_snapshot')
            return
        rows = [dict(id=widget['id'], type=widget['type'], label=widget['label'], value=value)
                for widget, value in zip(self.widgets, values)]
        try:
            with self.pending_path.open('w', encoding='utf-8') as target:
                json.dump(dict(received_ns=now_ns, rows=rows), target)
            self.pending_path.replace(self.path)
        except OSError:
            self.fail('snapshot_unavailable', retry=False)
            return
        self.published_ns = now_ns
        self.status = 'running'

    def poll(self, now_ns):
        if self.process is not None and self.process.poll() is not None:
            code = self.process.returncode
            self.process = None
            if self.channel is not None:
                self.fail(f'provider_exit_{code}')
            return
        if self.channel is not None:
            self.receive(now_ns)
        elif self.process is None and self.status in ('starting', 'restarting'):
            if self.status == 'restarting':
                self.restarts += 1
            try:
                self.start(now_ns)
            except OSError:
                self.fail('spawn_failed')

    def close(self):
        self.stop_provider()
        if self.process is not None:
            self.process.wait()
            self.process = None
        self.status = 'stopped'


def run_provider(kinds):
    if not 1 <= len(kinds) <= 4 or any(kind not in CAPABILITIES for kind in kinds):
        return 2
    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (3, 3))
    readers = {
        'clock': lambda: int(time.time()),
        'uptime': lambda: int(time.clock_gettime(time.CLOCK_BOOTTIME)),
    }
    while True:
        data = json.dumps([readers[kind]() for kind in kinds]).encode('ascii')
        try:
            os.write(1, data)
        except BrokenPipeError:
            return 0
        time.sleep(1)


if __name__ == '__main__':
    sys.exit(run_provider(sys.argv[1:]))
