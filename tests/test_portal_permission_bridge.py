from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from document_restrictions import Restrictions
from portal_permission_bridge import Bridge, DOCUMENTS, ERROR, Message, MessageType, PATH, STORE, Variant, WRITE


OWNER = ':1.21'
SENDER = ':1.42'


def export(document='new', *, sender=SENDER, create=True, grants=None):
    return Message(sender=sender, serial=1, path=PATH, interface=STORE, member='Set', signature=WRITE['Set'],
                   body=['documents', create, document, grants or {}, Variant('s', 'entry')])


def error(name, sender=OWNER):
    return Message(message_type=MessageType.ERROR, sender=sender, error_name=ERROR+name, reply_serial=1)


def success(signature='', body=None, sender=OWNER):
    return Message(message_type=MessageType.METHOD_RETURN, sender=sender, reply_serial=1,
                   signature=signature, body=body or [])


class ExportRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SimpleNamespace(call=AsyncMock())
        self.store = SimpleNamespace(call=AsyncMock())
        self.bridge = Bridge(self.session, self.store, Mock(), OWNER, None, None)

    async def test_only_an_empty_create_can_be_a_new_export(self):
        for request in (export(create=False), export(grants={'app': ['read']})):
            self.assertFalse(await self.bridge.is_new_export(OWNER, request))
        self.store.call.assert_not_awaited()

    async def test_lookup_must_confirm_absence_without_a_snapshot(self):
        for reply in (error('Failed'), error('NotFound', ':1.22'), error('NotAllowed'),
                      success('a{sas}v', [{}, Variant('s', 'entry')])):
            self.store.call.return_value = reply
            self.assertFalse(await self.bridge.is_new_export(OWNER, export()))
        self.store.call.return_value = error('NotFound')
        self.assertTrue(await self.bridge.is_new_export(OWNER, export()))

    async def test_snapshot_protects_prior_entries_and_a_failed_deletion(self):
        self.store.call.return_value = success('as', [['old']])
        await self.bridge.remember_documents(OWNER, SENDER, 'deleted')
        self.store.call.return_value = error('Failed')
        self.assertTrue(await self.bridge.is_new_export(OWNER, export()))
        self.assertFalse(await self.bridge.is_new_export(OWNER, export(sender=':1.43')))
        for reply in (error('Failed'), error('NotFound')):
            self.store.call.return_value = reply
            for document in ('old', 'deleted'):
                self.assertFalse(await self.bridge.is_new_export(OWNER, export(document)))
        self.store.call.return_value = success('a{sas}v', [{}, Variant('s', 'entry')])
        self.assertFalse(await self.bridge.is_new_export(OWNER, export()))

    async def test_bad_or_unavailable_list_discards_the_old_snapshot(self):
        for reply in (success('as', [[]], ':1.22'), success('s', ['old']), error('Failed'), TimeoutError()):
            self.bridge.recovery_documents = SENDER, frozenset()
            self.store.call.side_effect = [reply, error('Failed')]
            await self.bridge.remember_documents(OWNER, SENDER, 'deleted')
            self.assertFalse(await self.bridge.is_new_export(OWNER, export()))

    async def test_only_the_original_worker_can_confirm_failure(self):
        for reply in (error('NotAllowed'), error('Failed', ':1.22'), success()):
            self.bridge.recovery_documents = SENDER, frozenset({'old'})
            self.store.call.side_effect = [error('NotFound'), reply]
            await self.bridge.upstream(export(), document_write=True)
            self.session.call.assert_not_awaited()
        self.assertIsNone(self.bridge.recovery_documents)

    async def test_failed_export_targets_the_same_documents_connection(self):
        self.bridge.document_writer = AsyncMock(return_value=True)
        self.store.call.side_effect = [error('NotFound'), error('Failed')]
        self.session.call.return_value = success(sender=SENDER)
        result = await self.bridge.forward(export())
        self.bridge.document_writer.assert_awaited_once_with(SENDER)
        self.assertEqual(result.error_name, ERROR+'Failed')
        self.session.call.assert_awaited_once()
        call, = self.session.call.await_args.args
        self.assertEqual((call.destination, call.interface, call.member, call.body),
                         (SENDER, DOCUMENTS, 'Delete', ['new']))

    async def test_a_change_for_a_different_id_does_not_remove_an_export(self):
        async def respond(request):
            if request.member == 'Lookup':
                return error('NotFound')
            if request.member == 'List':
                return success('as', [['other']])
            self.bridge.document_change = ['documents', 'other', False, Variant('s', 'entry'), {}]
            return error('Failed')

        self.store.call.side_effect = respond
        await self.bridge.upstream(export(), document_write=True)
        self.session.call.assert_not_awaited()
        self.bridge.worker.kill.assert_called_once()


class RestrictionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = Bridge(SimpleNamespace(call=AsyncMock()), Mock(), Mock(), OWNER, None, None)
        self.bridge.document_writer = AsyncMock(return_value=True)
        self.bridge.stored_document = AsyncMock(return_value=success(
            'a{sas}v', [{'app': ['read', 'write']}, Variant('s', 'entry')]))
        self.bridge.upstream = AsyncMock(return_value=success())
        self.request = Message(sender=SENDER, serial=1, path=PATH, interface=STORE, member='SetPermission',
                               signature=WRITE['SetPermission'], body=['documents', False, 'doc', 'app', ['read']])

    async def test_owner_change_before_commit(self):
        self.bridge.document_writer.side_effect = [True, False]
        self.bridge.session.call.return_value = success('aya{sas}', [b'path', {'app': ['read']}], SENDER)
        self.assertFalse(await self.bridge.retry_restriction('doc', 'app', self.request))
        self.bridge.upstream.assert_not_awaited()

    async def test_repeated_recovery_and_failed_upgrade_never_add_access(self):
        for permissions in (['read'], []):
            self.bridge.stored_document.return_value = success(
                'a{sas}v', [{'app': permissions}, Variant('s', 'entry')])
            self.assertTrue(await self.bridge.retry_restriction('doc', 'app', self.request))
        self.bridge.upstream.assert_not_awaited()

    async def test_live_regrant_prevents_stale_downgrade(self):
        self.bridge.session.call.return_value = success('aya{sas}', [b'path', {'app': ['read', 'write']}], SENDER)
        self.assertTrue(await self.bridge.retry_restriction('doc', 'app', self.request))
        self.bridge.upstream.assert_not_awaited()

    async def test_later_grant_supersedes_only_matching_application(self):
        self.bridge.queue_restriction(('doc', 'app'), self.request)
        self.bridge.queue_restriction(('doc', 'other'), self.request)
        grant = Message(sender=SENDER, serial=2, path=PATH, interface=STORE, member='SetPermission',
                        signature=WRITE['SetPermission'], body=['documents', False, 'doc', 'app', ['read', 'write']])
        await self.bridge.write_document(grant)
        self.assertEqual(list(self.bridge.restrictions), [('doc', 'other')])


class LogoutRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)/'record'
        journal = Restrictions(self.path)
        self.grants = {'app': ['write', 'read']}
        self.value = Variant('s', 'private-path')
        journal.observe('doc', self.grants, self.value)
        journal.restrict('doc', 'app', ['read'])
        self.assertNotIn('private-path', self.path.read_text())
        self.store = SimpleNamespace(call=AsyncMock())
        self.bridge = Bridge(None, self.store, Mock(), OWNER, None, None, Restrictions(self.path))

    async def test_other_app_keeps_new_grant(self):
        grants = dict(self.grants, other=['read'])
        self.store.call.side_effect = [success('a{sas}v', [grants, self.value]), success()]
        await self.bridge.restore_restrictions()
        self.assertEqual(self.store.call.call_args.args[0].body, ['documents', False, 'doc', 'app', ['read']])
        self.assertFalse(self.path.exists())

    async def test_replaced_export_or_changed_rights_skip_write(self):
        record = self.path.read_bytes()
        for grants, value in [(self.grants, Variant('s', 'new')),
                              ({'app': ['read', 'write', 'delete']}, self.value)]:
            self.store.call.return_value = success('a{sas}v', [grants, value])
            await self.bridge.restore_restrictions()
            self.store.call.assert_awaited_once()
            self.assertFalse(self.path.exists())
            self.store.call.reset_mock()
            self.path.touch(mode=0o600)
            self.path.write_bytes(record)
            self.bridge.journal = Restrictions(self.path)

    async def test_failure_preserves_record_for_retry(self):
        self.store.call.side_effect = [success('a{sas}v', [self.grants, self.value]), error('Failed')]
        with self.assertRaises(RuntimeError):
            await self.bridge.restore_restrictions()
        self.assertTrue(Restrictions(self.path).pending)

    async def test_invalid_target_cannot_add_rights(self):
        self.bridge.journal.pending['doc', 'app'][1].append('delete')
        self.store.call.return_value = success('a{sas}v', [self.grants, self.value])
        with self.assertRaises(ValueError):
            await self.bridge.restore_restrictions()
        self.store.call.assert_awaited_once()
