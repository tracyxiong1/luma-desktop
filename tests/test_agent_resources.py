"""Scope and concurrency of the session-owned browser service."""
import asyncio
import json
from pathlib import Path
import socket
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from agent_resources import Grants, Unavailable, navigation_url, validate
    from agent_browser import Browser, Tab, public_url

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'remote'),
                                str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from browser_bridge import BrowserBridge, OwnerError


class BridgeTests(unittest.TestCase):
    def setUp(self):
        gateway, self.service = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.bridge = BrowserBridge(gateway.detach())
        self.addCleanup(self.bridge.channel.close)
        self.addCleanup(self.service.close)
        lease = SimpleNamespace(owner_generation=2, lease_generation=1)
        self.connection = SimpleNamespace(viewer='host', stop=threading.Event(), lease=lease, browser_lease='private')
        self.connection.expired = Mock(return_value=False)
        self.server = SimpleNamespace(state_lock=threading.Lock(), connection=self.connection, input_owner=Mock(),
                                      activity=Mock(),
                                      room=SimpleNamespace(controller='host', assistance=None, handoff=None))
        self.body = dict(lease='private', browser=dict(action='browser.tabs'))

    def test_only_successful_controller_writes_refresh_idle(self):
        self.server.input_owner.video_state.return_value = (3, 1)
        def respond(channel, segments, fds):
            with socket.fromfd(fds[0], socket.AF_UNIX, socket.SOCK_SEQPACKET) as reply:
                reply.send(b'{"error":"refused"}' if b'browser.close' in segments[0] else b'{}')
            return len(segments[0])

        with patch.object(socket, 'send_fds', side_effect=respond):
            self.bridge.request(self.server, self.body)
            self.bridge.request(self.server, dict(worker='a'*64, browser=dict(action='browser.navigate')))
            self.bridge.request(self.server, dict(lease='private', browser=dict(action='browser.close')))
            self.server.activity.assert_not_called()
            self.bridge.request(self.server, dict(lease='private', browser=dict(action='browser.open')))
            self.server.activity.assert_called_once_with(self.connection)
            self.connection.expired.return_value = True
            with self.assertRaisesRegex(OwnerError, 'stale_connection'):
                self.bridge.request(self.server, self.body)

    def test_handoff_during_authorization_does_not_reach_browser(self):
        def change(_):
            self.server.room.handoff = object()
            return 1, 1

        self.server.input_owner.video_state.side_effect = change
        with self.assertRaisesRegex(OwnerError, 'stale_connection'):
            self.bridge.request(self.server, self.body)
        self.service.setblocking(False)
        with self.assertRaises(BlockingIOError):
            self.service.recv(1)

    def test_response_is_discarded_if_the_lock_generation_changes(self):
        self.server.input_owner.video_state.side_effect = [(3, 1), (4, 1)]
        with patch.object(socket, 'send_fds') as send:
            def respond(channel, segments, fds):
                self.assertNotIn(b'private', segments[0])
                with socket.fromfd(fds[0], socket.AF_UNIX, socket.SOCK_SEQPACKET) as reply:
                    reply.send(b'{"tabs":[]}')
                return len(segments[0])
            send.side_effect = respond
            with self.assertRaisesRegex(OwnerError, 'stale_connection'):
                self.bridge.request(self.server, self.body)
            send.assert_called_once()

    def test_mismatched_lease_or_mixed_roles_do_not_use_the_active_connection(self):
        for body in (self.body | dict(lease='old'), self.body | dict(worker='b'*64)):
            with self.assertRaises(OwnerError):
                self.bridge.request(self.server, body)
        self.server.input_owner.video_state.assert_not_called()


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.time = 0
        self.book = Grants(lambda: self.time)

    def grant(self, worker, tab, context, access):
        key = self.book.request(worker, worker)['request']
        self.book.owner_action('worker.allow', dict(request=key, access=access, tab=tab, ttl=5), context)
        return key

    def test_same_context_shares_a_write_fence_even_across_tabs(self):
        key = self.grant('one', 'a', 'context', 'write')
        with self.assertRaisesRegex(Unavailable, 'resource_busy'):
            self.grant('two', 'b', 'context', 'read')
        with self.assertRaisesRegex(Unavailable, 'scope_denied'):
            self.book.authorize('one', 'browser.read', 'b', 'context')
        with self.assertRaisesRegex(Unavailable, 'resource_busy'):
            self.book.authorize(None, 'browser.close', 'b', 'context')
        with self.book.use('one', 'browser.navigate', 'a', 'context'):
            with self.assertRaisesRegex(Unavailable, 'resource_busy'):
                with self.book.use(None, 'browser.read', 'b', 'context'):
                    self.fail('read crossed a concurrent write')
            self.book.owner_action('worker.revoke', dict(request=key))
            with self.assertRaisesRegex(Unavailable, 'resource_busy'):
                self.grant('three', 'a', 'context', 'write')
        self.book.authorize(None, 'browser.close', 'b', 'context')

    def test_multiple_readers_can_neither_navigate_nor_see_other_tabs(self):
        self.grant('one', 'a', 'context', 'read')
        self.grant('two', 'a', 'context', 'read')
        with self.book.use('one', 'browser.read', 'a', 'context'):
            with self.book.use('two', 'browser.find', 'a', 'context'):
                self.assertEqual(self.book.reading, {'context': 2})
        with self.assertRaisesRegex(Unavailable, 'scope_denied'):
            self.book.authorize('one', 'browser.navigate', 'a', 'context')
        self.assertNotIn('credential', json.dumps(self.book.request('credential', 'public')))
        self.assertNotIn('credential', json.dumps(self.book.owner_action('workers.list', {})))
        self.time = 5
        for worker in ('one', 'two'):
            with self.assertRaisesRegex(Unavailable, 'grant_unavailable'):
                self.book.require(worker)

    def test_pausing_is_local_and_close_retires_the_grant(self):
        key = self.grant('one', 'a', 'first', 'write')
        self.grant('two', 'b', 'second', 'write')
        self.book.worker_action('one', 'worker.pause', dict(reason='approval'))
        with self.assertRaisesRegex(Unavailable, 'scope_denied'):
            self.book.authorize('one', 'browser.read', 'a', 'first')
        self.book.authorize('two', 'browser.navigate', 'b', 'second')
        self.book.owner_action('worker.continue', dict(request=key))
        self.book.authorize('one', 'browser.navigate', 'a', 'first')
        self.book.forget('a')
        with self.assertRaisesRegex(Unavailable, 'grant_unavailable'):
            self.book.require('one')

    def test_no_script_or_private_url_surface(self):
        for invalid in ('javascript:alert(1)', 'file:///etc/hosts', 'chrome://settings', 'blob:null',
                        'https://a:b@example.org/', 'http://example.org\n', 'https://x\\bad',
                        'https://x:99999', 'data:text/plain,hello', 'https:///empty', True):
            with self.assertRaisesRegex(Unavailable, 'invalid_url'):
                navigation_url(invalid)
        self.assertEqual(public_url('https://site.test/p?private#secret'), 'https://site.test/p')
        self.assertIsNone(public_url('file:///private'))
        for req in [dict(action='browser.open', url='about:blank', extra=1),
                    dict(action='browser.evaluate', script='code'), dict(action='browser.read', tab=None),
                    dict(action='worker.allow', request='a'*24, tab='b'*24, ref='c'*24, access='read', ttl=True)]:
            with self.assertRaises(Unavailable):
                validate(req, None)


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = Browser(None, '')
        self.page = Mock(url='http://site.test/')
        self.page.is_closed.return_value = False
        self.tab = Tab('1'*24, '2'*24, 'ctx', self.page)
        self.service.tabs[self.tab.id] = self.tab
        self.scope = ['first', 1, 1, 1]
        self.service.scope = self.scope
        self.check = AsyncMock()
        self.args = dict(tab=self.tab.id, ref=self.tab.ref)

    async def send(self, action, worker=None, **data):
        return await self.service.execute(self.scope, worker, dict(action=action, **data), self.check)

    async def test_stale_document_after_a_navigation_never_returns_text(self):
        async def change(*_):
            self.tab.advance(self.page.main_frame)
            return dict(text='changed')
        self.page.evaluate = change
        with self.assertRaisesRegex(Unavailable, 'stale_tab'):
            await self.send('browser.read', **self.args)

    async def test_last_page_retires_the_context_once(self):
        self.page.context.close = AsyncMock()
        sibling = Tab('3'*24, '4'*24, self.tab.context, self.page)
        self.service.tabs[sibling.id] = sibling
        self.service.closed(sibling)
        self.assertFalse(self.service.retiring)
        self.service.closed(self.tab)
        self.service.closed(self.tab)
        await asyncio.gather(*self.service.retiring)
        self.page.context.close.assert_awaited_once()

    async def test_no_navigation_is_not_reported_as_observed(self):
        self.page.go_forward = AsyncMock(return_value=None)
        with self.assertRaisesRegex(Unavailable, 'no_history'):
            await self.send('browser.forward', **self.args)

    async def test_revocation_while_reading_discards_the_pending_result(self):
        key = (await self.send('worker.request', 'worker', label='reader'))['request']
        await self.send('worker.allow', request=key, ttl=30, access='read', **self.args)
        start, finish = asyncio.Event(), asyncio.Event()

        async def slow(*_):
            start.set()
            await finish.wait()
            return dict(text='private')

        self.page.evaluate = slow
        task = asyncio.create_task(self.send('browser.read', 'worker', **self.args))
        await asyncio.wait_for(start.wait(), 2)
        await self.send('worker.revoke', request=key)
        finish.set()
        with self.assertRaisesRegex(Unavailable, 'grant_unavailable'):
            await task
        self.assertFalse(self.service.grants.reading)

    async def test_scope_change_invalidates_both_grant_and_reference(self):
        key = (await self.send('worker.request', 'worker', label='writer'))['request']
        await self.send('worker.allow', request=key, ttl=30, access='write', **self.args)
        self.scope = ['new', 1, 2, 1]
        with self.assertRaisesRegex(Unavailable, 'grant_unavailable'):
            await self.send('browser.tabs', 'worker')
        with self.assertRaisesRegex(Unavailable, 'stale_tab'):
            await self.send('browser.navigate', url='about:blank', **self.args)
        self.page.goto.assert_not_called()
