#!/usr/bin/env python3
"""Open HTML tabs in system Chrome on Wayland and preview a duplicate download in Files."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

fixture = runpy.run_path(str(Path(__file__).with_name('verify-chromium-document-recovery.py')))
helpers = fixture['helpers']
chrome = Path('/usr/bin/google-chrome')
DOWNLOADS = 'Received files 中文 #1'
NAME = 'Luma 下载 #1.txt'
TEXT = 'Official Chrome · 下载内容'
ORIGINAL = 'Existing file · 保留'


def exercise(desk, home, report, video_session=None):
    files = desk.open_app('Files', fixture['recovery'].FILES)

    def focused(title, *, count=1, expected=None):
        def match():
            windows = [w for w in desk.control.state()['state']['windows']
                       if w['mapped'] and w['app_id'] == 'google-chrome']
            report['last_windows'] = [{k: w[k] for k in ('id', 'pid', 'title', 'active', 'backend')}
                                      for w in windows]
            if len(windows) == count:
                return next((w for w in windows if w['active'] and w['title'].removesuffix(' - Google Chrome') == title), None)
        window = wait(match, 'foreground Chrome tab ' + title, 20)
        assert window['backend'] == 'wayland'
        assert Path(f"/proc/{window['pid']}/exe").resolve() == Path('/opt/google/chrome/chrome').resolve(strict=True)
        identity = [window['id'], window['pid']]
        if expected is None:
            expected = report.setdefault('window_pid', identity)
        assert expected == identity, (expected, identity)
        report['steps'].append(window['title'])

    for name, title, key in report['pages']:
        fixture['documents'].launch_from_files(desk, files, home/name)
        focused('Beta | ready' if title == 'Beta' else title)
        desk.send('key', key)
        focused(title + ' | ' + key)

    def geometry(fullscreen, expected=None):
        state = desk.control.state()['state']
        window = next((w for w in state['windows'] if w['id'] == report['window_pid'][0]), None)
        if not window or not window['active'] or window['layout_pending'] or window['fullscreen'] != fullscreen:
            return None
        presented = desk.control.request('metrics')['presented_windows']
        panels = {w['shell_panel'] for w in state['windows'] if w['id'] in presented}
        if window['id'] not in presented or (panels & {'dock', 'menu_bar'}) != (
                set() if fullscreen else {'dock', 'menu_bar'}):
            return None
        rect = [window[k] for k in ('x', 'y', 'width', 'height')]
        if expected is not None:
            samples = report.setdefault('fullscreen_transitions', [])
            if not samples or samples[-1] != rect:
                samples.append(rect)
            if rect != expected:
                return None
        return rect

    output = desk.control.state()['state']['outputs'][0]
    desk.send('mousemove', output['width']//2, output['height']//2)
    before = wait(lambda: geometry(False), 'Chrome and the desktop panels are presented')
    desk.send('key', 'F11')
    screen = [output[k] for k in ('x', 'y', 'width', 'height')]
    full = wait(lambda: geometry(True, screen), 'Chrome fills the output and hides both panels')
    desk.send('key', 'ctrl+Tab')
    focused('Alpha | a')
    desk.send('key', 'x')
    focused('Alpha | ax')
    desk.send('key', 'BackSpace', 'key', 'ctrl+shift+Tab')
    focused('Beta | b')
    assert geometry(True) == full
    desk.send('key', 'F11')
    restored = wait(lambda: geometry(False, before), 'Chrome restores its original bounds and both panels')
    report['fullscreen'] = dict(before=before, full=full, restored=restored)
    if video_session:
        from capture import capture

        desk.send('key', 'Tab', 'key', 'Return')
        focused('Beta | video')
        wait(lambda: geometry(True, screen), 'the page video fills the output')
        samples = report['video_samples'] = []

        def presented(channel):
            frame = capture(video_session['display'], video_session['xauthority'], None,
                            video_session['host_window'])
            # Probe both sides of the output, away from the media controls.
            colors = [frame.getpixel((frame.width * i // 10, frame.height // 2)) for i in (1, 9)]
            if all(rgb[channel] > 200 and rgb[2-channel] < 50 for rgb in colors):
                samples.append(colors)
                return True
            return False

        for channel in (2, 0, 2):
            wait(lambda: presented(channel), 'Chrome presents successive fullscreen video colors', 6)
        desk.send('key', 'Escape')
        focused('Beta | exited b')
        wait(lambda: geometry(False, before), 'Escape restores Chrome and both desktop panels')
        desk.send('key', 'shift+Tab', 'key', 'End', 'key', 'x')
        focused('Beta | bx')
        desk.send('key', 'BackSpace')
        focused('Beta | b')
    for key, title in [('ctrl+1', 'Alpha | a'), ('ctrl+2', 'Beta | b'), ('ctrl+w', 'Alpha | a')]:
        desk.send('key', key)
        focused(title)

    # Reopen the closed local tab through Chrome's own shortcut. A title
    # alone can be stale while reloading, so require fresh editable content.
    desk.send('key', 'ctrl+shift+T' if desk.remote else 'ctrl+shift+t')
    focused('Beta | ready')
    desk.send('key', 'ctrl+a', 'key', 'c')
    focused('Beta | c')
    desk.send('key', 'ctrl+w')
    focused('Alpha | a')
    report['steps'].append('Reopened the closed Beta tab and edited it in the original window')

    # Files should open the next document in Chrome's most recent window.
    # Both windows have the same app ID and browser PID.
    original, pid = report['window_pid']
    desk.send('key', 'ctrl+n')

    def second_window():
        return next((w for w in desk.control.state()['state']['windows']
                     if w['mapped'] and w['active'] and w['app_id'] == 'google-chrome'
                     and w['id'] != original), None)

    other = wait(second_window, 'new Chrome window receives focus', 20)
    assert other['backend'] == 'wayland' and other['pid'] == pid
    second = report['second_window_pid'] = [other['id'], pid]
    fixture['documents'].launch_from_files(desk, files, home/report['pages'][1][0])
    focused('Beta | ready', count=2, expected=second)
    desk.send('key', 'd')
    focused('Beta | d', count=2, expected=second)
    activate_window_menu(desk.control, desk.run, original, desk.send)
    focused('Alpha | a', count=2)
    activate_window_menu(desk.control, desk.run, other['id'], desk.send)
    focused('Beta | d', count=2, expected=second)
    desk.send('key', 'ctrl+shift+W' if desk.remote else 'ctrl+shift+w')
    focused('Alpha | a')
    desk.send('key', 'e')
    focused('Alpha | ae')
    desk.send('key', 'BackSpace')
    focused('Alpha | a')
    report['steps'].append('Closed the second Chrome window and resumed editing the original')

    # The most recently focused browser window may be private. Chrome
    # chooses the regular target for external documents, even in one PID.
    desk.send('key', 'ctrl+shift+N' if desk.remote else 'ctrl+shift+n')

    def private_window():
        window = second_window()
        if window and 'Incognito' in window['title']:
            return window

    private = wait(private_window, 'focused Chrome Incognito window', 20)
    assert private['backend'] == 'wayland' and private['pid'] == pid
    report['private_window_pid'] = [private['id'], pid]
    fixture['documents'].launch_from_files(desk, files, home/report['pages'][1][0])
    focused('Beta | ready', count=2)
    desk.send('key', 'f')
    focused('Beta | f', count=2)
    activate_window_menu(desk.control, desk.run, private['id'], desk.send)
    restored = wait(private_window, 'return to the original Incognito window')
    assert restored['id'] == private['id'] and restored['title'] == private['title']
    desk.send('key', 'ctrl+shift+W' if desk.remote else 'ctrl+shift+w')
    focused('Beta | f')
    desk.send('key', 'g')
    focused('Beta | fg')
    desk.send('key', 'ctrl+w')
    focused('Alpha | a')
    report['steps'].append('External file opened in the regular window while Incognito stayed separate')

    # Keep the destination open before the transfer, so success depends on
    # Files observing Chrome's rename without navigating or reloading.
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    downloads = home/DOWNLOADS

    def state():
        return fixture['recovery'].files_state(desk.run)

    def visible(group, key, value):
        return next((row['geometry'] for row in state().get('ui', {}).get(group, [])
                     if row[key] == value), None)

    place = wait(lambda: visible('visiblePlaces', 'path', str(downloads)), 'configured Downloads location')
    desk.click(desk.window(fixture['recovery'].FILES), place)
    wait(lambda: state().get('path') == str(downloads) and visible('visibleRows', 'name', NAME),
         'Files lists the original download')
    desk.send('key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    desk.send('key', 'ctrl+alt+l')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    report['steps'].append('Home and Downloads shortcuts navigate the existing tab')
    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | a')
    desk.send('key', 'Tab', 'key', 'Return')
    focused('Alpha | downloaded')
    target = downloads/'Luma 下载 #1 (1).txt'
    wait(lambda: target.is_file() and target.read_bytes() == TEXT.encode(), 'Chrome saves a distinct download', 15)
    assert (downloads/NAME).read_bytes() == ORIGINAL.encode()
    wait(lambda: {p.name for p in downloads.iterdir()} == {NAME, target.name}, 'no partial download remains')
    wait(lambda: {r['name'] for r in state().get('rows', [])} == {NAME, target.name},
         'background Files lists both final names without temporary rows')
    report['download'] = dict(directory=downloads.name, original=NAME, saved=target.name, bytes=target.stat().st_size)
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    row = wait(lambda: visible('visibleRows', 'name', target.name), 'Files shows the renamed download')
    desk.click(desk.window(fixture['recovery'].FILES), row)
    desk.send('key', 'space')
    wait(lambda: (s := state()).get('preview', {}).get('name') == target.name
         and s['ui']['previewOpened'] and s['ui']['previewTextPrefix'] == TEXT, 'Quick Look shows the new text')
    report['steps'].append('Downloads collision preserved original and Files previewed ' + target.name)

    desk.send('key', 'space')
    wait(lambda: not state()['ui']['previewVisible'], 'Space closes Quick Look')
    desk.send('key', 'space')
    wait(lambda: (s := state())['ui']['previewOpened'] and s['ui']['previewTextPrefix'] == TEXT,
         'Space reopens the same selection without another click')
    desk.send('key', 'Escape')
    wait(lambda: not state()['ui']['previewVisible'], 'Escape closes Quick Look')
    desk.send('key', 'alt+Left')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    report['steps'].append('Space toggles Quick Look and Back returns to Home')

    # Pass a real path through both Wayland clipboard owners. The browser
    # must provide a fresh selection before Files navigates from Home.
    desk.send('key', 'ctrl+alt+l')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    desk.send('key', 'ctrl+l')
    wait(lambda: state()['ui'].get('addressLabel') == str(downloads), 'editable Downloads path')

    def copy_selection(app):
        generation = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+c')
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation,
             app + ' offers a new Wayland clipboard selection')

    copy_selection('Files')
    desk.send('key', 'Escape', 'key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | downloaded')
    desk.send('key', 'shift+Tab', 'key', 'ctrl+a', 'key', 'ctrl+v')
    focused('Alpha | ' + str(downloads))
    desk.send('key', 'ctrl+z')
    focused('Alpha | a')
    desk.send('key', 'ctrl+shift+Z' if desk.remote else 'ctrl+shift+z')
    focused('Alpha | ' + str(downloads))
    desk.send('key', 'ctrl+a')
    copy_selection('Chrome')
    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    desk.send('key', 'ctrl+l', 'key', 'ctrl+v', 'key', 'Return')
    fixture['recovery'].expect_tabs(desk.run, [downloads], 0)
    report['steps'].append('Files → Chrome paste, undo, redo → Files opens the copied path')

    activate_window_menu(desk.control, desk.run, report['window_pid'][0], desk.send)
    focused('Alpha | ' + str(downloads))
    desk.send('key', 'ctrl+w')

    def returned_to_files():
        windows = [w for w in desk.control.state()['state']['windows'] if w['mapped']]
        return not any(w['app_id'] == 'google-chrome' for w in windows) and any(
            w['id'] == files['id'] and w['active'] for w in windows)

    wait(returned_to_files, 'closing the last Chrome tab restores Files focus')
    desk.send('key', 'ctrl+shift+h')
    fixture['recovery'].expect_tabs(desk.run, [home], 0)
    report['steps'].append('Closing the last Chrome tab returns keyboard focus to Files')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--video', action='store_true', help='test HTML video fullscreen with FFmpeg and xwd')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='chrome-file-tabs-', dir=fixture['ROOT']/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()
    report = dict(passed=False, remote=args.remote_input, steps=[],
                  version=subprocess.check_output([chrome, '--version'], text=True).strip(),
                  pages=[('Alpha 中文 #1.html', 'Alpha', 'a'), ('Beta 100%.html', 'Beta', 'b')])
    (home/DOWNLOADS).mkdir()
    (home/DOWNLOADS/NAME).write_text(ORIGINAL, encoding='utf-8')
    if args.video:
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=blue:s=320x180:r=24:d=1[b];color=red:s=320x180:r=24:d=1[r];'
                        '[b][r]concat=n=2:v=1:a=0', '-c:v', 'libx264', '-threads', '1',
                        str(home/'video.mp4')], check=True)
    originals = {}
    for name, title, _ in report['pages']:
        fixture['local_page'](home/name, title)
        if title == 'Beta':
            # Chrome can display the saved title before the reopened page
            # receives input. Wait for the fixture's own focused frame.
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<script>
addEventListener('pageshow', () => {
    function ready() {
        if (document.activeElement === document.querySelector('input') && document.hasFocus())
            document.title = 'Beta | ready';
        else requestAnimationFrame(ready);
    }
    requestAnimationFrame(ready);
});
</script>""")
        if args.video and title == 'Beta':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write("""<button>Play fullscreen</button><video muted loop src="video.mp4"></video>
<script>
const video = document.querySelector('video');
document.querySelector('button').onclick = () => {
    video.requestFullscreen();
    video.play();
};
document.onfullscreenchange = () => {
    const full = document.fullscreenElement === video;
    document.title = full ? 'Beta | video' : 'Beta | exited ' + document.querySelector('input').value;
    if (!full) video.pause();
};
</script>""")
        if title == 'Alpha':
            with (home/name).open('a', encoding='utf-8') as page:
                page.write(f"""<a download="{NAME}" href="data:text/plain;charset=utf-8,{TEXT}">Download</a>
<script>
document.querySelector('a').addEventListener('click', e => {{
    if (e.isTrusted) document.title = 'Alpha | downloaded';
}});
</script>""")
        originals[name] = (home/name).read_bytes()
    try:
        options = ('--profile', 'release', '--chromium-executable', str(chrome))
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False,
                            extra_args=options) as (_, session), ControlClient(session['runtime']) as control:
            (profile/'config/user-dirs.dirs').write_text(f'XDG_DOWNLOAD_DIR="$HOME/{DOWNLOADS}"\n')
            (profile/'config/mimeapps.list').write_text(
                '[Default Applications]\ntext/html=org.luma.Chromium.desktop;\n')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(helpers.Desktop(run, session, control, remote), home, report,
                         session if args.video else None)
            finally:
                if remote:
                    remote.close(control)
        assert all((home/name).read_bytes() == data for name, data in originals.items())
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
