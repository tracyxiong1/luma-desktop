"""Keep tab and favorite delegate identities while entries change."""
from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt


class TabModel(QAbstractListModel):
    EntryRole = int(Qt.UserRole) + 1

    def __init__(self, entries, parent):
        super().__init__(parent)
        self.entries = entries

    def roleNames(self):
        return {self.EntryRole: b'tabEntry'}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role == self.EntryRole and 0 <= index.row() < len(self.entries):
            return self.entries[index.row()]
        return None

    def update(self, entries):
        identities = {entry['id'] for entry in entries}
        existing = {entry['id'] for entry in self.entries}
        root = QModelIndex()
        for row in range(len(self.entries) - 1, -1, -1):
            if self.entries[row]['id'] not in identities:
                self.beginRemoveRows(root, row, row)
                self.entries.pop(row)
                self.endRemoveRows()
        for row, entry in enumerate(entries):
            if entry['id'] not in existing:
                self.beginInsertRows(root, row, row)
                self.entries.insert(row, entry)
                self.endInsertRows()
            elif self.entries[row] != entry:
                self.entries[row] = entry
                index = self.index(row)
                self.dataChanged.emit(index, index, [self.EntryRole])

    def move(self, source, destination):
        root = QModelIndex()
        before = destination + int(destination > source)
        self.beginMoveRows(root, source, source, root, before)
        self.entries.insert(destination, self.entries.pop(source))
        self.endMoveRows()


class FavoriteModel(QAbstractListModel):
    EntryRole = int(Qt.UserRole) + 1

    def __init__(self, entries, parent):
        super().__init__(parent)
        self.entries = entries

    def roleNames(self):
        return {self.EntryRole: b'favoriteEntry'}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role == self.EntryRole and 0 <= index.row() < len(self.entries):
            return self.entries[index.row()]
        return None

    def update(self, entries):
        # The encoded path is the identity. Its label and display path are
        # immutable, so reordering a favorite can keep its original delegate.
        wanted = {entry['key'] for entry in entries}
        root = QModelIndex()
        for row in range(len(self.entries) - 1, -1, -1):
            if self.entries[row]['key'] not in wanted:
                self.beginRemoveRows(root, row, row)
                self.entries.pop(row)
                self.endRemoveRows()
        for row, entry in enumerate(entries):
            if row < len(self.entries) and self.entries[row] == entry:
                continue
            if entry in self.entries:
                source = self.entries.index(entry, row + 1)
                self.beginMoveRows(root, source, source, root, row)
                self.entries.insert(row, self.entries.pop(source))
                self.endMoveRows()
            else:
                self.beginInsertRows(root, row, row)
                self.entries.insert(row, entry)
                self.endInsertRows()
