from pathlib import Path
import subprocess
import tempfile
import unittest


class FrameMarkerTests(unittest.TestCase):
    def test_only_complete_binary_codes_are_recognized(self):
        clients = Path(__file__).resolve().parent/'clients'
        # Exercise the same C decoder without an X server or browser.
        source = r'''
#include <assert.h>
#include "marker_pixels.h"
int main(void) {
    unsigned long pixels[BITS + 1] = {0x808080};
    for (int code = 0; code < (1 << BITS); ++code) {
        for (int bit = 0; bit < BITS; ++bit)
            pixels[bit + 1] = (code >> bit) & 1 ? 0xffffff : 0;
        assert(marker_sequence(pixels, 0) == code);
        assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == code);
    }
    // Observed with the Chromium 1x low-bandwidth viewer.
    pixels[0] = 0x808082;
    pixels[1] = 0x010101;
    pixels[2] = 0xf9faff;
    assert(marker_sequence(pixels, 0) == -1);
    assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == 65534);
    pixels[0] = 0x808089;
    assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == -1);
    pixels[0] = 0x808080;
    pixels[2] = 0x000009;
    assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == -1);
    pixels[2] = 0xfffff6;
    assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == -1);
    pixels[2] = 0x808080;
    assert(marker_sequence(pixels, PREVIEW_TOLERANCE) == -1);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp)/'marker'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', clients, '-x', 'c', '-',
                            '-o', binary], input=source, text=True, check=True)
            subprocess.run([binary], check=True)
