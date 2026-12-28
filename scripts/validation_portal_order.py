"""Exercise queued input and delayed replies against live Portal surfaces."""
from contextlib import contextmanager
import os
import select
import shlex

from capture import capture
from validation import paused_process, wait
from validation_remote import _transport


def choice_locker(base, build_fixture):
    locker, protocol = build_fixture(base)
    commands = base/'lock-commands'
    commands.mkdir(mode=0o700)
    wrapper = base/'test-locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
    wrapper.chmod(0o700)
    return locker, protocol, commands, wrapper


def unlock_choice(desk, commands):
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'private locker receives the keyboard')
    desk.send('key', 'a', 'Return')
    wait(lambda: desk.control.request('metrics')['session_lock'] == 'unlocked', 'private desktop unlocked')


def lock_before_resume(desk, commands, evidence):
    if evidence['mode'] != 'control':
        desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: desk.control.request('metrics')['session_lock'] == 'locked', 'private desktop locked')
    if evidence['mode'] == 'round-trip':
        unlock_choice(desk, commands)
    evidence['resume_state'] = desk.control.request('metrics')['session_lock']


@contextmanager
def delayed_choice(desk, commands, evidence, *, app_id='org.luma.OpenLink', after_exit=None):
    """Keep only this fixture's backend stopped until the real chooser exits."""
    pid = evidence['chooser']
    with os.fdopen(os.pidfd_open(pid), 'rb') as child, paused_process(desk.session['portal_backend_pid']):
        yield
        wait(lambda: select.select([child], [], [], 0)[0], 'the real chooser exits after approval')
        wait(lambda: not desk.window(app_id), 'chooser no longer owns a surface')
        evidence['exited_before_resume'] = True
        if after_exit is not None:
            after_exit()
        if evidence['mode'] != 'control':
            evidence['exited_before_lock'] = True
        lock_before_resume(desk, commands, evidence)


def focus_cancel(desktop, access):
    # Traverse real focus stops, including the region presets. An accessible
    # action on Cancel would skip the keyboard delivery path under test.
    for _ in range(8):
        if access.find('Cancel', focused=True):
            return
        desktop.send('key', 'Tab', 'sleep', .12)
    access.node('Cancel', focused=True)


def button_box(access, title, action, role=None):
    left, top, width, height = wait(lambda: next((n['rect'] for n in access.snapshot()
        if n.get('name') == title and n.get('role') in ('frame', 'window', 'dialog') and n.get('rect')), None),
        'accessible dialog frame for '+title)
    x, y, w, h = access.node(action, role)['rect']
    assert 0 <= x-left < x-left+w <= width and 0 <= y-top < y-top+h <= height
    return dict(x=x-left, y=y-top, width=w, height=h)


@contextmanager
def held_button(desktop, access, window, label, evidence):
    """Require a painted press before changing the proposed decision."""
    box = button_box(access, window['title'], label, 'push button')
    point = desktop.hit_point(window, dict(box, width=box['width']/2, y=box['y']+box['height']/4))

    def pixel():
        session = desktop.session
        return capture(session['display'], session['xauthority'], None, session['host_window']).getpixel(point)

    idle = pixel()
    desktop.send('mousemove', *point, 'mousedown', 1)
    try:
        pressed = wait(lambda: rgb if (rgb := pixel()) != idle else None, label+' paints its pressed state')
        evidence.update(button=box, point=point, idle=idle, pressed=pressed)
        yield
        assert button_box(access, window['title'], label, 'push button') == box
    finally:
        desktop.send('mouseup', 1)


def cancel_application(desktop, access, window, application, result, label):
    title = window['title']
    desktop.click(window, button_box(access, title, application))
    access.node(application, 'list item', selected=True)
    focus_cancel(desktop, access)
    access.node(application, 'list item', selected=True)
    return cancel_first(desktop, access, window, button_box(access, title, 'Open'), result, label)


def cancel_first(desktop, access, window, button, result, label):
    assert label in ('cancel_first', 'cancel_only')
    return ordered_input(desktop, access, window, button, result, label)


SHARE_FOCUSED = ('approve_first', 'cancel_click', 'approve_then_cancel', 'share_click', 'escape_then_share')


@contextmanager
def ordered_input(desktop, access, window, button, result, label):
    """Send one frame containing the queued key and pointer edges."""
    assert label in ('cancel_first', 'cancel_only', 'delayed_click', 'click_only', *SHARE_FOCUSED)
    access.node('Share Display' if label in SHARE_FOCUSED else 'Cancel', focused=True)
    remote = desktop.remote
    names = ('z', 'Return')
    if label == 'click_only':
        names = ()
    elif label in ('delayed_click', 'cancel_click', 'share_click'):
        names = ('z',)
    elif label == 'escape_then_share':
        names = ('z', 'Escape')
    payload = b''.join(_transport.key(remote.symbol(key), down) for key in names for down in (True, False))
    if label != 'cancel_only':
        remote.position = desktop.hit_point(window, button)
        payload += b''.join(_transport.pointer(mask, *remote.position) for mask in (0, 1, 0))
    evidence = result.setdefault(label, {})
    if not names:
        remote.send(payload, label)
        yield evidence
        return
    assert access.request('consume_key', text='z', delay_ms=25)
    try:
        remote.send(payload, label)
        yield evidence
    finally:
        evidence['consumed'] = access.request('stop_consuming_key')
    assert evidence['consumed'] == [0, 1], evidence
