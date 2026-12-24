"""Run independent lanes against one immutable desktop release."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile

from releasectl import Releases
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]


def run_matrix(milestone, script, parser, args, lanes):
    names = [case[0] for lane in lanes for case in lane]
    if len(names) != len(set(names)):
        raise ValueError('Duplicate matrix case name')
    selected = set(args.case or names)
    complete = selected == set(names)
    lanes = [[case for case in lane if case[0] in selected] for lane in lanes]
    lanes = [lane for lane in lanes if lane]
    jobs_limit = min(args.jobs, len(lanes)) if args.jobs is not None else len(lanes)
    store, name = args.installed_bundle
    releases = Releases(Path(store))
    with releases.use_bundle(name) as (_, product, manifest, _):
        if complete and 'remote' not in manifest:
            parser.error('the complete software matrix requires the bundled RFB runtime')
        if args.report:
            report = args.report.absolute()
            report.mkdir(mode=0o700)
        else:
            report = Path(tempfile.mkdtemp(prefix=f'{milestone.lower()}-software-', dir=ROOT/'.local/verification'))
        print(report, flush=True)
        bundle = ('--installed-bundle', str(releases.store), name)
        matrix_sha256 = hashlib.sha256(Path(script).read_bytes()).hexdigest()
        with ThreadPoolExecutor(max_workers=jobs_limit) as pool:
            jobs = [pool.submit(run_bundle_cases, report, bundle, lane) for lane in lanes]
            cases = [case for job in jobs for case in job.result()]
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)
    passed = sealed and all(case['exit_code'] == 0 for case in cases)
    result = dict(passed=passed, scope=f'{milestone} short software matrix', complete_matrix=complete,
                  parallel_lanes=jobs_limit, bundle=manifest, matrix_sha256=matrix_sha256,
                  cases=cases, sealed_after_run=sealed)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1
