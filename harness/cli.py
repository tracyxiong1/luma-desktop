"""Start Luma Desktop, run a benchmark or inspect recorded results."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import shlex
import time
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts.remote_idle_options import add_idle_options, idle_flags
from scripts.remote_password import default_path, set_password
from scripts.transfer_options import add_transfer_options, transfer_flags

from . import checkpoint
from .criteria import (CI, CI_RULES, CI_SUITES, DIRTY, FULL_RULES, PEER_PROBES, SUITES,
                       ci_checks, complete_probe, has_samples)
from .evaluate import PEERS, evaluate, status
from .report import environment, fmt, publish, read_baseline, resource_progress
from .travel import record_travel

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / '.local/verification'
CI_MAXIMA = {(probe, key, scope): (limit, minimum)
             for probe, key, scope, stat, limit, minimum in CI_RULES + FULL_RULES if stat == 'maximum'}
LATENCY = ('measure-latency.py --profile release --backend headless --viewer-mode hd '
           '--scales 2 --links rtt20-50mbps --samples 100 --input-kind ')
PRESETS = {
    'keyboard': LATENCY + 'keyboard',
    'pointer': LATENCY + 'pointer',
    'grid': 'verify-preview-recovery.py --vary-link --trace-grid --settle-grid --fixture-grid --hd-soak-seconds 6',
    'precision': 'verify-precision-scroll.py --rounds 4',
    'pair': ('measure-preview-scroll.py --chrome --tab --large-window --sidebar --cards '
             '--mbps 4 --trace-frames --memory-trace --hd --from-dock --trace-pointer --check-refinement 3 '
             '--check-cursor --line-wheel --trace-images --verify-adaptive-wheel --idle --web-input --matched-pane'),
    'sharpness': ('verify-preview-motion.py --mbps 2 --rtt-ms 90 --frame-input --long-grid '
                  '--grid-travel 576 --check-grid-refinement --trace-settings'),
    'resources': 'measure-idle-resources.py --profile release --connection-phases --seconds 15',
    'recovery': 'verify-preview-recovery.py --idle-recovery',
    'reliability': 'measure-workflows.py --scenario reliability',
    'apps': 'measure-workflows.py --scenario apps',
    'agent': 'measure-workflows.py --scenario agent',
}
PRESETS['x11vnc'] = PRESETS['pair'] + ' --peer x11vnc'
# A local KasmVNC installation is optional even for the full dependency suite.
PRESETS['kasm'] = PRESETS['pair'] + ' --peer kasm'
# An isolated Wayland comparison uses Sway's explicit axis scaling.
PRESETS['wayvnc'] = PRESETS['pair'] + ' --peer wayvnc --wayvnc-scroll-factor 2/3 --scroll-cycles 4'
PREFIXES = {'grid': 'preview-recovery', 'recovery': 'preview-recovery', 'pair': 'scroll-pair',
            'precision': 'precision-scroll',
            'sharpness': 'preview-motion', 'resources': 'idle-resources', 'latency': 'latency',
            'reliability': 'workflows', 'apps': 'workflows', 'agent': 'workflows'}


def checkout():
    def git(*args):
        return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=ROOT, text=True).strip()
    return dict(head=git('rev-parse', 'HEAD'), dirty=bool(git('status', '--porcelain')))


def fingerprint(patterns):
    digest = hashlib.sha256()
    for pattern in patterns:
        for path in sorted(ROOT.glob(pattern)):
            digest.update(str(path.relative_to(ROOT)).encode() + b'\x00')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def inputs(name):
    # Runtime changes are expected *between* builds. Probe changes are not.
    fixtures = ['scripts/network_fault.py', 'scripts/verify-session-profile.py', 'scripts/validation*.py',
                'scripts/verify-remote-input-integration.py',
                'scripts/browser_fixture.py', 'scripts/control_client.py', 'scripts/remote_measurement.py',
                'harness/metrics.py', 'harness/evaluate.py']
    if name == 'grid':
        fixtures += ['scripts/preview_grid.py', 'scripts/application_model.py', 'ui/icons/*.png']
    if name in SUITES['latency']:
        fixtures += ['tests/clients/render_probe.py', 'tests/clients/RenderProbe.qml', 'scripts/measurement_*.py',
                     'tests/clients/qt_bootstrap.py', 'scripts/display_lease.py', 'scripts/capture.py']
    if name in ('agent', 'reliability', 'apps'):
        fixtures += ['scripts/verify-codex-collaboration.py', 'scripts/verify-viewer-selection.py',
                     'scripts/verify-notes-recovery.py', 'scripts/verify-application-recovery.py',
                     'scripts/verify-window-placement.py', 'scripts/verify-session-lock.py']
    if name == 'precision':
        fixtures.append('scripts/measure-preview-scroll.py')
    if name in PEER_PROBES or name == 'precision':
        fixtures += ['scripts/peer_input.py', 'scripts/peer_trace.py', 'scripts/peer_desktop.py', 'scripts/peer_kasm.py',
                     'scripts/peer_resources.py', 'scripts/measure-idle-resources.py',
                     'ui/wallpapers/blue-hour.jpg', 'ui/wallpapers/tide.png']
    if name == 'wayvnc':
        fixtures.append('scripts/peer_wayvnc.py')
    elif name in PEER_PROBES:
        fixtures.append('scripts/display_lease.py')
    runtime = ['target/release/luma-compositor', '.local/remote/headless-capture', 'scripts/run-session.py',
               'scripts/application_*.py', 'scripts/appmenu_*.py', 'scripts/desktop_catalog.py',
               'scripts/gtk_menu_worker.py', 'scripts/dbus_menu_worker.py',
               'scripts/notification_service.py', 'scripts/portal_runtime.py', 'scripts/session_*.py',
               'scripts/portal_documents.py', 'scripts/desktop_package.py',
               'scripts/x11_client_identity.py', 'files/**/*.py', 'files/**/*.qml',
               'scripts/launcher_pinyin.py', 'settings/**/*.py', 'settings/**/*.qml', 'crates/**/*.rs',
               'scripts/remote_exporter.py', 'scripts/remote_files.py', 'scripts/collaborate.py',
               'scripts/collaboration_*.py', 'scripts/run-session.sh', 'remote/index.html', 'remote/style.css', 'ui/tokens.json',
               'scripts/workspace_qml.py', '.local/shell-qml.zip', 'src/luma/**/*.py', 'ui/Luma/*.qml',
               'remote/*.py', 'remote/*.js', 'remote/headless_capture.c', 'shell/*.py', 'shell/**/*.qml',
               'shell/**/*.qmlc']
    return dict(fixtures_sha256=fingerprint(fixtures), runtime_sha256=fingerprint(runtime))


def schedule(scenario, repeat, *, kasm=False):
    probes = SUITES.get(scenario, (scenario,)) + (('kasm',) if kasm else ())
    for i in range(repeat):
        for name in probes:
            yield name, name in PEER_PROBES and bool(i % 2)


def probe_command(name, *, luma_first=False, fixed_travel=False, xfce=False, pixel_notch=False,
                  peer_resources=False, guest_background=False, novnc_quality=None, scroll_clock='raf'):
    script, *args = PRESETS[name].split()
    if name in PEER_PROBES and scroll_clock != 'raf':
        args += ['--scroll-clock', scroll_clock]
    if name != 'kasm' and novnc_quality is not None:
        args += ['--novnc-quality', str(novnc_quality)]
    if pixel_notch or name in ('kasm', 'wayvnc'):
        args[args.index('--line-wheel')] = '--pixel-notch'
    if fixed_travel:
        args += ['--disable-smooth-scrolling', '--trace-reversals']
    if xfce or (peer_resources and name != 'wayvnc'):
        args.append('--xfce')
    if peer_resources:
        args.append('--peer-resources')
    if name in PEER_PROBES and not guest_background:
        args.append('--local-guest')
    if luma_first:
        args.append('--luma-first')
    return ['python', '-B', 'scripts/' + script, *args]


def qt_identity():
    # scripts/env.sh can select a workspace build without changing the
    # active .local/qt-wayland symlink. Include the selected build manifest.
    builds = ROOT / '.local/qt-wayland-builds'
    selection = builds / 'workspace-selection'
    prefix = ROOT / '.local/qt-wayland'
    override = os.getenv('LUMA_QT_RUNTIME_PREFIX')
    if override:
        prefix = Path(override)
    elif selection.is_file() and os.getenv('LUMA_ENV_ROOT') != str(ROOT):
        fields = selection.read_text().splitlines()
        if (len(fields) == 2 and fields[0] == str(prefix.resolve()) and
                fields[1].startswith('build-') and Path(fields[1]).name == fields[1]):
            prefix = builds / fields[1] / 'runtime'
    manifest = prefix / 'build.json'
    return checkpoint.digest([override, str(prefix.resolve()),
                              hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.is_file() else None])


def run_identity(selection, plan, host, baseline):
    commands = [[name, probe_command(name, **options)] for name, options in plan]
    sources = {}
    for name, command in commands:
        if name not in sources:
            sources[name] = dict(verifier_sha256=hashlib.sha256((ROOT / command[2]).read_bytes()).hexdigest(),
                                 **inputs(name))
    return dict(selection=selection, commands=commands, environment=host, checkout=checkout(), qt=qt_identity(),
                inputs=sources, baseline=checkpoint.digest(baseline), harness=fingerprint([
                    'harness/*.py', 'scripts/env.sh', 'scripts/qt_runtime.py', '.local/qt-wayland-builds/workspace-selection']),
                workspace=str(ROOT.resolve()), viewer=os.getenv('LUMA_TEST_CHROMIUM'))


# Retain the benchmark lock in the shell until the probe exits. A signal
# sent just to the parent must not turn a late assertion into a free retry.
PROBE_SHELL = '''
umask 077
unset PYTHONOPTIMIZE
receipt=$1
shift
(source scripts/env.sh && exec "$@")
code=$?
printf '%s\\n' "$code" > "$receipt.new" && mv -- "$receipt.new" "$receipt" || exit 125
exit "$code"
'''


def load_average():
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


def shell_qml_seeded(directory, kind):
    # The same archive may be accepted in one checkout and ignored in a copy.
    # Retain only this flag from the private session manifest.
    if kind in ('latency', 'resources'):
        folder = directory
    elif kind in ('apps', 'agent', 'reliability'):
        folder = directory / 'session'
    else:
        folder = directory / 'live'
    try:
        data = json.loads((folder / 'session.json').read_bytes())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and type(data.get('shell_qml_seeded')) is bool:
        return data['shell_qml_seeded']
    return None


def probe_assertion(log, verifier):
    # A pair can write both results before its final assertions. Publish only
    # the verifier's own source location, never exception details or log text.
    prefix = f'  File "{verifier}", line '
    active, site = False, None
    with log.open(errors='replace') as stream:
        for line in stream:
            if line.startswith('Traceback (most recent call last):'):
                active, site = True, None
            elif active and line.startswith('  File '):
                number = line.removeprefix(prefix).partition(',')[0].strip()
                site = number if number.isascii() and number.isdecimal() and len(number) <= 7 else None
            elif not line[0].isspace():
                if not active or line.partition(':')[0].strip() != 'AssertionError':
                    site = None
                active = False
    if site and not active:
        return f'probe assertion failed at {verifier.name}:{site}'


def launch(name, output, *, lock=None, **options):
    command = probe_command(name, **options)
    verifier = ROOT / command[2]
    digest = hashlib.sha256(verifier.read_bytes()).hexdigest()
    RUNS.mkdir(parents=True, exist_ok=True)
    before = checkout()
    sources = inputs(name)
    log = output / 'probe.log'
    receipt = output / 'probe.exit'
    start = output / 'probe.start'
    metadata = dict(probe=name, command=command, directory=str(output.resolve()), checkout_before=before,
                    verifier_sha256=digest, **sources)
    recovered = receipt.is_file()
    if recovered:
        # An earlier launcher exited between child completion and publication.
        # Read the same attempt, including its original exit and raw evidence.
        elapsed = max(0, (receipt.stat().st_mtime_ns - start.stat().st_mtime_ns) / 1e9)
    else:
        load_before = load_average()
        started = time.monotonic()
        with log.open('xb') as stream:
            checkpoint.write(start, metadata)
            proc = subprocess.run(['bash', '-c', PROBE_SHELL, 'luma', str(receipt), *command],
                                  cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, check=False,
                                  pass_fds=(lock.fileno(),) if lock else ())
        if not receipt.exists():
            checkpoint.write(receipt, proc.returncode)
        elapsed = time.monotonic() - started
        load_after = load_average()
    code = json.loads(receipt.read_text())
    if (type(code) is not int or (not recovered and code != proc.returncode)
            or json.loads(start.read_text()) != metadata):
        raise ValueError('inconsistent probe receipt')
    after = checkout()
    # Use only the directory printed by our own child. Other agents can be
    # writing newer results under the same verification root.
    kind = 'latency' if name in SUITES['latency'] else name
    if name in PEER_PROBES:
        kind = 'pair'
    prefix = PREFIXES[kind] + '-'
    with log.open(errors='replace') as lines:
        directory = next((Path(line.strip()) for line in lines
                          if line.startswith(str(RUNS / prefix)) and Path(line.strip()).parent == RUNS), None)
    report = evaluate(directory or output / 'result.json', code, kind)
    record_travel(report)
    report.update(command=command, verifier_sha256=digest, checkout_before=before, checkout_after=after,
                  probe=name, elapsed_s=round(elapsed, 3), **sources)
    if directory is not None and (seeded := shell_qml_seeded(directory, kind)) is not None:
        report['shell_qml_seeded'] = seeded
    if recovered:
        report['recovered_exit'] = True
    elif load_before is not None and load_after is not None:
        # Shared host pressure helps explain scheduling outliers. Keep it
        # separate from the machine identity, budgets and desktop CPU use.
        report['host_load_1m'] = dict(before=load_before, after=load_after)
    # A verifier can stop at an assertion before writing result.json. Keep a
    # pointer to the original failure without copying the log into CI output.
    if code:
        report['probe_log'] = str(log)
        if reason := probe_assertion(log, verifier):
            report['issues'].append(reason)
    if kind == 'latency' and any(metric['key'] != name for metric in report['metrics']):
        report['missing'].append('unexpected input kind')
        report['metrics'] = []
    if digest != hashlib.sha256(verifier.read_bytes()).hexdigest() or sources != inputs(name):
        report['missing'].append('runtime or verifier changed during the measurement')
    if before != after:
        report['missing'].append('checkout changed during the measurement')
    elif before['dirty']:
        report['missing'].append(DIRTY)
    if kind == 'pair' and report['missing'] and not report.get('peer'):
        # An interrupted probe can save just the first endpoint. Its absent
        # settings tell us nothing about the order, clock or image quality.
        return report
    if kind == 'pair' and (report.get('luma_order') != (1 if options.get('luma_first') else 2)
                           or report.get('peer') != PEERS[PEER_PROBES[name]]):
        report['missing'].append('peer or order mismatch')
    if name == 'wayvnc' and report.get('scroll_cycles') != 4:
        report['missing'].append('expected four continuous WayVNC scroll cycles')
    if kind == 'pair' and report.get('scroll_clock', 'raf') != options.get('scroll_clock', 'raf'):
        report['missing'].append('scroll clock mismatch')
    if (name != 'kasm' and options.get('novnc_quality') is not None
            and report.get('novnc_quality') != options['novnc_quality']):
        report['missing'].append('noVNC quality mismatch')
    if kind == 'pair' and options.get('peer_resources') and not report.get('peer_resources'):
        report['missing'].append('missing resource comparison')
    if kind == 'pair' and not status(report) and not complete_probe(report):
        report['missing'].append('incomplete paired measurements or unmatched scroll travel')
    return report


def desktop_command(args):
    flags = ['--direct-desktop', '--with-xwayland', '--with-ime', '--with-x11-ime']
    if args.password_file:
        flags.extend(['--remote-password-file', str(args.password_file.expanduser().absolute())])
    if args.remote_port is not None:
        flags.extend(['--remote-port', str(args.remote_port)])
    flags.extend(args.idle_flags)
    if args.with_lock_screen:
        flags.append('--with-lock-screen')
    if args.session_locker is not None:
        flags.extend(['--session-locker', str(args.session_locker.expanduser().absolute())])
    if args.remote_lock_on_leave:
        flags.append('--remote-lock-on-leave')
    if args.agent_browser:
        flags.extend(['--agent-browser', str(args.agent_browser.expanduser().absolute())])
    if args.agent_documents:
        flags.append('--agent-documents')
    if args.collaboration_browser:
        flags.extend(['--chromium-executable', str(args.collaboration_browser.expanduser().absolute()),
                      '--collaboration-browser'])
    if args.low_bandwidth:
        flags.append('--low-bandwidth')
    if args.recover_exporter:
        flags.append('--recover-exporter')
    for name in ('session_profile', 'output_dir'):
        path = getattr(args, name)
        if path is not None:
            flags.extend(['--' + name.replace('_', '-'), str(path.expanduser().absolute())])
    if args.restore_apps:
        flags.append('--restore-apps')
    if args.restore_documents:
        flags.append('--restore-documents')
    for feature in ('widgets', 'screen_keyboard', 'usage_time'):
        if getattr(args, feature):
            flags.append('--with-' + feature.replace('_', '-'))
    flags.extend(transfer_flags(args, session=True))
    if args.audio:
        flags.append('--with-remote-audio')
    if args.installed_bundle:
        store, name = args.installed_bundle
        return ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store',
                str(Path(store).expanduser().absolute()), 'launch', '--bundle', name, '--', *flags]
    return [str(ROOT/'scripts/run-session.sh'), '--profile', 'release', *flags]


def benchmark_plan(bench, args):
    if args.resume and args.dry_run:
        bench.error('--resume cannot be combined with --dry-run')
    if args.summary and args.scenario not in CI_SUITES:
        bench.error('--summary is only available for ci and ci-full')
    if args.native_scroll and args.scenario not in ('peers', 'all'):
        bench.error('--native-scroll is only available for peers and all')
    if args.kasm and args.scenario not in ('peers', 'all'):
        bench.error('--kasm is only available for peers and all')
    if (args.xfce or args.peer_resources) and not set(SUITES.get(args.scenario, (args.scenario,))).intersection(PEER_PROBES):
        bench.error('--xfce and --peer-resources need a VNC comparison')
    if args.guest_background and not args.peer_resources:
        bench.error('--guest-background requires --peer-resources')
    if args.scenario == 'wayvnc' and args.xfce:
        bench.error('WayVNC requires its own Sway desktop')
    if args.scroll_clock and args.scenario not in ('peers', 'wayvnc'):
        bench.error('--scroll-clock is only available for peers and wayvnc')
    if args.scroll_clock == 'timer' and args.scenario != 'wayvnc':
        bench.error('--scroll-clock timer is only available for wayvnc')
    if args.scroll_clock == 'paced' and args.native_scroll:
        bench.error('--scroll-clock paced requires fixed travel and excludes --native-scroll')
    if args.novnc_quality is not None and args.scenario not in ('peers', 'all', 'scroll', 'x11vnc', 'pair', 'wayvnc'):
        bench.error('--novnc-quality requires a noVNC comparison')
    if args.scenario == 'wayvnc' and args.novnc_quality is None:
        args.novnc_quality = 6
    if args.repeat is None:
        args.repeat = 4 if args.scenario in ('peers', 'wayvnc') else 1
    if not 1 <= args.repeat <= 100:
        bench.error('--repeat must be in 1..100')
    fixed = args.scenario in ('peers', 'all', 'wayvnc') and not args.native_scroll
    return [(name, dict(luma_first=first, fixed_travel=fixed, xfce=args.xfce,
                        pixel_notch=args.kasm, peer_resources=args.peer_resources,
                        guest_background=args.guest_background, novnc_quality=args.novnc_quality,
                        scroll_clock=args.scroll_clock or 'raf')
             if name in PEER_PROBES else {})
            for name, first in schedule(args.scenario, args.repeat, kasm=args.kasm)]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('dev', 'release', 'agent', 'skill'):
        return os.execv('/usr/bin/python3', ['/usr/bin/python3', '-B', str(ROOT/'scripts'/f'{argv[0]}.py'), *argv[1:]])
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('dev', help='prepare, start, test or clean an isolated worktree preview')
    sub.add_parser('release', help='plan, publish or verify a Devbox release (maintainers)')
    sub.add_parser('agent', help='manage isolated desktops and open the local operator dashboard')
    sub.add_parser('skill', help='locate, install or update the optional Luma Desktop skill')
    password = sub.add_parser('password', help='set or rotate a private viewer access password')
    password.add_argument('operation', choices=['set'])
    password.add_argument('--file', type=Path, default=default_path(), help='private verifier file')
    desktop = sub.add_parser('desktop', help='start the HD desktop with XWayland and Chinese input',
                             allow_abbrev=False)
    login = desktop.add_mutually_exclusive_group()
    login.add_argument('--password', dest='password_file', action='store_const', const=default_path(),
                       help='allow password login after ./luma password set')
    login.add_argument('--password-file', type=Path, help='use a specific Luma password verifier')
    desktop.add_argument('--remote-port', type=int, help='fixed loopback port for the viewer')
    add_idle_options(desktop)
    locking = desktop.add_mutually_exclusive_group()
    locking.add_argument('--with-lock-screen', action='store_true',
                         help='enable Super+L using the built-in PAM lock screen')
    locking.add_argument('--session-locker', type=Path, metavar='PATH',
                         help='enable Super+L using this trusted foreground Wayland lock program')
    desktop.add_argument('--remote-lock-on-leave', action='store_true',
                         help='lock after the remote controller leaves (requires --with-lock-screen or --session-locker)')
    desktop.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                         help='launch one named bundle without changing the active version')
    desktop.add_argument('--session-profile', type=Path, help='reuse private settings and data across logins')
    desktop.add_argument('--collaboration-browser', type=Path, metavar='PATH',
                         help='offer a session Chromium with accessible tab and focus identities')
    desktop.add_argument('--agent-browser', type=Path, metavar='PATH',
                         help='enable separate managed Chromium contexts with scoped tab and visible DOM access')
    desktop.add_argument('--agent-documents', action='store_true',
                         help='allow the controller to read text from focused Notes and rows from active Files')
    desktop.add_argument('--restore-apps', action='store_true',
                         help='reopen supported apps in a saved session profile')
    desktop.add_argument('--restore-documents', action='store_true',
                         help='remember and reopen supported local documents opened through Files')
    desktop.add_argument('--output-dir', type=Path, help='new directory for this run and its private remote-url')
    desktop.add_argument('--low-bandwidth', action='store_true', help='start with HD off and allow switching it on in the viewer')
    desktop.add_argument('--recover-exporter', action='store_true',
                         help='allow two supervised Headless capture replacements per Core generation')
    desktop.add_argument('--widgets', action='store_true', help='show the built-in clock and uptime widgets')
    desktop.add_argument('--screen-keyboard', action='store_true', help='show the on-screen keyboard button')
    desktop.add_argument('--usage-time', action='store_true', help='offer local app usage controls in Settings')
    add_transfer_options(desktop)
    desktop.add_argument('--audio', action='store_true', help='offer audio playback in the browser')
    desktop.add_argument('--dry-run', action='store_true', help='print the command without starting a session')
    collaborate = sub.add_parser('collaborate', help='check or join one private local desktop', allow_abbrev=False)
    collaborate.add_argument('session', type=Path, help='the selected run directory, never a URL or token')
    collaborate.add_argument('--stdio', action='store_true',
                             help='accept JSON lines in a private viewer (status, watch, request, withdraw, '
                                  'allow, decline, connect, inspect, wait, capture, annotate, click, scroll, key, type, '
                                  'capabilities, window.*, browser.*, needs_human, resume, return, '
                                  'reclaim, stop, stop-sharing, disconnect, exit)')
    matrix = sub.add_parser('peer-matrix', help='run 11 comparison groups (128 pairs) and rank them')
    matrix.set_defaults(scenario='peer-matrix', summary=None)
    matrix.add_argument('--dry-run', action='store_true', help='print the 11 standalone benchmark commands')
    matrix.add_argument('--resume', type=Path, help='continue one interrupted comparison matrix')
    ranking = sub.add_parser('rank', help='summarize leads and targets across local peer runs')
    ranking.add_argument('paths', nargs='+', type=Path, help='peers or wayvnc run directories or report.json files')
    ranking.add_argument('--json', action='store_true', help='write the summary as JSON to stdout')
    replay = sub.add_parser('report', help='read existing result.json files offline')
    replay.add_argument('paths', nargs='+', type=Path)
    for action, help_text in [('compare', 'compare two local benchmark runs, including working copies'),
                              ('gate', 'require complete clean runs and fail on a regression')]:
        command = sub.add_parser(action, help=help_text)
        command.add_argument('baseline', type=Path)
        command.add_argument('candidate', type=Path)
    bench = sub.add_parser('bench', help='launch an isolated measurement; source scripts/env.sh automatically')
    bench.add_argument('scenario', choices=[*SUITES, *PRESETS])
    bench.add_argument('--dry-run', action='store_true')
    bench.add_argument('--repeat', type=int, help='run the entire selection N times (peers and wayvnc default to 4, others 1)')
    bench.add_argument('--baseline', type=Path, help='compare matched probes from a previous harness run')
    bench.add_argument('--resume', type=Path, help='continue an interrupted local benchmark with the same arguments')
    bench.add_argument('--summary', type=Path, help='write only fixed CI budget results to this file (ci and ci-full)')
    bench.add_argument('--kasm', action='store_true', help='add the KasmVNC viewer and use 50 px notches on all peers')
    bench.add_argument('--novnc-quality', type=int, choices=range(10),
                       help='set JPEG quality for peers using noVNC (0–9, WayVNC defaults to 6)')
    bench.add_argument('--scroll-clock', choices=('raf', 'timer', 'paced'),
                       help='peers and wayvnc wheel dispatch via frames (default) or fixed 25 Hz, relative timer for wayvnc only')
    bench.add_argument('--peer-resources', action='store_true',
                       help='compare idle CPU, PSS and downlink for 15 seconds with Xfce or WayVNC on Sway')
    bench.add_argument('--guest-background', action='store_true',
                       help='retain normal Chrome background networking for a separate idle resource comparison')
    bench.add_argument('--xfce', action='store_true', help='run VNC peers with a private Xfce desktop')
    bench.add_argument('--native-scroll', action='store_true',
                       help='retain guest Chrome scroll animation in peers/all (always enabled for individual X11 peers)')
    args = parser.parse_args(argv)
    if args.action == 'rank':
        from .ranking import print_ranks, rank
        try:
            result = rank(args.paths)
        except (OSError, ValueError) as error:
            ranking.error(str(error))
        if args.json:
            print(json.dumps(result, allow_nan=False))
        else:
            print_ranks(result)
        return 2 if result['excluded'] else 0
    if args.action == 'password':
        try:
            set_password(args.file)
        except (ValueError, OSError) as error:
            password.error(str(error))
        print('Access password saved. Gateways using this file will restart.')
        return 0
    if args.action == 'collaborate':
        python = str(ROOT/'.local/venv/bin/python') if args.stdio else sys.executable
        if not Path(python).is_file():
            collaborate.error('prepare the workspace Python and Playwright runtime before using --stdio')
        return os.execv(python, [python, '-B', str(ROOT/'scripts/collaborate.py'),
                                 str(args.session.expanduser().absolute()), *(['--stdio'] if args.stdio else [])])
    if args.action == 'desktop':
        args.idle_flags = idle_flags(desktop, args)
        if args.installed_bundle and args.password_file:
            desktop.error('password access requires a source checkout')
        if args.remote_port is not None and not 1 <= args.remote_port <= 65535:
            desktop.error('--remote-port must be between 1 and 65535')
        if args.remote_lock_on_leave and not args.with_lock_screen and args.session_locker is None:
            desktop.error('--remote-lock-on-leave requires --with-lock-screen or --session-locker PATH')
        if args.session_profile is None:
            for option in ('restore_apps', 'restore_documents'):
                if getattr(args, option):
                    desktop.error('--' + option.replace('_', '-') + ' requires --session-profile')
        command = desktop_command(args)
        if args.dry_run:
            print(shlex.join(command))
            return 0
        return os.execv(command[0], command)
    baseline = None
    series = None
    if args.action == 'peer-matrix':
        from .peer_matrix import PeerMatrix
        if args.resume and args.dry_run:
            matrix.error('--resume cannot be combined with --dry-run')
        series = PeerMatrix(bench, benchmark_plan)
        if args.dry_run:
            series.preview()
            return 0
        plan = series.plan
    elif args.action == 'bench':
        plan = benchmark_plan(bench, args)
        if args.dry_run:
            for name, options in plan:
                print('source scripts/env.sh && ' + shlex.join(probe_command(name, **options)))
            return 0
    try:
        if getattr(args, 'baseline', None):
            baseline = read_baseline(args.baseline)
        if args.action in ('compare', 'gate'):
            candidate = read_baseline(args.candidate)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    store = ROOT / '.local/harness'
    store.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    reports = []
    if args.action in ('bench', 'peer-matrix'):
        command_parser = matrix if series else bench
        with (store / 'bench.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error('another harness benchmark is running')
            host = environment()
            try:
                identity = run_identity(args.scenario, plan, host, baseline)
                output, started, reports = checkpoint.open_run(store, args.resume, identity, started, RUNS)
                if series and (output / 'matrix.json').exists():
                    matrix.error('comparison matrix already complete')
                if args.summary:
                    # An accepted run owns this path. On interruption it must
                    # not advertise a previous run's result to CI readers.
                    args.summary.parent.mkdir(parents=True, exist_ok=True)
                    checkpoint.write(args.summary, dict(schema=1, code=2, checks=[]))
            except (OSError, ValueError) as error:
                command_parser.error(str(error))
            print(output, flush=True)

            def export():
                if series:
                    try:
                        return series.update(output, started, reports, host)
                    except (OSError, ValueError) as error:
                        matrix.error(str(error))
                return publish(output, started, reports, host, baseline, planned=len(plan),
                               selection=args.scenario, strict=args.scenario in CI_SUITES, summary_path=args.summary)

            if args.resume:
                print(f'Restored {len(reports)}/{len(plan)} completed probes', file=sys.stderr, flush=True)
                if series or len(reports) == len(plan):
                    document = export()
            # The next probe after a restore can be anywhere in the plan.
            preview = args.scenario == 'ci-full'
            checked = len(CI) if preview else 0
            warned = set()
            for i, (name, options) in enumerate(plan[len(reports):], len(reports) + 1):
                if preview and len(reports) >= len(CI):
                    warned = describe_ci_preview(reports)
                    preview = False
                if args.scenario in CI_SUITES:
                    while checked < len(reports):
                        describe_ci_maxima(args.scenario, reports, checked, warned)
                        checked += 1
                try:
                    slot = checkpoint.slot(output, i, name, len(plan))
                    folder, prior = checkpoint.next_attempt(slot)
                    folder.mkdir(mode=0o700, exist_ok=True)
                except (OSError, ValueError) as error:
                    command_parser.error(str(error))
                print(f'[{i}/{len(plan)}] {name} · {folder / "probe.log"}', file=sys.stderr, flush=True)
                try:
                    report = launch(name, folder, lock=lock, **options)
                except (OSError, ValueError) as error:
                    command_parser.error(str(error))
                if prior:
                    report['interrupted_attempts'] = prior
                checkpoint.record(output, i, report)
                reports.append(report)
                document = export()
                describe(report)
            if series:
                try:
                    return series.finish(output)
                except (OSError, ValueError) as error:
                    matrix.error(str(error))
    elif args.action in ('compare', 'gate'):
        output = Path(tempfile.mkdtemp(dir=store, prefix=args.action + '-'))
        reports = candidate['reports']
        document = publish(output, candidate['started_utc'], reports, candidate['environment'], baseline,
                           selection=candidate.get('selection'), strict=args.action == 'gate')
    else:
        output = Path(tempfile.mkdtemp(dir=store, prefix='report-'))
        reports = [evaluate(path) for path in args.paths]
        for report in reports:
            record_travel(report)
        document = publish(output, started, reports)
        for report in reports:
            describe(report)
    codes = {status(r) for r in reports}
    if args.action != 'report':
        for row in document['summary']:
            delta = ''
            if baseline:
                delta = f"  Δ {row['delta']:+.2f}" if 'delta' in row else '  incomparable'
                if row.get('reference_only'):
                    delta += '  peer reference'
                elif row.get('regression'):
                    delta += '  regression'
            print(f"{row['key']} · {row['scope']} · {row['stat']} {fmt(row['value'])} {row['unit']}{delta}")
        for reason in document.get('comparison_missing', ()):
            print('incomparable', reason)
            codes.add(2)
        if baseline and (not document['summary'] or any('delta' not in r for r in document['summary'])):
            codes.add(2)
    for key in ('gate', 'leaderboard'):
        if verdict := document.get(key):
            codes.add(verdict['code'])
            print(key, ('PASS', 'FAIL', 'INCONCLUSIVE')[verdict['code']])
            for msg in dict.fromkeys(verdict['missing'] + verdict.get('failures', [])):
                print('  ', msg)
            for check in verdict['checks']:
                if key == 'leaderboard' or not check['passed']:
                    print('  ', check['key'], check.get('scope', ''), check['stat'], fmt(check['value']),
                          check['unit'], 'limit', fmt(check['limit']), check.get('peers', ''))
            if resources := verdict.get('resources'):
                print('idle resource goals', resource_progress(resources), '(separate from interaction targets)')
                for item in resources:
                    print('  ', item['key'], fmt(item['value']), item['unit'], 'peer minimum', fmt(item['lowest']),
                          'gap', format(item['gap'], '+.4g'), 'met' if item['gap'] <= 0 else 'above target')
    print(output / 'index.html', flush=True)
    return 1 if 1 in codes else max(codes)


def describe_ci_preview(reports):
    """Show first-round fixed budgets without publishing a partial gate or comparing baselines."""
    checks, missing = ci_checks(dict(selection='ci', reports=reports[:len(CI)]))
    failed = [check for check in checks if not check['passed']]
    lines = [f'ci-full first-round preview · {len(CI_RULES)} fixed budgets · '
             f'{len(checks) - len(failed)} within limits, {len(failed)} failed, '
             f'{len(CI_RULES) - len(checks)} missing · final gate pending']
    for check in failed:
        lines.append(f"  failed · {check['key']} · {check['scope']} · {check['stat']} "
                     f"{check['value']} {check['unit']} · limit {check['limit']} {check['unit']}")
    lines.extend(f'  missing · {issue}' for issue in missing)
    print('\n'.join(lines), file=sys.stderr, flush=True)
    return {(c['probe'], c['key'], c['scope']) for c in failed if c['stat'] == 'maximum'}


def describe_ci_maxima(selection, reports, index, warned):
    """A later sample can lower a percentile, but cannot lower a maximum."""
    report = reports[index]
    if status(report) or not complete_probe(report):
        return
    probe = report['probe']
    for metric in report['metrics']:
        budget = probe, metric['key'], metric['scope']
        if budget in warned or budget not in CI_MAXIMA:
            continue
        limit, minimum = CI_MAXIMA[budget]
        peak = max(metric['values'])
        if peak <= limit:
            continue
        # A missing sample in another round leaves this budget unscored.
        if any(not has_samples(r, metric['key'], metric['scope'], minimum)
               for r in reports if r['probe'] == probe):
            continue
        warned.add(budget)
        unit = metric['unit']
        print(f"{selection} probe {index + 1} · {probe} · {metric['key']} · {metric['scope']} · "
              f"maximum {peak} {unit} > {limit} {unit} · final gate pending", file=sys.stderr, flush=True)


def describe(report):
    print(report['source'], report['execution'], report['diagnosis'], flush=True)
    if load := report.get('host_load_1m'):
        print(f"   host load (1 min) {load['before']} → {load['after']}")
    if report.get('probe_log'):
        print(f"   exit {report['exit_code']} · {report['probe_log']}")
    for endpoint, trace in report.get('page_travel', {}).items():
        if trace['positions'] is None:
            print(f'   {endpoint} · sampled positions unavailable')
        elif trace['positions'] != trace['wheel']:
            print(f"   {endpoint} · sampled travel differs by leg · wheel {sum(map(abs, trace['wheel'])):g} CSS px, "
                  f"positions {sum(map(abs, trace['positions'])):g} CSS px")
    for note in report['issues'] + report['missing']:
        print('  ', note)
