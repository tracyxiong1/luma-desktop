"""Immutable window-menu intentions, separate from Dock wire compatibility.

The core consumes original receipts or an explicit native accessibility context.
An owner's QObject/opening identities only govern local cancellation and replies;
they never mint or replace input authority.
"""
from dataclasses import dataclass
import time
import uuid

from actions import ActionError, PENDING_LIMIT, PENDING_TTL, U64_MAX, canonical_u64

TILE_LABELS = {
    'tile_left': 'Tile Left',
    'tile_right': 'Tile Right',
    'tile_top': 'Tile Top',
    'tile_bottom': 'Tile Bottom',
    'tile_top_left': 'Tile Top Left',
    'tile_top_right': 'Tile Top Right',
    'tile_bottom_left': 'Tile Bottom Left',
    'tile_bottom_right': 'Tile Bottom Right',
    'untile': 'Restore from Tile',
}
ARRANGEMENTS = {
    'arrange_left_right': ('Arrange Left & Right', 'left', 'right'),
    'arrange_right_left': ('Arrange Right & Left', 'right', 'left'),
    'arrange_top_bottom': ('Arrange Top & Bottom', 'top', 'bottom'),
    'arrange_bottom_top': ('Arrange Bottom & Top', 'bottom', 'top'),
}
APPLICATION_WINDOW_OPERATIONS = ('minimize_application', 'restore_application', 'move_application_here')
OPERATIONS = (('activate', 'minimize', 'maximize', 'unmaximize', 'fullscreen', 'unfullscreen',
               'center', 'move_to_other_display', 'move_window_here', 'move_window_to_workspace',
               'close', 'application_overview',
               'new_files_window', 'open_files_trash') + APPLICATION_WINDOW_OPERATIONS + tuple(TILE_LABELS) + tuple(ARRANGEMENTS))

TILE_SIZE_MESSAGES = {
    'minimum_size': 'Window is too large for this tile',
    'maximum_size': 'Window cannot grow to fill this tile',
    'size_increment': 'This tile does not match the window’s resize increments',
    'aspect_ratio': 'This tile does not match the window’s aspect ratio',
}


def window_arrangement(window, windows):
    output = window.get('arrange_output')
    if output is None:
        return None, {}
    companion = next((other for other in reversed(windows) if other['id'] != window['id']
                      and other.get('arrange_output') == output
                      and other.get('workspace') == window.get('workspace')), None)
    if companion is None:
        return None, {}
    restrictions = {}
    for operation, (_, first, second) in ARRANGEMENTS.items():
        refusal = window['tile_refusals'][first]
        other_refusal = companion['tile_refusals'][second]
        if refusal:
            restrictions[operation] = TILE_SIZE_MESSAGES.get(refusal, 'The selected tile is unavailable.')
        elif other_refusal:
            reason = TILE_SIZE_MESSAGES.get(other_refusal, 'The second tile is unavailable.')
            restrictions[operation] = f'{companion["title"] or "Other window"}: {reason}.'
        elif window.get('tile') == first and companion.get('tile') == second:
            restrictions[operation] = 'The windows are already arranged here.'
        else:
            restrictions[operation] = ''
    return companion, restrictions


def tile_action_restrictions(window):
    if window['layout_pending']:
        return dict.fromkeys(TILE_LABELS, 'The window is changing size.')
    if window['fullscreen']:
        return dict.fromkeys(TILE_LABELS, 'Exit full screen to change the tile.')
    restrictions = {'untile': '' if window.get('tile') else 'The window is floating.'}
    refusals = window.get('tile_refusals', {})
    for operation in TILE_LABELS:
        if operation == 'untile':
            continue
        slot = operation.removeprefix('tile_')
        if slot in refusals:
            refusal = refusals[slot]
        else:
            refusal = window.get(f'{operation}_refusal', 'unavailable')
        if refusal:
            restrictions[operation] = TILE_SIZE_MESSAGES.get(refusal, 'This tile is unavailable.')
        elif window.get('tile') == slot:
            restrictions[operation] = 'The window is already tiled here.'
        else:
            restrictions[operation] = ''
    return restrictions


def hidden_window_commands(window, enabled):
    """Select state-dependent menu labels without hiding size-restricted layouts."""
    if window['fullscreen'] and not window['layout_pending']:
        # Leave the full-screen space before changing the floating layout.
        return ['fullscreen', 'maximize', 'unmaximize', 'center', *TILE_LABELS, *ARRANGEMENTS]
    hidden = ['fullscreen' if 'unfullscreen' in enabled else 'unfullscreen']
    if 'unmaximize' not in enabled:
        hidden.append('unmaximize')
    elif 'maximize' not in enabled:
        # Partial maximization can offer both Fill and Restore.
        hidden.append('maximize')
    if not window.get('tile'):
        hidden.append('untile')
    return hidden


def menu_window_operations(window, tile_restrictions):
    """Actions enabled by the current window state in either Shell menu."""
    if not window['mapped']:
        return []
    enabled = ['activate']
    if window.get('can_close') and not window.get('restoring'):
        enabled.append('close')
    if 'can_minimize' in window:
        # New snapshots resolve client hints, X11 caption policy and pending
        # transitions in Core. Missing bits never enable an additional action.
        enabled.extend(name for name in ('minimize', 'maximize', 'unmaximize', 'fullscreen', 'unfullscreen')
                       if window.get('can_' + name))
        if not window['layout_pending'] and not window.get('restoring'):
            if window.get('can_move_to_other_display'):
                enabled.append('move_to_other_display')
            if not window['minimized'] and not window['fullscreen']:
                if window.get('can_center'):
                    enabled.append('center')
                if window.get('can_tile'):
                    enabled.extend(operation for operation, reason in tile_restrictions.items() if not reason)
        return enabled
    # A pre-v6 compositor provides state but no control policy.
    if window.get('restoring'):
        # A new minimize cancels the in-flight restore even before a buffer arrives.
        enabled.append('minimize')
        return enabled
    pending = window['layout_pending']
    mode = window.get('requested_mode') if pending else window
    if mode is None:
        return enabled
    if window['minimized']:
        # Clear the retained layout without bringing the window forward.
        if not pending and window.get('can_move_to_other_display'):
            enabled.append('move_to_other_display')
        if mode['fullscreen']:
            enabled.append('unfullscreen')
        elif mode.get('maximized_horizontal') or mode.get('maximized_vertical'):
            enabled.append('unmaximize')
        return enabled
    if not pending:
        enabled.append('minimize')
        if window.get('can_center'):
            enabled.append('center')
        if window.get('can_move_to_other_display'):
            enabled.append('move_to_other_display')
    if mode['fullscreen']:
        enabled.append('unfullscreen')
        if not pending:
            return enabled
    else:
        enabled.append('fullscreen')
    horizontal = mode.get('maximized_horizontal')
    vertical = mode.get('maximized_vertical')
    if not (horizontal and vertical):
        enabled.append('maximize')
    if horizontal or vertical:
        enabled.append('unmaximize')
    if not pending and window.get('can_tile'):
        enabled.extend(operation for operation, reason in tile_restrictions.items() if not reason)
    return enabled


def tile_size_summary(restrictions):
    """Describe the size conflicts together when disabled buttons are skipped."""
    blocked = {}
    for operation, label in TILE_LABELS.items():
        reason = restrictions.get(operation)
        if reason in TILE_SIZE_MESSAGES.values():
            blocked.setdefault(reason, []).append(label)
    messages = []
    for reason, labels in blocked.items():
        if len(labels) == len(TILE_LABELS) - 1:
            return f'Tiling is unavailable. {reason}.'
        messages.append(f'{", ".join(labels)} unavailable. {reason}.')
    return ' '.join(messages)


@dataclass(frozen=True)
class MenuOwner:
    popup: str
    generation: int
    opening: int
    item: str
    window: str


@dataclass(frozen=True)
class WindowPress:
    action_id: str
    epoch: str
    generation: str
    owner: MenuOwner
    receipt: str
    started: float
    operation: str = 'activate'
    companion: str = ''
    application: str = ''
    workspace: str = ''


@dataclass(frozen=True)
class WindowAction:
    action_id: str
    epoch: str
    generation: str
    owner: MenuOwner
    actor: str
    started: float
    press: str = ''
    release: str = ''
    invocation: str = ''
    popup_context: str = ''
    operation: str = 'activate'
    companion: str = ''
    application: str = ''
    workspace: str = ''

    def message(self):
        value = dict(command='shell_action', epoch=self.epoch, action_id=self.action_id,
                     shell_generation=self.generation, actor=self.actor,
                     action=dict(type='activate_window', window=self.owner.window))
        if self.operation != 'activate':
            value['action'] = dict(type='set_window_state', window=self.owner.window, operation=self.operation)
            if self.companion:
                value['action']['companion'] = self.companion
            if self.application:
                value['action']['application'] = self.application
            if self.workspace:
                value['action']['workspace'] = self.workspace
        if self.actor == 'input':
            value['trigger'] = dict(press=self.press, release=self.release)
        elif self.actor == 'pointer_menu_release':
            value.update(popup_context=self.popup_context, trigger=dict(release=self.release))
        else:
            value.update(invocation=self.invocation, popup_context=self.popup_context)
        return value


class WindowActions:
    def __init__(self, registration, clock=time.monotonic):
        # Sharing this registration also keeps Native AT invocations monotonic
        # across Dock actions, popup openings and window-menu actions.
        self.registration = registration
        self.clock = clock
        self.presses = {}
        self.inflight = {}
        self.last = None

    def prune(self):
        now = self.clock()
        self.presses = {k: v for k, v in self.presses.items() if now < v.started + PENDING_TTL}
        # Keep bounded reply correlation until reply/EOF, as the Dock does.
        # Expiring it while a live menu awaits a rejection would strand its UI.

    def disconnect(self):
        self.presses.clear()
        self.inflight.clear()

    def reject(self, error):
        self.last = dict(event='local_rejection', reason=str(error), sent=False)

    def _ready(self, owner):
        self.prune()
        if not self.registration.epoch or not self.registration.generation:
            raise ActionError('shell_unavailable')
        if (not isinstance(owner, MenuOwner) or not owner.popup or not owner.item
                or owner.generation <= 0 or owner.opening <= 0
                or not canonical_u64(owner.window)):
            raise ActionError('menu_owner_unavailable')
        if len(self.inflight) >= PENDING_LIMIT:
            raise ActionError('action_capacity')

    def begin(self, owner, receipt, operation='activate', companion='', application='', workspace=''):
        self._ready(owner)
        if operation not in OPERATIONS:
            raise ActionError('unsupported_window_operation')
        if not canonical_u64(receipt):
            raise ActionError('receipt_unavailable')
        if len(self.presses) >= PENDING_LIMIT:
            raise ActionError('action_capacity')
        handle = uuid.uuid4().hex
        self.presses[handle] = WindowPress(handle, self.registration.epoch,
            self.registration.generation, owner, receipt, self.clock(), operation, companion, application, workspace)
        return handle

    def cancel(self, handle):
        self.presses.pop(handle, None)

    def cancel_opening(self, popup, generation):
        self.presses = {key: press for key, press in self.presses.items()
                        if (press.owner.popup, str(press.owner.generation)) != (popup, generation)}

    def finish(self, handle, owner, release, operation='activate'):
        self.prune()
        press = self.presses.pop(handle, None)
        if press is None:
            raise ActionError('press_unavailable')
        self._ready(owner)
        if press.owner != owner:
            raise ActionError('menu_owner_changed')
        if press.operation != operation:
            raise ActionError('window_operation_changed')
        if (press.epoch, press.generation) != (self.registration.epoch, self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        if not canonical_u64(release):
            raise ActionError('receipt_unavailable')
        return WindowAction(press.action_id, press.epoch, press.generation, press.owner,
                            'input', press.started, press.receipt, release, operation=press.operation,
                            companion=press.companion, application=press.application, workspace=press.workspace)

    def accessible(self, owner, context, operation='activate', companion='', application='', workspace=''):
        self._ready(owner)
        if operation not in OPERATIONS:
            raise ActionError('unsupported_window_operation')
        if not self.registration.native_accessibility:
            raise ActionError('native_accessibility_unavailable')
        if not canonical_u64(context):
            raise ActionError('popup_context_unavailable')
        if self.registration.invocation == U64_MAX:
            raise ActionError('invocation_exhausted')
        self.registration.invocation += 1
        return WindowAction(uuid.uuid4().hex, self.registration.epoch,
            self.registration.generation, owner, 'native_accessibility', self.clock(),
            invocation=str(self.registration.invocation), popup_context=context, operation=operation,
            companion=companion, application=application, workspace=workspace)

    def pointer_release(self, owner, context, receipt, operation, companion='', application='', workspace=''):
        self._ready(owner)
        if operation not in OPERATIONS:
            raise ActionError('unsupported_window_operation')
        if not canonical_u64(context) or not canonical_u64(receipt):
            raise ActionError('pointer_menu_release_unavailable')
        return WindowAction(uuid.uuid4().hex, self.registration.epoch, self.registration.generation,
                            owner, 'pointer_menu_release', self.clock(), release=receipt,
                            popup_context=context, operation=operation, companion=companion,
                            application=application, workspace=workspace)

    def submitted(self, request_id, action):
        self._ready(action.owner)
        if (action.epoch, action.generation) != (self.registration.epoch, self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        self.inflight[request_id] = action
        self.last = dict(event='submitted', action_id=action.action_id, actor=action.actor,
                         operation=action.operation,
                         window=action.owner.window, popup=action.owner.popup,
                         opening=str(action.owner.opening), popup_context=action.popup_context)

    def reply(self, request_id, message):
        self.prune()
        action = self.inflight.pop(request_id, None)
        if action is None:
            return None
        if message.get('epoch') != action.epoch or message.get('action_id') != action.action_id:
            raise ActionError('action_reply_mismatch')
        self.last = dict(event='reply', action_id=action.action_id, actor=action.actor,
                         operation=action.operation,
                         window=action.owner.window, popup=action.owner.popup,
                         opening=str(action.owner.opening), status=message.get('status'),
                         action_state=message.get('action_state'), reason=message.get('reason'),
                         consumed=message.get('consumed'), replayed=message.get('replayed'))
        if action.companion:
            self.last['companion'] = action.companion
        if action.application:
            self.last['application'] = action.application
        if action.workspace:
            self.last['workspace'] = action.workspace
        return action

    def snapshot(self):
        self.prune()
        return dict(pending=len(self.presses), inflight=len(self.inflight),
                    limit=PENDING_LIMIT, ttl_ms=int(PENDING_TTL * 1000), last=self.last)
