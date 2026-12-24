#!/usr/bin/env python3
"""Compare first component loads in two releases with identical application QML."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile

PROBE = """
import json, sys, time
from pathlib import Path
from PySide6.QtCore import QUrl, qVersion
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlEngine, QQmlComponent
source = Path(sys.argv[1]).resolve()
app = QGuiApplication([])
engine = QQmlEngine()
url = QUrl.fromLocalFile(str(source))
start = time.perf_counter_ns()
component = QQmlComponent(engine, url)
elapsed = time.perf_counter_ns() - start
if not component.isReady():
    raise RuntimeError(component.errorString())
mapped = str(source.with_suffix('.qmlc')) in Path('/proc/self/maps').read_text()
print(json.dumps(dict(qt=qVersion(), elapsed_ms=elapsed / 1e6, mapped=mapped)))
"""


def sample(root, name):
    with tempfile.TemporaryDirectory() as cache:
        env = dict(os.environ, XDG_CACHE_HOME=cache, QML_DISK_CACHE_PATH=cache,
                   QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
        return json.loads(subprocess.check_output(
            [root/'.local/venv/bin/python', '-IB', '-c', PROBE, name], cwd=root, env=env))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--pairs', type=int, default=7)
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error('at least one pair is required')
    roots = [path.resolve(strict=True) for path in (args.before, args.after)]
    report = dict(roots=list(map(str, roots)), components={})
    names = []
    for directory in ('screen_text', 'portal', 'continuity', 'ui/Luma'):
        sources = [{p.relative_to(root): p.read_bytes() for p in (root/directory).glob('*.qml')} for root in roots]
        if not sources[0] or sources[0] != sources[1]:
            raise ValueError('Different or missing QML sources in '+directory)
        if directory != 'ui/Luma':
            names.extend(sorted(sources[0]))
    for name in names:
        groups = [[], []]
        for index in range(args.pairs):
            for side in (index % 2, 1 - index % 2):
                result = sample(roots[side], name)
                if result['mapped'] != bool(side) or report.setdefault('qt', result['qt']) != result['qt']:
                    raise ValueError(f'Incomparable runtime or cache state for {name}: {result}')
                groups[side].append(result['elapsed_ms'])
        report['components'][str(name)] = dict(samples_ms=groups, median_ms=list(map(statistics.median, groups)))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
