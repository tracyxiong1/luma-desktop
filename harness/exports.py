"""Flat local tables from the exact same aggregates as the HTML report."""
import csv
from io import StringIO


def spreadsheet(value):
    # A label from a replayed local file is text, even in spreadsheet software.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def table(document, columns, rows):
    common = ('started_utc', 'selection', 'baseline_utc')
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow((*common, *columns))
    for row in rows:
        writer.writerow([*(spreadsheet(document.get(k)) for k in common),
                         *(spreadsheet(row.get(k)) for k in columns)])
    # Excel detects UTF-8 reliably with a BOM. publish() supplies the last newline.
    return '\ufeff' + output.getvalue().removesuffix('\n')


def csv_exports(document):
    if not document['complete'] or not document['summary']:
        return {}
    gate = document.get('gate', {})
    board = document.get('leaderboard', {})
    metrics = ('scenario', 'key', 'scope', 'unit', 'stat', 'value', 'runs', 'n', 'p50', 'p95', 'p99',
               'maximum', 'count', 'total', 'baseline', 'delta', 'delta_pct', 'limit', 'regression',
               'reference_only', 'gate_code', 'peer_code')
    rows = (dict(r, gate_code=gate.get('code'), peer_code=board.get('code')) for r in document['summary'])
    files = {'metrics.csv': table(document, metrics, rows)}
    targets = [dict(r, kind='ci', code=gate['code']) for r in gate.get('checks', ())]
    for kind, items in [('peer', board.get('checks', ())), ('resource', board.get('resources', ()))]:
        for row in items:
            best = min(row['peers'].values())
            # Keep ties and keep descriptive footprint gaps outside release checks.
            names = [name for name, value in row['peers'].items() if value == best]
            targets.append(dict(row, kind=kind, stat=row.get('stat', 'mean'),
                                best=best, best_peers=' / '.join(names),
                                code=board['code'] if kind == 'peer' else None))
    if targets:
        fields = ('kind', 'probe', 'key', 'scope', 'unit', 'stat', 'n', 'value', 'limit',
                  'best', 'best_peers', 'gap', 'passed', 'code')
        files['targets.csv'] = table(document, fields, targets)
    return files
