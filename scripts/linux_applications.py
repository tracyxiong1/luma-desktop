"""Linux application expectations, available before installing any GUI dependencies."""
import csv
from pathlib import Path
import re

EDITORS = ('mousepad', 'featherpad', 'code', 'gedit', 'gnome-text-editor', 'geany', 'kate', 'xfwrite')
MANIFEST = Path(__file__).resolve().parents[1] / 'tests/fixtures/linux-windows.csv'


def entries(path=MANIFEST):
    applications = {}
    with path.open(encoding='utf-8', newline='') as file:
        table = csv.DictReader(file)
        if table.fieldnames != ['id', 'package', 'backend', 'app_id', 'minimize', 'fill', 'close']:
            raise ValueError('unexpected window test columns')
        for row in table:
            name = row['id']
            if (None in row or None in row.values() or name in applications or
                    not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,69}', name) or
                    not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*', row['package']) or
                    (not row['app_id'] and name != 'google-chrome') or
                    row['backend'] not in ('wayland', 'x11') or
                    any(row[k] not in ('0', '1') for k in ('minimize', 'fill', 'close'))):
                raise ValueError(f'invalid window manifest line {table.line_num}')
            checks = dict.fromkeys(('launcher', 'initial_focus', 'active', 'dock', 'in_view'), True)
            if name == 'geeqie':
                checks['handoff'] = True
            if row['minimize'] == '1':
                checks.update(minimize=True, resume=True)
            if row['fill'] == '1':
                checks.update(fill=True, restore=True)
            if row['close'] == '1':
                checks['close'] = True
            applications[name] = dict(id=name, package=row['package'], backend=row['backend'], window_app_id=row['app_id'], checks=checks)
    if not applications:
        raise ValueError('empty window manifest')
    return applications
