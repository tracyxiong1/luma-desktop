// Exercise the private matcher against the real LibVNCServer framebuffer.
#define main capture_main
#include "../remote/headless_capture.c"
#undef main
#include <assert.h>

enum { W = 640, H = 192, X = 7, Y = 5, PITCH = 672, ROWS = 204 };
static uint32_t backing[ROWS][PITCH], update[H][W], expected[ROWS][PITCH];

static void check(rfbScreenInfoPtr screen, int shift, int left, int right) {
    for (int y = 0; y < ROWS; ++y)
        for (int x = 0; x < PITCH; ++x)
            backing[y][x] = y * PITCH + x;
    memcpy(expected, backing, sizeof(backing));
    for (int y = 0; y < H; ++y) {
        int source = y - shift;
        for (int x = 0; x < W; ++x) {
            uint32_t pixel = backing[Y + y][X + x];
            if (x >= left && x < W - right) {
                pixel = source < 0 || source >= H ? UINT32_MAX : backing[Y + source][X + x];
                if (pixel != UINT32_MAX) expected[Y + y][X + x] = pixel;
            }
            update[y][x] = pixel;
        }
    }
    assert(try_copy_scroll(screen, (const char *)update, X, Y, W, H, 192, 192));
    assert(!memcmp(expected, backing, sizeof(backing)));
}

int main(int argc, char **argv) {
    rfbScreenInfoPtr screen = rfbGetScreen(&argc, argv, PITCH, ROWS, 8, 3, 4);
    assert(screen);
    screen->frameBuffer = (char *)backing;
    const int margins[] = {0, 1, 15, 32, 175, 176, 191, 192};
    for (size_t i = 0; i < sizeof(margins)/sizeof(*margins); ++i)
        for (size_t j = 0; j < sizeof(margins)/sizeof(*margins); ++j)
            for (int shift = -95; shift <= 95; shift += 19)
                if (shift) check(screen, shift, margins[i], margins[j]);
    rfbScreenCleanup(screen);
    puts("scroll copy margins passed");
}
