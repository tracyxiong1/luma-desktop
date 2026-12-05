#!/usr/bin/env python3
"""Run M2 visual, file workflow and idle resource checks on one installed bundle."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile

from releasectl import Releases
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]


def case_lanes():
    visuals, files, associations = [], [], []
    for mode in ('native', 'rfb'):
        remote = ('--remote-input',) if mode == 'rfb' else ()
        for interaction in ('pointer', 'keyboard' if remote else 'atspi'):
            visuals.append((f'{mode}-motion-{interaction}', 'verify-appearance.py',
                            (*remote, '--motion', '--small-output', '--interaction', interaction)))
        scale = ('--scale', '1.5') if remote else ()
        visuals.append((f'{mode}-dock-motion', 'verify-dock-magnification.py',
                        (*remote, *scale, '--live-reduced-motion')))
        for scale in ('1', '1.25', '1.5', '2'):
            visuals.append((f'{mode}-palette-{scale}', 'verify-control-palette.py',
                            (*remote, '--scale', scale)))
        visuals.append((f'{mode}-dock-material', 'verify-dock-material.py', remote))

        files.extend((
            (f'{mode}-queue-capacity', 'verify-files-queue-capacity.py', remote),
            (f'{mode}-queue-cancel', 'verify-files-queue-capacity.py', (*remote, '--cancel-at-conflict')),
            (f'{mode}-file-tasks', 'verify-files.py', (*remote, '--tasks', '--batch-tasks')),
        ))
        associations.extend((
            (f'{mode}-chooser-accessible', 'verify-file-chooser.py', (*remote, '--accessibility', '--list-navigation')),
            (f'{mode}-chooser-compact', 'verify-file-chooser.py', (*remote, '--compact')),
            (f'{mode}-chooser-document-portal', 'verify-file-chooser.py', (*remote, '--document-portal')),
            (f'{mode}-open-with', 'verify-open-with.py', (*remote, '--context-menu', '--default-applications')),
            (f'{mode}-settings-associations', 'verify-open-with.py', (*remote, '--direct-default', '--settings-defaults')),
            (f'{mode}-open-uri', 'verify-open-uri-portal.py', remote),
            (f'{mode}-web-and-mail', 'verify-open-uri-portal.py', (*remote, '--web-default')),
        ))
        for method in ('file', 'directory'):
            verifier = f'verify-portal-open-{method}.py'
            associations.append((f'{mode}-open-{method}', verifier, remote))
            associations.append((f'{mode}-sandbox-open-{method}', verifier, (*remote, '--sandbox')))
    return visuals, files, associations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--report', type=Path, help='new directory for the summary and individual verifier logs')
    args = parser.parse_args()

    store, name = args.installed_bundle
    releases = Releases(Path(store))
    idle_cases = (
        ('native-idle', 'measure-idle-resources.py', ('--seconds', '90', '--interval', '5')),
        ('rfb-idle', 'measure-idle-resources.py', ('--seconds', '90', '--interval', '5', '--remote')),
    )
    lanes = case_lanes()
    with releases.use_bundle(name) as (_, product, manifest, _):
        if 'chromium' not in manifest or 'remote' not in manifest:
            parser.error('the bundle must include a locked Chromium runtime and remote support')
        if args.report:
            report = args.report.absolute()
            report.mkdir(mode=0o700)
        else:
            report = Path(tempfile.mkdtemp(prefix='m2-software-', dir=ROOT/'.local/verification'))
        print(report, flush=True)
        bundle = ('--installed-bundle', str(releases.store), name)
        # Measure idle processes while no other matrix lanes are running.
        cases = run_bundle_cases(report, bundle, idle_cases)
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            jobs = [pool.submit(run_bundle_cases, report, bundle, lane) for lane in lanes]
            cases.extend(result for job in jobs for result in job.result())
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)
    passed = sealed and all(case['exit_code'] == 0 for case in cases)
    result = dict(passed=passed, scope='M2 software matrix', bundle=manifest, cases=cases, sealed_after_run=sealed)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
