"""Sample the bundled wallpaper independently of the Qt renderer."""
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageOps


ASSET = Path(__file__).resolve().parents[1] / 'ui/wallpapers/blue-hour.jpg'
PIXEL_TOLERANCE = 8


@lru_cache(maxsize=4)
def filled(size, asset=ASSET):
    with Image.open(asset) as source:
        return ImageOps.fit(source, size, method=Image.Resampling.BILINEAR)


def near(actual, expected, tolerance=PIXEL_TOLERANCE):
    return actual is not None and all(abs(a - b) <= tolerance for a, b in zip(actual, expected, strict=True))


def dim_overview_wallpaper(rgb):
    return tuple(round(channel * .3 + base * 255 * .7)
                 for channel, base in zip(rgb, (0.035, 0.044, 0.066), strict=True))


def crop_delta(frame, box):
    expected = filled(frame.size).crop(box)
    bounds = ImageChops.difference(frame.crop(box), expected).getextrema()
    return max(high for _, high in bounds)
