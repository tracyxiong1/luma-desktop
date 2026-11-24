#!/usr/bin/env python3
"""Capture only an explicitly selected isolated Xvfb display at native pixels."""
import argparse
import os
from pathlib import Path
import struct
import subprocess

from PIL import Image


def capture(display, authority, destination, window=None):
    env = dict(os.environ, DISPLAY=display, XAUTHORITY=authority)
    target = ['-id', str(window)] if window is not None else ['-root']
    raw = subprocess.check_output(["xwd", *target, "-silent"], env=env)
    header = struct.unpack(">25I", raw[:100])
    size, version, fmt, depth, width, height = header[:6]
    byte_order, bits_per_pixel, stride, colors = header[7], header[11], header[12], header[19]
    if (version, fmt, depth, byte_order, bits_per_pixel) != (7, 2, 24, 0, 32):
        raise ValueError("Capture supports the declared Xvfb 24-bit little-endian fixture only")
    if header[14:17] != (0xFF0000, 0xFF00, 0xFF):
        raise ValueError("Unexpected Xvfb channel masks")
    pixels = raw[size + colors * 12:]
    result = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX", stride)
    if destination is not None:
        result.save(destination)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--display", required=True)
    parser.add_argument("--authority", required=True)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    capture(args.display, args.authority, args.destination)
