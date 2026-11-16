"""Shared Luma tokens and live user appearance preference for native Qt UIs."""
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
        self.fonts, self.typography_state = configure(app, self.source)
        self.path = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'luma/appearance.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._scheme, self._error, self.revision = 'light', '', 0
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.reload()

    @Property(str, notify=changed)
    def scheme(self):
        return self._scheme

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
        return dict(colors=self.source['colors'][self._scheme],
                    **{key: self.source[key] for key in ('space', 'radius', 'font', 'layer')})

    @Slot()
    def reload(self):
        try:
            preference = json.loads(self.path.read_text()) if self.path.exists() else {'version': 1, 'scheme': 'light'}
            if preference.get('version') != 1 or preference.get('scheme') not in self.source['colors']:
                raise ValueError('Invalid appearance preference')
            scheme = preference['scheme']
        except (OSError, ValueError, TypeError, AttributeError):
            if not self.revision:
                self.apply('light')
            self._error = 'Appearance could not be loaded. Your current colors have been kept.'
            self.changed.emit()
            self.record()
            return
        if scheme == self._scheme and self.revision:
            if self._error:
                self._error = ''; self.changed.emit(); self.record()
            return
        self.apply(scheme)

    def apply(self, scheme):
        self._scheme, self._error = scheme, ''
        self.revision += 1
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
        self.changed.emit()
        self.record()

    @Slot(str, result=bool)
    def choose(self, scheme):
        if scheme not in self.source['colors']:
            return False
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix='.appearance-', dir=self.path.parent)
            with os.fdopen(fd, 'w') as output:
                json.dump(dict(version=1, scheme=scheme), output)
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
            temporary.write_text(json.dumps(dict(pid=os.getpid(), scheme=self._scheme, revision=self.revision,
                token_sha256=self.digest, error=self._error, colors=self.tokens['colors'],
                typography=self.typography_state,
                palette={role: self.app.palette().color(getattr(QPalette.ColorRole, role)).name()
                         for role in ('Window', 'WindowText', 'Base', 'Text', 'Button', 'ButtonText', 'Highlight')})))
            temporary.replace(destination)
