#!/usr/bin/env python3
"""Exercise advanced desktop features in isolated software sessions on one sealed release."""

import argparse
from pathlib import Path

from software_matrix import run_matrix


def case_lanes():
    lanes = []
    for feature, flags in (
        ('grouped-work', ('--overflow',)),
        ('widget-manager', ('--compact',)),
        ('sdr-color', ()),
        ('context-assistant', ()),
        ('screen-text', ()),
        ('automation', ('--history',)),
        ('continuity', ()),
        ('usage-time', ('--launch-limits',)),
    ):
        lanes.append([(f'{mode}-{feature}', f'verify-{feature}.py', (*options, *flags))
                      for mode, options in (('native', ()), ('rfb', ('--remote-input',)))])
    lanes.append([('rfb-touch', 'verify-remote-touch.py', ()),
                  ('widget-lifecycle', 'verify-widget-manager.py', ()),
                  ('assistant-capture', 'verify-context-assistant.py', ('--with-capture',))])
    return lanes


def main():
    lanes = case_lanes()
    names = [case[0] for lane in lanes for case in lane]
    parser = argparse.ArgumentParser(description=__doc__, epilog='Available checks: ' + ', '.join(names))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--jobs', type=int, default=3)
    parser.add_argument('--case', action='append', choices=names, metavar='NAME')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    return run_matrix('M5', __file__, parser, args, lanes)


if __name__ == '__main__':
    raise SystemExit(main())
