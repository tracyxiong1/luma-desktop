"""Review and track a bounded sequence of existing desktop actions."""
import re

from actions import canonical_u64
from catalog_search import search_text
from system_actions import Choice, RESTORE, SHOW


MAX_STEPS = 6
MAX_INPUT = 512
SEPARATORS = re.compile(
    r'(?:\s*[,;]\s*|\s+)(?:and then|then)\s+'
    r'|(?:\s*[,;。]\s*)?\s*(?:然后|接着)\s*'
    r'|\s*[,;。]+\s*'
)
SWITCH = re.compile(r'(?:switch to (?:desktop|workspace)\s+|切换到?\s*(?:桌面|工作区)\s*)([0-9]+)')
PHRASES = {
    'show desktop': SHOW, 'show the desktop': SHOW, '显示桌面': SHOW,
    'restore windows': RESTORE, 'restore the windows': RESTORE, '恢复窗口': RESTORE,
}


def parse_steps(text):
    if not text.strip():
        return (), 'Try “show desktop then restore windows”.'
    if len(text) > MAX_INPUT:
        return (), 'Use 512 characters or fewer.'
    parts = SEPARATORS.split(search_text(text).rstrip('.。'))
    if len(parts) > MAX_STEPS:
        return (), 'Use up to six steps.'
    steps = []
    for index, part in enumerate(parts, 1):
        choice = PHRASES.get(part)
        if choice is None:
            match = SWITCH.fullmatch(part)
            if not match or not canonical_u64(match[1]):
                return (), f'Step {index} could not be interpreted.'
            choice = Choice('', f'Switch to Desktop {match[1]}', 'switch', match[1])
        steps.append(Choice(f'system:automation.{index}', choice.name, choice.operation, choice.destination))
    return tuple(steps), ''


class Automation:
    def __init__(self):
        self.draft = None
        self.steps = ()
        self.error = ''
        self.generation = 0
        self.index = 0
        self.status = 'draft'
        self.pending = ''

    def edit(self, text):
        if self.pending or self.draft == text:
            return
        self.draft = text
        self.steps, self.error = parse_steps(text)
        self.status = 'draft'
        self.index = 0
        self.generation += 1

    def review(self, state):
        if self.status != 'draft' or not self.steps or self.missing_workspace(state, self.steps):
            return
        self.status = 'ready'

    def cancel(self):
        if self.status == 'ready':
            self.status = 'canceled'

    def next_step(self):
        return self.steps[self.index] if self.status == 'ready' else None

    def submitted(self, action_id):
        self.pending = action_id
        self.status = 'running'

    def reply(self, action_id, accepted):
        if not self.pending or self.pending != action_id:
            return
        self.pending = ''
        if not accepted:
            self.status = 'failed'
            self.error = 'The current step failed.'
            return
        self.index += 1
        self.status = 'completed' if self.index == len(self.steps) else 'ready'

    def disconnected(self):
        if self.status in ('ready', 'running'):
            self.status = 'interrupted'
        self.pending = ''

    @staticmethod
    def missing_workspace(state, steps):
        ids = {item['id'] for item in state.get('entries', [])}
        return next((step.destination for step in steps
                     if step.operation == 'switch' and step.destination not in ids), '')

    def observe(self, state):
        if not state.get('revision') or self.status != 'ready':
            return
        missing = self.missing_workspace(state, (self.next_step(),))
        if missing:
            self.status = 'failed'
            self.error = f'Desktop {missing} was closed.'

    def step_status(self, index):
        if index < self.index:
            return 'Applied'
        if self.status == 'canceled':
            return 'Canceled'
        if index == self.index:
            return {'ready': 'Next', 'running': 'Running', 'failed': 'Failed',
                    'interrupted': 'Interrupted'}.get(self.status, 'Pending')
        return 'Not run' if self.status in ('failed', 'interrupted') else 'Pending'

    def view(self, state):
        error = self.error
        missing = self.missing_workspace(state, self.steps) if self.status == 'draft' else ''
        if missing:
            error = f'Desktop {missing} is unavailable.'
        total = len(self.steps)
        count = f'{self.index} of {total} steps applied.'
        summary = {
            'draft': error,
            'ready': count + ' Confirm the next step below.',
            'running': count + ' Applying the current step.',
            'completed': count,
            'canceled': count + ' Remaining steps canceled.',
            'failed': count + ' ' + error,
            'interrupted': count + ' Connection lost. Check the desktop before starting a new plan.',
        }[self.status]
        return {
            'status': self.status, 'summary': summary, 'applied': self.index,
            'canReview': self.status == 'draft' and bool(total) and not error,
            'steps': [{'name': step.name, 'status': self.step_status(index)}
                      for index, step in enumerate(self.steps)],
        }
