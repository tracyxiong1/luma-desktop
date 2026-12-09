"""Bounded, immutable intents for the migrated Dock activation path only.

Receipts are opaque references. The compositor owns authorization, gesture
matching and consumption; this module never substitutes a newer receipt or
retries a request after a connection change.
"""
from dataclasses import dataclass
import re
import time
import uuid


U64_MAX = (1 << 64) - 1
PENDING_LIMIT = 64
PENDING_TTL = 30.0


def canonical_u64(value):
    return (isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) is not None
            and int(value) <= U64_MAX)


def identity_string(value):
    """Convert core JSON integers before they ever enter a QML number."""
    if type(value) is int and 0 < value <= U64_MAX:
        return str(value)
    return value if canonical_u64(value) else ''


class ActionError(ValueError):
    pass


@dataclass(frozen=True)
class DockPress:
    action_id: str
    epoch: str
    generation: str
    application: str
    receipt: str
    started: float
    window: str = ''
    open_trash: bool = False


@dataclass(frozen=True)
class DockAction:
    action_id: str
    epoch: str
    generation: str
    application: str
    actor: str
    press: str = ''
    release: str = ''
    invocation: str = ''
    window: str = ''
    open_trash: bool = False

    def message(self):
        if self.window:
            action = dict(type='open_dock_trash' if self.open_trash else 'restore_minimized_window', window=self.window)
        else:
            action = dict(type='activate_application', application=self.application)
        result = dict(command='shell_action', epoch=self.epoch,
                      action_id=self.action_id, shell_generation=self.generation,
                      actor=self.actor, action=action)
        if self.actor == 'input':
            result['trigger'] = dict(press=self.press, release=self.release)
        else:
            result['invocation'] = self.invocation
        return result


class DockActions:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.epoch = None
        self.generation = ''
        self.native_accessibility = False
        self.invocation = 0
        self.presses = {}
        self.inflight = {}
        self.last = None

    def register(self, epoch, generation, native_accessibility):
        generation = identity_string(generation)
        if not isinstance(epoch, str) or not epoch or not generation:
            raise ActionError('invalid_shell_registration')
        self.disconnect()
        self.epoch, self.generation = epoch, generation
        self.native_accessibility = native_accessibility is True

    def disconnect(self):
        self.presses.clear()
        self.inflight.clear()
        self.epoch, self.generation = None, ''
        self.native_accessibility = False
        # Keep the native invocation counter monotonic for the App lifetime.

    def prune(self):
        now = self.clock()
        self.presses = {key: press for key, press in self.presses.items()
                        if now < press.started + PENDING_TTL}

    def reject(self, reason):
        self.last = dict(event='local_rejection', reason=str(reason), sent=False)

    def _ready(self, application, window=''):
        if not self.epoch or not self.generation:
            raise ActionError('shell_unavailable')
        if bool(application) == bool(window) or not canonical_u64(window or application):
            raise ActionError('target_unavailable')
        if len(self.inflight) >= PENDING_LIMIT:
            raise ActionError('action_capacity')

    def begin(self, application, receipt, *, window='', open_trash=False):
        self.prune()
        self._ready(application, window)
        if not canonical_u64(receipt):
            raise ActionError('receipt_unavailable')
        if len(self.presses) >= PENDING_LIMIT:
            raise ActionError('action_capacity')
        handle = uuid.uuid4().hex
        self.presses[handle] = DockPress(handle, self.epoch, self.generation,
                                        application, receipt, self.clock(), window, open_trash)
        return handle

    def cancel(self, handle):
        self.presses.pop(handle, None)

    def finish(self, handle, release):
        self.prune()
        press = self.presses.pop(handle, None)
        if press is None:
            raise ActionError('press_unavailable')
        self._ready(press.application, press.window)
        if (press.epoch, press.generation) != (self.epoch, self.generation):
            raise ActionError('shell_generation_mismatch')
        if not canonical_u64(release):
            raise ActionError('receipt_unavailable')
        return DockAction(press.action_id, press.epoch, press.generation,
                          press.application, 'input', press.receipt, release, window=press.window,
                          open_trash=press.open_trash)

    def accessible(self, application, *, window='', open_trash=False):
        self._ready(application, window)
        if not self.native_accessibility:
            raise ActionError('native_accessibility_unavailable')
        if self.invocation == U64_MAX:
            raise ActionError('invocation_exhausted')
        self.invocation += 1
        return DockAction(uuid.uuid4().hex, self.epoch, self.generation,
                          application, 'native_accessibility', invocation=str(self.invocation), window=window,
                          open_trash=open_trash)

    def submitted(self, request_id, action):
        self._ready(action.application, action.window)
        if (action.epoch, action.generation) != (self.epoch, self.generation):
            raise ActionError('shell_generation_mismatch')
        self.inflight[request_id] = action
        self.last = dict(event='submitted', action_id=action.action_id,
                         actor=action.actor, application=action.application)
        if action.window:
            self.last['window'] = action.window

    def reply(self, request_id, message):
        action = self.inflight.pop(request_id, None)
        if action is None:
            return
        if message.get('epoch') != action.epoch or message.get('action_id') != action.action_id:
            raise ActionError('action_reply_mismatch')
        self.last = dict(event='reply', action_id=action.action_id, actor=action.actor,
                         application=action.application, status=message.get('status'),
                         action_state=message.get('action_state'), reason=message.get('reason'),
                         consumed=message.get('consumed'), replayed=message.get('replayed'))
        if action.window:
            self.last['window'] = action.window

    def snapshot(self):
        self.prune()
        return dict(pending=len(self.presses), inflight=len(self.inflight),
                    limit=PENDING_LIMIT, ttl_ms=int(PENDING_TTL * 1000),
                    shell_generation=self.generation,
                    native_accessibility=self.native_accessibility,
                    invocation=str(self.invocation), last=self.last)
