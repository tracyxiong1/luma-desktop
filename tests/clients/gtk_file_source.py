"""Native X11 source for a real drag of local files into the browser."""
from pathlib import Path
import sys

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, Gtk


uris = [Path(name).as_uri() for name in sys.argv[1:]]
window = Gtk.Window(title='Luma drag fixture')
window.set_default_size(120, 80)
window.move(8, 8)
window.add(Gtk.Label(label='Drag files'))
window.drag_source_set(Gdk.ModifierType.BUTTON1_MASK,
                       [Gtk.TargetEntry.new('text/uri-list', 0, 0)], Gdk.DragAction.COPY)
window.connect('drag-data-get', lambda widget, context, data, info, stamp: data.set_uris(uris))
window.show_all()
Gtk.main()
