"""Independent native Files application; directory I/O stays in scan workers."""
import argparse
from bisect import bisect_left, insort
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import chain, islice
import json
import os
from pathlib import Path
import socket
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from qt_runtime import preload_python_gui
from desktop_package import activate
PROJECT_QT_GUI = preload_python_gui() is not None
activate()

from luma.files.models import FavoriteModel, TabModel

from PySide6.QtCore import (
    QAbstractListModel, QEvent, QModelIndex, QObject, Property, QProcess, QSocketNotifier, Qt, QTimer, QUrl,
    Signal, Slot,
)
from PySide6.QtGui import QAccessible, QAccessibleEvent, QFont, QFontMetricsF, QGuiApplication, QKeySequence, QShortcut, QTextLayout, QTextOption
from PySide6.QtQml import QQmlApplicationEngine
from application_content import FIELDS
from collaboration_files import SOCKET_NAME, endpoint
from standard_folders import LOCATIONS, SIDEBAR_LOCATIONS, standard_folders
from appearance import Appearance
from menu_translations import FilesTranslator
from font_profile import take_files_profile
from atspi_announcements import announcement_listeners
from desktop_catalog import normalize_uri
from filename_jump import find_name_prefix, fold_name
from output_observer import OutputObserver
from profile_record import read_private_json, write_private_json
from scan import display, size_label
from tab_session import (
    MAX_HISTORY_ENTRIES, MAX_NAME_FILTER_LENGTH, MAX_SELECTION_ITEMS, MAX_TABS, MAX_WINDOWS,
    SelectionState, TabSession, TabState, bounded_history, read_selected_entry, valid_path,
)
from tasks import FileTasks
from file_clipboard import FileClipboard, MAX_FILES
from favorites import Favorites
from preview import Preview
from browse_views import BrowseViews
from thumbnails import ThumbnailImages, Thumbnails, thumbnail_request
from open_content import OpenContent
from folder_search import FolderSearch
from window_placement_client import WindowPlacement
from folder_drop import FolderDrop
import shiboken6


MAX_HISTORY_VIEWS = 16
ICON_SIZES = ('small', 'medium', 'large')
VIEW_MODES = ('list', 'icons', 'columns', 'gallery')
# Name fills the space left by Kind, Modified and Size.
COLUMN_MINIMUMS = (112, 76, 94, 64)


@dataclass
class FavoriteDrop:
    area: QObject
    index: int
    path: str
    target: dict | None = None


@dataclass(frozen=True)
class NavigationProbe:
    path: str
    navigation_revision: int
    selection_revision: int | None = None
    link_identity: dict | None = None
    target_identity: dict | None = None
    result_identity: dict | None = None
    result_completed: Callable[[str], None] | None = None
    directory_only: bool = False


@dataclass(frozen=True)
class VisitView:
    selection: SelectionState | None = None
    name_filter: str = ''


@dataclass(frozen=True)
class ClosedTab:
    index: int
    state: TabState
    history_views: dict[int, VisitView]


class RowIndex(Mapping):
    """Reconcile a scan by original filename, then reuse the positions for navigation."""
    def __init__(self, rows):
        self.rows = rows
        self.positions = {row['_name']: index for index, row in enumerate(rows)}

    def __getitem__(self, name):
        return self.rows[self.positions[name]]

    def __iter__(self):
        return iter(self.positions)

    def __len__(self):
        return len(self.positions)


@dataclass
class Tab:
    identity: int
    history: list
    position: int = 0
    hidden: bool = False
    sort: int = 0
    descending: bool = False
    rows: list = field(default_factory=list)
    selected: str | None = None
    selected_row: int = -1
    selection: set = field(default_factory=set)
    anchor: str | None = None
    error: str = ''
    loading: bool = False
    read_only: bool = False
    directory_identity: dict | None = None
    directory_entry_identity: dict | None = None
    name_max: int = 255
    parent_reveal: tuple[str, dict, dict] | None = None
    breadcrumb_targets: tuple | None = None
    watching: bool = False
    saved_selection: SelectionState | None = None
    selection_pending: bool = False
    selection_dirty: bool = False
    history_views: dict[int, VisitView] = field(default_factory=dict)
    name_filter: str = ''
    unfiltered_rows: tuple | None = None
    row_positions: dict[str, int] | None = field(default=None, init=False)

    def replace_rows(self, rows, positions=None):
        self.rows = rows
        self.row_positions = RowIndex(rows).positions if positions is None else positions
        if not rows:
            self.selection.clear()

    def row_position(self, name, default=None):
        if self.row_positions is not None:
            return self.row_positions.get(name, default)
        # A tab awaiting its reader and synchronous observers of row moves
        # can both see rows without an index.
        return next((i for i, row in enumerate(self.rows) if row['_name'] == name), default)

    def row_named(self, name):
        position = self.row_position(name)
        return self.rows[position] if position is not None else None

    def sparse_lookup(self, names):
        return self.row_positions is not None and len(names) * len(names).bit_length() < len(self.rows)

    def matching_positions(self, names):
        if not names:
            return
        # A few changed rows must be reported in visual order. For large
        # selections a single linear pass avoids sorting the entire directory.
        if self.sparse_lookup(names):
            yield from sorted(self.row_positions[name] for name in names if name in self.row_positions)
        else:
            yield from (i for i, row in enumerate(self.rows) if row['_name'] in names)

    @property
    def path(self):
        return self.history[self.position]

    def snapshot(self):
        return TabState(tuple(self.history), self.position, self.hidden, self.sort, self.descending,
                        self.saved_selection, self.name_filter)

    @classmethod
    def from_state(cls, identity, state):
        return cls(identity, list(state.history), state.position, state.hidden, state.sort, state.descending,
                   saved_selection=state.selection, selection_pending=state.selection is not None,
                   name_filter=state.name_filter)


class BreadcrumbModel(QAbstractListModel):
    currentSymbolChanged = Signal()
    EntryRole = int(Qt.UserRole) + 1

    def __init__(self, path, parent):
        super().__init__(parent)
        self.parts = Path(path).parts
        self.home_parts = Path.home().parts
        self.symbols = {}

    @Property(str, notify=currentSymbolChanged)
    def currentSymbol(self):
        return self.symbols.get(self.parts, '')

    def update_symbols(self, places):
        symbols = {Path(row['path']).parts: row['label'] for row in places
                   if row.get('standard') and row['label'] in SIDEBAR_LOCATIONS}
        if symbols == self.symbols:
            return
        previous = self.currentSymbol
        self.symbols = symbols
        self.dataChanged.emit(self.index(0), self.index(len(self.parts)-1), [self.EntryRole])
        if previous != self.currentSymbol:
            self.currentSymbolChanged.emit()

    def roleNames(self):
        return {self.EntryRole: b'crumbEntry'}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.parts)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role == self.EntryRole and 0 <= index.row() < len(self.parts):
            depth = index.row()
            return dict(label=display(self.parts[depth]), depth=depth,
                        symbol=self.symbols.get(self.parts[:depth+1], ''),
                        home=depth > 0 and self.parts[:depth+1] == self.home_parts)
        return None

    def update(self, path):
        previous = self.currentSymbol
        parts = Path(path).parts
        prefix = 0
        for old, new in zip(self.parts, parts):
            if old != new:
                break
            prefix += 1
        root = QModelIndex()
        if prefix < len(self.parts):
            self.beginRemoveRows(root, prefix, len(self.parts) - 1)
            self.parts = self.parts[:prefix]
            self.endRemoveRows()
        if prefix < len(parts):
            self.beginInsertRows(root, prefix, len(parts) - 1)
            self.parts = parts
            self.endInsertRows()
        if previous != self.currentSymbol:
            self.currentSymbolChanged.emit()


class Browser(QAbstractListModel):
    changed = Signal()
    folderMatches = Signal('QStringList')
    folderChecked = Signal(str)
    addressResolved = Signal()
    nameFilterChanged = Signal()
    renderScaleChanged = Signal()
    pathChanged = Signal()
    tabsChanged = Signal()
    placesChanged = Signal()
    placeTargetsChanged = Signal()
    favoritesChanged = Signal()
    breadcrumbTargetsChanged = Signal('QVariantList')
    tabDropProbeFinished = Signal(int)
    favoriteDropProbeFinished = Signal(QObject, int)
    closeReady = Signal()
    EntryRole = int(Qt.UserRole) + 1
    SelectionRole = int(Qt.UserRole) + 2

    def __init__(self, initial, *, tools=True, column=False, tab_session=None, window_slot=1, file_clipboard=None, reveal=None,
                 favorites=None, initial_tab=None, extra_folders=(), folder_sorts=None):
        super().__init__()
        self._announcement_listeners = announcement_listeners(QGuiApplication.instance())
        self.initial = os.path.abspath(os.path.expanduser(initial))
        self.window_slot = window_slot
        self.window = None
        self._tab_session = tab_session
        self._folder_sorts = folder_sorts
        # Passive columns also compare the directory entry and target identities.
        self._need_targets = tools or column
        self.placement_warning = ''
        saved = tab_session.windows.get(window_slot) if tab_session else None
        if initial_tab is not None:
            self._active = 0
            self._tabs = [initial_tab]
        elif saved:
            tabs, self._active = saved
            self._tabs = [Tab.from_state(identity, state) for identity, state in enumerate(tabs, 1)]
        else:
            folders = [self.initial, *(os.path.abspath(os.path.expanduser(path)) for path in extra_folders)]
            self._tabs = [self.fresh_tab(identity, path) for identity, path in enumerate(folders, 1)]
            self._active = len(self._tabs) - 1
            if reveal is not None:
                self.current.hidden = reveal[0].startswith('.')
                self.current.saved_selection = SelectionState((reveal,), reveal, reveal)
                self.current.selection_pending = True
        self._closed_tabs = deque(maxlen=MAX_TABS)
        self._tab_model = TabModel(self.tab_entries(), self)
        self._crumb_model = BreadcrumbModel(self.current.path, self)
        self._diagnostic_path = None
        destination = os.environ.get('LUMA_FILES_STATE_LOG')
        if tools and destination:
            path = Path(destination)
            if os.environ.get('LUMA_FILES_STATE_PER_PROCESS') == '1':
                path = path.with_stem(f'{path.stem}-{os.getpid()}')
            self._diagnostic_path = (path if window_slot == 1 else
                                     path.with_stem(f'{path.stem}-{window_slot}'))
        self.current.loading = True
        self._next_id, self._generation = len(self._tabs) + 1, 0
        self._navigation_revision = 0
        self._selection_revision = 0
        self._task_entry = None
        self._process = None
        self._tab_probe = None
        self._favorite_probe = self._favorite_reader = None
        self._match_reader = None
        self._address_probe = self._address_reader = None
        self._address_error = ''
        self._readers, self._closing = set(), False
        self._places, self.ui, self.events = [], {}, []
        self._favorites = favorites
        self._favorite_model = FavoriteModel(self.favorites, self)
        self._favorite_error = ''
        if favorites is not None:
            favorites.changed.connect(self.update_favorites)
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(150)
        self._refresh.timeout.connect(self.refresh)
        self._view_checkpoint = QTimer(self, singleShot=True, interval=250)
        self._view_checkpoint.timeout.connect(self.save_tab_state)
        self.preview = Preview(self, file_clipboard) if tools else None
        self.views = BrowseViews(self) if tools else None
        self.tasks = FileTasks(self, file_clipboard) if tools else None
        self.opener = OpenContent(self) if tools else None
        self.folder_search = FolderSearch(self) if tools else None
        if tools:
            self.preview.changed.connect(self.record)
            self.preview.settled.connect(self.taskSettled)
            self.tasks.changed.connect(self.record)
            self.tasks.settled.connect(self.taskSettled)
        if tab_session is not None:
            tab_session.changed.connect(self.changed)
        QTimer.singleShot(0, self.refresh)

    @Property(float, notify=renderScaleChanged)
    def renderScale(self):
        return self.window.devicePixelRatio() if self.window is not None else 1.0

    def eventFilter(self, watched, event):
        if watched is self.window and event.type() == QEvent.Type.DevicePixelRatioChange:
            self.renderScaleChanged.emit()
        return super().eventFilter(watched, event)

    @Slot(QObject)
    def releaseFileDragGrab(self, item):
        from PySide6.QtQuick import QQuickItem
        if (isinstance(item, QQuickItem) and shiboken6.isValid(item)
                and self.window is not None and item.window() == self.window
                and self.window.mouseGrabberItem() == item):
            item.ungrabMouse()

    @property
    def current(self):
        return self._tabs[self._active]

    def tab_by_id(self, identity):
        return next((tab for tab in self._tabs if tab.identity == identity), None)

    def roleNames(self):
        return {self.EntryRole: b'entryInfo', self.SelectionRole: b'entrySelected'}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.current.rows)

    @Slot(int, result='QVariantList')
    def columnSamples(self, column):
        # Include offscreen entries without constructing delegates or thumbnails.
        rows = self.current.rows
        if column == 1:
            return list(dict.fromkeys(row.get('type_label') or row['kind'] for row in rows))
        if column == 2:
            # FileDate formats to the minute. Keep its localised relative dates
            # and C-locale fallback identical to the cells in the view.
            dates = {}
            for row in rows:
                label = row['modified_label']
                if label not in dates:
                    dates[label] = [row['modified'] // 1_000_000 if label != '—' else None, label]
            return list(dates.values())
        return []

    @Slot(str, QFont, float, result=str)
    def wrappedIconCaption(self, name, font, width):
        # Match Text.Wrap so an unbroken build number can use the second line.
        # Qt measures offsets in UTF-16 units. Keep the final suffix intact.
        layout = QTextLayout(name, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        try:
            for index in range(2):
                line = layout.createLine()
                if not line.isValid():
                    return name
                line.setLineWidth(width)
                if line.naturalTextWidth() > width:
                    return ''
                if index == 1:
                    dot = name.rfind('.')
                    if dot > 0 and line.textStart() > len(name[:dot].encode('utf-16-le')) // 2:
                        # The default break falls inside the extension. Both
                        # halves may still fit if we break before its dot.
                        metrics = QFontMetricsF(font)
                        if all(metrics.horizontalAdvance(part) <= width
                               for part in (name[:dot], name[dot:])):
                            return name[:dot] + '\n' + name[dot:]
                        return ''
            if not layout.createLine().isValid():
                return name
            # Keep Qt's first line intact, including complete graphemes.
            # Only shorten the remainder so similar names retain more context.
            split = line.textStart() * 2
            encoded = name.encode('utf-16-le')
            first = encoded[:split].decode('utf-16-le')
            rest = encoded[split:].decode('utf-16-le')
            metrics = QFontMetricsF(font)
            tail = metrics.elidedText(rest, Qt.ElideMiddle, width)
            if dot > 0 and not tail.endswith(name[dot:]):
                tail = metrics.elidedText(rest, Qt.ElideLeft, width)
            return first + '\n' + tail
        finally:
            layout.endLayout()

    @Slot(QFont, int, result=int)
    def fittedNameWidth(self, font, limit):
        metrics = QFontMetricsF(font)
        widest = 0
        for row in self.current.rows:
            widest = max(widest, metrics.horizontalAdvance(row['name']))
            if widest >= limit:
                return limit
        return min(limit, int(widest + 1))

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.current.rows):
            return None
        row = self.current.rows[index.row()]
        if role == self.SelectionRole:
            return row['_name'] in self.current.selection
        if role == self.EntryRole:
            thumbnail = thumbnail_request(row)
            return dict(self.visible_row(row),
                        modifiedMs=row['modified'] // 1_000_000 if row['modified_label'] != '—' else None,
                        thumbnailKey=thumbnail[0] if thumbnail else '')
        return None

    @staticmethod
    def visible_row(row):
        return {key: value for key, value in row.items() if not key.startswith('_')}

    @Property(str, notify=pathChanged)
    def path(self): return display(self.current.path)

    @Property(bool, notify=pathChanged)
    def atHome(self):
        return Path(self.current.path) == Path.home()

    @Property(str, notify=changed)
    def locationLabel(self):
        return self.location_label(self.current.path)

    def location_label(self, directory):
        path = Path(directory)
        home = Path.home()
        if path == home:
            return self.tr("Home")
        if path.is_relative_to(home):
            return display("~/" + str(path.relative_to(home)))
        return display(directory)

    @Property(str, notify=nameFilterChanged)
    def nameFilter(self): return self.current.name_filter

    @Property(QObject, constant=True)
    def crumbModel(self):
        return self._crumb_model

    def tab_entries(self):
        tabs = [dict(id=tab.identity, title=display(Path(tab.path).name or '/'), path=display(tab.path),
                     location=self.location_label(tab.path), home=Path(tab.path) == Path.home())
                for tab in self._tabs]
        titles = Counter(tab['title'] for tab in tabs)
        paths = Counter(tab['path'] for tab in tabs)
        parents = defaultdict(set)
        for tab in tabs:
            if titles[tab['title']] > 1:
                parent = Path(tab['path']).parent
                parents[(tab['title'], parent.name)].add(parent)
        for index, tab in enumerate(tabs):
            title = tab['title']
            name = title
            if titles[title] > 1 and tab['path'] != '/':
                parent = Path(tab['path']).parent
                location = str(parent) if len(parents[(title, parent.name)]) > 1 else (parent.name or '/')
                name = f'{title}, in {location}'
            if paths[tab['path']] > 1:
                name = f'{name}, tab {index + 1}'
            tab['accessible_name'] = name
        return tabs

    @Property('QVariantList', notify=tabsChanged)
    def tabs(self): return self._tab_model.entries

    @Property(QObject, constant=True)
    def tabModel(self): return self._tab_model

    @Property(int, notify=changed)
    def activeTab(self): return self._active

    @Property(int, notify=changed)
    def activeTabId(self): return self.current.identity

    @Property(bool, notify=changed)
    def hasClosedTabs(self): return bool(self._closed_tabs)

    @Property(bool, notify=changed)
    def canAddTab(self): return len(self._tabs) < MAX_TABS and not self._closing

    @Property(bool, notify=changed)
    def canReopenClosedTab(self):
        return self.hasClosedTabs and self.canAddTab

    @Property(bool, constant=True)
    def diagnostics(self): return self._diagnostic_path is not None

    @Property(bool, constant=True)
    def settledScrollDiagnostics(self):
        return self.diagnostics and os.environ.get('LUMA_FILES_SETTLED_SCROLL_LOG') == '1'

    @Property(bool, notify=changed)
    def closingReady(self):
        return (self._closing and not self._readers and (self.tasks is None or not self.tasks.busy)
                and (self.preview is None or self.preview.quiet) and (self.views is None or self.views.quiet))

    @Property(bool, notify=changed)
    def busy(self): return self.current.loading

    @Property(bool, notify=changed)
    def refreshing(self):
        # A reread retains the last directory identity. Entering a new
        # folder clears it until the first listing has been accepted.
        return self.current.loading and self.current.directory_identity is not None

    @Property(bool, notify=changed)
    def addressPending(self): return self._address_probe is not None

    @Property(str, notify=changed)
    def addressError(self): return self._address_error

    @Property(int, notify=changed)
    def generation(self): return self._generation

    @Property(str, notify=changed)
    def error(self): return self.current.error

    @Property(str, notify=changed)
    def tabSessionError(self):
        tabs_warning = self._tab_session.warning(self.window_slot) if self._tab_session else ''
        return '\n'.join(filter(None, (tabs_warning, self.placement_warning)))

    @Property(bool, notify=changed)
    def showHidden(self): return self.current.hidden

    @Property(int, notify=changed)
    def sortIndex(self): return self.current.sort

    @Property(bool, notify=changed)
    def descending(self): return self.current.descending

    @Property(bool, notify=changed)
    def canBack(self): return self.current.position > 0

    @Property(bool, notify=changed)
    def canForward(self): return self.current.position + 1 < len(self.current.history)

    @Property(str, notify=pathChanged)
    def navigationRevision(self):
        return str(self._navigation_revision)

    @Property('QVariantList', notify=placesChanged)
    def places(self):
        return [dict(self.visible_row(item), path=display(item['path'])) for item in self._places]

    def update_places(self, places):
        if self._places != places:
            visible = self.places
            self._places = places
            self._crumb_model.update_symbols(places)
            self.placeTargetsChanged.emit()
            if self.places != visible:
                self.placesChanged.emit()

    def place_by_index(self, index):
        return self._places[index] if 0 <= index < len(self._places) else None

    @property
    def favorites(self):
        if self._favorites is None:
            return []
        return [dict(key=os.fsencode(path).hex(), path=display(path), label=display(Path(path).name or '/'))
                for path in self._favorites.paths]

    @Property(QObject, constant=True)
    def favoriteModel(self):
        return self._favorite_model

    @Property('QStringList', notify=favoritesChanged)
    def favoriteOrder(self):
        return [entry['key'] for entry in self.favorites]

    @Property(bool, notify=changed)
    def currentFavorite(self):
        return self._favorites is not None and self.current.path in self._favorites.paths

    @Property(bool, notify=changed)
    def canToggleFavorite(self):
        # A refresh retains the last successful directory identity until it finishes.
        # Navigation clears it before reading a folder for the first time.
        return (self._favorites is not None and not self._closing and
                (self.currentFavorite or self.current.directory_identity is not None))

    @Property(bool, notify=changed)
    def canCreateFolder(self):
        return not self._closing and self.current.directory_identity is not None and not self.current.read_only

    @Property(bool, notify=changed)
    def canOpenTerminal(self):
        tab = self.current
        return not self._closing and bool(tab.directory_identity and tab.directory_entry_identity and not tab.error)

    @Property(str, notify=changed)
    def favoriteWarning(self):
        return self._favorite_error or (self._favorites.warning if self._favorites is not None else '')

    @Slot()
    def update_favorites(self):
        self.cancel_favorite_probe()
        # Drop feedback belongs to the old indexes until the view updates.
        self.favoritesChanged.emit()
        self._favorite_model.update(self.favorites)
        self.publish()

    def favorite_path(self, key):
        return next((path for path in self._favorites.paths if os.fsencode(path).hex() == key), None)

    def change_favorite(self, path, present):
        self._favorite_error = self._favorites.set_favorite(path, present)
        self.publish()

    @Slot(bool)
    def setCurrentFavorite(self, present):
        if self.canToggleFavorite:
            self.change_favorite(self.current.path, present)

    @Slot(int, bool)
    def setFolderFavorite(self, index, present):
        if self._favorites is not None and (target := self.selected_folder_target(index)):
            self.change_favorite(target['path'], present)

    @Slot(str)
    def removeFavorite(self, key):
        if self._favorites is not None and not self._closing and (path := self.favorite_path(key)) is not None:
            self.change_favorite(path, False)

    @Slot(str, str, int, result=bool)
    def moveFavorite(self, key, neighbor, step):
        if self._favorites is None or self._closing or step not in (-1, 1):
            return False
        path, adjacent = self.favorite_path(key), self.favorite_path(neighbor)
        if path is None or adjacent is None:
            return False
        self._favorite_error = self._favorites.move_favorite(path, adjacent, step)
        self.publish()
        return not self._favorite_error

    @Slot(str, str, 'QStringList', result=bool)
    def moveFavoriteBefore(self, key, before, order):
        if self._favorites is None or self._closing or order != self.favoriteOrder:
            return False
        path = self.favorite_path(key)
        adjacent = self.favorite_path(before) if before else None
        if path is None or (before and adjacent is None):
            return False
        self._favorite_error = self._favorites.move_before(path, adjacent, self._favorites.paths)
        self.publish()
        return not self._favorite_error

    @Slot(str)
    def openFavorite(self, key):
        if self._favorites is not None and not self._closing and (path := self.favorite_path(key)) is not None:
            if path == self.current.path:
                self.refresh()
            else:
                self.navigate(path)

    def breadcrumb_target(self, tab, depth):
        if tab.breadcrumb_targets is None:
            return None
        path, targets = tab.breadcrumb_targets
        if path == tab.path and 0 <= depth < len(targets):
            return dict(targets[depth], path=str(Path(*Path(path).parts[:depth+1])))
        return None

    def notify_breadcrumb_changes(self, depths):
        if depths:
            self.events.append(dict(event='breadcrumb_targets_changed', generation=self._generation,
                                    depths=depths))
            self.breadcrumbTargetsChanged.emit(depths)

    def replace_breadcrumb_targets(self, tab, snapshot):
        previous = tab.breadcrumb_targets
        tab.breadcrumb_targets = snapshot
        if previous is not None and previous != snapshot:
            previous_path, previous_targets = previous
            new_targets = snapshot[1] if snapshot is not None and snapshot[0] == previous_path else ()
            self.notify_breadcrumb_changes([depth for depth, target in enumerate(previous_targets)
                                            if depth >= len(new_targets) or target != new_targets[depth]])

    @Property(int, notify=changed)
    def selectedRow(self):
        return self.current.selected_row

    @Property(int, notify=changed)
    def selectedCount(self): return len(self.current.selection)

    @Property('QVariantList', notify=changed)
    def selectedRows(self):
        return list(self.current.matching_positions(self.current.selection))

    @Property(str, notify=changed)
    def selectionRevision(self):
        return str(self._selection_revision)

    def collaboration_selection(self, focus):
        # Ctrl+Arrow moves the keyboard cursor without changing the selection.
        # The revision covers selection changes beyond the bounded list of names.
        tab = self.current
        row = tab.selected_row
        names = [display(tab.rows[i]['_name']) for i in islice(tab.matching_positions(tab.selection), 16)]
        return dict(selection=names, selection_count=self.selectedCount, selection_revision=self.selectionRevision,
                    selected_row=row, selected_name=display(tab.rows[row]['_name'])
                    if focus == 'listing' and 0 <= row < len(tab.rows) else None)

    @Slot(int, result=bool)
    def rowSelected(self, index):
        tab = self.current
        return 0 <= index < len(tab.rows) and tab.rows[index]['_name'] in tab.selection

    @Slot(result=int)
    def selectionTarget(self):
        # Pointer toggles and keyboard-only movement can leave the cursor off the selection.
        tab = self.current
        if self.rowSelected(tab.selected_row):
            return tab.selected_row
        return next(tab.matching_positions(tab.selection), -1)

    def sole_selection(self):
        tab = self.current
        if self._closing or tab.loading or len(tab.selection) != 1:
            return None
        return tab.row_named(next(iter(tab.selection)))

    @Property(bool, notify=changed)
    def canShowOriginal(self):
        row = self.sole_selection()
        return bool(row and row['link'] and row.get('_identity'))

    @Slot(result='QVariantMap')
    def selectedProperties(self):
        tab = self.current
        if self._closing or tab.loading or not tab.selection:
            return {}
        rows = [row for row in tab.rows if row['_name'] in tab.selection]
        if len(rows) != len(tab.selection) or any(not row.get('_identity') for row in rows):
            return {}
        digest = sha256()
        for row in sorted(rows, key=lambda row: row['_name']):
            identity = row['_identity']
            digest.update(os.fsencode(row['_name']) + b'\0')
            digest.update(f"{identity['dev']}:{identity['ino']}\0".encode('ascii'))
        key = f'{tab.identity}:{digest.hexdigest()}'
        if len(rows) > 1:
            identities = [row['_identity'] for row in rows]
            kinds = Counter(stat.S_IFMT(identity['mode']) for identity in identities)
            counts = dict(files=kinds[stat.S_IFREG], folders=kinds[stat.S_IFDIR], links=kinds[stat.S_IFLNK])
            counts['other'] = len(rows) - sum(counts.values())
            size = sum(identity['size'] for identity in identities if stat.S_ISREG(identity['mode']))
            return dict(key=key, items=len(rows), location=display(tab.path), counts=counts,
                        size=size_label(size) if counts['files'] else '')
        row = rows[0]
        identity = row['_identity']
        mode = identity['mode']
        try:
            modified = datetime.fromtimestamp(identity['mtime'] // 1_000_000_000).strftime('%Y-%m-%d %H:%M:%S')
        except (OverflowError, OSError, ValueError):
            modified = row['modified_label']
        return dict(
            key=key, name=row['name'],
            location=display(tab.path), kind=row['kind'], modified=modified, permissions=stat.filemode(mode),
            type_label=row.get('type_label', row['kind']),
            size=size_label(identity['size']) if stat.S_ISREG(mode) else '',
            link=row['link'], available=not row['unavailable'],
            readable=row['readable'], writable=not row['read_only'],
        )

    @Property(str, notify=changed)
    def status(self):
        return self._status(summary=False)

    @Property(str, notify=changed)
    def selectionSummary(self):
        return self._status(summary=True)

    def _status(self, *, summary):
        tab = self.current
        count, total = len(tab.selection), len(tab.rows)
        # Ctrl+Arrow moves focus independently of the file a command would use.
        selected = self.sole_selection()
        def label(source):
            return QGuiApplication.translate('Files', source).format(count=count, total=total)

        if summary and count:
            text = label('{count} of {total} selected')
        elif count > 1:
            text = label('{count} selected · {total} items')
        elif summary or selected is None:
            text = label('1 item' if total == 1 else '{total} items')
        else:
            kind = QGuiApplication.translate('FilesKind', selected.get('type_label', selected['kind']))
            text = ' · '.join((selected['name'], kind, selected['size_label']))
        if selected is not None and count == 1:
            if not selected['readable']:
                text += ' · ' + label('Not accessible')
            elif selected['read_only']:
                text += ' · ' + label('Read-only')
        if tab.read_only:
            text += ' · ' + label('Read-only folder')
        if not tab.watching and not tab.loading and not tab.error:
            text += ' · ' + label('Refresh to check for changes')
        return text

    @Slot()
    def retranslate(self):
        # Refresh the visible labels without recording a navigation or losing an address edit.
        self._tab_model.update(self.tab_entries())
        self.tabsChanged.emit()
        if self.preview:
            self.preview.changed.emit()
        if self.tasks:
            self.tasks.changed.emit()
        self.changed.emit()

    def publish(self, path=False, tabs=False, *, save=True):
        self.events = self.events[-32:]
        if path:
            self._navigation_revision += 1
            self._selection_revision += 1
            self.cancel_favorite_probe()
            self.clear_address_request()
            if save:
                self.save_tab_state()
            self.nameFilterChanged.emit()
            self.pathChanged.emit()
            self._crumb_model.update(self.current.path)
        elif (self._address_probe is not None and self._address_probe.selection_revision is not None
              and self._address_probe.selection_revision != self._selection_revision):
            self.clear_address_request()
        if tabs:
            self._tab_model.update(self.tab_entries())
            self.tabsChanged.emit()
        self.changed.emit()
        self.record()

    def save_tab_state(self):
        if self._tab_session:
            self._tab_session.update(self.window_slot, *self.tab_state())

    def tab_state(self):
        self._view_checkpoint.stop()
        for tab in self._tabs:
            self.capture_selection(tab)
        return [tab.snapshot() for tab in self._tabs], self._active

    @staticmethod
    def selection_entry(row):
        if row and (identity := row.get('_identity')):
            return row['_name'], tuple(identity[key] for key in FIELDS)
        return None

    @Slot(int, result=str)
    def dragSourceKey(self, index):
        tab = self.current
        if (not tab.directory_identity or not 0 <= index < len(tab.rows)
                or len(tab.selection) > MAX_FILES):
            return ''
        pressed = self.selection_entry(tab.rows[index])
        if not pressed or pressed[0] not in tab.selection:
            return ''
        # Preserve raw names and full stat identities outside QML number conversion.
        # A normal single-file press never has to walk the directory.
        context = (tab.identity, self._navigation_revision, self._selection_revision,
                   tuple(sorted(tab.directory_identity.items())), index, pressed)
        if len(tab.selection) == 1:
            return repr(context)
        digest = sha256(repr(context).encode())
        remaining = len(tab.selection)
        for position, row in enumerate(tab.rows):
            if row['_name'] not in tab.selection:
                continue
            entry = self.selection_entry(row)
            if not entry:
                return ''
            digest.update(repr((position, entry)).encode())
            remaining -= 1
            if not remaining:
                return digest.hexdigest()
        return ''

    def checkpoint_selection(self, tab):
        if not self._tab_session or self._closing:
            return
        tab.selection_dirty = True
        self.checkpoint_view()

    def checkpoint_view(self):
        if self._tab_session and not self._closing and not self._view_checkpoint.isActive():
            self._view_checkpoint.start()

    def capture_selection(self, tab, *, force=False):
        if not force and not tab.selection_dirty:
            return
        tab.selection_dirty = False
        lookup = tab.row_named
        if tab.row_positions is None:
            # Copying or closing a background tab may need many saved items.
            # Collect their original identities in one pass without retaining an index.
            wanted = {tab.selected, tab.anchor}
            if len(tab.selection) <= MAX_SELECTION_ITEMS:
                wanted.update(tab.selection)
            lookup = {row['_name']: row for row in tab.rows if row['_name'] in wanted}.get
        items = ()
        if len(tab.selection) <= MAX_SELECTION_ITEMS:
            entries = tuple(self.selection_entry(lookup(name)) for name in sorted(tab.selection))
            if None not in entries:
                items = entries
        tab.saved_selection = SelectionState(items, self.selection_entry(lookup(tab.selected)),
                                             self.selection_entry(lookup(tab.anchor))).bounded()

    def restore_selection(self, tab, by_name):
        def matches(entry):
            return entry is not None and self.selection_entry(by_name.get(entry[0])) == entry

        saved = tab.saved_selection
        tab.selection = {entry[0] for entry in saved.items if matches(entry)}
        if matches(saved.focus):
            tab.selected = saved.focus[0]
        else:
            tab.selected = next((name for name in by_name if name in tab.selection), next(iter(by_name), None))
        tab.anchor = saved.anchor[0] if matches(saved.anchor) else tab.selected
        tab.selection_pending = False

    def reveal_parent_child(self, tab, by_name):
        name, entry, directory = tab.parent_reveal
        tab.parent_reveal = None
        row = by_name.get(name, {})
        identity = row.get('_identity', {})
        item = {key: identity.get(key) for key in ('dev', 'ino')}
        target = row.get('_directory_identity') if row.get('link') else item
        matched = row.get('directory') and item == entry and target == directory
        tab.selection = {name} if matched else set()
        tab.selected = name if matched else next(iter(by_name), None)
        tab.anchor = tab.selected
        self.checkpoint_selection(tab)

    def result_selection_context(self):
        return self._selection_revision, self.current.directory_identity

    def follow_task_entry(self, context, name, identity):
        self._task_entry = context, name, identity

    def select_task_entry(self, tab, by_name):
        pending, self._task_entry = self._task_entry, None
        if pending is None:
            return False
        context, name, identity = pending
        if context != self.result_selection_context() or by_name.get(name, {}).get('_identity') != identity:
            return False
        tab.selected = tab.anchor = name
        tab.selection = {name}
        tab.selection_pending = False
        self.checkpoint_selection(tab)
        return True

    def reconcile_scan_selection(self, tab, by_name, same_directory):
        initial = (tab.selected is None and tab.saved_selection is None
                   and not tab.selection_dirty and tab.anchor is None and not tab.name_filter)
        if tab.selected not in by_name:
            tab.selected = next(iter(by_name), None)
        if initial and tab.selected is not None:
            tab.selection = {tab.selected}
            tab.anchor = tab.selected
            return

        candidates = (tab.selection | {tab.anchor}) & by_name.keys()
        retained = set()
        if same_directory and candidates:
            # Keep an in-place edit selected, and treat a new inode as a new item.
            for row in tab.rows:
                name = row['_name']
                if name in candidates:
                    previous = row.get('_identity')
                    current = by_name[name].get('_identity')
                    if previous and current and (previous['dev'], previous['ino']) == (current['dev'], current['ino']):
                        retained.add(name)
        tab.selection.intersection_update(retained)
        # A missing anchor must not make every Shift step start from the
        # moving focus. Keep an empty view distinct from a first visit.
        if tab.selected is not None and tab.anchor not in retained:
            tab.anchor = tab.selected

    @staticmethod
    def filter_rows(tab, rows, *, previous=''):
        if not tab.name_filter:
            tab.unfiltered_rows = None
            return list(rows) if isinstance(rows, tuple) else rows
        needle = fold_name(tab.name_filter)
        complete = tuple(rows)
        candidates = complete
        # Only reuse a complete view of this snapshot, never an in-progress row move.
        if previous and rows is tab.unfiltered_rows and tab.row_positions is not None:
            # Appending a combining mark can change the preceding character.
            # Only containment after normalization proves that no new row can match.
            old = fold_name(previous)
            if old == needle:
                return tab.rows
            if old in needle:
                candidates = tab.rows
        tab.unfiltered_rows = complete
        return [row for row in candidates if needle in fold_name(row['name'])]

    @Slot(str)
    def setNameFilter(self, query):
        tab = self.current
        if self._closing or len(query) > MAX_NAME_FILTER_LENGTH or query == tab.name_filter:
            return
        original = tab.rows if tab.unfiltered_rows is None else tab.unfiltered_rows
        previous = tab.name_filter
        tab.name_filter = query
        rows = self.filter_rows(tab, original, previous=previous)
        if rows != tab.rows:
            self._generation += 1
            self._selection_revision += 1
            self.beginResetModel()
            tab.replace_rows(rows)
            by_name = tab.row_positions
            tab.selection.intersection_update(by_name)
            if tab.selected not in by_name:
                tab.selected = next((name for name in by_name if name in tab.selection), next(iter(by_name), None))
            if tab.anchor not in by_name:
                tab.anchor = tab.selected
            tab.selected_row = by_name.get(tab.selected, -1)
            self.endResetModel()
            if not tab.selection_pending:
                self.checkpoint_selection(tab)
        self.checkpoint_view()
        self.nameFilterChanged.emit()
        self.publish()

    def apply_scan_rows(self, tab, rows, previous_selection, same_directory, *, positions=None):
        if not tab.rows:
            # A navigation has already cleared the old directory. Populate
            # the empty model without resetting the view a second time.
            if rows:
                self.beginInsertRows(QModelIndex(), 0, len(rows) - 1)
            # A completed scan with no matches has a valid empty index too.
            tab.replace_rows(rows, positions)
            if rows:
                self.endInsertRows()
            return
        if not same_directory:
            self.beginResetModel()
            tab.replace_rows(rows, positions)
            self.endResetModel()
            return

        previous_names = [row['_name'] for row in tab.rows]
        names = [row['_name'] for row in rows]
        if previous_names != names:
            tab.row_positions = None
            previous_names = self.reorder_scan_rows(tab, previous_names, names)
        if previous_names != names:
            changes = SequenceMatcher(None, previous_names, names, autojunk=False).get_opcodes()
            # Apply edits from the end so the remaining old indices stay valid.
            for operation, first, end, start_new, end_new in reversed(changes):
                if operation == 'equal':
                    continue
                if first != end:
                    self.beginRemoveRows(QModelIndex(), first, end - 1)
                    del tab.rows[first:end]
                    self.endRemoveRows()
                if start_new != end_new:
                    self.beginInsertRows(QModelIndex(), first, first + end_new - start_new - 1)
                    tab.rows[first:first] = rows[start_new:end_new]
                    self.endInsertRows()

        selection_changes = previous_selection ^ tab.selection
        previous_rows = tab.rows
        tab.replace_rows(rows, positions)
        changes = (index for index, (previous, current) in enumerate(zip(previous_rows, rows))
                   if previous != current or current['_name'] in selection_changes)
        roles = [self.EntryRole, self.SelectionRole] if selection_changes else [self.EntryRole]
        self.emit_entry_changes(changes, roles)

    def reorder_scan_rows(self, tab, previous_names, names):
        previous_files, files = set(previous_names), set(names)
        surviving = iter(name for name in names if name in previous_files)
        # Retain the positions of rows about to be removed. Reorder the existing
        # rows first, then emit ordinary insert and remove signals for the scan.
        ordered = [next(surviving) if name in files else name for name in previous_names]
        if ordered == previous_names:
            return previous_names

        start = next(index for index, (before, after) in enumerate(zip(previous_names, ordered)) if before != after)
        stop = len(ordered)
        while previous_names[stop - 1] == ordered[stop - 1]:
            stop -= 1
        original_positions = {name: index for index, name in enumerate(previous_names[start:stop])}
        ordered_positions = [original_positions[name] for name in ordered[start:stop]]
        placed = []
        existing_rows = tab.rows
        root = QModelIndex()
        target = start
        while target < stop:
            # The unplaced suffix still follows the original order. Subtract
            # the positions already placed before the next source in that order.
            position = ordered_positions[target - start]
            first = target + position - bisect_left(placed, position)
            end = first + 1
            while end < stop and existing_rows[end]['_name'] == ordered[target + end - first]:
                end += 1
            # Qt Quick keeps the delegate with the file for a row move.
            if first != target:
                self.beginMoveRows(root, first, end - 1, root, target)
                moved_rows = existing_rows[first:end]
                del existing_rows[first:end]
                existing_rows[target:target] = moved_rows
                self.endMoveRows()
            next_target = target + end - first
            if next_target == stop:
                break
            for placed_position in ordered_positions[target - start:next_target - start]:
                insort(placed, placed_position)
            target = next_target
        return ordered

    def emit_entry_changes(self, indices, roles):
        first = last = None
        for index in indices:
            if first is None:
                first = index
            elif index != last + 1:
                self.dataChanged.emit(self.index(first, 0), self.index(last, 0), roles)
                first = index
            last = index
        if first is not None:
            self.dataChanged.emit(self.index(first, 0), self.index(last, 0), roles)

    def cancel(self):
        self._refresh.stop()
        if self._process:
            old, self._process = self._process, None
            old.kill()
            self.events.append(dict(event='cancel', generation=self._generation))
        self.current.loading = False
        self.current.watching = False

    def retire_reader(self, process):
        self._readers.discard(process)
        if shiboken6.isValid(process):
            process.deleteLater()
        if self.closingReady:
            self.changed.emit()
            QTimer.singleShot(0, self, self.closeReady.emit)

    def start_metadata_reader(self, process, path, operation, pending, completed, **details):
        self._readers.add(process)
        request = {'path': path, 'parent_pid': os.getpid(), operation: True, **details}

        def started():
            if not pending():
                process.kill()
                return
            process.write(json.dumps(request).encode() + b'\n')
            process.closeWriteChannel()

        def finished(code):
            reply = None
            if code == 0:
                try:
                    reply = json.loads(bytes(process.readAllStandardOutput()))
                except ValueError:
                    pass
            try:
                completed(reply)
            finally:
                self.retire_reader(process)

        def error(kind):
            if kind == QProcess.FailedToStart:
                finished(-1)

        process.started.connect(started)
        process.finished.connect(finished)
        process.errorOccurred.connect(error)
        process.start(sys.executable, [str(Path(__file__).with_name('scan.py'))])

    def favorite_at_index(self, index):
        if self._favorites is not None and 0 <= index < len(self._favorites.paths):
            return self._favorites.paths[index]
        return None

    def favorite_drop_target(self, area, index):
        probe = self._favorite_probe
        if (probe is not None and probe.area is area and probe.index == index
                and probe.path == self.favorite_at_index(index)):
            return probe.target
        return None

    def cancel_favorite_probe(self):
        self._favorite_probe = None
        if self._favorite_reader is not None:
            self._favorite_reader.kill()

    @Slot(QObject)
    def cancelDropFavoriteProbe(self, area):
        if self._favorite_probe is not None and self._favorite_probe.area is area:
            self.cancel_favorite_probe()

    @Slot(QObject, int, result=bool)
    def probeDropFavorite(self, area, index):
        path = self.favorite_at_index(index)
        if self._closing or path is None:
            return False
        self.cancel_favorite_probe()
        self._favorite_probe = FavoriteDrop(area, index, path)
        self.start_favorite_reader()
        return True

    def start_favorite_reader(self):
        probe = self._favorite_probe
        # A slow mount can delay process termination. Keep at most one worker
        # and start the latest requested target after it retires.
        if self._closing or self._favorite_reader is not None or probe is None:
            return
        if not shiboken6.isValid(probe.area):
            self._favorite_probe = None
            return
        process = self._favorite_reader = QProcess(self)
        timeout = QTimer(process, singleShot=True, interval=3000)
        timeout.timeout.connect(process.kill)

        def completed(reply):
            timeout.stop()
            self._favorite_reader = None
            if probe is not self._favorite_probe:
                self.start_favorite_reader()
                return
            if self._closing or not shiboken6.isValid(probe.area):
                self._favorite_probe = None
                return
            if isinstance(reply, dict) and reply.get('_directory_identity'):
                probe.target = dict(reply, path=probe.path)
            self.events.append(dict(event='favorite_drop_checked', index=probe.index, writable=probe.target is not None))
            self.publish()
            self.favoriteDropProbeFinished.emit(probe.area, probe.index)

        timeout.start()
        self.start_metadata_reader(process, probe.path, 'favorite_drop_probe',
                                   lambda: self._favorite_probe is probe, completed)

    def cancel_tab_probe(self):
        probe, self._tab_probe = self._tab_probe, None
        if probe is not None:
            probe[1].kill()

    @Slot(QObject)
    def cancelDropTabProbe(self, area):
        if self._tab_probe is not None and self._tab_probe[2] is area:
            self.cancel_tab_probe()

    @Slot(QObject, int, result=bool)
    def probeDropTab(self, area, identity):
        tab = self.tab_by_id(identity)
        if (self._closing or tab is None or tab is self.current or tab.loading
                or tab.directory_identity is not None):
            return False
        if self._tab_probe is not None:
            if self._tab_probe[0] is tab and self._tab_probe[2] is area:
                return True
            self.cancel_tab_probe()
        process = QProcess(self)
        path = tab.path
        probe = (tab, process, area)
        self._tab_probe = probe
        def completed(reply):
            if self._tab_probe is probe:
                self._tab_probe = None
                if (not self._closing and self.tab_by_id(identity) is tab and tab is not self.current
                        and tab.path == path and tab.directory_identity is None):
                    if isinstance(reply, dict) and reply.get('event') == 'drop_probe':
                        if 'directory_identity' in reply and 'read_only' in reply:
                            tab.directory_identity = reply['directory_identity']
                            tab.read_only = reply['read_only']
                    self.events.append(dict(event='drop_tab_checked', tab=identity,
                                            writable=bool(tab.directory_identity and not tab.read_only)))
                    self.publish()
                    self.tabDropProbeFinished.emit(identity)
        self.start_metadata_reader(process, path, 'drop_probe', lambda: self._tab_probe is probe, completed)
        return True

    @Slot()
    def refresh(self):
        if self._closing: return
        self.cancel()
        tab = self.current
        if self._tab_probe is not None and self._tab_probe[0] is tab:
            self.cancel_tab_probe()
        tab.loading, tab.error = True, ''
        self._generation += 1
        generation = self._generation
        process = QProcess(self)
        self._readers.add(process)
        self._process = process
        pending, buffer = [], bytearray()
        complete = False
        # The displayed order can change while this process is still watching.
        def live(): return self._process is process
        def fail(message, *, stop_reader=True):
            nonlocal complete
            if not live(): return
            complete = True
            self._task_entry = None
            self.capture_selection(tab)
            had_rows = bool(tab.rows)
            if had_rows:
                self.beginResetModel()
            tab.replace_rows([])
            tab.selected, tab.error, tab.loading = None, message, False
            tab.unfiltered_rows = None
            tab.selected_row, tab.read_only, tab.watching = -1, False, False
            tab.directory_identity = None
            tab.directory_entry_identity = tab.parent_reveal = None
            if had_rows:
                self.endResetModel()
            self.replace_breadcrumb_targets(tab, None)
            if stop_reader:
                process.kill()
            self.publish()
        def receive():
            nonlocal complete
            if not live(): return
            buffer.extend(bytes(process.readAllStandardOutput()))
            cursor = 0
            while (end := buffer.find(b'\n', cursor)) >= 0:
                if end-cursor > 8*1024*1024:
                    fail('This folder could not be read. Please try again.')
                    return
                line = bytes(buffer[cursor:end])
                cursor = end+1
                try:
                    message = json.loads(line)
                    if message['event'] == 'rows':
                        pending.extend(message['rows'])
                    elif message['event'] == 'error':
                        keep_locations = message.get('keep_locations', False)
                        fail(message['message'], stop_reader=not keep_locations)
                        if not keep_locations:
                            return
                    elif message['event'] == 'done':
                        complete = True
                        same_directory = tab.directory_identity == message['directory_identity']
                        previous_selection = tab.selection.copy()
                        tab.read_only, tab.loading = message['read_only'], False
                        tab.directory_identity = message['directory_identity']
                        tab.directory_entry_identity = message.get('directory_entry_identity')
                        tab.name_max = message.get('name_max', 255)
                        self.replace_breadcrumb_targets(tab, (request['path'], message.get('breadcrumb_targets', [])))
                        rows = self.filter_rows(tab, pending)
                        by_name = RowIndex(rows)
                        if tab.parent_reveal is not None:
                            self.reveal_parent_child(tab, by_name)
                        elif not self.select_task_entry(tab, by_name):
                            if tab.selection_pending:
                                self.restore_selection(tab, by_name)
                            else:
                                self.reconcile_scan_selection(tab, by_name, same_directory)
                        tab.selection = self.filter_selection(rows, tab.selection, tab.selected)
                        tab.selected_row = by_name.positions.get(tab.selected, -1)
                        self.apply_scan_rows(tab, rows, previous_selection, same_directory, positions=by_name.positions)
                        self.update_places(message['places'])
                        tab.watching = message['watching']
                        if tab.saved_selection is not None:
                            self.checkpoint_selection(tab)
                        self.events.append(dict(event='loaded', generation=generation, count=len(pending),
                                                watch_mode=message['watch_mode'], watch_errno=message['watch_errno']))
                        self.publish()
                    elif message['event'] == 'changed':
                        # Coalesce with a bounded delay; continuous writes
                        # must not keep restarting a trailing debounce forever.
                        if not self._refresh.isActive(): self._refresh.start()
                    elif message['event'] == 'places':
                        self.update_places(message['places'])
                        self.record()
                    elif message['event'] == 'breadcrumb_targets' and tab.breadcrumb_targets is not None:
                        _, targets = tab.breadcrumb_targets
                        depths = []
                        for depth, target in message['updates']:
                            if not 0 <= depth < len(targets):
                                raise ValueError('Invalid breadcrumb depth')
                            targets[depth] = target
                            depths.append(depth)
                        self.notify_breadcrumb_changes(depths)
                        self.publish()
                    elif message['event'] == 'watch_restored':
                        self.events.append(dict(event='watch_restored', generation=generation))
                        self.record()
                except (ValueError, KeyError, TypeError):
                    fail('This folder could not be read. Please try again.')
                    return
            del buffer[:cursor]
            if len(buffer) > 8*1024*1024:
                fail('This folder could not be read. Please try again.')
        def finished(code, _status):
            if live():
                receive()
                if not complete: fail('This folder could not be read. Please try again.')
                self._process = None
                tab.watching = False
                self.publish()
            self.retire_reader(process)
        def error(_error):
            if not complete: fail('Could not load this folder. Refresh to try again.')
            if _error == QProcess.FailedToStart and process.state() == QProcess.NotRunning:
                if live(): self._process = None
                self.retire_reader(process)
        process.readyReadStandardOutput.connect(receive)
        process.finished.connect(finished)
        process.errorOccurred.connect(error)
        request = dict(path=tab.path, initial=self.initial, hidden=tab.hidden,
                       sort=('name', 'size', 'modified', 'kind')[tab.sort], descending=tab.descending,
                       parent_pid=os.getpid(), breadcrumb_targets=self._need_targets,
                       standard_folders=standard_folders(SIDEBAR_LOCATIONS))
        request.update(self.scanOptions())
        def started():
            if not live():
                process.kill()
                return
            process.write(json.dumps(request).encode()+b'\n')
            process.closeWriteChannel()
            self.events.append(dict(event='reader_started', generation=generation, pid=process.processId()))
            self.publish()
        process.started.connect(started)
        process.start(sys.executable, [str(Path(__file__).with_name('scan.py'))])
        self.publish()

    def scanOptions(self):
        return {'describe_types': True}

    def fresh_tab(self, identity, path):
        tab = Tab(identity, [path])
        if self._folder_sorts is not None:
            self._folder_sorts.restore(tab)
        return tab

    def navigate(self, path, *, history_position=None, parent_reveal=None, reveal_entry=None):
        if self._closing: return
        tab = self.current
        if tab.directory_identity is not None and not tab.selection_pending:
            self.capture_selection(tab, force=True)
        if tab.saved_selection is not None or tab.name_filter:
            tab.history_views[tab.position] = VisitView(tab.saved_selection, tab.name_filter)

        self.cancel()
        self._favorite_error = ''
        if history_position is None:
            history = tab.history[:tab.position+1] + [path]
            discarded = max(0, len(history) - MAX_HISTORY_ENTRIES)
            tab.history_views = {index - discarded: view for index, view in tab.history_views.items()
                                 if discarded <= index <= tab.position}
            tab.history = history[discarded:]
            tab.position = len(tab.history)-1
        else:
            tab.position = history_position
        if self._folder_sorts is not None:
            self._folder_sorts.restore(tab)
        view = tab.history_views.pop(tab.position, VisitView())
        if len(tab.history_views) > MAX_HISTORY_VIEWS:
            del tab.history_views[next(iter(tab.history_views))]
        selection = view.selection
        if reveal_entry is not None:
            selection = SelectionState((reveal_entry,), reveal_entry, reveal_entry)
            tab.hidden |= reveal_entry[0].startswith('.')
        had_rows = bool(tab.rows)
        if had_rows:
            self.beginResetModel()
        tab.replace_rows([])
        tab.selected, tab.error = None, ''
        tab.name_filter, tab.unfiltered_rows = view.name_filter, None
        tab.selected_row, tab.read_only = -1, False
        tab.directory_identity = tab.directory_entry_identity = None
        tab.parent_reveal = parent_reveal
        tab.breadcrumb_targets = None
        tab.anchor = None
        tab.saved_selection, tab.selection_pending = selection, selection is not None
        tab.selection_dirty = False
        tab.loading = True
        if had_rows:
            self.endResetModel()
        self.publish(path=True, tabs=True)
        self.refresh()

    @Slot(str)
    def go(self, path):
        if '\0' in path:
            self.current.error = 'The folder path is not valid.'
            self.publish()
            return
        if not path:
            return
        resolved = os.path.abspath(os.path.join(self.current.path, os.path.expanduser(path)))
        if resolved == self.current.path:
            self.refresh()
        else:
            self.navigate(resolved)

    def clear_address_request(self):
        changed = self._address_probe is not None or bool(self._address_error)
        probe, self._address_probe = self._address_probe, None
        self._address_error = ''
        if self._address_reader is not None:
            self._address_reader.kill()
        if probe is not None and probe.result_completed is not None:
            probe.result_completed(self.tr('The folder or selection changed while locating the task result.'))
        return changed

    @Slot()
    def cancelAddress(self):
        if self.clear_address_request():
            self.publish()

    @Slot(str)
    def matchFolders(self, text):
        if self._match_reader is not None:
            self._match_reader.kill()
            self._match_reader = None
        if self._closing or not text or text.lower().startswith('file:/') or '\0' in text:
            return
        base, _, prefix = text.rpartition('/')
        base = base + '/' if '/' in text else ''
        path = os.path.join(self.current.path, os.path.expanduser(base))
        process = self._match_reader = QProcess(self)

        def completed(reply):
            if self._match_reader is process:
                self._match_reader = None
                if not self._closing and reply:
                    self.folderMatches.emit([base + name + '/' for name in reply.get('names', [])])

        self.start_metadata_reader(process, path, 'folder_matches',
                                   lambda: self._match_reader is process, completed, prefix=prefix)

    def resolve_address(self, path):
        if path.lower().startswith('file:/'):
            try:
                # Both explicit Files location fields reveal the local path,
                # independent of the browser page’s query and fragment.
                _, path = normalize_uri(path, reveal_local_file=True)
            except ValueError:
                raise ValueError(self.tr('Enter a valid local file URL.')) from None
        if '\0' in path:
            raise ValueError(self.tr('The path is not valid.'))
        return os.path.abspath(os.path.join(self.current.path, os.path.expanduser(path))), path.endswith('/')

    def location_error(self, reply, *, folder=False):
        reason = (reply or {}).get('reason')
        if reason == 'denied':
            return self.tr('You do not have permission to open this folder.')
        if reason == 'not_directory':
            return self.tr('This path is not a folder.')
        if reason == 'missing':
            return (self.tr('Folder not found. Check the path and try again.') if folder
                    else self.tr('File or folder not found. Check the path and try again.'))
        return self.tr('This location could not be opened.')

    @Slot(str)
    def checkFolder(self, text):
        # The popup's lookup and submit share one cancellation scope. Never
        # navigate on a reply from before a new edit, dismissal or tab change.
        self.matchFolders('')
        if self._closing or not text:
            return
        self.cancelAddress()
        try:
            path, directory_only = self.resolve_address(text)
        except ValueError as error:
            self.folderChecked.emit(str(error))
            return
        revision = self._navigation_revision
        process = self._match_reader = QProcess(self)

        def completed(reply):
            if self._match_reader is not process or self._closing:
                return
            self._match_reader = None
            if revision != self._navigation_revision:
                self.folderChecked.emit(self.tr('The current folder changed. Try again.'))
                return
            if not reply or reply.get('event') != 'address_probe' or 'identity' not in reply:
                self.folderChecked.emit(self.location_error(reply, folder=True))
                return
            self.folderChecked.emit('')
            if reply['identity']:
                self.reveal_address_entry(path, reply['identity'])
            else:
                self.go(path)

        self.start_metadata_reader(process, path, 'address_probe',
                                   lambda: self._match_reader is process, completed,
                                   check_access=True, directory_only=directory_only)

    @Slot(str)
    def openAddress(self, path):
        if self._closing:
            return
        self.clear_address_request()
        if not path:
            self.publish()
            return
        try:
            resolved, directory_only = self.resolve_address(path)
        except ValueError as error:
            self._address_error = str(error)
            self.publish()
            return
        if resolved == self.current.path:
            self.go(resolved)
            return
        self._address_probe = NavigationProbe(resolved, self._navigation_revision, directory_only=directory_only)
        self.start_address_reader()
        self.publish()

    @Slot()
    def showOriginal(self):
        row = self.sole_selection()
        if not row or not row['link'] or not (identity := row.get('_identity')):
            return
        self.clear_address_request()
        self._address_probe = NavigationProbe(row['_path'], self._navigation_revision,
                                              self._selection_revision, identity, row.get('_target_identity'))
        self.start_address_reader()
        self.publish()

    def reveal_task_result(self, path, identity, completed):
        if self._closing or not identity or not isinstance(path, str) or not path.startswith('/') or '\0' in path:
            return False
        self.clear_address_request()
        self._address_probe = NavigationProbe(path, self._navigation_revision, self._selection_revision,
                                              result_identity=identity, result_completed=completed)
        self.start_address_reader()
        self.publish()
        return True

    def cancel_task_result(self, completed):
        if self._address_probe is not None and self._address_probe.result_completed is completed:
            self.clear_address_request()
            self.publish()

    def start_address_reader(self):
        probe = self._address_probe
        # A stalled mount can delay termination. Only start the latest request
        # after the previous worker exits.
        if self._closing or probe is None or self._address_reader is not None:
            return
        path = probe.path
        original = probe.link_identity is not None
        result = probe.result_identity is not None
        process = self._address_reader = QProcess(self)

        def completed(reply):
            self._address_reader = None
            if self._address_probe is not probe:
                self.start_address_reader()
                return
            self._address_probe = None
            if (probe.navigation_revision != self._navigation_revision
                    or (probe.selection_revision is not None and probe.selection_revision != self._selection_revision)):
                if probe.result_completed is not None:
                    probe.result_completed(self.tr('The folder or selection changed while locating the task result.'))
                self.publish()
                return
            if original:
                if reply and (target := reply.get('path')):
                    if target == '/':
                        self.go(target)
                    else:
                        self.reveal_address_entry(target, reply['identity'])
                else:
                    self._address_error = (reply or {}).get('error', 'The original item could not be found or accessed.')
                    self.publish()
            elif result:
                if reply and reply.get('matches'):
                    self.reveal_address_entry(path, probe.result_identity)
                    probe.result_completed('')
                else:
                    probe.result_completed(self.tr('The task result has changed or is no longer available.'))
                    self.publish()
            elif not reply or reply.get('event') != 'address_probe' or 'identity' not in reply:
                self._address_error = self.location_error(reply, folder=probe.directory_only)
                self.publish()
            else:
                self.addressResolved.emit()
                if reply['identity']:
                    self.reveal_address_entry(path, reply['identity'])
                else:
                    self.go(path)

        operation, details = 'address_probe', {}
        if original:
            operation = 'original_probe'
            details = dict(link_identity=probe.link_identity, target_identity=probe.target_identity)
        elif result:
            operation = 'task_result_probe'
            details = dict(result_identity=probe.result_identity)
        else:
            details = dict(check_access=True, directory_only=probe.directory_only)
        self.start_metadata_reader(process, path, operation,
                                   lambda: self._address_probe is probe, completed, **details)

    def reveal_address_entry(self, path, identity):
        folder, name = os.path.split(path)
        entry = self.selection_entry(dict(_name=name, _identity=identity))
        tab = self.current
        if folder != tab.path:
            self.navigate(folder, reveal_entry=entry)
            return
        tab.name_filter = ''
        tab.hidden |= name.startswith('.')
        tab.saved_selection = SelectionState((entry,), entry, entry)
        tab.selection_pending = True
        tab.selection_dirty = False
        self.publish(path=True)
        self.refresh()

    @Slot()
    def back(self):
        if not self._closing and self.canBack:
            position = self.current.position - 1
            self.navigate(self.current.history[position], history_position=position)

    @Slot()
    def forward(self):
        if not self._closing and self.canForward:
            position = self.current.position + 1
            self.navigate(self.current.history[position], history_position=position)

    @Slot(bool, result='QVariantList')
    def historyEntries(self, backwards):
        tab = self.current
        positions = (range(tab.position - 1, -1, -1) if backwards
                     else range(tab.position + 1, len(tab.history)))
        return [dict(position=index, path=display(tab.history[index])) for index in positions]

    @Slot(str, int, result=bool)
    def visitHistory(self, revision, position):
        tab = self.current
        if (self._closing or revision != self.navigationRevision or position == tab.position
                or not 0 <= position < len(tab.history)):
            return False
        self.navigate(tab.history[position], history_position=position)
        return True

    @Slot()
    def up(self):
        tab = self.current
        path = Path(tab.path)
        if path == path.parent:
            self.refresh()
            return
        reveal = None
        if tab.directory_entry_identity is not None and tab.directory_identity is not None:
            reveal = path.name, tab.directory_entry_identity, tab.directory_identity
        self.navigate(str(path.parent), parent_reveal=reveal)

    @Slot(int)
    def crumb(self, depth):
        parts = Path(self.current.path).parts
        if 0 <= depth < len(parts): self.go(str(Path(*parts[:depth+1])))

    @Slot(int)
    def place(self, index):
        if item := self.place_by_index(index):
            self.go(item['path'])

    def filter_selection(self, rows, selection, focused):
        return selection

    def set_selection(self, selection):
        tab = self.current
        self._selection_revision += 1
        tab.selection_pending = False
        previous = tab.selection
        tab.selection = self.filter_selection(tab.rows, selection, tab.selected)
        if previous is not tab.selection:
            self.emit_selection_changes(tab, previous)
        self.checkpoint_selection(tab)
        self.publish()

    def emit_selection_changes(self, tab, previous):
        # Both sets contain only visible names. When one covers the entire
        # listing, emit just the gaps around the few rows that stay selected.
        count = len(tab.rows)
        if max(len(previous), len(tab.selection)) == count:
            kept = previous if len(previous) < count else tab.selection
            if tab.sparse_lookup(kept):
                first = 0
                for index in chain(tab.matching_positions(kept), (count,)):
                    if first < index:
                        self.dataChanged.emit(self.index(first), self.index(index - 1), [self.SelectionRole])
                    first = index + 1
                return
        changed = previous ^ tab.selection
        self.emit_entry_changes(tab.matching_positions(changed), [self.SelectionRole])

    @Slot(QObject, 'QVariantList')
    def notify_accessible_selection(self, view, items):
        if not items or not QAccessible.isActive():
            return
        for item in items:
            QAccessible.updateAccessibility(QAccessibleEvent(item, QAccessible.Event.Selection))
        if PROJECT_QT_GUI:
            QAccessible.updateAccessibility(QAccessibleEvent(view, QAccessible.Event.SelectionWithin))

    @Slot(result=bool)
    def has_announcement_listener(self):
        return self._announcement_listeners.available

    @Slot(int)
    def select(self,index):self.pick(index,0)

    def folder_row_target(self, tab, index, *, writable=True, during_refresh=False):
        if (tab.loading and not during_refresh) or not 0 <= index < len(tab.rows):
            return None
        row = tab.rows[index]
        if not row['directory'] or not row['readable'] or row['unavailable'] or (writable and row['read_only']):
            return None
        identity = row.get('_identity')
        if not identity:
            return None
        target = dict(path=row['_path'], folder_row=True)
        if row['link']:
            if not row.get('_directory_identity'):
                return None
            return dict(target, identity=row['_directory_identity'], link_identity=identity)
        return dict(target, identity={key: identity[key] for key in ('dev', 'ino')})

    def selected_folder_target(self, index):
        tab = self.current
        if (self._closing or not 0 <= index < len(tab.rows)
                or tab.selection != {tab.rows[index]['_name']}):
            return None
        return self.folder_row_target(tab, index, writable=False)

    def terminal_folder(self, index):
        tab = self.current
        if index == -1:
            if not self.canOpenTerminal:
                return None
            return dict(path=tab.path, entry=tab.directory_entry_identity, directory=tab.directory_identity)
        target = self.selected_folder_target(index)
        if target is None:
            return None
        entry = target.get('link_identity', target['identity'])
        return dict(path=target['path'], entry={key: entry[key] for key in ('dev', 'ino')},
                    directory=target['identity'])

    def folder_tab_path(self, index):
        tab = self.current
        if self._closing or tab.loading or len(self._tabs) >= MAX_TABS or not 0 <= index < len(tab.rows):
            return None
        row = tab.rows[index]
        if row['directory'] and row['readable'] and tab.selection == {row['_name']}:
            return row['_path']
        return None

    @Slot(int)
    @Slot(int, bool)
    def openFolderTab(self, index, background=False):
        if background:
            self.open_background_tabs(index)
            return
        if path := self.folder_tab_path(index):
            self.open_tab(path)

    @staticmethod
    def background_folder_count(rows):
        return len(rows) if all(row['directory'] and row['readable'] and not row['unavailable'] for row in rows) else 0

    def open_background_tabs(self, index):
        tab = self.current
        if (self._closing or tab.loading or not 0 <= index < len(tab.rows)
                or tab.rows[index]['_name'] not in tab.selection):
            return
        rows = [row for row in tab.rows if row['_name'] in tab.selection]
        count = self.background_folder_count(rows)
        if not count or len(self._tabs) + count > MAX_TABS:
            return
        tabs = [self.fresh_tab(self._next_id + offset, row['_path']) for offset, row in enumerate(rows)]
        self.append_background_tabs(tabs)

    def append_background_tabs(self, tabs, *, save=True):
        self._tabs.extend(tabs)
        self._next_id += len(tabs)
        if save:
            self.save_tab_state()
        self.publish(tabs=True)

    @Slot(int, result='QVariantMap')
    def menuActions(self, index):
        tab = self.current
        if self._closing or tab.loading or not 0 <= index < len(tab.rows):
            return {}
        row = tab.rows[index]
        if row['_name'] not in tab.selection:
            self.select(index)
        items = [entry for entry in tab.rows if entry['_name'] in tab.selection]
        single = len(items) == 1
        available = all(entry.get('_identity') for entry in items)
        folder_target = self.selected_folder_target(index)
        can_favorite = self._favorites is not None and folder_target is not None
        background_count = self.background_folder_count(items)
        return dict(folder=single and row['directory'], readable=row['readable'],
                    openInNewTab=self.folder_tab_path(index) is not None,
                    backgroundTabCount=background_count,
                    openInBackgroundTabs=0 < background_count <= MAX_TABS - len(self._tabs),
                    openInNewWindow=folder_target is not None,
                    openInTerminal=folder_target is not None,
                    favoriteAction=can_favorite,
                    favoritePresent=can_favorite and folder_target['path'] in self._favorites.paths,
                    pasteInto=single and self.folder_row_target(tab, index) is not None,
                    original=single and available and row['link'],
                    preview=single and not row['directory'] and row['readable'],
                    openWith=available and len(items) <= 64
                    and all(not entry['directory'] and entry['readable'] for entry in items),
                    transfer=available, rename=single and available)

    @Slot(str, bool, result=bool)
    def pickNamePrefix(self, prefix, include_current):
        if self.busy:
            return False
        tab = self.current
        index = find_name_prefix(tab.rows, prefix, tab.selected_row, include_current)
        if index < 0:
            return False
        if index != tab.selected_row or tab.selection != {tab.rows[index]['_name']}:
            self.select(index)
        return True

    @Slot(int,int)
    def pick(self,index,modifiers):
        tab=self.current
        if not 0<=index<len(tab.rows):return
        name=tab.rows[index]['_name']
        shift=bool(modifiers & Qt.ShiftModifier.value);control=bool(modifiers & Qt.ControlModifier.value)
        if shift:
            anchor = tab.row_position(tab.anchor, tab.selected_row)
            names={row['_name'] for row in tab.rows[max(0,min(anchor,index)):max(anchor,index)+1]}
            selection = tab.selection | names if control else names
        elif control:
            selection = tab.selection ^ {name}
            tab.anchor=name
        else:
            selection = {name}
            tab.anchor = name
        tab.selected,tab.selected_row=name,index
        self.set_selection(selection)

    @Slot(int,int)
    def stepModified(self,distance,modifiers):
        if not self.current.rows:return
        index=max(0,min(len(self.current.rows)-1,self.selectedRow+distance))
        if modifiers & Qt.ControlModifier.value and not modifiers & Qt.ShiftModifier.value:
            self._selection_revision += 1
            self.current.selected_row=index;self.current.selected=self.current.rows[index]['_name']
            self.checkpoint_selection(self.current)
            self.publish()
        else:self.pick(index,modifiers)

    @Slot(int, str, 'QVariantList', int, int)
    def selectGridRegion(self, generation, revision, indices, lead, modifiers):
        tab = self.current
        if (self._closing or self.busy or generation != self._generation
                or revision != self.selectionRevision
                or any(type(index) is not int or not 0 <= index < len(tab.rows) for index in indices)):
            return
        names = {tab.rows[index]['_name'] for index in indices}
        if modifiers & Qt.ShiftModifier.value:
            selection = tab.selection | names
        elif modifiers & Qt.ControlModifier.value:
            selection = tab.selection ^ names
        else:
            selection = names
        if lead in indices:
            tab.selected_row = lead
            tab.selected = tab.rows[lead]['_name']
        elif selection and tab.selected not in selection:
            tab.selected_row = next(i for i, row in enumerate(tab.rows) if row['_name'] in selection)
            tab.selected = tab.rows[tab.selected_row]['_name']
        if selection:
            tab.anchor = tab.selected
        self.set_selection(selection)

    @Slot(int)
    def step(self,distance):self.stepModified(distance,0)

    @Slot()
    def selectAll(self):
        tab = self.current
        if tab.row_positions is None:
            self.set_selection({row['_name'] for row in tab.rows})
        else:
            self.set_selection(tab.selection if len(tab.selection) == len(tab.rows) else set(tab.row_positions))

    @Slot()
    def clearSelection(self):
        self.current.anchor = self.current.selected
        self.set_selection(set())

    @Slot(int)
    def activate(self, index):
        if 0 <= index < len(self.current.rows):
            row = self.current.rows[index]
            if row['directory']: self.go(row['_path'])
            elif self.opener:
                if row['_name'] not in self.current.selection:self.select(index)
                self.opener.showSelected()

    @Slot(bool)
    def setHidden(self, value):
        if self.current.hidden != value:
            self.current.hidden = value
            self.save_tab_state()
            self.refresh()

    @Slot(int)
    def setSort(self, index):
        if 0 <= index < 4:
            self.current.sort = index
            if self._folder_sorts is not None:
                self._folder_sorts.remember(self.current)
            self.save_tab_state()
            self.refresh()

    @Slot(int)
    def sortByColumn(self, index):
        if self._closing or not 0 <= index < 4:
            return
        if index == self.current.sort:
            self.setDescending(not self.current.descending)
        else:
            self.current.descending = False
            self.setSort(index)

    @Slot(bool)
    def setDescending(self, value):
        tab = self.current
        if self._closing or tab.descending == value:
            return
        tab.descending = value
        if self._folder_sorts is not None:
            self._folder_sorts.remember(tab)
        self.save_tab_state()
        if (tab.loading or tab.error or not tab.watching or self._process is None
                or self._process.state() != QProcess.Running):
            self.refresh()
            return

        # The reader groups folders before files in either direction.
        original = tab.rows if tab.unfiltered_rows is None else tab.unfiltered_rows
        first_file = next((i for i, row in enumerate(original) if not row['directory']), len(original))
        rows = self.filter_rows(tab, [*reversed(original[:first_file]), *reversed(original[first_file:])])
        self._generation += 1
        positions = RowIndex(rows).positions
        tab.selected_row = positions.get(tab.selected, -1)
        self.apply_scan_rows(tab, rows, tab.selection, same_directory=True, positions=positions)
        self.events.append(dict(event='sort_reversed', generation=self._generation))
        self.publish()

    @Slot()
    def newTab(self):
        self.open_tab(self.current.path)

    def open_tab(self, path):
        return self.open_tabs([path])

    def open_tabs(self, paths):
        if self._closing or not paths:
            return False
        if len(self._tabs) + len(paths) > MAX_TABS:
            self.current.error = f'You can have up to {MAX_TABS} tabs open.'
            self.publish()
            return False
        tabs = [self.fresh_tab(identity, path) for identity, path in enumerate(paths, self._next_id)]
        self.insert_tabs(len(self._tabs), tabs)
        return True

    def insert_tab(self, index, tab):
        self.insert_tabs(index, [tab])

    def begin_tab_change(self):
        self.cancel()
        # Save pending changes with the live index. The incoming tab's normal
        # scan will populate its own index without a synchronous rebuild.
        self.capture_selection(self.current)
        self.beginResetModel()
        self.current.row_positions = None

    def insert_tabs(self, index, tabs):
        self.begin_tab_change()
        tabs[-1].loading = True
        self._tabs[index:index] = tabs
        self._next_id += len(tabs)
        self._active = index + len(tabs) - 1
        self.endResetModel()
        self.publish(path=True, tabs=True)
        self.refresh()

    def copy_tab_view(self, source, identity):
        if not source.selection_pending:
            self.capture_selection(source, force=True)
        copy = Tab.from_state(identity, source.snapshot())
        copy.history_views = dict(source.history_views)
        return copy

    @Slot(int, result=bool)
    def duplicateTab(self, identity):
        source = self.tab_by_id(identity)
        if not self.canAddTab or source is None:
            return False
        self.insert_tab(self._tabs.index(source) + 1, self.copy_tab_view(source, self._next_id))
        return True

    @Slot(int)
    def switchTab(self, index):
        if 0 <= index < len(self._tabs) and index != self._active:
            self.begin_tab_change()
            self._active = index
            self.current.loading = True
            self.endResetModel()
            self.publish(path=True)
            self.refresh()

    @Slot(int)
    def cycleTab(self, direction): self.switchTab((self._active+direction) % len(self._tabs))

    @Slot(int, int, result=bool)
    def moveTabBefore(self, identity, before):
        moving = self.tab_by_id(identity)
        target = self.tab_by_id(before) if before else None
        if self._closing or moving is None or (before and target is None):
            return False
        source = self._tabs.index(moving)
        boundary = self._tabs.index(target) if target is not None else len(self._tabs)
        destination = boundary - int(boundary > source)
        if source == destination:
            return False
        current = self.current
        self._tabs.pop(source)
        self._tabs.insert(destination, moving)
        self._active = self._tabs.index(current)
        self._tab_model.move(source, destination)
        self.save_tab_state()
        self.publish(tabs=True)
        return True

    @Slot(result=bool)
    def reopenClosedTab(self):
        if not self.canReopenClosedTab:
            return False
        closed = self._closed_tabs.pop()
        tab = Tab.from_state(self._next_id, closed.state)
        tab.history_views = closed.history_views
        self.insert_tab(min(closed.index, len(self._tabs)), tab)
        return True

    @Slot(result=bool)
    def closeTab(self):
        return self.closeTabById(self.current.identity)

    @Slot(int, result=bool)
    def closeTabById(self, identity):
        tab = self.tab_by_id(identity)
        if self._closing or len(self._tabs) < 2 or tab is None:
            return False
        index = self._tabs.index(tab)
        active = self._active - int(index < self._active)
        self.remember_closed_tab(index)
        self.remove_tabs({index}, min(active, len(self._tabs) - 2))
        return True

    def remember_closed_tab(self, index):
        tab = self._tabs[index]
        if valid_path(tab.path):
            if not tab.selection_pending:
                self.capture_selection(tab, force=True)
            history, position = bounded_history(tab.history, tab.position)
            state = replace(tab.snapshot(), history=history, position=position)
            start = tab.position - position
            views = {index - start: view for index, view in tab.history_views.items()
                     if start <= index < start + len(history)}
            self._closed_tabs.append(ClosedTab(index, state, views))

    @Slot(int, bool, result=bool)
    def closeOtherTabs(self, identity, right_only):
        retained = self.tab_by_id(identity)
        if self._closing or retained is None:
            return False
        index = self._tabs.index(retained)
        removed = range(index + 1, len(self._tabs)) if right_only else [
            position for position in range(len(self._tabs)) if position != index]
        if not removed:
            return False
        for position in reversed(removed):
            self.remember_closed_tab(position)
        self.remove_tabs(set(removed), index if right_only else 0)
        return True

    def remove_tabs(self, positions, active, *, save=True):
        remaining = [tab for index, tab in enumerate(self._tabs) if index not in positions]
        switching = remaining[active] is not self.current
        if switching:
            self.begin_tab_change()
            remaining[active].loading = True
        self._tabs = remaining
        self._active = active
        if switching:
            self.endResetModel()
        elif save:
            self.save_tab_state()
        self.publish(path=switching, tabs=True, save=save)
        if switching:
            self.refresh()

    @Slot()
    def taskSettled(self):
        if self.closingReady:
            self.changed.emit()
            QTimer.singleShot(0, self, self.closeReady.emit)

    @Slot()
    def shutdown(self):
        if self._closing: return
        self._closing = True
        self._view_checkpoint.stop()
        if self.folder_search is not None:
            self.folder_search.close()
        if self.preview is not None:self.preview.shutdown()
        if self.views is not None:
            self.views.shutdown()
        if self.opener is not None:self.opener.cancel()
        if self.tasks is not None:self.tasks.shutdown()
        if self.opener is not None:self.opener.cancel()
        self.cancel()
        self.cancel_favorite_probe()
        self.clear_address_request()
        for process in tuple(self._readers):
            if shiboken6.isValid(process): process.kill()
        if self.closingReady:
            self.changed.emit()
            QTimer.singleShot(0, self, self.closeReady.emit)

    @Slot('QVariantMap')
    def recordUi(self, ui):
        if self._diagnostic_path is not None:
            ui['scale'] = self.renderScale
            ui['nativeFocused'] = QGuiApplication.focusWindow() is self.window
            focused = QGuiApplication.focusWindow()
            ui['focusWindow'] = None if focused is None else dict(title=focused.title(),
                pointer=str(shiboken6.getCppPointer(focused)[0]), objectName=focused.objectName())
            if ui == self.ui: return
            self.ui = ui
            self.record()

    def record(self):
        path = self._diagnostic_path
        if path is None:
            return
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(window_slot=self.window_slot, path=self.path, tabs=self.tabs, active=self._active, busy=self.busy,
            hidden=self.showHidden, sort=self.sortIndex, descending=self.descending, error=self.error,
            tab_session_error=self.tabSessionError, favorite_warning=self.favoriteWarning,
            favorites=self.favorites, current_favorite=self.currentFavorite,
            read_only=self.current.read_only, watching=self.current.watching, selected=self.selectedRow, selected_rows=self.selectedRows, rows=[self.visible_row(r) for r in self.current.rows],
            places=self.places, worker_pid=self._process.processId() if self._process else None,
            search_pid=self.folder_search.reader_pid if self.folder_search else None,
            generation=self._generation, events=self.events[-32:], task=self.tasks._task, task_history=self.tasks.history, batches=self.tasks.batches, task_message=self.tasks.message, task_busy=self.tasks.busy, task_worker_pid=self.tasks.process.processId() if self.tasks.process else None, preview=self.preview.snapshot(), open_message=self.opener.message, ui=self.ui), ensure_ascii=True))
        temporary.replace(path)


class FolderSorts(QObject):
    changed = Signal()
    LIMIT = 256

    def __init__(self, path, parent):
        super().__init__(parent)
        self.path = path
        self.records = {}
        self.warning = ''
        try:
            records = read_private_json(path, 32768)
            if not isinstance(records, dict) or len(records) > self.LIMIT:
                raise ValueError
            for key, order in records.items():
                if (len(key) != 64 or any(c not in '0123456789abcdef' for c in key)
                        or not isinstance(order, list) or len(order) != 2
                        or type(order[0]) is not int or not 0 <= order[0] < 4
                        or type(order[1]) is not bool):
                    raise ValueError
            self.records = records
        except FileNotFoundError:
            pass
        except (ValueError, OSError, RecursionError):
            self.warning = 'Could not read folder sort preferences.'
        self.timer = QTimer(self, singleShot=True, interval=250)
        self.timer.timeout.connect(self.flush)
        QGuiApplication.instance().aboutToQuit.connect(self.finish)

    @staticmethod
    def key(tab):
        return sha256(os.fsencode(os.path.normpath(tab.path))).hexdigest()

    def restore(self, tab):
        tab.sort, tab.descending = self.records.get(self.key(tab), (0, False))

    def remember(self, tab):
        key = self.key(tab)
        self.records.pop(key, None)
        if tab.sort or tab.descending:
            self.records[key] = [tab.sort, tab.descending]
        if len(self.records) > self.LIMIT:
            del self.records[next(iter(self.records))]
        self.timer.start()

    def finish(self):
        if self.timer.isActive():
            self.timer.stop()
            self.flush()

    def flush(self):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json(self.path, self.records)
        except OSError:
            warning = 'Could not save folder sort preferences.'
        else:
            warning = ''
        if warning != self.warning:
            self.warning = warning
            self.changed.emit()


class FilesWindows(QObject):
    viewChanged = Signal()
    iconSizeChanging = Signal()
    columnWidthsChanged = Signal()
    windowListChanged = Signal()

    def __init__(self, appearance, outputs, session):
        super().__init__()
        self.appearance = appearance
        self.outputs = outputs
        self.session = session
        self._compositor_fits_windows = (
            QGuiApplication.platformName() == 'wayland'
            and 'Luma' in os.environ.get('XDG_CURRENT_DESKTOP', '').split(':')
        )
        self.clipboard = FileClipboard(self)
        self.thumbnails = Thumbnails(self)
        state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
        self.favorites = Favorites(state/'luma/files-favorites.json', self)
        config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')
        self.folder_sorts = FolderSorts(config/'luma/files-sort.json', self)
        self.folder_sorts.changed.connect(self.viewChanged)
        self._view_path = config/'luma/files-view.json'
        self._icon_size_path = config/'luma/files-icon-size.json'
        self._columns_path = config/'luma/files-columns.json'
        self._column_widths = [142, 154, 82]
        self._columns_warning = ''
        try:
            record = read_private_json(self._columns_path, 256)
            if not isinstance(record, dict) or not self.valid_widths(record.get('widths')):
                raise ValueError('Invalid Files column widths')
            self._column_widths = record['widths']
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            self._columns_warning = 'Could not read the Files column widths.'
        self._view_mode = 'list'
        self._icon_size = 1
        self._view_warning = ''
        self._icon_size_warning = ''
        try:
            value = read_private_json(self._view_path, 256)
            if not isinstance(value, dict) or set(value) != {'view'} or value['view'] not in VIEW_MODES:
                raise ValueError('Unknown Files view preference')
            self._view_mode = value['view']
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            self._view_warning = 'Could not read the Files view preference.'
        try:
            value = read_private_json(self._icon_size_path, 256)
            if not isinstance(value, dict) or value.get('size') not in ICON_SIZES:
                raise ValueError('Unknown Files icon size')
            self._icon_size = ICON_SIZES.index(value['size'])
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            self._icon_size_warning = 'Could not read the Files icon size.'
        self.placement = None
        if session is not None:
            try:
                self.placement = WindowPlacement()
            except (OSError, TypeError, AttributeError) as error:
                print(f'Could not initialize Files window placement: {error}', file=sys.stderr)
        self.opened = {}
        self._next_window_id = 1
        self.restore_pickers = {}
        self.folder_drop = FolderDrop(self)
        self.closing = set()
        self.quit_shortcut = QShortcut(QKeySequence('Ctrl+Q'), self)
        self.quit_shortcut.setContext(Qt.ApplicationShortcut)
        self.quit_shortcut.setAutoRepeat(False)
        self.quit_shortcut.activated.connect(self.quit)
        self.context_socket = None
        if directory := os.environ.get('LUMA_APPLICATION_STATE_DIR'):
            self.listen_for_context(Path(directory))

    def listen_for_context(self, directory):
        # Unlike diagnostics, this produces no log, polling timer or disk
        # writes during navigation. A connection receives one snapshot only.
        listener = None
        try:
            with endpoint(directory) as address:
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_NONBLOCK)
                listener.bind(address)
                listener.listen(4)
        except OSError:
            if listener:
                listener.close()
            return
        self.context_path = directory/SOCKET_NAME
        self.context_socket = listener
        self.context_notifier = QSocketNotifier(listener.fileno(), QSocketNotifier.Type.Read, self)
        self.context_notifier.activated.connect(self.send_context)

    def send_context(self):
        try:
            peer, _ = self.context_socket.accept()
            with peer:
                peer.setblocking(False)
                for slot, (browser, _) in self.opened.items():
                    window = browser.window
                    if slot in self.closing or not window.isVisible() or window is not QGuiApplication.focusWindow():
                        continue
                    focus = window.property('collaborationFocus')
                    preview = browser.preview if window.property('previewVisible') else None
                    tasks = browser.tasks
                    state = dict(title=window.title(), width=window.width(), height=window.height(),
                                 slot=browser.window_id, tab=browser.current.identity, path=browser.path,
                                 focus=focus, **browser.collaboration_selection(focus),
                                 modal=window.property('collaborationModal') or None,
                                 conflict_item=tasks.conflictItemId or None,
                                 name_error=window.property('collaborationNameError') or None,
                                 preview=preview.kind if preview else None,
                                 busy=browser.busy or browser.addressPending or tasks.busy or bool(preview and preview.busy),
                                 **tasks.operation_state())
                    if focus == 'listing' and window.property('listShortcutEnabled') and window.property('menuAvailable'):
                        # Older releases used Enter for default open and Ctrl+O for the chooser.
                        state['can_open'] = state['selected_name'] is not None
                    if focus in ('destination', 'address') and (field := window.property('collaborationEntry')):
                        text = field.property('text')
                        state['entry'] = dict(selected=field.property('selectedText') == text,
                                              digest=sha256(text.encode('utf-8')).hexdigest())
                    if (os.environ.get('LUMA_AGENT_DOCUMENTS') == '1' and focus == 'listing'
                            and not state['modal'] and not state['busy']):
                        tab = browser.current
                        start = max(0, tab.selected_row - 8)
                        state['listing'] = dict(total=len(tab.rows), start=start, entries=[
                            dict(name=display(row['_name']), directory=row['directory'])
                            for row in tab.rows[start:start+24]])
                    peer.send(json.dumps(state).encode())
                    break
        except OSError:
            pass  # An inspector may time out or leave at any point.

    @Property(bool, notify=viewChanged)
    def iconView(self):
        return self._view_mode == 'icons'

    @Property(str, notify=viewChanged)
    def viewMode(self):
        return self._view_mode

    @Property(int, notify=windowListChanged)
    def windowCount(self):
        return len(self.opened) - len(self.closing)

    @Property(str, notify=viewChanged)
    def viewWarning(self):
        return '\n'.join(filter(None, (self._view_warning, self._icon_size_warning, self._columns_warning,
                                        self.folder_sorts.warning)))

    @Property('QVariantList', constant=True)
    def columnMinimums(self):
        return list(COLUMN_MINIMUMS)

    @staticmethod
    def valid_widths(widths):
        return (isinstance(widths, list) and len(widths) == 3
                and all(type(w) is int and minimum <= w <= 32768
                        for w, minimum in zip(widths, COLUMN_MINIMUMS[1:])))

    @Property('QVariantList', notify=columnWidthsChanged)
    def columnWidths(self):
        return self._column_widths

    @Slot(int, int, int)
    def setColumnWidths(self, kind, modified, size):
        widths = [kind, modified, size]
        if not self.valid_widths(widths) or (widths == self._column_widths and not self._columns_warning):
            return
        try:
            self._columns_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json(self._columns_path, {'widths': widths})
        except OSError:
            self._columns_warning = 'Could not save the Files column widths.'
        else:
            self._columns_warning = ''
            self._column_widths = widths
            self.columnWidthsChanged.emit()
        self.viewChanged.emit()

    @Property(int, notify=viewChanged)
    def iconSize(self):
        return self._icon_size

    @Slot(bool)
    def setIconView(self, enabled):
        self.setViewMode('icons' if enabled else 'list')

    @Slot(str)
    def setViewMode(self, mode):
        if mode not in VIEW_MODES or (mode == self._view_mode and not self._view_warning):
            return
        try:
            self._view_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json(self._view_path, {'view': mode})
            self._view_mode = mode
            self._view_warning = ''
        except OSError:
            self._view_warning = 'Could not save the Files view preference.'
        self.viewChanged.emit()

    @Slot(int)
    def setIconSize(self, size):
        if not 0 <= size < len(ICON_SIZES) or (size == self._icon_size and not self._icon_size_warning):
            return
        try:
            self._icon_size_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json(self._icon_size_path, {'size': ICON_SIZES[size]})
        except OSError:
            self._icon_size_warning = 'Could not save the Files icon size.'
        else:
            if self._icon_size != size:
                self.iconSizeChanging.emit()
                self._icon_size = size
            self._icon_size_warning = ''
        self.viewChanged.emit()

    def share_task_journal(self, source, journal):
        for slot, (browser, _) in tuple(self.opened.items()):
            if slot != source:
                browser.tasks.receive_journal(journal)

    def open(self, initial, slot, *, starting=False, reveal=None, initial_tab=None, start_in_trash=False,
             before_show=None, extra_folders=(), review_empty_trash=False):
        browser = Browser(initial, tab_session=self.session, window_slot=slot, file_clipboard=self.clipboard,
                          reveal=reveal, favorites=self.favorites, folder_sorts=self.folder_sorts,
                          initial_tab=initial_tab, extra_folders=extra_folders)
        engine = QQmlApplicationEngine()
        engine.addImageProvider('preview', browser.preview.provider)
        engine.addImageProvider(browser.views.preview.image_provider, browser.views.preview.provider)
        engine.addImageProvider('file-thumbnails', ThumbnailImages(self.thumbnails))
        context = engine.rootContext()
        self.appearance.bind_engine(engine)
        self.appearance.languageChanged.connect(browser.retranslate)
        context.setContextProperty('outputs', self.outputs)
        context.setContextProperty('compositorFitsWindow', self._compositor_fits_windows)
        context.setContextProperty('browser', browser)
        context.setContextProperty('fileTasks', browser.tasks)
        context.setContextProperty('fileClipboard', self.clipboard)
        context.setContextProperty('filePreview', browser.preview)
        context.setContextProperty('browseViews', browser.views)
        context.setContextProperty('selectionPreview', browser.views.preview)
        context.setContextProperty('fileOpener', browser.opener)
        context.setContextProperty('folderSearch', browser.folder_search)
        context.setContextProperty('fileWindows', self)
        context.setContextProperty('fileThumbnails', self.thumbnails)
        if start_in_trash:
            engine.setInitialProperties({'startInTrash': True, 'reviewEmptyTrashOnOpen': review_empty_trash})
        engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('Files.qml'))))
        if not engine.rootObjects():
            shiboken6.delete(engine)
            shiboken6.delete(browser)
            return False
        browser.window = engine.rootObjects()[0]
        browser.window_id = self._next_window_id
        self._next_window_id += 1
        browser.window.installEventFilter(browser)
        browser.renderScaleChanged.emit()
        self.opened[slot] = (browser, engine)
        browser.tasks.journalUpdated.connect(lambda journal: self.share_task_journal(slot, journal))
        browser.tasks.cancelRestoreFolderPicker.connect(lambda: self.cancel_restore_folder_picker(slot))
        if self.session is not None:
            identity = self.session.identity(slot, legacy_primary=starting and slot == 1)
            if not self.placement or not self.placement.tag(browser.window, slot, identity):
                browser.placement_warning = 'Files window positions could not be restored.'
        self.folder_drop.register(browser)
        if before_show is not None:
            before_show(browser.window)
        if self._compositor_fits_windows:
            # Keep the requested size for the compositor's floating-window restore.
            browser.window.show()
        else:
            self.outputs.show_fitted_window(browser.window)
        if initial_tab is None:
            browser.save_tab_state()
        browser.changed.emit()
        self.windowListChanged.emit()
        return True

    @Slot(QObject, str, result=bool)
    def browseRestoreFolder(self, source, folder):
        slot = source.window_slot
        if slot not in self.opened or slot in self.closing or slot in self.restore_pickers:
            return False
        initial = source.tasks.begin_restore_folder_picker(folder)
        if initial is None:
            return False
        from chooser import Chooser, load_chooser_window
        chooser = Chooser(dict(mode='directory', bind_directory=True, current_folder=initial,
                               app_id='Files', title='Select Restore Folder', accept_label='Choose Folder'))
        loaded = load_chooser_window(chooser, self.appearance, self.outputs)
        if loaded is None:
            chooser.cancel()
            chooser.deleteLater()
            source.tasks.finish_restore_folder_picker(None)
            return False
        engine, window = loaded
        self.restore_pickers[slot] = chooser, engine
        chooser.finished.connect(lambda: QTimer.singleShot(0, self, lambda: self.finish_restore_folder_picker(slot)))
        window.setTransientParent(source.window)
        window.setModality(Qt.WindowModality.WindowModal)
        self.outputs.show_fitted_window(window)
        return True

    def cancel_restore_folder_picker(self, slot):
        if active := self.restore_pickers.get(slot):
            active[0].cancel()

    def finish_restore_folder_picker(self, slot):
        if not (active := self.restore_pickers.pop(slot, None)):
            return
        chooser, engine = active
        selection = chooser.directory_selection
        shiboken6.delete(engine)
        shiboken6.delete(chooser)
        if current := self.opened.get(slot):
            current[0].tasks.finish_restore_folder_picker(selection)

    @Slot(QObject)
    def newWindow(self, source):
        self.open_new_window(source, source.current.path)

    @Slot(QObject, int)
    def openFolderWindow(self, source, index):
        if target := source.selected_folder_target(index):
            self.open_new_window(source, target['path'])

    @Slot(QObject, int)
    def moveTabToNewWindow(self, source, identity):
        selected = self.move_tab_source(source, identity)
        if selected is None:
            return
        moved = source.copy_tab_view(selected, 1)
        slot = self.open_new_window(source, moved.path, initial_tab=moved)
        if slot is not None:
            destination, _ = self.opened[slot]
            self.finish_tab_move(source, selected, destination)

    @Slot(QObject, result='QVariantList')
    def tabMoveDestinations(self, source):
        windows = [(slot, browser, display(browser.current.path)) for slot, (browser, _) in sorted(self.opened.items())
                   if browser is not source and slot not in self.closing and not browser._closing]
        paths = Counter(path for _, _, path in windows)
        return [dict(id=browser.window_id, slot=slot, path=path, repeated=paths[path] > 1, available=browser.canAddTab)
                for slot, browser, path in windows]

    @Slot(QObject, int, int, result=bool)
    def moveTabToWindow(self, source, identity, destination_id):
        destination = next((browser for slot, (browser, _) in self.opened.items()
                            if browser.window_id == destination_id and slot not in self.closing), None)
        if destination is None or destination is source or not destination.canAddTab:
            return False
        selected = self.move_tab_source(source, identity, destination)
        if selected is None:
            return False
        moved = source.copy_tab_view(selected, destination._next_id)
        destination.append_background_tabs([moved], save=False)
        self.finish_tab_move(source, selected, destination)
        return True

    def move_tab_source(self, source, identity, destination=None):
        if source.window_slot in self.closing or source._closing or len(source._tabs) < 2:
            return None
        selected = source.tab_by_id(identity)
        if selected is None:
            return None
        windows = (source, destination) if destination is not None else (source,)
        if self.session and self.session.writable and any(not valid_path(tab.path) for window in windows for tab in window._tabs):
            source.current.error = 'A folder path is too long to save the tabs for this Files window.'
            source.publish()
            return None
        return selected

    def finish_tab_move(self, source, selected, destination):
        index = source._tabs.index(selected)
        active = min(source._active - int(index < source._active), len(source._tabs) - 2)
        source.remove_tabs({index}, active, save=False)
        if self.session:
            self.session.update_windows({source.window_slot: source.tab_state(),
                                         destination.window_slot: destination.tab_state()})

    def open_dock_window(self, source, target, request, *, start_in_trash=False):
        if start_in_trash:
            windows = [source, *(browser for browser, _ in self.opened.values() if browser is not source)]
            for browser in windows:
                if (not browser._closing and browser.window_slot not in self.closing
                        and browser.window.property('showingTrash')):
                    surface = browser.window.winId()
                    if surface and self.folder_drop.library.files_folder_reuse_trash(target, request, surface):
                        return
                    break
        created = self.folder_drop.library.files_window_created
        slot = self.open_new_window(source, str(Path.home()), start_in_trash=start_in_trash,
                                    before_show=lambda window: created(target, request, window.winId()))
        if slot is None:
            created(target, request, None)

    @Slot(QObject, bool)
    def setTrashVisible(self, browser, visible):
        self.folder_drop.set_trash_visible(browser, visible)

    def open_new_window(self, source, path, *, initial_tab=None, start_in_trash=False, before_show=None):
        if source.window_slot in self.closing or source._closing:
            return
        slot = next((n for n in range(1, MAX_WINDOWS + 1) if n not in self.opened), None)
        if slot is None:
            source.current.error = f'You can have up to {MAX_WINDOWS} Files windows.'
        elif self.open(path, slot, initial_tab=initial_tab, start_in_trash=start_in_trash, before_show=before_show):
            return slot
        else:
            source.current.error = 'Could not open a new Files window.'
        source.publish()

    @Slot(QObject)
    def closeWindow(self, browser):
        slot = browser.window_slot
        if slot in self.closing:
            return
        self.closing.add(slot)
        self.windowListChanged.emit()
        if self.session is not None:
            self.session.close(slot)
        # Release the QML engine after its accepted closing event returns.
        QTimer.singleShot(0, self, lambda: self.release(slot))

    def quit(self):
        for browser, _ in tuple(self.opened.values()):
            if browser.window_slot not in self.closing:
                browser.window.close()

    def release(self, slot):
        browser, engine = self.opened.pop(slot)
        self.thumbnails.discard(slot)
        self.folder_drop.release(browser)
        browser.cancel()
        shiboken6.delete(engine)
        shiboken6.delete(browser)
        self.closing.discard(slot)

    def dispose(self):
        if self.context_socket:
            self.context_notifier.setEnabled(False)
            self.context_socket.close()
            try:
                self.context_path.unlink(missing_ok=True)
            except OSError:
                pass
        self.thumbnails.stop()
        for slot in tuple(self.restore_pickers):
            self.cancel_restore_folder_picker(slot)
            self.finish_restore_folder_picker(slot)
        for slot in tuple(self.opened):
            self.release(slot)
        self.folder_drop.close()
        if self.placement:
            self.placement.close()


def create_application(argv):
    if os.environ.get('LUMA_SHELL_INPUT_RECEIPTS') != '1':
        return QGuiApplication(argv)
    from luma.shell.input_receipts import ReceiptApplication
    app = ReceiptApplication(argv)
    app.install_input_receipts()
    return app


def main():
    verified_fonts = take_files_profile()
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory')
    parser.add_argument('--reveal-selection')
    startup_view = parser.add_mutually_exclusive_group()
    startup_view.add_argument('--desktop-folder', dest='place', action='store_const', const='Desktop')
    startup_view.add_argument('--place', choices=LOCATIONS)
    startup_view.add_argument('--trash', action='store_true')
    startup_view.add_argument('--review-empty-trash', action='store_true', help='open Trash and review its current contents for deletion')
    startup_view.add_argument('--new-window', action='store_true', help='open a fresh Files window in Home')
    parser.add_argument('folders', nargs='*')
    args = parser.parse_args()
    if args.directory is not None and args.folders:
        parser.error('Use either --directory or positional folders')
    folders = [args.directory] if args.directory is not None else args.folders
    if args.place:
        if folders or args.reveal_selection is not None:
            parser.error('A standard location cannot be combined with a folder or selection')
        location = standard_folders().get(args.place)
        if not location:
            parser.error(f'No separate {args.place} folder configured')
        folders = [location]
    if len(folders) > MAX_TABS:
        parser.error(f'Choose at most {MAX_TABS} folders')
    opens_trash = args.trash or args.review_empty_trash
    if (opens_trash or args.new_window) and (folders or args.reveal_selection is not None):
        parser.error('Choose Trash, a new Home window, or folders')
    reveal = None
    if args.reveal_selection is not None:
        if len(folders) != 1:
            parser.error('Revealing a file requires exactly one folder')
        try:
            reveal = read_selected_entry(json.loads(args.reveal_selection))
        except (ValueError, UnicodeError):
            parser.error('Invalid initial file selection')
    app = create_application(sys.argv)
    app.setApplicationName('Luma Files')
    app.setDesktopFileName('org.luma.Files')
    appearance = Appearance(app, verified_fonts=verified_fonts, multiple_engines=True,
                            translator=FilesTranslator, display_name=('Files', 'Files'))
    outputs = OutputObserver(app)
    tab_session = None
    mode = os.environ.get('LUMA_MANAGED_FILES_TABS')
    state_home = os.environ.get('XDG_STATE_HOME')
    if not (opens_trash or args.new_window or folders) and mode in ('save', 'restore') and state_home:
        tab_session = TabSession(Path(state_home)/'files-tabs.json', restore=mode == 'restore')
    initial = folders[0] if folders else str(Path.home())
    windows = FilesWindows(appearance, outputs, tab_session)
    slots = tuple(tab_session.windows) if tab_session and tab_session.windows else (1,)
    try:
        for slot in slots:
            if not windows.open(initial, slot, starting=True, reveal=reveal, start_in_trash=opens_trash,
                                extra_folders=folders[1:], review_empty_trash=args.review_empty_trash):
                return 1
        return app.exec()
    finally:
        windows.dispose()


if __name__ == '__main__':
    sys.modules.setdefault('main', sys.modules[__name__])
    raise SystemExit(main())
