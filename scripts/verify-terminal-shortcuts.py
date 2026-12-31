#!/usr/bin/env python3
"""Check Luma Terminal shortcuts through the Launcher and an isolated HD desktop."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time

from application_model import process_start
from terminal_session import APP_ID, VTE_LIBRARY
from validation import verification_root, wait
from validation_apps import desktop, foreground


ROOT = Path(__file__).resolve().parents[1]
BASH_RC = r"""PS1='lab $ '
{ printf '%s\n' "$$" "$PPID" "$PWD"; tty; } > "$HOME/$$.tmp"
mv -- "$HOME/$$.tmp" "$HOME/shell-$$"
mark() { echo "$$" > "$HOME/$1"; }
report() { printf '\033]0;Weekly report\007Report saved\n'; }
ready() {
    # Wait for VTE to process Readline's bracketed-paste reset before cat starts.
    local reply
    printf '\033[5n' > /dev/tty
    IFS= read -rs -n 4 -t 5 reply && [[ $reply == $'\033[0n' ]]
}
expire() {
    sh -c 'while [ ! -f finish ]; do sleep .05; done'
    mark returned
}
"""


def exercise(desk, page, home, out, result):
    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def shot(name):
        page.wait_for_timeout(500)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        assert foreground(desk)['pid'] == first['pid']
        result['screenshots'][name] = hashlib.sha256(page.screenshot(path=out/name)).hexdigest()

    key = page.keyboard.press

    def enter(text):
        page.keyboard.type(text, delay=15)
        key('Enter')

    def expect(path, text):
        try:
            wait(lambda: path.is_file() and path.read_bytes() == text, path.name + ' contains the expected bytes')
        except AssertionError:
            result['mismatch'] = dict(fixture=path.name, length=path.stat().st_size if path.exists() else None)
            if foreground(desk, lambda w: w['pid'] == first['pid']):
                shot('mismatch.png')
            raise

    def mark(name, pid):
        enter('mark ' + name)
        expect(home/name, f'{pid}\n'.encode())

    def launch():
        rows = json.loads((desk.run/'application-service-state.json').read_text())['launches']
        return next((row for row in rows if row['pid'] == first['pid']
                     and row['desktop_id'] == APP_ID + '.desktop'), None)

    def focused(window):
        return foreground(desk, lambda w: w['id'] == window['id'] and w['pid'] == window['pid'])

    def modal():
        return foreground(desk, lambda w: w['id'] != first['id'] and w['pid'] == first['pid']
                          and w['width'] < first['width'])

    def respond(*buttons):
        wait(modal, 'a terminal confirmation owns focus')
        for button in buttons:
            key(button)
        wait(lambda: focused(first), 'focus returns to the same terminal')

    shells = {}

    def spawned():
        paths = wait(lambda: [p for p in home.glob('shell-*') if p not in shells], 'a new shell and PTY')
        path, = paths
        pid, parent, cwd, tty = path.read_text().splitlines()
        assert int(parent) == first['pid'] and cwd == str(home) and tty.startswith('/dev/pts/')
        assert all(tty != other for child, ticks, other in shells.values() if process_start(child) == ticks)
        ticks = process_start(int(pid))
        assert ticks
        shells[path] = (int(pid), ticks, tty)
        return int(pid)

    def reaped(pid):
        ticks = shells[home/f'shell-{pid}'][1]
        wait(lambda: process_start(pid) != ticks, 'closed shell is reaped')

    def read_to(name, shell=None):
        shell = shell or original
        enter('ready && cat > ' + name)
        path = home/name

        def reading():
            # Opening the redirection is not proof that job control has
            # already switched to cat. Do not race a paste across that switch.
            if not path.exists() or process_start(shell) != shells[home/f'shell-{shell}'][1]:
                return False
            tpgid = int(Path(f'/proc/{shell}/stat').read_text().rsplit(') ', 1)[1].split()[5])
            return tpgid > 0 and tpgid != shell

        wait(reading, 'the foreground process is reading from the PTY')
        return path

    def copy(prefix):
        generation = desk.control.request('metrics')['clipboard_generation']
        key(prefix + '+c')
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation,
             'the selected text reached the session clipboard')

    (home/'.bashrc').write_text(BASH_RC)
    first = desk.open_app('Luma Terminal', APP_ID)
    first = wait(lambda: (row := launch()) and first['id'] in row['window_ids'] and focused(first),
                 'Launcher owns the focused Terminal')
    original = spawned()
    mark('initial', original)
    enter('stty size > size')
    expect(home/'size', b'26 88\n')
    # The same 88x26 PTY can use taller fallback glyphs under zh_CN.
    cell = (first['width'] - 24) / 88
    line = (first['height'] - 44 - 20) / 26
    x, y = first['x'] + 12, first['y'] + 44 + 10 + round(line * 1.5)
    for prefix, word in (('Meta', 'Orbit'), ('Control+Shift', 'Azure')):
        key('Control+l')
        enter('echo ' + word)
        page.wait_for_timeout(300)
        desk.send('mousemove', x+round(2*cell), y, 'click', 1, 'click', 1)
        copy(prefix)
        if prefix == 'Meta':
            key('Meta+v')
            shot('01-paste.png')
            key('Control+c')
        target = read_to(word)
        key('Meta+f')  # An unbound Command chord must not inject text.
        key(prefix + '+v')
        page.wait_for_timeout(250)
        assert target.read_bytes() == b''
        key('Enter')
        key('Control+d')
        expect(target, (word+'\n').encode())
        mark('after-' + word, original)
        record(prefix + ' copy/paste delivers only the selected word after Return')

    key('Control+l')
    target = read_to('unselected')
    key('Meta+c')
    key('Control+Shift+c')
    enter('untouched')
    key('Control+d')
    expect(target, b'untouched\n')
    record('Copy without a selection neither injects letters nor interrupts the foreground process')

    target = read_to('literal')
    key('Control+v')
    key('Control+c')
    key('Enter')
    key('Control+d')
    expect(target, b'\x03\n')
    read_to('interrupt')
    key('Control+c')
    mark('interrupted', original)
    record('Ctrl+V quotes the next byte and Ctrl+C interrupts the foreground process')

    key('Control+l')
    enter(r"printf 'Orbit\nAzure\n'")
    page.wait_for_timeout(300)
    desk.send('mousemove', x, y, 'mousedown', 1, 'mousemove', x+round(4.6*cell), y+round(line), 'mouseup', 1)
    copy('Meta')
    target = read_to('multiline')
    key('Meta+v')
    wait(modal, 'line breaks require confirmation')
    shot('02-paste-confirmation.png')
    respond('Enter')  # Cancel is the default.
    key('Meta+v')
    respond('Tab', 'Enter')
    page.wait_for_timeout(250)
    assert target.read_bytes() == b''
    key('Enter')
    key('Control+d')
    expect(target, b'Orbit Azure\n')
    record('Multi-line paste cancels by default and explicit acceptance inserts one unsubmitted line')

    enter('expire')
    page.wait_for_timeout(250)
    key('Meta+v')
    wait(modal, 'confirmation is bound to the current foreground process')
    (home/'finish').touch()
    expect(home/'returned', f'{original}\n'.encode())
    respond('Tab', 'Enter')
    mark('no-leak', original)
    record('A pasted line cannot be redirected to a shell after the foreground process exits')

    key('Meta+t')
    second = spawned()
    mark('tab', second)
    key('Control+l')
    enter('report')
    shot('03-tabs.png')
    key('Meta+1')
    mark('first', original)
    key('Control+Tab')
    mark('second', second)
    target = read_to('survived', second)
    key('Meta+w')
    wait(modal, 'closing a tab with a foreground process requires confirmation')
    shot('04-close-confirmation.png')
    respond('Escape')
    enter('still running')
    expect(target, b'still running\n')
    key('Meta+w')
    respond('Tab', 'Enter')
    reaped(second)
    mark('after-close', original)
    record('New Tab has an independent PTY, switching preserves both shells and busy close can be cancelled')

    desk.send('mousemove', first['x'] + first['width'] - 22, first['y'] + 22, 'click', 1)
    third = spawned()
    mark('added', third)
    key('Meta+w')
    reaped(third)
    mark('after-add', original)
    record('The titlebar plus button creates a tab and Command+W closes just that tab')

    result['new_window_samples'] = {}

    def check_new_window(shortcut, label, screenshot):
        key('Control+l')
        enter('echo Original')
        started = time.monotonic()
        samples = result['new_window_samples'][shortcut] = []

        def new_window():
            managed = launch()['window_ids']
            windows = [w for w in desk.state()['windows'] if w['app_id'] == APP_ID]
            sample = [dict(id=w['id'], active=w['active'], visible=w['visible'], mapped=w['mapped'],
                           buffer=bool(w['buffer']), managed=w['id'] in managed,
                           same_client=w['client_generation'] == first['client_generation'],
                           same_owner=w['application'] == first['application'])
                      for w in windows]
            if not samples or samples[-1]['windows'] != sample:
                samples.append(dict(ms=round((time.monotonic() - started) * 1000), windows=sample))
            return next((w for w in windows if w['id'] != first['id'] and w['active'] and w['visible']
                         and w['mapped'] and w['buffer'] and w['id'] in managed), None)

        if result['ime']:
            def ime_ready():
                gate = desk.control.request('metrics')['ime_gate']
                return (focused(first) and desk.state()['input_method_keyboard_grabbed']
                        and gate['pending_keys'] == 0
                        and gate['grab_generation'] >= gate['required_grab_generation'] > 0)
            wait(ime_ready, 'the focused terminal has a live input method')
        assert not new_window() and focused(first)
        if result['mac_keys'] and shortcut == 'Meta+n':
            # A Mac viewer can see Command-up before the companion release.
            assert page.evaluate("navigator.platform === 'MacIntel' && document.hasFocus()"
                                 " && document.activeElement instanceof HTMLCanvasElement")
            page.keyboard.down('MetaRight')
            page.keyboard.down('KeyN')
            page.keyboard.up('MetaRight')
            try:
                other = wait(new_window, 'Command-up focuses the new Terminal before a late N release')

                def drained():
                    metrics = desk.control.request('metrics')
                    gate = metrics['ime_gate']
                    return (metrics['keyboard_pressed_count'] == metrics['system_keys']['physical_keys']
                            == gate['pending_keys'] == gate['suppressed_keys'] == 0)

                wait(drained, 'Command-up drains the shortcut even without an N release')
            finally:
                page.keyboard.up('KeyN')
        else:
            key(shortcut)
            other = wait(new_window, 'the managed new Terminal window takes keyboard focus')
        assert other['pid'] == first['pid']
        assert other['client_generation'] == first['client_generation']
        wait(lambda: set(launch()['window_ids']) == {first['id'], other['id']}, 'both windows remain managed')
        # The first mapped frame can precede Application Service grouping.
        assert focused(other)['application'] == first['application']
        child = spawned()
        mark('window-' + label, child)
        key('Control+l')
        enter('echo New window')
        shot(screenshot)
        enter('exit')
        reaped(child)
        wait(lambda: focused(first) and launch()['window_ids'] == [first['id']], 'original window regains focus')
        mark('after-window-' + label, original)
        record(shortcut + ' focuses a new window with its own PTY and leaves the original shell intact')

    check_new_window('Meta+n', 'command', '05-windows.png')
    check_new_window('Control+Shift+n', 'control', '06-windows.png')

    key('Meta+w')
    reaped(original)
    wait(lambda: launch()['exit_code'] == 0 and not desk.window(APP_ID), 'clean final close')
    log = (desk.run/'applications'/launch()['instance']/'output.log').read_text()
    assert not any(marker in log for marker in ('Traceback', 'CRITICAL', 'ERROR'))
    assert len(list(home.glob('shell-*'))) == len(shells)
    record('All expected shells were reaped and the managed terminal exited successfully')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='new evidence directory')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--with-ime', action='store_true', help='Exercise shortcuts with the session input method')
    parser.add_argument('--mac-keys', action='store_true', help='Simulate a Mac viewer releasing Command before N')
    args = parser.parse_args()
    out = (args.output or verification_root(ROOT)/f'terminal-shortcuts-{time.time_ns()}').resolve()
    out.mkdir(mode=0o700, parents=True)
    files = (Path(__file__).resolve(), ROOT/'scripts/luma-terminal.py', ROOT/VTE_LIBRARY,
             ROOT/'scripts/validation_apps.py', ROOT/'remote/text-input.js', ROOT/'remote/viewer.js')

    def digests():
        return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}

    result = dict(passed=False, checks=[], screenshots={}, sources=digests(), chinese=args.chinese,
                  ime=args.with_ime, mac_keys=args.mac_keys)
    try:
        with tempfile.TemporaryDirectory(dir=out) as base:
            env = dict(SHELL='/bin/bash', XDG_DATA_DIRS=str(Path(base)/'empty'))
            if args.chinese:
                env['LC_ALL'] = 'zh_CN.UTF-8'
            with desktop(Path(base), extra_env=env, ime=args.with_ime, mac_keys=args.mac_keys) as (desk, page):
                assert bool(desk.session.get('ime_pid')) == args.with_ime
                assert desk.session['terminal_backend'] == 'vte'
                result['core'] = desk.session['compositor_build']['sha256']
                result['chromium'] = page.context.browser.version
                exercise(desk, page, Path(base)/'home', out, result)
        assert len(result['checks']) == 11 and set(result['new_window_samples']) == {'Meta+n', 'Control+Shift+n'}
        assert result['sources'] == digests()
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(out, flush=True)


if __name__ == '__main__':
    main()
