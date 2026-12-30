"""The gateway brokers admission, never creates a second input lease."""
import unittest

from remote.collaboration import (
    Collaboration, FRAME_SECONDS, HANDOFF_SECONDS, PRESENCE_SECONDS, REQUEST_SECONDS,
)


HOST, GUEST, THIRD = 'host', 'guest', 'third'
OUTPUT = (3, 22, {'id': 4, 'desktop': 'org.luma.Notes.desktop'})


class CollaborationTest(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.room = Collaboration(lambda: self.clock)
        self.room.joined(HOST)

    def post(self, actor, action='status', output=OUTPUT, **args):
        return self.room.update(actor, action, args, output)

    def invite(self, action='watch'):
        request = self.post(GUEST, action)
        self.assertEqual(request['pending'], action)
        owner = self.post(HOST)
        self.assertEqual(owner['number'], request['number'])
        self.assertNotIn('request', request)
        self.assertEqual(self.post(THIRD, action), dict(role='waiting', occupied=True))
        return owner['request']

    def allow(self, action='watch'):
        return self.post(HOST, 'allow', request=self.invite(action))

    def share(self):
        key = self.allow()['stream']
        published = self.post(HOST, 'frame', stream=key, configuration=22, image='one')
        return key, published['published']

    def delegate(self):
        self.assertEqual(self.allow('control')['role'], 'yielding')
        self.room.closed()
        self.assertTrue(self.room.reserved(HOST))
        self.assertTrue(self.room.reserved(THIRD))
        self.assertEqual(self.room.idle(GUEST, False)['role'], 'waiting')
        self.assertEqual(self.room.idle(GUEST, True)['role'], 'available')
        self.room.joined(GUEST)
        self.assertTrue(self.post(GUEST)['delegated'])
        self.assertTrue(self.post(HOST)['reclaim'])

    def begin_help(self, agent=HOST):
        return self.post(agent, 'help', lock=3, window=4, task='Confirm test', reason='decision')['event']

    def assist(self, human, event, **data):
        self.assertTrue(self.post(human, 'assist', event=event, **data)['reserved'])
        self.room.closed()
        self.assertTrue(self.room.idle(human, True)['reserved'])
        self.room.joined(human)
        result = self.post(human)
        self.assertEqual(result['assistance']['stage'], 'assisting')
        self.assertFalse(result.get('sharing'))
        self.assertIsNone(self.room.observer)

    def test_explicit_human_return_is_bound_to_original_viewer_event_and_lock(self):
        self.delegate()
        event = self.begin_help(GUEST)
        self.assertNotIn('assistance', self.post(THIRD))
        self.assertEqual(self.post(HOST)['assistance']['event'], event)
        self.assist(HOST, event)
        for action in ('watch', 'control', 'status'):
            self.assertNotIn('image', self.post(GUEST, action))
            self.assertIsNone(self.room.request)
        self.assertEqual(self.post(GUEST, 'resume', event=event)['waiting'], event)
        self.assertIn('error', self.post(HOST, 'finish', event='old'))
        self.assertFalse(self.post(THIRD, 'finish', event=event).get('reserved'))
        self.assertEqual(self.post(HOST, 'finish', event=event)['role'], 'yielding')
        self.room.closed()
        self.assertEqual(self.room.idle(GUEST, True)['resume'], event)
        self.assertFalse(self.room.may_join(GUEST, None, 3))
        self.assertFalse(self.room.may_join(THIRD, event, 3))
        self.assertFalse(self.room.may_join(GUEST, event, 4))
        self.assertTrue(self.room.may_join(GUEST, event, 3))
        self.room.joined(GUEST)
        self.assertTrue(self.post(HOST)['reclaim'])
        self.assertIsNone(self.room.assistance)
        self.post(HOST, 'reclaim')
        self.assertTrue(self.room.retiring())

    def test_only_the_local_pickup_ticket_can_claim_an_unpaired_request(self):
        event = self.begin_help()
        ticket = self.room.assistance.ticket
        for actor in (THIRD, GUEST):
            self.assertNotIn('assistance', self.post(actor))
            self.assertNotIn('reserved', self.post(actor, 'assist', event=event, ticket='wrong'))
        self.assertEqual(self.post(GUEST, ticket=ticket)['assistance']['event'], event)
        self.assist(GUEST, event, ticket=ticket)
        self.assertNotIn('assistance', self.post(THIRD, ticket=ticket))
        self.assertTrue(self.post(GUEST, 'cancel_help', event=event)['cancelled'])
        self.assertEqual(self.post(HOST, 'resume', event=event)['error'], 'assistance_ended')
        self.assertEqual(self.room.controller, GUEST)

    def test_a_late_cancellation_cannot_remove_a_different_return_offer(self):
        event = self.begin_help()
        self.assist(GUEST, event, ticket=self.room.assistance.ticket)
        self.post(GUEST, 'finish', event=event)
        self.assertEqual(self.room.transitioning(HOST), dict(role='waiting', waiting=event))
        self.assertEqual(self.room.transitioning(THIRD), dict(role='waiting'))
        self.room.closed()
        for action in ('cancel_help', 'resume'):
            result = self.room.idle(HOST, True, action, 'old')
            self.assertEqual(result['error'], 'assistance_changed')
        self.assertTrue(self.room.may_join(HOST, event, 3))
        self.assertTrue(self.room.idle(HOST, True, 'cancel_help', event)['cancelled'])
        self.assertFalse(self.room.may_join(HOST, event, 3))
        self.assertIsNone(self.room.controller)

    def test_human_wait_cannot_outlive_expired_offer_lock_or_agent(self):
        for cause in ('expired', 'locked', 'cancelled', 'closed'):
            with self.subTest(cause=cause):
                self.room = Collaboration(lambda: self.clock)
                self.room.joined(HOST)
                event = self.begin_help()
                self.assist(GUEST, event, ticket=self.room.assistance.ticket)
                if cause == 'locked':
                    self.post(GUEST, output=(4, 22, None))
                elif cause == 'closed':
                    self.room.closed()
                else:
                    self.post(GUEST, 'finish', event=event)
                    self.room.closed()
                    if cause == 'expired':
                        self.clock += HANDOFF_SECONDS + 1
                    else:
                        self.room.idle(GUEST, True, 'reclaim')
                self.assertFalse(self.room.may_join(HOST, event, 3))
                self.assertIsNone(self.room.assistance)

    def test_bad_help_never_repurposes_a_watch_invitation(self):
        for payload in [dict(window=5), dict(reason='unexpected'), dict(task='x' * 121),
                        dict(task='line\nbreak'), dict(task='\u202eevil'), dict(lock=2)]:
            args = dict(window=4, lock=3, task='test', reason='login')
            self.assertIn('error', self.post(HOST, 'help', **(args | payload)))
            self.assertIsNone(self.room.assistance)
        self.share()
        self.assertIn('error', self.post(HOST, 'help', window=4, lock=3, task='test', reason='login'))
        self.assertEqual(self.post(GUEST)['role'], 'watching')

    def test_no_stale_approvals(self):
        key = self.invite()
        self.post(GUEST, 'withdraw')
        self.invite('control')
        self.assertTrue(self.post(HOST, 'allow', request=key)['expired'])
        self.assertFalse(self.post(HOST)['sharing'])
        self.assertIsNone(self.room.handoff)
        for step in range(REQUEST_SECONDS // 5 + 1):
            self.clock = step * 5
            self.post(GUEST)
        self.clock += 1
        self.assertNotIn('request', self.post(HOST))
        self.assertNotIn('pending', self.post(GUEST))

    def test_freshness_and_unchanged_frames(self):
        stream, first = self.share()
        self.assertEqual(self.post(GUEST)['image'], 'one')
        self.assertNotIn('image', self.post(GUEST, hidden=True))
        self.assertNotIn('image', self.post(THIRD))
        self.assertNotIn('foreground', self.post(THIRD))
        self.clock = FRAME_SECONDS - 1
        repeated = self.post(HOST, 'frame', stream=stream, configuration=22, refresh=first)
        self.assertEqual(repeated['published'], first)
        self.clock += 2
        observed = self.post(GUEST, received=first)
        self.assertEqual(observed['frame'], first)
        self.assertNotIn('image', observed)
        self.clock += FRAME_SECONDS
        self.assertNotIn('frame', self.post(GUEST))
        self.assertIsNone(self.post(HOST, 'frame', stream=stream, configuration=22, refresh=first)['published'])

    def test_lock_layout_stop_and_replacement_reject_old_frames(self):
        stream, _ = self.share()
        self.assertNotIn('frame', self.post(GUEST, output=(3, 23, None)))
        self.post(HOST, 'stop')
        self.allow()
        self.post(HOST, 'frame', stream=stream, configuration=22, image='stale')
        self.assertNotIn('image', self.post(GUEST))
        self.assertEqual(self.post(GUEST, output=(4, 22, None))['role'], 'waiting')
        self.assertIsNone(self.room.observer)
        self.share()
        self.room.closed()
        self.room.joined(THIRD)
        self.assertFalse(self.post(THIRD)['sharing'])
        self.assertNotIn('image', self.post(GUEST))

    def test_guest_cancels_request_without_ending_authorized_preview(self):
        self.share()
        self.invite('control')
        self.assertEqual(self.post(GUEST, 'withdraw')['role'], 'watching')
        self.assertNotIn('request', self.post(HOST))
        self.assertEqual(self.post(GUEST)['image'], 'one')

    def test_reclaim_and_every_loss_of_supervision_retire_the_guest(self):
        for event in ('reclaim', 'stop', 'lock', 'absent'):
            with self.subTest(event=event):
                self.delegate()
                self.post(GUEST, 'stop')
                self.assertTrue(self.post(HOST)['reclaim'])
                self.assertNotIn('reclaim', self.post(THIRD, 'reclaim'))
                if event == 'lock':
                    self.post(GUEST, output=(4, 22, None))
                elif event == 'absent':
                    self.clock += PRESENCE_SECONDS + 1
                    self.room.expire()
                else:
                    self.post(HOST, event)
                self.assertTrue(self.room.retiring())
                self.room.closed()
                self.assertTrue(self.room.reserved(GUEST))
                self.assertEqual(self.room.idle(HOST, True)['role'], 'available')
                self.room.joined(HOST)
                self.assertFalse(self.post(HOST)['delegated'])

    def test_return_or_transport_loss_reserves_the_original_window(self):
        for voluntary in (True, False):
            with self.subTest(voluntary=voluntary):
                self.delegate()
                if voluntary:
                    self.assertEqual(self.post(GUEST, 'return')['role'], 'yielding')
                self.room.closed()
                self.assertTrue(self.room.reserved(GUEST))
                self.assertFalse(self.room.reserved(HOST))
                self.clock += HANDOFF_SECONDS + 1
                self.assertFalse(self.room.reserved(THIRD))
                self.room.joined(HOST)

    def test_expired_offer_never_enables_sharing(self):
        self.allow('control')
        self.room.closed()
        self.clock += HANDOFF_SECONDS + 1
        self.assertFalse(self.room.reserved(GUEST))
        self.room.joined(GUEST)
        self.assertFalse(self.post(GUEST)['sharing'])
        self.assertEqual(self.post(HOST)['role'], 'waiting')

    def test_host_can_cancel_before_the_recipient_connects(self):
        self.allow('control')
        self.room.closed()
        self.assertTrue(self.room.idle(HOST, True)['offering'])
        self.assertEqual(self.room.idle(HOST, True, 'reclaim')['role'], 'available')
        self.assertTrue(self.room.reserved(GUEST))
        self.room.joined(HOST)
        self.assertFalse(self.post(HOST)['sharing'])
