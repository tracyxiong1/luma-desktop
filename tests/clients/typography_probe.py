"""Native text fixture; only real window input edits the sample document."""
import hashlib
import json
import os
from pathlib import Path
import sys

from qt_bootstrap import prepare_python_qt
prepare_python_qt()

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QGuiApplication, QFont, QFontInfo, QFontMetricsF, QTextLayout, QRawFont, QImage, QPainter, QColor
from PySide6.QtQml import QQmlApplicationEngine
from appearance import Appearance


def layouts(theme):
    results = []
    samples = ['Luma 中文 123 €', 'a\u0301 cafe\u0301 العربية שלום',
               '👩🏽‍💻 👨‍👩‍👧‍👦 🏳️‍🌈', '\U0001fae8 \U0001fae9 \U0001faea', 'M0中文']
    for role, base in theme.fonts.items():
        for size, style, weight, italic in [(n, 'regular', 400, False) for n in (14, 18, 28)] + [
                (18, 'semibold', 600, False), (18, 'bold', 700, False),
                (18, 'italic', 400, True), (18, 'bold-italic', 700, True)]:
            font = QFont(base)
            font.setPixelSize(size)
            font.setWeight(QFont.Weight(weight))
            font.setItalic(italic)
            metrics = QFontMetricsF(font)
            cases = []
            for text in samples:
                layout = QTextLayout(text, font)
                layout.beginLayout()
                line = layout.createLine()
                line.setLineWidth(1000)
                layout.endLayout()
                cases.append(dict(text=text, width=line.naturalTextWidth(),
                    runs=[dict(family=run.rawFont().familyName(), glyphs=list(run.glyphIndexes()),
                               head_sha256=hashlib.sha256(bytes(run.rawFont().fontTable('head'))).hexdigest())
                          for run in layout.glyphRuns()]))
            actual = QFontInfo(font)
            image = QImage(400, 70, QImage.Format_RGBA8888)
            image.fill(QColor('white'))
            painter = QPainter(image)
            painter.setFont(font)
            painter.setPen(QColor('black'))
            painter.drawText(12, 45, 'Luma 0123 中文')
            painter.end()
            pixels = bytes(image.constBits())
            image.save(str(Path(os.environ['LUMA_TYPOGRAPHY_STATE']).parent /
                           f'font-{role}-{size}-{style}.png'))
            results.append(dict(role=role, size=size, style=style, weight=actual.weight(), italic=actual.italic(), family=actual.family(),
                raster_sha256=hashlib.sha256(pixels).hexdigest(), ink=sum(255-v for v in pixels[::4]),
                advances={s: metrics.horizontalAdvance(s) for s in ('M', '0', '中', '文')}, cases=cases))
    return results


class Observer(QObject):
    @Slot('QVariantMap')
    def record(self, ui):
        ui['scale'] = engine.rootObjects()[0].devicePixelRatio()
        output = Path(os.environ['LUMA_TYPOGRAPHY_STATE'])
        temporary = output.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(ui=ui, typography=theme.typography_state,
                                             emoji_head_sha256=emoji_head, layouts=measurements), ensure_ascii=False))
        temporary.replace(output)


app = QGuiApplication(sys.argv)
app.setDesktopFileName('org.luma.TypographyProbe')
app.setApplicationName('Typography Probe')
theme = Appearance(app)
measurements = layouts(theme)
emoji_head = hashlib.sha256(bytes(QRawFont(str(Path(theme.typography_state['profile']['directory']) /
    'emoji/NotoColorEmoji.ttf'), 18).fontTable('head'))).hexdigest()
observer = Observer()
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty('theme', theme)
engine.rootContext().setContextProperty('observer', observer)
sample_fonts = {}
for name, weight, italic in [('bold', 700, False), ('italic', 400, True), ('boldItalic', 700, True)]:
    font = QFont(theme.editorFont)
    font.setWeight(QFont.Weight(weight))
    font.setItalic(italic)
    sample_fonts[name] = font
engine.rootContext().setContextProperty('sampleFonts', sample_fonts)
qml = Path(__file__).with_name('typography_editing.qml') if '--editing' in sys.argv else Path(__file__).with_suffix('.qml')
engine.load(QUrl.fromLocalFile(str(qml)))
sys.exit(app.exec() if engine.rootObjects() else 1)
