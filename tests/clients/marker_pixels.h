#ifndef LUMA_MARKER_PIXELS_H
#define LUMA_MARKER_PIXELS_H

#include <stdbool.h>
#include <stdlib.h>

enum { BITS = 16, PREVIEW_TOLERANCE = 8 };

static inline bool marker_gray(unsigned long rgb, int level, int tolerance) {
    for (int shift = 0; shift < 24; shift += 8) {
        if (abs((int)((rgb >> shift) & 255) - level) > tolerance) return false;
    }
    return true;
}

// A gray sentinel alone is insufficient. Require a complete black/white
// strip and reject uncertain bits instead of silently decoding them as 0.
static inline int marker_sequence(const unsigned long pixels[BITS + 1], int tolerance) {
    if (!marker_gray(pixels[0], 128, tolerance)) return -1;
    int sequence = 0;
    for (int bit = 0; bit < BITS; ++bit) {
        if (marker_gray(pixels[bit + 1], 255, tolerance)) {
            sequence |= 1 << bit;
        } else if (!marker_gray(pixels[bit + 1], 0, tolerance)) {
            return -1;
        }
    }
    return sequence;
}

#endif
