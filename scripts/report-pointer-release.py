#!/usr/bin/env python3
"""Replay short and held releases separately from the official press budget."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
from statistics import median


MATRIX = runpy.run_path(str(Path(__file__).with_name('report-software-matrix.py')))
M4 = MATRIX['M4']


def summarize_release(case):
    if case['remote_pointer_redraw_enabled'] is not True:
        raise ValueError('Expected release redraw requests to be enabled')
    samples = case['samples']
    upper = [s['dom_to_browser_window_ms'][1] for s in samples]
    times = sorted(upper)
    if len(times) != 100:
        raise ValueError('Expected 100 measured releases')
    summary = dict(count=len(times), min_ms=times[0], p50_ms=times[49], p95_ms=times[94],
                   p99_ms=times[98], max_ms=times[-1], mean_ms=sum(times) / len(times),
                   percentile_method='nearest rank')
    if summary != case['summary']:
        raise ValueError('Release summary differs from observed pixels')
    return dict(summary=summary, above120=sum(t > 120 for t in upper),
                redraw=case['remote_pointer_redraw_requests'],
                median_hold=median(s['browser_hold_ms'] for s in samples),
                median_to_qt=median(s['dom_to_qt_pointer_ms'][1] for s in samples),
                median_to_swap=median(s['qt_pointer_to_swap_ms'] for s in samples)), upper


def browser_info(run):
    sha = run['viewer_browser']['sha256']
    if not MATRIX['valid_digest'](sha) or not run['browser']:
        raise ValueError('Missing viewer identity')
    return dict(browser=run['browser'], executable_sha256=sha)


def replay(root):
    directory = root / 'm4'
    report = json.loads((directory / 'result.json').read_bytes())
    if report['sealed_after_run'] is not True:
        raise ValueError('Missing M4 release seal')
    MATRIX['replay_clicks'](directory, report)
    bundle = report['bundle']
    browsers = {}
    sources = None
    for record in report['latency']:
        data = (directory / record['case'] / 'result.json').read_bytes()
        if hashlib.sha256(data).hexdigest() != record['report_sha256']:
            raise ValueError('M4 report changed during replay')
        run = json.loads(data)
        family = record['browser']
        info = browser_info(run)
        if browsers.setdefault(family, info) != info:
            raise ValueError(f'Inconsistent {family} binaries')
        if sources is None:
            sources = run['source_sha256']
        if (run['source_sha256'] != sources or sources['scripts/measure-latency.py'] != record['verifier_sha256']
                or not all(MATRIX['valid_digest'](value) for value in sources.values())):
            raise ValueError('Inconsistent M4 measurement sources')

    runs = []
    for hold, order in ((128, ('chromium', 'firefox')), (0, ('firefox', 'chromium'))):
        for family in order:
            path = Path(f'held-{hold}') / family / 'result.json'
            data = (root / path).read_bytes()
            run = json.loads(data)
            valid, _ = M4['pointer_result'](run, bundle, 0, family, 'hd', hold_ms=hold)
            if not valid or browser_info(run) != browsers[family] or run['source_sha256'] != sources:
                raise ValueError(f'{path} does not match the M4 measurement setup')
            fields, upper = summarize_release(run['cases'][0])
            runs.append(dict(sha256=hashlib.sha256(data).hexdigest(), version=bundle['commit'],
                             requested_hold_ms=hold, **fields, family=family, file=str(path), upper_ms=upper))
    return dict(runs=runs, browsers=browsers, payload=bundle['payload']['sha256'], source_sha256=sources)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='release directory with m4/, held-0/ and held-128/')
    try:
        print(json.dumps(replay(parser.parse_args().root), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        parser.error(str(error))
