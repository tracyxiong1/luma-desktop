#!/usr/bin/env python3
"""Open real local pages through Files and recover their Chromium windows."""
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


def install_browser(base, profile, chromium):
    wrapper = base/'chromium-document.py'
    wrapper.write_text('''import os
import sys

chromium = sys.argv[1]
os.execv(chromium, [
    chromium, '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--password-store=basic', '--new-window',
    '--user-data-dir=' + os.path.join(os.environ['LUMA_APPLICATION_STATE_DIR'], 'browser-profile'),
    '--window-size=560,420', *sys.argv[2:],
])
''')
    entry = install_fixture_entry(profile/'data', DESKTOP, 'Chromium', ['/usr/bin/python3', str(wrapper), chromium])
    entry.write_text('\n'.join(line + ' %U' if line.startswith('Exec=') else line
                               for line in entry.read_text().splitlines()) + '\nMimeType=text/html;\n')
    (profile/'config/mimeapps.list').write_text(f'[Default Applications]\ntext/html={DESKTOP};\n')


def browser_window(control, title):
    return next((window for window in recovery.windows(control, APP_ID) if window['title'].startswith(title)), None)


def main():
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
    sources = recovery.sources()
    for name in ('verify-chromium-document-recovery.py', 'verify-document-recovery.py',
                 'document_recovery.py', 'application_content.py', 'desktop_catalog.py'):
        file = ROOT/'scripts'/name
        sources[str(file.relative_to(ROOT))] = hashlib.sha256(file.read_bytes()).hexdigest()
    version = subprocess.check_output([chromium, '--version'], text=True, timeout=5).strip()
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=sources, chromium_version=version)

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, restore_documents=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            install_browser(base, profile, chromium)
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                files = desk.open_app('Files', recovery.FILES)
                browser = {}
                for name, title in paths:
                    documents.launch_from_files(desk, files, home/name)
                    browser[title] = wait(lambda: browser_window(control, title), f'actual Chromium loads {name}', 30)
                checkpoints = wait(lambda: rows if len(rows := documents.checkpoint(intent)) == 2 else None,
                                   'both Chromium windows belong to actual document launches')
                by_uri = {item.content.uris[0]: item for item in checkpoints}
                assert set(by_uri) == {(home/name).as_uri() for name, _ in paths}
                assert all(item.desktop_id == DESKTOP for item in checkpoints)
                assert all(window['backend'] == 'wayland' for window in browser.values())
                old_pids = {window['pid'] for window in browser.values()}
                assert len(old_pids) == 2
                floating = {title: placement.rect(window) for title, window in browser.items()}
                record('real Files default-open starts two independent Chromium processes that load local HTML')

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
        with helpers.launch(run, home, profile, restore_documents=True, remote=True, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                def restored(title):
                    window = browser_window(control, title)
                    status = recovery.service(run).get('document_restore', {}).get('outcomes', {})
                    if (window and not window['layout_pending'] and placement.rect(window) == geometry[title]
                            and status.get(given[title], {}).get('state') == 'running'):
                        return window
                alpha, beta = (wait(lambda: restored(title), f'{title} restored in saved tile', 30) for _, title in paths)
                assert alpha['tile'] == 'left' and beta['tile'] == 'right'
                assert {alpha['pid'], beta['pid']}.isdisjoint(old_pids)
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                record('authenticated RFB reopens both real Chromium documents into the saved tiles before input')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    documents.window_action(desk, beta)
                    desk.click(browser_window(control, BETA), dict(x=120, y=155, width=8, height=8))
                    desk.send('type', '--clearmodifiers', '--', 'verified beta')
                    wait(lambda: browser_window(control, BETA+' | verified beta'), 'real Chromium DOM receives remote input')
                    assert not browser_window(control, ALPHA+' |')
                    record('real remote input edits only the restored Beta document')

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
