#pragma once

#include <algorithm>
#include <cstdint>
#include <optional>
#include <string_view>

namespace luma::text_input {

// Qt indexes UTF-16 code units. Wayland indexes bytes in a valid UTF-8 string.
inline bool boundary(std::string_view text, size_t offset) {
    return offset == text.size() || (offset < text.size() && (text[offset] & 0xc0) != 0x80);
}

inline std::optional<int> units(std::string_view text, size_t begin, size_t end) {
    if (begin > end || !boundary(text, begin) || !boundary(text, end))
        return std::nullopt;
    int length = 0;
    for (unsigned char c : text.substr(begin, end - begin)) {
        if ((c & 0xc0) != 0x80)
            length += c >= 0xf0 ? 2 : 1;
    }
    return length;
}

struct Range {
    size_t start;
    size_t end;
};

// Keep the whole selection. Sending a partial selection would give a
// delete_surrounding_text request the wrong origin.
inline Range surrounding(std::string_view text, size_t cursor, size_t anchor) {
    constexpr size_t limit = 4000;
    const auto [left, right] = std::minmax(cursor, anchor);
    if (!boundary(text, left) || !boundary(text, right) || right - left > limit)
        return {0, 0};
    size_t end = std::min(text.size(), std::max(limit, right + (limit - (right - left)) / 2));
    size_t start = end > limit ? end - limit : 0;
    while (!boundary(text, start))
        ++start;
    while (!boundary(text, end))
        --end;
    return {start, end};
}

// A late done may acknowledge an earlier cursor position in the same field.
// It must never apply to a different field. Protocol serials wrap at 32 bits.
inline bool belongsToField(uint32_t enabled, uint32_t current, uint32_t done) {
    return done - enabled <= current - enabled;
}

} // namespace luma::text_input
