"""Check text-input-v3 boundaries without a display or Qt build dependencies."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class Qt5InputTests(unittest.TestCase):
    def test_surrounding_deletion_and_late_commits(self):
        source = r'''
#include "qt5_text.h"
#include <cassert>
#include <string>

int main() {
    using namespace luma::text_input;
    std::string mixed = u8"a你👋z";
    assert(units(mixed, 0, 0) == 0);
    assert(units(mixed, 1, 4) == 1);
    assert(units(mixed, 4, 8) == 2);
    assert(units(mixed, 0, mixed.size()) == 5);
    assert(!units(mixed, 1, 2));
    assert(!units(mixed, 7, 8));
    assert(!units(mixed, 0, size_t(-1)));
    assert(!units(mixed, 3, 1));
    std::string paragraph;
    for (int i = 0; i < 3200; ++i)
        paragraph += mixed;
    for (size_t c = 0; c < paragraph.size(); ++c) {
        if (!boundary(paragraph, c))
            continue;
        for (auto a : {c, std::min(c + 9, paragraph.size()), c > 9 ? c - 9 : c}) {
            auto range = surrounding(paragraph, c, a);
            assert(range.start <= std::min(c, a) && range.end >= std::max(c, a));
            assert(range.end - range.start <= 4000);
            assert(boundary(paragraph, range.start) && boundary(paragraph, range.end));
        }
    }
    assert(surrounding(paragraph, 0, 4500).end == 0);
    assert(surrounding(mixed, 2, 8).end == 0);

    assert(belongsToField(5, 8, 5));
    assert(belongsToField(5, 8, 7));
    assert(!belongsToField(5, 8, 4));
    assert(!belongsToField(5, 8, 9));
    assert(belongsToField(UINT32_MAX, 1, 0));
    assert(!belongsToField(UINT32_MAX, 1, UINT32_MAX - 1));
}
'''
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder)/'qt5-input'
            subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                            '-I', Path(__file__).resolve().parents[1]/'ime',
                            '-x', 'c++', '-', '-o', binary], input=source, text=True,
                           check=True, timeout=30)
            subprocess.run([binary], check=True, timeout=5)
