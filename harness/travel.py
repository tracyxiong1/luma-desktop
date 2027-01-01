"""Compare sampled page offsets with delivered wheel deltas outside the scoring path."""
import hashlib
from itertools import groupby, pairwise
import json
import math
from pathlib import Path

from .evaluate import PEERS


def finite_numbers(values):
    try:
        return isinstance(values, list) and all(type(v) in (int, float) and math.isfinite(v) for v in values)
    except OverflowError:
        return False


def samples(path, width):
    if not path.is_file() or path.is_symlink():
        raise ValueError('missing page samples')
    raw = path.read_bytes()
    points = json.loads(raw)
    if (not isinstance(points, list) or not points
            or not all(finite_numbers(p) and len(p) == width and type(p[0]) is int for p in points)
            or any(b[0] < a[0] for a, b in pairwise(points))):
        raise ValueError('invalid page samples')
    return points, hashlib.sha256(raw).hexdigest()


def positions(directory, key, row):
    points, digest = samples(directory / f'{key}-positions.json', 2)
    wheel, wheel_digest = samples(directory / f'{key}-wheel.json', 3)
    offsets = [y for _, y in points]
    if (not finite_numbers([row.get('span'), row.get('offset')])
            or len(offsets) != row.get('scroll_events') or max(offsets) - min(offsets) != row.get('span')
            or offsets[-1] - offsets[0] != row.get('offset')):
        return None
    # Two trials can share the same sample count, span and final position.
    # The initial offset is recorded before dispatch. Only bound the motion.
    if row.get('onset') and row.get('idle'):
        start = row['onset']['epoch_ms']
        stop = row['idle'][0]['epoch_ms']
        if (not start <= wheel[0][0] <= wheel[-1][0] <= stop or points[-1][0] > stop
                or any(t < start and y != offsets[0] for t, y in points)):
            return None
    # Match the per-direction ranges saved by the probe before regrouping.
    deltas = [v for _, _, v in wheel]
    if (any(mode != 0 for _, mode, _ in wheel) or
            row.get('page_wheel') != dict(count=len(wheel), total=sum(deltas), distance=sum(map(abs, deltas)))):
        return None
    groups = [list(g) for _, g in groupby((e for e in wheel if e[2]), key=lambda e: e[2] > 0)]
    if [sum(v for _, _, v in group) for group in groups] != row['wheel_segments']:
        return None
    excursions = []
    for i, group in enumerate(groups):
        start = group[0][0]
        end = groups[i+1][0][0] if i+1 < len(groups) else math.inf
        changes = [y - offsets[0] for t, y in points if start <= t < end]
        excursions.append(dict(delta=row['wheel_segments'][i], events=len(group),
                               min_px=min(changes, default=None), max_px=max(changes, default=None)))
    if excursions != row.get('excursions'):
        return None
    # The last position for a direction can arrive after the next wheel
    # event. Find turns in the positions themselves, ignoring stationary samples.
    deltas = (b - a for a, b in pairwise(offsets) if a != b)
    legs = [sum(group) for _, group in groupby(deltas, key=lambda delta: delta > 0)]
    return dict(positions=legs, sha256=digest, wheel_sha256=wheel_digest)


def pane_stability(setup):
    if not isinstance(setup, dict):
        return None
    initial, changes, extra = (setup.get(k) for k in ('initial_changes', 'changes', 'extra_ms'))
    # The first observed interval consumes at least 250 ms of the one-second limit.
    if (type(initial) is int and type(changes) is int and 0 <= initial <= changes
            and finite_numbers([extra]) and 0 <= extra < 750
            and (initial > 0 or changes == extra == 0)):
        return dict(initial_changes=initial, changes=changes, extra_ms=extra)
    return None


def record_travel(report):
    """Only read local probe files on collection or explicit offline replay."""
    if report.get('scenario') != 'pair' or report.get('fixed_travel') is not True:
        return
    report.pop('page_travel', None)
    source = Path(report['source'])
    try:
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != report.get('sha256'):
            return
        data = json.loads(raw)
    except (OSError, ValueError):
        return
    peer = next((key for key, name in PEERS.items() if name == report.get('peer')), None)
    if not peer:
        return
    observed = {}
    for key, name in [('luma', 'Luma'), (peer, PEERS[peer])]:
        row = data.get(key)
        wheel = row.get('wheel_segments') if isinstance(row, dict) else None
        if not wheel or not finite_numbers(wheel):
            continue
        try:
            trace = positions(source.parent, key, row)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            trace = None
        observed[name] = dict(wheel=wheel, **(trace or dict(positions=None)))
        if setup := pane_stability(row.get('pane_stability')):
            observed[name]['pane_stability'] = setup
    if observed:
        report['page_travel'] = observed
