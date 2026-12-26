"""Validate file actions from the Files UI and external GTK drags."""

from contextlib import contextmanager
import os
from pathlib import Path
import signal
import time

from validation import wait


def confirmed_x11_copy(status, start_ns, destination):
    return (status.get('copy') is True and status.get('point') == destination and
            start_ns <= status.get('motion_ns', -1) <= status.get('sync_ns', -1) <= time.monotonic_ns() and
            'leave_ns' not in status)


@contextmanager
def pause_files_for_drag(pid):
    """Hold this session's source across real motion, resuming on any error."""
    with os.fdopen(os.pidfd_open(pid), 'rb', buffering=0) as process:
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        try:
            wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),
                 'the private Files client pauses before the first motion')
            yield
        finally:
            signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)


def collect_drag_frames(report, trace):
    """Keep only timing and coverage from the compositor's rolling frame trace."""
    assert trace['enabled']
    if not report:
        report.update(generation=trace['generation'], through=0, samples=[], missing=[])
    assert report['generation'] == trace['generation']
    through = report['through']
    assert trace['total'] >= through
    for frame in trace['samples']:
        if frame['index'] <= through:
            continue
        if frame['index'] > through + 1:
            report['missing'].append([through + 1, frame['index'] - 1])
        report['samples'].append({key: frame[key] for key in (
            'index', 'start_us', 'bind_render_us', 'submit_us', 'post_submit_us', 'total_us')})
        through = frame['index']
    assert through == trace['total']
    report['through'] = through


def gtk_drag_finished(previous, current, *, delivered):
    """Match the source's drag-end to the drag-begin after the initial sample."""
    # A queued Files copy can finish before GTK dispatches drag-end. A delta
    # from the old finish count could then accept the previous drag's end.
    expected = previous['file_drags_started'] + 1
    started, finished = current['file_drags_started'], current['file_drags_finished']
    assert started == expected and finished <= expected, dict(expected=expected, started=started, finished=finished)
    if finished < expected:
        return False
    reads = current['file_drag_reads'] - previous['file_drag_reads']
    assert reads == int(delivered), dict(drag=expected, expected_reads=int(delivered), reads=reads)
    return True


def invoke_file_action(name, view, click, press):
    ui = view()
    direct = ui.get(name, {})
    if not ui.get('compactWidth') and direct.get('width', 0) > 0:
        def ready():
            box = view().get(name, {})
            return box if box.get('enabled') else None

        click(wait(ready, f'enabled Files button {name}'))
        return

    wait(lambda: not view().get('compactActionsOpen'), 'the previous Actions invocation has closed')
    ui = view()
    click(ui.get('fileActionsButton') or ui['compactActionsButton'])

    def opened():
        menu = view()
        if menu.get('compactActionsOpen') and any(row['name'] == name and row['geometry']['enabled']
                                                  for row in menu['compactActions']):
            return menu

    ui = wait(opened, f'the Files Actions menu presents enabled {name}')
    visited = set()
    while True:
        item = next(row for row in ui['compactActions'] if row['name'] == name)
        index = ui['compactActionsIndex']
        if item['index'] == index:
            wait(lambda: any(row['name'] == name and row['inView'] and row['geometry']['focused']
                             for row in view()['compactActions']), f'the focused {name} is inside the menu')
            press('Return')
            wait(lambda: not view().get('compactActionsOpen'), f'{name} closes the Actions menu')
            return
        assert index not in visited, f'keyboard focus could not reach Files action {name}'
        visited.add(index)
        press('Down')
        ui = wait(lambda: (menu := opened()) and menu['compactActionsIndex'] != index and menu,
                  'the Actions menu advances keyboard focus')
