"""One explicit human intervention. Only the original viewer may resume the task."""
from dataclasses import dataclass
import json
import os
import secrets
import tempfile
import unicodedata


ACTIONS = ('help', 'assist', 'finish', 'cancel_help', 'resume')
HELP_SECONDS = 900


@dataclass
class Assistance:
    event: str
    agent: str
    human: str | None
    reason: str
    task: str
    window: int | None
    lock: int
    expires: float
    ticket: str | None
    stage: str = 'requested'

    @classmethod
    def begin(cls, viewer, human, data, output, now):
        reason, task, window = (data.get(k) for k in ('reason', 'task', 'window'))
        if (not output or type(data.get('lock')) is not int or output[0] != data['lock']
                or window != (output[2] or {}).get('id') or (window is not None and type(window) is not int)
                or reason not in ('login', 'approval', 'decision', 'other')
                or not isinstance(task, str) or not task.strip() or len(task) > 120
                or any(unicodedata.category(c).startswith('C') for c in task)):
            return None
        return cls(secrets.token_hex(16), viewer, human, reason, task, window, output[0], now + HELP_SECONDS,
                   None if human else secrets.token_urlsafe(32))

    def invited(self, viewer, data):
        if self.human:
            return viewer == self.human
        ticket = data.get('ticket')
        return bool(self.ticket and isinstance(ticket, str) and ticket.isascii()
                    and secrets.compare_digest(self.ticket, ticket))

    def describe(self):
        return dict(event=self.event, stage=self.stage, reason=self.reason, task=self.task, window=self.window)


class Attention:
    """Publish a one-time pickup ticket privately to the local operator dashboard."""
    def __init__(self, run):
        self.path = run/'agent-attention.json'
        self.last = None
        self.path.unlink(missing_ok=True)

    def __call__(self, help_request):
        item = None
        if help_request and help_request.stage == 'requested':
            item = dict(pid=os.getpid(), reason=help_request.reason, ticket=help_request.ticket)
        if item == self.last:
            return
        if item:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as stream:
                json.dump(item, stream)
            os.replace(stream.name, self.path)
        else:
            self.path.unlink(missing_ok=True)
        self.last = item
