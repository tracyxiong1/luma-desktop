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

    def test_host_logout_keeps_an_in_progress_return_but_drops_the_reservation(self):
        self.room.joined('host/tab')
        self.room.reserve('guest/tab', delegate=True)
        self.room.closed()
        self.room.joined('guest/tab')
        # The host's tab leaves the preview just before the logout arrives.
        self.post('host/tab', 'stop')
        self.assertTrue(self.room.retiring())
        self.assertTrue(self.room.leave_login('host'))
        self.room.closed()
        self.assertFalse(self.room.reserved(THIRD))
        self.assertFalse(self.room.may_join('guest/tab', None, None, lock_pending=True))

    def test_host_logout_before_reclaim_does_not_grant_unsupervised_reconnect(self):
        self.room.joined('host/tab')
        self.room.reserve('guest/tab', delegate=True)
        self.room.closed()
        self.room.joined('guest/tab')
        self.assertTrue(self.room.leave_login('host'))
        self.room.closed()
        self.assertFalse(self.room.may_join('guest/tab', None, None, lock_pending=True))
        self.assertTrue(self.room.may_join('guest/tab', None, None))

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

    def test_annotations_only_on_live_preview_with_approved_participants(self):
        self.share()
        board = self.post(GUEST)['board']
        ink = dict(board=board, sequence=1, lines=[[0, 4, 8500, 10000]], spot=[8000, 2500])
        waiter = self.room.annotation_waiter(HOST, dict(board=board, sequence=0))
        self.assertFalse(self.post(THIRD, 'annotate', **ink)['accepted'])
        self.assertFalse(waiter.is_set())
        self.assertTrue(self.post(GUEST, 'annotate', **ink)['accepted'])
        self.assertTrue(waiter.is_set())
        self.assertFalse(self.post(GUEST, 'annotate', **ink)['accepted'])
        self.assertNotIn('lines', self.post(THIRD, 'annotations', board=board))
        self.assertEqual(self.post(GUEST, 'annotations', board=board)['lines'], [])
        self.assertEqual(self.post(HOST, 'annotations', board=board)['spot'], ink['spot'])
        self.clock += 2.1
        received = self.post(HOST, 'annotations', board=board)
        self.assertEqual(received['spot'], [])
        self.assertEqual(received['lines'], ink['lines'])
        self.assertEqual(self.room.controller, HOST)
        self.assertTrue(self.post(GUEST, 'annotate', board=board, sequence=2, lines=[], spot=[])['accepted'])
        self.assertEqual(self.post(HOST, 'annotations', board=board)['lines'], [])

    def test_human_assistance_wakes_pollers_and_retires_the_delegated_board(self):
        self.delegate()
        stream = self.post(GUEST)['stream']
        board = self.post(GUEST, 'frame', stream=stream, configuration=22, image='before')['board']
        ink = dict(board=board, sequence=1, lines=[[1, 2, 3, 4]], spot=[])
        self.assertTrue(self.post(GUEST, 'annotate', **ink)['accepted'])
        waiter = self.room.annotation_waiter(HOST, dict(board=board, sequence=1))
        self.assertFalse(waiter.is_set())
        event = self.begin_help(GUEST)
        self.assertTrue(waiter.is_set())
        self.assertIsNone(self.room.annotations)
        self.assertIsNone(self.room.frame)
        self.assertNotIn('lines', self.post(HOST, 'annotations', board=board))
        self.assist(HOST, event)
        self.assertFalse(self.post(GUEST, 'annotate', **ink).get('accepted'))
        self.assertNotIn('board', self.post(HOST))

    def test_both_pens_have_independent_sequences_and_a_clear_invalidates_in_flight_strokes(self):
        self.share()
        board = self.post(GUEST)['board']
        host = dict(board=board, sequence=1, lines=[[0, 0, 5000, 6000]], spot=[])
        guest = dict(board=board, sequence=1, lines=[[200, 300]], spot=[1000, 1000])
        self.assertIsNone(self.room.annotation_waiter(THIRD, dict(board=board, sequence=0)))
        waiter = self.room.annotation_waiter(GUEST, dict(board=board, sequence=0))
        self.assertTrue(self.post(GUEST, 'annotate', **guest)['accepted'])
        self.assertFalse(waiter.is_set())
        self.assertTrue(self.post(HOST, 'annotate', **host)['accepted'])
        self.assertTrue(waiter.is_set())
        self.assertEqual(self.post(HOST, 'annotations', board=board)['lines'], guest['lines'])
        self.assertEqual(self.post(GUEST, 'annotations', board=board)['lines'], host['lines'])
        waiters = [self.room.annotation_waiter(viewer, host) for viewer in (GUEST, HOST)]
        self.assertFalse(self.post(THIRD, 'clear-annotations', board=board)['accepted'])
        self.assertTrue(all(not event.is_set() for event in waiters))
        cleared = self.post(HOST, 'clear-annotations', board=board)
        self.assertTrue(all(event.is_set() for event in waiters))
        self.assertNotEqual(cleared['board'], board)
        for viewer in (HOST, GUEST):
            self.assertFalse(self.post(viewer, 'annotate', **dict(guest, sequence=2))['accepted'])
            self.assertEqual(self.post(viewer, 'annotations', board=cleared['board'])['lines'], [])
        self.assertTrue(self.post(GUEST, 'clear-annotations', board=cleared['board'])['accepted'])
        self.assertEqual(self.room.controller, HOST)

    def test_ink_is_bounded_and_dropped_when_its_context_changes(self):
        for change in ('stop', 'lock', 'expired', 'layout', 'foreground', 'handoff'):
            with self.subTest(change=change):
                self.room.joined(HOST)
                self.share()
                board = self.post(GUEST)['board']
                mark = dict(board=board, sequence=1, lines=[[200, 320]], spot=[])
                for bad in ([[]], [[True, 1]], [[4]], [[2, -1]], [[1, 10001]], [[0, 1]*1025], [[0, 1]]*17):
                    self.assertFalse(self.post(GUEST, 'annotate', **dict(mark, lines=bad))['accepted'])
                self.assertTrue(self.post(GUEST, 'annotate', **mark)['accepted'])
                waiter = self.room.annotation_waiter(HOST, mark)
                if change == 'stop':
                    self.post(HOST, 'stop')
                elif change == 'lock':
                    self.post(GUEST, output=(4, 22, None))
                elif change == 'expired':
                    self.clock += FRAME_SECONDS + 1
                    self.room.expire()
                elif change == 'layout':
                    self.post(HOST, output=(3, 23, None))
                elif change == 'foreground':
                    self.post(HOST, output=(3, 22, {'id': 5}))
                else:
                    self.allow('control')
                self.assertTrue(waiter.is_set())
                self.assertNotIn('lines', self.post(HOST, 'annotations', board=board))
                self.assertFalse(self.post(GUEST, 'annotate', **dict(mark, sequence=2)).get('accepted'))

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
                self.assertFalse(self.room.may_join(GUEST, None, None, lock_pending=True))
                self.room.joined(HOST)

    def test_only_controller_or_reserved_recipient_may_reconnect_before_lock(self):
        self.share()
        self.room.closed()
        for viewer in (GUEST, THIRD, ''):
            self.assertTrue(self.room.reserved(viewer, lock_pending=True))
            self.assertFalse(self.room.may_join(viewer, None, None, lock_pending=True))
            self.assertEqual(self.room.idle(viewer, True, lock_pending=True)['role'], 'waiting')
            self.assertTrue(self.room.may_join(viewer, None, None))
        self.assertTrue(self.room.may_join(HOST, None, None, lock_pending=True))
        self.room.joined(HOST)
        self.allow('control')
        self.room.closed()
        self.assertFalse(self.room.may_join(HOST, None, None, lock_pending=True))
        self.assertTrue(self.room.may_join(GUEST, None, None, lock_pending=True))
        self.room.joined(GUEST)
        self.room.closed(granted=False)
        self.clock += HANDOFF_SECONDS + 1
        self.assertFalse(self.room.may_join(GUEST, None, None, lock_pending=True))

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
