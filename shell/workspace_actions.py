"""Workspace commands retain the original revision, target and input pair."""
from dataclasses import replace
import uuid
from actions import ActionError, canonical_u64, PENDING_LIMIT, U64_MAX
from switcher_actions import PreviewActions, PreviewAction


def operation(state, command, destination, window, name=''):
    revision = state.get('revision')
    if not canonical_u64(revision):raise ActionError('workspace_unavailable')
    ids = {entry['id'] for entry in state.get('entries', [])}
    spec = dict(type='workspace', revision=revision, operation=command)
    if command in ('show_window_overview', 'show_application_overview'):
        overview_revision = state.get('overview_revision')
        if overview_revision != '0' and not canonical_u64(overview_revision):
            raise ActionError('overview_unavailable')
        spec['overview_revision'] = overview_revision
        if command == 'show_application_overview':
            if not canonical_u64(window):
                raise ActionError('target_unavailable')
            spec['window'] = window
        return tuple(spec.items())
    if command in ('switch','close','move','rename'):
        if destination not in ids:raise ActionError('workspace_unavailable')
        spec['workspace'] = destination
    elif command not in ('create', 'show_desktop', 'hide_desktop'):raise ActionError('unsupported_workspace_operation')
    if command == 'move':
        if not canonical_u64(window):raise ActionError('target_unavailable')
        spec['window'] = window
    if command == 'rename':
        if not isinstance(name, str) or len(name) > 64 or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in name):
            raise ActionError('invalid_workspace_name')
        spec['name'] = name
    return tuple(spec.items())


class WorkspaceActions(PreviewActions):
    def begin(self, state, command, destination, window, receipt, name=''):
        self.ready()
        spec = operation(state, command, destination, window, name)
        if not canonical_u64(receipt):raise ActionError('receipt_unavailable')
        if len(self.presses) >= PENDING_LIMIT:raise ActionError('action_capacity')
        handle = uuid.uuid4().hex
        self.presses[handle] = PreviewAction(handle,self.registration.epoch,self.registration.generation,
            spec,'input',self.clock(),press=receipt)
        return handle

    def finish(self, handle, state, receipt):
        self.ready()
        action=self.presses.pop(handle,None)
        if action is None:raise ActionError('press_unavailable')
        spec=dict(action.operation)
        if action.operation != operation(state,spec['operation'],spec.get('workspace',''),spec.get('window',''),spec.get('name','')):
            raise ActionError('workspace_changed')
        if (action.epoch,action.shell_generation)!=(self.registration.epoch,self.registration.generation):
            raise ActionError('shell_generation_mismatch')
        if not canonical_u64(receipt):raise ActionError('receipt_unavailable')
        return replace(action,release=receipt)

    def accessible(self,state,command,destination,window,name=''):
        self.ready()
        spec=operation(state,command,destination,window,name)
        if not self.registration.native_accessibility:raise ActionError('native_accessibility_unavailable')
        if self.registration.invocation==U64_MAX:raise ActionError('invocation_exhausted')
        self.registration.invocation+=1
        return PreviewAction(uuid.uuid4().hex,self.registration.epoch,self.registration.generation,
            spec,'native_accessibility',self.clock(),invocation=str(self.registration.invocation))

    def pointer_release(self, state, command, destination, window, context, receipt, name=''):
        self.ready()
        spec = operation(state, command, destination, window, name)
        if not canonical_u64(context) or not canonical_u64(receipt):
            raise ActionError('pointer_menu_release_unavailable')
        return PreviewAction(uuid.uuid4().hex, self.registration.epoch, self.registration.generation,
            spec, 'pointer_menu_release', self.clock(), release=receipt, popup_context=context)

    def reply(self, request_id, message):
        action=self.inflight.get(request_id)
        super().reply(request_id,message)
        return action
