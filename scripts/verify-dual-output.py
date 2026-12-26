#!/usr/bin/env python3
"""Exercise two actual Wayland outputs inside one private native host window."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import wait
from validation_dock import activate_window_menu


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_validation', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
APP = 'org.luma.OutputProbe'
COLOR = (204, 40, 64)


def install_probe(base, profile, run, *, paint_switch=False, close_marker=None, session_root=ROOT,
                  wayland_trace=None, text_reference=False):
    state = run/'output-probe.json'
    script = base/'output-probe.py'
    script.write_text('''import json, os, sys, time
from pathlib import Path
if WAYLAND_TRACE:
    with open(WAYLAND_TRACE, 'xb') as trace:
        os.dup2(trace.fileno(), 2)
    os.environ['WAYLAND_DEBUG'] = 'client'
sys.path.insert(0, SCRIPTS)
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtCore import QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QWidget

class Probe(QWidget):
    last_click = None
    click_count = 0

    if TEXT_REFERENCE:
        def paintEvent(self, event):
            super().paintEvent(event)
            scale = self.devicePixelRatioF()
            if self.isFullScreen() and scale in (1, 2):
                sample = text_image(int(scale))
                painter = QPainter(self)
                painter.drawImage(220, 180, sample)
                painter.end()

    def mousePressEvent(self, event):
        if event.position().y() < 30:
            self.windowHandle().startSystemMove()
        else:
            self.last_click = [event.position().x(), event.position().y()]
            self.click_count += 1

if TEXT_REFERENCE:
    from functools import lru_cache
    from PySide6.QtGui import QColor, QImage, QPainter

    @lru_cache(maxsize=2)
    def text_image(scale):
        image = QImage(210*scale, 32*scale, QImage.Format_RGB32)
        image.fill(QColor('white'))
        pen = QPainter(image)
        font = pen.font()
        font.setPixelSize(11*scale)
        pen.setFont(font)
        pen.setPen(QColor('black'))
        pen.drawText(8*scale, 20*scale, 'Luma 1Il| 0123456789 文本细节 i.f.')
        pen.end()
        image.setDevicePixelRatio(scale)
        path = Path(REPORT).with_name(f'probe-text-{scale}x.png')
        temporary = path.with_suffix('.tmp')
        assert image.save(str(temporary), 'PNG')
        temporary.replace(path)
        return image

app = QApplication(sys.argv)
app.setDesktopFileName(APP_ID)
window = Probe()
window.setWindowTitle('Second output probe')
window.setStyleSheet('background-color: #cc2840')
window.resize(340, 230)
window.show()
shortcut = QShortcut(QKeySequence('F11'), window)
shortcut.activated.connect(lambda: window.showNormal() if window.isFullScreen() else window.showFullScreen())
if PAINT_SWITCH:
    paint = QShortcut(QKeySequence('F8'), window)
    paint.activated.connect(lambda: window.setStyleSheet('background-color: #24b35c'))
timer = QTimer(window, interval=150)
def report():
    if CLOSE_MARKER and Path(CLOSE_MARKER).exists():
        window.close()
        return
    def describe(screen):
        return dict(name=screen.name(), rect=screen.geometry().getRect(), scale=screen.devicePixelRatio())
    margins = window.windowHandle().frameMargins()
    temporary = Path(REPORT).with_suffix('.tmp')
    temporary.write_text(json.dumps(dict(screens=[describe(s) for s in app.screens()],
        window=describe(window.screen()), dpr=window.devicePixelRatioF(), click=window.last_click,
        content_origin=[margins.left(), margins.top()],
        click_count=window.click_count, sampled_ns=time.monotonic_ns(),
        surface_size=[window.width(), window.height()], fullscreen=window.isFullScreen())))
    temporary.replace(REPORT)
timer.timeout.connect(report)
timer.start()
raise SystemExit(app.exec())
'''.replace('SCRIPTS', repr(str(session_root/'scripts'))).replace('APP_ID', repr(APP))
       .replace('REPORT', repr(str(state))).replace('PAINT_SWITCH', repr(paint_switch))
       .replace('TEXT_REFERENCE', repr(text_reference))
       .replace('CLOSE_MARKER', repr(str(close_marker) if close_marker else None))
       .replace('WAYLAND_TRACE', repr(str(wayland_trace) if wayland_trace else None)))
    data = profile/'data'
    entry = 'org.luma.Files.desktop'
    argv = read_entry(entry, data/'applications'/entry, os.environ).argv(os.environ)
    install_fixture_entry(data, APP+'.desktop', 'Output Probe', [*argv[:-1], str(script)],
                          visible=True, app_ids=[APP])
    return state


def rect(window):
    return [window[key] for key in ('x', 'y', 'width', 'height')]


def drag(desk, window, x, y, *, release=True):
    desk.send('mousemove', window['x'] + 30, window['y'] + 15, 'mousedown', 1,
              'sleep', '.12', 'mousemove', window['x'] + 55, window['y'] + 15,
              'sleep', '.12', 'mousemove', x, y, 'sleep', '.12')
    if release:
        desk.send('mouseup', 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'dual-output-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'native'
    home.mkdir(parents=True, mode=0o700)
    sources = workspace.sources()
    for path in (Path(__file__), ROOT/'scripts/capture.py', ROOT/'scripts/application_model.py',
                 ROOT/'scripts/desktop_catalog.py', ROOT/'settings/main.py', ROOT/'settings/Displays.qml'):
        sources[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(passed=False, checks=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, profile, extra_args=('--profile', args.profile, '--with-virtual-dual-output', '--max-output-size', '3200x2400')) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            report = install_probe(base, profile, run)
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                first, second = desk.state()['outputs']
                assert rect(first) == [0, 0, 640, 800] and rect(second) == [640, 0, 640, 800]
                assert first['primary'] and not second['primary']
                assert desk.state()['workspaces']['policy'] == 'global-across-outputs'
                assert first['work_area']['y'] == 28 and rect(second['work_area']) == rect(second)
                desk.open_app('Output Probe', APP)
                probe = lambda: desk.window(APP)
                advertised = wait(lambda: helpers.read(report).get('screens'), 'actual Wayland client output enumeration')
                assert sorted(screen['rect'] for screen in advertised) == [rect(first), rect(second)]
                record('two Wayland outputs have distinct logical origins and work areas', client=advertised)

                initial = probe()
                drag(desk, initial, 865, 225)
                moved = wait(lambda: w if (w := probe()) and w['x'] >= 640 else None, 'real Wayland move crosses the output seam')
                floating = rect(moved)
                wait(lambda: helpers.read(report).get('window', {}).get('name') == second['name'],
                     'Qt assigns the dragged surface to the actual right output')
                record('native pointer drag moves the window into the right Wayland output', rect=floating)

                note_id = next(w['id'] for w in desk.state()['windows'] if w['pid'] == session['demo_pid'])
                menu_id = next(w['id'] for w in desk.state()['windows'] if w['shell_panel'] == 'menu_bar')
                desk.send('key', 'F11')
                full = wait(lambda: w if (w := probe()) and w['fullscreen'] and not w['layout_pending']
                            and rect(w) == rect(second) else None, 'actual fullscreen is limited to the right output')
                def fullscreen_frame():
                    present = control.request('metrics')['presented_windows']
                    if not all(identity in present for identity in (full['id'], note_id, menu_id)):
                        return False
                    screenshot = capture(session['display'], session['xauthority'], run/'right-fullscreen.png',
                                         session['host_window'])
                    return screenshot.getpixel((1000, 100)) == COLOR and screenshot.getpixel((200, 100)) != COLOR
                wait(fullscreen_frame, 'presented frame shows the actual fullscreen paint only on the right')
                def check_preview(output, origin, name):
                    def centered():
                        view = desk.state()
                        if not any(w['id'] == origin and w['active'] for w in view['windows']):
                            return None
                        return next((w for w in view['windows'] if w.get('shell_panel') == 'switcher_preview'
                                     and w['visible'] and not w['active']
                                     and abs(2*(w['x']-output['x']) + w['width'] - output['width']) <= 1
                                     and abs(2*(w['y']-output['y']) + w['height'] - output['height']) <= 1
                                     and w['id'] in control.request('metrics')['presented_windows']), None)
                    desk.send('keydown', 'Super_L', 'key', 'Tab')
                    try:
                        panel = wait(centered, f'preview centered on {name} display')
                        initial = desk.state()['switcher']['selected']
                        desk.send('key', 'Tab')
                        wait(lambda: desk.state()['switcher']['selected'] != initial and centered(),
                             'cycling keeps the preview on its initiating output')
                        # Wait for the newly selected tile, not just the compositor state.
                        current = desk.state()['switcher']
                        labels = [entry['id'] for entry in current['entries']]
                        assert len(labels) == 2
                        marker_x = output['x'] + output['width']//2 + 100*labels.index(current['selected']) - 50
                        marker_y = output['y'] + output['height']//2 - 60
                        colors = json.loads((ROOT/'ui/tokens.json').read_text())['colors']['light']
                        focus = tuple(bytes.fromhex(colors['focus'][1:]))

                        def painted():
                            image = capture(session['display'], session['xauthority'], None, session['host_window'])
                            if (image.getpixel((marker_x, marker_y))[:3] == focus
                                    and (image.getpixel((960, 400)) == COLOR) == (name == 'left')):
                                return image

                        wait(painted, f'painted selection on {name} output').save(run/f'{name}-preview.png')
                    finally:
                        desk.send('key', 'Escape', 'keyup', 'Super_L')
                    def dismissed():
                        view = desk.state()
                        return (not view['switcher']['active']
                                and not any(w.get('shell_panel') == 'switcher_preview' and w['visible']
                                            for w in view['windows'])
                                and any(w['id'] == origin and w['active'] for w in view['windows']))
                    wait(dismissed, 'preview dismissed with the same active application')
                    record(f'keyboard preview stays on the {name} display without changing focus', rect=rect(panel))

                check_preview(second, full['id'], 'right')
                note = desk.window('org.luma.Probe')
                desk.click(note, dict(x=100, y=205, width=0, height=0))
                desk.send('type', '--clearmodifiers', '--', 'left stays usable')
                wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'left stays usable', 'left Notes still receives real input')
                check_preview(first, note_id, 'left')
                assert probe()['fullscreen']
                record('right fullscreen keeps its pixels on that output and the left app accepts input')

                desk.send('key', 'Super_L+d')
                wait(lambda: desk.state()['workspaces']['desktop_shown'] and probe() is None
                     and not desk.window('org.luma.Probe'), 'Show Desktop withdraws windows on both outputs')
                desk.send('key', 'Super_L+d')
                wait(lambda: (w := probe()) and w['fullscreen'] and rect(w) == rect(second)
                     and (note := desk.window('org.luma.Probe')) and note['active'],
                     'return from Show Desktop keeps the right fullscreen and the left focus')
                record('Show Desktop restores the shared workspace without changing either output layout')

                desk.click(probe(), dict(x=100, y=125, width=0, height=0))
                desk.send('key', 'F11')
                wait(lambda: (w := probe()) and not w['layout_pending'] and not w['fullscreen']
                     and rect(w) == floating, 'fullscreen exit restores the original right floating rectangle')
                activate_window_menu(control, run, moved['id'], desk.send, operation='maximize')
                wait(lambda: (w := probe()) and w['maximized'] and not w['layout_pending']
                     and rect(w) == rect(second), 'maximize uses the right work area')
                activate_window_menu(control, run, moved['id'], desk.send, operation='unmaximize')
                wait(lambda: (w := probe()) and not w['layout_pending'] and not w['maximized']
                     and rect(w) == floating, 'unmaximize restores the original right floating rectangle')
                record('fullscreen and maximize use the right output and return to the original position')

                activate_window_menu(control, run, moved['id'], desk.send, operation='maximize')
                wait(lambda: (w := probe()) and w['maximized'] and not w['layout_pending'],
                     'right maximum is committed before resizing')
                desk.send('windowsize', '--sync', session['host_window'], 1600, 720)
                right = wait(lambda: o if (o := desk.state()['outputs'][1])['x'] == 800
                             and rect(o) == [800, 0, 800, 720] else None, 'host resize repositions the Wayland seam')
                wait(lambda: (w := probe()) and w['maximized'] and not w['layout_pending']
                     and rect(w) == rect(right), 'maximized window follows the resized right output')
                activate_window_menu(control, run, moved['id'], desk.send, operation='unmaximize')
                relative = wait(lambda: w if (w := probe()) and w['x'] == floating[0] + 160 else None,
                                'restored window follows the right output origin')
                expect = [[0,0,800,720], [800,0,800,720]]
                wait(lambda: sorted(screen['rect'] for screen in helpers.read(report).get('screens', [])) == expect,
                     'actual Wayland client receives both resized modes')
                record('host resize updates both client outputs and the right maximize and restore geometry', rect=rect(relative))

                drag(desk, relative, 1597, 340, release=False)
                preview = wait(lambda: p if (p := desk.state().get('tile_preview'))
                               and p['window'] == moved['id'] and p['tile'] == 'right' else None,
                               'real tile preview at the rightmost output edge')
                assert rect(preview) == [1200, 0, 400, 720]
                desk.send('mouseup', 1)
                tiled = wait(lambda: w if (w := probe()) and w['tile'] == 'right' and not w['layout_pending']
                             and rect(w) == rect(preview) else None, 'right output tile commits its preview geometry')
                assert rect(right) == [800, 0, 800, 720]
                record('edge drag targets the right output preview and final tile', rect=rect(tiled))

                desk.open_app('System Settings', 'org.luma.Settings')
                settings = wait(lambda: value if len((value := helpers.read(run/'display-settings.json'))
                                .get('ui', {}).get('display_output_lines', [])) == 2 else None,
                                'both actual Settings output labels')
                assert settings['ui']['display_output_lines'] == [
                    'Primary display   800 × 720 · 100% · SDR sRGB · 60 Hz virtual mode',
                    'Secondary display   800 × 720 · 100% · SDR sRGB · 60 Hz virtual mode',
                ]
                assert not settings['model']['can_edit'] and not settings['ui']['apply']['enabled']
                record('actual Displays shows both outputs and directs live sizing to the host window',
                       labels=settings['ui']['display_output_lines'])
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
