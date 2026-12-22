// Exercise the private matcher against the real LibVNCServer framebuffer.
#define main capture_main
#include "../remote/headless_capture.c"
#undef main
#include <assert.h>
#include <rfb/rfbregion.h>

enum { W = 640, H = 192, X = 7, Y = 5, PITCH = 672, ROWS = 832 };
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

static void check_region(rfbClientPtr client, sraRegion *region) {
    sraRegion *missing = sraRgnCreateRgn(region);
    sraRgnSubtract(missing, client->modifiedRegion);
    sraRgnSubtract(client->modifiedRegion, region);
    assert(sraRgnEmpty(missing) && sraRgnEmpty(client->modifiedRegion));
    sraRgnDestroy(missing);
}

static void check_damage(rfbScreenInfoPtr screen) {
    int sockets[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0);
    rfbClientPtr client = rfbNewClient(screen, sockets[0]);
    assert(client);
    sraRgnMakeEmpty(client->modifiedRegion);
    memset(backing, 0, sizeof(backing));
    memset(update, 0, sizeof(update));
    memset(expected, 0, sizeof(expected));
    // Two adjacent dirty tiles and a separate run at the right edge.
    update[1][0] = expected[Y + 1][X] = 1;
    update[4][9] = expected[Y + 4][X + 9] = 2;
    update[15][W - 1] = expected[Y + 15][X + W - 1] = 3;
    refresh(screen, (const char *)update, W, H, X, Y, 1);
    assert(!memcmp(expected, backing, sizeof(backing)));
    sraRegion *left = sraRgnCreateRect(X, Y + 1, X + 10, Y + 5);
    sraRegion *right = sraRgnCreateRect(X + W - 1, Y + 15, X + W, Y + 16);
    sraRgnOr(left, right);
    check_region(client, left);
    sraRgnDestroy(left);
    sraRgnDestroy(right);
    refresh(screen, (const char *)update, W, H, X, Y, 1);
    assert(sraRgnEmpty(client->modifiedRegion));
    // Exercise every edge of a partial tile. Later rows extend both
    // sides of the first change, including changes in the alpha byte.
    for (int width = 1; width <= 65; ++width) {
        uint32_t pixels[3 * 65] = {0};
        memset(backing, 0, sizeof(backing));
        memset(expected, 0, sizeof(expected));
        pixels[width / 2] = expected[Y][X + width / 2] = 1;
        pixels[3 * width - 1] = expected[Y + 2][X + width - 1] = 0xff000000;
        for (int col = 0; col < width; col += 8)
            pixels[width + col] = expected[Y + 1][X + col] = 2;
        refresh(screen, (const char *)pixels, width, 3, X, Y, 1);
        assert(!memcmp(expected, backing, sizeof(backing)));
        sraRegion *bounds = sraRgnCreateRect(X, Y, X + width, Y + 3);
        check_region(client, bounds);
        sraRgnDestroy(bounds);
    }
    // On a large HiDPI update two halves of one icon share one band.
    // The neighbouring icon and the short final band stay separate.
    enum { TALL = 821 };
    static uint32_t icons[TALL][W];
    memset(backing, 0, sizeof(backing));
    memset(expected, 0, sizeof(expected));
    icons[2][3] = expected[Y + 2][X + 3] = 1;
    icons[29][7] = expected[Y + 29][X + 7] = 2;
    icons[18][24] = expected[Y + 18][X + 24] = 3;
    icons[TALL - 1][W - 1] = expected[Y + TALL - 1][X + W - 1] = 4;
    refresh(screen, (const char *)icons, W, TALL, X, Y, 1);
    assert(!memcmp(expected, backing, sizeof(backing)));
    left = sraRgnCreateRect(X + 3, Y + 2, X + 8, Y + 30);
    right = sraRgnCreateRect(X + 24, Y + 18, X + 25, Y + 19);
    sraRegion *bottom = sraRgnCreateRect(X + W - 1, Y + TALL - 1, X + W, Y + TALL);
    sraRgnOr(left, right);
    sraRgnOr(left, bottom);
    check_region(client, left);
    sraRgnDestroy(left);
    sraRgnDestroy(right);
    sraRgnDestroy(bottom);
    rfbCloseClient(client);
    rfbClientConnectionGone(client);
    close(sockets[1]);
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
    check_damage(screen);
    rfbScreenCleanup(screen);
    puts("scroll copy margins and damage bounds passed");
}
