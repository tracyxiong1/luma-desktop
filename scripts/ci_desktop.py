"""Run isolated release desktop scenarios and export only bounded diagnostics."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
VERIFY = ROOT / '.local/verification'
# Match a complete diagnostic line. Do not forward exception messages or session data.
LAUNCH_FOCUS_TIMEOUTS = {
    b'AssertionError: Timed out: Launcher geometry on the mapped Dock': 'dock-hover',
    b'AssertionError: Timed out: Launcher search focus': 'search-focus',
}
EDITOR_START = re.compile(
    rb'^CI_EDITOR_START (sandbox-helper|sandbox-unavailable|namespace|library|display|path-length|'
    rb'file-monitor|nested-sandbox|other-window|no-window|exited|unconfirmed)$', re.MULTILINE)
SAVE_RESULT = rb'(?:missing|unchanged|changed|matched|blank|line-ending|residual|partial|extra)'
EDITOR_SAVE = re.compile(
    rb'^CI_EDITOR_SAVE ((?:text|empty|marked-empty|marked-text) (?:paste|replace) (?:modified|readback|clean) '
    + SAVE_RESULT + rb')$', re.MULTILINE)
CHROME_RESULT = re.compile(
    rb'^CI_CHROME (wheel step=[1-7] scroll=(?:match|stale|fractional|other) selection=(?:match|lost|changed))$',
    re.MULTILINE)
FIND_RESULT = re.compile(
    rb'^CI_CHROME (find round=[1-4] step=(?:tab|focus|select|seed|seed-copy|replace|edit|open|match|copy|return|paste|undo))$',
    re.MULTILINE)
NOTES_RESULT = re.compile(
    rb'^CI_NOTES ((?:burst|focus|copy|end|paste)(?: canvas=[01] editor=[01] sent=[01]{3} copied=[01] end=[01])?'
    rb'|(?:drag|wheel|home|reverse|repeat|rewind|toolbar|refocus) editor=[01] '
    rb'anchor=(?:start|end|other) cursor=(?:start|end|other) scroll_ok=[01](?: live_ok=[01])?'
    rb'(?: step=[1-8] dom=(?:missing|extra|changed|match|replaced|offtarget|unavailable)'
    rb' wire=(?:missing|extra|changed|match)| same=[01] focus=[01] sent=[01] encoding=[01])?)$',
    re.MULTILINE,
)


def application_checks():
    return [
        ('gtk-activation', ['verify-gtk3-runtime.py', '--headless', '--profile', 'release', '--gtk3', 'system']),
        *((f'editor-{app}', ['verify-editor-paste.py', '--editor', app])
          for app in ('mousepad', 'featherpad', 'code')),
        ('shell-frame', ['verify-shell-frame.py']),
    ]


def application_completed(name, log):
    editor = name.removeprefix('editor-')
    expected = {
        'agent-desktop': b'CI_AGENT_DESKTOP sessions windows handoff browser grants hosted',
        'viewer-tools': b'CI_VIEWER_TOOLS password network annotation rotation',
        'shell-frame': b'CI_SHELL_FRAME 2 delayed visible dock stable grid actions',
        'chrome-find-2x': b'CI_FIND 1 2 3 4',
    }.get(name, f'CI_EDITOR {editor} text empty marked-empty marked-text'.encode())
    with log.open('rb') as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 1024))
        return stream.read().splitlines()[-1:] == [expected]


def scenarios(suite, report):
    def selection(name, scale, browser='chromium', *options):
        args = ['verify-viewer-selection.py', '--headless-viewer', browser, '--scale', str(scale)]
        if not options:  # Only capture the synthetic Notes desktop, never browser content.
            args.extend(['--failure-image', str(report / (name + '.png'))])
        return name, [*args, *options]

    remote = ['verify-headless-remote.py', '--profile', 'release']
    handoff = ['verify-desktop-handoff.py', '--hosted', '--cycles', '1']
    if suite == 'collaboration':
        return [
            ('desktop-handoff', handoff),
            ('viewer-tools', ['verify-viewer-tools.py', '--hosted']),
            ('codex-collaboration', ['verify-codex-collaboration.py', '--hosted']),
            ('agent-desktop', ['verify-agent-desktop.py', '--hosted']),
        ]
    if suite == 'cross-browser':
        return [('cross-browser-handoff', [*handoff, '--cross-browser'])]
    if suite == 'smoke':
        return [
            ('startup', ['verify-desktop-startup.py']),
            ('gateway-reconnect', remote),
            selection('notes-2x', 2),
            ('launch-proxy', ['verify-launch-proxy.py']),
            ('launch-focus', ['verify-launch-token.py', '--remote-input', '--headless', '--profile', 'release']),
            ('chrome-paste', ['verify-chromium-paste-menu.py', '--direct-desktop', '--headless-viewer',
                              '--desktop-browser', 'google-chrome.desktop', '/opt/google/chrome/chrome',
                              '--shortcut-smoke']),
        ]
    return [
        selection('notes-1x', 1),
        selection('chrome-2x', 2, 'chromium', '--chrome', '/opt/google/chrome/chrome'),
        selection('chrome-find-2x', 2, 'chromium', '--chrome', '/opt/google/chrome/chrome', '--find-copy'),
        ('chrome-notes', ['verify-chrome-text-roundtrip.py', '--headless', '--remote-input']),
        selection('firefox-1x', 1, 'firefox'),
        *application_checks(),
        ('core-recovery', [*remote, '--recover-core']),
    ]


SUITES = ('smoke', 'collaboration', 'extended', 'cross-browser')
# A PR always runs every smoke case. Additional groups can overlap, but each
# selected case runs once in its original suite, in the original order.
PR_GROUPS = {
    'viewer': {'desktop-handoff', 'viewer-tools', 'chrome-2x', 'firefox-1x', 'cross-browser-handoff'},
    'collaboration': {'desktop-handoff', 'viewer-tools', 'codex-collaboration', 'agent-desktop',
                      'cross-browser-handoff'},
    'input': {'notes-1x', 'chrome-2x', 'chrome-find-2x', 'chrome-notes',
              'editor-mousepad', 'editor-featherpad', 'editor-code'},
    'apps': {'gtk-activation', 'shell-frame'},
    'display': {'notes-1x', 'chrome-2x', 'firefox-1x', 'shell-frame'},
    'recovery': {'core-recovery'},
}


def planned_cases(plan):
    suites = {suite: [name for name, _ in scenarios(suite, Path('.'))] for suite in SUITES}
    if plan == 'full':
        return suites
    if plan == 'smoke':
        return {suite: suites[suite] for suite in ('smoke', 'collaboration')}
    kind, *groups = plan.split('+')
    if kind != 'pr' or groups != sorted(set(groups)) or set(groups) - PR_GROUPS.keys():
        raise ValueError('Unknown desktop plan')
    selected = set(suites['smoke'])
    for group in groups:
        selected.update(PR_GROUPS[group])
    if selected.difference(*suites.values()):
        raise ValueError('Unknown desktop scenario in PR plan')
    return {suite: [name for name in names if name in selected]
            for suite, names in suites.items() if selected.intersection(names)}


def stages(plan):
    cases = planned_cases(plan)
    required = list(cases)
    if any(name.startswith('editor-') for name in cases.get('extended', ())):
        required.append('editors')
    if 'firefox-1x' in cases.get('extended', ()) or 'cross-browser' in cases:
        required.append('firefox')
    return required


def run_case(name, args, logs):
    start = time.monotonic()
    location = ''
    timing = {}
    script, *options = args
    with (logs / (name + '.log')).open('w+b') as log:
        try:
            proc = subprocess.run([sys.executable, '-B', ROOT / 'scripts' / script, *options],
                                  cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=240)
            status = 'failed' if proc.returncode else 'passed'
        except subprocess.TimeoutExpired:
            status = 'timeout'
        if (status == 'passed' and
                (script in ('verify-editor-paste.py', 'verify-shell-frame.py', 'verify-agent-desktop.py',
                            'verify-viewer-tools.py')
                 or name == 'chrome-find-2x')
                and not application_completed(name, Path(log.name))):
            status = 'failed'
        if status == 'passed' and script == 'verify-desktop-handoff.py':
            log.seek(max(0, log.tell() - 1024))
            match = re.search(rb'^CI_HANDOFF_MS 7 (\d{1,6}) (\d{1,6})$', log.read(), re.MULTILINE)
            if not match:
                status = 'failed'
            else:
                timing = dict(joins=7, median_ms=int(match[1]), max_ms=int(match[2]))
        if status != 'passed':
            # Only the known entry point, bounded line numbers and flags are shareable.
            log.seek(max(0, log.tell() - 16384))
            tail = log.read()
            lines = re.findall(rb'File "[^"\n]*/' + re.escape(script.encode()) + rb'", line (\d{1,7})', tail)
            location = script + (':' + lines[-1].decode() if lines else '')
            launch_focus = name == 'launch-focus' and script == 'verify-launch-token.py'
            if (script == 'verify-desktop-handoff.py' or launch_focus) and len(lines) > 1:
                # Several scenarios share an assertion. Include up to two callers.
                location += ' via ' + ','.join(line.decode() for line in reversed(lines[-3:-1]))
            if launch_focus and status == 'failed' and lines:
                # Earlier output can mention a different timeout. Only classify the final exception.
                final = tail.removesuffix(b'\n').rpartition(b'\n')[2]
                if stage := LAUNCH_FOCUS_TIMEOUTS.get(final):
                    location += ' ' + stage
            if script == 'verify-viewer-selection.py':
                diagnostic = {'chrome-2x': CHROME_RESULT, 'chrome-find-2x': FIND_RESULT}.get(name, NOTES_RESULT)
                if match := diagnostic.search(tail):
                    location += ' ' + match[1].decode()
            if script == 'verify-editor-paste.py' and (match := EDITOR_START.search(tail) or EDITOR_SAVE.search(tail)):
                location += ' ' + match[1].decode()
    return dict(name=name, seconds=round(time.monotonic() - start, 3), status=status, location=location, **timing)


def publish(suite, sha, results, report):
    failed = sum(row['status'] != 'passed' for row in results)
    xml = ET.Element('testsuite', name=suite, tests=str(len(results)), failures=str(failed),
                     time=f"{sum(row['seconds'] for row in results):.3f}")
    summary = [f'### Devbox {suite} · `{sha[:12]}`', '', '| Scenario | Result | Seconds | Location |',
               '| --- | --- | ---: | --- |']
    for row in results:
        case = ET.SubElement(xml, 'testcase', classname=suite, name=row['name'], time=str(row['seconds']))
        if row['status'] != 'passed':
            ET.SubElement(case, 'failure', type=row['status'], message=row['location'])
        summary.append('| {name} | {status} | {seconds} | {location} |'.format(**row))
    for row in results:
        if 'joins' in row:
            summary.append('\n{name} · {joins} first attempts · median {median_ms} ms · max {max_ms} ms'.format(**row))
    ET.ElementTree(xml).write(report / 'junit.xml', encoding='utf-8', xml_declaration=True)
    data = dict(suite=suite, commit=sha, run=os.getenv('GITHUB_RUN_ID'), attempt=os.getenv('GITHUB_RUN_ATTEMPT'),
                failures=failed, results=results)
    (report / 'report.json').write_text(json.dumps(data, indent=2) + '\n')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            print('\n'.join(summary), file=out)
    return int(bool(failed))


def read_report(directory, sha, expected, *, statuses=('passed', 'failed', 'timeout')):
    report = json.loads((directory / 'report.json').read_text())
    rows = report['results']
    if (report['suite'] != directory.name or report['commit'] != sha
            or report['run'] != os.getenv('GITHUB_RUN_ID') or report['attempt'] != os.getenv('GITHUB_RUN_ATTEMPT')
            or not expected or len(set(expected)) != len(expected)
            or [row['name'] for row in rows] != expected
            or any(row['status'] not in statuses for row in rows)
            or report['failures'] != sum(row['status'] != 'passed' for row in rows)):
        raise ValueError(f'Invalid or incomplete {directory.name} report for {sha[:12]}')
    return {row['name']: row['status'] for row in rows}


def outcomes(root, plan, sha):
    """Publish only case names and controlled classifications, never child output."""
    results = {}
    for suite, expected in planned_cases(plan).items():
        directory = root / suite
        original = read_report(directory, sha, expected)
        if results.keys() & original.keys():
            raise ValueError('Duplicate desktop scenario')
        results.update(original)
        repeat = root / f'recheck-{suite}'
        if repeat.exists():
            failed = [name for name, status in original.items() if status != 'passed']
            for name, status in read_report(repeat, sha, failed).items():
                results[name] = 'intermittent' if status == 'passed' else 'reproduced'
    return results


def verify_reports(root, plan, sha, output=None):
    """Only a complete first-attempt pass can produce the baseline receipt."""
    results = outcomes(root, plan, sha)
    if output:
        print('outcomes=' + json.dumps(results, separators=(',', ':')), file=output)
    if any(status != 'passed' for status in results.values()):
        raise ValueError(f'Failed {plan} desktop checks for {sha[:12]}')


def execute(suite, sha, report, logs, *, diagnose=False, plan='full'):
    def run(label, directory, private, selected):
        directory.mkdir(parents=True)
        private.mkdir(parents=True, exist_ok=True)
        print(f'Reports: {directory}  Private logs: {private}', flush=True)
        rows = []
        for name, command in scenarios(suite, directory):
            if name not in selected:
                continue
            print(f'Running {name}', flush=True)
            row = run_case(name, command, private)
            rows.append(row)
            print('{status} ({seconds}s) {location}'.format(**row), flush=True)
        publish(label, sha, rows, directory)
        return [row['name'] for row in rows if row['status'] != 'passed']

    failed = run(suite, report, logs, planned_cases(plan)[suite])
    if failed and diagnose:
        # Each driver starts a new desktop. Rebuild its arguments so even
        # failure screenshots cannot overwrite evidence from the first pass.
        run('recheck-' + suite, report.with_name('recheck-' + suite), logs / 'recheck', failed)
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--suite', choices=SUITES)
    mode.add_argument('--verify', help='check the expected reports for this GitHub run')
    parser.add_argument('--report-dir', type=Path, help='New directory for shareable reports')
    args = parser.parse_args()
    if args.verify:
        if not args.report_dir:
            parser.error('--verify requires --report-dir')
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            verify_reports(args.report_dir, args.verify, os.environ['GITHUB_SHA'], output)
            print(f'verified={args.verify}', file=output)
        return 0
    if not __debug__:
        parser.error('desktop checks require Python assertions')
    os.umask(0o077)
    VERIFY.mkdir(exist_ok=True, parents=True)
    work = Path(tempfile.mkdtemp(prefix='desktop-ci-', dir=VERIFY))
    report = args.report_dir.resolve() if args.report_dir else work / 'reports'
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    return execute(args.suite, sha, report, work, plan=os.getenv('LUMA_CI_PLAN', 'full'),
                   diagnose=os.getenv('LUMA_CI_RECHECK') == 'true')


if __name__ == '__main__':
    sys.exit(main())
