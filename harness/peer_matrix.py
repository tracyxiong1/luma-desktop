"""One ordered, resumable run of the local desktop comparisons."""
import json
import sys

from . import checkpoint
from .evaluate import status
from .ranking import print_ranks, rank_documents, rankable
from .report import publish, read_baseline

# Each group is also a standalone bench invocation. Never pool measurements
# from different viewers, wheel units, input clocks or background policies.
GROUPS = (
    ('x11-paced', 'peers --kasm --scroll-clock paced --repeat 8'),
    ('wayland', 'wayvnc --scroll-clock paced --repeat 8'),
    ('wayland-idle', 'wayvnc --scroll-clock paced --peer-resources'),
    ('wayland-low', 'wayvnc --scroll-clock paced --novnc-quality 0 --repeat 8'),
    ('x11-lines', 'peers --repeat 4'),
    ('xfce-paced', 'peers --kasm --peer-resources --scroll-clock paced'),
    ('xfce-paced-background', 'peers --kasm --peer-resources --guest-background --scroll-clock paced'),
    ('x11-frames', 'peers --kasm --repeat 8'),
    ('xfce-frames', 'peers --kasm --peer-resources'),
    ('xfce-frames-background', 'peers --kasm --peer-resources --guest-background'),
    ('wayland-background', 'wayvnc --scroll-clock paced --peer-resources --guest-background'),
)


class PeerMatrix:
    def __init__(self, parser, make_plan):
        self.plan = []
        self.groups = []
        self.finished = []
        self.evidence = []
        for i, (name, command) in enumerate(GROUPS, 1):
            args = parser.parse_args(command.split())
            start = len(self.plan)
            self.plan.extend(make_plan(parser, args))
            self.groups.append((f'{i:02}-{name}', command, args.scenario, start, len(self.plan)))

    def preview(self):
        for name, command, _, start, end in self.groups:
            print(f'./luma bench {command}  # {name}, {end - start} pairs')

    def update(self, output, started, reports, host):
        # On resume, regenerate earlier groups from checked exit receipts and
        # measurements. An interrupted export must not rerun a completed probe.
        for name, _, scenario, start, end in self.groups[len(self.finished):]:
            if len(reports) <= start:
                break
            folder = output / name
            if folder.is_symlink():
                raise ValueError('unexpected comparison directory')
            folder.mkdir(mode=0o700, exist_ok=True)
            rows = reports[start:end]
            doc = publish(folder, started, rows, host, selection=scenario, planned=end - start)
            if not doc['complete']:
                break
            codes = {status(row) for row in rows} | {doc['leaderboard']['code']}
            code = 1 if 1 in codes else max(codes)
            self.finished.append(dict(name=name, pairs=len(rows), code=code))
            self.evidence.append((checkpoint.digest(doc), rankable(doc, doc['leaderboard'])))
            print(f'{name} · exit {code} · {folder / "index.html"}', file=sys.stderr, flush=True)

    def documents(self, output):
        for group, (digest, usable) in zip(self.finished, self.evidence, strict=True):
            path = output / group['name'] / 'report.json'
            # A rejected timer trace may fail strict baseline validation. Keep
            # its original group number and failure, but never score that run.
            doc = read_baseline(path) if usable else json.loads(path.read_bytes())
            if checkpoint.digest(doc) != digest:
                raise ValueError('comparison report changed before ranking')
            yield doc

    def finish(self, output):
        if len(self.finished) != len(self.groups):
            raise ValueError('incomplete comparison matrix')
        codes = {group['code'] for group in self.finished}
        summary = dict(schema=1, groups=self.finished, rank=None)
        try:
            summary['rank'] = rank_documents(self.documents(output))
        except ValueError as error:
            # Incompatible builds or repeated samples invalidate the overall
            # ranking. An existing failed group still takes precedence.
            summary['error'] = str(error)
            codes.add(2)
        else:
            if summary['rank']['excluded']:
                codes.add(2)
        code = 1 if 1 in codes else max(codes)
        path = output / 'matrix.json'
        checkpoint.write(path, dict(summary, code=code))
        if summary['rank'] is not None:
            print_ranks(summary['rank'])
        else:
            print('Cannot rank comparison groups:', summary['error'], file=sys.stderr)
        print('matrix', ('PASS', 'FAIL', 'INCONCLUSIVE')[code])
        print(path, flush=True)
        return code
