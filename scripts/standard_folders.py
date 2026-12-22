"""Shared location names for the Shell Go menu and the Files sidebar."""
import os
from pathlib import Path

from PySide6.QtCore import QStandardPaths


LOCATIONS = {
    'Desktop': QStandardPaths.DesktopLocation,
    'Documents': QStandardPaths.DocumentsLocation,
    'Downloads': QStandardPaths.DownloadLocation,
}


SIDEBAR_LOCATIONS = {
    **LOCATIONS,
    'Pictures': QStandardPaths.PicturesLocation,
    'Music': QStandardPaths.MusicLocation,
    'Movies': QStandardPaths.MoviesLocation,
}


def standard_folders(locations=LOCATIONS):
    # XDG uses Home to disable a location. Leave directory I/O to the caller.
    home = str(Path.home())
    folders = {}
    for name, kind in locations.items():
        path = os.path.normpath(QStandardPaths.writableLocation(kind))
        if os.path.isabs(path) and path != home:
            folders[name] = path
    return folders
