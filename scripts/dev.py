"""Manage isolated development previews without writing to the source checkout."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from ci_desktop import application_checks, application_completed, scenarios
from dev_runtime import build, environment, provision
from dev_session import collaborate, describe, discard_preview, start, stop
from dev_workspace import Workspace, lock, private, remove_tree, write_json


ROOT = Path(__file__).resolve().parents[1]
# These hosted scenarios report successful completion to stdout instead of a result file.
COMPLETION = {
    'desktop-startup': b'Release compositor, Shell Dock and Notes rendered and shut down cleanly.',
    'viewer-selection': b'Notes receives each physical period once and preserves Shift+Period',
    'launch-proxy': b'Launcher client used proxy and NO_PROXY. Wayland Chrome rendered the proxy response.',
}


def cases(suite, job):
    if suite == 'smoke':
        yield 'headless-remote', ['--profile', 'debug']
        return
    if suite == 'applications':
        checks = application_checks()
        if not checks:
            raise RuntimeError('No application scenarios defined.')
        for case, (script, *flags) in checks:
            name = script.removeprefix('verify-').removesuffix('.py')
            yield case if name == 'editor-paste' else name, flags
        return
    # Use the hosted desktop scenario list, including the current browser and scale options.
    for plan in (('smoke', 'collaboration') if suite == 'all' else ('collaboration',)):
        commands = scenarios(plan, job)
        if not commands:
            raise RuntimeError(f'No scenarios defined for {plan}.')
        for _, (script, *flags) in commands:
            yield script.removeprefix('verify-').removesuffix('.py'), flags


def check(root, name, flags, leases):
    print(f'Running {name}…', flush=True)
    parent = root/'.local/verification'
    parent.mkdir(exist_ok=True)
    if any(parent.glob(name+'-*')):
        raise RuntimeError(f'{name} already has verification artifacts in this job.')
    editor = name.startswith('editor-')
    script = root/'scripts'/('verify-editor-paste.py' if editor else f'verify-{name}.py')
    log = root.parent/f'{name}.log'
    env = environment()
    if 'LUMA_TEST_CHROMIUM' in os.environ:
        env['LUMA_TEST_CHROMIUM'] = os.environ['LUMA_TEST_CHROMIUM']
    if name == 'editor-code' and 'LUMA_TEST_CODE' in os.environ:
        env['LUMA_TEST_CODE'] = os.environ['LUMA_TEST_CODE']
    with log.open('xb') as stream:
        child = subprocess.Popen([root/'.local/venv/bin/python', '-B', script, *flags], cwd=root, env=env,
                                 stdout=stream, stderr=subprocess.STDOUT, pass_fds=leases, start_new_session=True)
        try:
            code = child.wait(timeout=600)
        except BaseException:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=30)
            raise
    if editor or name in ('shell-frame', 'agent-desktop'):
        if code or not application_completed(name, log):
            raise RuntimeError(f'{name} failed or produced no complete application result. Private log: {log}')
        return
    if name in COMPLETION:
        if code or COMPLETION[name] not in log.read_bytes().splitlines():
            raise RuntimeError(f'{name} did not finish successfully. Private log: {log}')
        return
    results = list(parent.glob(name+'-*/result.json'))
    value = None
    if not code and len(results) == 1 and results[0].resolve() == results[0]:
        value = json.loads(results[0].read_text())
    if not isinstance(value, dict) or value.get('passed') is not True:
        raise RuntimeError(f'{name} failed or produced no unique passing report. Private log: {log}')


def prepare(workspace, job, profile, options, record):
    root = job/'source'
    record.update(workspace.checkout(root))
    provision(workspace, root)
    record['compositor_sha256'] = build(workspace, root, profile, sccache=options.sccache)
    return root


def verify(workspace, options, leases):
    profile = 'debug' if options.suite == 'smoke' else 'release'
    job = Path(tempfile.mkdtemp(dir=private(workspace.work/'tests'), prefix=options.suite+'-'))
    report = private(workspace.work/'reports')/(job.name+'.json')
    record = dict(suite=options.suite, profile=profile, status='running', checks=[], started=time.time())
    write_json(report, record)
    print(f'Report: {report}', flush=True)
    try:
        root = prepare(workspace, job, profile, options, record)
        for name, flags in cases(options.suite, job):
            # A long-running or interrupted suite must identify the exact build and last step.
            record['current_check'] = name
            write_json(report, record)
            check(root, name, flags, leases)
            record['checks'].append(name)
            del record['current_check']
    except BaseException as error:
        record['status'] = 'interrupted' if isinstance(error, KeyboardInterrupt) else 'failed'
        raise
    else:
        record['status'] = 'passed'
    finally:
        record['finished'] = time.time()
        write_json(report, record)
        if record['status'] == 'passed' and not options.keep:
            remove_tree(job)
        else:
            print(f'Private diagnostics: {job}', file=sys.stderr)
    print(f'Passed: {", ".join(record["checks"])}')


def parser():
    cli = argparse.ArgumentParser(prog='./luma dev', description=__doc__, allow_abbrev=False)
    sub = cli.add_subparsers(dest='action', required=True)
    setup = sub.add_parser('setup', help='prepare a reusable local runtime', allow_abbrev=False)
    source = setup.add_mutually_exclusive_group()
    source.add_argument('--from', type=Path, dest='donor', metavar='CHECKOUT',
                        help='seed missing dependencies from a trusted checkout (default: main worktree)')
    source.add_argument('--bootstrap', action='store_true', help='download and build missing dependencies')
    source.add_argument('--if-available', action='store_true',
                        help='allow a source-only Codex worktree when there is no prepared runtime')
    preview = sub.add_parser('start', help='build and start this worktree’s browser preview', allow_abbrev=False)
    preview.add_argument('--clipboard', action='store_true', help='enable manual clipboard transfers')
    preview.add_argument('--files', action='store_true', help='enable file transfers')
    sub.add_parser('status', help='show the private session path, without credentials')
    client = sub.add_parser('collaborate', help='use the existing collaboration client for this preview')
    client.add_argument('--stdio', action='store_true', help='use the private JSON-lines viewer')
    sub.add_parser('stop', help='stop only this worktree’s preview')
    tests = sub.add_parser('test', help='run real headless desktop checks', allow_abbrev=False)
    tests.add_argument('--suite', choices=('smoke', 'collaboration', 'all', 'applications'), default='smoke')
    tests.add_argument('--keep', action='store_true', help='keep private scratch even on success')
    for command in (preview, tests):
        command.add_argument('--sccache', action='store_true', help='use an installed sccache wrapper')
    clean = sub.add_parser('clean', help='remove stopped preview scratch, retaining your profile and reports',
                           allow_abbrev=False)
    clean.add_argument('--tests', action='store_true', help='also discard retained private test diagnostics')
    clean.add_argument('--shared', action='store_true', help='also remove this clone’s idle build and runtime caches')
    return cli


def clean(workspace, args):
    with ExitStack() as guards:
        if args.tests:
            guards.enter_context(lock(workspace.work/'tests.lock'))
        if args.shared:
            # A compiler can still own its lock if the launcher was interrupted.
            for profile in ('debug', 'release'):
                cache = workspace.shared/'builds'/profile
                if cache.is_dir():
                    guards.enter_context(lock(private(cache)/'.lock'))
        discard_preview(workspace.work/'preview')
        if args.tests:
            remove_tree(workspace.work/'tests')
        if args.shared:
            for name in ('builds', 'runtimes'):
                remove_tree(workspace.shared/name)
    print('Cleaned development scratch. Profiles and reports retained.')


def execute(workspace, args):
    preview = workspace.work/'preview'
    if args.action == 'status':
        print(f'Workspace: {workspace.work}')
        describe(preview)
        return
    if args.action == 'stop':
        stop(preview)
        return
    purge = args.action == 'clean' and args.shared
    with lock(workspace.shared/'cache.lock', shared=not purge) as cache:
        if args.action == 'collaborate':
            with lock(workspace.work/'client.lock', shared=True) as client:
                return collaborate(preview, args.stdio, (cache, client))
        if args.action == 'setup':
            job = Path(tempfile.mkdtemp(dir=workspace.work, prefix='setup-'))
            try:
                workspace.checkout(job/'source')
                sdk = provision(workspace, job/'source', donor=args.donor, bootstrap=args.bootstrap,
                                optional=args.if_available)
                if sdk:
                    print(f'Development runtime ready: {sdk}')
                else:
                    print('Source only. To build the preview dependencies, run ./luma dev setup --bootstrap.')
            finally:
                remove_tree(job)
            return
        if args.action == 'test':
            with lock(workspace.work/'tests.lock') as testing:
                verify(workspace, args, (cache, testing))
            return
        with lock(workspace.work/'preview.lock') as lease:
            with lock(workspace.work/'client.lock'):
                if args.action == 'clean':
                    return clean(workspace, args)
                discard_preview(preview)
            record = {}
            prepare(workspace, private(preview), 'debug', args, record)
            write_json(preview/'build.json', record)
            flags = ['--with-remote-'+name for name in ('clipboard', 'files') if getattr(args, name)]
            start(workspace, preview, (cache, lease), flags)


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    args = parser().parse_args()
    try:
        return execute(Workspace(ROOT), args) or 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'luma dev: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
