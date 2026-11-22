"""Pixel and frame-marker measurements for the Qt render fixture."""

import math

from PIL import ImageChops, ImageStat


def compare(source, decoded, box=None):
    assert source.size == decoded.size
    if box:
        source, decoded = source.crop(box), decoded.crop(box)
    difference = ImageChops.difference(source.convert('RGB'), decoded.convert('RGB'))
    stats = ImageStat.Stat(difference)
    mse = sum(value * value for value in stats.rms) / 3
    red, green, blue = difference.split()
    maximum = ImageChops.lighter(red, ImageChops.lighter(green, blue))
    differing = source.width * source.height - maximum.histogram()[0]
    return {'pixels': source.width * source.height, 'differing_pixels': differing,
            'mean_absolute_rgb_error': sum(stats.mean) / 3,
            'max_channel_error': max(high for low, high in difference.getextrema()),
            'psnr_db': 10 * math.log10(255 ** 2 / mse) if mse else None,
            'exact': differing == 0}


def barcode(image, geometry, scale):
    return sum((1 << bit) if sum(image.getpixel((round((geometry['x'] + 30 + bit * 12) * scale),
                                                round((geometry['y'] + 28) * scale)))[:3]) > 384 else 0
               for bit in range(16))
