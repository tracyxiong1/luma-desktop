"""Keep process completion, sample quality and observed problems independent."""
import hashlib
import json
import math
from pathlib import Path
from statistics import median

# Diagnostic threshold already counted by verify-preview-recovery.py.
STALL_MS = 150
METRICS = ('first_ms', 'motion_p95_ms', 'longest_during_scroll_ms')


def number(row, key):
    value = row[key] if isinstance(row, list) else row.get(key)
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError(f'invalid or missing {key}')
    return value


def grid(data, report):
    rows = data.get('hd_grid')
    if not isinstance(rows, list) or not rows:
        raise ValueError('missing HD scroll samples')
    if data.get('vary_link') is not True:
        raise ValueError('expected vary-link recovery run')
    if number(data, 'sockets') != 1:
        report['issues'].append('expected one continuous connection')
    rates = set()
    for i, row in enumerate(rows, 1):
        rate = number(row, 'bps')
        rates.add(rate)
        label = f'HD #{i} · {rate / 1e6:g} Mbps'
        animation = row.get('animation')
        if not animation:
            report['missing'].append(f'{label} lacks independent sampling')
            continue
        if number(animation, 'changes') < 2:
            report['missing'].append(f'{label} has too few changes')
            continue
        first = number(row['rgb'], 'first_ms')
        p95 = number(animation, 'p95_ms')
        gap = number(animation, 'max_gap_ms')
        if not 0 < p95 <= gap:
            raise ValueError('invalid animation timing')
        typical = number(animation, 'median_ms') if 'median_ms' in animation else None
        if typical is not None and typical > p95:
            raise ValueError("invalid animation median")
        report['samples'].append([label, first, p95, gap, typical, animation['changes']])
        if gap > STALL_MS:
            report['issues'].append(f'{label} canvas gap {gap} ms > {STALL_MS} ms')
    if not {30_000_000, 1_500_000, 4_000_000} <= rates:
        report['missing'].append('incomplete 30/1.5/4 Mbps cycle')


def pair(data, report):
    luma, tiger = data['luma'], data['tiger']
    for name, row in [('Luma', luma), ('TigerVNC', tiger)]:
        if number(row, 'inputs') != 120 or number(row, 'changes') <= 5:
            raise ValueError(f'{name} insufficient input or visible changes')
        first, p95, gap = (number(row, key) for key in METRICS)
        if not 0 < p95 <= gap:
            raise ValueError(f'{name} invalid motion timing')
        typical = None
        if 'gaps' in row:
            gaps = row['gaps']
            if not isinstance(gaps, list) or len(gaps) != row['changes'] or gaps[0] != first:
                raise ValueError(f'{name} inconsistent gap samples')
            # The first interval is input-to-first-change, not ongoing motion.
            typical = median(number(gaps, i) for i in range(1, len(gaps)))
            if typical > p95:
                raise ValueError(f"{name} inconsistent motion median")
        report['samples'].append([name, first, p95, gap, typical, row['changes']])
    for key in ('scale', 'wheel_unit', 'page_dpr', 'cards', 'sidebar_px', 'from_dock'):
        if luma.get(key) != tiger.get(key):
            raise ValueError(f'mismatched {key}')
    if not all(luma.get(k) for k in ('scale', 'wheel_unit', 'page_dpr', 'cards')):
        raise ValueError('expected browser card scroll measurements')
    span = number(tiger, 'span')
    if span <= 0 or abs(number(luma, 'span') - span) > .05 * span:
        raise ValueError('scroll ranges differ')
    target = 14400 if 'feed_repaint_diff' in luma else 0
    if any(type(row.get('offset')) not in (float, int) or
           not abs(row['offset'] - target) <= 1 for row in (luma, tiger)):
        raise ValueError('incomplete or mismatched scroll distance')
    if number(luma, 'feed_repaint_diff' if target else 'rgbDiff'):
        report['issues'].append('Luma final pixels differ')
    for key in METRICS:
        if luma[key] > tiger[key]:
            report['issues'].append(f'{key} exceeds TigerVNC by {luma[key] - tiger[key]:g} ms')
    if luma['longest_during_scroll_ms'] > STALL_MS:
        report['issues'].append(f'Luma scroll gap > {STALL_MS} ms')


def evaluate(path, exit_code=None, expected=None):
    path = Path(path)
    if path.is_dir():
        path /= 'result.json'
    report = dict(source=str(path), scenario=expected, execution='unknown', exit_code=exit_code,
                  samples=[], issues=[], missing=[])
    if exit_code is not None:
        report['execution'] = 'passed' if exit_code == 0 else 'failed'
    try:
        raw = path.read_bytes()
        report['sha256'] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('expected JSON object')
        if data.get('passed') is False:
            report['execution'] = 'failed'
        kind = 'grid' if 'hd_grid' in data else 'pair' if 'tiger' in data else None
        if not kind or expected and kind != expected:
            raise ValueError('unsupported or incomplete result')
        report['scenario'] = kind
        if kind == 'grid':
            if data.get('passed') is True and exit_code is None:
                report['execution'] = 'passed'
            elif data.get('passed') is not True:
                report['missing'].append('recovery did not finish successfully')
            report['core'] = data.get('core')
            grid(data, report)
        else:
            # The pair verifier writes both rows BEFORE its final assertions.
            pair(data, report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        report['missing'].append(str(exc))
    return report


def status(report):
    if report['execution'] == 'failed' or report['issues']:
        return 1
    if report['execution'] == 'unknown' or report['missing']:
        return 2
    return 0
