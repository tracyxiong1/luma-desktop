"""Exercise symbolic icon eviction and live pixbufs in an isolated GTK3 process."""
import argparse
import hashlib
import json
from pathlib import Path

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib, Gtk


def palette(index):
    color = Gdk.RGBA()
    color.red = (index % 64) / 63
    color.green = (index // 64) / 63
    color.blue = .4
    color.alpha = 1.0
    return color


def pixels(pixbuf):
    return hashlib.sha256(pixbuf.get_pixels()).hexdigest()


def anonymous_pss():
    lines = Path('/proc/self/smaps_rollup').read_text().splitlines()
    return next(int(line.split()[1]) for line in lines if line.startswith('Pss_Anon:'))


def exercise():
    assert Gtk.init_check()[0], 'private X11 display is unavailable'
    info = Gtk.IconTheme.get_default().lookup_icon('window-close-symbolic', 64, Gtk.IconLookupFlags.FORCE_SYMBOLIC)
    assert info is not None and info.is_symbolic()

    def load(index):
        image, symbolic = info.load_symbolic(palette(index))
        assert symbolic and image.get_width() == image.get_height() == 64
        return image

    def load_async(index):
        output = []
        loop = GLib.MainLoop()

        def complete(_icon, result, _data):
            output.append(result)
            loop.quit()

        def expired():
            loop.quit()
            return False

        timeout = GLib.timeout_add_seconds(5, expired)
        info.load_symbolic_async(palette(index), None, None, None, None, complete, None)
        loop.run()
        assert output, 'asynchronous symbolic recoloring timed out'
        GLib.source_remove(timeout)
        image, symbolic = info.load_symbolic_finish(output[0])
        assert symbolic and image.get_width() == image.get_height() == 64
        return image

    held = [load(i) for i in range(32)]
    held_digests = [pixels(image) for image in held]
    sync_first, sync_second = load(32), load(32)
    async_first, async_second = load_async(33), load_async(33)
    assert pixels(sync_first) == pixels(sync_second) and pixels(async_first) == pixels(async_second)
    uncached_when_full = dict(sync=sync_first != sync_second, asynchronous=async_first != async_second)
    del sync_first, sync_second, async_first, async_second
    assert [pixels(image) for image in held] == held_digests

    # Keep some variants alive while forcing repeated eviction of unused variants.
    del held[8:]
    samples = []
    for limit in (600, 1200, 1800):
        start = samples[-1]['palettes'] if samples else 34
        for index in range(start, limit):
            load(index)
        first = load_async(limit - 1)
        assert first == load(limit - 1), 'a recently used palette still hits the cache'
        samples.append(dict(palettes=limit, pss_anon_kib=anonymous_pss()))
        assert [pixels(image) for image in held] == held_digests[:len(held)]
    assert pixels(load(8)) == held_digests[8], 'a discarded palette renders the same pixels'
    return dict(icon=info.get_filename(), uncached_when_full=uncached_when_full, samples=samples,
                live_proxy_pixels_match=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expect-bounded', action='store_true')
    args = parser.parse_args()
    result = exercise()
    print(json.dumps(result, indent=2))
    if args.expect_bounded:
        assert all(result['uncached_when_full'].values()), result['uncached_when_full']
