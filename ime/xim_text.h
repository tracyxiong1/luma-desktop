#pragma once

#include <algorithm>
#include <string_view>

namespace luma {
// XIM_COMMIT has a 16-bit byte count. Leave room for COMPOUND_TEXT's
// encoding changes and split the original UTF-8 only at code point boundaries.
inline std::string_view ximCommitPrefix(std::string_view text) {
    constexpr std::size_t chunk = 16 * 1024;
    auto n = std::min(text.size(), chunk);
    while (n && n < text.size() && (static_cast<unsigned char>(text[n]) & 0xc0) == 0x80)
        --n;
    return text.substr(0, n);
}
} // namespace luma
