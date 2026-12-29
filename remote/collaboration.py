"""A consenting pair of viewers. Calls are serialized by the gateway state lock.

The RFB connection remains the only input owner. A reservation only determines
who may attempt the next connection, after the compositor's ordinary fence.
"""
from dataclasses import dataclass
import secrets
import time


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
        # Losing the host, the lock generation or the guest connection ends
        # a delegation. It must not turn the guest into an unsupervised owner.
        if self.delegated:
            self.reserve(self.observer, delegate=False, retire=True)
        else:
            self.reset()

    def expire(self):
        now = self.now()
        if self.frame and now - self.frame.updated > FRAME_SECONDS:
            self.frame = None
        if self.request and now > self.request.expires:
            self.request = None
        if (self.request or self.observer) and now - self.last_seen > PRESENCE_SECONDS:
            self.revoke()
        if self.handoff and now > self.handoff.expires and not self.retiring():
            self.handoff = None

    def retiring(self):
        return bool(self.handoff and self.handoff.retire and self.controller == self.handoff.sender)

    def reserved(self, viewer):
        self.expire()
        return self.handoff is not None and self.handoff.recipient != viewer

    def joined(self, viewer):
        offer = self.handoff
        self.controller = viewer
        self.locked = False
        self.handoff = None
        self.reset()
        if offer and offer.recipient == viewer and offer.delegate:
            self.observe(offer.sender)
            self.delegated = True
            self.generation = offer.generation

    def closed(self):
        self.revoke()
        self.controller = None

    def observe(self, viewer):
        self.observer = viewer
        self.last_seen = self.now()
        self.stream = secrets.token_hex(16)
        self.frame = None

    def needs_output(self, action):
        if action in ('stop', 'withdraw', 'decline', 'reclaim', 'return'):
            return False
        return bool(self.locked or self.observer or self.request or action in ('watch', 'control'))

    def reserve(self, recipient, delegate, retire=False):
        self.handoff = Handoff(self.controller, recipient, delegate, self.generation,
                               self.now() + HANDOFF_SECONDS, retire)
        self.reset()

    def idle(self, viewer, ready, action='status'):
        if self.reserved(viewer):
            if viewer == self.handoff.sender and self.handoff.delegate:
                if action in ('reclaim', 'stop'):
                    # Keep the original tab's place while the recipient is
                    # looking at a possibly out-of-date invitation.
                    self.handoff.recipient = viewer
                    self.handoff.delegate = False
                    return dict(role='available' if ready else 'waiting', reserved=True)
                return dict(role='waiting', reserved=True, reclaim=True, offering=True)
            return dict(role='waiting', reserved=True)
        return dict(role='available' if ready else 'waiting', reserved=bool(self.handoff),
                    delegated=bool(self.handoff and self.handoff.delegate))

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
            if self.generation is not None and generation != self.generation:
                self.revoke()
            if self.frame and self.frame.configuration != configuration:
                self.frame = None
        if self.handoff:
            if controller:
                return dict(role='yielding')
            return dict(role='waiting', reserved=True)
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
