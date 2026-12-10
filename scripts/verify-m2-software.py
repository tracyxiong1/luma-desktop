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
IDLE_CASES = (
    ('native-idle', 'measure-idle-resources.py', ('--seconds', '90', '--interval', '5')),
    ('rfb-idle', 'measure-idle-resources.py', ('--seconds', '90', '--interval', '5', '--remote')),
)


def overview_cases():
    cases = []
    for mode in ('native', 'rfb'):
        options = ('--remote-input',) if mode == 'rfb' else ()
        cases.extend((
            (f'{mode}-window-overview', 'verify-window-overview.py', options),
            (f'{mode}-overview-actions', 'verify-overview-actions.py', options),
        ))
    return cases


def case_lanes(flatpak_fixture=None):
    flatpak = ('--flatpak-fixture', str(flatpak_fixture)) if flatpak_fixture else ()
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
        visuals.append((f'{mode}-wallpaper-fit', 'verify-wallpaper-fit.py', remote))

        files.extend((
            (f'{mode}-queue-capacity', 'verify-files-queue-capacity.py', remote),
            (f'{mode}-queue-cancel', 'verify-files-queue-capacity.py', (*remote, '--cancel-at-conflict')),
            (f'{mode}-file-tasks', 'verify-files.py',
             (*remote, '--tasks', '--batch-tasks', '--task-recovery', '--task-history-pagination')),
            (f'{mode}-batch-results', 'verify-files-queue-pages.py', (*remote, '--compact-primary')),
            (f'{mode}-queue-history', 'verify-files-queue-reopen.py', remote),
            (f'{mode}-trash-empty', 'verify-files-trash.py', (*remote, '--empty')),
            (f'{mode}-dock-trash-menu', 'verify-files-trash.py',
             (*remote, '--dock-trash-menu', *(('--dock-compact-edge', 'right') if remote else ()))),
            (f'{mode}-dock-trash-drop', 'verify-dock-file-drop.py',
             ('--profile', 'release', '--trash-drop', '--trash-notification-undo', '--trash-presence',
              *remote, *(('--xwayland-source', '--dock-position', 'right') if remote else ()))),
        ))
        associations.extend((
            (f'{mode}-chooser-accessible', 'verify-file-chooser.py', (*remote, '--accessibility', '--list-navigation')),
            (f'{mode}-chooser-compact', 'verify-file-chooser.py', (*remote, '--compact')),
            (f'{mode}-chooser-document-portal', 'verify-file-chooser.py', (*remote, '--document-portal', *flatpak)),
            (f'{mode}-open-with', 'verify-open-with.py', (*remote, '--context-menu', '--default-applications', '--default-resize')),
            (f'{mode}-settings-associations', 'verify-open-with.py', (*remote, '--direct-default', '--settings-defaults')),
            (f'{mode}-open-uri', 'verify-open-uri-portal.py', remote),
            (f'{mode}-web-and-mail', 'verify-open-uri-portal.py', (*remote, '--web-default')),
        ))
        for method in ('file', 'directory'):
            verifier = f'verify-portal-open-{method}.py'
            associations.append((f'{mode}-open-{method}', verifier, remote))
            associations.append((f'{mode}-sandbox-open-{method}', verifier, (*remote, '--sandbox', *flatpak)))
    return visuals, files, associations


def main():
    overview = overview_cases()
    names = tuple(case[0] for lane in (IDLE_CASES, *case_lanes(), overview) for case in lane)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--report', type=Path, help='new directory for the summary and individual verifier logs')
    parser.add_argument('--jobs', type=int, help='limit the number of matrix lanes running concurrently')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='use the prepared Flatpak installation for the document chooser and sandbox OpenURI checks')
    parser.add_argument('--overview-regressions', action='store_true',
                        help='include window overview and its controls in the full matrix')
    parser.add_argument('--case', action='append', choices=names, metavar='NAME',
                        help='run a named check on the sealed bundle; repeat to select multiple checks')
    parser.epilog = 'Available checks: ' + ', '.join(names)
    args = parser.parse_args()
    if args.jobs is not None and args.jobs < 1:
        parser.error('--jobs must be positive')
    lanes = case_lanes(args.flatpak_fixture.resolve(strict=True) if args.flatpak_fixture else None)

    overview_names = {case[0] for case in overview}
    matrix_names = set(names) if args.overview_regressions else set(names) - overview_names
    selected = set(args.case) if args.case else matrix_names
    complete_matrix = selected == matrix_names
    idle_cases = [case for case in IDLE_CASES if case[0] in selected]
    selected_lanes = [[case for case in lane if case[0] in selected] for lane in (*lanes, overview)]
    selected_lanes = [lane for lane in selected_lanes if lane]
    jobs_limit = min(args.jobs, len(selected_lanes)) if args.jobs is not None else len(selected_lanes)

    store, name = args.installed_bundle
    releases = Releases(Path(store))
    with releases.use_bundle(name) as (_, product, manifest, _):
        if 'remote' not in manifest:
            parser.error('the bundle must include remote support')
        if args.report:
            report = args.report.absolute()
            report.mkdir(mode=0o700)
        else:
            report = Path(tempfile.mkdtemp(prefix='m2-software-', dir=ROOT/'.local/verification'))
        print(report, flush=True)
        bundle = ('--installed-bundle', str(releases.store), name)
        # Measure idle processes while no other matrix lanes are running.
        cases = run_bundle_cases(report, bundle, idle_cases)
        if selected_lanes:
            with ThreadPoolExecutor(max_workers=jobs_limit) as pool:
                jobs = [pool.submit(run_bundle_cases, report, bundle, lane) for lane in selected_lanes]
                cases.extend(result for job in jobs for result in job.result())
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)
    passed = sealed and all(case['exit_code'] == 0 for case in cases)
    scope = 'M2 software matrix' if complete_matrix else 'M2 selected software checks'
    result = dict(passed=passed, scope=scope, complete_matrix=complete_matrix,
                  overview_regressions=args.overview_regressions, parallel_lanes=jobs_limit, bundle=manifest,
                  cases=cases, sealed_after_run=sealed)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
