"""Shared fonts for Luma-owned Qt applications, registered before QML."""
import hashlib
import os
from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase

from font_profile import CURRENT, validate


def configure(app, tokens, *, verified_fonts=None):
    # Appearance reloads only colors; fonts stay on this process's original
    # validated profile. Never substitute a different profile mid-edit.
    if hasattr(app, '_luma_typography'):
        return app._luma_typography
    ids = []
    diagnostics = dict(status='degraded', error='', registered=[])
    try:
        profile = validate(Path(os.environ.get('LUMA_FONT_PROFILE', str(CURRENT))), verified_fonts)
        diagnostics['profile'] = profile
        # Initialize the host family database before adding application faces.
        # Otherwise Qt's later lazy initialization can replace same-family
        # application handles with older host faces (observed for emoji).
        QFontDatabase.families()
        for name in profile['files']:
            if Path(name).suffix not in ('.ttf', '.ttc', '.otf'):
                continue
            path = Path(profile['directory']) / name
            # Qt's file/fontconfig path does not enumerate Inter's variable
            # named instances here: a requested 600 can paint as 400. Keep
            # the small variable fonts in memory, large static collections
            # file-backed; both modes retain the complete pinned faces.
            mode = 'memory' if name.startswith('inter/') else 'file'
            if mode == 'memory':
                data = path.read_bytes()
                if dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest()) != profile['files'][name]:
                    raise ValueError('Font asset changed during registration: ' + name)
                identifier = QFontDatabase.addApplicationFontFromData(data)
            else:
                identifier = QFontDatabase.addApplicationFont(str(path))
            if identifier < 0:
                raise ValueError('Qt could not register font: ' + name)
            ids.append(identifier)
            diagnostics['registered'].append(dict(path=name, mode=mode, families=QFontDatabase.applicationFontFamilies(identifier)))
        expected = {family for role in tokens['typography'].values() for family in role['families']}
        registered = {f for item in diagnostics['registered'] for f in item['families']}
        if not expected.issubset(registered):
            raise ValueError('Font profile lacks families: ' + ', '.join(sorted(expected - registered)))
        QFontDatabase.setApplicationEmojiFontFamilies(['Noto Color Emoji'])
        diagnostics['status'] = 'ready'
    except (OSError, ValueError, KeyError, TypeError) as error:
        for identifier in ids:
            QFontDatabase.removeApplicationFont(identifier)
        diagnostics.update(error=str(error), registered=[])
    fonts = {}
    for name, role in tokens['typography'].items():
        font = QFont()
        font.setFamilies(role['families'])
        font.setPixelSize(tokens['font'][role['size']])
        fonts[name] = font
    app.setFont(fonts['ui'])
    app._luma_typography = fonts, diagnostics
    return app._luma_typography
