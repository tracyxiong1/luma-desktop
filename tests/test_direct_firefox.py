"""Locate the 2x remote canvas in a standalone Firefox client window."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch

from PIL import Image


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    desktop_bottom = runpy.run_path(str(SCRIPTS/'verify-direct-firefox.py'))['desktop_bottom']


class ViewerBoundsTests(unittest.TestCase):
    footer = (238, 241, 247)

    def image(self, height):
        image = Image.new('RGB', (300, 540), 'black')
        image.paste(self.footer, (0, image.height-height, image.width, image.height))
        return image

    def test_bottom_uses_real_device_pixels_even_at_odd_height(self):
        for height in (63, 64, 65):
            with self.subTest(height=height):
                image = self.image(height)
                image.putpixel((150, 510), (0, 0, 0))
                self.assertEqual(desktop_bottom(image), image.height-height)

    def test_rejects_partial_edges_and_unpainted_windows(self):
        image = self.image(63)
        image.putpixel((image.width-5, image.height-63), (0, 0, 0))
        for sample in (image, self.image(23), self.image(540), Image.new('RGB', (3, 200))):
            self.assertIsNone(desktop_bottom(sample))

    def test_toolbar_and_centered_canvas_use_actual_window_pixels(self):
        for chrome in (150, 170):
            for gap in range(8):
                with self.subTest(chrome=chrome, gap=gap):
                    end = chrome + 88
                    image = Image.new('RGB', (300, end + gap + 960), 'black')
                    image.paste((249, 250, 252), (0, chrome, image.width, end - 2))
                    image.paste((220, 225, 234), (0, end - 2, image.width, end))
                    image.putpixel((150, chrome + 42), (0, 0, 0))
                    self.assertEqual(desktop_bottom(image, 960), end + (gap + 1) // 2 + 960)
                    self.assertIsNone(desktop_bottom(image, 952))
                    image.putpixel((4, end - 1), (0, 0, 0))
                    self.assertIsNone(desktop_bottom(image, 960))
