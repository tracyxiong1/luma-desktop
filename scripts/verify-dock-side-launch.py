"""Measure the side Dock launch displacement on real rendered frames."""
import argparse
from pathlib import Path
import runpy
import tempfile
import time

from PIL import Image

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ENTRY = 'org.luma.LauncherProbe.desktop'
GREEN = (20, 230, 125)


def exercise(desk, edge, reduced, hover, scale):
    if scale != 1:
        change = desk.control.request('configure_output', width=800, height=600, scale=scale)
        assert change['status'] == 'accepted', change
        wait(lambda: (output := desk.state()['outputs'][0])['presented_configuration_id']
             == change['configuration_id'] and output['scale'] == scale, 'the scaled desktop is presented')

    def row():
        state = SESSION['read'](desk.run/'shell-state.json')
        return next((b for b in state.get('switcher_ui', {}).get('dock_buttons', [])
                     if b['desktop_id'] == ENTRY), None)

    wait(lambda: desk.state()['dock_position'] == edge and row() and row()['geometry']['height'] == 54, 'pinned fixture on the sidebar')
    dock = wait(lambda: next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                              and not w['layout_pending'] and w['buffer']
                              and w['buffer']['width'] == round(w['width']*scale)), None),
                'Dock buffer matches the output scale')
    box = row()['geometry']
    x = round((dock['x'] - dock['geometry_offset']['x'] + box['x'])*scale)
    y = round((dock['y'] - dock['geometry_offset']['y'] + box['y'])*scale)
    width, height = round(box['width']*scale), round(box['height']*scale)

    def sample():
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        patch = frame.crop((x, y, x+width, y+height)).convert('RGB')
        # The grip and badge obscure different scanlines of the square.
        columns = [i for i in range(width) if any(patch.getpixel((i, j)) == GREEN
                   for j in range(height//3, height//2))]
        if not columns:
            return None
        rows = [j for j in range(height) if patch.getpixel((columns[len(columns)//2], j)) == GREEN]
        return columns[0], len(columns), rows[0], len(rows), patch

    if hover:
        desk.send('mousemove', x + width//2, y + height//2)
        wait(lambda: row()['icon_scale'] >= 1.24999, 'the side icon magnifies')
    size = (50 if hover else 40)*scale
    rest = wait(lambda: f if (f := sample()) and abs(f[1] - size) <= 1 else None, 'stationary launch artwork')
    rest[-1].save(desk.run/'rest.png')
    if hover:
        desk.send("click", 1)
    else:
        desk.request_app(ENTRY)
    wait(lambda: row()['status_mark']['kind'] == 'starting', 'launch feedback begins')
    frames = []
    until = time.monotonic() + .85
    while time.monotonic() < until:
        frame = sample()
        assert frame and frame[1:4] == rest[1:4], (rest[:4], frame and frame[:4])
        frames.append(frame)
    sign = 1 if edge == 'left' else -1
    offsets = [sign*(f[0]-rest[0]) for f in frames]
    peak = max(offsets)
    frames[offsets.index(peak)][-1].save(desk.run/'peak.png')
    assert min(offsets) >= 0 and offsets[-1] == 0, offsets
    expected = (0 if reduced else 5 if hover else 10)*scale
    assert abs(peak - expected) <= (0 if reduced else 1), offsets
    assert row()['geometry'] == box
    print(edge, 'peak displacement', peak, 'pixels in', len(frames), 'frames')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('edge', choices=('left', 'right'))
    parser.add_argument('--scale', type=float, choices=(1, 1.25, 1.5, 2), default=1)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--reduce-motion', action='store_true')
    mode.add_argument('--hover', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='dock-side-launch-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    profile, home, live = base/'profile', base/'home', base/'live'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    config = profile/'config/luma'
    config.mkdir(mode=0o700)
    write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_position=args.edge,
                                                       reduce_motion=args.reduce_motion, dock_magnification=args.hover))
    write_private_json(config/'dock-pins.json', dict(version=1, entries=[ENTRY]))
    icon = base/'launch.png'
    Image.new('RGB', (96, 96), GREEN).save(icon)
    install_fixture_entry(profile/'data', ENTRY, 'Launcher Probe',
                          [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', '--no-window'],
                          visible=True, icon=str(icon), app_ids=('org.luma.LauncherProbe',))
    with SESSION['launch'](live, home, profile, demo=False, extra_args=('--profile', 'release', '--max-output-size', '3200x2400')) as (_, session):
        with ControlClient(session['runtime']) as control:
            exercise(SESSION['Desktop'](live, session, control), args.edge, args.reduce_motion, args.hover, args.scale)


if __name__ == '__main__':
    main()
