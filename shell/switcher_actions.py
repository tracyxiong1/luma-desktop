"""Capture exact switcher selections before queued QML callbacks can change them."""
from dataclasses import asdict, dataclass, replace
import time
import uuid

from actions import (ActionError, DockAction, identity_string, canonical_u64,
                     PENDING_LIMIT, PENDING_TTL, U64_MAX)


def selection(state):
    if not state.get('active'):
        raise ActionError('switcher_unavailable')
    generation = identity_string(state.get('generation'))
    entry = identity_string(state.get('selected'))
    selected = next((row for row in state.get('entries', [])
                     if identity_string(row.get('id')) == entry), {})
    window = identity_string(selected.get('window'))
    if not generation or not entry or not window:
        raise ActionError('switcher_selection_unavailable')
    return generation, entry, window


def confirmation_selection(state):
    target = selection(state)
    revision = identity_string(state.get('selection_revision'))
    if not revision or revision == str(U64_MAX):
        raise ActionError('switcher_selection_unavailable')
    return (*target, revision)


@dataclass(frozen=True)
class SwitcherConfirmation(DockAction):
    switcher_generation: str = ''
    entry: str = ''
    selection_revision: str = ''

    def message(self):
        value = super().message()
        value['action'] = dict(type='confirm_switcher', generation=self.switcher_generation,
                               entry=self.entry, window=self.application,
                               selection_revision=self.selection_revision)
        return value


class SwitcherConfirmations:
    def __init__(self, registration):
        self.registration = registration
        self.pending = {}

    def begin(self, state, receipt):
        self.pending = {key: value for key, value in self.pending.items()
                        if key in self.registration.presses}
        captured = confirmation_selection(state)
        handle = self.registration.begin(captured[2], receipt)
        self.pending[handle] = captured
        return handle

    def cancel(self, handle):
        self.pending.pop(handle, None)
        self.registration.cancel(handle)

    def finish(self, handle, state, receipt):
        captured = self.pending.pop(handle, None)
        if captured is None:
            raise ActionError('press_unavailable')
        try:
            if captured != confirmation_selection(state):
                raise ActionError('switcher_selection_changed')
            base = self.registration.finish(handle, receipt)
        except ActionError:
            self.registration.cancel(handle)
            raise
        generation, entry, _, revision = captured
        return SwitcherConfirmation(**asdict(base), switcher_generation=generation, entry=entry,
                                    selection_revision=revision)

    def accessible(self, state):
        generation, entry, window, revision = confirmation_selection(state)
        base = self.registration.accessible(window)
        return SwitcherConfirmation(**asdict(base), switcher_generation=generation, entry=entry,
                                    selection_revision=revision)


@dataclass(frozen=True)
class PreviewAction:
    action_id: str
    epoch: str
    shell_generation: str
    operation: tuple
    actor: str
    started: float
    press: str = ''
    release: str = ''
    invocation: str = ''
    popup_context: str = ''

    def message(self):
        value = dict(command='shell_action', action_id=self.action_id, epoch=self.epoch,
                     shell_generation=self.shell_generation, actor=self.actor,
                     action=dict(self.operation))
        if self.popup_context:
            value['popup_context'] = self.popup_context
        if self.actor == 'input':
            value['trigger'] = dict(press=self.press, release=self.release)
        elif self.actor == 'pointer_menu_release':
            value['trigger'] = dict(release=self.release)
        else:
            value['invocation'] = self.invocation
        return value


def preview_operation(state, operation, mode, reverse):
    if operation == 'start':
        previous = state.get('generation')
        if state.get('active') or mode not in ('applications', 'windows'):
            raise ActionError('switcher_unavailable')
        generation = '0' if type(previous) is int and previous == 0 else identity_string(previous)
        if not generation:
            raise ActionError('switcher_generation_unavailable')
        return tuple(dict(type='start_switcher', previous_generation=generation, mode=mode).items())
    generation, entry, _ = selection(state)
    if operation == 'cycle':
        return tuple(dict(type='cycle_switcher', generation=generation, entry=entry,
                          reverse=reverse is True).items())
    if operation == 'cancel':
        return tuple(dict(type='cancel_switcher', generation=generation).items())
    raise ActionError('unsupported_switcher_operation')

def overview_operation(state, operation, revision, target=''):
    if operation not in ('previous', 'next', 'activate', 'cancel', 'create_workspace',
                         'switch_workspace', 'close_workspace', 'close_window', 'move_to_other_display'):
        raise ActionError('unsupported_overview_operation')
    if not canonical_u64(revision) or state.get('revision') != revision:
        raise ActionError('overview_changed')
    spec = dict(type='overview', operation=operation, revision=revision)
    if operation == 'create_workspace' and not state.get('can_create_workspace'):
        raise ActionError('workspace_unavailable')
    if operation == 'switch_workspace':
        if (not canonical_u64(target) or target == state.get('active_workspace')
                or target not in state.get('workspaces', ())):
            raise ActionError('workspace_unavailable')
        spec['workspace'] = target
    if operation == 'close_workspace':
        if (not state.get('can_close_workspace') or not canonical_u64(target)
                or target not in state.get('workspaces', ())):
            raise ActionError('workspace_unavailable')
        spec['workspace'] = target
    if operation == 'close_window':
        selected = state.get('selection') or {}
        if not canonical_u64(target) or selected.get('window') != target or not selected.get('can_close'):
            raise ActionError('close_unavailable')
        spec['window'] = target
    if operation == 'move_to_other_display':
        selected = state.get('selection') or {}
        if (state.get('keyboard_workspace') or not canonical_u64(target)
                or selected.get('window') != target or not selected.get('can_move_to_other_display')):
            raise ActionError('display_move_unavailable')
        spec['window'] = target
    return tuple(spec.items())


class PreviewActions:
    def __init__(self, registration, clock=None):
        self.registration = registration
        self.clock = clock or time.monotonic
        self.presses = {}
        self.inflight = {}
        self.last = None

    def disconnect(self):
        self.presses.clear()
        self.inflight.clear()

    def prune(self):
        now = self.clock()
        self.presses = {k: v for k, v in self.presses.items() if now < v.started + PENDING_TTL}

    def ready(self):
        self.prune()
        if not self.registration.epoch or not self.registration.generation:
            raise ActionError('shell_unavailable')
        if len(self.inflight) >= PENDING_LIMIT:
            raise ActionError('action_capacity')

    def reject(self, error):
        self.last = dict(event='local_rejection', reason=str(error), sent=False)

    def begin(self, state, operation, mode, reverse, receipt):
        return self.begin_operation(preview_operation(state, operation, mode, reverse), receipt)

    def begin_operation(self, spec, receipt):
        self.ready()
        if not canonical_u64(receipt):
            raise ActionError('receipt_unavailable')
        if len(self.presses) >= PENDING_LIMIT:
            raise ActionError('action_capacity')
        handle = uuid.uuid4().hex
        self.presses[handle] = PreviewAction(handle, self.registration.epoch,
            self.registration.generation, spec, 'input', self.clock(), press=receipt)
        return handle

    def cancel(self, handle):
        self.presses.pop(handle, None)

    def take_press(self, handle):
        self.prune()
        action = self.presses.pop(handle, None)
        if action is None:
            raise ActionError('press_unavailable')
        self.ready()
        if (action.epoch, action.shell_generation) != (self.registration.epoch, self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        return action

    @staticmethod
    def resolve_release(action, receipt):
        if not canonical_u64(receipt):
            raise ActionError('receipt_unavailable')
        return replace(action, release=receipt)

    def finish(self, handle, state, receipt):
        action = self.take_press(handle)
        spec = dict(action.operation)
        operation = {'start_switcher': 'start', 'cycle_switcher': 'cycle', 'cancel_switcher': 'cancel'}.get(spec['type'])
        if not operation or action.operation != preview_operation(state, operation, spec.get('mode', ''), spec.get('reverse', False)):
            raise ActionError('switcher_selection_changed')
        return self.resolve_release(action, receipt)

    def finish_overview(self, handle, state, receipt):
        action = self.take_press(handle)
        spec = dict(action.operation)
        overview_operation(state, spec.get('operation'), spec.get('revision'),
                           spec.get('workspace', spec.get('window', '')))
        return self.resolve_release(action, receipt)

    def accessible(self, state, operation, mode, reverse):
        return self.accessible_operation(preview_operation(state, operation, mode, reverse))

    def accessible_operation(self, spec):
        self.ready()
        if not self.registration.native_accessibility:
            raise ActionError('native_accessibility_unavailable')
        if self.registration.invocation == U64_MAX:
            raise ActionError('invocation_exhausted')
        self.registration.invocation += 1
        return PreviewAction(uuid.uuid4().hex, self.registration.epoch, self.registration.generation,
            spec, 'native_accessibility', self.clock(), invocation=str(self.registration.invocation))

    def submitted(self, request_id, action):
        self.ready()
        if (action.epoch, action.shell_generation) != (self.registration.epoch, self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        self.inflight[request_id] = action
        self.last = dict(event='submitted', action_id=action.action_id, action=dict(action.operation), actor=action.actor)

    def reply(self, request_id, message):
        action = self.inflight.pop(request_id, None)
        if action is None:
            return
        if message.get('epoch') != action.epoch or message.get('action_id') != action.action_id:
            raise ActionError('action_reply_mismatch')
        self.last = dict(event='reply', action_id=action.action_id, action=dict(action.operation), actor=action.actor,
            status=message.get('status'), reason=message.get('reason'), consumed=message.get('consumed'),
            replayed=message.get('replayed'), action_state=message.get('action_state'))

    def snapshot(self):
        self.prune()
        return dict(pending=len(self.presses), inflight=len(self.inflight), last=self.last)
