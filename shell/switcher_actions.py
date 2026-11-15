"""Capture exact switcher selections before queued QML callbacks can change them."""
from dataclasses import asdict, dataclass

from actions import ActionError, DockAction, identity_string


def selection(state):
    if not state.get('active'):
        raise ActionError('switcher_unavailable')
    generation = identity_string(state.get('generation'))
    entry = identity_string(state.get('selected'))
    selected = next((row for row in state.get('entries', [])
                     if identity_string(row.get('id')) == entry), {})
    window = identity_string(selected.get('window'))
    if not generation or not entry or not window:
        raise ActionError('switcher_selection_unavailable')
    return generation, entry, window


@dataclass(frozen=True)
class SwitcherConfirmation(DockAction):
    switcher_generation: str = ''
    entry: str = ''

    def message(self):
        value = super().message()
        value['action'] = dict(type='confirm_switcher', generation=self.switcher_generation,
                               entry=self.entry, window=self.application)
        return value


class SwitcherConfirmations:
    def __init__(self, registration):
        self.registration = registration
        self.pending = {}

    def begin(self, state, receipt):
        self.pending = {key: value for key, value in self.pending.items()
                        if key in self.registration.presses}
        captured = selection(state)
        handle = self.registration.begin(captured[2], receipt)
        self.pending[handle] = captured
        return handle

    def cancel(self, handle):
        self.pending.pop(handle, None)
        self.registration.cancel(handle)

    def finish(self, handle, state, receipt):
        captured = self.pending.pop(handle, None)
        if captured is None:
            raise ActionError('press_unavailable')
        try:
            if captured != selection(state):
                raise ActionError('switcher_selection_changed')
            base = self.registration.finish(handle, receipt)
        except ActionError:
            self.registration.cancel(handle)
            raise
        return SwitcherConfirmation(**asdict(base), switcher_generation=captured[0], entry=captured[1])

    def accessible(self, state):
        generation, entry, window = selection(state)
        base = self.registration.accessible(window)
        return SwitcherConfirmation(**asdict(base), switcher_generation=generation, entry=entry)
