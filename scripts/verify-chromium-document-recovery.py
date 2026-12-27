#!/usr/bin/env python3
"""Open real local pages through Files and recover their Chromium windows."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from application_model import install_fixture_entry, process_start
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('document_recovery_validation', ROOT/'scripts/verify-document-recovery.py')
documents = importlib.util.module_from_spec(spec)
spec.loader.exec_module(documents)
recovery, helpers, placement = documents.recovery, documents.helpers, documents.placement
DESKTOP = 'chromium.desktop'
APP_ID = 'chromium'
ALPHA = 'Luma recovered Alpha'
BETA = 'Luma recovered Beta'


def local_page(path, title):
    path.write_text(f'''<!doctype html>
<meta charset="utf-8"><title>{title}</title>
<style>
body {{ margin: 36px; background: #eef5fe; color: #283347; font: 18px sans-serif; }}
input {{ box-sizing: border-box; width: 100%; min-height: 150px; font: inherit; }}
</style>
<input autofocus placeholder="Recovery input">
<script>
const originalTitle = document.title;
document.querySelector("input").addEventListener("input", event => {{
    document.title = originalTitle + " | " + event.target.value;
}});
</script>
''', encoding='utf-8')


def install_browser(base, profile, chromium, backend):
    wrapper = base/'chromium-document.py'
    wrapper.write_text('''import os
import sys

chromium, backend = sys.argv[1:3]
os.execv(chromium, [
    chromium, '--ozone-platform=' + backend, '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--password-store=basic', '--new-window',
    '--user-data-dir=' + os.path.join(os.environ['LUMA_APPLICATION_STATE_DIR'], 'browser-profile'),
    '--window-size=560,420', *sys.argv[3:],
])
''')
    entry = install_fixture_entry(profile/'data', DESKTOP, 'Chromium',
                                  ['/usr/bin/python3', str(wrapper), chromium, backend])
    entry.write_text('\n'.join(line + ' %U' if line.startswith('Exec=') else line
                               for line in entry.read_text().splitlines()) + '\nMimeType=text/html;\n')
    (profile/'config/mimeapps.list').write_text(f'[Default Applications]\ntext/html={DESKTOP};\n')


def browser_window(control, title):
    return next((window for window in control.state()['state']['windows']
                 if window['app_id'].lower() == APP_ID and window['mapped'] and window['title'].startswith(title)
                 and (window['minimized'] or (window['buffer'] or {}).get('width'))), None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('wayland', 'x11'), default='wayland')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug',
                        help='compositor build profile for a source checkout')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    session_flags = ('--with-x11',) if args.backend == 'x11' else ()
    product, bundle, launcher = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    else:
        session_flags = (*session_flags, '--profile', args.profile)
    session_options = dict(restore_documents=True, demo=False, extra_args=session_flags,
                           session_root=product, launcher=launcher)
    chromium = shutil.which('chromium')
    if not chromium:
        raise RuntimeError('Chromium is required for the installed-browser recovery validation')
    base = ROOT/'.local/verification'/f'chromium-document-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True, mode=0o700)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    paths = [('alpha 中文.html', ALPHA), ('beta.html', BETA)]
    for name, title in paths:
        local_page(home/name, title)
    original_bytes = {name: (home/name).read_bytes() for name, _ in paths}
    intent = profile/'state/document-recovery.json'
    layout = profile/'state/window-document-placements.json'
    sources = recovery.sources(product)
    for name in ('verify-chromium-document-recovery.py', 'verify-document-recovery.py',
                 'document_recovery.py', 'application_content.py', 'desktop_catalog.py'):
        file = ROOT/'scripts'/name
        sources[str(file.relative_to(ROOT))] = hashlib.sha256(file.read_bytes()).hexdigest()
    version = subprocess.check_output([chromium, '--version'], text=True, timeout=5).strip()
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=sources,
                  chromium_version=version, backend=args.backend)
    if bundle:
        result['bundle_commit'] = bundle['commit']

    def record_build(session):
        digest = session['compositor_build']['sha256']
        if bundle:
            image = Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True)
            assert image == product/'target'/bundle['profile']/'luma-compositor'
            assert hashlib.sha256(image.read_bytes()).hexdigest() == digest
        result['core_builds'].append(digest)

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, **session_options) as (process, session):
            record_build(session)
            install_browser(base, profile, chromium, args.backend)
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                files = desk.open_app('Files', recovery.FILES)
                browser = {}
                for name, title in paths:
                    documents.launch_from_files(desk, files, home/name)
                    browser[title] = wait(lambda: window if (window := browser_window(control, title))
                                          and window['active'] else None,
                                          f'actual Chromium loads and focuses {name}', 30)
                checkpoints = wait(lambda: rows if len(rows := documents.checkpoint(intent)) == 2 else None,
                                   'both Chromium windows belong to actual document launches')
                by_uri = {item.content.uris[0]: item for item in checkpoints}
                assert set(by_uri) == {(home/name).as_uri() for name, _ in paths}
                assert all(item.desktop_id == DESKTOP for item in checkpoints)
                assert all(window['backend'] == args.backend for window in browser.values())
                if args.backend == 'x11':
                    assert all(window['app_id'] == 'Chromium' for window in browser.values())
                    record('Chromium uses its default X11 class with the lower-case installed desktop ID')
                old_pids = {window['pid'] for window in browser.values()}
                assert len(old_pids) == 2
                record('real Files default-open starts two independent Chromium processes that load local HTML')

                floating = {title: placement.rect(window) for title, window in browser.items()}

                for (name, title), side in zip(paths, ('left', 'right'), strict=True):
                    documents.window_action(desk, browser[title], 'tile_'+side)
                    wait(lambda: (window := browser_window(control, title)) and window['tile'] == side
                         and not window['layout_pending'], 'Chromium committed '+side+' tile')
                    fingerprint = by_uri[(home/name).as_uri()].fingerprint
                    wait(lambda: (value := documents.record_placement(layout, fingerprint))
                         and value.get('layout') == dict(base={'tiled': side}, fullscreen=False)
                         and desk.state()['window_placement_storage']['status'] == 'saved',
                         'Chromium layout is persisted with the original document identity')
                geometry = {title: placement.rect(browser_window(control, title)) for _, title in paths}
                assert geometry[ALPHA] != geometry[BETA]
                record('the two installed browser windows commit and save different tiled layouts')
                if args.backend == 'x11':
                    beta = browser_window(control, BETA)
                    assert beta['x11_document_root'] and beta['x11_owner']['pid'] == beta['pid']
                    recovery.choose_desktop(desk, 'New Desktop')
                    recovery.workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 2, 3)
                    recovery.choose_desktop(desk, 'Switch to Desktop 1')
                    recovery.workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 1, 3)
                    documents.window_action(desk, beta)
                    recovery.choose_desktop(desk, 'Send current window to Desktop 2')
                    wait(lambda: (w := browser_window(control, BETA)) and w['workspace'] == '2',
                         'Chromium moves to Desktop 2 before switching desktops')
                    recovery.choose_desktop(desk, 'Switch to Desktop 2')
                    recovery.workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 2, 3)
                    documents.window_action(desk, beta, 'minimize')
                    recovery.choose_desktop(desk, 'Switch to Desktop 1')
                    recovery.workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 1, 3)
                    wait(lambda: (w := browser_window(control, BETA)) and w['minimized']
                         and w['workspace'] == '2' and not (w['buffer'] or {}).get('width'),
                         'iconified XWayland document withdraws its buffer on Desktop 2')
                    fingerprint = by_uri[(home/paths[1][0]).as_uri()].fingerprint
                    wait(lambda: (saved := documents.record_placement(layout, fingerprint)) and saved['workspace'] == 2
                         and saved.get('minimized') and desk.state()['window_placement_storage']['status'] == 'saved',
                         'workspace and minimization persist with the document tile')
                    assert {doc.key for doc in documents.checkpoint(intent)} == {doc.key for doc in checkpoints}
                    record('an iconified XWayland document retains its reopen record after withdrawing the buffer')
                application_pids = {row['pid'] for row in recovery.service(run)['launches']
                                    if row['desktop_id'] == DESKTOP and row['pid'] in old_pids}
                assert application_pids == old_pids
                application_processes = {pid: process_start(pid) for pid in old_pids}
                assert all(application_processes.values())
                given = {title: by_uri[(home/name).as_uri()].key for name, title in paths}
                recovery.stop_core(process, session)
        for pid, start in application_processes.items():
            assert process_start(pid) != start

        run = base/'restored'
        with helpers.launch(run, home, profile, remote=True, **session_options) as (_, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                def restored(title):
                    window = browser_window(control, title)
                    status = recovery.service(run).get('document_restore', {}).get('outcomes', {})
                    iconified = args.backend == 'x11' and title == BETA
                    if (window and not window['layout_pending']
                            and [window['x'], window['y']] == geometry[title][:2]
                            and (iconified or placement.rect(window) == geometry[title])
                            and (not iconified or window['minimized'] and window['workspace'] == '2')
                            and status.get(given[title], {}).get('state') == 'running'):
                        return window
                alpha, beta = (wait(lambda: restored(title), f'{title} restored in saved tile', 30) for _, title in paths)
                assert alpha['tile'] == 'left' and beta['tile'] == 'right'
                assert {alpha['pid'], beta['pid']}.isdisjoint(old_pids)
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                record('authenticated RFB reopens both real Chromium documents into the saved tiles before input')
                if args.backend == 'x11':
                    assert not beta['visible'] and beta['minimized'] and beta['x11_document_root']
                    wait(lambda: (w := browser_window(control, BETA)) and w['id'] == beta['id']
                         and w['minimized'] and not (w['buffer'] or {}).get('width'),
                         'the reopened XWayland document withdraws its buffer before Dock activation')
                    before = documents.record_placement(layout, fingerprint)
                    assert before and before.get('minimized') is True and before['workspace'] == 2
                    assert before['layout'] == dict(base={'tiled': 'right'}, fullscreen=False)
                    result['restored_placement'] = dict(before=before)
                    record('the original XWayland workspace and iconification return before input')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    documents.window_action(desk, beta)
                    wait(lambda: (window := browser_window(control, BETA)) and window['active']
                         and window['visible'] and placement.rect(window) == geometry[BETA],
                         'Dock activates the original tiled document rectangle')
                    desk.click(browser_window(control, BETA), dict(x=120, y=155, width=8, height=8))
                    desk.send('type', '--clearmodifiers', '--', 'verified beta')
                    wait(lambda: browser_window(control, BETA+' | verified beta'), 'real Chromium DOM receives remote input')
                    assert not browser_window(control, ALPHA+' |')
                    record('real remote input edits only the restored Beta document')

                    if args.backend == 'x11':
                        # Untiling saves a fresh layout and can hide a stale minimized bit.
                        expected = {key: value for key, value in before.items() if key != 'minimized'}

                        def restored_placement():
                            state = desk.state()
                            live = next(w for w in state['windows'] if w['id'] == beta['id'])
                            storage = state['window_placement_storage']
                            saved = documents.record_placement(layout, fingerprint)
                            result['restored_placement'].update(after=saved, storage=storage,
                                live={key: live[key] for key in ('active', 'visible', 'minimized', 'restoring',
                                                                 'layout_pending', 'tile', 'workspace')})
                            return (live['active'] and live['visible'] and not live['minimized']
                                    and not live['restoring'] and not live['layout_pending']
                                    and live['workspace'] == '2' and live['tile'] == 'right'
                                    and storage['status'] == 'saved' and saved == expected)

                        wait(restored_placement, 'Dock restore clears only the saved minimized flag before untile')
                        record('the active XWayland document persists its restored state without a layout change')

                    documents.window_action(desk, beta, 'untile')
                    wait(lambda: (window := browser_window(control, BETA)) and not window['layout_pending']
                         and window['tile'] is None and placement.rect(window) == floating[BETA],
                         'installed Chromium restores its floating rectangle')
                    assert browser_window(control, ALPHA)['tile'] == 'left'
                    documents.window_action(desk, beta)
                    desk.send('key', 'ctrl+w')
                    wait(lambda: not browser_window(control, BETA) and browser_window(control, ALPHA)
                         and {doc.key for doc in documents.checkpoint(intent)} == {given[ALPHA]},
                         'closing Beta keeps Alpha and only its reopen record')
                    assert all((home/name).read_bytes() == content for name, content in original_bytes.items())
                    record('real Chromium untile and close preserve the other window and recovery record')
                finally:
                    remote.close(control)
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
