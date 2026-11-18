"""Shared Luma tokens and live appearance, contrast and motion preferences."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

from PySide6.QtCore import QObject, Property, Signal, Slot, QFileSystemWatcher
from PySide6.QtGui import QColor, QPalette, QFont

from typography import configure

TOKENS_PATH = Path(__file__).resolve().parents[1] / 'ui/tokens.json'


class Appearance(QObject):
    changed = Signal()

    def __init__(self, app):
        super().__init__(app)
        self.app = app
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
        self.fonts, self.typography_state = configure(app, self.source)
        self.path = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'luma/appearance.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._scheme, self._reduce_motion, self._high_contrast = 'light', False, False
        self._error, self.revision = '', 0
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.reload()

    @Property(str, notify=changed)
    def scheme(self):
        return self._scheme

    @Property(bool, notify=changed)
    def reduceMotion(self):
        return self._reduce_motion

    @Property(bool, notify=changed)
    def highContrast(self):
        return self._high_contrast

    @Property(str, notify=changed)
    def error(self):
        return self._error

    @Property(QFont, constant=True)
    def uiFont(self):
        return self.fonts['ui']

    @Property(QFont, constant=True)
    def editorFont(self):
        return self.fonts['editor']

    @Property(QFont, constant=True)
    def codeFont(self):
        return self.fonts['code']

    @Property('QVariantMap', notify=changed)
    def tokens(self):
        palettes = 'highContrastColors' if self._high_contrast else 'colors'
        return dict(colors=self.source[palettes][self._scheme],
                    **{key: self.source[key] for key in ('space', 'radius', 'font', 'layer', 'motion')})

    def read_preference(self):
        try:
            preference = json.loads(self.path.read_text())
        except FileNotFoundError:
            return 'light', False, False
        if not isinstance(preference, dict):
            raise ValueError('Invalid appearance preference')
        scheme = preference.get('scheme')
        reduced = preference.get('reduce_motion', False)
        contrast = preference.get('high_contrast', False)
        if (preference.get('version') != 1 or not isinstance(scheme, str)
                or scheme not in self.source['colors'] or type(reduced) is not bool
                or type(contrast) is not bool):
            raise ValueError('Invalid appearance preference')
        return scheme, reduced, contrast

    @Slot()
    def reload(self):
        try:
            scheme, reduced, contrast = self.read_preference()
        except (OSError, ValueError):
            if not self.revision:
                self.apply('light', False, False)
            self._error = 'Appearance could not be loaded. Your current preferences have been kept.'
            self.changed.emit()
            self.record()
            return
        if (scheme, reduced, contrast) == (self._scheme, self._reduce_motion, self._high_contrast) and self.revision:
            if self._error:
                self._error = ''; self.changed.emit(); self.record()
            return
        self.apply(scheme, reduced, contrast)

    def apply(self, scheme, reduced, contrast):
        update_palette = not self.revision or (scheme, contrast) != (self._scheme, self._high_contrast)
        self._scheme, self._reduce_motion, self._high_contrast = scheme, reduced, contrast
        self._error = ''
        self.revision += 1
        if update_palette:
            self.apply_palette()
        self.changed.emit()
        self.record()

    def apply_palette(self):
        colors = self.tokens['colors']
        palette = QPalette()
        roles = {'Window': 'window', 'WindowText': 'text', 'Base': 'surface', 'AlternateBase': 'panel',
                 'Text': 'text', 'Button': 'panel', 'ButtonText': 'text', 'ToolTipBase': 'surface',
                 'ToolTipText': 'text', 'Highlight': 'accent', 'HighlightedText': 'onAccent',
                 'PlaceholderText': 'muted', 'Link': 'accent', 'Light': 'border', 'Mid': 'border', 'Dark': 'sidebar'}
        for role, token in roles.items():
            palette.setColor(getattr(QPalette.ColorRole, role), QColor(colors[token]))
        for role in ('WindowText', 'Text', 'ButtonText', 'PlaceholderText'):
            palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(colors['disabled']))
        self.app.setPalette(palette)

    @Slot(str, result=bool)
    def choose(self, scheme):
        if scheme not in self.source['colors']:
            return False
        return self.save_preference(scheme=scheme)

    @Slot(bool, result=bool)
    def chooseReducedMotion(self, reduced):
        return self.save_preference(reduced=reduced)

    @Slot(bool, result=bool)
    def chooseHighContrast(self, contrast):
        return self.save_preference(contrast=contrast)

    def save_preference(self, *, scheme=None, reduced=None, contrast=None):
        temporary = None
        try:
            # A Settings window may be stale. Merge the individual change
            # into the latest preferences while holding a stable file lock.
            lock = os.open(self.path.with_name('appearance.lock'), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            with os.fdopen(lock, 'rb+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    previous_scheme, previous_reduced, previous_contrast = self.read_preference()
                except ValueError:
                    previous_scheme, previous_reduced, previous_contrast = self._scheme, self._reduce_motion, self._high_contrast
                preference = dict(version=1, scheme=previous_scheme if scheme is None else scheme,
                                  reduce_motion=previous_reduced if reduced is None else reduced)
                selected_contrast = previous_contrast if contrast is None else contrast
                if selected_contrast:
                    preference['high_contrast'] = True
                fd, temporary = tempfile.mkstemp(prefix='.appearance-', dir=self.path.parent)
                with os.fdopen(fd, 'w') as output:
                    json.dump(preference, output)
                    output.write('\n')
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
            self.reload()
            return True
        except OSError:
            self._error = 'Appearance could not be saved. Please try again.'
            self.changed.emit()
            self.record()
            return False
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
            temporary.write_text(json.dumps(dict(pid=os.getpid(), scheme=self._scheme,
                reduce_motion=self._reduce_motion, high_contrast=self._high_contrast, revision=self.revision,
                token_sha256=self.digest, error=self._error, colors=self.tokens['colors'],
                typography=self.typography_state,
                palette={role: self.app.palette().color(getattr(QPalette.ColorRole, role)).name()
                         for role in ('Window', 'WindowText', 'Base', 'Text', 'Button', 'ButtonText', 'Highlight')})))
            temporary.replace(destination)
