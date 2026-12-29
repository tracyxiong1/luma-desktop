#!/usr/bin/env python3
"""Measure a real Notes to Mousepad workflow with a CPU-limited Luma desktop."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
from statistics import median
import tempfile
import time

from validation import wait
from validation_apps import ROOT, desktop, executable, foreground, launch

NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
RESOURCES = runpy.run_path(str(ROOT/'scripts/measure-idle-resources.py'))
METRICS = ('notes_launch_ms', 'notes_key_ms', 'mousepad_launch_ms', 'mousepad_edit_save_ms',
           'desktop_pss_kib', 'editors_pss_kib')


def elapsed(start):
    return round((time.monotonic_ns() - start) / 1e6, 2)


def launch_time(desk, desktop_id):
    # Start at the Enter that confirms the exact entry, excluding search typing.
    last = json.loads((desk.run/'launcher-input.jsonl').read_text().splitlines()[-1])
    assert last['phase'] == 'before_enter' and last['selected'] == desktop_id
    return elapsed(last['monotonic_ns'])


def receipt(check):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.005)
    raise AssertionError('The focused application did not acknowledge the exact edit')


def sample(base, cpus, scale, mousepad):
    with desktop(base, scale=scale, cpus=cpus, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (desk, page):
        core = [desk.session[name+'_pid'] for name in ('session', 'shell', 'compositor')]
        notes = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
        wait(lambda: NOTES['diagnostic'](desk.run, notes)[1].get('focused'), 'Notes focus')
        row = dict(notes_launch_ms=launch_time(desk, NOTES['DESKTOP']))
        start = time.monotonic_ns()
        page.keyboard.press('h')
        digest = NOTES['digest']('h')
        receipt(lambda: NOTES['diagnostic'](desk.run, notes)[1].get('note', {}).get('text_sha256') == digest)
        row['notes_key_ms'] = elapsed(start)
        page.keyboard.type('uman', delay=35)
        NOTES['note_state'](desk.run, notes, 'human', dirty=True)

        doc = base/'home'/'edit.txt'
        doc.write_text('original\n')
        launch(desk, [mousepad, doc])
        editor = wait(lambda: foreground(desk, lambda w: doc.name in w['title']), 'focused Mousepad buffer')
        row['mousepad_launch_ms'] = launch_time(desk, 'org.example.AppTest.desktop')
        assert editor['backend'] == 'wayland' and Path(f"/proc/{editor['pid']}/exe").resolve() == Path(mousepad).resolve()
        start = time.monotonic_ns()
        desk.send('key', 'ctrl+a', 'key', 'x', 'key', 'ctrl+s')
        receipt(lambda: doc.exists() and doc.read_bytes() in (b'x', b'x\n'))
        row['mousepad_edit_save_ms'] = elapsed(start)
        apps = [notes['pid'], editor['pid']]
        assert all(os.sched_getaffinity(pid) == cpus for pid in core + apps)
        row['desktop_pss_kib'] = sum(RESOURCES['process_memory'](pid)['Pss:'] for pid in core)
        row['editors_pss_kib'] = sum(RESOURCES['process_memory'](pid)['Pss:'] for pid in apps)
        return row, page.context.browser.version, desk.session['compositor_build']['sha256']


def summary(rows):
    if not rows or any(set(row) != set(METRICS) or any(type(v) not in (int, float) or not math.isfinite(v)
                       or v <= 0 for v in row.values()) for row in rows):
        raise ValueError('Incomplete or invalid desktop measurements')
    return {key: median(row[key] for row in rows) for key in METRICS}


def comparison(report, baseline):
    if report['configuration'] != baseline['configuration'] or len(report['samples']) != len(baseline['samples']):
        raise ValueError('Use the same desktop, viewer, CPU set, scale and sample count')
    before, after = summary(baseline['samples']), summary(report['samples'])
    return {key: round(100 * (value / before[key] - 1), 2) for key, value in after.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop-cpus', type=int, default=2, help='first N available CPUs, excluding the driver limit')
    parser.add_argument('--scale', type=int, choices=(1, 2), default=1)
    parser.add_argument('--samples', type=int, default=5)
    parser.add_argument('--out', type=Path, required=True, help='new report path')
    parser.add_argument('--baseline', type=Path, help='report made on the same machine')
    args = parser.parse_args()
    allowed = sorted(os.sched_getaffinity(0))
    if not 1 <= args.desktop_cpus <= len(allowed) or args.samples < 1 or args.out.exists():
        parser.error('choose available CPUs, at least one sample and a fresh output file')
    os.umask(0o077)
    cpus = allowed[:args.desktop_cpus]
    mousepad = executable('mousepad')
    with Path(mousepad).open('rb') as binary:
        configuration = dict(scale=args.scale, cpus=cpus, driver_cpus=allowed,
                             mousepad=hashlib.file_digest(binary, 'sha256').hexdigest())
    report = dict(configuration=configuration, samples=[])
    parent = ROOT/'.local/verification'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for _ in range(args.samples):
        with tempfile.TemporaryDirectory(dir=parent, prefix='app-cost-') as folder:
            row, viewer, build = sample(Path(folder), set(cpus), args.scale, mousepad)
        assert configuration.setdefault('viewer', viewer) == viewer
        assert report.setdefault('compositor', build) == build
        report['samples'].append(row)
        print(json.dumps(row), flush=True)
    report['median'] = summary(report['samples'])
    if args.baseline:
        report['median_change_percent'] = comparison(report, json.loads(args.baseline.read_text()))
    with args.out.open('x') as output:
        json.dump(report, output, indent=2)
        output.write('\n')
    print(json.dumps({key: value for key, value in report.items() if key.startswith('median')}))


if __name__ == '__main__':
    main()
