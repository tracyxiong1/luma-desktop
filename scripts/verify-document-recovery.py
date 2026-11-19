#!/usr/bin/env python3
"""Exercise real Files input and document reopening after a compositor failure."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from desktop_catalog import read_entry
from document_recovery import DocumentLaunch
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('app_recovery', ROOT/'scripts/verify-application-recovery.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
helpers = recovery.helpers
placement = recovery.placement
APP = 'org.example.DocumentReader'
DESKTOP = APP+'.desktop'
SETTINGS = 'org.luma.Settings'


def install_reader(base, profile):
    reader = base/'reader.py'
    reader.write_text('''import sys
from pathlib import Path
sys.path.insert(0, SCRIPTS)
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtCore import Qt
from PySide6.QtGui import QShortcut, QKeySequence
from PySide6.QtWidgets import QApplication, QLabel

class DocumentWindow(QLabel):
    def mousePressEvent(self, event):
        point = event.position()
        if event.button() == Qt.MouseButton.LeftButton:
            if point.x() > self.width()-24 and point.y() > self.height()-24:
                self.windowHandle().startSystemResize(Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
                return
            if point.y() < 32:
                self.windowHandle().startSystemMove()
                return
        super().mousePressEvent(event)

app = QApplication([sys.argv[0]])
app.setDesktopFileName(APP_ID)
contents = [Path(path).read_text(encoding='utf-8').strip() for path in sys.argv[1:]]
window = DocumentWindow('\\n'.join(contents))
window.setTextFormat(Qt.TextFormat.PlainText)
window.resize(420, 230)
window.setWindowTitle(' / '.join(contents))
window.show()
quit_shortcut = QShortcut(QKeySequence('Ctrl+Q'), window)
quit_shortcut.activated.connect(app.quit)
raise SystemExit(app.exec())
'''.replace('SCRIPTS', repr(str(ROOT/'scripts'))).replace('APP_ID', repr(APP)))
    data = profile/'data'
    files_id = recovery.FILES_ID
    files = read_entry(files_id, data/'applications'/files_id, os.environ).argv(os.environ)
    entry = install_fixture_entry(data, DESKTOP, 'Document Reader', files[:-1] + [str(reader)], app_ids=[APP])
    entry.write_text('\n'.join(line + ' %F' if line.startswith('Exec=') else line
                               for line in entry.read_text().splitlines()) + '\nMimeType=text/plain;\n')
    (profile/'config/mimeapps.list').write_text(f'[Default Applications]\ntext/plain={DESKTOP};\n')
    return entry


def checkpoint(path):
    return [DocumentLaunch.parse(item) for item in helpers.read(path).get('documents', [])]


def launch_from_files(desk, files, path):
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    def row():
        state = recovery.files_state(desk.run)
        if not state.get('busy', True):
            return next((item for item in state.get('ui', {}).get('visibleRows', [])
                         if item['name'] == path.name), None)
    item = wait(row, 'real Files row '+path.name)
    desk.click(desk.window(recovery.FILES), item['geometry'])
    wait(lambda: recovery.files_state(desk.run).get('ui', {}).get('selectedRows') == [item['index']],
         'real Files selection')
    desk.send('key', 'Return')


def open_document(desk, files, path):
    launch_from_files(desk, files, path)
    title = path.read_text().strip()
    return wait(lambda: next((window for window in recovery.windows(desk.control, APP)
                              if window['title'] == title), None), 'mapped reader for '+path.name)


def live_window(control, window_id):
    return next((window for window in recovery.windows(control, APP) if window['id'] == window_id), None)


def record_placement(path, fingerprint):
    return next((item['placement'] for item in helpers.read(path).get('document_windows', [])
                 if item['fingerprint'] == fingerprint), None)


def window_action(desk, window, operation='activate'):
    activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation=operation)


def open_recovery_report(desk):
    settings = desk.open_app('System Settings', SETTINGS)
    desk.control_click('display-settings.json', SETTINGS, 'recovery_navigation')
    return settings


def rendered_report(run):
    return helpers.read(run/'display-settings.json').get('ui', {}).get('recovery', {})


def report_rows(run):
    return {row['title']: row for row in rendered_report(run).get('rows', [])}


def scoped_feed(session, home):
    runtime = Path(session['runtime'])
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(runtime/'applications.sock'))
        with sock.makefile('rb') as wire:
            token = (runtime/'control.token').read_text()
            sock.sendall(json.dumps(dict(command='hello', id=1, version=1, scope='recovery', token=token)).encode()+b'\n')
            hello = json.loads(wire.readline())
            assert hello['status'] == 'accepted'
            message = json.loads(wire.readline())
            assert message['event'] == 'recovery'
            assert str(home) not in json.dumps(message) and 'catalog' not in message
            sock.sendall(json.dumps(dict(command='refresh', id=2, epoch=hello['epoch'])).encode()+b'\n')
            while (reply := json.loads(wire.readline()))['event'] == 'recovery':
                pass
            assert reply['id'] == 2 and reply['status'] == 'rejected'


def main():
    base = ROOT/'.local/verification'/f'document-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True, mode=0o700)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    expected = {'Alpha 中文.txt': 'Alpha 中文', 'Beta.txt': 'Beta file',
                'Gone.txt': 'Gone file', 'Replaced.txt': 'Original file'}
    for name, text in expected.items():
        (home/name).write_text(text+'\n', encoding='utf-8')
    path = profile/'state/document-recovery.json'
    placement_path = profile/'state/window-document-placements.json'
    names = ('Alpha 中文.txt', 'Beta.txt')
    result = dict(passed=False, checks=[], core_builds=[])

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def restored(run):
        return recovery.service(run).get('document_restore', {})

    try:
        invalid = subprocess.run([helpers.SESSION, '--restore-documents'], capture_output=True, text=True, timeout=5)
        assert invalid.returncode == 2 and '--restore-documents requires --session-profile' in invalid.stderr
        record('document recovery requires a private profile')

        run = base/'original'
        with helpers.launch(run, home, profile, restore_documents=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            entry = install_reader(base, profile)
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                files = desk.open_app('Files', recovery.FILES)
                original = {name: open_document(desk, files, home/name) for name in expected}
                prior = wait(lambda: rows if len(rows := checkpoint(path)) == len(expected) else None,
                             'all mapped launches checkpointed')
                keys = {doc.content.uris[0]: doc.key for doc in prior}
                key = lambda name: keys[(home/name).as_uri()]
                assert set(keys) == {(home/name).as_uri() for name in expected}
                assert path.stat().st_mode & 0o777 == 0o600
                assert all(doc.desktop_id == DESKTOP for doc in prior)
                assert 'input' not in path.read_text() and 'argv' not in path.read_text()
                assert len({window['pid'] for window in original.values()}) == len(expected)
                record('real Files Return launches four managed reader windows and records private local-file checkpoints')
                fingerprints = {item.content.uris[0]: item.fingerprint for item in prior}
                alpha_key, beta_key = (fingerprints[(home/name).as_uri()] for name in names)
                alpha, beta = (original[name] for name in names)
                window_action(desk, alpha)
                alpha = live_window(control, alpha['id'])
                placement.drag(desk, dict(x=85, y=10, width=70, height=16), 43, 19, window=alpha)
                moved = wait(lambda: w if (w := live_window(control, alpha['id']))
                             and w['x'] == alpha['x']+43 and w['y'] == alpha['y']+19 else None,
                             'reader accepts native pointer move')
                corner = dict(x=moved['width']-16, y=moved['height']-16, width=8, height=8)
                placement.drag(desk, corner, 62, 37, window=moved)
                resized = wait(lambda: w if (w := live_window(control, alpha['id']))
                               and w['width'] == moved['width']+62 and w['height'] == moved['height']+37 else None,
                               'reader accepts native pointer resize')
                alpha_rect = placement.rect(resized)
                beta_rect = placement.rect(live_window(control, beta['id']))
                assert alpha_rect != beta_rect

                recovery.choose_desktop(desk, 'New Desktop')
                recovery.choose_desktop(desk, 'Switch to Desktop 1')
                window_action(desk, beta, 'tile_left')
                wait(lambda: (w := live_window(control, beta['id'])) and w['tile'] == 'left'
                     and not w['layout_pending'], 'second reader commits native tile')
                window_action(desk, beta)
                recovery.choose_desktop(desk, 'Send current window to Desktop 2')
                recovery.choose_desktop(desk, 'Switch to Desktop 2')
                window_action(desk, beta, 'minimize')
                recovery.choose_desktop(desk, 'Switch to Desktop 1')
                def committed():
                    first, second = (record_placement(placement_path, fingerprint)
                                     for fingerprint in (alpha_key, beta_key))
                    return (first and second and placement.rect(first) == alpha_rect
                            and placement.rect(second) == beta_rect
                            and first['workspace'] == 1 and second['workspace'] == 2
                            and second.get('layout') == dict(base={'tiled': 'left'}, fullscreen=False)
                            and second.get('minimized') is True
                            and desk.state()['window_placement_storage']['status'] == 'saved')
                wait(committed, 'durable independent document placements')
                assert helpers.read(placement_path)['version'] == 1
                record('confirmed independent reader geometry, workspace, committed tile and minimization are written')
                recovery.stop_core(process, session)
                before = path.read_bytes()
        (home/'Gone.txt').unlink()
        replacement = base/'replacement'
        replacement.write_text('Different file\n')
        replacement.replace(home/'Replaced.txt')

        run = base/'without-documents'
        with helpers.launch(run, home, profile, restore_apps=True, demo=False) as (_, session):
            with ControlClient(session['runtime']) as control:
                assert not recovery.windows(control, APP) and not restored(run)
                desk = helpers.Desktop(run, session, control)
                open_recovery_report(desk)
                wait(lambda: report_rows(run).get('Documents', {}).get('detail')
                     == 'This session started without automatic recovery for documents.',
                     'real Settings explains when document reopening was disabled')
        assert path.read_bytes() == before
        record('built-in opt-in alone neither reopens documents nor changes their checkpoint')
        record('real Settings shows the disabled document recovery option')

        run = base/'restored'
        with helpers.launch(run, home, profile, remote=True, restore_documents=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                outcome = lambda name: restored(run).get('outcomes', {}).get(key(name), {})
                stable = wait(lambda: ws if len(ws := recovery.windows(control, APP)) == 2
                              and all(outcome(name).get('state') == 'running' for name in names) else None,
                              'unchanged documents are reopened in registered reader windows')
                assert {w['title'] for w in stable} == {expected[name] for name in names}
                assert all(w['pid'] not in {old['pid'] for old in original.values()} for w in stable)
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                assert not recovery.windows(control, recovery.FILES)
                alpha, beta = (next(w for w in stable if w['title'] == expected[name]) for name in names)
                assert placement.rect(alpha) == alpha_rect and alpha['workspace'] == '1'
                assert beta['workspace'] == '2' and beta['tile'] == 'left' and not beta['layout_pending']
                assert beta['minimized'] and not beta['visible']
                record('both readers load the original document bytes before any RFB input')
                record('independent document geometry and tiled, minimized workspace state restore before input')
                for name in ('Gone.txt', 'Replaced.txt'):
                    wait(lambda: outcome(name).get('state') == 'failed', 'sealed gate refuses '+name)
                assert 'changed before execution' in outcome('Replaced.txt')['reason']
                assert 'No such file' in outcome('Gone.txt')['reason']
                assert path.read_bytes() == before
                record('deleted and replaced files never reach the reader and keep their failed records')
                scoped_feed(session, home)
                record('the scoped session feed omits full paths and only accepts observation')

                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    settings = open_recovery_report(desk)
                    def visible_attempts():
                        rows = report_rows(run)
                        return (rows if all(rows.get(name, {}).get('status') == 'Restored' for name in names)
                                and rows.get('Gone.txt', {}).get('detail') == 'A file is missing.'
                                and rows.get('Replaced.txt', {}).get('detail') == 'A file changed since the previous session.'
                                else None)
                    rows = wait(visible_attempts, 'actual remote Recovery page identifies successes and why files were skipped')
                    assert all(rows[name]['plain'] for name in expected)
                    assert all(rows[name]['status'] == 'Skipped' for name in ('Gone.txt', 'Replaced.txt'))
                    assert str(home) not in json.dumps(rendered_report(run))
                    record('authenticated real Settings renders named missing, changed and restored documents as plain text')
                    def settings_focus():
                        return helpers.read(run/'display-settings.json').get('ui', {})

                    original_focus = wait(lambda: ui if (ui := settings_focus()).get('native_focused')
                                          and ui.get('recovery_navigation', {}).get('focused') else None,
                                          'the clicked Recovery navigation button has native focus')
                    traversed = []
                    current_focus = original_focus
                    for expected_next in ('wallpaper_navigation', 'search_navigation', None):
                        desk.send('key', 'Tab')
                        current_focus = wait(lambda: ui if (ui := settings_focus()).get('native_focused')
                                             and ui.get('focus_item') != current_focus['focus_item'] else None,
                                             'Tab advances native Settings focus')
                        if rendered_report(run).get('focused'):
                            break
                        assert expected_next and current_focus.get(expected_next, {}).get('focused'), current_focus
                        traversed.append(expected_next)
                    assert rendered_report(run).get('focused')
                    record('real Tab navigation reaches the Recovery results from the sidebar', traversed=traversed)
                    activate_window_menu(control, run, alpha['id'], desk.send)
                    desk.send('key', 'ctrl+q')
                    wait(lambda: outcome(names[0]).get('state') == 'closed'
                         and {d.key for d in checkpoint(path)} == {key(n) for n in expected if n != names[0]},
                         'closing the first reader clears only its record')
                    assert [w['title'] for w in recovery.windows(control, APP)] == [expected[names[1]]]
                    activate_window_menu(control, run, settings['id'], desk.send)
                    wait(lambda: report_rows(run).get(names[0], {}).get('status') == 'Closed',
                         'the Recovery page updates when a restored document closes')
                    record('an open Recovery page updates the closed document without reloading')
                    window_action(desk, beta)
                    wait(lambda: (w := live_window(control, beta['id'])) and w['visible']
                         and not w['minimized'] and w['workspace'] == '2' and w['tile'] == 'left',
                         'real Dock activation restores the second document')
                    window_action(desk, beta, 'untile')
                    wait(lambda: (w := live_window(control, beta['id'])) and not w['layout_pending']
                         and w['tile'] is None and placement.rect(w) == beta_rect,
                         'the restored reader untile returns to its own floating rectangle')
                    record('real RFB activation and untile preserve the document floating placement')
                finally:
                    client.close(control)
                recovery.stop_core(process, session)
                record('real authenticated RFB close clears only that document from subsequent recovery')

        entry.write_text(entry.read_text().replace(' %F', ' %F "changed"'))
        run = base/'changed-handler'
        with helpers.launch(run, home, profile, restore_documents=True, demo=False) as (_, session):
            with ControlClient(session['runtime']) as control:
                states = wait(lambda: v if len(v := restored(run).get('outcomes', {})) == 3 else None,
                              'all remaining records revalidated against the current handler')
                assert all(v == {'state': 'failed', 'reason': 'The saved document application has changed'}
                           for v in states.values())
                assert not recovery.windows(control, APP)
                assert not any(slot['desktop_id'] == DESKTOP for slot in recovery.service(run)['launches'])
                desk = helpers.Desktop(run, session, control)
                open_recovery_report(desk)
                wait(lambda: sum(row['detail'] == 'The application command changed.' for row in report_rows(run).values()) == 3,
                     'Settings distinguishes an application command change from missing documents')
        record('a changed desktop command is refused before any reader launch')

        invalid_record = b'{"version":99,"documents":[]}\n'
        path.write_bytes(invalid_record)
        run = base/'invalid-record'
        with helpers.launch(run, home, profile, restore_documents=True, demo=False) as (_, session):
            with ControlClient(session['runtime']) as control:
                wait(lambda: restored(run).get('status') == 'unavailable', 'unknown checkpoint version diagnosed')
                assert not recovery.windows(control, APP)
                desk = helpers.Desktop(run, session, control)
                open_recovery_report(desk)
                wait(lambda: report_rows(run).get('Documents', {}).get('detail')
                     == 'The saved recovery record is unavailable.', 'real Settings reports an unreadable saved record')
        assert path.read_bytes() == invalid_record
        record('an unknown checkpoint version is preserved and does not block session startup')
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        sources = recovery.sources()
        for name in ('verify-document-recovery.py', 'document_recovery.py', 'application_content.py', 'desktop_catalog.py'):
            source = ROOT/'scripts'/name
            sources[str(source.relative_to(ROOT))] = hashlib.sha256(source.read_bytes()).hexdigest()
        for source in (ROOT/'settings').glob('*.*'):
            if source.suffix in ('.py', '.qml'):
                sources[str(source.relative_to(ROOT))] = hashlib.sha256(source.read_bytes()).hexdigest()
        result['source_sha256'] = sources
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
