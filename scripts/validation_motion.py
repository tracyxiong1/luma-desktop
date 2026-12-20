"""Check painted switcher feedback alongside the original Core actions."""
import json
import time

from capture import capture
from validation import wait
from validation_dock import activate_window_menu


def first_frame(read, matches, description):
    # The transition is shorter than an ordinary UI settling timeout. Observe
    # the published frames frequently enough to send input during the movement.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        frame = read()
        if frame and matches(frame):
            return frame
        time.sleep(0.005)
    raise AssertionError('No rendered frame for ' + description)


def verify_window_button_motion(*, control, run, ev, note, reduced, high_contrast=False):
    """Move the real pointer into and out of a Notes chrome control."""
    activate_window_menu(control, run, note['id'], ev)
    snapshot = control.state()['state']
    window = next(w for w in snapshot['windows'] if w['id'] == note['id'])
    scale = snapshot['outputs'][0]['scale']

    def chrome():
        view = json.loads((run / 'qt-ime.json').read_text()).get('chrome', {}).get('chrome', {})
        return view['close'] if view.get('active') else None

    def outside():
        ev('mousemove', round((window['x'] + 150) * scale), round((window['y'] + 115) * scale))

    def settled(box, target):
        motion = box['symbol']
        return motion['target'] == motion['progress'] == target and not motion['running']

    outside()
    idle = int(high_contrast)
    box = first_frame(chrome, lambda box: not box['hovered'] and settled(box, idle), 'button initially idle')
    ev('mousemove', round((window['x'] + box['x'] + box['width'] / 2) * scale),
       round((window['y'] + box['y'] + box['height'] / 2) * scale))
    if reduced or high_contrast:
        entered = first_frame(chrome, lambda box: box['hovered'], 'button first hovered frame')
        assert settled(entered, 1), entered
        # Return to the original content point, including if hovering began
        # with a Wayland enter rather than an in-window move.
        outside()
        left = first_frame(chrome, lambda box: not box['hovered'], 'button first frame after pointer leaves')
        assert settled(left, idle), left
    else:
        entered = first_frame(chrome, lambda box: box['hovered'] and box['symbol']['running']
                             and 0 < box['symbol']['progress'] < 1, 'moving button symbol')
        outside()
        left = first_frame(chrome, lambda box: box['symbol']['target'] == 0 and box['symbol']['running'],
                           'symbol reverses after pointer leaves')
        assert 0 < left['symbol']['start'] < 1, left
        first_frame(chrome, lambda box: settled(box, 0), 'button returns to its idle appearance')
    return dict(entered=entered['symbol'], left=left['symbol'])


def verify_switcher_motion(*, control, run, session, ev, shell, note, reduced, colors):
    def state():
        return control.state()['state']

    def active_window():
        return next((w['id'] for w in state()['windows'] if w['active']), None)

    def frame():
        ui = shell().get('switcher_ui', {})
        return ui if 'motion' in ui else None

    def settled(item):
        motion = item['motion']
        return motion['progress'] == motion['target'] and not motion['running']

    activate_window_menu(control, run, note['id'], ev)
    wait(lambda: active_window() == note['id'], 'original Notes before animation check')
    data = {}
    ev('keydown', 'Super_L')
    try:
        ev('key', 'Tab')
        start = first_frame(frame, lambda item: item['active'] and item['count'] == 2
                            and item['motion']['reduced'] is reduced and settled(item), 'preview opens')
        data['initial'] = start['motion']
        assert active_window() == note['id']
        ev('key', 'Tab')
        if reduced:
            next_item = first_frame(frame, lambda item: item['active'] and item['selected'] != start['selected'],
                                    'first frame after real reduced-motion cycle')
            assert settled(next_item), next_item['motion']
            data['cycled'] = next_item['motion']
            ev('key', 'shift+Tab')
            reverse = first_frame(frame, lambda item: item['active'] and item['selected'] == start['selected'],
                                  'first frame after real reduced-motion reverse')
            assert settled(reverse), reverse['motion']
        else:
            moving = first_frame(frame, lambda item: item['active'] and item['selected'] != start['selected']
                                 and item['motion']['running']
                                 and item['motion']['progress'] not in (start['motion']['target'], item['motion']['target']),
                                 'intermediate frame after a real cycle')
            data['cycled'] = moving['motion']
            ev('key', 'shift+Tab')
            reverse = first_frame(frame, lambda item: item['active'] and item['selected'] == start['selected']
                                  and item['motion']['running'], 'reversal while moving')
            low, high = sorted((start['motion']['target'], moving['motion']['target']))
            assert low < reverse['motion']['start'] < high, (moving['motion'], reverse['motion'])
            data['reversal'] = reverse['motion']

        # Measure actual rendered colors at a settled midpoint selection. The
        # original Core focus has not changed while the preview is on screen.
        if reverse['motion']['target'] > 0.5:
            first_frame(frame, lambda item: item['active'] and settled(item), 'reverse settles')
            ev('key', 'Tab')
        center = first_frame(frame, lambda item: item['active'] and settled(item)
                             and item['motion']['target'] == 0.5, 'first item at midpoint')
        assert active_window() == note['id']
        track = center['motion']['track']
        assert track['visible'] and track['width'] > 10 and track['height'] >= 4, track
        snapshot = state()
        dock = next(w for w in snapshot['windows'] if w.get('shell_panel') == 'dock')
        scale = snapshot['outputs'][0]['scale']
        destination = run / ('switcher-reduced.png' if reduced else 'switcher-animated.png')

        def rendered_pixels():
            image = capture(session['display'], session['xauthority'], destination, session['host_window'])
            pixels = {}
            for fraction, token in ((0.25, 'accent'), (0.75, 'border')):
                point = (round((dock['x'] + track['x'] + track['width'] * fraction) * scale),
                         round((dock['y'] + track['y'] + track['height'] / 2) * scale))
                actual = image.getpixel(point)[:3]
                expected = tuple(bytes.fromhex(colors[token][1:]))
                if actual != expected:
                    return None
                pixels[token] = dict(point=point, actual=actual)
            return pixels

        data['pixels'] = wait(rendered_pixels, 'actual selected position indicator pixels')
        if not reduced:
            ev('key', 'Tab')
            data['before_cancel'] = first_frame(frame, lambda item: item['active'] and item['motion']['running']
                                                and 0.5 < item['motion']['progress'] < 1, 'moving before cancel')['motion']
        ev('key', 'Escape')
        closed = first_frame(frame, lambda item: not item['active'], 'actual cancellation closes preview')
        assert not closed['motion']['running'] and not closed['motion']['track']['visible']
    finally:
        ev('keyup', 'Super_L')
    wait(lambda: not state()['switcher']['active'] and active_window() == note['id'], 'cancel preserves original focus')

    # Confirm from the actual original selection, including while the normal
    # animation is still in flight. Selection and focus belong to the Core.
    ev('keydown', 'Super_L')
    try:
        ev('key', 'Tab')
        start = first_frame(frame, lambda item: item['active'] and settled(item), 'second preview opens')
        turn = state()['switcher']
        target = next(entry for entry in turn['entries'] if entry['window'] != note['id'])
        if not reduced:
            # From the initial target, cycle to Notes then reverse back to the
            # other real toplevel. Confirm before the indicator arrives.
            ev('key', 'Tab')
            first_frame(frame, lambda item: item['active'] and item['selected'] != start['selected'] and settled(item),
                        'preview of original Notes')
            ev('key', 'shift+Tab')
            frame_at_confirm = first_frame(frame, lambda item: item['active'] and str(item['selected']) == str(target['id'])
                                           and item['motion']['running'], 'other toplevel selected while indicator moves')
            data['before_confirm'] = frame_at_confirm['motion']
        else:
            assert str(start['selected']) == str(target['id'])
        data['confirmed_window'] = target['window']
    finally:
        ev('keyup', 'Super_L')
    wait(lambda: not state()['switcher']['active'] and active_window() == data['confirmed_window'],
         'real Super release confirms the selected toplevel')
    return data
