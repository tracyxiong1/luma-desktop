"""X11 layout checks using real EWMH, GTK windows, pointers and server suspension."""
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import threading
import time

from capture import capture
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def check_layout(control, session, run, fixture, command, client, ev, record):
    xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    def windows():
        return control.state()['state']['windows']
    def titled(title):
        return next((w for w in windows() if w['title'] == title), None)
    def parent():
        return titled('Luma GTK Modal')
    def shell():
        return next(w for w in windows() if w['role'] == 'shell')
    def rect(w):
        return [w[k] for k in ['x', 'y', 'width', 'height']]
    def prop(w):
        return subprocess.check_output(['xprop', '-id', str(w['x11_id']), '_NET_WM_STATE'], env=xenv, text=True)
    def expect(geometry, axes=(False, False), full=False, target=parent):
        def matches():
            w = target()
            return w and rect(w) == geometry and not w['layout_pending'] and w['fullscreen'] == full and (
                w['maximized_horizontal'], w['maximized_vertical']) == axes and w
        w = wait(matches, f'X11 layout {geometry}, {axes}, fullscreen={full}')
        value = prop(w)
        for name, present in [('MAXIMIZED_HORZ', axes[0]), ('MAXIMIZED_VERT', axes[1]), ('FULLSCREEN', full)]:
            assert ('_NET_WM_STATE_' + name in value) == present, value
        assert w['buffer']['width'] == geometry[2] and w['buffer']['height'] == geometry[3], w
        details = subprocess.check_output(['xwininfo', '-id', str(w['x11_id'])], env=xenv, text=True)
        for name, number in [('Absolute upper-left X', geometry[0]), ('Absolute upper-left Y', geometry[1]),
                             ('Width', geometry[2]), ('Height', geometry[3])]:
            assert re.search(re.escape(name) + r':\s+' + str(number) + r'\b', details), details
        return w
    def hint(action, state, slot=1, second=None):
        args = ['/usr/bin/python3', str(ROOT/'scripts/x11-modal-state.py'), str(parent()['x11_id']),
                action, '--state', state, '--slot', str(slot)]
        if second:
            args += ['--second', second]
        subprocess.run(args, env=xenv, check=True)
    def layout(mode, target=parent):
        assert control.request(mode, window=target()['id'])['status'] == 'accepted'
    def activate(target=parent):
        identity = target()['id']
        assert control.request('activate', window=identity)['status'] == 'accepted'
        wait(lambda: any(w['id'] == identity and w['active'] for w in windows()), 'X11 focus')
    def input_text(value, scale=1):
        command('geometry')
        w = parent(); box = json.loads((run/'gtk-geometry.json').read_text())['entry']
        ev('mousemove', (w['x'] + box[0] + 12) * scale, (w['y'] + box[1] + box[3]//2) * scale, 'click', 1)
        ev('type', '--clearmodifiers', '--', value)
        wait(lambda: client()['text'] == value, 'X11 layout actual text')
        ev('key', 'ctrl+a', 'BackSpace'); wait(lambda: client()['text'] == '', 'clear layout text')
    floating = rect(parent())
    x, y, width, height = floating
    hint('add', 'vertical', 2); expect([x, 0, width, 680], (False, True))
    hint('add', 'horizontal'); expect([0, 0, 1280, 680], (True, True))
    capture(session['display'], session['xauthority'], run/'x11-layout-filled.png', session['host_window'])
    subprocess.run(['xdotool', 'windowsize', str(parent()['x11_id']), '400', '300'], env=xenv, check=True)
    time.sleep(.15); expect([0, 0, 1280, 680], (True, True))
    hint('remove', 'vertical'); expect([0, y, 1280, height], (True, False))
    hint('toggle', 'horizontal', 2); expect(floating)
    hint('toggle', 'horizontal', second='horizontal'); expect([0, y, 1280, height], (True, False))
    hint('invalid', 'vertical'); time.sleep(.1); expect([0, y, 1280, height], (True, False))
    hint('toggle', 'horizontal', second='horizontal'); expect(floating)
    record('independent EWMH axes, either slot, duplicate atoms and invalid action preserve floating geometry; constrained ConfigureRequest denied')

    hint('add', 'fullscreen', 2, 'vertical'); expect([0, 0, 1280, 800], (False, True), True)
    input_text('raw-fullscreen')
    assert not shell()['visible'] and not titled('Luma Notes')['visible']
    capture(session['display'], session['xauthority'], run/'x11-layout-fullscreen.png', session['host_window'])
    hint('remove', 'fullscreen', second='vertical'); expect(floating)
    hint('toggle', 'fullscreen', 2); expect([0, 0, 1280, 800], full=True)
    hint('toggle', 'fullscreen'); expect(floating)
    record('combined and toggled EWMH fullscreen states update actual geometry, isolate Dock and preserve keyboard input')

    layout('fullscreen'); expect([0, 0, 1280, 800], full=True)
    command('geometry')
    box = json.loads((run/'gtk-geometry.json').read_text())['combo']
    ev('mousemove', box[0]+box[2]//2, box[1]+box[3]//2, 'click', 1)
    popup = wait(lambda: next((w for w in windows() if w['role'] == 'popup' and w['backend'] == 'x11' and w['visible']), None), 'fullscreen X11 menu')
    assert popup['parent'] == parent()['id'], popup
    assert control.request('fullscreen', window=popup['id'])['status'] == 'rejected'
    assert not shell()['visible'] and not titled('Luma Notes')['visible'], windows()
    ev('key', 'Down', 'Return')
    wait(lambda: client()['selection'] == 'Second' and not any(w['id'] == popup['id'] for w in windows()), 'fullscreen menu selection')
    record('fullscreen override-redirect menu remains in its parent scene and accepts actual selection')
    command('open')
    child = wait(lambda: (w := titled('Luma GTK Modal Dialog')) and w['active'] and w['visible'] and w, 'fullscreen modal')
    assert parent()['visible'] and parent()['blocked_by'] == child['id']
    ev('type', '--clearmodifiers', 'fullscreen-modal')
    wait(lambda: client()['dialog_text'] == 'fullscreen-modal', 'fullscreen modal keyboard')
    activate(lambda: titled('Luma Notes')); assert shell()['visible']
    control.request('activate', window=parent()['id'])
    wait(lambda: titled('Luma GTK Modal Dialog')['active'] and not shell()['visible'], 'fullscreen modal reactivation')
    command('close'); wait(lambda: parent()['active'], 'fullscreen parent after modal close')
    layout('unfullscreen'); expect(floating)
    record('fullscreen X11 transient input and parent blocking survive unrelated native activation')

    pid = session['xwayland_pid']
    suspension = {'requests': []}
    resumed = threading.Event()
    def resume_server():
        resumed.set()
        os.kill(pid, signal.SIGCONT)
    def stopped():
        return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0] == 'T'
    os.kill(pid, signal.SIGSTOP)
    timer = threading.Timer(3, resume_server); timer.start()
    try:
        wait(stopped, 'XWayland actually stopped', 1)
        for mode in ['maximize', 'fullscreen', 'unmaximize', 'unfullscreen']:
            started = time.monotonic()
            layout(mode)
            suspension['requests'].append({'command': mode, 'seconds': time.monotonic()-started, 'still_stopped': stopped()})
        w = parent()
        suspension.update(snapshot=w, safety_timer_fired=resumed.is_set())
        assert not resumed.is_set() and stopped(), suspension
        assert w['layout_pending'] and not w['fullscreen'] and rect(w)[:2] == floating[:2], w
    finally:
        os.kill(pid, signal.SIGCONT); timer.cancel(); timer.join()
        (run/'xwayland-suspension.json').write_text(json.dumps(suspension, indent=2)+'\n')
    expect(floating)
    for _ in range(4):
        for mode in ['maximize', 'fullscreen', 'unfullscreen', 'unmaximize']:
            layout(mode)
        expect(floating)
    record('paused XWayland keeps layout pending; superseded and repeated requests restore the original rectangle', rapid_cycles=4)

    for initial in ['maximize', 'fullscreen']:
        command('prepare_parent', layout=initial)
        def independent():
            return titled('Luma GTK Independent')
        expect([0, 0, 1280, 680 if initial == 'maximize' else 800],
               (True, True) if initial == 'maximize' else (False, False), initial == 'fullscreen', independent)
        layout('unmaximize' if initial == 'maximize' else 'unfullscreen', independent)
        w = wait(lambda: (w := independent()) and not w['layout_pending'] and not w['fullscreen'] and not w['maximized'] and w, 'initial layout exit')
        assert 280 <= w['width'] <= 340 and 200 <= w['height'] <= 280, w
        command('close_independent'); wait(lambda: not independent(), 'initial layout client destroyed')
        activate()
    record('GTK initial maximized and fullscreen properties are honored on first map and restore their requested normal size')

    layout('maximize'); expect([0, 0, 1280, 680], (True, True))
    command('minimize'); wait(lambda: parent()['minimized'] and not parent()['visible'], 'filled X11 hidden')
    command('deiconify'); wait(lambda: parent()['active'], 'filled X11 restored')
    expect([0, 0, 1280, 680], (True, True)); input_text('filled-restored')
    layout('fullscreen'); expect([0, 0, 1280, 800], (True, True), True)
    command('minimize'); wait(lambda: parent()['minimized'], 'fullscreen X11 hidden')
    configuration = control.request('configure_output', width=640, height=480, scale=2)
    assert configuration['status'] == 'accepted'
    wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == configuration['configuration_id'], 'small 2x output')
    command('deiconify'); wait(lambda: parent()['active'], '2x fullscreen restoration')
    expect([0, 0, 640, 480], (True, True), True); input_text('scaled-fullscreen', 2)
    layout('unfullscreen'); expect([0, 0, 640, 360], (True, True))
    command('minimize'); wait(lambda: parent()['minimized'], 'before hidden layout exit')
    layout('unmaximize')
    wait(lambda: parent()['layout_pending'] and not parent()['visible'], 'hidden layout request waits for a buffer')
    command('deiconify'); wait(lambda: parent()['active'], 'hidden exit restored')
    expect([min(x, max(0, 640-width)), min(y, max(0, 480-height)), width, height])
    input_text('scaled-floating', 2)
    capture(session['display'], session['xauthority'], run/'x11-layout-restored-2x.png', session['host_window'])
    configuration = control.request('configure_output', width=1280, height=800, scale=1)
    wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == configuration['configuration_id'], 'restore output')
    command('geometry')
    record('filled/fullscreen minimize, hidden state exit and output shrink preserve X11 identity, original size and actual 2x-scaled input')
