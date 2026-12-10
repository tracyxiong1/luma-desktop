#!/usr/bin/python3
"""Luma's Wayland terminal window using the distribution's VTE widget."""
import argparse
from configparser import ConfigParser
import os
from pathlib import Path
import sys

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Vte', '2.91')
from gi.repository import Gdk, GLib, Gtk, Pango, Vte

from terminal_session import APP_ID


def color(specification):
    rgba = Gdk.RGBA()
    if not rgba.parse('#' + specification):
        raise ValueError(f'Invalid terminal color: {specification}')
    return rgba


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

    window = Gtk.Window(title=args.title)
    terminal = Vte.Terminal()
    columns, rows = configure(terminal, settings)
    window.add(terminal)
    window.realize()
    terminal.show()
    terminal.realize()
    terminal.set_size(columns, rows)
    padding = terminal.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
    window.set_default_size(columns * terminal.get_char_width() + padding.left + padding.right,
                            rows * terminal.get_char_height() + padding.top + padding.bottom)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        command = [os.environ.get('SHELL') or GLib.get_user_shell()]
    status = 0

    def shell_exited(_terminal, wait_status):
        nonlocal status
        code = os.waitstatus_to_exitcode(wait_status)
        status = 128 - code if code < 0 else code
        Gtk.main_quit()

    window.connect('destroy', Gtk.main_quit)
    terminal.connect('child-exited', shell_exited)
    try:
        # An omitted directory inherits the directory held by the Files launch gate.
        spawned, _ = terminal.spawn_sync(Vte.PtyFlags.DEFAULT, args.working_directory, command,
                                        None, GLib.SpawnFlags.SEARCH_PATH, None, None, None)
    except GLib.Error as error:
        print(f'Could not start the shell: {error.message}', file=sys.stderr)
        return 1
    if not spawned:
        return 1
    window.show_all()
    terminal.grab_focus()
    Gtk.main()
    return status


if __name__ == '__main__':
    raise SystemExit(main())
