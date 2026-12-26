#define _POSIX_C_SOURCE 200809L

// Observe text movement in one private browser window. Never persist pixels.
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/Xdamage.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static long number(const char *text, long maximum) {
    char *end;
    errno = 0;
    long value = strtol(text, &end, 0);
    if (errno || end == text || *end || value < 0 || value > maximum) exit(2);
    return value;
}

int main(int argc, char **argv) {
    if (argc != 6) return 2;
    Window window = number(argv[1], LONG_MAX);
    int x = number(argv[2], INT_MAX), y = number(argv[3], INT_MAX);
    int w = number(argv[4], 2048), h = number(argv[5], 2048);
    if (!w || !h || !window) return 2;
    size_t count = (size_t)w * h;
    unsigned char *reference = calloc(count, 1), *previous = calloc(count, 1), *ink = malloc(count);
    Display *display = XOpenDisplay(NULL);
    int event_base, error_base;
    if (!display || !reference || !previous || !ink ||
        !XDamageQueryExtension(display, &event_base, &error_base)) return 1;
    Damage damage = XDamageCreate(display, window, XDamageReportNonEmpty);
    int first = 1;
    for (;;) {
        XDamageSubtract(display, damage, None, None);
        XImage *image = XGetImage(display, window, x, y, w, h, AllPlanes, ZPixmap);
        struct timespec observed;
        if (!image || image->green_mask != 0xff00 ||
            clock_gettime(CLOCK_MONOTONIC, &observed) != 0) return 1;
        uint64_t ns = (uint64_t)observed.tv_sec * 1000000000 + observed.tv_nsec;
        int pixels = 0, changed = 0, difference = 0;
        for (int row = 0; row < h; ++row) {
            for (int col = 0; col < w; ++col) {
                int i = row * w + col;
                ink[i] = (XGetPixel(image, col, row) & 0xff00) < 0x8000;
                pixels += ink[i];
                changed += ink[i] != previous[i];
                difference += ink[i] != reference[i];
            }
        }
        XDestroyImage(image);
        if (first) memcpy(reference, ink, count);
        // Ignore small color fluctuations during refinement. Accumulate
        // subtle changes against the last movement that crossed the threshold.
        int moved = !first && changed > 0 && changed * 10 > pixels;
        if (first || moved) memcpy(previous, ink, count);
        printf("{\"ns\":%" PRIu64 ",\"ink\":%d,\"moved\":%s,\"difference\":%d}\n",
               ns, pixels, moved ? "true" : "false", first ? 0 : difference);
        fflush(stdout);
        first = 0;
        XEvent event;
        do {
            XNextEvent(display, &event);
        } while (event.type != event_base + XDamageNotify);
    }
}
