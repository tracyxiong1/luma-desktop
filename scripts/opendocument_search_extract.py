"""Read document paragraphs, spreadsheet values and slide text from ODF."""


def tag(family, local):
    return '{urn:oasis:names:tc:opendocument:xmlns:'+family+':1.0}'+local


TYPES = {'odt': 'text', 'ods': 'spreadsheet', 'odp': 'presentation'}
PARAGRAPHS = frozenset((tag('text', 'p'), tag('text', 'h')))
SPACES = frozenset(tag('text', local) for local in ('s', 'tab', 'line-break'))
SKIP = frozenset((
    tag('office', 'annotation'), tag('office', 'annotation-end'), tag('office', 'binary-data'),
    tag('text', 'tracked-changes'), tag('text', 'hidden-text'), tag('presentation', 'notes'),
    tag('drawing', 'image'), tag('drawing', 'object'), tag('drawing', 'object-ole'),
))
CELL = tag('table', 'table-cell')
CELL_VALUES = {
    'string': 'string-value', 'float': 'value', 'currency': 'value', 'percentage': 'value',
    'date': 'date-value', 'time': 'time-value', 'boolean': 'boolean-value',
}


def blocks(root, kinds):
    for child in root:
        if child.tag in kinds:
            yield child
        elif child.tag not in SKIP:
            yield from blocks(child, kinds)


def inline(node):
    yield node.text or ''
    for child in node:
        if child.tag in SPACES:
            yield ' '
        elif child.tag not in SKIP:
            if child.tag in PARAGRAPHS:
                yield ' '
            yield from inline(child)
        yield child.tail or ''


def text_blocks(root):
    return (''.join(inline(node)) for node in blocks(root, PARAGRAPHS))


def cell_text(sheet):
    for cell in blocks(sheet, (CELL,)):
        displayed = [text for text in text_blocks(cell) if text.strip()]
        if displayed:
            yield from displayed
        elif attribute := CELL_VALUES.get(cell.get(tag('office', 'value-type'), '')):
            yield cell.get(tag('office', attribute), '')


def paragraphs(package, mode):
    kind = TYPES[mode]
    mime = 'application/vnd.oasis.opendocument.'+kind
    if package.read('mimetype', 128) != mime.encode('ascii'):
        raise ValueError('Unexpected OpenDocument type')
    manifest = package.xml('META-INF/manifest.xml')
    if manifest.tag != tag('manifest', 'manifest'):
        raise ValueError('Invalid OpenDocument manifest')
    entries = manifest.findall(tag('manifest', 'file-entry'))
    root_entry = next((row for row in entries if row.get(tag('manifest', 'full-path')) == '/'), None)
    contents = [row for row in entries if row.get(tag('manifest', 'full-path')) == 'content.xml']
    if (root_entry is None or root_entry.get(tag('manifest', 'media-type')) != mime or len(contents) != 1
            or any(row.find(tag('manifest', 'encryption-data')) is not None for row in (root_entry, *contents))):
        raise ValueError('Missing or unsupported OpenDocument content')
    root = package.xml('content.xml')
    body = root.find(tag('office', 'body')+'/'+tag('office', kind))
    if root.tag != tag('office', 'document-content') or body is None:
        raise ValueError('Unexpected OpenDocument body')
    if mode == 'ods':
        for sheet in body.findall(tag('table', 'table')):
            yield from cell_text(sheet)
    elif mode == 'odp':
        for slide in body.findall(tag('drawing', 'page')):
            yield from text_blocks(slide)
    else:
        yield from text_blocks(body)
