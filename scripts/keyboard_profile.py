"""Read and validate a private profile's startup keyboard layout."""
import ctypes as C
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

from profile_record import read_private_json, write_private_json


NAME = 'keyboard-layout.json'
KEYBOARD_NAME = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_+-]{0,31}')
CATALOG = Path('/usr/share/X11/xkb/rules/evdev.xml')


class RuleNames(C.Structure):
    _fields_ = [(name, C.c_char_p) for name in ('rules', 'model', 'layout', 'variant', 'options')]


def valid_names(layout, variant):
    return (isinstance(layout, str) and isinstance(variant, str)
            and (bool(KEYBOARD_NAME.fullmatch(layout)) if layout else not variant)
            and (not variant or bool(KEYBOARD_NAME.fullmatch(variant))))


def validate(layout, variant):
    if not valid_names(layout, variant):
        raise ValueError('Invalid keyboard layout or variant')
    if not layout:
        return
    xkb = C.CDLL('libxkbcommon.so.0')
    xkb.xkb_context_new.argtypes = [C.c_int]
    xkb.xkb_context_new.restype = C.c_void_p
    xkb.xkb_context_unref.argtypes = [C.c_void_p]
    xkb.xkb_context_unref.restype = None
    xkb.xkb_keymap_new_from_names.argtypes = [C.c_void_p, C.POINTER(RuleNames), C.c_int]
    xkb.xkb_keymap_new_from_names.restype = C.c_void_p
    xkb.xkb_keymap_unref.argtypes = [C.c_void_p]
    xkb.xkb_keymap_unref.restype = None
    context = xkb.xkb_context_new(0)
    if context is None:
        raise ValueError('Could not open XKB')
    names = RuleNames(b'evdev', b'pc105', layout.encode('ascii'), variant.encode('ascii'), b'')
    try:
        keymap = xkb.xkb_keymap_new_from_names(context, C.byref(names), 0)
        if keymap is None:
            raise ValueError('Keyboard layout is unavailable')
        xkb.xkb_keymap_unref(keymap)
    finally:
        xkb.xkb_context_unref(context)


def load(path):
    try:
        record = read_private_json(path, 1024)
    except FileNotFoundError:
        return '', ''
    if (not isinstance(record, dict) or set(record) != {'version', 'layout', 'variant'}
            or type(record['version']) is not int or record['version'] != 1):
        raise ValueError('Unsupported keyboard layout record')
    layout, variant = record['layout'], record['variant']
    validate(layout, variant)
    return layout, variant


def catalog():
    with CATALOG.open('rb') as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError('The XKB layout catalog is too large')

    def entry(node):
        return node.findtext('configItem/name', ''), node.findtext('configItem/description', '')

    result = {}
    for node in ET.fromstring(data).findall('layoutList/layout'):
        name, description = entry(node)
        if not name or not valid_names(name, '') or not description:
            continue
        variants = {}
        for item in node.findall('variantList/variant'):
            variant, label = entry(item)
            if variant and valid_names(name, variant) and label:
                variants[variant] = label
        result[name] = dict(value=name, label=description, variants=[
            dict(value=value, label=label) for value, label in
            sorted(variants.items(), key=lambda pair: pair[1].casefold())
        ])
    if not result:
        raise ValueError('No XKB layouts are available')
    return sorted(result.values(), key=lambda item: item['label'].casefold())


def main(args):
    if len(args) == 2 and args[0] == 'read':
        layouts = catalog()
        invalid = False
        layout, variant = '', ''
        if args[1]:
            try:
                layout, variant = load(Path(args[1]))
            except (OSError, ValueError):
                invalid = True
        print(json.dumps(dict(layouts=layouts, layout=layout, variant=variant, invalid=invalid)))
    elif len(args) == 4 and args[0] == 'save':
        path, layout, variant = Path(args[1]), args[2], args[3]
        validate(layout, variant)
        write_private_json(path, dict(version=1, layout=layout, variant=variant))
    else:
        raise SystemExit('Expected read PROFILE or save PROFILE LAYOUT VARIANT')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, ET.ParseError) as error:
        raise SystemExit(str(error)) from None
