"""Shared Luma tokens and live appearance, contrast and motion preferences."""
from dataclasses import replace
import ctypes
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
import weakref

from PySide6.QtCore import QEvent, QJsonValue, QLibraryInfo, QLocale, QObject, Property, Signal, Slot, Qt, QTimer, QTranslator
from PySide6.QtGui import QNativeInterface, QWindow, QColor, QPalette, QFont

from appearance_preferences import (DESKTOP_ITEM_ORDERS, DOCK_POSITIONS, DOCK_SIZES, HOT_CORNER_ACTIONS, HOT_CORNER_MODIFIERS, HOT_CORNER_NAMES,
                                    MENU_BAR_AUTO_HIDE_MODES, MODES, TITLE_BAR_DOUBLE_CLICK_ACTIONS, TOKENS_PATH,
                                    UI_LANGUAGES, WALLPAPER_CLICK_MODES, Preferences, hot_corner_document,
                                    palette_colors, preference_path, read_preference, seconds_until_local_minute, valid_schedule)
from preference_watch import PreferenceWatch
from typography import configure
from window_material import MenuDecorations, WindowMaterial


class WindowTranslator(QTranslator):
    """Shared Qt Quick window controls for Simplified Chinese sessions."""
    labels = {
        'WindowTitleBar': {
            'Close %1': '关闭“%1”', 'Minimize %1': '最小化“%1”',
            'Close': '关闭', 'Minimize': '最小化', 'Window actions': '窗口操作',
            'Window layout': '窗口布局', 'Move & Resize': '移动与调整大小',
            'Fill work area': '填充', 'Center': '居中', 'Restore size': '恢复原大小',
            'Enter fullscreen': '进入全屏幕', 'Exit fullscreen': '退出全屏幕',
            'Tile left': '靠左平铺', 'Tile right': '靠右平铺',
            'Tile top': '靠上平铺', 'Tile bottom': '靠下平铺',
            'Tile top left': '左上角平铺', 'Tile top right': '右上角平铺',
            'Tile bottom left': '左下角平铺', 'Tile bottom right': '右下角平铺',
        },
        'ChromeButton': {'Unsaved changes': '有未存储的更改'},
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        return self.labels.get(context, {}).get(sourceText)


class Appearance(QObject):
    changed = Signal()
    languageChanged = Signal()
    windowMaterialChanged = Signal()
    menuDecorationChanged = Signal(QObject, bool)
    windowControlsChanged = Signal(QObject, int)
    titleAltChanged = Signal(QObject, bool)

    @Slot(QObject)
    def observeTitleKeys(self, window):
        if isinstance(window, QWindow):
            window.installEventFilter(self)
            if self._menu_decorations is None:
                self._menu_decorations = MenuDecorations(self.app)
                self._menu_decorations.changed.connect(self.menuDecorationChanged)
                self._menu_decorations.controlsChanged.connect(self.windowControlsChanged)
            self._menu_decorations.observe(window)

    @Slot(QObject, int)
    def offerWindowControls(self, window, controls):
        if self._menu_decorations and isinstance(window, QWindow):
            self._menu_decorations.set_controls(window, controls)

    @Slot(QObject, bool, result=bool)
    def requestWindowFullscreen(self, window, enabled):
        return bool(self._menu_decorations and isinstance(window, QWindow)
                    and self._menu_decorations.fullscreen(window, enabled))

    def eventFilter(self, window, event):
        kind = event.type()
        if kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.key() == Qt.Key.Key_Alt and not event.isAutoRepeat():
                self.titleAltChanged.emit(window, kind == QEvent.Type.KeyPress)
        elif kind == QEvent.Type.FocusOut:
            self.titleAltChanged.emit(window, False)
        elif kind == QEvent.Type.MouseButtonPress:
            # The modifier can already be held when an inactive window is clicked.
            self.titleAltChanged.emit(window, bool(event.modifiers() & Qt.KeyboardModifier.AltModifier))
        return False

    def __init__(self, app, *, verified_fonts=None, multiple_engines=False, translator=None, display_name=None):
        super().__init__(app)
        self.app = app
        self._translator = translator
        self._display_name = display_name
        self._effective_language = None
        self._translators = []
        self._window_material = None
        self._menu_decorations = None
        raw = TOKENS_PATH.read_bytes()
        self.source = json.loads(raw)
        self.digest = hashlib.sha256(raw).hexdigest()
        if self.source['version'] != 1 or set(self.source['colors']) != {'light', 'dark'}:
            raise ValueError('Unsupported Luma token schema')
        if set(self.source['colors']['light']) != set(self.source['colors']['dark']):
            raise ValueError('Appearance palettes must expose identical roles')
        contrast = self.source['highContrastColors']
        if set(contrast) != set(self.source['colors']) or any(
                set(contrast[scheme]) != set(palette) for scheme, palette in self.source['colors'].items()):
            raise ValueError('High contrast palettes must expose the same schemes and roles')
        self._accents = self.source['accents']
        self.fonts, self.typography_state = configure(app, self.source, verified_fonts=verified_fonts)
        self.path = preference_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._token_engine = None
        self._multiple_engines = multiple_engines
        self._preference = Preferences()
        self._scheme = 'light'
        self._error, self.revision = '', 0
        self._load_failed = False
        self.clock = QTimer(self)
        self.clock.setSingleShot(True)
        self.clock.setTimerType(Qt.TimerType.PreciseTimer)
        self.clock.timeout.connect(self.refresh_schedule)
        self.watcher = PreferenceWatch(self, self.path, topic='Appearance')
        self.watcher.changed.connect(self.directory_changed)
        self.reload()

    @Property(str, notify=changed)
    def language(self):
        return self._preference.language

    @Slot(str, result=bool)
    def chooseLanguage(self, language):
        return language in UI_LANGUAGES and self.save_preference(language=language)

    def apply_language(self):
        # Keep regional date, number and keyboard preferences independent of
        # the UI language. The original Qt strings are the English fallback.
        language = self.language
        if language == 'system':
            locale = QLocale.system()
            simplified = locale.language() == QLocale.Chinese and locale.script() == QLocale.SimplifiedHanScript
            language = 'zh-CN' if simplified else 'en'
        if language == self._effective_language:
            return
        self._effective_language = language
        for translator in self._translators:
            self.app.removeTranslator(translator)
            translator.deleteLater()
        self._translators.clear()
        if language == 'zh-CN':
            directory = QLibraryInfo.path(QLibraryInfo.TranslationsPath)
            for catalog in ('qtbase_zh_CN', 'qtdeclarative_zh_CN'):
                translator = QTranslator()
                if translator.load(catalog, directory):
                    self._translators.append(translator)
            self._translators.append(WindowTranslator(self))
            if self._translator:
                self._translators.append(self._translator(self))
            for translator in self._translators:
                self.app.installTranslator(translator)
        if self._display_name:
            self.app.setApplicationDisplayName(self.app.translate(*self._display_name))
        self.languageChanged.emit()

    def bind_engine(self, engine):
        engine.rootContext().setContextProperty('theme', self)
        self.languageChanged.connect(engine.retranslate)

    @Property(str, notify=changed)
    def scheme(self):
        return self._scheme

    @Property(str, notify=changed)
    def mode(self):
        return self._preference.mode

    @Property(str, notify=changed)
    def lightTime(self):
        return self._preference.light_at

    @Property(str, notify=changed)
    def darkTime(self):
        return self._preference.dark_at

    @Property(bool, notify=changed)
    def reduceMotion(self):
        return self._preference.reduce_motion

    @Property(bool, notify=changed)
    def highContrast(self):
        return self._preference.high_contrast

    @Property(bool, notify=changed)
    def translucentMenuBar(self):
        return self._preference.translucent_menu_bar

    @Property(str, notify=changed)
    def menuBarAutoHide(self):
        return self._preference.menu_bar_auto_hide

    @Property('QVariantMap', notify=changed)
    def hotCorners(self):
        return hot_corner_document(self._preference.hot_corners)

    @Property(str, notify=changed)
    def wallpaperClick(self):
        return self._preference.wallpaper_click

    @Property(str, notify=changed)
    def desktopItemOrder(self):
        return self._preference.desktop_item_order

    @Property(str, notify=changed)
    def titleBarDoubleClick(self):
        return self._preference.title_bar_double_click

    @Property(bool, notify=changed)
    def tileMargins(self):
        return self._preference.tile_margins

    @Property(bool, notify=changed)
    def tileByDragging(self):
        return self._preference.tile_by_dragging

    @Property(bool, notify=changed)
    def fillByDragging(self):
        return self._preference.fill_by_dragging

    @Property(bool, notify=changed)
    def tileWithAlt(self):
        return self._preference.tile_with_alt

    @Property(bool, notify=changed)
    def translucentDock(self):
        return self._preference.translucent_dock

    @Property(bool, notify=changed)
    def dockAutoHide(self):
        return self._preference.dock_auto_hide

    @Property(str, notify=changed)
    def dockSize(self):
        return self._preference.dock_size

    @Property(str, notify=changed)
    def dockPosition(self):
        return self._preference.dock_position

    @Property(bool, notify=changed)
    def dockMagnification(self):
        return self._preference.dock_magnification

    @Property(bool, notify=changed)
    def dockSeparateMinimized(self):
        return self._preference.dock_separate_minimized

    @Property(bool, notify=changed)
    def dockIndicators(self):
        return self._preference.dock_indicators

    @Property(bool, notify=changed)
    def dockRecentApps(self):
        return self._preference.dock_recent_apps

    @Property(bool, notify=changed)
    def translucentPopups(self):
        return self._preference.translucent_popups

    @Property(bool, notify=changed)
    def applicationBlur(self):
        return self._preference.application_blur

    @Slot(QObject, int, result=int)
    def windowLayout(self, window, choice):
        native = self.app.nativeInterface()
        if (not isinstance(window, QWindow) or not window.isVisible() or not window.isActive()
                or not isinstance(native, QNativeInterface.QWaylandApplication) or not native.display()):
            return 0
        if not hasattr(self, '_layout_request'):
            try:
                helper = Path(__file__).resolve().parents[1]/'.local/files-placement/libfiles-placement.so'
                request = ctypes.CDLL(str(helper)).luma_window_layout
                request.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)
                request.restype = ctypes.c_uint32
                self._layout_request = request
            except (OSError, AttributeError):
                self._layout_request = None
        if not self._layout_request:
            return 0
        surface = window.winId()
        return self._layout_request(int(native.display()), surface, choice) if surface else 0

    @Slot(QObject, int, int, int, int, int, int, int, int, bool, result=bool)
    def updateWindowMaterial(self, window, x, y, width, height, radius, side_width, side_y, side_height, requested):
        if self._window_material is None:
            if not requested:
                return False
            self._window_material = WindowMaterial(self.app)
            self._window_material.changed.connect(self.windowMaterialChanged)
        geometry = (x, y, width, height, radius, side_width, side_y, side_height)
        return self._window_material.update(window, geometry, requested)

    @Property(str, notify=changed)
    def accent(self):
        return self._preference.accent

    @Property('QVariantList', constant=True)
    def accentChoices(self):
        return [dict(value=name, label=choice['label']) for name, choice in self._accents.items()]

    @Property('QVariantMap', notify=changed)
    def accentPreviews(self):
        return {name: palette_colors(self.source, replace(self._preference, accent=name),
                                     self._scheme)['accent'] for name in self._accents}

    @Property(str, notify=changed)
    def error(self):
        return self._error

    @Property(QFont, constant=True)
    def uiFont(self):
        return self.fonts['ui']

    @Property(QFont, constant=True)
    def editorFont(self):
        return self.fonts['editor']

    @Slot(int, result=QFont)
    def scaledEditorFont(self, steps):
        font = QFont(self.fonts['editor'])
        font.setPixelSize(max(1, font.pixelSize() + 2 * steps))
        return font

    @Property(QFont, constant=True)
    def codeFont(self):
        return self.fonts['code']

    @Property('QVariantMap', notify=changed)
    def menuSelection(self):
        # Use the saturated fill and light ink together on both menu surfaces.
        scheme = self._scheme if self.highContrast else 'light'
        colors = palette_colors(self.source, self._preference, scheme)
        return dict(fill=colors['accent'], ink=colors['onAccent'])

    def bind_token_engine(self, engine):
        # Shell and Settings each use a single engine. Files and Notes may use several.
        if self._token_engine is not None:
            raise RuntimeError('Appearance already bound to a QML engine')
        if self._multiple_engines:
            raise RuntimeError('A shared appearance cannot hold an engine-specific snapshot')
        self._token_engine = weakref.ref(engine)
        engine.destroyed.connect(self._detach_token_engine)
        self._qml_tokens = self._engine_tokens()

    @Slot()
    def _detach_token_engine(self):
        self._token_engine = None
        self._qml_tokens = self.token_values

    def _engine_tokens(self):
        # A JSON value has no engine affinity. Qt creates a local object for
        # each read without converting the whole Python dictionary again.
        if self._multiple_engines:
            return QJsonValue.fromVariant(self.token_values)
        # A QVariantMap getter rebuilds the entire tree on each QML binding read.
        # Share one immutable snapshot in this engine until preferences change.
        engine = self._token_engine() if self._token_engine else None
        if engine is None:
            return self.token_values
        freeze = engine.globalObject().property('Object').property('freeze')

        def freeze_tree(value, source):
            for key, child in (source.items() if isinstance(source, dict) else enumerate(source)):
                if isinstance(child, (list, dict)):
                    freeze_tree(value.property(key), child)
            if freeze.call([value]).isError():
                raise RuntimeError('Cannot freeze QML theme tokens')

        tokens = engine.toScriptValue(self.token_values)
        freeze_tree(tokens, self.token_values)
        return tokens

    @Property('QVariant', notify=changed)
    def tokens(self):
        return self._qml_tokens

    def _token_values(self):
        colors = palette_colors(self.source, self._preference, self._scheme)
        secondary = (self.source['material']['glassMenuInk'][self._scheme]
                     if self.translucentPopups and not self.highContrast else colors)
        return dict(colors=colors, menuInk={key: secondary[key] for key in ('disabled', 'muted')},
                    **{key: self.source[key] for key in ('space', 'radius', 'font', 'layer', 'motion', 'material')})

    @Slot()
    def reload(self):
        self.read_settings(explicit=True)

    @Slot()
    def directory_changed(self):
        self.read_settings(explicit=False)

    def read_settings(self, *, explicit):
        try:
            preference = read_preference(self.path, self.source)
        except (OSError, ValueError):
            if not self.revision:
                self.apply(Preferences())
            self.report_error('Appearance could not be loaded. Your current preferences have been kept.',
                              load_failed=True)
            return
        # Sibling files share this watcher. An unchanged read cannot confirm
        # a failed save, but it can confirm repair of a malformed file.
        clear_error = explicit or self._load_failed or preference != self._preference
        self._load_failed = False
        self.apply(preference, clear_error=clear_error)

    @Slot()
    def refresh_schedule(self):
        self.apply(self._preference, clear_error=False)

    def apply(self, preference, *, clear_error=True):
        now = time.time()
        scheme = preference.effective_scheme(now)
        if preference.mode == 'auto':
            # Re-evaluate wall time once per local minute. Manual modes need no timer.
            self.clock.start(max(1, math.ceil(seconds_until_local_minute(now) * 1000)))
        else:
            self.clock.stop()
        error = '' if clear_error else self._error
        if self.revision and (preference, scheme, error) == (self._preference, self._scheme, self._error):
            return
        update_palette = not self.revision or (scheme, preference.high_contrast, preference.accent) != (
            self._scheme, self.highContrast, self.accent)
        update_language = not self.revision or preference.language != self.language
        self._preference, self._scheme, self._error = preference, scheme, error
        self.revision += 1
        self.token_values = self._token_values()
        self._qml_tokens = self._engine_tokens()
        if update_palette:
            self.apply_palette()
        if update_language:
            self.apply_language()
        self.changed.emit()
        self.record()

    def apply_palette(self):
        colors = self.token_values['colors']
        palette = QPalette()
        roles = {'Window': 'window', 'WindowText': 'text', 'Base': 'surface', 'AlternateBase': 'panel',
                 'Text': 'text', 'Button': 'panel', 'ButtonText': 'text', 'ToolTipBase': 'surface',
                 'ToolTipText': 'text', 'Accent': 'accent', 'Highlight': 'accent', 'HighlightedText': 'onAccent',
                 'PlaceholderText': 'muted', 'Link': 'accent', 'Light': 'border', 'Mid': 'border', 'Dark': 'sidebar'}
        for role, token in roles.items():
            palette.setColor(getattr(QPalette.ColorRole, role), QColor(colors[token]))
        for role in ('WindowText', 'Text', 'ButtonText', 'PlaceholderText'):
            palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(colors['disabled']))
        self.app.setPalette(palette)

    @Slot(str, result=bool)
    def choose(self, scheme):
        if scheme not in MODES:
            return False
        return self.save_preference(mode=scheme)

    @Slot(bool, result=bool)
    def chooseReducedMotion(self, reduced):
        return self.save_preference(reduce_motion=reduced)

    @Slot(bool, result=bool)
    def chooseHighContrast(self, contrast):
        return self.save_preference(high_contrast=contrast)

    @Slot(bool, result=bool)
    def chooseTranslucentMenuBar(self, enabled):
        return self.save_preference(translucent_menu_bar=enabled)

    @Slot(str, result=bool)
    def chooseMenuBarAutoHide(self, mode):
        return mode in MENU_BAR_AUTO_HIDE_MODES and self.save_preference(menu_bar_auto_hide=mode)

    @Slot(str, str, result=bool)
    def chooseHotCornerAction(self, corner, action):
        return corner in HOT_CORNER_NAMES and action in HOT_CORNER_ACTIONS and self.save_preference(
            hot_corner_change=(corner, {'action': action}))

    @Slot(str, str, result=bool)
    def chooseHotCornerModifier(self, corner, modifier):
        return corner in HOT_CORNER_NAMES and modifier in HOT_CORNER_MODIFIERS and self.save_preference(
            hot_corner_change=(corner, {'modifier': modifier}))

    @Slot(str, result=bool)
    def chooseWallpaperClick(self, mode):
        return mode in WALLPAPER_CLICK_MODES and self.save_preference(wallpaper_click=mode)

    @Slot(str, result=bool)
    def chooseDesktopItemOrder(self, order):
        return order in DESKTOP_ITEM_ORDERS and self.save_preference(desktop_item_order=order)

    @Slot(str, result=bool)
    def chooseTitleBarDoubleClick(self, action):
        return action in TITLE_BAR_DOUBLE_CLICK_ACTIONS and self.save_preference(title_bar_double_click=action)

    @Slot(bool, result=bool)
    def chooseTileMargins(self, enabled):
        return self.save_preference(tile_margins=enabled)

    @Slot(bool, result=bool)
    def chooseTileByDragging(self, enabled):
        return self.save_preference(tile_by_dragging=enabled)

    @Slot(bool, result=bool)
    def chooseFillByDragging(self, enabled):
        return self.save_preference(fill_by_dragging=enabled)

    @Slot(bool, result=bool)
    def chooseTileWithAlt(self, enabled):
        return self.save_preference(tile_with_alt=enabled)

    @Slot(bool, result=bool)
    def chooseTranslucentDock(self, enabled):
        return self.save_preference(translucent_dock=enabled)

    @Slot(bool, result=bool)
    def chooseDockAutoHide(self, enabled):
        return self.save_preference(dock_auto_hide=enabled)

    @Slot(str, result=bool)
    def chooseDockSize(self, size):
        return size in DOCK_SIZES and self.save_preference(dock_size=size)

    @Slot(str, result=bool)
    def chooseDockPosition(self, position):
        return position in DOCK_POSITIONS and self.save_preference(dock_position=position)

    @Slot(bool, result=bool)
    def chooseDockMagnification(self, enabled):
        return self.save_preference(dock_magnification=enabled)

    @Slot(bool, result=bool)
    def chooseDockSeparateMinimized(self, enabled):
        return self.save_preference(dock_separate_minimized=enabled)

    @Slot(bool, result=bool)
    def chooseDockIndicators(self, enabled):
        return self.save_preference(dock_indicators=enabled)

    @Slot(bool, result=bool)
    def chooseDockRecentApps(self, enabled):
        return self.save_preference(dock_recent_apps=enabled)

    @Slot(bool, result=bool)
    def chooseTranslucentPopups(self, enabled):
        return self.save_preference(translucent_popups=enabled)

    @Slot(bool, result=bool)
    def chooseApplicationBlur(self, enabled):
        return self.save_preference(application_blur=enabled)

    @Slot(str, result=bool)
    def chooseAccent(self, accent):
        if accent not in self._accents:
            return False
        return self.save_preference(accent=accent)

    @Slot(str, str, str, str, result=bool)
    def chooseSchedule(self, light_at, dark_at, previous_light, previous_dark):
        if not valid_schedule(light_at, dark_at):
            return self.report_error('Enter two different times in 24-hour HH:MM format.')
        return self.save_preference(expected_schedule=(previous_light, previous_dark),
                                    light_at=light_at, dark_at=dark_at)

    def report_error(self, message, *, load_failed=False):
        self._load_failed = load_failed
        self._error = message
        self.changed.emit()
        self.record()
        return False

    def save_preference(self, *, expected_schedule=None, hot_corner_change=None, **changes):
        temporary = None
        try:
            # A Settings window may be stale. Merge the individual change
            # into the latest preferences while holding a stable file lock.
            lock = os.open(self.path.with_name('appearance.lock'), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            with os.fdopen(lock, 'rb+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    previous = read_preference(self.path, self.source)
                except ValueError:
                    previous = self._preference
                if expected_schedule is not None and (previous.light_at, previous.dark_at) != expected_schedule:
                    self.apply(previous, clear_error=False)
                    return self.report_error('The schedule changed elsewhere. Reset the fields and try again.')
                if hot_corner_change is not None:
                    corner, update = hot_corner_change
                    index = HOT_CORNER_NAMES.index(corner)
                    bindings = list(previous.hot_corners)
                    bindings[index] = replace(bindings[index], **update)
                    changes['hot_corners'] = tuple(bindings)
                preference = replace(previous, **changes)
                fd, temporary = tempfile.mkstemp(prefix='.appearance-', dir=self.path.parent)
                with os.fdopen(fd, 'w') as output:
                    json.dump(preference.document(), output)
                    output.write('\n')
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
            self.watcher.published()
            self.reload()
            return True
        except OSError:
            return self.report_error('Appearance could not be saved. Please try again.')
        finally:
            if temporary and Path(temporary).exists():
                Path(temporary).unlink()

    def record(self):
        directory = os.environ.get('LUMA_THEME_STATE_DIR')
        if directory:
            path = Path(directory)
            path.mkdir(parents=True, exist_ok=True)
            destination = path / (str(os.getpid()) + '.json')
            temporary = destination.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(pid=os.getpid(), scheme=self._scheme, mode=self.mode, language=self.language,
                light_at=self.lightTime, dark_at=self.darkTime, clock_active=self.clock.isActive(),
                reduce_motion=self.reduceMotion, high_contrast=self.highContrast, accent=self.accent, revision=self.revision,
                translucent_popups=self.translucentPopups,
                token_sha256=self.digest, error=self._error, colors=self.token_values['colors'],
                typography=self.typography_state,
                palette={role: self.app.palette().color(getattr(QPalette.ColorRole, role)).name()
                         for role in ('Window', 'WindowText', 'Base', 'Text', 'Button', 'ButtonText', 'Accent', 'Highlight', 'HighlightedText')})))
            temporary.replace(destination)
