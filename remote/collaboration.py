"""A consenting pair of viewers. Calls are serialized by the gateway state lock.

The RFB connection remains the only input owner. A reservation only determines
who may attempt the next connection, after the compositor's ordinary fence.
"""
from dataclasses import dataclass
import secrets
import time

if __package__:
    from .assistance import ACTIONS, Assistance
else:
    from assistance import ACTIONS, Assistance


REQUEST_SECONDS = 45
PRESENCE_SECONDS = 15
HANDOFF_SECONDS = 20
FRAME_SECONDS = 3


@dataclass
class Invitation:
    viewer: str
    mode: str
    number: str
    key: str
    expires: float


@dataclass
class Handoff:
    sender: str
    recipient: str
    delegate: bool
    generation: int
    expires: float
    retire: bool


@dataclass
class Frame:
    updated: float
    configuration: int
    image: str
    foreground: dict | None
    key: str


class Collaboration:
    def __init__(self, clock=time.monotonic):
        self.now = clock
        self.controller = None
        self.handoff = None
        self.assistance = None
        self.locked = False
        self.reset()

    def reset(self):
        self.request = None
        self.observer = None
        self.delegated = False
        self.generation = None
        self.last_seen = 0
        self.stream = None
        self.frame = None

    def revoke(self):
        self.cancel_assistance()
        # Losing the host, the lock generation or the guest connection ends
        # a delegation. It must not turn the guest into an unsupervised owner.
        if self.delegated:
            self.reserve(self.observer, delegate=False, retire=True)
        else:
            self.reset()

    def expire(self):
        now = self.now()
        if self.assistance and now > self.assistance.expires:
            self.cancel_assistance()
        if self.frame and now - self.frame.updated > FRAME_SECONDS:
            self.frame = None
        if self.request and now > self.request.expires:
            self.request = None
        if (self.request or self.observer) and now - self.last_seen > PRESENCE_SECONDS:
            self.revoke()
        if self.handoff and now > self.handoff.expires and not self.retiring():
            self.handoff = None
            self.assistance = None

    def cancel_assistance(self):
        if self.assistance and self.assistance.stage == 'returning':
            self.handoff = None
        self.assistance = None

    def retiring(self):
        return bool(self.handoff and self.handoff.retire and self.controller == self.handoff.sender)

    def reserved(self, viewer):
        self.expire()
        return self.handoff is not None and self.handoff.recipient != viewer

    def joined(self, viewer):
        offer = self.handoff
        if self.assistance and (not offer or self.assistance.human != viewer):
            self.assistance = None
        self.controller = viewer
        self.locked = False
        self.handoff = None
        self.reset()
        if offer and offer.recipient == viewer and offer.delegate:
            self.observe(offer.sender)
            self.delegated = True
            self.generation = offer.generation

    def closed(self):
        if self.assistance and self.handoff and self.handoff.sender == self.controller:
            self.reset()
        else:
            self.revoke()
        self.controller = None

    def observe(self, viewer):
        self.observer = viewer
        self.last_seen = self.now()
        self.stream = secrets.token_hex(16)
        self.frame = None

    def needs_output(self, action):
        if self.assistance or action in ACTIONS:
            return True
        if action in ('stop', 'withdraw', 'decline', 'reclaim', 'return'):
            return False
        return bool(self.locked or self.observer or self.request or action in ('watch', 'control'))

    def reserve(self, recipient, delegate, retire=False):
        self.handoff = Handoff(self.controller, recipient, delegate, self.generation,
                               self.now() + HANDOFF_SECONDS, retire)
        self.reset()

    def transitioning(self, viewer):
        """Preserve a matching wait across a connection change, without offering control."""
        job = self.assistance
        if job and job.agent == viewer:
            return dict(role='waiting', waiting=job.event)
        return dict(role='waiting')

    def idle(self, viewer, ready, action='status', event=None):
        self.expire()
        job = self.assistance
        if job and self.handoff and viewer == job.agent:
            if action in ('cancel_help', 'resume') and event != job.event:
                return dict(error='assistance_changed')
            if action in ('stop', 'cancel_help'):
                self.cancel_assistance()
                return dict(role='waiting', cancelled=True)
            if job.stage == 'returning' and self.handoff.recipient == viewer:
                return dict(role='available' if ready else 'waiting', reserved=True,
                            delegated=True, resume=job.event)
            return dict(role='waiting', reserved=True, waiting=job.event)
        if self.reserved(viewer):
            if viewer == self.handoff.sender and self.handoff.delegate:
                if action in ('reclaim', 'stop'):
                    # Keep the original tab's place while the recipient is
                    # looking at a possibly out-of-date invitation.
                    self.handoff.recipient = viewer
                    self.handoff.delegate = False
                    self.assistance = None
                    return dict(role='available' if ready else 'waiting', reserved=True)
                return dict(role='waiting', reserved=True, reclaim=True, offering=True)
            return dict(role='waiting', reserved=True)
        return dict(role='available' if ready else 'waiting', reserved=bool(self.handoff),
                    delegated=bool(self.handoff and self.handoff.delegate))

    def may_join(self, viewer, resume, lock):
        """Check again at the socket upgrade, including an expired or withdrawn return."""
        if self.reserved(viewer):
            return False
        job = self.assistance
        if job and job.stage == 'returning':
            return bool(self.handoff and self.handoff.delegate and viewer == job.agent
                        and job.event == resume and job.lock == lock)
        return resume is None

    def intervene(self, viewer, action, data, output):
        job = self.assistance
        if action == 'help':
            if (viewer != self.controller or self.request or job or not output
                    or self.observer and not self.delegated):
                return dict(error='assistance_unavailable')
            job = Assistance.begin(viewer, self.observer, data, output, self.now())
            if not job:
                return dict(error='invalid_assistance')
            self.assistance = job
            self.generation = job.lock
            self.frame = None
            return dict(role='owner', **job.describe())
        if not job:
            return dict(error='assistance_ended')
        agent = job.agent == viewer
        human = job.invited(viewer, data)
        if agent and action == 'stop':
            self.cancel_assistance()
            return dict(role='waiting', cancelled=True)
        if action in ('assist', 'finish', 'cancel_help', 'resume') and data.get('event') != job.event:
            return dict(error='assistance_changed')
        if agent and action == 'resume':
            return dict(role='waiting', waiting=job.event)
        if action == 'cancel_help' and (agent or human and viewer == self.controller):
            self.cancel_assistance()
            return dict(role='owner' if viewer == self.controller else 'waiting', cancelled=True)
        if agent and job.stage == 'requested':
            return dict(role='owner', paused=True, assistance=job.describe(), delegated=self.delegated)
        if human and job.stage == 'requested':
            if viewer == self.observer:
                self.last_seen = self.now()
            if action == 'assist' and output:
                job.human, job.ticket, job.stage = viewer, None, 'assisting'
                self.reserve(viewer, delegate=False)
                return dict(role='waiting', reserved=True)
            if action in ('reclaim', 'stop') and self.delegated:
                self.revoke()
                return dict(role='waiting', reserved=True)
            return dict(role='waiting', assistance=job.describe(), occupied=True)
        if human and viewer == self.controller and job.stage == 'assisting':
            if action == 'finish' and output:
                job.stage = 'returning'
                self.generation = job.lock
                self.reserve(job.agent, delegate=True)
                return dict(role='yielding')
            return dict(role='owner', assistance=job.describe())
        return dict(role='waiting', occupied=True, **({'waiting': job.event} if agent else {}))

    def update(self, viewer, action, data, output=None):
        """Caller verifies the current connection and its lease before owner actions."""
        self.expire()
        now = self.now()
        controller = viewer == self.controller
        if not self.controller:
            return dict(role='waiting', occupied=True)
        if output is not None:
            self.locked = False
            generation, configuration, foreground = output
            if self.assistance and self.assistance.lock != generation:
                self.cancel_assistance()
            if self.generation is not None and generation != self.generation:
                self.revoke()
            if self.frame and self.frame.configuration != configuration:
                self.frame = None
        if self.handoff:
            if controller:
                return dict(role='yielding')
            if self.assistance and self.assistance.agent == viewer:
                return dict(role='waiting', reserved=True, waiting=self.assistance.event)
            return dict(role='waiting', reserved=True)
        if self.assistance or action in ACTIONS:
            return self.intervene(viewer, action, data, output)
        if controller:
            published = None
            if action in ('allow', 'decline'):
                request = self.request
                if not request or data.get('request') != request.key:
                    return dict(role='owner', expired=True)
                self.request = None
                if action == 'allow':
                    if request.mode == 'control':
                        self.reserve(request.viewer, delegate=True)
                        return dict(role='yielding')
                    self.observe(request.viewer)
            elif action == 'stop' and not self.delegated:
                self.reset()
            elif action == 'return' and self.delegated:
                self.reserve(self.observer, delegate=False)
                return dict(role='yielding')
            elif (action == 'frame' and self.observer and output and data.get('stream') == self.stream
                  and data.get('configuration') == configuration):
                if data.get('image'):
                    self.frame = Frame(now, configuration, data['image'], foreground, secrets.token_hex(12))
                    published = self.frame.key
                elif self.frame and data.get('refresh') == self.frame.key:
                    # Unchanged pixels still require a fresh publication
                    # from the active, unlocked viewer on this layout.
                    self.frame.updated = now
                    self.frame.foreground = foreground
                    published = self.frame.key
            result = dict(role='owner', sharing=bool(self.observer), delegated=self.delegated)
            if self.observer:
                result.update(stream=self.stream, foreground=output[2] if output else None, published=published)
            if self.request:
                result.update(request=self.request.key, mode=self.request.mode, number=self.request.number)
            return result

        involved = self.observer or (self.request and self.request.viewer)
        if involved and involved != viewer:
            return dict(role='waiting', occupied=True)
        if action == 'stop':
            if involved:
                self.revoke()
            return dict(role='waiting')
        if action == 'withdraw' and self.request:
            self.request = None
        if action == 'reclaim' and self.delegated and self.observer == viewer:
            self.revoke()
            return dict(role='waiting', reserved=True)
        if action in ('watch', 'control') and output and not self.request and not self.delegated:
            if action == 'control' or not self.observer:
                self.generation = output[0]
                self.request = Invitation(viewer, action, f'{secrets.randbelow(10000):04}', secrets.token_hex(16),
                                          now + REQUEST_SECONDS)
        result = dict(role='waiting')
        if self.observer == viewer:
            self.last_seen = now
            result.update(role='watching', reclaim=self.delegated)
            if self.frame and output and data.get('hidden') is not True:
                result.update(frame=self.frame.key, foreground=self.frame.foreground,
                              age_ms=round((now - self.frame.updated) * 1000))
                if data.get('received') != self.frame.key:
                    result.update(image=self.frame.image)
        if self.request and self.request.viewer == viewer:
            self.last_seen = now
            result.update(pending=self.request.mode, number=self.request.number)
        return result
