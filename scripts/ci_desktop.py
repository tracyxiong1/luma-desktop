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
NOTES_RESULT = re.compile(
    rb'^CI_NOTES ((?:burst|focus|copy|end|paste)(?: canvas=[01] editor=[01] sent=[01]{3} copied=[01] end=[01])?)$',
    re.MULTILINE,
)


def scenarios(suite, report):
    def selection(name, scale, browser='chromium', *options):
        args = ['verify-viewer-selection.py', '--headless-viewer', browser, '--scale', str(scale)]
        if not options:  # Only capture the synthetic Notes desktop, never browser content.
            args.extend(['--failure-image', str(report / (name + '.png'))])
        return name, [*args, *options]

    remote = ['verify-headless-remote.py', '--profile', 'release']
    if suite == 'smoke':
        return [
            ('startup', ['verify-desktop-startup.py']),
            ('gateway-reconnect', remote),
            selection('notes-2x', 2),
            ('launch-proxy', ['verify-launch-proxy.py']),
        ]
    return [
        selection('notes-1x', 1),
        selection('chrome-2x', 2, 'chromium', '--chrome', '/opt/google/chrome/chrome'),
        selection('firefox-1x', 1, 'firefox'),
        ('core-recovery', [*remote, '--recover-core']),
    ]


def run_case(name, args, logs):
    start = time.monotonic()
    location = ''
    script, *options = args
    with (logs / (name + '.log')).open('w+b') as log:
        try:
            proc = subprocess.run([sys.executable, '-B', ROOT / 'scripts' / script, *options],
                                  cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=240)
            status = 'failed' if proc.returncode else 'passed'
        except subprocess.TimeoutExpired:
            status = 'timeout'
        if status != 'passed':
            # Only the known entry point, traceback line and bounded flags are shareable.
            log.seek(max(0, log.tell() - 16384))
            tail = log.read()
            lines = re.findall(rb'File "[^"\n]*/' + re.escape(script.encode()) + rb'", line (\d{1,7})', tail)
            location = script + (':' + lines[-1].decode() if lines else '')
            if script == 'verify-viewer-selection.py' and (match := NOTES_RESULT.search(tail)):
                location += ' ' + match[1].decode()
    return dict(name=name, seconds=round(time.monotonic() - start, 3), status=status, location=location)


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
    ET.ElementTree(xml).write(report / 'junit.xml', encoding='utf-8', xml_declaration=True)
    data = dict(suite=suite, commit=sha, failures=failed, results=results)
    (report / 'report.json').write_text(json.dumps(data, indent=2) + '\n')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            print('\n'.join(summary), file=out)
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=['smoke', 'extended'], required=True)
    parser.add_argument('--report-dir', type=Path, help='New directory for shareable reports')
    args = parser.parse_args()
    os.umask(0o077)
    VERIFY.mkdir(exist_ok=True, parents=True)
    work = Path(tempfile.mkdtemp(prefix='desktop-ci-', dir=VERIFY))
    report = args.report_dir.resolve() if args.report_dir else work / 'reports'
    report.mkdir(parents=True)
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    print(f'Reports: {report}  Private logs: {work}', flush=True)
    results = []
    for name, command in scenarios(args.suite, report):
        print(f'Running {name}', flush=True)
        row = run_case(name, command, work)
        results.append(row)
        print('{status} ({seconds}s) {location}'.format(**row), flush=True)
    return publish(args.suite, sha, results, report)


if __name__ == '__main__':
    sys.exit(main())
