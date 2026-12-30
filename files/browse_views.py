"""Read-only adjacent folders and an inline preview for a Files window."""
from pathlib import Path
import stat

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from preview import Preview


def folder_identities(row):
    """Compare the entry and destination separately for linked folders."""
    if not (row and row['directory'] and row.get('_identity')):
        return None
    entry = {key: row['_identity'][key] for key in ('dev', 'ino')}
    return entry, row.get('_directory_identity') if row.get('link') else entry


class InlinePreview(Preview):
    image_provider = 'file-selection'

    def selected(self):
        row = self.browser.sole_selection()
        if row and row.get('readable') and self.can_preview_row(row):
            target = row.get('_target_identity') or row['_identity']
            if stat.S_ISREG(target['mode']):
                return row
        return None

    def selection_changed(self):
        # Clear the old pixels immediately. BrowseViews waits for the user to
        # stop stepping through a folder before starting the next renderer.
        if self.opened:
            row = self.selected()
            if not row or self.signature(row) != self._signature:
                self.close()


class BrowseViews(QObject):
    changed = Signal()

    def __init__(self, browser):
        super().__init__(browser)
        self.browser = browser
        self.preview = InlinePreview(browser, None)
        self.preview.settled.connect(browser.taskSettled)
        self._demand = ''
        self._sides = {}
        self._retiring = set()
        self._revision = 0
        self._delay = QTimer(self, singleShot=True, interval=120)
        self._delay.timeout.connect(self._populate)
        browser.changed.connect(self._sync)

    @Slot(str)
    def configure(self, demand):
        if self.browser._closing or demand == self._demand:
            return
        self._demand = demand
        if not demand:
            self._cancel()
        else:
            self._sync()

    def _paths(self):
        tab = self.browser.current
        paths = {}
        if self._demand.startswith('columns') and not tab.loading and tab.directory_identity:
            path = Path(tab.path)
            if self._demand == 'columns-wide' and path != path.parent and not self.browser.atHome:
                paths['parent'] = str(path.parent)
            row = self.browser.sole_selection()
            if folder_identities(row) and row['readable']:
                paths['child'] = row['_path']
        return paths

    def _sync(self):
        if not self._demand:
            return
        self._delay.stop()
        paths = self._paths()
        for role, side in tuple(self._sides.items()):
            if paths.get(role) != side.current.path or side.showHidden != self.browser.showHidden:
                self._retire(role)
        if len(paths) > len(self._sides) or (not self.preview.opened and self.preview.selected()):
            self._delay.start()
        self._invalidate()

    def _populate(self):
        if not self._demand or self.browser._closing:
            return
        for role, path in self._paths().items():
            if role in self._sides:
                continue
            # Use the regular watched reader with the folder's own sort.
            # Passive columns own no opener, task queue or session state.
            side = type(self.browser)(path, tools=False, column=True, folder_sorts=self.browser._folder_sorts)
            side.setParent(self)
            side.current.hidden = self.browser.showHidden
            self._sides[role] = side
            side.changed.connect(self._invalidate)
        if not self.preview.opened:
            self.preview.showSelected()
        self._invalidate()

    def _invalidate(self):
        self._revision += 1
        self.changed.emit()

    @Property(int, notify=changed)
    def revision(self):
        return self._revision

    @Property('QVariantMap', notify=changed)
    def selection(self):
        row = self.browser.sole_selection() if self._demand else None
        return self.browser.visible_row(row) if row else {}

    @Property(QObject, notify=changed)
    def parentColumn(self):
        return self._sides.get('parent')

    @Property(int, notify=changed)
    def parentIndex(self):
        side = self.parentColumn
        if side is None or side.busy:
            return -1
        tab = self.browser.current
        index = side.current.row_position(Path(tab.path).name, -1)
        expected = tab.directory_entry_identity, tab.directory_identity
        if index >= 0 and folder_identities(side.current.rows[index]) == expected:
            return index
        return -1

    @Property(QObject, notify=changed)
    def childColumn(self):
        side = self._sides.get('child')
        if side is not None and not side.busy and not side.error:
            tab = side.current
            if (tab.directory_entry_identity, tab.directory_identity) != folder_identities(self.browser.sole_selection()):
                return None
        return side

    @Slot(bool, int, int, result=bool)
    def choose(self, parent, index, revision):
        if revision != self._revision or self.browser._closing or self.browser.busy:
            return False
        side = self.parentColumn if parent else self.childColumn
        if not side or side.busy or not 0 <= index < len(side.current.rows):
            return False
        entry = side.selection_entry(side.current.rows[index])
        if not entry:
            return False
        # Navigation rechecks the raw name and full stat identity when the
        # real model loads. Only that model accepts opens or mutations.
        self.browser.navigate(side.current.path, reveal_entry=entry)
        return True

    def _retire(self, role):
        side = self._sides.pop(role)
        side.changed.disconnect(self._invalidate)
        self._retiring.add(side)
        side.closeReady.connect(self._retired)
        side.shutdown()

    @Slot()
    def _retired(self):
        side = self.sender()
        if side in self._retiring:
            self._retiring.remove(side)
            side.deleteLater()
            self.browser.taskSettled()

    @property
    def quiet(self):
        return not self._sides and not self._retiring and self.preview.quiet

    @Slot(result='QVariantMap')
    def diagnostics(self):
        row = self.preview.selected() if self.preview.opened else None
        return dict(quiet=self.quiet and not self._delay.isActive(),
                    current=bool(row and self.preview.signature(row) == self.preview._signature))

    def _cancel(self):
        self._demand = ''
        self._delay.stop()
        for role in tuple(self._sides):
            self._retire(role)
        if self.preview.opened:
            self.preview.close()
        self._invalidate()

    def shutdown(self):
        self._cancel()
        self.preview.shutdown()
