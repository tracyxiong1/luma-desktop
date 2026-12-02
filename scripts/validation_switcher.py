"""Check the real focus events produced by cross-desktop window cycling."""
from pathlib import Path
import runpy

from validation import wait


def cross_workspace_focus(desk, command, client, target, previous):
    create_workspace = runpy.run_path(str(Path(__file__).with_name('verify-window-overview.py')))['create_workspace']

    def focused(identity, desktop):
        state = desk.state()
        return state['workspaces']['active'] == desktop and any(
            row['id'] == identity and row['active'] for row in state['windows'])

    def counts():
        return [window['keyboard_enters'] for window in client()['windows']]

    state = desk.state()
    old = next(row for row in state['windows'] if row['id'] == previous)
    # Establish the last focused window on the destination desktop. It must be
    # a different root than the one confirmed after visiting the other desktop.
    assert focused(target, '1') and client()['keyboard'] == 0
    desk.send('key', 'Super_L+grave')
    wait(lambda: focused(previous, '1') and client()['keyboard'] == 1, 'the second root has workspace focus')
    command('create 3 -1 0')
    third = wait(lambda: next((row['id'] for row in desk.state()['windows'] if row['pid'] == old['pid']
                              and row['title'] == 'Luma Protocol 3' and row['visible'] and row['buffer']
                              and row['application'] == old['application']), None), 'the third root joins the application')

    def choose(identity):
        for _ in range(3):
            state = desk.state()['switcher']
            desk.send('key', 'grave')
            preview = wait(lambda: model if (model := desk.state()['switcher'])['active']
                           and model['selected'] != state['selected'] else None, 'the shortcut cycles the window preview')
            if preview['selected'] == identity:
                assert {row['window'] for row in preview['entries']} == {target, previous, third}, preview
                return preview
        raise AssertionError('the original target is absent from the cross-desktop preview')

    desk.send('keydown', 'Super_L')
    try:
        choose(third)
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: focused(third, '1'), 'the third root receives the confirmed focus')
    create_workspace(desk)
    desk.send('key', 'Super_L+Left')
    wait(lambda: focused(third, '1'), 'switching back restores the third root')
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: focused(previous, '1') and any(row['id'] == third and row['workspace'] == '2'
                                               for row in desk.state()['windows']),
         'moving the third root keeps the second root focused on Desktop 1')
    desk.send('key', 'Super_L+Right')
    wait(lambda: focused(third, '2') and client()['keyboard'] == 3, 'Desktop 2 presents the original third root')

    original = counts()
    desk.send('keydown', 'Super_L')
    try:
        preview = choose(target)
        assert focused(third, '2') and counts() == original
        desk.send('key', 'Escape')
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: not desk.state()['switcher']['active'], 'Escape closes the cross-desktop preview')
    assert focused(third, '2') and counts() == original

    def confirm(*, minimized=False):
        before = counts()
        desk.send('keydown', 'Super_L')
        try:
            confirmed = choose(target)
            entry = next(row for row in confirmed['entries'] if row['window'] == target)
            assert entry['minimized'] == minimized, confirmed
            assert confirmed['generation'] > preview['generation'] and focused(third, '2') and counts() == before
        finally:
            desk.send('keyup', 'Super_L')
        wait(lambda: focused(target, '1') and client()['keyboard'] == 0, 'the selected root receives focus on Desktop 1')
        received = counts()
        expected = before.copy()
        expected[0] += 1
        assert received == expected, dict(before=before, expected=expected, received=received)
        return dict(before=before, after=received)

    normal = confirm()
    command('minimize 0')
    wait(lambda: focused(previous, '1') and any(row['id'] == target and row['minimized']
                                                for row in desk.state()['windows']), 'the target is minimized on Desktop 1')
    desk.send('key', 'Super_L+Right')
    wait(lambda: focused(third, '2') and client()['keyboard'] == 3, 'Desktop 2 returns to the third root')
    restored = confirm(minimized=True)
    assert any(row['id'] == target and row['visible'] and not row['minimized'] for row in desk.state()['windows'])
    keys = client()['windows'][0]['keys']
    desk.send('key', 'z')
    wait(lambda: client()['windows'][0]['keys'] == keys + 1, 'actual input reaches the selected root')
    return dict(normal=normal, minimized=restored, target=target, last_focused=previous, origin=third)
