"""The remote canvas ends before Firefox's two-pixel scale status bar."""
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
