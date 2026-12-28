"""Exercise recovery through an independent HD viewer, including removal of the old panels."""
import base64
import struct
import time

from validation import wait
from validation_remote import HDViewer
from validation_shell_supervision import presented_shell


def panel_points(roots, ui):
    dock, menu = roots['dock'], roots['menu_bar']
    launcher = ui['switcher_ui']['buttons']['launcher']
    cx = round(dock['x'] + launcher['x'] + launcher['width']/2)
    cy = round(dock['y'] + launcher['y'] + launcher['height']/2)
    return (menu['x'] + menu['width'] - 8, menu['y'] + 14), (cx, cy)


def panel_colors(header, rows, *, removed=False):
    # The launcher grid changes column count as the Dock narrows.
    # Look for warm and cool cells in separate rows, not the margin.
    menu = header is not None
    warm = [p for p in rows[0] if p[0] > max(p[1:]) + 60]
    cool = [p for p in rows[1] if p[2] > p[0] + 80]
    violet = [p for p in rows[2] if min(p[0], p[2]) > p[1] + 25]
    height, extra = divmod(len(rows[0]), 27)
    assert height > 0 and extra == 0 and len(rows[0]) == len(rows[1]) == len(rows[2])
    dock = min(len(warm), len(cool), len(violet)) >= 2 * height
    if removed:
        return not menu and not dock
    if menu and dock:
        return {'Dock': cool[0], 'Dock top': warm[0], 'Dock bottom': violet[0], 'menu bar': header}


class RecoveryViewer(HDViewer):
    def visible_panels(self, control, previous, generation):
        def visible():
            # Cancelling the switcher restores the normal Dock asynchronously.
            # Pair each sample with its latest layout.
            old = presented_shell(control, self.run)
            if old is None or old[2]['switcher_ui']['active']:
                return None
            assert old[0]['shell_pid'] == previous and old[3] == generation
            points = (old[1], old[2], panel_points(old[1], old[2])[1])
            if panel_colors(*self.panel_rows(*points)):
                return points

        points = wait(visible, 'original panels visible in the HD viewer', 3)
        self.check(control)
        return points

    def observe_removal(self, old_points):
        # A stale image could otherwise satisfy all color checks.
        wait(lambda: panel_colors(*self.panel_rows(*old_points), removed=True),
             'retired menu bar and Dock disappear from the HD viewer', 3)
        return time.monotonic_ns()

    def replacement_pixels(self, control, previous, generation, roots, ui):
        def painted():
            nonlocal roots, ui
            colors = panel_colors(*self.panel_rows(roots, ui, panel_points(roots, ui)[1]))
            if not colors:
                # A pressed menu or hover can move the launcher as the
                # recovered Dock settles under the pointer.
                current = presented_shell(control, self.run, previous=previous)
                if current is not None:
                    assert current[3] == generation
                    roots, ui = current[1:3]
            return colors

        try:
            return wait(painted, 'both replacement panels appear in the HD viewer', 3)
        except AssertionError:
            self.canvas.screenshot(path=self.run/'viewer-timeout.png')
            raise

    def panel_rows(self, roots, ui, center):
        # The interactive desktop has a transparent top panel. The actual
        # system button contains a white four-pointed star over the wallpaper.
        menu = roots['menu_bar']
        icon = ui['top_panel']['system_button']
        assert icon['visible']
        bounds = [round(menu['x'] + icon['x']), round(menu['y'] + icon['y'] + icon['height']/2),
                  round(icon['width'])]
        # One synchronous canvas read for both panels. Do not change the
        # renderer, register an animation loop, or record any application pixels.
        pixels = self.canvas.evaluate("""(canvas, [[hx, hy, width], [cx, cy]]) => {
            const ctx = canvas.getContext('2d');
            const read = (x, y, width, height = 1) => {
                if (x < 0 || y < 0 || x + width > canvas.width || y + height > canvas.height) {
                    throw new Error('Panel sample outside the remote framebuffer');
                }
                const p = ctx.getImageData(x, y, width, height).data;
                // Keep the Playwright message small enough for a timed probe.
                return btoa(String.fromCharCode(...p));
            };
            // Sample bands within each grid row. With a hovered Dock a
            // sample at exactly -12 can land in the seam between cells.
            return [read(hx, hy, width), ...[-15, -3, 9].map(dy => read(cx-13, cy+dy, 27, 7))];
        }""", [bounds, center])

        def rgb(band):
            rgba = list(struct.iter_unpack('4B', base64.b64decode(band, validate=True)))
            assert rgba and all(p[3] == 255 for p in rgba)
            return [p[:3] for p in rgba]

        assert len(pixels) == 4
        icon = rgb(pixels[0])
        assert len(icon) == bounds[2]
        bright = [p for p in icon if min(p) > 210]
        dark = [p for p in icon if max(p) < 120]
        mark = bright[0] if len(bright) >= 6 and len(dark) >= 8 else None
        bands = [rgb(row) for row in pixels[1:]]
        assert all(len(band) == 27 * 7 for band in bands)
        return mark, bands
