"""Synthetic, isolated bc8400f profile for the active-release rollback verifier."""
from configparser import ConfigParser
from contextlib import closing
import hashlib

from profile_record import read_private_json, write_private_json
from session_profile import SessionProfile
from validation import wait


PINS = ['org.luma.Notes.desktop', 'org.luma.Files.desktop']
BINDINGS = dict(version=1, show_desktop='j', lock_session='F4', stop_sharing='F1',
                workspace_overview='F5', application_overview='u')
RECORDS = {
    'luma/dock-pins.json': dict(version=1, entries=PINS),
    'keyboard-layout.json': dict(version=1, layout='us', variant='intl'),
    'display-single.json': dict(version=1, mode=dict(topology='single', width=960, height=592, scale=1.25)),
    'display-virtual.json': dict(version=1, mode=dict(topology='virtual', connected=True, primary_scale=1.25,
                                                    scale=1.5, rotation=90)),
}
TEXT = {'show-desktop-items': '1\n', 'show-desktop-calendar': '1\n',
        'user-dirs.dirs': 'XDG_DESKTOP_DIR="$HOME/LumaDesk"\n'}
IME = ('[Groups/0]\nName=T14\nDefault Layout=us\nDefaultIM=pinyin\n'
       '[Groups/0/Items/0]\nName=keyboard-us\nLayout=\n'
       '[Groups/0/Items/1]\nName=pinyin\nLayout=\n[GroupOrder]\n0=T14\n')


def digest(path):
    assert path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
    return hashlib.sha256(path.read_bytes()).hexdigest()


def seed(profile, home):
    # Only called with new paths under the verifier's TemporaryDirectory.
    profile.mkdir(mode=0o700)
    with closing(SessionProfile(profile)) as lease:
        assert lease.created
        config = profile/'config'
        (home/'LumaDesk').mkdir(mode=0o700)
        (home/'LumaDesk/Trip.txt').write_text('isolated desktop\n')
        (config/'luma').mkdir(mode=0o700)
        (config/'fcitx5').mkdir(mode=0o700)
        (config/'fcitx5/profile').write_text(IME)
        write_private_json(config/'luma/appearance.json', dict(version=1, scheme='dark', reduce_motion=False))
        for name, record in RECORDS.items():
            write_private_json(config/name, record)
        for name, text in TEXT.items():
            (config/name).write_text(text)
        return {name: digest(config/name) for name in (*RECORDS, *TEXT)}


def saved_config(profile, expected, *, first=False, evidence=None):
    """Called under the profile lease after exit. Fcitx can reformat its own file."""
    config = profile/'config'
    if evidence is None:
        evidence = {}
    # Retain only fixed names and digests if an assertion fails before teardown.
    files = evidence['files'] = {}
    for name in (*RECORDS, *TEXT, 'shortcuts.json'):
        files[name] = digest(config/name)
    assert not (config/'luma/qt-appmenu.json').exists()
    assert read_private_json(config/'shortcuts.json', 512) == BINDINGS
    if first:
        expected = {**expected, 'shortcuts.json': files['shortcuts.json']}
    assert files == expected
    ime = config/'fcitx5/profile'
    evidence['ime_sha256'] = digest(ime)
    groups = ConfigParser(interpolation=None)
    groups.optionxform = str
    groups.read_string(ime.read_text())
    assert groups['GroupOrder']['0'] == groups['Groups/0']['Name'] == 'T14'
    assert groups['Groups/0']['Default Layout'] == 'us' and groups['Groups/0']['DefaultIM'] == 'pinyin'
    for index, name in enumerate(('keyboard-us', 'pinyin')):
        item = groups[f'Groups/0/Items/{index}']
        assert item['Name'] == name and item.get('Layout', '') == ''
    evidence['ime_group'] = 'T14'
    return evidence


def save_shortcuts(desk):
    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'active',
         'the old release accepts input from the viewer')
    initial = desk.state()['shortcuts']
    assert initial['bindings'] == initial['defaults'] and not initial['read_failed']
    reply = desk.control.request('set_shortcuts', revision=initial['revision'], bindings=BINDINGS)
    assert reply['status'] == 'accepted'
    wait(lambda: desk.state()['shortcuts']['storage']['status'] == 'saved',
         'the old compositor committed its custom shortcuts')


def check_live(desk, read, scale):
    session, state = desk.session, desk.state()
    assert session['keyboard_layout_origin'] == 'profile' and not session['keyboard_layout_invalid']
    assert (session['keyboard_layout'], session['keyboard_variant']) == ('us', 'intl')
    layout = state['keyboard_layout']
    assert (layout['layout'], layout['variant']) == ('us', 'intl')
    assert layout['remote'] and not layout['pending'] and not layout['reverted']
    assert state['input_method_connected'] and state['input_method_pid'] == session['ime_pid'] > 0
    assert session['ime_status'] == 'running' and session['ime_restarts'] == 0
    assert state['display_profile']['status'] == 'disabled'
    output, = state['outputs']
    assert output['scale'] == scale
    shortcuts = state['shortcuts']
    assert shortcuts['bindings'] == BINDINGS and not shortcuts['read_failed'] and not shortcuts['storage_unavailable']
    assert read(desk.run/'display-settings.json')['ui']['scheme'] == 'dark'

    def desktop():
        state = desk.state()
        panels = {w['shell_panel'] for w in state['windows'] if w['visible'] and w['buffer']}
        shell = read(desk.run/'shell-state.json')
        return (state['workspaces']['desktop_shown'] and {'desktop_items', 'wallpaper'} <= panels
                and shell.get('desktop_calendar_ui', {}).get('shown')
                and [r['name'] for r in shell.get('desktop_items_ui', {}).get('rows', [])] == ['Trip.txt']
                and [r['pin_id'] for r in shell.get('dock_applications', []) if r['pinned']] == PINS)

    window = desk.window('org.luma.Settings')
    assert window['active'] and not state['workspaces']['desktop_shown']
    desk.send('key', 'Super_L+j')
    wait(desktop, 'custom shortcut shows the desktop item, calendar and ordered Dock pins')
    desk.send('key', 'Super_L+j')
    wait(lambda: not desk.state()['workspaces']['desktop_shown'] and (w := desk.window(window['app_id']))
         and w['id'] == window['id'] and w['active'], 'the same shortcut restores the same Settings window')
    return dict(layout=[layout['layout'], layout['variant']], ime_connected=state['input_method_connected'],
                display_profile=state['display_profile']['status'], scale=output['scale'], bindings=shortcuts['bindings'],
                desktop_item='Trip.txt', calendar=True, pins=PINS, restored_settings=True)


def check_evidence(raw, phases):
    checks = raw['profile_checks']
    assert raw['legacy_settings_preserved'] is True and set(checks) == set(phases) - {'compatibility'}
    files = checks['legacy']['files']
    assert set(files) == {*RECORDS, *TEXT, 'shortcuts.json'}
    for phase, row in checks.items():
        assert row['scale'] == (1 if phase in ('legacy', 'readonly', 'edited') else 2)
        assert row['files'] == files and row['display_profile'] == 'disabled'
        assert row['ime_connected'] is True and row['ime_group'] == 'T14'
        assert row['layout'] == ['us', 'intl'] and row['bindings'] == BINDINGS
        assert row['desktop_item'] == 'Trip.txt' and row['calendar'] is True and row['pins'] == PINS
        assert row['restored_settings'] is True
        assert all(len(bytes.fromhex(value)) == 32 for value in (*files.values(), row['ime_sha256']))
