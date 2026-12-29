"""Server-free checks for the XIM module included in the private runtime."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class XimFrontendTests(unittest.TestCase):
    def test_commit_frames_reassemble_long_mixed_text_without_splitting_characters(self):
        source = r'''
#include <cassert>
#include <string>
#include "xim_text.h"

int main() {
    assert(luma::ximCommitPrefix("").empty());
    for (std::string unit : {"a", u8"é", u8"汉", u8"𠮷"}) {
        for (unsigned offset = 0; offset < 4; ++offset) {
            std::string input(offset, 'x'), output;
            for (unsigned i = 0; i < 70000; ++i) input += unit;
            std::string_view rest(input);
            while (!rest.empty()) {
                auto part = luma::ximCommitPrefix(rest);
                assert(!part.empty() && part.size() <= 16384);
                output += part;
                assert((output.size() - offset) % unit.size() == 0);
                rest.remove_prefix(part.size());
            }
            assert(output == input);
        }
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / 'xim-commit'
            subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                            '-I', Path(__file__).resolve().parents[1] / 'ime',
                            '-x', 'c++', '-', '-o', binary], input=source, text=True,
                           check=True, timeout=30)
            subprocess.run([binary], check=True, timeout=5)
