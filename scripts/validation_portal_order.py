"""Exercise a completed keyboard cancellation followed by a queued pointer gesture."""
from contextlib import contextmanager

from validation_remote import _transport


def focus_cancel(desktop, access):
    # Traverse real focus stops, including the region presets. An accessible
    # action on Cancel would skip the keyboard delivery path under test.
    for _ in range(8):
        if access.find('Cancel', focused=True):
            return
        desktop.send('key', 'Tab', 'sleep', .12)
    access.node('Cancel', focused=True)


def button_box(access, title, action):
    left, top, width, height = access.node(title)['rect']
    x, y, w, h = access.node(action)['rect']
    assert 0 <= x-left < x-left+w <= width and 0 <= y-top < y-top+h <= height
    return dict(x=x-left, y=y-top, width=w, height=h)


def cancel_application(desktop, access, window, application, result, label):
    title = window['title']
    desktop.click(window, button_box(access, title, application))
    access.node(application, 'list item', selected=True)
    focus_cancel(desktop, access)
    access.node(application, 'list item', selected=True)
    return cancel_first(desktop, access, window, button_box(access, title, 'Open'), result, label)


@contextmanager
def cancel_first(desktop, access, window, button, result, label):
    access.node('Cancel', focused=True)
    remote = desktop.remote
    keys = b''.join(_transport.key(remote.symbol(key), down)
                    for key in ('z', 'Return') for down in (True, False))
    if label == 'cancel_first':
        remote.position = desktop.hit_point(window, button)
        keys += b''.join(_transport.pointer(mask, *remote.position) for mask in (0, 1, 0))
    else:
        assert label == 'cancel_only'
    assert access.request('consume_key', text='z', delay_ms=25)
    evidence = result[label] = {}
    try:
        remote.send(keys, label)
        yield evidence
    finally:
        evidence['consumed'] = access.request('stop_consuming_key')
    assert evidence['consumed'] == [0, 1], evidence
