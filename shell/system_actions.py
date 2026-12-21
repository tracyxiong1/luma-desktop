"""Declared Launcher actions with compositor input authority."""
from dataclasses import dataclass, replace
import hashlib
from time import time_ns

from actions import ActionError, canonical_u64
from workspace_actions import WorkspaceActions


@dataclass(frozen=True)
class Choice:
    key: str
    name: str
    operation: str
    destination: str = ''
    keywords: tuple = ()
    quiet: bool | None = None
    quiet_revision: str = ''
    quiet_until_ms: int = 0
    workspace_name: str = ''
    visibility: bool | None = None

    def row(self, revision):
        return dict(desktop_id=self.key, system_action=self.key, name=self.name,
                    keywords=self.keywords, entry_fingerprint=hashlib.sha256(
                        repr((self, revision)).encode()).hexdigest())


SHOW = Choice('system:desktop.show', 'Show Desktop', 'show_desktop', keywords=('显示桌面',))
RESTORE = Choice('system:desktop.restore', 'Restore Windows', 'hide_desktop', keywords=('恢复窗口',))
LOCK = Choice('system:session.lock', 'Lock Screen', 'lock_session', keywords=('lock session', '锁屏', '锁定屏幕'))
QUIET_ON = Choice('system:dnd.on', 'Turn On Do Not Disturb', 'notification_quiet', keywords=('quiet', '开启勿扰'), quiet=True)
QUIET_OFF = Choice('system:dnd.off', 'Turn Off Do Not Disturb', 'notification_quiet', keywords=('quiet', '关闭勿扰'), quiet=False)
UNDO = 'system:undo'
UNDO_QUIET_NAME = 'Undo Do Not Disturb setting'


class SystemActions(WorkspaceActions):
    def __init__(self, registration, notifications):
        super().__init__(registration)
        self.notifications = notifications
        self.desktop_preferences = {}
        self.appearance = None
        self.owners = {}
        self.plans = {}
        self.notification_pending = None
        self.undo = None
        self.feedback = ''

    @property
    def quiet_revision(self):
        return self.notifications.quiet_revision if self.notifications.available else ''

    def choices(self, state, *, lock_available):
        revision = state.get('revision')
        if not canonical_u64(revision):
            return []
        choices = [RESTORE if state['desktop_shown'] else SHOW]
        choices.extend(Choice(f'system:workspace.{entry["id"]}', f'Switch to {entry["name"]}', 'switch',
                              entry['id'], ('workspace', f'切换桌面 {entry["id"]}'))
                       for entry in state['entries'] if entry['id'] != state['active'])
        if quiet_revision := self.quiet_revision:
            choices.extend(replace(choice, quiet_revision=quiet_revision) for choice in (QUIET_OFF, QUIET_ON))
        if lock_available:
            choices.append(LOCK)
        if self.undo:
            expected, undo = self.undo
            current = self.notifications.quiet_revision if undo.quiet is not None else revision
            if expected == current and (not undo.quiet_until_ms or undo.quiet_until_ms > time_ns() // 1_000_000):
                choices.append(undo)
        return choices

    def inverse(self, choice, state):
        if (choice.quiet is not None or choice.key == UNDO or choice.operation == LOCK.operation
                or (choice.operation == 'switch' and state['desktop_shown'])):
            return None
        if choice.operation == 'switch':
            if choice.destination == state['active']:
                return None
            operation, destination = 'switch', state['active']
        elif choice.operation in (SHOW.operation, RESTORE.operation):
            shows_desktop = choice.operation == SHOW.operation
            if shows_desktop == state['desktop_shown']:
                return None
            operation, destination = (RESTORE.operation if shows_desktop else SHOW.operation), ''
        else:
            return None
        revision = str(int(state['revision']) + 1)
        return revision, Choice(UNDO, 'Undo ' + choice.name, operation, destination, ('撤销',))

    def visibility_choices(self):
        for kind, preference in self.desktop_preferences.items():
            label = 'Desktop Items' if kind == 'desktop_items' else 'Calendar Widget'
            verb = 'Hide' if preference.shown else 'Show'
            yield Choice(f'system:{kind}.{verb.lower()}', f'{verb} {label}', kind,
                         visibility=not preference.shown)

    def order_choices(self):
        if self.appearance and self.desktop_preferences['desktop_items'].shown:
            for key, label in (('name', 'Name'), ('modified', 'Date Modified'),
                               ('size', 'Size'), ('extension', 'File Extension')):
                yield Choice('system:desktop_order.' + key, 'Sort by ' + label, 'desktop_order', key)

    def service_operation(self, choice):
        if choice.operation == 'desktop_order':
            if choice not in self.order_choices():
                raise ActionError('desktop_action_unavailable')
            return (('type', choice.operation), ('order', choice.destination))
        if choice.visibility is not None:
            preference = self.desktop_preferences.get(choice.operation)
            if not preference or preference.shown == choice.visibility:
                raise ActionError('desktop_visibility_changed')
            return (('type', choice.operation), ('enabled', choice.visibility))
        if choice.operation == LOCK.operation:
            return (('type', 'lock_session'), ('source', 'launcher'))
        if choice.quiet is not None:
            if not self.notifications.available or self.notifications.quiet_revision != choice.quiet_revision:
                raise ActionError('notification_preference_changed')
            return (('type', 'notification_quiet'), ('enabled', choice.quiet))
        return None

    def begin_choice(self, state, choice, receipt):
        if spec := self.service_operation(choice):
            return self.begin_operation(spec, receipt)
        return self.begin(state, choice.operation, choice.destination, '', receipt)

    def finish_choice(self, handle, state, choice, receipt):
        if choice.visibility is not None or choice.quiet is not None or choice.operation in (LOCK.operation, 'desktop_order'):
            action = self.take_press(handle)
            if action.operation != self.service_operation(choice):
                raise ActionError('desktop_action_unavailable')
            return self.resolve_release(action, receipt)
        return self.finish(handle, state, receipt)

    def accessible_choice(self, state, choice):
        if spec := self.service_operation(choice):
            return self.accessible_operation(spec)
        return self.accessible(state, choice.operation, choice.destination, '')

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
        self.notification_pending = None
        self.undo = None
        self.feedback = ''

    def reply(self, request_id, message):
        action = super().reply(request_id, message)
        if action is None:
            return None
        choice, inverse = self.plans.pop(action.action_id)
        accepted = message.get('status') == 'accepted' and message.get('consumed') is True
        if choice.operation == 'desktop_order':
            authorized = accepted and message.get('action_state') == 'submitted' and message.get('replayed') is not True
            applied = authorized and choice in self.order_choices() and self.appearance.chooseDesktopItemOrder(choice.destination)
            self.feedback = 'Completed: ' + choice.name if applied else 'Desktop order was not changed.'
            return action.action_id, applied
        if choice.visibility is not None:
            preference = self.desktop_preferences[choice.operation]
            if not accepted or message.get('action_state') != 'submitted' or message.get('replayed') is True:
                self.feedback = 'Desktop preference was not authorized.'
                return action.action_id, False
            preference.reload()
            if not preference.message and preference.shown != choice.visibility:
                preference.setShown(choice.visibility)
            applied = not preference.message and preference.shown == choice.visibility
            self.feedback = preference.message or ('Completed: ' + choice.name if applied else 'Desktop preference changed.')
            return action.action_id, applied
        if choice.quiet is not None:
            if accepted and message.get('action_state') == 'submitted' and message.get('replayed') is not True:
                self.feedback = 'Applying Do Not Disturb…'
                if self.notifications.set_quiet_from_launcher(action.action_id, choice.quiet,
                                                              choice.quiet_revision, choice.quiet_until_ms):
                    return None
                return self.notification_reply(action.action_id, 'unavailable')
            return self.notification_reply(action.action_id, 'denied')
        applied = accepted and message.get('action_state') == 'applied'
        if applied:
            self.undo = inverse
            self.feedback = 'Completed: ' + choice.name
            if inverse is None and choice.key.startswith('system:workspace.'):
                self.feedback += ' · Undo unavailable for this switch from Show Desktop.'
        else:
            self.feedback = 'Desktop action could not be applied. Search again and retry.'
        return action.action_id, applied

    def notification_reply(self, action_id, status, reply=None):
        pending = self.notification_pending
        if not pending or action_id != pending[0]:
            return None
        choice = pending[1]
        self.notification_pending = None
        if self.last and self.last.get('action_id') == action_id:
            self.last['notification_status'] = status
        if status in ('applied', 'save_failed', 'unknown'):
            self.undo = None
        state = 'on' if choice.quiet else 'off'
        if status == 'applied':
            self.feedback = f'Do Not Disturb is {state}.'
            if choice.key != UNDO and reply:
                previous, revision = reply.get('previous'), reply.get('revision')
                deadline = reply.get('previous_until_ms', 0)
                if (type(previous) is bool and type(deadline) is int
                        and (previous, deadline) != (choice.quiet, choice.quiet_until_ms) and isinstance(revision, str)
                        and revision and revision != choice.quiet_revision):
                    self.undo = revision, Choice(UNDO, UNDO_QUIET_NAME, choice.operation,
                                                 keywords=('撤销勿扰',), quiet=previous, quiet_revision=revision,
                                                 quiet_until_ms=deadline)
                    self.feedback += ' Undo setting.'
        elif status == 'unchanged':
            self.feedback = f'Do Not Disturb is already {state}.'
        else:
            self.feedback = {
                'save_failed': 'Do Not Disturb changed for this session. Could not save the preference.',
                'stale': 'Do Not Disturb changed before this action. Search again.',
                'unknown': 'Could not confirm Do Not Disturb. Check Notification Center before retrying.',
                'unavailable': 'Notification service is unavailable.',
                'denied': 'Do Not Disturb was not authorized. Search again and retry.',
            }[status]
        return action_id, status in ('applied', 'unchanged')
