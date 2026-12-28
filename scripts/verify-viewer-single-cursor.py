#!/usr/bin/env python3
"""Measure cursor pixels in the decoded direct desktop over stock Chrome."""
import argparse
import base64
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from playwright.sync_api import sync_playwright

from application_environment import application_environment, proxy_environment
from browser_fixture import BrowserFixture
from desktop_catalog import read_entry
from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
HOST_CURSOR = runpy.run_path(str(ROOT/'scripts/verify-cursor.py'))['HostCursor']
CHROME = '/usr/bin/google-chrome-stable'


def exercise(desk, home, directory, result, browser, cursor):
    live, viewer = desk.session, desk.remote
    canvas, page = viewer.canvas, viewer.page
    scale = result['scale']
    env = {key: os.environ[key] for key in ('PATH', 'USER', 'LOGNAME') if key in os.environ}
    env.update(proxy_environment(os.environ))
    env.update(HOME=str(home), LANG='C.UTF-8', XDG_RUNTIME_DIR=live['xdg_runtime_dir'],
               DISPLAY=live['xwayland_display'], XAUTHORITY=live['xwayland_authority'],
               DBUS_SESSION_BUS_ADDRESS=live['dbus_address'], XDG_SESSION_TYPE='wayland',
               XDG_CURRENT_DESKTOP='Luma')
    result['chrome'] = subprocess.check_output([CHROME, '--version'], env=env, text=True, timeout=5).strip()
    gtk = result['gtk']
    if gtk:
        defaults = Path(live['runtime'])/'desktop-defaults'
        env.pop('DISPLAY')
        env.pop('XAUTHORITY')
        entry = read_entry('google-chrome.desktop', Path('/usr/share/applications/google-chrome.desktop'), env)
        env = application_environment(env, entry, CHROME, browser_gtk=True)
        env.update(WAYLAND_DISPLAY=live['wayland_display'],
                   XDG_CONFIG_DIRS=f'{defaults}:/etc/xdg',
                   XDG_DATA_DIRS=f'{defaults}:{ROOT}/ui/gtk:/usr/local/share:/usr/share')
        cmd = [CHROME, '--no-first-run', 'about:blank']
    else:
        cmd = [CHROME, '--ozone-platform=x11', '--no-first-run', '--no-default-browser-check',
               '--disable-background-networking', '--disable-component-update', '--disable-gpu',
               '--window-size=880,560', f'--user-data-dir={home / "profile"}', 'about:blank']
    app = subprocess.Popen(cmd,
                           env=env, cwd=home, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           start_new_session=True)

    def current():
        return next((w for w in desk.state()['windows'] if w['role'] == 'application' and w['pid'] == app.pid and w['mapped']
                     and w['visible'] and w['buffer'] and not w['layout_pending'] and 'about:blank' in w['title']), None)

    def move(point):
        xy = canvas.evaluate('''(c, target) => {
            const r = c.getBoundingClientRect();
            const x = screenX + (outerWidth-innerWidth)/2 + r.left + target[0]*r.width/c.width;
            const y = screenY + outerHeight-innerHeight + r.top + target[1]*r.height/c.height;
            return [Math.round(x*devicePixelRatio), Math.round(y*devicePixelRatio)];
        }''', point)
        subprocess.run(['xdotool', 'mousemove', *map(str, xy)], env=browser.env, check=True, timeout=5)
        return xy

    def snapshot(name):
        data = canvas.evaluate("c => c.toDataURL('image/png').split(',')[1]")
        (directory/f'{name}.png').write_bytes(base64.b64decode(data))

    try:
        w = result['window'] = wait(current, 'Chrome blank tab', 20)
        assert w['backend'] == ('wayland' if gtk else 'x11')
        if not w['active']:
            desk.send('mousemove', (w['x']+160)*scale, (w['y']+160)*scale, 'click', 1)
            w = wait(lambda: v if (v := current()) and v['active'] else None, 'active browser')
        page.wait_for_timeout(900)
        points = [[round((w['x']+f*w['width'])*scale), round((w['y']+.65*w['height'])*scale)]
                  for f in (.3, .5, .7)]
        result['points'] = points
        samples = result['samples'] = []
        for i, point in enumerate(points):
            xy = move(point)

            def arrived():
                m = desk.control.request('metrics')
                pos = m.get('remote_pointer_position')
                if m['pointer_window'] == w['id'] and pos and max(abs(a-b) for a, b in zip(pos, point)) <= 3:
                    return pos

            actual = wait(arrived, 'the seat targets the real Chrome window', 5)
            page.wait_for_timeout(450)
            sample = canvas.evaluate("""(c, {points,scale}) => {
                const r = c.getBoundingClientRect();
                const cursor = getComputedStyle(c).cursor;
                const count = points.map(([x,y]) => {
                    const side = scale * 80;
                    const data = c.getContext('2d').getImageData(x-side/2,y-side/2,side,side).data;
                    let dark = 0, offWhite = 0;
                    for (let j=0; j<data.length; j+=4) {
                        if (Math.max(data[j],data[j+1],data[j+2]) < 130) dark++;
                        if (Math.min(data[j],data[j+1],data[j+2]) < 235) offWhite++;
                    }
                    return {dark, offWhite};
                });
                return {cursor, count, hover:c.matches(':hover'), named:getComputedStyle(c).getPropertyValue('--luma-cursor'),
                        width:c.width,height:c.height,css:[r.width,r.height]};
            }""", dict(points=points, scale=scale))
            sample['seat'] = actual
            sample['host_xy'] = xy
            sample['host_xfixes'] = cursor.read()
            samples.append(sample)
            print(i, sample, flush=True)
            snapshot(f'point-{i}')
        # Sample the entire swept region as the viewer moves back to the first point.
        x0, y = points[0]
        x1 = points[-1][0]
        swept = result['sweep'] = []
        for i in range(1, 17):
            move([round(x1+(x0-x1)*i/16), y])
            page.wait_for_timeout(25)
            swept.append(canvas.evaluate('''(c, box) => {
                const data = c.getContext('2d').getImageData(...box).data;
                let ink = 0;
                for (let j=0; j<data.length; j+=4)
                    if (Math.min(data[j],data[j+1],data[j+2]) < 235) ink++;
                return ink;
            }''', [x0-40*scale, y-40*scale, x1-x0+80*scale, 80*scale]))
        page.wait_for_timeout(250)
        page.screenshot(path=directory/'viewer.png')
        assert all(s['hover'] and s['cursor'] == 'default' and s['host_xfixes'] != 'hidden' for s in samples)
        assert len({s['host_xfixes'] for s in samples}) == 1
        for i, s in enumerate(samples):
            assert all(p['offWhite'] == 0 for j, p in enumerate(s['count']) if i != j)
        result['frame_cursor'] = [s['count'][i]['dark'] for i, s in enumerate(samples)]
        if gtk:
            assert not w.get('ssd_height')
            colors = result['controls'] = canvas.evaluate('''(c, points) => points.map(([x,y]) =>
                [...c.getContext('2d').getImageData(x,y,1,1).data].slice(0,3))''',
                [[(w['x']+x)*scale, (w['y']+20)*scale] for x in (22, 42, 62)])
            for rgb, target in zip(colors, [(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
                assert max(abs(a-b) for a,b in zip(rgb, target)) < 20, colors
            desk.send('key', 'ctrl+t')
            wait(lambda: not current(), 'leave blank tab')
            page.wait_for_timeout(850)
            page.screenshot(path=directory/'two-tabs.png')
            desk.send('mousemove', (w['x']+180)*scale, (w['y']+20)*scale, 'click', 1)
            wait(current, 'select blank tab at the same height as the controls')
            return
        # The outer X11 resize grip uses a named cursor. Check the CSS and the
        # native X cursor, then enter Chrome's client-supplied bitmap area again.
        move([(w['x']-2)*scale, y])
        page.wait_for_timeout(500)
        result['edge_css'] = canvas.evaluate('c => getComputedStyle(c).cursor')
        result['edge_stationary'] = cursor.read()
        # Chromium can apply a changed CSS cursor on the next pointer motion.
        # Stay on the same 5px resize grip and record both observations.
        move([(w['x']-2)*scale, y+scale])
        page.wait_for_timeout(250)
        result['edge_host'] = cursor.read()
        move(points[1])
        page.wait_for_timeout(500)
        result['returned_css'] = canvas.evaluate('c => getComputedStyle(c).cursor')
        result['returned_stationary'] = cursor.read()
        move([points[1][0], y+scale])
        page.wait_for_timeout(250)
        result['returned_host'] = cursor.read()
        print('edge and return', result['edge_css'], result['returned_css'], swept, flush=True)
        assert result['edge_css'] in ('ew-resize', 'w-resize')
        assert result['edge_host'] not in ('hidden', samples[0]['host_xfixes'])
        assert result['returned_css'] == 'default' and result['returned_host'] == samples[0]['host_xfixes']
    except Exception:
        result['failure_position'] = desk.control.request('metrics').get('remote_pointer_position')
        page.screenshot(path=directory/'failure.png')
        raise
    finally:
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(timeout=8)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=['release', 'debug'], default='debug')
    parser.add_argument('--scale', type=int, choices=[1, 2], default=1)
    parser.add_argument('--expect-duplicate', action='store_true')
    parser.add_argument('--gtk', action='store_true', help='narrow Wayland browser with the per-process GTK trial')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='single-cursor-', dir=parent))
    print(directory, flush=True)
    result = {'passed': False, 'profile': args.profile, 'scale': args.scale, 'baseline': args.expect_duplicate,
              'gtk': args.gtk}
    run = directory/'live'
    try:
        with tempfile.TemporaryDirectory(prefix='luma-cursor-') as temporary:
            home = Path(temporary)
            flags = ['--direct-desktop', '--profile', args.profile, '--with-xwayland']
            with SESSION['launch'](run, home, None, demo=False, extra_args=flags) as (_, live), \
                    ControlClient(live['runtime']) as control, sync_playwright() as driver:
                result['core_sha256'] = live['compositor_build']['sha256']
                browser = BrowserFixture(directory, driver, size=(780, 1072) if args.gtk else (940, 1084),
                                         environment={'HOME': str(home)},
                                         device_scale_factor=args.scale, chromium_native_scale=True)
                try:
                    page = browser.page
                    page.goto((run/'remote-url').read_text().strip())
                    page.locator('body[data-state=connected]').wait_for(timeout=25000)
                    desk = SESSION['Desktop'](run, live, control, ViewerInput(page))
                    wait(lambda: desk.state()['outputs'][0]['scale'] == args.scale, 'viewer output scale')
                    result['output'] = desk.state()['outputs'][0]
                    browser.focus()
                    result['viewer'] = browser.browser.version
                    result['screen'] = page.evaluate(
                        '[screenX,screenY,innerWidth,innerHeight,outerWidth,outerHeight,devicePixelRatio]')
                    client_home = home/'chrome'
                    client_home.mkdir(mode=0o700)
                    cursor = HOST_CURSOR({'display': browser.env['DISPLAY'], 'xauthority': browser.env['XAUTHORITY']})
                    try:
                        exercise(desk, client_home, directory, result, browser, cursor)
                    finally:
                        cursor.close()
                finally:
                    browser.close()
        if args.expect_duplicate:
            assert all(n > 10 for n in result['frame_cursor']) and max(result['sweep']) > 10
        else:
            assert result['frame_cursor'] == [0, 0, 0] and not any(result['sweep'])
            assert not any(p['offWhite'] for s in result['samples'] for p in s['count'])
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (directory/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
