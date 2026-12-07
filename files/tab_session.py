"""Save tabs and navigation for each managed Files window."""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import uuid

from PySide6.QtCore import QObject, Signal

from application_content import FIELDS, file_identity
from profile_record import read_private_json, write_private_json


MAX_TABS = 16
MAX_WINDOWS = 8
MAX_PATH_BYTES = 4096
MAX_HISTORY_ENTRIES = 512
MAX_HISTORY_BYTES = 32 * 1024
MAX_SELECTION_ITEMS = 256
MAX_SELECTION_BYTES = 64 * 1024
MAX_RECORD_BYTES = MAX_WINDOWS * (MAX_TABS * (MAX_HISTORY_BYTES + MAX_SELECTION_BYTES + 128) + 512)
WINDOW_IDENTITY = re.compile('[0-9a-f]{32}')


def read_selected_entry(value):
    if not isinstance(value, dict) or set(value) != {'name', 'identity'}:
        raise ValueError('Invalid Files selection entry')
    name = value['name']
    if (not isinstance(name, str) or name in ('', '.', '..') or '/' in name
            or '\0' in name or len(os.fsencode(name)) >= MAX_PATH_BYTES):
        raise ValueError('Invalid Files selection name')
    return name, file_identity(value['identity'])


def selected_entry_value(entry):
    if entry is not None:
        name, identity = entry
        return dict(name=name, identity=dict(zip(FIELDS, identity)))
    return None


@dataclass(frozen=True)
class SelectionState:
    items: tuple = ()
    focus: tuple | None = None
    anchor: tuple | None = None

    def public(self):
        return dict(items=[selected_entry_value(entry) for entry in self.items],
                    focus=selected_entry_value(self.focus), anchor=selected_entry_value(self.anchor))

    @classmethod
    def read(cls, value):
        if (not isinstance(value, dict) or set(value) != {'items', 'focus', 'anchor'}
                or not isinstance(value['items'], list) or len(value['items']) > MAX_SELECTION_ITEMS
                or len(json.dumps(value, ensure_ascii=True)) > MAX_SELECTION_BYTES):
            raise ValueError('Invalid Files selection')
        items = tuple(read_selected_entry(entry) for entry in value['items'])
        if len({name for name, _ in items}) != len(items):
            raise ValueError('Duplicate Files selection entry')
        return cls(items, *(read_selected_entry(value[key]) if value[key] is not None else None
                            for key in ('focus', 'anchor')))

    def bounded(self):
        if len(json.dumps(self.public(), ensure_ascii=True)) > MAX_SELECTION_BYTES:
            return SelectionState(focus=self.focus, anchor=self.anchor)
        return self


@dataclass(frozen=True)
class TabState:
    history: tuple
    position: int
    hidden: bool = False
    sort: int = 0
    descending: bool = False
    selection: SelectionState | None = None

    def public(self):
        value = dict(history=self.history, position=self.position)
        if self.hidden or self.sort or self.descending or self.selection is not None:
            value['view'] = dict(hidden=self.hidden, sort=self.sort, descending=self.descending,
                                 selection=self.selection.public() if self.selection is not None else None)
        return value


def valid_path(path):
    if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
        return False
    try:
        return len(os.fsencode(path)) < MAX_PATH_BYTES
    except UnicodeError:
        return False


def read_legacy_tabs(state):
    paths, active = state['paths'], state['active']
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_TABS
            or not all(map(valid_path, paths)) or type(active) is not int or not 0 <= active < len(paths)):
        raise ValueError('Invalid Files tab state')
    return tuple(TabState((path,), 0) for path in paths), active


def path_size(path):
    # Count the escaped bytes and a separator for the private JSON writer.
    return len(json.dumps(path, ensure_ascii=True)) + 2 if valid_path(path) else None


def read_navigation(state, *, saved_view):
    tabs, active = state['tabs'], state['active']
    if (not isinstance(tabs, list) or not 1 <= len(tabs) <= MAX_TABS
            or type(active) is not int or not 0 <= active < len(tabs)):
        raise ValueError('Invalid Files tab state')
    result = []
    for tab in tabs:
        fields = {'history', 'position'}
        if (not isinstance(tab, dict)
                or (set(tab) != fields and (not saved_view or set(tab) != fields | {'view'}))):
            raise ValueError('Invalid Files tab navigation')
        history, position = tab['history'], tab['position']
        if (not isinstance(history, list) or not 1 <= len(history) <= MAX_HISTORY_ENTRIES
                or type(position) is not int or not 0 <= position < len(history)):
            raise ValueError('Invalid Files tab history position')
        sizes = [path_size(path) for path in history]
        if None in sizes or sum(sizes) > MAX_HISTORY_BYTES:
            raise ValueError('Invalid or oversized Files tab history')
        view = tab.get('view')
        if 'view' in tab:
            if (not isinstance(view, dict) or set(view) != {'hidden', 'sort', 'descending', 'selection'}
                    or type(view['hidden']) is not bool or type(view['descending']) is not bool
                    or type(view['sort']) is not int or not 0 <= view['sort'] < 4):
                raise ValueError('Invalid Files tab view')
            selection = SelectionState.read(view['selection']) if view['selection'] is not None else None
            result.append(TabState(tuple(history), position, view['hidden'], view['sort'], view['descending'], selection))
        else:
            result.append(TabState(tuple(history), position))
    return tuple(result), active


def bounded_history(history, position):
    """Keep a contiguous slice around the current location within the disk budget."""
    budget = MAX_HISTORY_BYTES - path_size(history[position])
    start, stop = position, position + 1
    before, after = start > 0, stop < len(history)
    while before or after:
        if before:
            size = path_size(history[start - 1])
            if size is not None and size <= budget:
                start -= 1
                budget -= size
                before = start > 0
            else:
                before = False
        if after:
            size = path_size(history[stop])
            if size is not None and size <= budget:
                stop += 1
                budget -= size
                after = stop < len(history)
            else:
                after = False
    return tuple(history[start:stop]), position - start


class TabSession(QObject):
    changed = Signal()

    def __init__(self, path, *, restore):
        super().__init__()
        self.path = Path(path)
        self.saved = {}
        self.saved_identities = {}
        self.error = ''
        self.writable = True
        self.unsaved = set()
        try:
            self.saved, self.saved_identities = self.load()
        except (OSError, ValueError, RecursionError):
            self.error = 'The saved Files tabs could not be read. The original record was kept.'
            self.writable = False
        self.windows = dict(self.saved) if restore else {}
        self.identities = dict(self.saved_identities) if restore else {}
        for slot in self.windows:
            self.identity(slot, legacy_primary=slot == 1)

    def load(self):
        try:
            value = read_private_json(self.path, MAX_RECORD_BYTES)
        except FileNotFoundError:
            return {}, {}
        version = value.get('version') if isinstance(value, dict) else None
        if type(version) is not int:
            raise ValueError('Unknown Files tab record format')
        if version == 1 and set(value) == {'version', 'paths', 'active'}:
            return {1: read_legacy_tabs(value)}, {1: ''}
        if version not in (2, 3, 4, 5) or set(value) != {'version', 'windows'}:
            raise ValueError('Unknown Files tab record format')
        windows = value['windows']
        if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
            raise ValueError('Invalid Files window list')
        result, identities = {}, {}
        fields = {'slot', 'active', 'tabs' if version >= 4 else 'paths'}
        if version >= 3:
            fields.add('identity')
        for window in windows:
            if not isinstance(window, dict) or set(window) != fields:
                raise ValueError('Invalid Files window record')
            slot = window['slot']
            if type(slot) is not int or not 1 <= slot <= MAX_WINDOWS or slot in result:
                raise ValueError('Invalid Files window slot')
            identity = window.get('identity', '')
            if version >= 3 and (not isinstance(identity, str)
                                 or not ((slot == 1 and identity == '') or WINDOW_IDENTITY.fullmatch(identity))):
                raise ValueError('Invalid Files window identity')
            if identity or slot == 1:
                identities[slot] = identity
            result[slot] = read_navigation(window, saved_view=version == 5) if version >= 4 else read_legacy_tabs(window)
        return result, identities

    def identity(self, slot, *, legacy_primary):
        if slot not in self.identities:
            self.identities[slot] = '' if legacy_primary else uuid.uuid4().hex
        return self.identities[slot]

    def report(self, error):
        if error != self.error:
            self.error = error
            self.changed.emit()

    def warning(self, slot):
        if slot in self.unsaved:
            return 'A folder path is too long to save the tabs for this Files window.'
        return self.error

    def update(self, slot, tabs, active):
        self.update_windows({slot: (tabs, active)})

    def update_windows(self, windows):
        if not self.writable:
            return
        unsaved = {slot for slot, (tabs, _) in windows.items()
                   if not all(valid_path(tab.history[tab.position]) for tab in tabs)}
        self.unsaved.difference_update(windows)
        self.unsaved.update(unsaved)
        if unsaved:
            return
        for slot, (tabs, active) in windows.items():
            saved = []
            for tab in tabs:
                history, position = bounded_history(tab.history, tab.position)
                saved.append(replace(tab, history=history, position=position))
            self.windows[slot] = (tuple(saved), active)
        self.save()

    def close(self, slot):
        self.unsaved.discard(slot)
        self.identities.pop(slot, None)
        if self.writable and slot in self.windows:
            del self.windows[slot]
            self.save()

    def save(self):
        identities = {slot: self.identities[slot] for slot in self.windows}
        if self.windows == self.saved and identities == self.saved_identities and not self.error:
            return
        value = dict(version=5, windows=[
            dict(slot=slot, active=active, identity=identities[slot],
                 tabs=[tab.public() for tab in tabs])
            for slot, (tabs, active) in self.windows.items()
        ])
        try:
            write_private_json(self.path, value)
        except OSError:
            self.report('The Files windows and tabs could not be saved.')
        else:
            self.saved = dict(self.windows)
            self.saved_identities = identities
            self.report('')
