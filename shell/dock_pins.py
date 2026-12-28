"""Persistent Dock preferences keyed by installed desktop entry."""
from pathlib import Path

from desktop_catalog import SESSION_BROWSER_ID, identity_error
from profile_record import read_private_json, write_private_json


class DockPins:
    def __init__(self, config_home):
        self.path = Path(config_home)/'luma/dock-pins.json'
        self.entries = []
        self.error = ''
        try:
            record = read_private_json(self.path, 2 * 1024 * 1024)
            if (not isinstance(record, dict) or set(record) != {'version', 'entries'}
                    or type(record['version']) is not int or record['version'] != 1
                    or not isinstance(record['entries'], list)):
                raise ValueError('Invalid Dock preferences')
            entries = record['entries']
            if any(not isinstance(entry, str) or identity_error(entry, entry) for entry in entries):
                raise ValueError('Invalid pinned desktop entry')
            if len(set(entries)) != len(entries):
                raise ValueError('Duplicate pinned desktop entry')
            self.entries = entries
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            self.error = 'Saved Dock pins could not be read.'

    def set(self, entry, pinned):
        if self.error:
            return self.error
        if pinned and entry == SESSION_BROWSER_ID:
            return 'Choose an installed browser launcher instead.'
        if pinned == (entry in self.entries):
            return ''
        updated = [*self.entries, entry] if pinned else [value for value in self.entries if value != entry]
        return self._save(updated)

    def move(self, entry, neighbor, direction):
        if self.error:
            return self.error
        if direction not in (-1, 1) or entry not in self.entries:
            return 'The pinned order changed. Reopen the Dock menu.'
        index = self.entries.index(entry)
        adjacent = index + direction
        if not 0 <= adjacent < len(self.entries) or self.entries[adjacent] != neighbor:
            return 'The pinned order changed. Reopen the Dock menu.'
        return self.place(entry, neighbor, direction > 0, tuple(self.entries))

    def move_to_edge(self, entry, anchor, direction):
        if self.error:
            return self.error
        changed = 'The pinned order changed. Reopen the Dock menu.'
        if direction not in (-1, 1) or entry not in self.entries:
            return changed
        edge = 0 if direction < 0 else len(self.entries) - 1
        if self.entries[edge] != anchor or abs(self.entries.index(entry) - edge) < 2:
            return changed
        return self.place(entry, anchor, direction > 0, tuple(self.entries))

    def place(self, entry, anchor, after, original):
        if self.error:
            return self.error
        if tuple(self.entries) != original or entry not in self.entries or anchor not in self.entries:
            return 'The pinned order changed. Drag the item again.'
        if entry == anchor:
            return ''
        updated = [value for value in self.entries if value != entry]
        updated.insert(updated.index(anchor) + int(after), entry)
        return self._save(updated) if updated != self.entries else ''

    def remove_dragged(self, entry, original):
        if tuple(self.entries) != original:
            return 'The pinned order changed. Drag the item again.'
        return self.set(entry, False)

    def insert_dragged(self, entry, anchor, after, original):
        if self.error:
            return self.error
        if entry == SESSION_BROWSER_ID:
            return 'Choose an installed browser launcher instead.'
        if tuple(self.entries) != original or entry in self.entries:
            return 'The pinned order changed. Drag the item again.'
        if not original and not anchor:
            return self.set(entry, True)
        if anchor not in self.entries:
            return 'The pinned order changed. Drag the item again.'
        updated = self.entries.copy()
        updated.insert(updated.index(anchor) + int(after), entry)
        return self._save(updated)

    def _save(self, updated):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json(self.path, dict(version=1, entries=updated))
        except OSError:
            return 'Could not save Dock pins.'
        self.entries = updated
        return ''
