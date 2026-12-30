"""Appearance preferences and palette shared by the desktop and Settings portal."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import time

TOKENS_PATH = Path(__file__).resolve().parents[1] / 'ui/tokens.json'
MODES = ('light', 'dark', 'auto')
UI_LANGUAGES = ('system', 'en', 'zh-CN')
DOCK_SIZES = ('small', 'medium', 'large')
DOCK_POSITIONS = ('bottom', 'left', 'right')
MENU_BAR_AUTO_HIDE_MODES = ('always', 'desktop', 'fullscreen', 'never')
WALLPAPER_CLICK_MODES = ('off', 'always', 'grouped_work')
DESKTOP_ITEM_ORDERS = ('name', 'modified', 'size', 'extension')
TITLE_BAR_DOUBLE_CLICK_ACTIONS = ('fill', 'minimize', 'none')
WINDOW_BUTTONS = ('close', 'minimize', 'maximize')
GTK_BUTTON_LAYOUT = ','.join(WINDOW_BUTTONS) + ':'
HOT_CORNER_NAMES = ('top_left', 'top_right', 'bottom_left', 'bottom_right')
HOT_CORNER_ACTIONS = ('off', 'show_desktop', 'window_overview', 'application_overview')
HOT_CORNER_MODIFIERS = ('none', 'super', 'control', 'shift', 'alt')


def valid_schedule(light_at, dark_at):
    clock = r'(?:[01][0-9]|2[0-3]):[0-5][0-9]'
    return light_at != dark_at and all(isinstance(value, str) and re.fullmatch(clock, value)
                                       for value in (light_at, dark_at))


@dataclass(frozen=True)
class HotCorner:
    action: str = 'off'
    modifier: str = 'none'


def hot_corner_document(bindings):
    return {name: asdict(binding) for name, binding in zip(HOT_CORNER_NAMES, bindings, strict=True)}


def read_hot_corners(value):
    if not isinstance(value, dict) or any(name not in HOT_CORNER_NAMES for name in value):
        raise ValueError('Invalid hot corners preference')
    for binding in value.values():
        if (not isinstance(binding, dict) or set(binding) != {'action', 'modifier'}
                or binding['action'] not in HOT_CORNER_ACTIONS
                or binding['modifier'] not in HOT_CORNER_MODIFIERS):
            raise ValueError('Invalid hot corners preference')
    return tuple(HotCorner(**value.get(name, {})) for name in HOT_CORNER_NAMES)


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
    hot_corners: tuple[HotCorner, ...] = (HotCorner(),) * len(HOT_CORNER_NAMES)
    wallpaper_click: str = 'off'
    title_bar_double_click: str = 'fill'
    tile_margins: bool = False
    tile_by_dragging: bool = True
    fill_by_dragging: bool = False
    tile_with_alt: bool = True
    dock_separate_minimized: bool = False
    desktop_item_order: str = 'name'
    dock_recent_apps: bool = False
    dock_indicators: bool = True
    language: str = 'system'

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
        if self.language != Preferences.language:
            value['language'] = self.language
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
        if self.dock_separate_minimized:
            value['dock_separate_minimized'] = True
        if not self.dock_indicators:
            value['dock_indicators'] = False
        if self.dock_recent_apps:
            value['dock_recent_apps'] = True
        if self.menu_bar_auto_hide != Preferences.menu_bar_auto_hide:
            value['menu_bar_auto_hide'] = self.menu_bar_auto_hide
        if self.hot_corners != Preferences.hot_corners:
            value['hot_corners'] = {name: asdict(binding)
                                    for name, binding in zip(HOT_CORNER_NAMES, self.hot_corners, strict=True)
                                    if binding != HotCorner()}
        if self.wallpaper_click != Preferences.wallpaper_click:
            value['wallpaper_click'] = self.wallpaper_click
        if self.desktop_item_order != Preferences.desktop_item_order:
            value['desktop_item_order'] = self.desktop_item_order
        if self.title_bar_double_click != Preferences.title_bar_double_click:
            value['title_bar_double_click'] = self.title_bar_double_click
        if self.tile_margins:
            value['tile_margins'] = True
        if not self.tile_by_dragging:
            value['tile_by_dragging'] = False
        if self.fill_by_dragging:
            value['fill_by_dragging'] = True
        if not self.tile_with_alt:
            value['tile_with_alt'] = False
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
    return parse_preference(preference, source)


def parse_preference(preference, source):
    if not isinstance(preference, dict):
        raise ValueError('Invalid appearance preference')
    scheme = preference.get('scheme')
    language = preference.get('language', Preferences.language)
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
    dock_separate_minimized = preference.get('dock_separate_minimized', False)
    dock_indicators = preference.get('dock_indicators', True)
    dock_recent_apps = preference.get('dock_recent_apps', False)
    menu_bar_auto_hide = preference.get('menu_bar_auto_hide', Preferences.menu_bar_auto_hide)
    wallpaper_click = preference.get('wallpaper_click', Preferences.wallpaper_click)
    desktop_item_order = preference.get('desktop_item_order', Preferences.desktop_item_order)
    title_bar_double_click = preference.get('title_bar_double_click', Preferences.title_bar_double_click)
    tile_margins = preference.get('tile_margins', False)
    tile_by_dragging = preference.get('tile_by_dragging', True)
    fill_by_dragging = preference.get('fill_by_dragging', False)
    tile_with_alt = preference.get('tile_with_alt', True)
    light_at = preference.get('light_at', Preferences.light_at)
    dark_at = preference.get('dark_at', Preferences.dark_at)
    accent = preference.get('accent', Preferences.accent)
    if (preference.get('version') != 1 or not isinstance(scheme, str)
            or scheme not in MODES or language not in UI_LANGUAGES
            or type(reduced) is not bool or type(contrast) is not bool
            or type(translucent_menu_bar) is not bool or type(translucent_dock) is not bool
            or type(translucent_popups) is not bool or type(application_blur) is not bool
            or type(dock_auto_hide) is not bool or dock_size not in DOCK_SIZES
            or dock_position not in DOCK_POSITIONS or type(dock_magnification) is not bool
            or type(dock_indicators) is not bool
            or type(dock_separate_minimized) is not bool or type(dock_recent_apps) is not bool
            or menu_bar_auto_hide not in MENU_BAR_AUTO_HIDE_MODES
            or wallpaper_click not in WALLPAPER_CLICK_MODES
            or desktop_item_order not in DESKTOP_ITEM_ORDERS
            or title_bar_double_click not in TITLE_BAR_DOUBLE_CLICK_ACTIONS
            or type(tile_margins) is not bool
            or type(tile_by_dragging) is not bool or type(fill_by_dragging) is not bool
            or type(tile_with_alt) is not bool
            or not valid_schedule(light_at, dark_at)
            or not isinstance(accent, str) or accent not in source['accents']):
        raise ValueError('Invalid appearance preference')
    return Preferences(scheme, reduced, contrast, light_at, dark_at, accent,
                       translucent_menu_bar, translucent_dock, translucent_popups, application_blur, dock_auto_hide,
                       dock_size, dock_position, dock_magnification, menu_bar_auto_hide,
                       read_hot_corners(preference.get('hot_corners', {})), wallpaper_click, title_bar_double_click,
                       tile_margins, tile_by_dragging, fill_by_dragging, tile_with_alt, dock_separate_minimized,
                       desktop_item_order, dock_recent_apps=dock_recent_apps, dock_indicators=dock_indicators,
                       language=language)
