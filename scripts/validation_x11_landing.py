"""Observe the first real motion into a second X11 client after lease retirement."""
import time

from validation import wait


LANDING_MODES = ('x11-landing', 'x11-cross')
NAMES = {4: 'press', 5: 'release', 6: 'motion', 7: 'enter', 8: 'leave'}


def edges(events):
    return [event for event in events if 'button' in event]


class X11Landing:
    def __init__(self, desk, observer, probe, mode, check):
        self.desk, self.observer = desk, observer
        self.source = probe['id']
        self.cross = mode == 'x11-cross'
        self.events = {}
        self.info = check['peer'] = dict(events=self.events)
        assert desk.state()['outputs'][0]['scale'] == 1
        # The per-iteration Xlib connection owns this window, including on failure.
        self.xid = observer.create('Luma X11 Landing', size=(900, 100))
        # ButtonPress / ButtonRelease / EnterWindow / LeaveWindow / PointerMotion.
        observer.x.XSelectInput(observer.display, self.xid, sum(1 << bit for bit in range(2, 7)))
        observer.map(self.xid)
        peer = wait(lambda: next((w for w in desk.state()['windows'] if w.get('x11_id') == self.xid
                                  and w['visible'] and w['buffer']), None), 'the second X11 client')
        self.window = peer['id']
        right, bottom = peer['x'] + peer['width'], peer['y'] + peer['height']
        self.tail = [right - 128, bottom - 36]
        self.target = [right - 48, bottom - 56]
        self.info.update(xid=self.xid, window=self.window, tail=self.tail if self.cross else None,
                         target=self.target)
        # Keep both points exposed after bringing the source to the front.
        assert self.tail[0] > probe['x'] + probe['width']
        lower = [probe['x'] + probe['width'] // 2, probe['y'] + probe['height'] - 32]
        assert lower[1] > bottom

        # Calibrate against the actual XWM root child, which may be a frame.
        for point in (self.tail, self.target):
            desk.send('mousemove', *point)
            seen = wait(lambda: (p := observer.pointer()) and p['xy'] == point and p['child']
                        and desk.control.request('metrics')['pointer_window'] == self.window and p,
                        'exposed content of the second X11 window')
            assert self.info.setdefault('child', seen['child']) == seen['child']
        desk.send('click', 1)
        wait(lambda: len(edges(self.collect('control'))) >= 2, 'a real click reaches the X11 receiver')
        assert [(e['kind'], e['button'], e['xy']) for e in edges(self.events['control'])] == [
            ('press', 1, self.target), ('release', 1, self.target)]
        desk.send('mousemove', *lower)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == self.source
             and observer.pointer()['xy'] == lower, 'exposed X11 source content')
        desk.send('click', 1)
        wait(lambda: any(w['id'] == self.source and w['active'] for w in desk.state()['windows']),
             'the exposed X11 source is active again')

    def collect(self, phase):
        events = self.events.setdefault(phase, [])
        self.observer.x.XSync(self.observer.display, 0)
        for event in self.observer.events():
            # These core events share the XKeyEvent prefix through x_root/y_root.
            item = event.key
            if event.type not in NAMES or item.window != self.xid:
                continue
            row = dict(kind=NAMES[event.type], xy=[item.x_root, item.y_root], time=item.time)
            if event.type in (4, 5):
                row['button'] = item.keycode
            events.append(row)
            assert not item.send_event, row
        return events

    def before_close(self, held):
        assert held['window'] == self.source and held['pointer']['mask'] & 0x1f00 == 0x100, held
        assert held['pointer']['child'] not in (0, self.info['child']), held
        assert not edges(self.collect('held')), self.events
        if self.cross:
            # No sampling, waiting or further input before the driver's HTTP disconnect.
            self.desk.send('mousemove', *self.tail)

    def first_motion(self, check, snapshot):
        self.collect('retired')
        idle = check['idle']
        if self.cross:
            self.info['tail_window_observed'] = idle['window'] == self.window
            self.info['tail_xy_observed'] = idle['pointer']['xy'] == self.tail
        self.desk.send('mousemove', *self.target)
        time.sleep(0.1)
        landed = snapshot('landed')
        events = self.collect('landed')
        assert not edges(self.events['retired'] + events), self.events
        assert not check['resumed']['pointer']['mask'] & 0x1f00, check['resumed']
        assert landed['window'] == self.window and not landed['pointer']['mask'] & 0x1f00, landed
        assert landed['pointer']['child'] == self.info['child'] and landed['pointer']['xy'] == self.target, landed
        moves = [e for e in events if e['kind'] in ('enter', 'motion')]
        assert moves and all(e['xy'] == self.target for e in moves), events
        if self.cross:
            assert self.info['tail_window_observed'], 'crossing unconfirmed before retirement'
            assert self.info['tail_xy_observed'], 'X11 did not observe the last held position'
        else:
            assert idle['window'] == self.source and idle['pointer']['xy'] == list(check['start']), idle
            assert not self.events['retired'], self.events

    def finish(self):
        assert not edges(self.collect('after_gtk')), self.events
        self.observer.destroy(self.xid)
        wait(lambda: all(w['id'] != self.window for w in self.desk.state()['windows']),
             'the X11 landing window is gone')
