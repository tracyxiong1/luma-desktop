"""Measure the Files window and first selected frame without a compositor or network."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def probe():
    start = float(sys.argv[1])
    cpu = time.process_time()
    times = {}

    def mark(name):
        times[name] = dict(wall_ms=round(1000*(time.monotonic()-start)),
                           cpu_ms=round(1000*(time.process_time()-cpu)))

    sys.path.insert(0, str(ROOT/'files'))
    import main as files
    from application_content import current_identity
    mark('imports')
    app = files.QGuiApplication([sys.argv[0]])
    app.setApplicationName('Luma Files')
    windows = files.FilesWindows(files.Appearance(app), files.OutputObserver(app), None)
    item = Path.home()/'Downloads'/'示例 (2).html'
    mark('setup')
    try:
        assert windows.open(str(item.parent), 1, starting=True, reveal=(item.name, current_identity(item.stat())))
        browser, engine = windows.opened[1]
        mark('open')

        def open_trash():
            browser.preview.close()
            mark('trash_request')
            browser.window.openTrash()
            mark('trash_open')

        def frame():
            if 'first' not in times:
                mark('first')
            if 'selected' not in times and not browser.busy and browser.current.selection == {item.name}:
                mark('selected')
                files.QTimer.singleShot(0, browser.preview.showSelected)
            if (browser.window.property('previewVisible') and not browser.preview.busy
                    and browser.preview.text == 'test' and 'preview' not in times):
                mark('preview')
                files.QTimer.singleShot(0, open_trash)
            if 'trash_open' in times and browser.window.property('showingTrash') and 'trash_frame' not in times:
                mark('trash_frame')
                files.QTimer.singleShot(0, app.quit)

        browser.window.frameSwapped.connect(frame)
        files.QTimer.singleShot(15000, app.quit)
        app.exec()
        print(json.dumps(times), flush=True)
        assert 'trash_frame' in times
    finally:
        windows.dispose()


def main():
    base = Path(tempfile.mkdtemp(prefix='files-reveal-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    downloads = base/'Downloads'
    downloads.mkdir()
    for suffix in ('', ' (1)', ' (2)'):
        (downloads/f'示例{suffix}.html').write_text('test')
    env = dict(os.environ, HOME=str(base), QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
               QSG_RENDER_LOOP='basic', XDG_CONFIG_HOME=str(base/'config'), XDG_DATA_HOME=str(base/'data'),
               XDG_STATE_HOME=str(base/'state'), XDG_CACHE_HOME=str(base/'cache'))
    env.pop('QML_DISK_CACHE_PATH', None)
    env.pop('QML_DISABLE_DISK_CACHE', None)
    rows = []
    for attempt in range(4):
        env['XDG_CACHE_HOME'] = str(base/f'cache-{attempt//2}')
        with (base/'stderr.log').open('a') as log:
            result = subprocess.check_output([sys.executable, '-B', __file__, str(time.monotonic())],
                                             env=env, stderr=log, timeout=25)
        rows.append(dict(cold=attempt % 2 == 0, **json.loads(result)))
        print(rows[-1], flush=True)
        (base/'result.json').write_text(json.dumps(rows, indent=2)+'\n')


if __name__ == '__main__':
    probe() if len(sys.argv) == 2 else main()
