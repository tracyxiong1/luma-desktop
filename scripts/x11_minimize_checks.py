"""X11 state, actual input and process-failure checks for the GTK integration run."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading

from capture import capture
from validation import wait
from validation_dock import activate_window, activate_window_menu


def check_minimize(control, session, run, command, client, ev, record):
    xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    def windows():
        return control.state()['state']['windows']
    def by_id(identity):
        return next((w for w in windows() if w['id'] == identity), None)
    def titled(title):
        return next((w for w in windows() if w['title'] == title), None)
    def parent():
        return titled('Luma GTK Modal')
    def dialog():
        return titled('Luma GTK Modal Dialog')
    def note():
        return titled('Luma Notes')
    def prop(w, name='WM_STATE'):
        return subprocess.check_output(['xprop', '-id', str(w['x11_id']), name], env=xenv, text=True)
    def hidden(w):
        current = by_id(w['id'])
        return current and current['minimized'] and not current['active'] and not current['visible']
    def state(w, iconic):
        value = prop(w)
        assert ('Iconic' if iconic else 'Normal') in value, value
        assert ('_NET_WM_STATE_HIDDEN' in prop(w, '_NET_WM_STATE')) == iconic
        attributes = subprocess.check_output(['xwininfo', '-id', str(w['x11_id'])], env=xenv, text=True)
        assert ('Map State: IsUnMapped' if iconic else 'Map State: IsViewable') in attributes, attributes
    def lists():
        value = subprocess.check_output(['xprop', '-root', '_NET_CLIENT_LIST', '_NET_CLIENT_LIST_STACKING'], env=xenv, text=True)
        for line in value.splitlines():
            ids = [int(v, 16) for v in re.findall(r'0x[0-9a-fA-F]+', line)]
            assert len(ids) == len(set(ids)), value
            expected = {w['x11_id'] for w in windows() if w['backend'] == 'x11' and w['role'] == 'application'}
            assert set(ids) == expected, (value, expected)
        return value
    def activate(w, expected=None):
        activate_window_menu(control, run, w['id'], ev, expected_window_id=(expected or w)['id'])
        wait(lambda: (v := by_id((expected or w)['id'])) and v['active'] and v['visible'], 'restored X11 focus')
    def minimize(w):
        activate_window_menu(control, run, w['id'], ev, operation='minimize')
    def start_restore(original):
        reply = activate_window_menu(control, run, original['id'], ev, wait_for_focus=False)
        assert reply['window_action']['action_state'] == 'deferred', reply
        pending = by_id(original['id'])
        assert pending['restoring'] and not pending['visible'] and not pending['active'], pending
    def type_parent(value, expected):
        command('geometry')
        w = parent(); box = json.loads((run/'gtk-geometry.json').read_text())['entry']
        ev('mousemove', w['x'] + box[0] + 15, w['y'] + box[1] + box[3]//2, 'click', 1)
        ev('key', 'ctrl+End'); ev('type', '--clearmodifiers', '--', value)
        wait(lambda: client()['text'] == expected, 'retained X11 entry input')
    def type_note(value, expected):
        activate(note()); w = note()
        ev('mousemove', w['x']+100, w['y']+180, 'click', 1)
        ev('key', 'ctrl+End'); ev('type', '--clearmodifiers', '--', value)
        wait(lambda: (run/'input.txt').read_text() == expected, 'native input while X11 hidden')
    def pause(action):
        # A timer resumes the owned server even if an unexpected synchronous X
        # round-trip stalls the compositor or the control request raises.
        pid = session['xwayland_pid']; os.kill(pid, signal.SIGSTOP)
        def stopped():
            return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0] == 'T'

        timer = threading.Timer(12, lambda: os.kill(pid, signal.SIGCONT)); timer.start()
        try:
            wait(stopped, 'private XWayland stops', 2)
            action()
            assert stopped(), 'XWayland resumed before the requested actions completed'
        finally:
            os.kill(pid, signal.SIGCONT); timer.cancel(); timer.join()

    os.kill(session['x11_pid'], signal.SIGTERM)
    wait(lambda: not titled('Luma X11 Probe'), 'extra launch fixture exits')
    original = parent()
    command('minimize')
    wait(lambda: hidden(original), 'X11 minimized identity')
    state(original, True); lists()
    wait(lambda: original['id'] not in control.request('metrics')['presented_windows'], 'no minimized X11 frame')
    old_shell = session['shell_pid']; os.kill(old_shell, signal.SIGKILL)
    def replacement_shell():
        current = json.loads((run/'session.json').read_text())
        shell = next((w for w in windows() if w['shell_panel'] == 'dock'
                      and w['pid'] == current['shell_pid'] and w['visible']), None)
        return shell if current['shell_pid'] != old_shell else None
    shell = wait(replacement_shell, 'fresh Shell')
    session['shell_pid'] = shell['pid']
    wait(lambda: any(w['id'] == original['id'] and w['minimized'] for w in
         json.loads((run/'shell-state.json').read_text())['state']['windows']), 'new Dock receives hidden X11 identity')
    activate(note())
    wait(lambda: shell['id'] in control.request('metrics')['presented_windows'], 'registered Dock presented')
    (run/'dock-click.json').write_text(json.dumps(shell,indent=2)+'\n')
    capture(session['display'], session['xauthority'], run/'x11-minimized.png', session['host_window'])
    activate_window(control, run, original['id'], ev)
    wait(lambda: parent()['active'] and parent()['visible'], 'actual Dock restores X11')
    assert parent()['id'] == original['id'] and parent()['x11_id'] == original['x11_id']
    expected = client()['text'] + '-dock'; type_parent('-dock', expected)
    state(parent(), False); lists()
    record('ICCCM client and frame unmap; new Shell Dock restores X11 identity and real input')

    for index in range(6):
        minimize(parent())
        wait(lambda: hidden(original), 'cycle minimized from the Dock')
        command('minimize')
        state(original, True); lists()
        if index % 2:
            command('deiconify')
            wait(lambda: parent()['active'] and parent()['visible'], 'GTK deiconify via MapWindow')
        else:
            activate(note())
            activate_window(control, run, original['id'], ev)
            wait(lambda: parent()['active'] and parent()['visible'], 'Dock click after focus snapshot')
        expected += f'-{index}'; type_parent(f'-{index}', expected)
        state(parent(), False); lists()
        assert parent()['id'] == original['id']
    record('six X11 cycles retain input and unique client lists; GTK MapWindow deiconifies', cycles=6)

    command('minimize'); wait(lambda: hidden(original), 'before hidden resize')
    subprocess.run(['xdotool', 'windowsize', str(original['x11_id']), '550', '360'], env=xenv, check=True)
    wait(lambda: hidden(original) and parent()['width'] == 550 and parent()['height'] == 360, 'hidden configure updates geometry only')
    command('deiconify'); wait(lambda: parent()['active'], 'restore configured X11')
    expected += '-resize'; type_parent('-resize', expected)
    record('ConfigureNotify while minimized updates retained geometry without presenting the window')

    command('open'); wait(lambda: dialog() and dialog()['active'], 'modal for minimize')
    child = dialog()
    minimize(child)
    wait(lambda: hidden(original) and hidden(child), 'transient group minimized')
    state(original, True); state(child, True)
    type_note('-hidden', 'unrelated-hidden')
    command('close'); wait(lambda: not by_id(child['id']), 'destroy minimized child')
    command('open')
    wait(lambda: dialog() and hidden(dialog()), 'new transient of minimized parent stays hidden')
    child = dialog()
    assert child['parent'] == original['id'] and note()['active']
    command('prepare_parent')
    independent = wait(lambda: (w := titled('Luma GTK Independent')) and w['visible'] and w,
                       'independent window is admitted and visible')
    assert not independent['minimized'] and hidden(original)
    activate(original, child)
    ev('type', '--clearmodifiers', 'group-restored')
    wait(lambda: client()['dialog_text'] == 'group-restored', 'modal input after group restore')
    assert client()['text'] == expected
    state(parent(), False); state(dialog(), False); lists()
    command('close'); wait(lambda: not dialog(), 'close group dialog')
    record('minimized transient groups preserve modality; new child stays hidden and independent window remains usable')

    command('minimize'); wait(lambda: hidden(original), 'before delayed restore')
    activate(note())
    def delayed_restore():
        start_restore(original)
        activate(note())
    pause(delayed_restore)
    wait(lambda: parent()['visible'] and not parent()['restoring'], 'buffer after XWayland resume')
    assert note()['active'] and not parent()['active']
    type_note('-late', 'unrelated-hidden-late')
    record('paused XWayland restore waits for a buffer; later native activation cancels pending X11 focus')

    command('minimize'); wait(lambda: hidden(original), 'before canceled restore')
    def canceled_restore():
        start_restore(original)
        minimize(parent())
        assert hidden(original)
    pause(canceled_restore)
    wait(lambda: hidden(original), 'late remap cannot resurrect minimized window')
    state(original, True)
    command('deiconify'); wait(lambda: parent()['active'], 'deiconify after canceled restore')
    expected += '-cancel'; type_parent('-cancel', expected)
    lists()
    record('minimize cancels an in-flight restore; delayed buffers do not resurrect or focus the window')

    command('minimize'); wait(lambda: hidden(original), 'before client withdrawal')
    command('hide_parent')
    wait(lambda: not by_id(original['id']), 'synthetic withdrawal of already-unmapped client')
    assert 'window state:' not in prop(original), prop(original)
    denied = control.request('activate', window=original['id'])
    assert denied['status'] == 'rejected'
    command('show_parent'); wait(lambda: parent() and parent()['visible'], 'withdrawn client remaps')
    assert parent()['id'] != original['id']
    activate(parent())
    expected += '-withdraw'; type_parent('-withdraw', expected)
    lists()
    minimize(independent)
    wait(lambda: hidden(independent), 'independent minimized before destruction')
    command('close_independent'); wait(lambda: not by_id(independent['id']), 'destroy hidden X11 role')
    lists()
    record('synthetic withdrawal and destruction remove hidden IDs; later map gets a new usable identity')

    capture(session['display'], session['xauthority'], run/'x11-minimize-restored.png', session['host_window'])
    command('minimize'); wait(lambda: hidden(parent()), 'before XWayland crash')
    os.kill(session['xwayland_pid'], signal.SIGKILL)
    wait(lambda: not any(w['backend'] == 'x11' for w in windows()), 'crash removes hidden X11 entries')
    type_note('-survived', 'unrelated-hidden-late-survived')
    record('XWayland crash removes minimized entries while native Notes remains editable')
