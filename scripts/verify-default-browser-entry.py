#!/usr/bin/env python3
"""Verify the system Chrome entry and any browser sealed with the selected release."""
import argparse
import json
from pathlib import Path
import tempfile

from releasectl import Releases
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]


def read_case_result(report, case, manifest, selection):
    result_path = report/case['case']/'result.json'
    case['result'] = str(result_path.relative_to(report))
    try:
        result = json.loads(result_path.read_text())
        bundle = result['bundle']
        payload = bundle['payload_sha256'] if case['case'] == 'chrome' else bundle['payload']['sha256']
        active = result['selection'] == selection if case['case'] == 'chrome' else bundle['selection'] == 'active'
        case['checks'] = len(result['checks'])
        case['matches_active_bundle'] = (
            active and bundle['name'] == manifest['name'] and bundle['commit'] == manifest['commit']
            and payload == manifest['payload']['sha256']
        )
        return (case['exit_code'] == 0 and result['passed'] is True and case['checks'] > 0
                and case['matches_active_bundle'])
    except (OSError, ValueError, TypeError, KeyError) as error:
        case['result_error'] = str(error)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, default=ROOT/'.local/releases')
    parser.add_argument('--expected-bundle', help='require this name to be the active selection')
    parser.add_argument('--report', type=Path, help='new directory for the browser reports')
    args = parser.parse_args()
    if args.report:
        report = args.report.absolute()
        report.mkdir(mode=0o700, parents=True)
    else:
        base = ROOT/'.local/verification'
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        report = Path(tempfile.mkdtemp(prefix='default-browser-entry-', dir=base))
    print(report, flush=True)
    result = dict(passed=False, cases=[], checks=0)
    try:
        releases = Releases(args.store)
        selection = result['selection'] = releases.state()
        active = selection['active']
        if not active:
            raise ValueError('Select a desktop bundle before verifying its default browser entry points')
        if args.expected_bundle is not None and active != args.expected_bundle:
            raise ValueError(f'Expected active bundle {args.expected_bundle}, found {active}')

        with releases.use_bundle(active) as (_, directory, manifest, _):
            if releases.state() != selection:
                raise ValueError('The active selection changed before the browser checks began')
            result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}
            result['bundled_chromium'] = 'chromium' in manifest
            store = str(releases.store)
            cases = [
                ('chrome', 'verify-floating-window-fit.py',
                 ('--active-bundle', store, '--report', str(report/'chrome'))),
            ]
            if result['bundled_chromium']:
                browser = str(directory/'.local/chromium/chrome')
                cases.append(('chromium', 'verify-chromium-launcher.py',
                              (browser, '--installed-bundle', store, active, '--bundled-browser',
                               '--use-active-bundle', '--report', str(report/'chromium'))))
            result['cases'] = run_bundle_cases(report, (), cases)
            for case in result['cases']:
                case['passed'] = read_case_result(report, case, manifest, selection)
                if case['passed']:
                    result['checks'] += case['checks']
            result['selection_after_run'] = releases.state()
            result['sealed_after_run'] = releases.validate(active) == (directory, manifest)
            result['passed'] = (result['sealed_after_run'] and result['selection_after_run'] == selection
                                and all(case['passed'] for case in result['cases']))
    except (OSError, ValueError) as error:
        result['error'] = str(error)
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
