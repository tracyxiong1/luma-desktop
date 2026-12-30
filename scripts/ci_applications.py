"""Run the packaged Linux applications independently of the merge gate."""
import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import ci_desktop as reports
    from .linux_applications import EDITORS, entries
else:
    import ci_desktop as reports
    from linux_applications import EDITORS, entries


SHARDS = 4
WEBKIT_SYSFS = ('/sys/block', '/sys/bus', '/sys/class', '/sys/dev', '/sys/devices')
WINDOWS = 'verify-linux-windows.py'
EDITOR = 'verify-editor-paste.py'
WORKFLOW = 'verify-linux-workflows.py'
QT_SAVE = re.compile(rb'^CI_EDITOR_SAVE ((?:latin replace|mixed append) readback '
                     + reports.SAVE_RESULT + rb')$', re.MULTILINE)
REPLACEMENT = 'verify-x11-replacement.py'
MEASURE = 'measure-linux-apps.py'
METRICS = {'notes_launch_ms', 'notes_key_ms', 'mousepad_launch_ms', 'mousepad_edit_save_ms',
           'desktop_pss_kib', 'editors_pss_kib'}
QUICK = {'window-google-chrome', 'window-firefox', 'window-geeqie', 'window-libreoffice-writer',
         'paste-code-2x', 'paste-mousepad-2x', 'workflow-featherpad-2x', 'workflow-xfe-1x'}


@dataclass(frozen=True)
class Case:
    name: str
    package: str
    script: str
    args: tuple = ()


def cases(plan, shard):
    manifest = entries()
    if plan not in ('quick', 'full') or shard not in range(SHARDS if plan == 'full' else 1):
        raise ValueError('Unknown application plan or shard')
    # Keep multiple desktop entries of one package together, including the
    # four WPS launchers. They share the download, never an application home.
    packages = list(dict.fromkeys(item['package'] for item in manifest.values()))
    group = set(packages[shard::SHARDS])
    # LibreOffice's desktop entries share one binary and component registry.
    # Exercise all six launchers on the same installation as the save tests.
    office = {name for name in packages if name.startswith('libreoffice-')}
    if 'libreoffice-writer' in group:
        group.update(office)
    else:
        group.difference_update(office)
    all_cases = [Case('window-' + key, item['package'], WINDOWS, (key,)) for key, item in manifest.items()]
    for scale in ('1', '2'):
        for editor in EDITORS:
            args = ('--editor', editor, '--scale', scale) + (('--with-ime',) if scale == '2' else ())
            package = 'xfe' if editor == 'xfwrite' else editor
            all_cases.append(Case(f'paste-{editor}-{scale}x', package, EDITOR, args))
        apps = ['xfe', 'featherpad', 'kate', 'libreoffice']
        if scale == '1':
            apps.extend(['blender', 'smplayer', 'kdenlive'])
        for app in apps:
            package = 'libreoffice-writer' if app == 'libreoffice' else app
            all_cases.append(Case(f'workflow-{app}-{scale}x', package, WORKFLOW, (app, '--scale', scale)))
    all_cases.append(Case('x11-replacement', 'xterm', REPLACEMENT))
    for scale in ('1', '2'):
        all_cases.append(Case(f'measure-{scale}x', 'mousepad', MEASURE, ('--scale', scale, '--samples', '3')))
    if any(c.package not in packages for c in all_cases) or len({c.name for c in all_cases}) != len(all_cases):
        raise ValueError('Missing application package or duplicate case')
    if plan == 'quick':
        chosen = [c for c in all_cases if c.name in QUICK]
        if len(chosen) != len(QUICK):
            raise ValueError('Incomplete quick application plan')
        return chosen
    return [c for c in all_cases if c.package in group]


def packages(plan, shard):
    required = {case.package for case in cases(plan, shard)}
    if 'totem' in required:
        # Grilo queries this D-Bus service at startup. Without it Totem
        # opens a modal Browse Error before the first window operation.
        required.add('tracker-miner-fs')
    return sorted(required)


def window_result(case, row):
    key, = case.args
    spec = entries()[key]
    if row['id'] != key:
        raise ValueError('Unexpected window')
    if row['status'] == 'failed':
        stages = {'session', 'fixture', 'first_buffer', 'application', 'backend', 'complete', *spec['checks']}
        stage = row['stage'] if row['stage'] in stages else 'unknown'
        startup = row.get('startup')
        if startup in ('exited', 'no-window', 'unconfirmed', 'other-window', 'sandbox-helper',
                       'sandbox-unavailable', 'namespace', 'library', 'display', 'path-length', 'file-monitor',
                       'nested-sandbox'):
            stage += ' ' + startup
        return dict(status='failed', location=WINDOWS + ' ' + stage)
    limited = key == 'chromium' and row['status'] == 'limited' and row.get('external_prompt') is True
    expected = dict(spec['checks'])
    if limited:
        expected['initial_focus'] = False
    elapsed = row['first_buffer_s']
    if (row['stage'] != 'complete' or 'error' in row or row['backend'] != spec['backend']
            or row['status'] != ('limited' if limited else 'passed')
            or row['missing'] != (['initial_focus'] if limited else [])
            or any(row['checks'].get(k) is not value for k, value in expected.items())
            or type(elapsed) not in (float, int) or not 0 <= elapsed <= 240):
        raise ValueError('Incomplete window result')
    return dict(status='limited' if limited else 'passed', location='keyring prompt' if limited else '',
                first_buffer_s=elapsed, backend=spec['backend'], checks=len(expected) - int(limited))


def completion(case, lines):
    if case.script == WINDOWS:
        result = window_result(case, json.loads(lines[-2]))
        if json.loads(lines[-1]) != {k: int(k == result['status']) for k in ('passed', 'limited', 'failed')}:
            raise ValueError('Wrong window counts')
        return result
    if case.script == EDITOR:
        if lines[-1] == f'CI_EDITOR {case.args[1]} text empty marked-empty marked-text':
            return {}
    if case.script == WORKFLOW:
        if json.loads(lines[-1]) == dict(workflow=case.args[0], scale=int(case.args[2]), passed=True):
            return {}
    if case.script == REPLACEMENT:
        if lines[-4:] == ['passed ' + name for name in ('delayed', 'interrupted', 'expired', 'late')]:
            return {}
    if case.script == MEASURE:
        samples = [json.loads(line) for line in lines[-4:-1]]
        metrics = json.loads(lines[-1])['median']
        if (len(samples) == 3 and all(set(row) == METRICS and all(type(v) in (int, float) and math.isfinite(v)
                                     and v > 0 for v in row.values()) for row in [*samples, metrics])
                and all(metrics[k] == sorted(row[k] for row in samples)[1] for k in METRICS)):
            return dict(median=metrics)
    raise ValueError('Missing completion marker')


def diagnosis(script, tail):
    # Never forward exception messages, titles, input, session paths or URLs.
    filenames = [script, 'verify-session-profile.py', 'run-session.py', 'validation_apps.py',
                 'validation_remote.py', 'validation_office.py']
    pattern = r'File "[^"\n]*/(' + '|'.join(map(re.escape, filenames)) + r')", line (\d{1,7})'
    frames = re.findall(pattern, tail)
    location = ' via '.join(f'{file}:{line}' for file, line in frames[-2:]) or script
    if script == EDITOR:
        data = tail.encode()
        if match := reports.EDITOR_START.search(data) or reports.EDITOR_SAVE.search(data):
            return location + ' ' + match[1].decode()
    if script == WORKFLOW and (match := QT_SAVE.search(tail.encode())):
        return location + ' ' + match[1].decode()
    for pattern, category in [('No usable sandbox', 'sandbox-unavailable'),
                              ('SUID sandbox helper binary', 'sandbox-helper'),
                              ('Failed to move to new namespace', 'namespace'),
                              ('error while loading shared libraries', 'library'),
                              ('Operation not permitted', 'not-permitted'),
                              ('Permission denied', 'permission'),
                              ('Read-only file system', 'read-only'),
                              ('No space left on device', 'disk-full'),
                              ('docker: Error response from daemon', 'container')]:
        if pattern in tail:
            return location + ' ' + category
    return location


def isolated():
    if os.geteuid() == 0 or {name for _, name in socket.if_nameindex()} != {'lo'}:
        return False
    try:
        return all(os.statvfs(path).f_flag & os.ST_RDONLY for path in ('/', reports.ROOT, *WEBKIT_SYSFS))
    except FileNotFoundError:
        return False


def probe():
    """Fail the shard setup once if even a blank desktop cannot start."""
    from validation_apps import desktop

    if not isolated():
        print('Application environment failed isolation check')
        return 1
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='luma-') as temp:
        base = Path(temp)
        stage = 'pidfd'
        try:
            fd = os.pidfd_open(os.getpid())
            try:
                signal.pidfd_send_signal(fd, 0)
            finally:
                os.close(fd)
            stage = 'desktop'
            with desktop(base, x11=True, ime=True):
                stage = 'shutdown'
        except Exception as exc:
            import traceback
            detail = traceback.format_exc()
            for name in ('compositor', 'shell', 'remote'):
                path = base / 'session' / (name + '.log')
                if path.is_file():
                    detail += path.read_text(errors='replace')[-4096:]
            print('Application environment failed', stage, type(exc).__name__, diagnosis(WINDOWS, detail))
            return 1
    print('Application environment ready with XWayland, IME and Chromium')
    return 0


def run_case(case, private, driver):
    start = time.monotonic()
    prefix = ['bash', driver] if driver else [sys.executable, '-B']
    command = [*prefix, 'scripts/' + case.script, *case.args]
    if case.script == WINDOWS:
        command.append('--verbose')
    if case.script == MEASURE:
        command.extend(['--out', f'.local/verification/{private.name}-{case.name}.json'])
    row = dict(name=case.name, status='failed', location=case.script)
    with (private / (case.name + '.log')).open('w+b') as log:
        try:
            proc = subprocess.run(command, cwd=reports.ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=240)
        except subprocess.TimeoutExpired:
            row.update(status='timeout')
        else:
            # Only controlled stage names and bounded numbers leave the runner.
            log.seek(max(0, log.tell() - 16384))
            tail = log.read().decode(errors='replace')
            try:
                detail = completion(case, tail.splitlines())
            except (KeyError, IndexError, ValueError, TypeError, AttributeError):
                row.update(location=diagnosis(case.script, tail))
                if driver and proc.returncode == 124:
                    row.update(status='timeout')
            else:
                if proc.returncode == 0:
                    row.update(dict(status='passed', location='') | detail)
                elif detail.get('status') in ('limited', 'failed'):
                    row.update(detail)
                    if detail['status'] == 'failed':
                        row['location'] += ' ' + diagnosis(case.script, tail)
    return row | dict(seconds=round(time.monotonic() - start, 3))


def execute(plan, shard, root, sha, driver=None, unavailable=()):
    suite = f'apps-{plan}-{shard}'
    reports.VERIFY.mkdir(exist_ok=True, parents=True)
    private = Path(tempfile.mkdtemp(prefix='apps-', dir=reports.VERIFY))

    def run(label, selected):
        folder = root / label
        folder.mkdir(parents=True)
        logs = private / label
        logs.mkdir()
        rows, failed = [], []
        for case in selected:
            if case.package in unavailable:
                row = dict(name=case.name, status='unavailable', location='package ' + case.package, seconds=0)
            else:
                row = run_case(case, logs, driver)
            rows.append(row)
            if row['status'] != 'passed':
                failed.append(case)
            print('{name} {status} ({seconds}s) {location}'.format(**row), flush=True)
        reports.publish(label, sha, rows, folder)
        return failed

    print('Private logs:', private, flush=True)
    failed = run(suite, cases(plan, shard))
    runnable = [case for case in failed if case.package not in unavailable]
    if runnable:
        run('recheck-' + suite, runnable)
    return int(bool(failed))


def outcomes(plan, shard, root, sha):
    suite = f'apps-{plan}-{shard}'
    allowed = ('passed', 'failed', 'limited', 'timeout')
    names = [c.name for c in cases(plan, shard)]
    result = reports.read_report(root / suite, sha, names, statuses=(*allowed, 'unavailable'))
    failed = [key for key, status in result.items() if status not in ('passed', 'unavailable')]
    repeat = root / ('recheck-' + suite)
    if failed or repeat.exists():
        for key, status in reports.read_report(repeat, sha, failed, statuses=allowed).items():
            if status == 'passed':
                result[key] = 'intermittent'
            elif result[key] != 'limited' or status != 'limited':
                result[key] = 'reproduced'
    return result


def main():
    if sys.argv[1:] == ['probe']:
        return probe()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('packages', 'run', 'verify'))
    parser.add_argument('plan', choices=('full', 'quick'))
    parser.add_argument('shard', type=int)
    parser.add_argument('--report-dir', type=Path)
    parser.add_argument('--driver', type=Path)
    parser.add_argument('--unavailable', type=Path, help='Vendor packages that failed integrity or availability checks')
    args = parser.parse_args()
    if args.mode == 'packages':
        print(*packages(args.plan, args.shard), sep='\n')
        return 0
    if not __debug__ or not args.report_dir:
        parser.error('application checks require assertions and a new report directory')
    os.umask(0o077)
    sha = os.environ['GITHUB_SHA']
    if args.mode == 'run':
        missing = args.unavailable.read_text().splitlines() if args.unavailable else []
        return execute(args.plan, args.shard, args.report_dir, sha, args.driver, missing)
    result = outcomes(args.plan, args.shard, args.report_dir, sha)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'shard{args.shard}=' + json.dumps(result, separators=(',', ':')), file=output)
    return int(any(status != 'passed' for status in result.values()))


if __name__ == '__main__':
    sys.exit(main())
