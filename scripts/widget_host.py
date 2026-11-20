"""Session supervision and bounded data exchange for desktop widgets."""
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
MAX_EXTENSION_SOURCE = 32_768
MAX_EXTENSION_FRAME = 512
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


def read_regular(path, limit, description, *, nofollow=False):
    flags = os.O_RDONLY | os.O_NONBLOCK
    if nofollow:
        flags |= os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f'{description} must be a regular file')
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'{description} must fit in {limit} bytes')
    return data


def valid_identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,23}', value)


def valid_label(value):
    return isinstance(value, str) and 1 <= len(value) <= 32 and value.strip() and value.isprintable()


def valid_permissions(value):
    return (isinstance(value, list) and len(value) <= len(CAPABILITIES)
            and all(permission in CAPABILITIES.values() for permission in value)
            and len(set(value)) == len(value))


def load_widgets(path, *, allow_extensions=False):
    data = read_regular(path, MAX_MANIFEST, 'Widget manifest')
    document = json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)
    if (not isinstance(document, dict) or document.keys() != {'version', 'widgets'}
            or type(document['version']) is not int or document['version'] != 1):
        raise ValueError('Expected a version 1 widget manifest')
    widgets = document['widgets']
    if not isinstance(widgets, list) or not 1 <= len(widgets) <= 4:
        raise ValueError('Widget manifest must contain one to four widgets')
    ids = set()
    for widget in widgets:
        if not isinstance(widget, dict):
            raise ValueError('Widget fields must be id, type, label and permissions')
        extension = widget.get('type') == 'extension'
        keys = {'id', 'type', 'label', 'permissions'}
        if extension:
            keys.add('program')
        if widget.keys() != keys:
            raise ValueError('Widget fields do not match the widget type')
        identifier, kind, label = (widget[name] for name in ('id', 'type', 'label'))
        if not valid_identifier(identifier) or identifier in ids:
            raise ValueError('Widget ids must be unique lowercase identifiers')
        if extension:
            load_extension(widget, path, allow_extensions)
        else:
            if not isinstance(kind, str) or kind not in CAPABILITIES:
                raise ValueError('Unknown widget type')
            if widget['permissions'] != [CAPABILITIES[kind]]:
                raise ValueError(f'Widget {identifier} requires exactly {CAPABILITIES[kind]}')
        if not valid_label(label):
            raise ValueError('Widget labels must contain 1 to 32 printable characters')
        ids.add(identifier)
    return widgets


def load_extension(widget, manifest, allowed):
    if not allowed:
        raise ValueError('Executable widgets require --allow-widget-extensions')
    permissions = widget['permissions']
    if not valid_permissions(permissions):
        raise ValueError('Extension permissions must use distinct supported read permissions')
    name = widget['program']
    if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,48}\.py', name):
        raise ValueError('Extension program must be a Python filename next to its manifest')
    source = read_regular(manifest.parent / name, MAX_EXTENSION_SOURCE, 'Extension program', nofollow=True)
    source.decode('utf-8')
    widget['source'] = source


def readings(kinds):
    readers = {
        'clock': lambda: int(time.time()),
        'uptime': lambda: int(time.clock_gettime(time.CLOCK_BOOTTIME)),
    }
    return {kind: readers[kind]() for kind in kinds}


class WidgetProvider:
    """Bound one provider to validated packets with its own restart budget."""

    def __init__(self, widgets, *, sandbox=None):
        self.widgets = widgets
        self.process = self.channel = None
        self.status = 'starting'
        self.restarts = 0
        self.failure = None
        self.started_ns = self.published_ns = self.request_ns = 0
        self.rows = []
        self.sandbox = sandbox
        self.extension = widgets[0] if widgets[0]['type'] == 'extension' else None
        self.grants = tuple(kind for kind, permission in CAPABILITIES.items()
                            if self.extension and permission in self.extension['permissions'])

    def state(self):
        return dict(status=self.status, pid=self.process.pid if self.process else None,
                    restarts=self.restarts, last_failure=self.failure)

    def start(self, now_ns):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with child:
            try:
                parent.setblocking(False)
                self.process = self.spawn(child)
            except BaseException:
                parent.close()
                raise
        self.channel = parent
        self.started_ns = now_ns
        self.published_ns = self.request_ns = 0
        self.status = 'starting'

    def spawn(self, channel):
        if self.extension:
            from widget_sandbox import spawn
            return spawn(self.sandbox, self.extension['source'], channel)
        return subprocess.Popen(
            [sys.executable, '-IBS', str(Path(__file__).resolve()),
             *(widget['type'] for widget in self.widgets)],
            cwd='/', env={'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
            stdout=channel, stderr=subprocess.DEVNULL, start_new_session=True,
        )

    def stop_provider(self):
        self.rows = []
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
        limit = MAX_EXTENSION_FRAME if self.extension else MAX_FRAME
        try:
            packet = self.channel.recv(limit + 1)
        except BlockingIOError:
            if now_ns - (self.published_ns or self.started_ns) >= STALE_NS:
                self.fail('no_snapshot')
            elif self.extension and not self.request_ns and now_ns - self.published_ns >= 1_000_000_000:
                self.send_context(now_ns)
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
        if self.extension and not self.request_ns:
            self.fail('unexpected_snapshot')
            return
        try:
            if len(packet) > limit:
                raise ValueError('Invalid values')
            values = self.decode(packet)
        except (ValueError, RecursionError):
            self.fail('invalid_snapshot')
            return
        self.rows = [dict(id=widget['id'], type=widget['type'], label=widget['label'], value=value)
                     for widget, value in zip(self.widgets, values)]
        self.published_ns = now_ns
        self.request_ns = 0
        self.status = 'running'

    def decode(self, packet):
        values = json.loads(packet)
        if self.extension:
            if not isinstance(values, str) or not 1 <= len(values) <= 40 or not values.isprintable():
                raise ValueError('Extension values must be short printable text')
            return [values]
        if (not isinstance(values, list) or len(values) != len(self.widgets)
                or any(type(value) is not int or not 0 <= value <= MAX_VALUE for value in values)):
            raise ValueError('Invalid values')
        return values

    def send_context(self, now_ns):
        try:
            self.channel.send(json.dumps(readings(self.grants)).encode('ascii'))
        except OSError:
            self.fail('channel_closed')
            return
        self.request_ns = now_ns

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


class WidgetHost:
    """Publish a stable display order while isolating each extension's lifecycle."""

    def __init__(self, runtime, widgets, *, sandbox=None):
        self.path = runtime / SNAPSHOT_NAME
        self.pending_path = self.path.with_suffix('.tmp')
        self.ids = [row['id'] for row in widgets]
        self.sandbox = sandbox
        builtins = [row for row in widgets if row['type'] != 'extension']
        self.builtins = WidgetProvider(builtins) if builtins else None
        self.extensions = {}
        self.published = ()
        self.set_extensions([row for row in widgets if row['type'] == 'extension'])

    @property
    def providers(self):
        builtins = [self.builtins] if self.builtins else []
        return builtins + list(self.extensions.values())

    def set_extensions(self, rows):
        previous = self.extensions.copy()
        updated = {}
        for row in rows:
            identifier = row['id']
            provider = previous.pop(identifier, None)
            if provider is None or provider.widgets != [row]:
                if provider:
                    provider.close()
                provider = WidgetProvider([row], sandbox=self.sandbox)
            updated[identifier] = provider
        for provider in previous.values():
            provider.close()
        self.extensions = updated

    def state(self):
        state = self.builtins.state() if self.builtins else {'status': 'disabled'}
        if self.extensions:
            state['extensions'] = {identifier: provider.state() for identifier, provider in self.extensions.items()}
        return state

    def clear(self):
        for path in (self.path, self.pending_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # The Shell also expires old data independently.
                pass

    def poll(self, now_ns):
        for provider in self.providers:
            provider.poll(now_ns)
        signature = tuple(provider.published_ns if provider.rows else None for provider in self.providers)
        if signature == self.published:
            return
        self.published = signature
        rows = {row['id']: row for provider in self.providers for row in provider.rows}
        if not rows:
            self.clear()
            return
        try:
            with self.pending_path.open('w', encoding='utf-8') as target:
                ordered = [rows[identifier] for identifier in self.ids if identifier in rows]
                json.dump(dict(received_ns=now_ns, rows=ordered), target, ensure_ascii=False)
            self.pending_path.replace(self.path)
        except OSError:
            self.clear()
            for provider in self.providers:
                provider.fail('snapshot_unavailable', retry=False)

    def close(self):
        for provider in self.providers:
            provider.close()
        self.clear()


def run_provider(kinds):
    if not 1 <= len(kinds) <= 4 or any(kind not in CAPABILITIES for kind in kinds):
        return 2
    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (3, 3))
    while True:
        values = readings(kinds)
        data = json.dumps([values[kind] for kind in kinds]).encode('ascii')
        try:
            os.write(1, data)
        except BrokenPipeError:
            return 0
        time.sleep(1)


if __name__ == '__main__':
    sys.exit(run_provider(sys.argv[1:]))
