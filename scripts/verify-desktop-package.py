#!/usr/bin/env python3
"""Trace a named, installed Shell and Files across a supervised Shell restart."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from releasectl import Releases
from validation import shell_receipts_source, supervised_shell_entry, wait
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
BUNDLE = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))


def inspect(trace, product, pid, app, module, legacy):
    BUNDLE['verify_qt'](pid, product, f'{app}/main.py')
    # A rejected lookup is not evidence of a load. Match only successful opens.
    # Qt's QML loader can open its sources on another thread.
    lines = []
    for task in Path('/proc', str(pid), 'task').iterdir():
        path = trace.with_suffix(f'.{task.name}')
        if path.is_file():
            lines.extend(path.read_text(errors='replace').splitlines())
    opened = {Path(match[1]) for line in lines
              if (match := re.search(r'openat\([^,]+, "([^"]+)", .*\)\s+= \d+$', line))}
    opened = {path.resolve() if path.is_absolute() else (product/path).resolve() for path in opened}
    qml = product/app/f'{app.capitalize()}.qml'
    if qml.with_suffix('.qmlc') in opened:
        qml = qml.with_suffix('.qmlc')
    assert qml in opened, 'missing application QML'
    shared = [path for path in opened if path.is_relative_to(product/'ui/Luma')
              and path.suffix in ('.qml', '.qmlc')]
    assert shared, 'missing shared QML'
    evidence = dict(pid=pid, qml=str(qml.relative_to(product)), shared_qml_count=len(shared))
    menu = product/'shell/DockMenuControls.qml'
    if app == 'shell' and menu.is_file():
        if menu.with_suffix('.qmlc') in opened:
            menu = menu.with_suffix('.qmlc')
        assert menu in opened, 'missing installed Dock menu controls'
        evidence['dock_menu_controls'] = str(menu.relative_to(product))
    if app == 'shell' and supervised_shell_entry(product) == 'shell/launch.py':
        # Checked-hash caches still require a read of the sibling source.
        main = product/'shell/main.py'
        caches = [path for path in opened if path.parent == main.parent/'__pycache__'
                  and path.match('main.*.pyc')]
        assert main in opened and len(caches) == 1
        with caches[0].open('rb') as stream:
            assert stream.read(8)[4:] == b'\x03\0\0\0', 'expected a checked-hash cache'
        evidence['shell_cache'] = str(caches[0].relative_to(product))
    if not legacy:
        package, = (product/'.local/venv/lib').glob('python*/site-packages/luma')
        source = package/app/f'{module}.py'
        assert source in opened or any(path.parent == source.parent/'__pycache__'
                                       and path.match(f'{module}.*.pyc') for path in opened)
        assert not any(path.is_relative_to(ROOT/'src/luma') for path in opened)
        evidence['module'] = str(source.relative_to(product))
        bridge = product/shell_receipts_source(product)
        if bridge.is_relative_to(package):
            assert bridge in opened, f'missing installed input receipts for {app}'
            evidence['input_receipts'] = str(bridge.relative_to(product))
        # The first installed packages predate the shared worker modules.
        helper = package/app/('directory.py' if app == 'files' else 'search.py')
        if helper.is_file():
            assert helper in opened, f'missing installed {app} helper'
            evidence['helper'] = str(helper.relative_to(product))
    return evidence


def verify(base, store, name, *, legacy):
    trace = base/'opens'
    tracer = ['strace', '--seccomp-bpf', '-ff', '-s', '4096', '-e', 'trace=openat', '-o', str(trace)]
    product, manifest, launch = SESSION['installed_launch'](store, name, launcher_prefix=tracer)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    result = dict(bundle=name, payload_sha256=manifest['payload']['sha256'], legacy=legacy)
    if not legacy:
        assert not (product/'src/luma').exists()
        probe = ('import json, luma.files.models, luma.shell.startup, PySide6; '
                 'from PySide6.QtCore import qVersion; '
                 'print(json.dumps([PySide6.__version__, qVersion(), '
                 'luma.files.models.__file__, luma.shell.startup.__file__]))')
        venv = product/'.local/venv'
        pyside, qt, *files = json.loads(subprocess.check_output([venv/'bin/python', '-IB', '-c', probe], cwd=home))
        assert all(Path(path).resolve().is_relative_to(venv) for path in files)
        assert pyside == qt
        result['qt_version'] = qt
    # A real checkout on the import path must not take precedence over the
    # private installation. Keep HOME and the desktop profile private.
    env = dict(PYTHONPATH=str(ROOT/'src'))
    for command in dict.fromkeys((supervised_shell_entry(product), 'shell/main.py', 'files/main.py')):
        subprocess.run([product/'.local/venv/bin/python', product/command, '--help'], cwd=home,
                       env=dict(os.environ, **env, HOME=str(home)), stdout=subprocess.DEVNULL, check=True)
    with launch(run, home, None, demo=False, extra_env=env, extra_args=['--direct-desktop']) as (_, session):
        BUNDLE['verify_compositor'](session, product, manifest)
        assert session['host_backend'] == 'headless'
        if not legacy:
            assert session['qt_build']['version'] == result['qt_version']
        with ExitStack() as stack:
            control = stack.enter_context(ControlClient(session['runtime']))
            remote = RemoteInput(session, run, control)
            stack.callback(remote.close, control)
            desk = SESSION['Desktop'](run, session, control, remote)
            wait(lambda: presented_shell(control, run), 'original Shell panels')
            result['shell'] = inspect(trace, product, session['shell_pid'], 'shell', 'startup', legacy)
            window = desk.open_app('Files', 'org.luma.Files')
            result['files'] = inspect(trace, product, window['pid'], 'files', 'models', legacy)
            assert SESSION['command'](run, 'restart-shell', session_root=product).returncode == 0
            current, *_ = wait(lambda: presented_shell(control, run, previous=session['shell_pid']),
                               'replacement Shell panels')
            assert current['compositor_pid'] == session['compositor_pid']
            result['restarted'] = inspect(trace, product, current['shell_pid'], 'shell', 'startup', legacy)
            assert desk.window('org.luma.Files')['pid'] == window['pid']
    assert Releases(Path(store)).validate(name) == (product, manifest)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--legacy-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    root = ROOT/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='desktop-package-', dir=root)).resolve()
    print(base, flush=True)
    result = dict(passed=False, cases=[])
    try:
        for selected, legacy in ((args.installed_bundle, False), (args.legacy_bundle, True)):
            if selected:
                with tempfile.TemporaryDirectory(dir=base) as work:
                    result['cases'].append(verify(Path(work), *selected, legacy=legacy))
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
