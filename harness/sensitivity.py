"""How much do whole paired runs influence the measured lead?"""
import random
from statistics import mean, median, quantiles

from .criteria import PEER_RULES
from .metrics import percentile


def _statistic(trials, side, key, stat):
    values = [value for trial in trials for value in trial[side][key]]
    if stat == 'p95':
        return percentile(sorted(values), 95)
    return {'median': median, 'mean': mean, 'maximum': max}[stat](values)


def _margin(groups, key, stat, factor, ceiling):
    luma = max(_statistic(group, 0, key, stat) for group in groups)
    peer = min(_statistic(group, 1, key, stat) for group in groups)
    return min(peer * factor, ceiling or float('inf')) - luma


def paired_sensitivity(reports, board, *, repetitions=2000):
    """Resample pairs, preserving the number of trials in each measurement order."""
    if board['missing'] or not board['checks'] or any(r['issues'] or r['missing'] for r in reports):
        return None
    peers = list(board['checks'][0]['peers'])
    rounds = len(reports) // len(peers)
    if rounds < 8:
        return None
    pairs = {peer: ([], []) for peer in peers}
    for report in reports:
        peer = report['peer']
        trial = [{m['key']: m['values'] for m in report['metrics']
                  if 'values' in m and m['scope'] == f'{peer} · {side}'} for side in ('Luma', peer)]
        pairs[peer][report['luma_order'] - 1].append(trial)

    # A slow trial can affect both endpoints and multiple metrics. Draw once
    # per pair and score all seven rules against the same set of trials.
    seed = 20261229
    rng = random.Random(seed)
    margins = []
    for _ in range(repetitions):
        groups = [rng.choices(a, k=len(a)) + rng.choices(b, k=len(b)) for a, b in pairs.values()]
        margins.append([_margin(groups, *rule) for rule in PEER_RULES])
    items = []
    for values, check in zip(zip(*margins), board['checks'], strict=True):
        low, high = quantiles(values, n=40, method='inclusive')[::38]
        items.append(dict(key=check['key'], stat=check['stat'], unit=check['unit'],
                          margin=check['limit'] - check['value'], low=low, high=high,
                          pass_rate=sum(v >= 0 for v in values) / repetitions))
    return dict(n_per_peer=rounds, reps=repetitions, seed=seed, items=items,
                all_rate=sum(min(row) >= 0 for row in margins) / repetitions)
