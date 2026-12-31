#!/usr/bin/python3
"""Luma's Wayland terminal window using the distribution's VTE widget."""
import argparse
import ctypes
import json
from configparser import ConfigParser
import os
from pathlib import Path
import sys
import time

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Vte', '2.91')
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte

from appearance_preferences import (Preferences, TOKENS_PATH, palette_colors, preference_path,
                                    read_preference, seconds_until_local_minute)
from terminal_session import APP_ID


WINDOW_LABELS = {
    'Close': '关闭', 'Minimize': '最小化', 'Enter Full Screen (F11 to exit)': '进入全屏幕（F11 退出）',
    'Move & Resize': '移动与调整大小', 'Fill': '填充', 'Restore': '恢复原大小',
    'Restore from Tile': '恢复原大小', 'Restore from Fill': '恢复原大小',
    'Full Screen': '进入全屏幕', 'Enter Full Screen': '进入全屏幕',
    'Tile left': '靠左平铺', 'Tile right': '靠右平铺', 'Tile top': '靠上平铺', 'Tile bottom': '靠下平铺',
    'Tile top left': '左上角平铺', 'Tile top right': '右上角平铺',
    'Tile bottom left': '左下角平铺', 'Tile bottom right': '右下角平铺',
    'New Tab': '新建标签页', 'Close Tab': '关闭标签页', 'Shell': '终端', 'Cancel': '取消',
    'Close this terminal?': '关闭此终端？',
    'Closing will end the running processes.': '关闭将终止正在运行的进程。',
    'Paste as a single line?': '粘贴为单行？',
    'Replace line breaks and tabs with spaces before pasting into the terminal.':
        '将换行符和制表符替换为空格后粘贴到终端。',
    'Paste as One Line': '粘贴为单行',
    'Cannot paste control characters into the terminal.': '无法将控制字符粘贴到终端。',
    'Could not start another shell.': '无法启动另一个终端。',
}


def window_label(text, language):
    if language == 'system':
        locale = GLib.get_language_names()[0].split('.')[0]
        language = 'zh-CN' if locale in ('zh_CN', 'zh_SG', 'zh_Hans', 'zh') else 'en'
    return WINDOW_LABELS.get(text, text) if language == 'zh-CN' else text


def color(specification):
    rgba = Gdk.RGBA()
    if not rgba.parse('#' + specification):
        raise ValueError(f'Invalid terminal color: {specification}')
    return rgba


def titlebar_css(colors, alpha, high_contrast):
    return f"""
        headerbar.luma-terminal {{
            min-height: 44px; padding: 0 12px; border: none;
            border-radius: 14px 14px 0 0; background: {colors['header']};
            box-shadow: inset 0 -1px rgba(0,0,0,0.1); color: {colors['text']};
        }}
        window.terminal-window {{ background: transparent; }}
        headerbar.luma-terminal.blurred {{ background: alpha({colors['header']}, {alpha}); }}
        headerbar.luma-terminal:backdrop {{ color: {colors['muted']}; }}
        headerbar.luma-terminal .title {{ font-size: 13px; font-weight: 600; }}
        headerbar.luma-terminal button {{
            padding: 0; min-width: 20px; min-height: 28px;
            background: none; border: none; box-shadow: none; text-shadow: none;
        }}
        headerbar.luma-terminal button label {{ font: bold 10px sans-serif; color: transparent; }}
        headerbar.luma-terminal .add-tab label {{ color: {colors['text']}; font: 20px sans-serif; }}
        headerbar.luma-terminal .add-tab:hover {{ background: {colors['panel']}; border-radius: 6px; }}
        notebook.terminal-tabs, notebook.terminal-tabs stack {{ background: transparent; border: none; }}
        notebook.terminal-tabs > header {{ padding: 0; background: {colors['header']}; }}
        notebook.terminal-tabs tab {{
            min-height: 30px; padding: 0 8px; margin: 0; color: {colors['muted']};
            background: none; border: none; box-shadow: none;
        }}
        notebook.terminal-tabs tab:checked {{
            color: {colors['text']}; background: {colors['panel']};
            box-shadow: inset 0 -2px {colors['accent']};
        }}
        notebook.terminal-tabs tab button {{
            min-height: 20px; min-width: 20px; padding: 0; margin: 0; background: none;
            border: none; box-shadow: none; color: inherit;
        }}
        notebook.terminal-tabs tab button:hover {{ background: {colors['border']}; }}
        headerbar.luma-terminal button .disc {{
            min-height: 12px; min-width: 12px; border-radius: 50%;
            box-shadow: inset 0 0 0 1px rgba(0,0,0,0.12);
        }}
        headerbar.luma-terminal button.close-dot .disc {{ background: {colors['chromeClose']}; }}
        headerbar.luma-terminal button.min-dot .disc {{ background: {colors['chromeMinimize']}; }}
        headerbar.luma-terminal button.full-dot .disc {{ background: {colors['chromeFullscreen']}; }}
        headerbar.luma-terminal box.lights:backdrop:not(.revealed) button .disc {{
            background: {colors['chromeInactive']};
        }}
        headerbar.luma-terminal box.lights.revealed button label,
        headerbar.luma-terminal button:focus label {{ color: {colors['chromeSymbol']}; }}
        headerbar.luma-terminal button:active .disc {{ box-shadow: inset 0 0 0 6px rgba(0,0,0,0.18); }}
        .terminal-layout {{
            background: {colors['panel']}; color: {colors['text']};
            border-radius: 12px; border: 1px solid {colors['border']};
        }}
        .terminal-layout button {{
            min-width: 0; min-height: 0; padding: 0; background: none; border: none;
            color: {colors['text']}; box-shadow: none; text-shadow: none; border-radius: 7px;
        }}
        .terminal-layout .frame-icon {{ border: 1px solid currentColor; border-radius: 3px; }}
        .terminal-layout .icon-ink {{ background: currentColor; border-radius: 1px; }}
        .terminal-layout .heading {{ color: {colors['muted']}; font-size: 12px; font-weight: 600; }}
        .terminal-layout .binding {{ color: {colors['muted']}; font-size: 12px; }}
        .terminal-layout button:hover:not(:disabled) .binding {{ color: {colors['onAccent']}; }}
        .terminal-layout .diagram {{ border: 1px solid {colors['text']}; border-radius: 5px; padding: 2px; }}
        .terminal-layout .pane {{ background: {colors['text']}; border-radius: 2px; opacity: {0 if high_contrast else 0.12}; }}
        .terminal-layout .pane.target {{ background: {colors['accent']}; opacity: 1; }}
        .terminal-layout button:hover:not(:disabled) .diagram {{ border-color: {colors['onAccent']}; }}
        .terminal-layout button:hover:not(:disabled) .pane {{ background: {colors['onAccent']}; }}
        .terminal-layout button:disabled .pane.target {{ background: {colors['text']}; }}
        .terminal-layout button:disabled .diagram {{ opacity: 0.35; }}
        .terminal-layout button:hover:not(:disabled) {{ background: {colors['accent']}; color: {colors['onAccent']}; }}
        .terminal-layout button:disabled {{ color: {colors['disabled']}; }}
        window.maximized headerbar.luma-terminal {{ border-radius: 0; }}
    """.encode()


def wayland_handles(window):
    if window.get_display().__gtype__.name != 'GdkWaylandDisplay':
        return lambda: (None, None)
    gdk = ctypes.CDLL('libgdk-3.so.0')
    display = gdk.gdk_wayland_display_get_wl_display
    surface = gdk.gdk_wayland_window_get_wl_surface
    pointer = ctypes.pythonapi['PyCapsule_GetPointer']
    pointer.argtypes = (ctypes.py_object, ctypes.c_char_p)
    pointer.restype = ctypes.c_void_p
    for function in (display, surface):
        function.argtypes = (ctypes.c_void_p,)
        function.restype = ctypes.c_void_p

    def handles():
        return (display(pointer(window.get_display().__gpointer__, None)),
                surface(pointer(window.get_window().__gpointer__, None)))

    return handles


class TitlebarBlur:
    """Keep one background effect per mapped GTK Wayland surface."""
    Notify = ctypes.CFUNCTYPE(None, ctypes.c_uint32)

    def __init__(self, window, header):
        self.window = window
        self.header = header
        self.context = self.effect = self.region = None
        self.available = self.requested = False
        self.notify = self.Notify(self.capability)
        try:
            native = wayland_handles(window)
            library = ctypes.CDLL(str(TOKENS_PATH.parents[1]/'.local/files-placement/libfiles-placement.so'))
            ptr = ctypes.c_void_p
            for name, args, result in (
                    ('connect', (ptr, self.Notify), ptr), ('create', (ptr, ptr), ptr),
                    ('set_regions', (ptr, ptr) + (ctypes.c_int,)*8, ctypes.c_int),
                    ('release', (ptr,), None), ('disconnect', (ptr,), None)):
                fn = getattr(library, 'luma_titlebar_blur_'+name)
                fn.argtypes, fn.restype = args, result
                setattr(self, name, fn)
        except (OSError, AttributeError):
            return
        self.native = native
        header.connect('size-allocate', self.update)
        window.connect('map', self.update)
        window.connect('window-state-event', self.update)
        window.connect('unmap', self.close)
        window.connect('unrealize', self.close)

    def capability(self, flags):
        self.available = bool(flags)
        if self.context:
            GLib.idle_add(self.update)

    def update(self, *_args):
        if not self.window.get_mapped() or not hasattr(self, 'native'):
            return False
        enabled = self.requested and not self.window.get_window().get_state() & (
            Gdk.WindowState.MAXIMIZED | Gdk.WindowState.FULLSCREEN)
        if enabled and not self.effect:
            display, surface = self.native()
            if display and surface:
                if not self.context:
                    self.context = self.connect(display, self.notify)
                if self.context and self.available:
                    self.effect = self.create(self.context, surface)
        if not self.effect:
            return False
        box = self.header.get_allocation()
        region = (box.x, box.y, box.width, box.height, 14, 0, 0, 0) if enabled and self.available else (0,)*8
        if region != self.region:
            if not self.set_regions(self.context, self.effect, *region):
                region = (0,)*8
                self.set_regions(self.context, self.effect, *region)
            self.region = region
            style = self.header.get_style_context()
            if region[2]:
                style.add_class('blurred')
            else:
                style.remove_class('blurred')
            self.window.queue_draw()
        return False

    def close(self, *_args):
        if self.effect:
            self.release(self.effect)
        if self.context:
            self.disconnect(self.context)
        self.context = self.effect = self.region = None
        self.available = False
        self.header.get_style_context().remove_class('blurred')


def layout_request(window):
    try:
        native = wayland_handles(window)
        helper = TOKENS_PATH.parents[1]/'.local/files-placement/libfiles-placement.so'
        request = ctypes.CDLL(str(helper)).luma_window_layout
    except (OSError, AttributeError):
        return lambda choice: 0
    request.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)
    request.restype = ctypes.c_uint32

    def apply(choice):
        if not window.is_active() or not window.get_mapped():
            return 0
        connection, target = native()
        return request(connection, target, choice) if connection and target else 0

    return apply


def install_layout_menu(window, overlay, green, translate):
    request = layout_request(window)
    panel = Gtk.EventBox(halign=Gtk.Align.START, valign=Gtk.Align.START, margin_start=8)
    panel.set_no_show_all(True)
    panel.get_style_context().add_class('terminal-layout')
    overlay.add_overlay(panel)
    grid = Gtk.Grid(column_homogeneous=True, column_spacing=2, row_spacing=2, margin=6)
    panel.add(grid)
    commands = []
    title = Gtk.Label(xalign=0, margin_start=6, ellipsize=Pango.EllipsizeMode.END)
    title.get_style_context().add_class('heading')
    title.set_size_request(-1, 18)
    header = Gtk.Box(spacing=4, margin_end=6)
    header.pack_start(title, True, True, 0)
    direction = Gtk.Label()
    direction.get_style_context().add_class('binding')
    header.pack_end(direction, False, False, 0)
    grid.attach(header, 0, 0, 4, 1)
    timer = None

    def cancel_timer():
        nonlocal timer
        if timer is not None:
            GLib.source_remove(timer)
            timer = None

    def dismiss(*_args):
        cancel_timer()
        panel.hide()
        return False

    def action_icon(kind):
        icon = Gtk.Fixed(valign=Gtk.Align.CENTER)
        icon.set_size_request(17, 15)

        def part(x, y, width, height, style='icon-ink'):
            shape = Gtk.Box()
            shape.get_style_context().add_class(style)
            shape.set_size_request(width, height)
            icon.put(shape, x, y)
            return shape

        if kind == 'Full Screen':
            for x in (1, 10):
                for y in (0, 9):
                    part(x, y if y == 0 else y + 4, 6, 2)
                    part(x if x == 1 else x + 4, y, 2, 6)
        else:
            part(0, 1, 17, 13, 'frame-icon')
            icon.region = part(3, 4, 11, 7)
        return icon

    def heading_for(label, symbol=''):
        title.set_text(translate(label))
        direction.set_text(symbol)

    def binding(button, name, key):
        shortcut = 'Ctrl+Super+' + key if key else ''
        button.get_accessible().set_description(shortcut)
        button.set_tooltip_text(name + '   ' + shortcut if key else name)
        if key and hasattr(button, 'accelerator'):
            button.accelerator.set_text('⌃⌘ ' + key)

    def command(label, name, callback, x, y, span=1, key=''):
        button = Gtk.Button(can_focus=False, focus_on_click=False)
        if isinstance(label, str):
            row = Gtk.Box(spacing=8, margin_start=8, margin_end=4)
            button.icon = action_icon(label)
            button.caption = Gtk.Label(xalign=0)
            row.pack_start(button.icon, False, False, 0)
            row.pack_start(button.caption, True, True, 0)
            if key:
                button.accelerator = Gtk.Label(margin_end=4)
                button.accelerator.get_style_context().add_class('binding')
                row.pack_end(button.accelerator, False, False, 0)
            button.add(row)
        else:
            button.add(label)
            symbol = '⌃⌘ ' + '←→↑↓'[x] if key else ''
            button.connect('enter-notify-event', lambda *_: heading_for(name, symbol))
            button.connect('leave-notify-event', lambda *_: heading_for('Move & Resize'))
        commands.append((button, label, name, key))
        button.set_size_request(40, 30)

        def activate(_button):
            dismiss()
            callback()

        button.connect('clicked', activate)
        grid.attach(button, x, y, span, 1)
        return button

    tiles = {}
    positions = ('left', 'right', 'top', 'bottom', 'top left', 'top right', 'bottom left', 'bottom right')
    for index, position in enumerate(positions):
        # Bit 4 restores the pre-tile rectangle.
        choice = 1 << (index if index < 4 else index + 1)
        columns = 1 if index in (2, 3) else 2
        rows = 1 if index < 2 else 2
        diagram = Gtk.Grid(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                           column_spacing=2, row_spacing=2)
        diagram.get_style_context().add_class('diagram')
        for row in range(rows):
            for column in range(columns):
                pane = Gtk.Box()
                pane.set_size_request(24 if columns == 1 else 11, 16 if rows == 1 else 7)
                pane.get_style_context().add_class('pane')
                if column == int('right' in position) and row == int('bottom' in position):
                    pane.get_style_context().add_class('target')
                diagram.attach(pane, column, row, 1, 1)
        key = ('Left', 'Right', 'Up', 'Down')[index] if index < 4 else ''
        tiles[choice] = command(diagram, 'Tile '+position, lambda bit=choice: request(bit),
                                index % 4, 1+index//4, key=key)
    def set_restore_icon(button, restoring):
        icon = button.icon
        icon.region.set_size_request(7 if restoring else 11, 5 if restoring else 7)
        icon.move(icon.region, 5 if restoring else 3, 5 if restoring else 4)

    restore = command('Restore', 'Restore from Tile', lambda: request(16), 0, 3, 4, key='R')
    set_restore_icon(restore, True)
    fill = command('Fill', 'Fill', lambda: window.unmaximize() if window.is_maximized() else window.maximize(), 0, 4, 4, key='F')
    command('Full Screen', 'Enter Full Screen', window.fullscreen, 0, 5, 4)
    grid.show_all()

    def show():
        nonlocal timer
        timer = None
        state = green.get_state_flags()
        if not window.is_active() or not state & Gtk.StateFlags.PRELIGHT or state & Gtk.StateFlags.ACTIVE:
            return False
        choices = request(0)
        has_tiles = any(choices & bit for bit in tiles)
        for bit, button in tiles.items():
            button.set_visible(has_tiles)
            button.set_sensitive(bool(choices & bit))
        header.set_visible(has_tiles and overlay.get_allocated_height() >= 190)
        restore.set_visible(bool(choices & 16))
        heading_for('Move & Resize')
        set_restore_icon(fill, window.is_maximized())
        for button, label, name, key in commands:
            if button is fill and window.is_maximized():
                label = name = 'Restore from Fill'
                key = 'R'
            if isinstance(label, str):
                button.caption.set_text(translate(label))
            button.get_accessible().set_name(translate(name))
            binding(button, translate(name), key)
        panel.show()
        return False

    def crossing(widget, event):
        nonlocal timer
        if event.detail == Gdk.NotifyType.INFERIOR:
            return False
        cancel_timer()
        if event.type == Gdk.EventType.ENTER_NOTIFY:
            if widget is green and not panel.get_visible():
                timer = GLib.timeout_add(500, show)
        elif panel.get_visible():
            def hide():
                nonlocal timer
                timer = None
                return dismiss()
            timer = GLib.timeout_add(220, hide)
        return False

    for widget in (green, panel):
        widget.connect('enter-notify-event', crossing)
        widget.connect('leave-notify-event', crossing)
    green.connect('pressed', dismiss)
    window.connect('focus-out-event', dismiss)
    window.connect('window-state-event', dismiss)
    window.connect('destroy', lambda _window: cancel_timer())

    def escape(_widget, event):
        if event.keyval != Gdk.KEY_Escape or not panel.get_visible():
            return False
        dismiss()
        return True

    window.connect('key-press-event', escape)


def install_titlebar(window, overlay):
    """Use GTK's native titlebar drag and resize handling around Luma controls."""
    tokens = json.loads(TOKENS_PATH.read_text())
    header = Gtk.HeaderBar(title=window.get_title(), has_subtitle=False, show_close_button=False)
    header.get_style_context().add_class('luma-terminal')
    window.set_titlebar(header)
    window.get_style_context().add_class('terminal-window')
    blur = TitlebarBlur(window, header)
    provider = Gtk.CssProvider()
    preference = Preferences()
    controls = []
    timer = None

    def refresh():
        nonlocal timer
        now = time.time()
        palette = palette_colors(tokens, preference, preference.effective_scheme(now))
        provider.load_from_data(titlebar_css(palette, tokens['material']['titleBarTintAlpha'], preference.high_contrast))
        blur.requested = preference.application_blur and not preference.high_contrast
        blur.update()
        timer = None
        if preference.mode == 'auto':
            timer = GLib.timeout_add(int(seconds_until_local_minute(now) * 1000) + 1, refresh)
        return GLib.SOURCE_REMOVE

    def reload_theme(*_args):
        nonlocal preference
        try:
            preference = read_preference(preference_path(), tokens)
        except (OSError, ValueError):
            pass  # Keep the last usable theme during a partial write.
        window.set_language(preference.language)
        for button, style, name in controls:
            if style != 'full-dot':
                button.set_tooltip_text(window.translate(name))
            button.get_accessible().set_name(window.translate(name))
        if timer is not None:
            GLib.source_remove(timer)
        refresh()

    window.theme_monitor = Gio.File.new_for_path(str(preference_path())).monitor_file(Gio.FileMonitorFlags.NONE, None)
    window.theme_monitor.connect('changed', reload_theme)
    Gtk.StyleContext.add_provider_for_screen(window.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    lights = Gtk.Box()
    lights.get_style_context().add_class('lights')
    header.pack_start(lights)

    def reveal(_button, event):
        context = lights.get_style_context()
        if event.type == Gdk.EventType.ENTER_NOTIFY:
            context.add_class('revealed')
        else:
            context.remove_class('revealed')
        return False

    for name, style, symbol, callback in (
            ('Close', 'close-dot', '×', window.close),
            ('Minimize', 'min-dot', '−', window.iconify),
            ('Enter Full Screen (F11 to exit)', 'full-dot', '⤢', window.fullscreen)):
        button = Gtk.Button()
        button.set_focus_on_click(False)
        controls.append((button, style, name))
        if style == 'full-dot':
            install_layout_menu(window, overlay, button, window.translate)
        button.get_style_context().add_class(style)
        # Locale-dependent font metrics must not stretch the traffic-light disc.
        face = Gtk.Overlay()
        disc = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        disc.get_style_context().add_class('disc')
        face.add(disc)
        glyph = Gtk.Label(label=symbol, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        face.add_overlay(glyph)
        face.set_overlay_pass_through(glyph, True)
        button.add(face)
        button.connect('enter-notify-event', reveal)
        button.connect('leave-notify-event', reveal)
        button.connect('clicked', lambda _button, action=callback: action())
        lights.pack_start(button, False, False, 0)

    reload_theme()

    def exit_fullscreen(widget, event):
        if event.keyval == Gdk.KEY_F11 and widget.get_window().get_state() & Gdk.WindowState.FULLSCREEN:
            widget.unfullscreen()
            return True
        return False

    window.connect('key-press-event', exit_fullscreen)

    def cleanup(*_args):
        window.theme_monitor.cancel()
        if timer is not None:
            GLib.source_remove(timer)
        Gtk.StyleContext.remove_provider_for_screen(window.get_screen(), provider)
        blur.close()

    window.connect('destroy', cleanup)
    return header


def configure(terminal, settings):
    profile = settings['main']
    families = [font.strip().partition(':') for font in profile['font'].split(',')]
    font = Pango.FontDescription()
    font.set_family(families[0][0])
    size = next((float(item[5:]) for item in families[0][2].split(':') if item.startswith('size=')), 11)
    font.set_size(round(size * Pango.SCALE))
    terminal.set_font(font)
    columns, rows = map(int, profile['initial-window-size-chars'].split('x'))
    palette = settings['colors']
    colors = [color(palette[f'{kind}{index}']) for kind in ('regular', 'bright') for index in range(8)]
    terminal.set_colors(color(palette['foreground']), color(palette['background']), colors)
    terminal.set_color_highlight(color(palette['selection-background']))
    terminal.set_color_highlight_foreground(color(palette['selection-foreground']))
    horizontal, vertical = map(int, profile['pad'].split('x'))
    css = Gtk.CssProvider()
    css.load_from_data(f'vte-terminal {{ padding: {vertical}px {horizontal}px; }}'.encode())
    terminal.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    return columns, rows


class TerminalWindow(Gtk.Window):
    """One managed GTK toplevel. Every notebook page owns a separate VTE and PTY."""

    def __init__(self, app, title):
        super().__init__(title=title)
        self.app = app
        self.next_tab = 1
        self.pending_paste = None
        self.held = set()
        self.dialog = None
        self.language = Preferences.language
        self.label_updates = {}
        self.tabs = Gtk.Notebook(show_tabs=False, show_border=False, scrollable=True)
        self.tabs.get_style_context().add_class('terminal-tabs')
        self.tabs.connect_after('switch-page', self.selected)
        overlay = Gtk.Overlay()
        header = install_titlebar(self, overlay)
        if app.interactive:
            add = Gtk.Button(label='+', focus_on_click=False)
            add.get_style_context().add_class('add-tab')

            def new_tab_label():
                name = self.translate('New Tab')
                add.set_tooltip_text(name + '   ⌘T')
                add.get_accessible().set_name(name)

            self.bind_labels(add, new_tab_label)
            add.connect('clicked', lambda _button: self.new_tab())
            header.pack_end(add)
        # Paint behind VTE so the profile is opaque except for the padded corners.
        body = Gtk.EventBox()
        body.get_style_context().add_class('terminal-body')
        background = color(app.settings['colors']['background']).to_string()
        css = Gtk.CssProvider()
        css.load_from_data(f"""
            .terminal-body {{ background: {background}; border-radius: 0 0 14px 14px; }}
            window.maximized .terminal-body, window.fullscreen .terminal-body {{ border-radius: 0; }}
        """.encode())
        body.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        body.add(self.tabs)
        body.show_all()
        overlay.add(body)
        self.add(overlay)
        self.connect('delete-event', self.close_requested)
        self.connect('key-press-event', self.press)
        self.connect('key-release-event', self.release)
        self.connect('focus-out-event', self.blur)
        self.connect('destroy', self.destroyed)
        self.realize()

    def translate(self, text):
        return window_label(text, self.language)

    def bind_labels(self, widget, update):
        # The window can outlive many tabs and confirmation dialogs.
        self.label_updates[widget] = update
        widget.connect('destroy', lambda item: self.label_updates.pop(item, None))
        update()

    def set_language(self, language):
        if self.language != language:
            self.language = language
            for update in tuple(self.label_updates.values()):
                update()

    def append_shell(self, command, directory):
        terminal = Vte.Terminal()
        columns, rows = configure(terminal, self.app.settings)
        terminal.set_clear_background(False)
        label = Gtk.Box(spacing=6)
        number = self.next_tab
        caption = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, max_width_chars=26, xalign=0)
        close = Gtk.Button(label='×', focus_on_click=False)
        close.connect('clicked', lambda _button: self.close_tab(terminal))
        label.pack_start(caption, True, True, 0)
        label.pack_end(close, False, False, 0)
        label.show_all()

        def update_caption(widget, *_args):
            # A shell-provided OSC title must remain plain, bounded text.
            title = ' '.join((widget.get_window_title() or '')[:160].split())
            caption.set_text(f'{number} · {title}' if title else self.translate('Shell') + ' ' + str(number))

        def tab_labels():
            name = self.translate('Close Tab')
            close.set_tooltip_text(name + '   ⌘W')
            close.get_accessible().set_name(name + ' ' + str(number))
            update_caption(terminal)

        self.bind_labels(terminal, tab_labels)
        terminal.connect('window-title-changed', update_caption)
        index = self.tabs.append_page(terminal, label)
        self.tabs.child_set_property(terminal, 'tab-expand', True)
        terminal.show()
        terminal.realize()
        if not index:
            terminal.set_size(columns, rows)
            padding = terminal.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
            self.set_default_size(columns * terminal.get_char_width() + padding.left + padding.right,
                                  rows * terminal.get_char_height() + padding.top + padding.bottom)
        # Only the first page inherits a directory held by the Files launch gate.
        try:
            spawned, terminal.shell_pid = terminal.spawn_sync(
                Vte.PtyFlags.DEFAULT, directory, command, None, GLib.SpawnFlags.SEARCH_PATH,
                None, None, None)
        except GLib.Error as error:
            print(f'Could not start the shell: {error.message}', file=sys.stderr)
            spawned = False
        if not spawned:
            terminal.destroy()
            return False
        terminal.child_handler = terminal.connect('child-exited', self.child_exited)
        self.next_tab += 1
        self.tabs.set_show_tabs(index > 0)
        self.tabs.set_current_page(index)
        terminal.grab_focus()
        return True

    def new_tab(self):
        if not self.append_shell(self.app.shell, GLib.get_home_dir()):
            self.message('Could not start another shell.')

    def current(self):
        return self.tabs.get_nth_page(self.tabs.get_current_page())

    def selected(self, _tabs, terminal, _index):
        self.pending_paste = None
        terminal.grab_focus()

    def blur(self, *_args):
        self.pending_paste = None
        self.held.clear()
        return False

    def current_target(self, terminal):
        return (self.is_active() and self.current() is terminal and terminal.has_focus()
                and terminal.get_input_enabled())

    def message(self, title, detail=None, action=None, accept=None):
        if self.dialog:
            return
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, destroy_with_parent=True,
                                   message_type=Gtk.MessageType.WARNING)
        self.dialog = dialog
        cancel = dialog.add_button('', Gtk.ResponseType.CANCEL)
        confirm = dialog.add_button('', Gtk.ResponseType.ACCEPT) if action else None

        def dialog_labels():
            dialog.set_property('text', self.translate(title))
            if detail:
                dialog.format_secondary_text(self.translate(detail))
            cancel.set_label(self.translate('Cancel' if action else 'Close'))
            if action:
                confirm.set_label(self.translate(action))

        self.bind_labels(dialog, dialog_labels)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def response(widget, choice):
            confirmed = widget.is_active() and choice == Gtk.ResponseType.ACCEPT
            widget.destroy()
            self.dialog = None
            if confirmed and accept:
                accept()

        dialog.connect('response', response)
        dialog.show()

    @staticmethod
    def foreground_group(terminal):
        try:
            pty = terminal.get_pty()
            return os.tcgetpgrp(pty.get_fd()) if pty else None
        except OSError:
            return None

    def paste(self, terminal):
        # Only the focused terminal may consume the requested session clipboard.
        # Never re-read a newer offer after the user has confirmed the text.
        group = self.foreground_group(terminal)
        if not group or group < 0:
            return
        pending = self.pending_paste = object()

        def received(_clipboard, text, *_args):
            if self.pending_paste is not pending or not self.current_target(terminal):
                return
            self.pending_paste = None
            if not text or group != self.foreground_group(terminal):
                return
            if any((ord(c) < 32 and c not in '\r\n\t') or 127 <= ord(c) < 160 for c in text):
                self.message('Cannot paste control characters into the terminal.')
            elif any(c in text for c in '\r\n\t'):
                line = text.replace('\r\n', '\n').replace('\n', ' ').replace('\r', ' ').replace('\t', ' ')

                def insert():
                    # A foreground program may have exited while the dialog was
                    # visible. Its paste must not be redirected to the shell.
                    if (self.current() is terminal and terminal.get_input_enabled()
                            and group == self.foreground_group(terminal)):
                        terminal.paste_text(line)
                        terminal.grab_focus()

                self.message('Paste as a single line?',
                             'Replace line breaks and tabs with spaces before pasting into the terminal.',
                             'Paste as One Line', insert)
            else:
                terminal.paste_text(text)

        terminal.get_clipboard(Gdk.SELECTION_CLIPBOARD).request_text(received)

    def press(self, _window, event):
        self.pending_paste = None
        terminal = self.current()
        if not terminal or not self.current_target(terminal):
            return False
        mods = Gdk.ModifierType
        state = event.state
        key = Gdk.keyval_to_lower(event.keyval)
        command = bool(state & (mods.MOD4_MASK | mods.SUPER_MASK))
        shift = bool(state & mods.SHIFT_MASK)
        ctrl = bool(state & mods.CONTROL_MASK)
        # Terminal=true entries use their own app ID and input conventions.
        # The compositor's protected clipboard bindings apply to APP_ID only.
        if not self.app.interactive:
            return command
        if state & (mods.MOD1_MASK | mods.MOD5_MASK):
            return command
        if ctrl and not command and key in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            self.tabs.set_current_page((self.tabs.get_current_page() + (-1 if shift else 1))
                                       % self.tabs.get_n_pages())
            return True
        if command and shift and not ctrl and key in (Gdk.KEY_braceleft, Gdk.KEY_braceright):
            delta = -1 if key == Gdk.KEY_braceleft else 1
            self.tabs.set_current_page((self.tabs.get_current_page() + delta) % self.tabs.get_n_pages())
            return True
        # Keep plain Ctrl+C (interrupt), Ctrl+V (quoted insert), Alt and IME chords intact.
        if not ((command and not ctrl and not shift) or (not command and ctrl and shift)):
            return command
        if event.hardware_keycode in self.held:
            return True
        if key == Gdk.KEY_c:
            if terminal.get_has_selection():
                terminal.copy_clipboard_format(Vte.Format.TEXT)
        elif key == Gdk.KEY_v:
            self.paste(terminal)
        elif key == Gdk.KEY_a and command:
            terminal.select_all()
        elif key == Gdk.KEY_w:
            self.close_tab(terminal)
        elif key == Gdk.KEY_t:
            self.new_tab()
        elif key == Gdk.KEY_n:
            if not self.app.open_window(self.app.shell, GLib.get_home_dir()):
                self.message('Could not start another shell.')
        elif command and Gdk.KEY_1 <= key <= Gdk.KEY_9:
            index = key - Gdk.KEY_1
            if index < self.tabs.get_n_pages():
                self.tabs.set_current_page(index)
        else:
            # Unsupported Command chords must never become ordinary shell input.
            return command
        self.held.add(event.hardware_keycode)
        return True

    def release(self, _widget, event):
        if event.hardware_keycode not in self.held:
            return False
        self.held.remove(event.hardware_keycode)
        return True

    def busy(self, terminal):
        return not self.app.interactive or self.foreground_group(terminal) != terminal.shell_pid

    def close_tab(self, terminal):
        def close():
            if self.tabs.page_num(terminal) >= 0:
                terminal.disconnect(terminal.child_handler)
                self.retire(terminal)
        if self.busy(terminal):
            self.message('Close this terminal?', 'Closing will end the running processes.',
                         'Close Tab', close)
        else:
            close()

    def close_requested(self, *_args):
        if self.tabs.get_n_pages() > 1 or self.busy(self.current()):
            self.message('Close this terminal?', 'Closing will end the running processes.',
                         'Close', self.destroy)
            return True
        return False

    def retire(self, terminal):
        self.pending_paste = None
        index = self.tabs.page_num(terminal)
        if self.current() is terminal and self.tabs.get_n_pages() > 1:
            self.tabs.set_current_page(index - 1 if index else 1)
        self.tabs.remove_page(index)
        terminal.destroy()
        count = self.tabs.get_n_pages()
        if count:
            self.tabs.set_show_tabs(count > 1)
            self.current().grab_focus()
        else:
            self.destroy()

    def child_exited(self, terminal, wait_status):
        if self.tabs.get_n_pages() == 1 and len(self.app.windows) == 1:
            code = os.waitstatus_to_exitcode(wait_status)
            self.app.status = 128 - code if code < 0 else code
        self.retire(terminal)

    def destroyed(self, *_args):
        self.pending_paste = None
        for terminal in self.tabs.get_children():
            # Explicit window close must not become a failed launch in the Dock.
            terminal.disconnect(terminal.child_handler)
        self.app.windows.discard(self)
        if not self.app.windows and Gtk.main_level():
            Gtk.main_quit()


class TerminalApplication:
    def __init__(self, settings, args, command):
        self.settings = settings
        self.title = args.title
        # Terminal=true applications own their original argv and exit status.
        # They must never replay that command or turn into an extra login shell.
        self.interactive = args.app_id == APP_ID and not command
        self.shell = [os.environ.get('SHELL') or Vte.get_user_shell() or '/bin/sh']
        self.status = 0
        self.windows = set()

    def open_window(self, command, directory):
        when = Gtk.get_current_event_time() if self.windows else None
        window = TerminalWindow(self, self.title)
        if not window.append_shell(command, directory):
            window.destroy()
            return False
        self.windows.add(window)
        window.show_all()
        if when is not None:
            window.present_with_time(when)
        window.current().grab_focus()
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--working-directory')
    parser.add_argument('--app-id', default=APP_ID)
    parser.add_argument('--title', default='Luma Terminal')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    GLib.set_prgname(args.app_id)
    settings = ConfigParser(interpolation=None)
    config = Path(GLib.get_user_config_dir())/'foot/foot.ini'
    settings.read(Path(__file__).resolve().parents[1]/'ui/foot/foot.ini', encoding='utf-8')
    # The session's Fontconfig supplies the CJK and emoji fallback faces.
    settings['main']['font'] = 'DejaVu Sans Mono:size=11'
    settings.read(config, encoding='utf-8')

    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    app = TerminalApplication(settings, args, command)
    if not app.open_window(command or app.shell, args.working_directory):
        return 1
    Gtk.main()
    return app.status


if __name__ == '__main__':
    raise SystemExit(main())
