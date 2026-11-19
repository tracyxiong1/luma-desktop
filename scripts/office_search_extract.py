"""Read text from bounded Open XML and OpenDocument office packages."""
from io import BytesIO
from pathlib import PurePosixPath
import posixpath
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile


MAX_MEMBERS = 512
MAX_PARTS = 96
MAX_PART_BYTES = 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_XML_DEPTH = 96
PACKAGE_RELS = '{http://schemas.openxmlformats.org/package/2006/relationships}'
TRANSITIONAL = 'http://schemas.openxmlformats.org/'
STRICT = 'http://purl.oclc.org/ooxml/'
REL_NAMESPACES = (TRANSITIONAL+'officeDocument/2006/relationships', STRICT+'officeDocument/relationships')


class OfficeLimit(ValueError):
    pass


def qualified(name):
    return '{'+name if '}' in name else name


def parse_xml(data):
    tree = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator='}')
    depth = 0

    def start(name, attributes):
        nonlocal depth
        depth += 1
        if depth > MAX_XML_DEPTH:
            raise OfficeLimit('XML nesting limit')
        tree.start(qualified(name), {qualified(key): value for key, value in attributes.items()})

    def end(name):
        nonlocal depth
        tree.end(qualified(name))
        depth -= 1

    def reject_doctype(*_):
        raise ValueError('DTD is unsupported')

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = tree.data
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.Parse(data, True)
    return tree.close()


class Package:
    def __init__(self, archive, marker):
        self.archive = archive
        names = archive.namelist()
        if len(names) > MAX_MEMBERS:
            raise OfficeLimit('Package entry limit')
        self.names = set(names)
        if len(self.names) != len(names) or marker not in self.names:
            raise ValueError('Invalid Office package')
        self.parts = 0
        self.bytes_read = 0

    def read(self, part, limit=MAX_PART_BYTES):
        info = self.archive.getinfo(part)
        if (self.parts >= MAX_PARTS or info.file_size > limit
                or self.bytes_read + info.file_size > MAX_XML_BYTES):
            raise OfficeLimit('Office part budget')
        with self.archive.open(info) as source:
            data = source.read(limit+1)
        if len(data) != info.file_size:
            raise ValueError('Invalid package member length')
        self.parts += 1
        self.bytes_read += len(data)
        return data

    def xml(self, part):
        return parse_xml(self.read(part))

    def relationships(self, source):
        parent = PurePosixPath(source)
        part = str(parent.parent/'_rels'/(parent.name+'.rels'))
        if part not in self.names:
            return {}
        root = self.xml(part)
        if root.tag != PACKAGE_RELS+'Relationships':
            raise ValueError('Invalid relationship document')
        result = {}
        for row in root.findall(PACKAGE_RELS+'Relationship'):
            rel_type, target, identifier = (row.get(key, '') for key in ('Type', 'Target', 'Id'))
            namespace, _, kind = rel_type.rpartition('/')
            if row.get('TargetMode', 'Internal') != 'Internal' or namespace not in REL_NAMESPACES:
                continue
            if not target or not identifier or identifier in result:
                raise ValueError('Invalid part relationship')
            result[identifier] = (kind, target)
        return result

    def part(self, source, target):
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError('Only internal part paths are supported')
        base = posixpath.dirname(source)
        for form in (parsed.path, unquote(parsed.path, errors='strict')):
            if '\\' in form or '\0' in form:
                raise ValueError('Invalid part path')
            path = posixpath.normpath(form.lstrip('/') if form.startswith('/') else posixpath.join(base, form))
            if path not in ('.', '..') and not path.startswith('../') and path in self.names:
                return path
        raise ValueError('Missing related part')


def namespace(root, family, local):
    for prefix, path in ((TRANSITIONAL, family+'/2006/main'), (STRICT, family+'/main')):
        ns = '{'+prefix+path+'}'
        if root.tag == ns+local:
            return ns
    raise ValueError('Unexpected Office XML part')


def related(package, source, relationships, kind, *, optional=False):
    targets = [target for rel_kind, target in relationships.values() if rel_kind == kind]
    if optional and not targets:
        return None
    if len(targets) != 1:
        raise ValueError('Unexpected number of Office parts')
    return package.part(source, targets[0])


def referenced(package, source, relationships, entries, kind):
    for entry in entries:
        identifier = next((entry.get('{'+ns+'}id') for ns in REL_NAMESPACES if '{'+ns+'}id' in entry.attrib), '')
        relation, target = relationships.get(identifier, ('', ''))
        if relation == kind:
            yield package.xml(package.part(source, target))


def paragraphs(root, ns):
    text_tag = ns+'t'
    separators = {ns+'tab', ns+'br', ns+'cr'}
    for paragraph in root.iter(ns+'p'):
        yield ''.join((node.text or '') if node.tag == text_tag else ' '
                      for node in paragraph.iter() if node.tag == text_tag or node.tag in separators)


def word(root):
    ns = namespace(root, 'wordprocessingml', 'document')
    body = root.find(ns+'body')
    if body is None:
        raise ValueError('Missing Word body')
    yield from paragraphs(body, ns)


def rich_text(node, ns):
    return ''.join(text.text or '' for path in ('t', 'r/'+ns+'t') for text in node.findall(ns+path))


def spreadsheets(package, source, root):
    ns = namespace(root, 'spreadsheetml', 'workbook')
    relationships = package.relationships(source)
    shared_part = related(package, source, relationships, 'sharedStrings', optional=True)
    shared = []
    if shared_part is not None:
        table = package.xml(shared_part)
        strings_ns = namespace(table, 'spreadsheetml', 'sst')
        shared = [rich_text(item, strings_ns) for item in table.findall(strings_ns+'si')]
    for sheet in referenced(package, source, relationships, root.findall(ns+'sheets/'+ns+'sheet'), 'worksheet'):
        cells = namespace(sheet, 'spreadsheetml', 'worksheet')
        for cell in sheet.iter(cells+'c'):
            kind = cell.get('t', 'n')
            value = cell.findtext(cells+'v')
            if kind == 'inlineStr':
                inline = cell.find(cells+'is')
                if inline is not None:
                    yield rich_text(inline, cells)
            elif kind == 's' and value is not None:
                index = int(value)
                if not 0 <= index < len(shared):
                    raise ValueError('Invalid shared string reference')
                yield shared[index]
            elif kind in ('n', 'str', 'b', 'd', 'e') and value is not None:
                yield value


def slides(package, source, root):
    ns = namespace(root, 'presentationml', 'presentation')
    entries = root.findall(ns+'sldIdLst/'+ns+'sldId')
    for slide in referenced(package, source, package.relationships(source), entries, 'slide'):
        slide_ns = namespace(slide, 'presentationml', 'sld')
        drawing = ('{'+TRANSITIONAL+'drawingml/2006/main}' if TRANSITIONAL in slide_ns
                   else '{'+STRICT+'drawingml/main}')
        yield from paragraphs(slide, drawing)


def open_xml(archive, mode):
    package = Package(archive, '[Content_Types].xml')
    source = related(package, '', package.relationships(''), 'officeDocument')
    root = package.xml(source)
    if mode == 'docx':
        return word(root)
    if mode == 'xlsx':
        return spreadsheets(package, source, root)
    return slides(package, source, root)


def extract(data, mode, max_text):
    try:
        with ZipFile(BytesIO(data)) as archive:
            if mode in ('odt', 'ods', 'odp'):
                from opendocument_search_extract import paragraphs
                spans = paragraphs(Package(archive, 'mimetype'), mode)
            else:
                spans = open_xml(archive, mode)
            body = bytearray()
            for text in spans:
                if not text:
                    continue
                chunk = text.encode('utf-8')
                if len(body)+len(chunk)+1 > max_text:
                    raise OfficeLimit('Extracted text limit')
                body.extend(chunk)
                body.extend(b'\n')
            return body, False
    except OfficeLimit:
        return b'', True
    except (BadZipFile, expat.ExpatError, KeyError, RuntimeError, ValueError):
        return b'', False
