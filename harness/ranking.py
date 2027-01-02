"""Summarize independent peer runs without pooling measurements or changing their gates."""
from .criteria import complete_probe, leaderboard, release_evidence, repeated_result
from .report import read_baseline


def rankable(document, board):
    if not board['checks'] or board['missing']:
        return False
    # A genuine slow measurement must count against us. Ignore only timing
    # flags for evidence checks, never for computing the goals or ranks.
    reports = [dict(r, issues=[]) if r['issues'] == r.get('timing_issues') else r
               for r in document['reports']]
    if release_evidence(dict(document, reports=reports)):
        return False
    return all(complete_probe(r) for r in reports)


def rank(paths):
    """Report numbers are one-based positions in the supplied list."""
    return rank_documents(read_baseline(path) for path in paths)


def rank_documents(documents):
    """Combine prepared reports, keeping rejected groups in their original positions."""
    ranked, excluded, metrics = [], [], {}
    identities, seen = {}, set()

    def match(key, value):
        if identities.setdefault(key, value) != value:
            raise ValueError('use one build, benchmark environment and set of peer versions')

    for index, doc in enumerate(documents, 1):
        if doc.get('selection') not in ('peers', 'wayvnc'):
            raise ValueError('rank expects peers or wayvnc benchmark reports')
        reports = doc['reports']
        fields = {'sha256': str, 'packages': dict, 'peer_desktop': str}
        if any(r.get(key) is not None and not isinstance(r[key], kind)
               for r in reports for key, kind in fields.items()):
            raise ValueError('invalid peer report metadata')
        hashes = {r['sha256'] for r in reports if r.get('sha256')}
        if repeated_result(reports) or seen.intersection(hashes):
            raise ValueError('duplicate raw measurement across peer trials')
        seen.update(hashes)
        board = leaderboard(doc)
        if not rankable(doc, board):
            excluded.append(index)
            continue
        match('environment', doc['environment'])
        for report in reports:
            for field in ('checkout_before', 'runtime_sha256', 'core', 'browser', 'guest_browser',
                          'verifier_sha256', 'shell_qml_seeded'):
                match(field, report.get(field))
            match(('fixtures', doc['selection']), report['fixtures_sha256'])
            match(('packages', report['probe'], report.get('peer_desktop')), report['packages'])
            # Xfce adds desktop packages. Shared packages such as noVNC
            # must still agree across desktops and comparison endpoints.
            for name, version in report['packages'].items():
                match(('package', name), version)
        ranked.append(index)
        for item in board['checks'] + board['resources']:
            key, stat = item['key'], item.get('stat', 'mean')
            row = metrics.setdefault((key, stat), dict(
                key=key, stat=stat, unit=item['unit'], groups=0, leading=0,
                tied=0, behind=0, met=0, worst=None))
            best, value = min(item['peers'].values()), item['value']
            margin = best - value
            row['groups'] += 1
            row['leading' if margin > 0 else 'behind' if margin < 0 else 'tied'] += 1
            row['met'] += item.get('passed', value <= best)
            if row['worst'] is None or margin < row['worst']['margin']:
                peers = sorted(name for name, v in item['peers'].items() if v == best)
                row['worst'] = dict(run=index, value=value, best=best, peers=peers, margin=margin)
    return dict(schema=1, ranked=ranked, excluded=excluded, metrics=list(metrics.values()))


def print_ranks(result):
    valid = len(result['ranked'])
    print(f"Ranked {valid}/{valid + len(result['excluded'])} reports. Lower is better.")
    if result['excluded']:
        print('Excluded (insufficient evidence or functional failure)', *result['excluded'])
    print('Metric          Stat       Lead/total  Tied  Behind  Met/total  Smallest margin (best peer minus Luma)')
    for row in result['metrics']:
        worst = row['worst']
        lead = f"{row['leading']}/{row['groups']}"
        met = f"{row['met']}/{row['groups']}"
        print(f"{row['key']:<15} {row['stat']:<10} {lead:>10} {row['tied']:>5} {row['behind']:>7} {met:>10}  "
              f"{worst['margin']:+.4g} {row['unit']}  #{worst['run']} "
              f"{', '.join(worst['peers'])} {worst['best']:.5g} vs Luma {worst['value']:.5g}")
    print('Met uses interaction targets or the best observed idle value. Use bench or gate for release checks.')
