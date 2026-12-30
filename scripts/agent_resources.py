"""Cooperative leases for a managed browser. One writer per browser context."""
from contextlib import contextmanager
from dataclasses import dataclass
import re
import secrets
import time
from urllib.parse import urlsplit

from collaboration_wait import Unavailable


TABS = {
    'browser.tabs': (), 'browser.open': ('url',), 'browser.navigate': ('tab', 'ref', 'url'),
    'browser.read': ('tab', 'ref'), 'browser.find': ('tab', 'ref', 'text'),
    'browser.activate': ('tab', 'ref'), 'browser.close': ('tab', 'ref'),
    'browser.reload': ('tab', 'ref'), 'browser.back': ('tab', 'ref'), 'browser.forward': ('tab', 'ref'),
}
READS = {'browser.read', 'browser.find', 'browser.tabs'}
WRITES = {'browser.navigate', 'browser.reload', 'browser.back', 'browser.forward'}
OWNER = {
    'workers.list': (), 'worker.allow': ('request', 'tab', 'ref', 'access', 'ttl'),
    'worker.revoke': ('request',), 'worker.continue': ('request',),
}
WORKER = {
    'worker.request': ('label',), 'worker.status': (), 'worker.release': (),
    'worker.pause': ('reason',),
}


def navigation_url(value):
    if value == 'about:blank':
        return value
    if (not isinstance(value, str) or len(value) > 4096 or '\\' in value or not value.isascii()
            or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise Unavailable('invalid_url')
    try:
        url = urlsplit(value)
        if (url.scheme in ('http', 'https') and url.hostname and url.username is None and url.password is None
                and (url.port is None or 0 < url.port <= 65535)):
            return value
    except ValueError:
        pass
    raise Unavailable('invalid_url')


def validate(data, worker):
    action = data.get('action')
    fields = TABS.get(action, (WORKER if worker else OWNER).get(action))
    if fields is None or worker and action in TABS and action not in READS | WRITES:
        raise Unavailable('action_unavailable')
    if action == 'browser.open' and 'tab' in data:
        fields = (*fields, 'tab', 'ref')
    if set(data) != {'action', *fields}:
        raise Unavailable('invalid_request')
    for key in fields:
        value = data[key]
        if key == 'ttl':
            if type(value) is not int or not 1 <= value <= 300:
                raise Unavailable('invalid_ttl')
        elif not isinstance(value, str):
            raise Unavailable('invalid_request')
        elif key == 'url':
            navigation_url(value)
        elif key == 'label' and not re.fullmatch('[a-zA-Z0-9_-]{1,48}', value):
            raise Unavailable('invalid_label')
        elif key == 'text' and not 1 <= len(value) <= 160:
            raise Unavailable('invalid_text')
        elif key == 'reason' and value not in ('approval', 'decision'):
            raise Unavailable('invalid_reason')
        elif key == 'access' and value not in ('read', 'write'):
            raise Unavailable('invalid_access')
        elif key in ('request', 'tab', 'ref') and not re.fullmatch(r'[a-f0-9]{24}', value):
            raise Unavailable('invalid_reference')
    return action


@dataclass
class Grant:
    request: str
    label: str
    until: float
    tab: str | None = None
    context: str | None = None
    access: str | None = None
    paused: str | None = None

    def describe(self, now):
        return dict(request=self.request, label=self.label, tab=self.tab, access=self.access,
                    expires_ms=max(0, int((self.until-now)*1000)), paused=self.paused)


class Grants:
    """All methods run on the browser event loop. Nothing awaits inside a state change."""
    def __init__(self, clock=time.monotonic):
        self.now = clock
        self.items = {}
        self.writing = set()
        self.reading = {}

    def expire(self):
        now = self.now()
        for key, grant in list(self.items.items()):
            if now >= grant.until:
                del self.items[key]

    def forget(self, tab):
        for key, grant in list(self.items.items()):
            if grant.tab == tab:
                del self.items[key]

    def require(self, worker):
        self.expire()
        if worker not in self.items:
            raise Unavailable('grant_unavailable')
        return self.items[worker]

    def request(self, worker, label):
        self.expire()
        if worker in self.items or len(self.items) >= 32:
            raise Unavailable('request_pending')
        grant = Grant(secrets.token_hex(12), label, self.now()+45)
        self.items[worker] = grant
        return grant.describe(self.now())

    def owner_action(self, action, data, context=None):
        self.expire()
        if action == 'workers.list':
            # A revoked operation may still be completing. Wait until its
            # context is quiet before the coordinator uses physical input.
            reserved = bool(self.writing or self.reading or any(g.tab for g in self.items.values()))
            return dict(workers=[g.describe(self.now()) for g in self.items.values()], input_reserved=reserved)
        key = next((k for k, g in self.items.items() if g.request == data['request']), None)
        grant = self.require(key)
        if action == 'worker.revoke':
            del self.items[key]
            return dict(revoked=True)
        if action == 'worker.continue':
            if not grant.paused:
                raise Unavailable('not_paused')
            grant.paused = None
            return grant.describe(self.now())
        if grant.tab or not context:
            raise Unavailable('request_changed')
        if context in self.writing or context in self.reading or any(
                g.context == context and (g.access == 'write' or data['access'] == 'write')
                for g in self.items.values()):
            raise Unavailable('resource_busy')
        grant.context, grant.tab, grant.access = context, data['tab'], data['access']
        grant.until = self.now()+data['ttl']
        return grant.describe(self.now())

    def worker_action(self, worker, action, data):
        if action == 'worker.request':
            return self.request(worker, data['label'])
        grant = self.require(worker)
        if action == 'worker.release':
            del self.items[worker]
            return dict(released=True)
        if action == 'worker.pause':
            if not grant.tab or grant.paused:
                raise Unavailable('action_unavailable')
            grant.paused = data['reason']
        return grant.describe(self.now())

    def authorize(self, worker, action, tab, context):
        self.expire()
        if worker:
            grant = self.require(worker)
            if (not grant.tab or grant.tab != tab or grant.context != context or grant.paused
                    or action not in READS and (grant.access != 'write' or action not in WRITES)):
                raise Unavailable('scope_denied')
        elif action not in READS and any(g.context == context for g in self.items.values()):
            raise Unavailable('resource_busy')

    @contextmanager
    def use(self, worker, action, tab, context):
        self.authorize(worker, action, tab, context)
        write = action not in READS
        if context in self.writing or write and context in self.reading:
            raise Unavailable('resource_busy')
        if write:
            self.writing.add(context)
        else:
            self.reading[context] = self.reading.get(context, 0) + 1
        try:
            yield
        finally:
            if write:
                self.writing.remove(context)
            else:
                self.reading[context] -= 1
                if not self.reading[context]:
                    del self.reading[context]
