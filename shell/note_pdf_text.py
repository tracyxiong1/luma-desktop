"""Restore unambiguous source characters in Qt's in-memory Notes PDF."""
import re

from PySide6.QtGui import QTextCursor


# Qt writes an uncompressed ToUnicode stream immediately before the Type 0
# font that references it. Accept only this layout, never an arbitrary PDF.
_FONT = (b'<< /Type /Font\n/Subtype /Type0\n/BaseFont /NotoSansCJKsc-Regular\n'
         b'/Encoding /Identity-H\n')
_HEADER = (b'/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n'
           b'/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n'
           b'/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n'
           b'1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n')
_FOOTER = b'endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n'


def _qt_map(data):
    if not data.startswith(b'%PDF-1.4\n') or data.count(_FONT) != 1:
        return
    font = re.search(rb'(?m)^(\d{1,6}) 0 obj\n' + _FONT +
                     rb'/DescendantFonts \[\d{1,6} 0 R\]\n/ToUnicode (\d{1,6}) 0 R>>\nendobj\n', data)
    trailer = re.search(rb'\nstartxref\n(\d{1,8}) \n%%EOF\n\Z', data[-64:])
    if not font or not trailer:
        return
    # Confirm both object boundaries against Qt's classic cross-reference table.
    table = re.compile(rb'xref\n0 (\d{1,6})\n').match(data, int(trailer[1]))
    if not table or not data.startswith(b'trailer\n', table.end() + 20 * int(table[1])):
        return

    def address(number):
        if int(number) < int(table[1]):
            entry = re.compile(rb'(\d{10}) 00000 n \n').match(data, table.end() + 20 * int(number))
            if entry and data.startswith(number + b' 0 obj\n', int(entry[1])):
                return int(entry[1])

    start = address(font[2])
    if start is None or address(font[1]) != font.start():
        return
    stream = re.compile(rb'\d{1,6} 0 obj\n<< /Length (\d{1,7}) >>\nstream\n').match(data, start)
    if not stream:
        return
    begin, end = stream.end(), stream.end() + int(stream[1])
    if (data[end:font.start()] != b'\nendstream\nendobj\n' or not data.startswith(_HEADER, begin)
            or not data.endswith(_FOOTER, begin, end)):
        return
    return begin + len(_HEADER), end - len(_FOOTER)


def _replacements(document, pages):
    if not pages or not pages[0] or not pages[-1]:
        return {}
    fonts = (run.rawFont() for page in pages for line, _, _ in page for run in line.glyphRuns())
    face = next((font for font in fonts if font.familyName() == 'Noto Sans CJK SC'
                 and font.styleName() == 'Regular'), None)
    if face is None:
        return {}
    # Positions are Qt UTF-16 offsets. A literal radical on a different,
    # unexported page must not affect the selected page.
    source = QTextCursor(document)
    source.setPosition(pages[0][0][2])
    last, _, start = pages[-1][-1]
    source.setPosition(start + last.textLength(), QTextCursor.KeepAnchor)
    chars = ''.join(sorted(set(source.selectedText())))
    glyphs = face.glyphIndexesForString(chars)
    if len(chars) != len(glyphs):
        return {}
    unique = {}
    for glyph, char in zip(glyphs, chars):
        unique[glyph] = char if glyph not in unique else None

    # The font maps some radicals and angle brackets to the same glyph as
    # ordinary CJK characters. Never guess between two actual spellings.
    aliases = '〈〉' + ''.join(map(chr, range(0x2e80, 0x2fd6)))
    replacements = {}
    for alias, glyph in zip(aliases, face.glyphIndexesForString(aliases)):
        char = unique.get(glyph)
        if glyph and char and (char in '〈〉' or '\u3400' <= char <= '\u9fff'):
            replacements[f'<{ord(alias):04X}>'.encode()] = f'<{ord(char):04X}>'.encode()
    return replacements


def restore_cjk_text(data, document, pages):
    cmap = _qt_map(data)
    if not cmap or not (replace := _replacements(document, pages)):
        return data
    # Edit only explicit four-digit destinations. A compact range shares a
    # starting value, so changing it would also change subsequent characters.
    start, end = cmap
    rows = data[start:end].splitlines(keepends=True)
    i = 0
    while i < len(rows):
        group = re.fullmatch(rb'(\d{1,3}) beginbfrange\n', rows[i])
        if not group or not int(group[1]):
            return data
        stop = i + 1 + int(group[1])
        if stop >= len(rows) or rows[stop] != b'endbfrange\n':
            return data
        for index in range(i + 1, stop):
            row = re.fullmatch(rb'<([0-9A-F]{4})> <([0-9A-F]{4})> (.+\n)', rows[index])
            if not row:
                return data
            values = row[3]
            size = int(row[2], 16) - int(row[1], 16) + 1
            if size <= 0:
                return data
            if re.fullmatch(rb'<[0-9A-F]{4}>\n', values):
                if size != 1:
                    continue
            elif len(values) != 7 * size + 3 or not re.fullmatch(rb'\[(?:<[0-9A-F]{4}> )+\]\n', values):
                return data
            values = re.sub(rb'<[0-9A-F]{4}>', lambda m: replace.get(m[0], m[0]), values)
            rows[index] = rows[index][:row.start(3)] + values
        i = stop + 1
    return data[:start] + b''.join(rows) + data[end:]
