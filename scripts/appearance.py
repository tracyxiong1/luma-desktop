"""Shared Luma tokens and live appearance, contrast and motion preferences."""
from dataclasses import dataclass, replace
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

from PySide6.QtCore import QObject, Property, Signal, Slot, QFileSystemWatcher, Qt, QTimer
from PySide6.QtGui import QColor, QPalette, QFont

from typography import configure

TOKENS_PATH = Path(__file__).resolve().parents[1] / 'ui/tokens.json'
MODES = ('light', 'dark', 'auto')


def valid_schedule(light_at, dark_at):
    clock = r'(?:[01][0-9]|2[0-3]):[0-5][0-9]'
    return light_at != dark_at and all(isinstance(value, str) and re.fullmatch(clock, value)
                                       for value in (light_at, dark_at))


@dataclass(frozen=True)
class Preferences:
    mode: str = 'light'
    reduce_motion: bool = False
    high_contrast: bool = False
    light_at: str = '07:00'
    dark_at: str = '19:00'
    accent: str = 'default'

    def effective_scheme(self, wall_time):
        if self.mode != 'auto':
            return self.mode
        now = time.strftime('%H:%M', time.localtime(wall_time))
        if self.light_at < self.dark_at:
            light = self.light_at <= now < self.dark_at
        else:
            light = now >= self.light_at or now < self.dark_at
        return 'light' if light else 'dark'

    def document(self):
        value = dict(version=1, scheme=self.mode, reduce_motion=self.reduce_motion)
        if self.high_contrast:
            value['high_contrast'] = True
        if (self.light_at, self.dark_at) != (Preferences.light_at, Preferences.dark_at):
            value.update(light_at=self.light_at, dark_at=self.dark_at)
        if self.accent != Preferences.accent:
            value['accent'] = self.accent
        return value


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
        self._accents = self.source['accents']
        self.fonts, self.typography_state = configure(app, self.source)
        self.path = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'luma/appearance.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._preference = Preferences()
        self._scheme = 'light'
        self._error, self.revision = '', 0
        self.clock = QTimer(self)
        self.clock.setSingleShot(True)
        self.clock.setTimerType(Qt.TimerType.PreciseTimer)
        self.clock.timeout.connect(self.refresh_schedule)
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.reload()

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

    @Property(str, notify=changed)
    def accent(self):
        return self._preference.accent

    @Property('QVariantList', constant=True)
    def accentChoices(self):
        return [dict(value=name, label=choice['label']) for name, choice in self._accents.items()]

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
        palettes = 'highContrastColors' if self.highContrast else 'colors'
        overrides = self._accents[self.accent].get(palettes, {}).get(self._scheme, {})
        return dict(colors=self.source[palettes][self._scheme] | overrides,
                    **{key: self.source[key] for key in ('space', 'radius', 'font', 'layer', 'motion')})

    def read_preference(self):
        try:
            preference = json.loads(self.path.read_text())
        except FileNotFoundError:
            return Preferences()
        if not isinstance(preference, dict):
            raise ValueError('Invalid appearance preference')
        scheme = preference.get('scheme')
        reduced = preference.get('reduce_motion', False)
        contrast = preference.get('high_contrast', False)
        light_at = preference.get('light_at', Preferences.light_at)
        dark_at = preference.get('dark_at', Preferences.dark_at)
        accent = preference.get('accent', Preferences.accent)
        if (preference.get('version') != 1 or not isinstance(scheme, str)
                or scheme not in MODES or type(reduced) is not bool or type(contrast) is not bool
                or not valid_schedule(light_at, dark_at)
                or not isinstance(accent, str) or accent not in self._accents):
            raise ValueError('Invalid appearance preference')
        return Preferences(scheme, reduced, contrast, light_at, dark_at, accent)

    @Slot()
    def reload(self):
        try:
            preference = self.read_preference()
        except (OSError, ValueError):
            if not self.revision:
                self.apply(Preferences())
            self.report_error('Appearance could not be loaded. Your current preferences have been kept.')
            return
        self.apply(preference)

    @Slot()
    def refresh_schedule(self):
        self.apply(self._preference, clear_error=False)

    def apply(self, preference, *, clear_error=True):
        now = time.time()
        scheme = preference.effective_scheme(now)
        if preference.mode == 'auto':
            # Re-evaluate wall time once per local minute. Manual modes need no timer.
            self.clock.start(max(1, math.ceil((60 - now % 60) * 1000)))
        else:
            self.clock.stop()
        error = '' if clear_error else self._error
        if self.revision and (preference, scheme, error) == (self._preference, self._scheme, self._error):
            return
        update_palette = not self.revision or (scheme, preference.high_contrast, preference.accent) != (
            self._scheme, self.highContrast, self.accent)
        self._preference, self._scheme, self._error = preference, scheme, error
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

    def report_error(self, message):
        self._error = message
        self.changed.emit()
        self.record()
        return False

    def save_preference(self, *, expected_schedule=None, **changes):
        temporary = None
        try:
            # A Settings window may be stale. Merge the individual change
            # into the latest preferences while holding a stable file lock.
            lock = os.open(self.path.with_name('appearance.lock'), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            with os.fdopen(lock, 'rb+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    previous = self.read_preference()
                except ValueError:
                    previous = self._preference
                if expected_schedule is not None and (previous.light_at, previous.dark_at) != expected_schedule:
                    self.apply(previous, clear_error=False)
                    return self.report_error('The schedule changed elsewhere. Reset the fields and try again.')
                preference = replace(previous, **changes)
                fd, temporary = tempfile.mkstemp(prefix='.appearance-', dir=self.path.parent)
                with os.fdopen(fd, 'w') as output:
                    json.dump(preference.document(), output)
                    output.write('\n')
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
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
            temporary.write_text(json.dumps(dict(pid=os.getpid(), scheme=self._scheme, mode=self.mode,
                light_at=self.lightTime, dark_at=self.darkTime, clock_active=self.clock.isActive(),
                reduce_motion=self.reduceMotion, high_contrast=self.highContrast, accent=self.accent, revision=self.revision,
                token_sha256=self.digest, error=self._error, colors=self.tokens['colors'],
                typography=self.typography_state,
                palette={role: self.app.palette().color(getattr(QPalette.ColorRole, role)).name()
                         for role in ('Window', 'WindowText', 'Base', 'Text', 'Button', 'ButtonText', 'Accent', 'Highlight', 'HighlightedText')})))
            temporary.replace(destination)
