"""Appearance preferences and palette shared by the desktop and Settings portal."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import time

TOKENS_PATH = Path(__file__).resolve().parents[1] / 'ui/tokens.json'
MODES = ('light', 'dark', 'auto')
DOCK_SIZES = ('small', 'medium', 'large')
DOCK_POSITIONS = ('bottom', 'left', 'right')
MENU_BAR_AUTO_HIDE_MODES = ('always', 'desktop', 'fullscreen', 'never')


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
    translucent_menu_bar: bool = False
    translucent_dock: bool = False
    translucent_popups: bool = False
    application_blur: bool = False
    dock_auto_hide: bool = False
    dock_size: str = 'medium'
    dock_position: str = 'bottom'
    dock_magnification: bool = False
    menu_bar_auto_hide: str = 'fullscreen'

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
        if self.translucent_menu_bar:
            value['translucent_menu_bar'] = True
        if self.translucent_dock:
            value['translucent_dock'] = True
        if self.translucent_popups:
            value['translucent_popups'] = True
        if self.application_blur:
            value['application_blur'] = True
        if self.dock_auto_hide:
            value['dock_auto_hide'] = True
        if self.dock_size != Preferences.dock_size:
            value['dock_size'] = self.dock_size
        if self.dock_position != Preferences.dock_position:
            value['dock_position'] = self.dock_position
        if self.dock_magnification:
            value['dock_magnification'] = True
        if self.menu_bar_auto_hide != Preferences.menu_bar_auto_hide:
            value['menu_bar_auto_hide'] = self.menu_bar_auto_hide
        if (self.light_at, self.dark_at) != (Preferences.light_at, Preferences.dark_at):
            value.update(light_at=self.light_at, dark_at=self.dark_at)
        if self.accent != Preferences.accent:
            value['accent'] = self.accent
        return value


def preference_path():
    return Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'luma/appearance.json'


def seconds_until_local_minute(wall_time):
    return 60 - wall_time % 60


def palette_colors(source, preference, scheme):
    key = 'highContrastColors' if preference.high_contrast else 'colors'
    overrides = source['accents'][preference.accent].get(key, {}).get(scheme, {})
    return source[key][scheme] | overrides


def read_preference(path, source):
    try:
        preference = json.loads(path.read_text())
    except FileNotFoundError:
        return Preferences()
    if not isinstance(preference, dict):
        raise ValueError('Invalid appearance preference')
    scheme = preference.get('scheme')
    reduced = preference.get('reduce_motion', False)
    contrast = preference.get('high_contrast', False)
    translucent_menu_bar = preference.get('translucent_menu_bar', False)
    translucent_dock = preference.get('translucent_dock', False)
    translucent_popups = preference.get('translucent_popups', False)
    application_blur = preference.get('application_blur', False)
    dock_auto_hide = preference.get('dock_auto_hide', False)
    dock_size = preference.get('dock_size', Preferences.dock_size)
    dock_position = preference.get('dock_position', Preferences.dock_position)
    dock_magnification = preference.get('dock_magnification', False)
    menu_bar_auto_hide = preference.get('menu_bar_auto_hide', Preferences.menu_bar_auto_hide)
    light_at = preference.get('light_at', Preferences.light_at)
    dark_at = preference.get('dark_at', Preferences.dark_at)
    accent = preference.get('accent', Preferences.accent)
    if (preference.get('version') != 1 or not isinstance(scheme, str)
            or scheme not in MODES or type(reduced) is not bool or type(contrast) is not bool
            or type(translucent_menu_bar) is not bool or type(translucent_dock) is not bool
            or type(translucent_popups) is not bool or type(application_blur) is not bool
            or type(dock_auto_hide) is not bool or dock_size not in DOCK_SIZES
            or dock_position not in DOCK_POSITIONS or type(dock_magnification) is not bool
            or menu_bar_auto_hide not in MENU_BAR_AUTO_HIDE_MODES
            or not valid_schedule(light_at, dark_at)
            or not isinstance(accent, str) or accent not in source['accents']):
        raise ValueError('Invalid appearance preference')
    return Preferences(scheme, reduced, contrast, light_at, dark_at, accent,
                       translucent_menu_bar, translucent_dock, translucent_popups, application_blur, dock_auto_hide,
                       dock_size, dock_position, dock_magnification, menu_bar_auto_hide)
