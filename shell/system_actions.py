"""Declared Launcher actions backed by the compositor's workspace protocol."""
from dataclasses import dataclass
import hashlib

from actions import canonical_u64
from workspace_actions import WorkspaceActions


@dataclass(frozen=True)
class Choice:
    key: str
    name: str
    operation: str
    destination: str = ''
    keywords: tuple = ()

    def row(self, revision):
        return dict(desktop_id=self.key, system_action=self.key, name=self.name,
                    keywords=self.keywords, entry_fingerprint=hashlib.sha256(
                        repr((self, revision)).encode()).hexdigest())


SHOW = Choice('system:desktop.show', 'Show Desktop', 'show_desktop', keywords=('显示桌面',))
RESTORE = Choice('system:desktop.restore', 'Restore Windows', 'hide_desktop', keywords=('恢复窗口',))
UNDO = 'system:undo'


class SystemActions(WorkspaceActions):
    def __init__(self, registration):
        super().__init__(registration)
        self.owners = {}
        self.plans = {}
        self.undo = None
        self.feedback = ''

    def choices(self, state):
        revision = state.get('revision')
        if not canonical_u64(revision):
            return []
        choices = [RESTORE if state['desktop_shown'] else SHOW]
        choices.extend(Choice(f'system:workspace.{entry["id"]}', f'Switch to {entry["name"]}', 'switch',
                              entry['id'], ('workspace', f'切换桌面 {entry["id"]}'))
                       for entry in state['entries'] if entry['id'] != state['active'])
        if self.undo and self.undo[0] == revision:
            choices.append(self.undo[1])
        return choices

    def inverse(self, choice, state):
        if choice.key == UNDO or (choice.operation == 'switch' and state['desktop_shown']):
            return None
        if choice.operation == 'switch':
            if choice.destination == state['active']:
                return None
            operation, destination = 'switch', state['active']
        else:
            shows_desktop = choice.operation == SHOW.operation
            if shows_desktop == state['desktop_shown']:
                return None
            operation, destination = (RESTORE.operation if shows_desktop else SHOW.operation), ''
        revision = str(int(state['revision']) + 1)
        return revision, Choice(UNDO, 'Undo ' + choice.name, operation, destination, ('撤销',))

    def prune(self):
        super().prune()
        self.owners = {handle: owner for handle, owner in self.owners.items() if handle in self.presses}

    def cancel(self, handle):
        self.owners.pop(handle, None)
        super().cancel(handle)

    def disconnect(self):
        super().disconnect()
        self.owners.clear()
        self.plans.clear()
        self.undo = None
        self.feedback = ''

    def reply(self, request_id, message):
        action = super().reply(request_id, message)
        if action is None:
            return None
        choice, inverse = self.plans.pop(action.action_id)
        applied = (message.get('status') == 'accepted' and message.get('consumed') is True
                   and message.get('action_state') == 'applied')
        if applied:
            self.undo = inverse
            self.feedback = 'Completed: ' + choice.name
            if inverse is None and choice.key.startswith('system:workspace.'):
                self.feedback += ' · Undo unavailable for this switch from Show Desktop.'
        else:
            self.feedback = 'Desktop action could not be applied. Search again and retry.'
        return action.action_id, applied
