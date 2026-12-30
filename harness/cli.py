"""Start Luma Desktop, run a benchmark or inspect recorded results."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
from html import escape
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts.remote_idle_options import add_idle_options, idle_flags
from scripts.remote_password import default_path, set_password
from scripts.transfer_options import add_transfer_options, transfer_flags

from .evaluate import STALL_MS, evaluate, status

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / '.local/verification'
PRESETS = {
    'grid': 'verify-preview-recovery.py --vary-link --trace-grid --hd-soak-seconds 6',
    'pair': ('measure-preview-scroll.py --chrome --tab --large-window --sidebar --cards '
             '--mbps 4 --trace-frames --hd --from-dock --trace-pointer --check-refinement 3 '
             '--check-cursor --line-wheel --trace-images'),
}
LABELS = ['本次未见异常', '发现问题', '证据不足']


def checkout():
    def git(*args):
        return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=ROOT, text=True).strip()
    return dict(head=git('rev-parse', 'HEAD'), dirty=bool(git('status', '--porcelain')))


def launch(name, output):
    script, *args = PRESETS[name].split()
    command = ['python', '-B', 'scripts/' + script, *args]
    verifier = ROOT / 'scripts' / script
    digest = hashlib.sha256(verifier.read_bytes()).hexdigest()
    RUNS.mkdir(parents=True, exist_ok=True)
    before = checkout()
    log = output / 'probe.log'
    with log.open('xb') as stream:
        proc = subprocess.run(['bash', '-c', 'source scripts/env.sh && exec "$@"', 'luma', *command],
                              cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, check=False)
    after = checkout()
    # Use only the directory printed by our own child. Other agents can be
    # writing newer results under the same verification root.
    prefix = 'preview-recovery-' if name == 'grid' else 'scroll-pair-'
    with log.open(errors='replace') as lines:
        directory = next((Path(line.strip()) for line in lines
                          if line.startswith(str(RUNS / prefix)) and Path(line.strip()).parent == RUNS), None)
    report = evaluate(directory or output / 'result.json', proc.returncode, name)
    report.update(command=command, verifier_sha256=digest, checkout_before=before, checkout_after=after)
    if digest != hashlib.sha256(verifier.read_bytes()).hexdigest():
        report['missing'].append('verifier changed during the measurement')
    if before != after or before['dirty']:
        report['missing'].append('checkout changed or dirty; build provenance unverified')
    return report


def render(reports):
    yield """<!doctype html><html lang="zh"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Luma · 滚动诊断</title>
    <style>body{font:16px/1.6 system-ui;color:#183249;background:#eff4f9;max-width:960px;margin:4% auto;padding:1em}
    article{background:white;padding:1.4em;margin:1em 0;border-radius:16px;overflow-wrap:anywhere}
    table{width:100%;text-align:right;font-variant-numeric:tabular-nums;border-collapse:collapse}
    td,th{padding:.45em;border-bottom:1px solid #ddd}td:first-child,th:first-child{text-align:left}
    h2{margin:0}small{color:#526475}.s1{color:#aa321d}.s2{color:#875205}</style>
    <h1>Luma · 滚动诊断</h1>"""
    yield f'<p>单次观测，连续变化间隔超过 {STALL_MS} ms 时提示。首变单列。未验证物理显示延迟或统计显著性。</p>'
    for r in reports:
        code = status(r)
        yield f'<article><h2 class="s{code}">{LABELS[code]}</h2>'
        execution = {'passed': '通过', 'failed': '失败', 'unknown': '未知'}[r['execution']]
        yield f'<p>原脚本执行结果 {execution} · {escape(r["source"])}</p>'
        if r['samples']:
            yield '<table><tr><th>样本</th><th>首变 ms</th><th>连续 P95 ms</th><th>最长间隔 ms</th><th>连续中位数 ms</th><th>画面变化次数</th></tr>'
            for row in r['samples']:
                yield '<tr>' + ''.join(f'<td>{escape(str(v) if v is not None else "—")}</td>' for v in row) + '</tr>'
            yield '</table>'
        for message in r['issues'] + r['missing']:
            yield f'<p>{escape(message)}</p>'
        if r['execution'] == 'unknown':
            yield '<p>未取得最终执行结果，不能确认所有断言通过。</p>'
        yield f'<small>SHA-256 {escape(r.get("sha256", "—"))}</small></article>'
    yield '</html>'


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
    replay = sub.add_parser('report', help='read existing result.json files offline')
    replay.add_argument('paths', nargs='+', type=Path)
    bench = sub.add_parser('bench', help='launch an isolated measurement; source scripts/env.sh automatically')
    bench.add_argument('scenario', choices=PRESETS)
    bench.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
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
    if args.action == 'bench' and args.dry_run:
        print('source scripts/env.sh && python -B scripts/' + PRESETS[args.scenario])
        return 0
    store = ROOT / '.local/harness'
    store.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    if args.action == 'bench':
        with (store / 'bench.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error('another harness benchmark is running')
            output = Path(tempfile.mkdtemp(dir=store, prefix='bench-'))
            print(output / 'probe.log', file=sys.stderr, flush=True)
            reports = [launch(args.scenario, output)]
    else:
        reports = [evaluate(p) for p in args.paths]
        output = Path(tempfile.mkdtemp(dir=store, prefix='report-'))
    for r in reports:
        r['diagnosis'] = ['clear', 'flagged', 'inconclusive'][status(r)]
        print(r['source'], r['execution'], r['diagnosis'])
        for note in r['issues'] + r['missing']:
            print('  ', note)
    document = dict(schema=1, started_utc=started, stall_ms=STALL_MS, reports=reports)
    (output / 'report.json').write_text(json.dumps(document, indent=2, ensure_ascii=False) + '\n')
    (output / 'index.html').write_text('\n'.join(render(reports)))
    print(output / 'index.html')
    codes = {status(r) for r in reports}
    return 1 if 1 in codes else max(codes)
