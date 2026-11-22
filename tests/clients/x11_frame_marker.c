#define _POSIX_C_SOURCE 200809L

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/Xdamage.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

enum { BITS = 16 };

static long coordinate(const char *text, long maximum) {
    char *end;
    errno = 0;
    long value = strtol(text, &end, 0);
    if (errno || end == text || *end || value < 0 || value > maximum) {
        fprintf(stderr, "Invalid framebuffer coordinate: %s\n", text);
        exit(2);
    }
    return value;
}

static int observed_marker(Display *display, Window window, int x, int y, int width,
                           const int columns[BITS], int *previous) {
    XImage *image = XGetImage(display, window, x, y, width, 1, AllPlanes, ZPixmap);
    struct timespec observed;
    if (!image) {
        fputs("Could not read the private host window marker\n", stderr);
        return 0;
    }
    if (clock_gettime(CLOCK_MONOTONIC, &observed) != 0) {
        perror("clock_gettime");
        XDestroyImage(image);
        return 0;
    }
    const unsigned long mask = image->red_mask | image->green_mask | image->blue_mask;
    if (image->red_mask != 0xff0000 || image->green_mask != 0x00ff00 || image->blue_mask != 0x0000ff) {
        fputs("The marker probe requires the private RGB888 framebuffer\n", stderr);
        XDestroyImage(image);
        return 0;
    }
    if ((XGetPixel(image, 0, 0) & mask) == 0x808080) {
        int marker = 0;
        for (int bit = 0; bit < BITS; ++bit) {
            if ((XGetPixel(image, columns[bit], 0) & mask) == mask) {
                marker |= 1 << bit;
            }
        }
        if (marker != *previous) {
            uint64_t ns = (uint64_t)observed.tv_sec * 1000000000 + (uint64_t)observed.tv_nsec;
            printf("{\"sequence\":%d,\"observed_ns\":%" PRIu64 "}\n", marker, ns);
            fflush(stdout);
            *previous = marker;
        }
    }
    XDestroyImage(image);
    return 1;
}

int main(int argc, char **argv) {
    if (argc != 5 + BITS) {
        fputs("Expected host window, x, y, strip width and 16 bit columns\n", stderr);
        return 2;
    }
    Window window = coordinate(argv[1], LONG_MAX);
    int x = coordinate(argv[2], INT_MAX);
    int y = coordinate(argv[3], INT_MAX);
    int width = coordinate(argv[4], INT_MAX);
    if (!width) return 2;
    int columns[BITS];
    for (int bit = 0; bit < BITS; ++bit) {
        columns[bit] = coordinate(argv[5 + bit], width - 1);
    }

    Display *display = XOpenDisplay(NULL);
    int first_event, first_error;
    if (!display) {
        fputs("Could not open the private host display\n", stderr);
        return 1;
    }
    if (!XDamageQueryExtension(display, &first_event, &first_error)) {
        fputs("The private host display does not support XDamage\n", stderr);
        XCloseDisplay(display);
        return 1;
    }
    Damage damage = XDamageCreate(display, window, XDamageReportNonEmpty);
    XDamageSubtract(display, damage, None, None);
    int previous = -1;
    while (observed_marker(display, window, x, y, width, columns, &previous)) {
        XEvent event;
        do {
            XNextEvent(display, &event);
        } while (event.type != first_event + XDamageNotify);
        XDamageSubtract(display, damage, None, None);
    }
    XDamageDestroy(display, damage);
    XCloseDisplay(display);
    return 1;
}
