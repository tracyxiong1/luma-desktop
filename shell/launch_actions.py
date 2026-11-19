"""Immutable application intentions across prepare, core accept and commit.

Only the compositor spends original input and authorizes execution. Service
plans, local object identities and replies never supply replacement authority.
"""
from dataclasses import dataclass
import re
import json
import time
import uuid

from actions import ActionError, PENDING_LIMIT, PENDING_TTL, U64_MAX, canonical_u64


def hexadecimal(value, size):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(size) + '}', value) is not None


def desktop_identity(value):
    return (isinstance(value, str) and len(value.encode()) <= 256
            and re.fullmatch(r'[A-Za-z0-9._-]+\.desktop', value) is not None)


def instance_identity(value):
    return (isinstance(value, str) and len(value.encode()) <= 128
            and re.fullmatch(r'[A-Za-z0-9._-]+', value) is not None)


@dataclass(frozen=True)
class LaunchOwner:
    root: str
    popup: str
    generation: int
    opening: int
    item: str
    target_key: str
    desktop_id: str
    fingerprint: str
    content: str = ''
    content_source: str = ''
    desktop_action: str = ''


@dataclass(frozen=True)
class LaunchIntent:
    action_id: str
    epoch: str
    generation: str
    owner: LaunchOwner
    actor: str
    started: float
    popup_context: str = ''
    press: str = ''
    release: str = ''
    invocation: str = ''

    def prepare_fields(self):
        # The service journals the original Shell/Core identity. A later
        # registration or asynchronous reply must never relabel this intention.
        value = dict(request_id=self.action_id, core_epoch=self.epoch,
            shell_generation=self.generation, desktop_id=self.owner.desktop_id,
            expected_entry_fingerprint=self.owner.fingerprint)
        if self.owner.content:value['content']=json.loads(self.owner.content)
        if self.owner.content_source:value['content_source']=json.loads(self.owner.content_source)
        if self.owner.desktop_action:value['desktop_action']=self.owner.desktop_action
        return value


@dataclass(frozen=True)
class LaunchPlan:
    plan_id: str
    worker_generation: str
    instance: str
    desktop_id: str
    entry_fingerprint: str
    mode: str
    service_epoch: str
    transport: str = 'exec'


@dataclass(frozen=True)
class LaunchAction:
    intent: LaunchIntent
    plan: LaunchPlan

    @property
    def action_id(self):
        return self.intent.action_id

    @property
    def owner(self):
        return self.intent.owner

    def message(self):
        intent, plan = self.intent, self.plan
        result = dict(command='shell_action', epoch=intent.epoch,
            action_id=intent.action_id, shell_generation=intent.generation,
            actor=intent.actor, action=dict(type='open_application',
                plan_id=plan.plan_id, worker_generation=plan.worker_generation,
                instance=plan.instance, desktop_id=plan.desktop_id))
        if intent.popup_context:
            result['popup_context'] = intent.popup_context
        if intent.owner.content_source:result['content_source']=json.loads(intent.owner.content_source)
        if intent.actor == 'input':
            result['trigger'] = dict(press=intent.press, release=intent.release)
        else:
            result['invocation'] = intent.invocation
        return result


class LaunchActions:
    def __init__(self, registration, clock=time.monotonic):
        self.registration, self.clock = registration, clock
        self.presses, self.preparing, self.inflight, self.committing = {}, {}, {}, {}
        self.cancelled = {}
        self.last = None

    def disconnect(self):
        self.presses.clear()
        self.preparing.clear()
        self.inflight.clear()
        self.committing.clear()
        self.cancelled.clear()

    def reject(self, reason, action_id=''):
        self.last = dict(event='local_rejection', action_id=action_id,
                         reason=str(reason), sent=False)

    def _ready(self, owner):
        if not self.registration.epoch or not self.registration.generation:
            raise ActionError('shell_unavailable')
        if (not isinstance(owner, LaunchOwner) or not owner.root or not owner.item
                or not owner.target_key or not desktop_identity(owner.desktop_id)
                or not hexadecimal(owner.fingerprint, 64)
                or bool(owner.popup) != bool(owner.generation and owner.opening)
                or owner.generation < 0 or owner.opening < 0):
            raise ActionError('launch_owner_unavailable')

    def _capacity(self):
        if sum(map(len, (self.presses, self.preparing, self.inflight, self.committing))) >= PENDING_LIMIT:
            raise ActionError('action_capacity')

    def _original(self, intent):
        self._ready(intent.owner)
        if (intent.epoch, intent.generation) != (self.registration.epoch, self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        if self.clock() >= intent.started + PENDING_TTL:
            raise ActionError('launch_intent_expired')

    @staticmethod
    def _context(owner, context):
        if owner.popup:
            if not canonical_u64(context):
                raise ActionError('popup_context_unavailable')
        elif context != '':
            raise ActionError('unexpected_popup_context')

    def begin(self, owner, receipt, context):
        self._ready(owner)
        self._capacity()
        self._context(owner, context)
        if not canonical_u64(receipt):
            raise ActionError('receipt_unavailable')
        handle = uuid.uuid4().hex
        self.presses[handle] = LaunchIntent(handle, self.registration.epoch,
            self.registration.generation, owner, 'input', self.clock(), context, receipt)
        return handle

    def content_input(self,owner):
        from application_content import ContentInput
        self._ready(owner);self._capacity()
        source=ContentInput.parse(json.loads(owner.content_source))
        return LaunchIntent(uuid.uuid4().hex,self.registration.epoch,self.registration.generation,
            owner,'input',self.clock(),'',source.press,source.release)

    def finish(self, handle, owner, release, context):
        press = self.presses.pop(handle, None)
        if press is None:
            raise ActionError('press_unavailable')
        self._original(press)
        if press.owner != owner or press.popup_context != context:
            raise ActionError('launch_owner_changed')
        if not canonical_u64(release) or release == press.press:
            raise ActionError('receipt_unavailable')
        return LaunchIntent(press.action_id, press.epoch, press.generation,
            press.owner, press.actor, press.started, press.popup_context, press.press, release)

    def accessible(self, owner, context):
        self._ready(owner)
        self._capacity()
        self._context(owner, context)
        if not self.registration.native_accessibility:
            raise ActionError('native_accessibility_unavailable')
        if self.registration.invocation == U64_MAX:
            raise ActionError('invocation_exhausted')
        self.registration.invocation += 1
        return LaunchIntent(uuid.uuid4().hex, self.registration.epoch,
            self.registration.generation, owner, 'native_accessibility', self.clock(),
            context, invocation=str(self.registration.invocation))

    def prepare(self, intent):
        self._original(intent)
        self._capacity()
        if intent.action_id in self.preparing:
            raise ActionError('duplicate_launch_intent')
        self.preparing[intent.action_id] = intent
        self.last = dict(event='preparing', action_id=intent.action_id,
                         desktop_id=intent.owner.desktop_id, actor=intent.actor)

    def prepared(self, action_id, message):
        intent = self.preparing.pop(action_id, None)
        if intent is None:
            return None
        self._original(intent)
        if (message.get('request_id') != intent.action_id
                or message.get('desktop_id') != intent.owner.desktop_id):
            raise ActionError('launch_plan_reply_mismatch')
        if message.get('status') != 'accepted':
            raise ActionError(message.get('reason') or 'launch_prepare_rejected')
        if (message.get('core_epoch') != intent.epoch
                or message.get('shell_generation') != intent.generation):
            raise ActionError('launch_plan_reply_mismatch')
        if message.get('content_source')!=(json.loads(intent.owner.content_source)if intent.owner.content_source else None):raise ActionError('launch_source_reply_mismatch')
        if message.get('desktop_action', '') != intent.owner.desktop_action:
            raise ActionError('launch_plan_reply_mismatch')
        plan = LaunchPlan(*(message.get(key) for key in
            ('plan_id', 'worker_generation', 'instance', 'desktop_id', 'entry_fingerprint', 'mode', 'epoch')),
            transport=message.get('transport', 'exec'))
        if (not hexadecimal(plan.plan_id, 32) or not canonical_u64(plan.worker_generation)
                or not instance_identity(plan.instance) or plan.entry_fingerprint != intent.owner.fingerprint
                or plan.mode not in ('new', 'starting', 'existing')
                or plan.transport not in ('exec', 'dbus')
                or not isinstance(plan.service_epoch, str) or not plan.service_epoch):
            raise ActionError('launch_plan_mismatch')
        return LaunchAction(intent, plan)

    def submitted(self, request_id, action):
        self._original(action.intent)
        self._capacity()
        self.inflight[request_id] = action
        self.last = dict(event='submitted', action_id=action.action_id,
                         desktop_id=action.plan.desktop_id, plan_id=action.plan.plan_id,
                         actor=action.intent.actor, popup_context=action.intent.popup_context)

    def reply(self, request_id, message):
        action = self.inflight.pop(request_id, None)
        if action is None:
            return None
        if (message.get('epoch') != action.intent.epoch
                or message.get('action_id') != action.action_id):
            raise ActionError('launch_reply_mismatch')
        accepted = message.get('status') == 'accepted'
        if accepted and message.get('content_source')!=(json.loads(action.owner.content_source)if action.owner.content_source else None):raise ActionError('launch_source_acceptance_mismatch')
        if accepted and (message.get('consumed') is not True
                or message.get('action_state') not in ('deferred', 'applied')
                or not canonical_u64(message.get('launch_id'))
                or any(message.get(key) != getattr(action.plan, key)
                       for key in ('plan_id', 'worker_generation', 'instance', 'desktop_id'))):
            raise ActionError('launch_acceptance_mismatch')
        cancelled = self.cancelled.pop(action.action_id, '')
        self.last = dict(event='reply', action_id=action.action_id,
            plan_id=action.plan.plan_id, desktop_id=action.owner.desktop_id,
            status=message.get('status'), action_state=message.get('action_state'),
            launch_id=message.get('launch_id'), reason=message.get('reason'),
            consumed=message.get('consumed'), local_cancelled=cancelled)
        if action.owner.content_source:self.last['content_source']=message.get('content_source')
        return action, accepted, cancelled

    def committing_plan(self, request_id, action, launch_id):
        # Core acceptance has already spent the original input. No revalidation
        # against a newer UI/lease can mint, transfer or silently replay it.
        if not canonical_u64(launch_id):
            raise ActionError('launch_acceptance_mismatch')
        self.committing[request_id] = (action, launch_id)

    def committed(self, request_id, message):
        item = self.committing.pop(request_id, None)
        if item is None:
            return None
        action, launch_id = item
        if (message.get('plan_id') != action.plan.plan_id
                or message.get('instance') != action.plan.instance
                or message.get('launch_id') != launch_id):
            raise ActionError('launch_commit_reply_mismatch')
        self.last = dict(event='commit_reply', action_id=action.action_id,
            plan_id=action.plan.plan_id, desktop_id=action.owner.desktop_id,
            launch_id=launch_id, status=message.get('status'),
            execution_state=message.get('execution_state'), reason=message.get('reason'))
        return action

    def cancel(self, action_id, reason='launch_cancelled'):
        self.presses.pop(action_id, None)
        removed = self.preparing.pop(action_id, None)
        if any(action.action_id == action_id for action in self.inflight.values()):
            self.cancelled[action_id] = reason
        return removed is not None

    def cancel_where(self, predicate, reason):
        intentions = [*self.presses.values(), *self.preparing.values(),
                      *(action.intent for action in self.inflight.values())]
        removed = []
        for intent in intentions:
            if predicate(intent.owner):
                self.cancel(intent.action_id, reason)
                removed.append(intent.action_id)
        return removed

    def expire(self):
        expired = [intent.action_id for intent in [*self.presses.values(), *self.preparing.values()]
                   if self.clock() >= intent.started + PENDING_TTL]
        for identity in expired:
            self.cancel(identity, 'launch_intent_expired')
        return expired

    def snapshot(self):
        return dict(presses=len(self.presses), preparing=len(self.preparing),
                    inflight=len(self.inflight), committing=len(self.committing),
                    cancelled=len(self.cancelled), limit=PENDING_LIMIT,
                    ttl_ms=int(PENDING_TTL * 1000), last=self.last)
