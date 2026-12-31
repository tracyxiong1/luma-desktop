// Exercise the private matcher against the real LibVNCServer framebuffer.
#define main capture_main
#include "../remote/headless_capture.c"
#undef main
#include <assert.h>
#include <time.h>
#include <rfb/rfbregion.h>

enum { W = 640, H = 192, X = 7, Y = 5, PITCH = 2240, ROWS = 1024 };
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
    struct copied_area copied;
    assert(try_copy_scroll(screen, (const char *)update, X, Y, W, H, 192, 192, &copied));
    assert(copied.left == left && copied.right == W - right);
    assert(copied.top == (shift > 0 ? shift : 0));
    assert(copied.bottom == H + (shift < 0 ? shift : 0));
    assert(!memcmp(expected, backing, sizeof(backing)));
}

// A fixed overlay separates runs with different stationary sidebars.
static void check_run_margins(rfbScreenInfoPtr screen, int divider) {
    for (int y = 0; y < ROWS; ++y)
        for (int x = 0; x < PITCH; ++x)
            backing[y][x] = y * PITCH + x;
    memcpy(expected, backing, sizeof(backing));
    const int first = divider - 9 >= H - divider - 1;
    const int top = first ? 9 : divider + 1, bottom = first ? divider : H;
    for (int y = 0; y < H; ++y) {
        for (int x = 0; x < W; ++x) {
            int moves = y >= 9 && y != divider && (y < divider ? x >= 17 : x < W - 23);
            update[y][x] = backing[Y + y - (moves ? 9 : 0)][X + x];
            if (moves && y >= top && y < bottom) expected[Y + y][X + x] = update[y][x];
        }
    }
    struct copied_area copied;
    assert(try_copy_scroll(screen, (const char *)update, X, Y, W, H, 32, 32, &copied));
    assert(copied.top == top && copied.bottom == bottom);
    assert(copied.left == (first ? 17 : 0) && copied.right == (first ? W : W - 23));
    assert(!memcmp(expected, backing, sizeof(backing)));
}

// An 18-pixel probe stride can miss every 36-pixel list label.
static void check_repeated_rows(rfbScreenInfoPtr screen, int dy, int phase, int height, int period) {
    enum { HEIGHT = 583 };
    assert(height <= HEIGHT);
    static uint32_t list[HEIGHT][W];
    memset(backing, 0, sizeof(backing));
    for (int row = 0; row < HEIGHT; ++row) {
        // A whole-row shift changes every blank line too, so the
        // half-stride retry for identical lines alone cannot help.
        if (abs(dy) >= period && (row / period) % 2)
            memset(&backing[Y + row][X], 0xee, sizeof(list[row]));
        // A large jump may leave just one distinctive scanline in the sample.
        const int line = (row + phase) % period;
        if (abs(dy) == 155 ? row == 142 : line >= 6 && line < 15)
            backing[Y + row][X + 160] = row + 1;
    }
    memcpy(expected, backing, sizeof(backing));
    for (int row = 0; row < height; ++row) {
        int src = row - dy;
        if (src < 0 || src >= height) {
            memset(list[row], 0, sizeof(list[row]));
            continue;  // Exposed rows are handled later by the tile pass.
        }
        memcpy(list[row], &backing[Y + src][X], sizeof(list[row]));
        memcpy(&expected[Y + row][X], list[row], sizeof(list[row]));
    }
    if (abs(dy) == 155) {
        // The same unique line cannot justify a copy across unrelated rows.
        for (int row = 100; row < height; row += 100)
            list[row][160] = UINT32_MAX;
        assert(!try_copy_scroll(screen, (const char *)list, X, Y, W, height, 32, 32,
                                &(struct copied_area){0}));
        for (int row = 100; row < height; row += 100)
            list[row][160] = row < dy ? 0 : backing[Y + row - dy][X + 160];
    }
    assert(try_copy_scroll(screen, (const char *)list, X, Y, W, height, 32, 32,
                           &(struct copied_area){0}));
    assert(!memcmp(expected, backing, sizeof(backing)));
}

static void check_region(sraRegion *actual, sraRegion *expected_region) {
    sraRegion *missing = sraRgnCreateRgn(expected_region);
    sraRegion *extra = sraRgnCreateRgn(actual);
    sraRgnSubtract(missing, actual);
    sraRgnSubtract(extra, expected_region);
    assert(sraRgnEmpty(missing) && sraRgnEmpty(extra));
    sraRgnDestroy(missing);
    sraRgnDestroy(extra);
}

static void check_damage_and_clear(rfbClientPtr client, sraRegion *region) {
    check_region(client->modifiedRegion, region);
    sraRgnMakeEmpty(client->modifiedRegion);
}

// A narrow control may change alongside a scroll on either side. Exercise
// both directions, partial bands and a non-aligned gap between controls.
static void check_scroll_edges(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { HEIGHT = 773 };
    static uint32_t frame[HEIGHT][W];
    struct timespec begin, end;
    long long elapsed = 0;
    const int rounds = getenv("LUMA_BENCH_SCROLL") ? 400 : 8;
    for (int pass = 0; pass < rounds; ++pass) {
        int dy = pass & 1 ? 13 : -13;
        int left = pass & 2 ? 53 : 0, right = pass & 4 ? W - 19 : W;
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        for (int y = 0; y < ROWS; ++y)
            for (int x = 0; x < PITCH; ++x)
                backing[y][x] = y * PITCH + x;
        memcpy(expected, backing, sizeof(backing));
        for (int y = 0; y < HEIGHT; ++y) {
            int src = y - dy;
            for (int x = 0; x < W; ++x) {
                uint32_t value = backing[Y + y][X + x];
                if (x >= left && x < right)
                    value = src < 0 || src >= HEIGHT ? UINT32_MAX : backing[Y + src][X + x];
                else if ((x == left - 1 || x == right) && y % 37 == 11)
                    value ^= 0xff000000;
                frame[y][x] = expected[Y + y][X + x] = value;
            }
        }
        clock_gettime(CLOCK_MONOTONIC, &begin);
        refresh(screen, (const char *)frame, W, HEIGHT, X, Y, 1);
        clock_gettime(CLOCK_MONOTONIC, &end);
        elapsed += (end.tv_sec - begin.tv_sec) * 1000000000LL + end.tv_nsec - begin.tv_nsec;
        assert(!memcmp(expected, backing, sizeof(backing)));
        assert(client->copyDY == dy && !sraRgnEmpty(client->copyRegion));
        if (pass < 8) {
            // A correct local framebuffer alone does not guarantee the
            // remote viewer will receive the edge updates.
            for (int y = 11; y < HEIGHT; y += 37) {
                int edges[] = {left - 1, right};
                for (int i = 0; i < 2; ++i) {
                    int x = edges[i];
                    if (x < 0 || x >= W) continue;
                    sraRegion *pixel = sraRgnCreateRect(X + x, Y + y, X + x + 1, Y + y + 1);
                    sraRgnSubtract(pixel, client->modifiedRegion);
                    assert(sraRgnEmpty(pixel));
                    sraRgnDestroy(pixel);
                }
            }
        }
    }
    if (rounds > 8) printf("mean refresh %.1f us (%d frames)\n", elapsed / (rounds * 1000.), rounds);
}

// A wide page can change only near its right edge. A fixed side strip
// with varying rows should instead prevent a full-width match.
static void check_sparse_pane(rfbScreenInfoPtr screen, rfbClientPtr client, int rounds) {
    enum { WIDTH = 1905, HEIGHT = 926 };
    static uint32_t pane[HEIGHT][WIDTH];
    const char *names[] = {"sparse", "sidebar", "dense", "collision"};
    for (int mode = 0; mode < 4; mode++) {
        long long elapsed = 0;
        for (int pass = 0; pass < rounds; pass++) {
            const int dy = pass % 2 ? 187 : -187;
            sraRgnMakeEmpty(client->modifiedRegion);
            sraRgnMakeEmpty(client->copyRegion);
            for (int y = 0; y < HEIGHT; y++) {
                for (int x = 0; x < WIDTH; x++) {
                    uint32_t value = mode == 2 || x == WIDTH - 33 ||
                        (mode == 1 && x == 48) ? y + 1 : 0;
                    if (mode == 3 && x == 1392) value = y % 4;
                    backing[Y + y][X + x] = value;
                }
            }
            for (int y = 0; y < HEIGHT; y++) {
                int src = y - dy;
                if (src >= 0 && src < HEIGHT) memcpy(pane[y], &backing[Y + src][X], sizeof(pane[y]));
                else memset(pane[y], 0xff, sizeof(pane[y]));
                if (mode == 1) pane[y][48] = y + 1;
            }
            struct copied_area copied = {0};
            struct timespec start, end;
            clock_gettime(CLOCK_THREAD_CPUTIME_ID, &start);
            int found = try_copy_scroll(screen, (const char *)pane, X, Y,
                                        WIDTH, HEIGHT, 32, 32, &copied);
            clock_gettime(CLOCK_THREAD_CPUTIME_ID, &end);
            elapsed += (end.tv_sec - start.tv_sec) * 1000000000LL + end.tv_nsec - start.tv_nsec;
            assert(found == (mode != 1));
            if (!found) {
                assert(sraRgnEmpty(client->copyRegion));
                continue;
            }
            assert(client->copyDY == dy && copied.bottom - copied.top == HEIGHT - abs(dy));
            assert(copied.left == 0 && copied.right == WIDTH);
            for (int y = copied.top; y < copied.bottom; ++y)
                assert(!memcmp(&backing[Y + y][X], pane[y], sizeof(pane[y])));
        }
        if (rounds > 2) printf("%s match %.1f us\n", names[mode], elapsed / (rounds * 1000.));
    }
}

// Moving edge controls can make a fixed sidebar look like part of the
// scroll. Both sides contain damage outside the reusable pane.
static void check_sidebar_controls(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { WIDTH = 800, HEIGHT = 491 };
    static uint32_t pixels[HEIGHT][WIDTH];
    for (int dy = -17; dy <= 17; dy += 34) {
        int left = dy > 0 ? 184 : 64;
        int right = dy > 0 ? WIDTH - 64 : WIDTH - 184;
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        for (int y = 0; y < ROWS; ++y)
            for (int x = 0; x < PITCH; ++x)
                backing[y][x] = y * PITCH + x;
        memcpy(expected, backing, sizeof(backing));
        for (int y = 0; y < HEIGHT; ++y) {
            int src = y - dy;
            for (int x = 0; x < WIDTH; ++x) {
                uint32_t value = backing[Y + y][X + x];
                if (x >= left && x < right)
                    value = src < 0 || src >= HEIGHT ? UINT32_MAX : backing[Y + src][X + x];
                else if (x == 40 || x == WIDTH - 41)
                    value ^= 0xff000000;
                pixels[y][x] = expected[Y + y][X + x] = value;
            }
        }
        refresh(screen, (const char *)pixels, WIDTH, HEIGHT, X, Y, 1);
        assert(!memcmp(expected, backing, sizeof(backing)));
        int top = Y + (dy > 0 ? dy : 0);
        sraRegion *pane = sraRgnCreateRect(X + left, top, X + right, top + HEIGHT - abs(dy));
        assert(client->copyDY == dy);
        check_region(client->copyRegion, pane);
        sraRgnDestroy(pane);
    }
}

// A fixed scrollbar and a small hover change interrupt the first HD scroll.
static void check_hd_bands(rfbScreenInfoPtr screen, rfbClientPtr client, int hover, int staggered_rows) {
    enum { WIDTH = 1056, HEIGHT = 920, LEFT = 13, RIGHT = WIDTH - 27 };
    const int staggered = staggered_rows > 0;
    const int resume = hover + (staggered ? staggered_rows : 1);
    static uint32_t frame[HEIGHT][WIDTH];
    for (int dy = -24; dy <= 24; dy += 48) {
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x) {
                backing[Y + y][X + x] = y * WIDTH + x;
                // In the staggered case the top band reaches farther
                // left and the bottom band reaches farther right.
                int left = staggered && y < hover ? LEFT - 8 : LEFT;
                int right = staggered && y >= resume ? RIGHT + 8 : RIGHT;
                frame[y][x] = x < left || x >= right ? backing[Y + y][X + x]
                    : y >= hover && y < resume && x == 420 ? UINT32_MAX : (uint32_t)((y - dy) * WIDTH + x);
            }
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, 1);
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y + y][X], sizeof(frame[y])));
        assert(client->copyDY == dy);
        assert(sraRgnCountRects(client->copyRegion) == 2);
        assert(region_pixels(client->copyRegion) == (size_t)(HEIGHT - 2 * abs(dy)) * (RIGHT - LEFT));
        if (!staggered)
            assert(region_pixels(client->modifiedRegion) == (size_t)2 * abs(dy) * (RIGHT - LEFT));
        else {
            sraRegion *dirty = sraRgnCreateRect(X + LEFT, Y, X + RIGHT, Y + HEIGHT);
            sraRegion *upper = sraRgnCreateRect(X + LEFT - 8, Y, X + LEFT, Y + hover);
            sraRegion *lower = sraRgnCreateRect(X + RIGHT, Y + resume, X + RIGHT + 8, Y + HEIGHT);
            sraRgnOr(dirty, upper);
            sraRgnOr(dirty, lower);
            sraRgnSubtract(dirty, client->copyRegion);
            // A one-row obstruction shares a 24-row safety strip with
            // one margin. Its enclosing rectangle includes that last row.
            if (staggered_rows == 1) {
                int edge = dy < 0 ? LEFT - 8 : RIGHT;
                sraRegion *corner = sraRgnCreateRect(X + edge, Y + hover, X + edge + 8, Y + resume);
                sraRgnOr(dirty, corner);
                sraRgnDestroy(corner);
            }
            check_damage_and_clear(client, dirty);
            sraRgnDestroy(upper);
            sraRgnDestroy(lower);
            sraRgnDestroy(dirty);
        }
    }
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
}

static void check_panel_scroll(rfbScreenInfoPtr screen, rfbClientPtr client, int hover) {
    enum { width = 700, height = 554, edge = 173, right = 697 };
    static uint32_t frame[height][width];
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    for (int y = 0; y < height; ++y)
        for (int x = 0; x < width; ++x)
            backing[Y+y][X+x] = (x < edge || x >= right) && y >= 250 ? 0 : y * width + x;
    for (int y = 0; y < height; ++y)
        for (int x = 0; x < width; ++x)
            frame[y][x] = x < edge || x >= right || y < 108 ? backing[Y+y][X+x] :
                (hover && y >= 230 && y < 266) || y >= height-12 ? UINT32_MAX : backing[Y+y+12][X+x];
    frame[8][660] ^= 1;
    refresh(screen, (const char *)frame, width, height, X, Y, PARTIAL_FRAME);
    for (int y = 0; y < height; ++y)
        assert(!memcmp(frame[y], &backing[Y+y][X], sizeof(frame[y])));
    assert(client->copyDY == -12 && sraRgnCountRects(client->copyRegion) == (hover ? 2u : 1u));
    assert(region_pixels(client->copyRegion) == (right-edge)*(434 - (hover ? 36u : 0u)));
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
}

static void check_split_scroll(rfbScreenInfoPtr screen, rfbClientPtr client,
                               int WIDTH, int HEIGHT, int GAP, int END) {
    uint32_t (*frame)[WIDTH] = malloc(HEIGHT * sizeof(*frame));
    assert(frame);
    const int shifts[] = {-18, 18, -4, 4, -96, 96, -120, 120, -132, 132, -191, 191, -192, 192, -193, 193};
    for (size_t i = 0; i < sizeof(shifts)/sizeof(*shifts); ++i) {
        int dy = shifts[i];
        const int launcher = WIDTH == 888 && HEIGHT == 632;
        if (abs(dy) == 96 && !launcher) continue;
        if (abs(dy) > 18 && abs(dy) != 96 && WIDTH * HEIGHT <= MAX_GRID_PIXELS) continue;
        if (abs(dy) > 132 && END - GAP < 192) continue;
        int overlap = abs(dy) > END - GAP ? abs(dy) - (END - GAP) : 0;
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                backing[Y + y][X + x] = y * WIDTH + x;
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                frame[y][x] = y - dy < 0 || y - dy >= HEIGHT || (y >= GAP && y < END)
                    ? UINT32_MAX : backing[Y + y - dy][X + x];
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, 1);
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y + y][X], sizeof(frame[y])));
        assert(client->copyDY == dy);
        // One row beyond the 192-row gap, a second copy would overwrite
        // source pixels and trimming it cannot meet the old area budget.
        const int single = abs(dy) == 193;
        if (single) overlap = 0;
        sraRegion *both = sraRgnCreateRect(X, Y + (dy > 0 ? dy : 0),
                                           X + WIDTH, Y + GAP - (dy < 0 ? overlap : 0));
        sraRegion *bottom = sraRgnCreateRect(X, Y + END + (dy > 0 ? overlap : 0),
                                             X + WIDTH, Y + HEIGHT + (dy < 0 ? dy : 0));
        if (single && dy > 0) sraRgnMakeEmpty(both);
        if (!single || dy > 0) sraRgnOr(both, bottom);
        check_region(client->copyRegion, both);
        sraRegion *remaining = sraRgnCreateRect(X, Y, X + WIDTH, Y + HEIGHT);
        sraRgnSubtract(remaining, both);
        check_damage_and_clear(client, remaining);
        sraRgnDestroy(remaining);
        sraRgnDestroy(bottom);
        sraRgnDestroy(both);
    }
    free(frame);
    sraRgnMakeEmpty(client->copyRegion);
}

// One capture combines a 2x56 caret, a 94-row stationary header,
// and a moving 888x632 grid with one interrupted tile. Confirm the
// exact copy region and every pixel, including the excluded header.
static void check_grid_header(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { WIDTH = 888, TOP = 94, HEIGHT = TOP + 632, A = TOP + 222, B = TOP + 410,
           LEFT = 224, RIGHT = 432 };
    uint32_t (*frame)[WIDTH] = malloc(HEIGHT * sizeof(*frame));
    assert(frame);
    const int shifts[] = {-24, 24, -48, 48, -49, 49};
    for (size_t i = 0; i < sizeof(shifts)/sizeof(*shifts); ++i) {
        int dy = shifts[i], above = dy < 0 ? -dy : 0, below = dy > 0 ? dy : 0;
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int row = 0; row < HEIGHT; ++row)
            for (int col = 0; col < WIDTH; ++col)
                backing[Y + row][X + col] = row * WIDTH + col;
        for (int row = 0; row < HEIGHT; ++row) {
            for (int col = 0; col < WIDTH; ++col) {
                int src = row < TOP ? row : row - dy;
                int caret = row < 56 && col >= 78 && col < 80;
                int tile = row >= A && row < B && col >= LEFT && col < RIGHT;
                int edge = row >= TOP && (src < TOP || src >= HEIGHT);
                frame[row][col] = caret || tile || edge ? UINT32_MAX : backing[Y + src][X + col];
            }
        }
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, PARTIAL_FRAME);
        for (int row = 0; row < HEIGHT; ++row)
            assert(!memcmp(frame[row], &backing[Y + row][X], sizeof(frame[row])));
        sraRegion *copy = sraRgnCreate();
        if (abs(dy) <= 48) {
            assert(client->copyDY == dy);
            sraRegion *upper = sraRgnCreateRect(X, Y + TOP + below, X + WIDTH, Y + A - above);
            sraRegion *lower = sraRgnCreateRect(X, Y + B + below, X + WIDTH, Y + HEIGHT - above);
            sraRegion *middle = sraRgnCreateRect(X, Y + A + below, X + WIDTH, Y + B - above);
            sraRegion *hole = sraRgnCreateRect(X + LEFT, Y + A + below, X + RIGHT, Y + B - above);
            sraRgnSubtract(middle, hole);
            sraRgnOr(copy, upper);
            sraRgnOr(copy, middle);
            sraRgnOr(copy, lower);
            sraRgnDestroy(upper);
            sraRgnDestroy(lower);
            sraRgnDestroy(middle);
            sraRgnDestroy(hole);
        }
        check_region(client->copyRegion, copy);
        sraRegion *dirty = sraRgnCreateRect(X, Y + TOP, X + WIDTH, Y + HEIGHT);
        sraRegion *caret = sraRgnCreateRect(X + 78, Y, X + 80, Y + 56);
        sraRgnOr(dirty, caret);
        sraRgnSubtract(dirty, copy);
        check_damage_and_clear(client, dirty);
        sraRgnDestroy(dirty);
        sraRgnDestroy(caret);
        sraRgnDestroy(copy);
    }
    free(frame);
    sraRgnMakeEmpty(client->copyRegion);
}

static void send_test_frame(int peer, const void *pixels, uint16_t width, uint16_t height,
                            unsigned char kind) {
    int fd = memfd_create("scroll-test", MFD_ALLOW_SEALING);
    size_t size = (size_t)width * height * 4;
    assert(fd >= 0 && write(fd, pixels, size) == (ssize_t)size);
    assert(!fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL));
    unsigned char header[9] = {kind};
    if (kind == 'P') {
        uint16_t rect[] = {htole16(X), htole16(Y), htole16(width), htole16(height)};
        memcpy(header + 1, rect, sizeof(rect));
    } else if (kind == 'B') {
        uint16_t rows[] = {0, htole16(1), htole16(2), htole16(height - 1)};
        memcpy(header + 1, rows, sizeof(rows));
    } else {
        uint32_t size32[] = {htole32(width), htole32(height)};
        memcpy(header + 1, size32, sizeof(size32));
    }
    union { struct cmsghdr alignment; char bytes[CMSG_SPACE(sizeof(int))]; } control = {0};
    struct iovec body = {header, sizeof(header)};
    struct msghdr msg = {.msg_iov = &body, .msg_iovlen = 1,
                         .msg_control = control.bytes, .msg_controllen = sizeof(control.bytes)};
    struct cmsghdr *item = CMSG_FIRSTHDR(&msg);
    item->cmsg_level = SOL_SOCKET;
    item->cmsg_type = SCM_RIGHTS;
    item->cmsg_len = CMSG_LEN(sizeof(fd));
    memcpy(CMSG_DATA(item), &fd, sizeof(fd));
    assert(sendmsg(peer, &msg, 0) == sizeof(header));
    close(fd);
}

static void send_partial(int peer, const void *pixels, uint16_t width, uint16_t height) {
    send_test_frame(peer, pixels, width, height, 'P');
}

// A same-size reconnect must receive every pixel of its fresh F, even
// after the previous backing was discarded. Reject stale N and B replies.
static void check_initial_frame(void) {
    enum { CW = 64, CH = 32 };
    int count = 1, channel[2];
    char *args[] = {"attach-test", NULL};
    rfbScreenInfoPtr screen = rfbGetScreen(&count, args, CW, CH, 8, 3, 4);
    assert(screen);
    uint32_t live[CW * CH], image[CW * CH];
    screen->frameBuffer = (char *)live;
    assert(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, channel));
    for (int pass = 0; pass < 2; ++pass) {
        int sockets[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, sockets));
        int waiting = sockets[0];
        memset(live, pass ? 0 : 42, sizeof(live));
        for (int i = 0; i < CW * CH; ++i) image[i] = i % 3 ? (uint32_t)(i + pass) : 0;
        send_test_frame(channel[1], image, CW, CH, 'N');
        send_test_frame(channel[1], image, CW, 2, 'B');
        for (int i = 0; i < 2; ++i) {
            assert(!frame(channel[0], screen, &waiting));
            assert(!screen->clientHead && waiting == sockets[0] && viewer < 0);
            assert(live[1] != image[1]);
        }
        send_test_frame(channel[1], image, CW, CH, 'F');
        assert(!frame(channel[0], screen, &waiting));
        rfbClientPtr client = screen->clientHead;
        assert(client && waiting == -1 && viewer == sockets[0]);
        assert(region_pixels(client->modifiedRegion) == CW * CH);
        assert(!memcmp(live, image, sizeof(live)));
        char byte;
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
        rfbCloseClient(client);
        rfbClientConnectionGone(client);
        assert(!screen->clientHead && viewer < 0);
        assert(!resume_capture(channel[0], NULL));
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'D');
        close(sockets[1]);
    }
    close(channel[0]);
    close(channel[1]);
    rfbScreenCleanup(screen);
}

// An N response can cross the disconnect in either direction. It must not
// start a new viewer, change its framebuffer or request another update.
static void check_retired_pull(rfbScreenInfoPtr screen) {
    check_initial_frame();
    int channel[2], waiting = -1;
    assert(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, channel));
    viewer = channel[1];
    disconnected(NULL);
    assert(!resume_capture(channel[0], NULL));
    char byte;
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'D');
    uint32_t stale = ~backing[Y][X];
    for (int i = 0; i < 2; ++i) {
        int peer = i ? channel[1] : -1;
        waiting = peer;
        send_partial(channel[1], &stale, 1, 1);
        assert(!frame(channel[0], screen, &waiting));
        assert(waiting == peer && viewer < 0 && backing[Y][X] != stale);
        assert(!resume_capture(channel[0], NULL));
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    }
    close(channel[0]);
    close(channel[1]);
}

// These single-rectangle replies carry either a CopyRect source or a
// solid Tight fill. FramebufferUpdate byte 1 is padding.
static void check_small_update(rfbClientPtr client, int peer, int x, int y, int size,
                               int encoding, const unsigned char data[4]) {
    const unsigned char rect[] = {0,1, 0,x,0,y, 0,size,0,size, 0,0,0,encoding};
    unsigned char wire[128];
    assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
    assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) == 20);
    assert(wire[0] == rfbFramebufferUpdate);
    assert(!memcmp(wire + 2, rect, sizeof(rect)) && !memcmp(wire + 16, data, 4));
    assert(sraRgnEmpty(client->requestedRegion));
}

static void check_reverse_delivery(rfbClientPtr client, int peer, int channel[2],
                                   const unsigned char full[10]) {
    clear_refinement();
    const unsigned char original[] = {0x80,0x33,0x22,0x11}, changed[] = {0x80,0xcc,0xbb,0xaa};
    const unsigned char local[] = {3,1, 0,X,0,Y, 0,8,0,24};
    uint32_t next[16][8];
    for (int y = 0; y < 24; ++y) {
        for (int x = 0; x < 8; ++x) {
            backing[Y + y][X + x] = y < 8 ? 0x112233 : 0;
            if (y < 16) next[y][x] = y < 8 ? 0x112233 : 0xaabbcc;
        }
    }
    // Deliver the original source to the peer before reusing it twice.
    int quality = client->turboQualityLevel;
    int old_viewer = viewer;
    viewer = client->sock;
    client->tightQualityLevel = client->turboQualityLevel = -1;
    rfbMarkRectAsModified(client->screen, X, Y, X + 8, Y + 8);
    assert(send(peer, local, sizeof(local), 0) == sizeof(local));
    rfbProcessClientMessage(client);
    check_small_update(client, peer, X, Y, 8, rfbEncodingTight, original);
    client->tightQualityLevel = 6;
    client->turboQualityLevel = quality;

    // A partial request drains the whole copy. Reverse direction with
    // a full request before the first copy has been refined.
    char byte;
    for (int reverse = 0; reverse < 2; ++reverse) {
        int src = reverse ? Y + 16 : Y, dst = reverse ? Y + 8 : Y + 16;
        awaiting_copy = 1;
        rfbDoCopyRect(client->screen, X, dst, X + 8, dst + 8, 0, dst - src);
        assert(send(peer, reverse ? full : local, sizeof(local), 0) == sizeof(local));
        rfbProcessClientMessage(client);
        check_small_update(client, peer, X, dst, 8, rfbEncodingCopyRect, (unsigned char[]){0,X,0,src});
        assert(sraRgnEmpty(client->modifiedRegion) && sraRgnEmpty(client->copyRegion));
        assert(!resume_capture(channel[0], client) && !awaiting_copy);
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
        assert(!resume_capture(channel[0], client));
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    }

    // Repaint the upper destination losslessly. While the lower half is
    // requested, a sealed P changes the already delivered upper half.
    sraRegion *upper = sraRgnCreateRect(X, Y + 8, X + 8, Y + 16);
    sraRegion *lower = sraRgnCreateRect(X, Y + 16, X + 8, Y + 24);
    sraRegion *both = sraRgnCreateRect(X, Y + 8, X + 8, Y + 24);
    assert(refine);
    check_region(refine, both);
    client->tightQualityLevel = client->turboQualityLevel = -1;
    refine_after_scroll(client);
    assert(!refine);
    for (int i = 0; i < 3; ++i) {
        const int y = i == 1 ? Y + 16 : Y + 8;
        const unsigned char pull[] = {3,1, 0,X,0,y, 0,8,0,8};
        assert(send(peer, pull, sizeof(pull), 0) == sizeof(pull));
        rfbProcessClientMessage(client);
        if (i == 1) {
            check_region(client->modifiedRegion, lower);
            int waiting = -1;
            send_partial(channel[1], next, 8, 16);
            assert(!frame(channel[0], client->screen, &waiting));
            assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
        }
        check_region(client->requestedRegion, i == 1 ? lower : upper);
        check_region(client->modifiedRegion, i == 2 ? upper : both);
        check_small_update(client, peer, X, y, 8, rfbEncodingTight, i == 2 ? changed : original);
        assert(!refine && !resume_capture(channel[0], client));
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    }
    assert(sraRgnEmpty(client->modifiedRegion) && sraRgnEmpty(client->copyRegion));
    sraRgnDestroy(upper);
    sraRgnDestroy(lower);
    sraRgnDestroy(both);
    viewer = old_viewer;
}

// A slow full-window lossless repaint must remain interruptible. Exercise
// the actual sender so both LibVNCServer damage and our JPEG debt survive
// each partial delivery, including a gap with no damaged scanlines.
static void check_repaint_delivery(rfbClientPtr client, int peer, const unsigned char full[10]) {
    memset(backing, 0, sizeof(backing));
    encode_started = monotonic_us();
    observe_delivery(encode_started + 200000, 1024 * 1024);
    observe_delivery(encode_started + 200000, 1024);
    assert(!slow_delivery_until);
    observe_delivery(encode_started + 500000, 256 * 1024);
    assert(slow_delivery_until > encode_started);
    // A pair of distant small changes should not incur extra round trips
    // merely because the bounding rectangle covers much of the desktop.
    sraRegion *tiny = sraRgnCreateRect(8, 8, 40, 16);
    sraRegion *tail = sraRgnCreateRect(PITCH - 48, ROWS - 16, PITCH, ROWS);
    sraRgnOr(tiny, tail);
    sraRgnDestroy(tail);
    refine = sraRgnCreateRgn(tiny);
    refine_after_scroll(client);
    assert(!refine);
    check_damage_and_clear(client, tiny);
    sraRgnDestroy(tiny);

    // Only Tight delivery tracks individual band completions. An encoding
    // change must fall back to the ordinary complete repaint.
    client->preferredEncoding = rfbEncodingRaw;
    sraRegion *large = sraRgnCreateRect(4, 8, PITCH, 640);
    refine = sraRgnCreateRgn(large);
    refine_after_scroll(client);
    assert(!refine);
    check_damage_and_clear(client, large);
    sraRgnDestroy(large);
    client->preferredEncoding = rfbEncodingTight;

    refine = sraRgnCreateRect(0, 80, PITCH, 190);
    sraRegion *below = sraRgnCreateRect(0, 740, PITCH, ROWS);
    sraRgnOr(refine, below);
    sraRgnDestroy(below);
    unsigned char wire[4096];
    int count = 0;
    while (refine) {
        size_t before = region_pixels(refine);
        assert(++count <= 16);
        refine_after_scroll(client);
        size_t band = region_pixels(client->modifiedRegion);
        assert(band && band <= 192 * 1024);
        if (count == 2) {
            // A new window position must be delivered in full alongside
            // the band, without clipping it to already previewed rows.
            rfbMarkRectAsModified(client->screen, 0, 240, PITCH, 640);
        }
        assert(send(peer, full, 10, 0) == 10);
        rfbProcessClientMessage(client);
        assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
        assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) > 0);
        assert(sraRgnEmpty(client->modifiedRegion));
        assert((refine ? region_pixels(refine) : 0) == before - band);
    }
    assert(count > 2);

    // A large scrolled pane lies inside a full desktop repaint. Send its
    // outstanding rows first and verify the rest through real RFB pulls.
    refine = sraRgnCreateRect(0, 0, 1280, ROWS);
    scroll_focus = sraRgnCreateRect(368, 218, 1249, 899);
    size_t foreground = region_pixels(scroll_focus);
    count = 0;
    while (refine) {
        size_t before = region_pixels(refine);
        assert(++count <= 12);
        refine_after_scroll(client);
        size_t band = region_pixels(client->modifiedRegion);
        assert(band && band <= 192 * 1024);
        if (foreground) {
            assert(band <= 112 * 1024);
            sraRegion *inside = sraRgnCreateRgn(client->modifiedRegion);
            assert(sraRgnAnd(inside, scroll_focus));
            size_t delivered = region_pixels(inside);
            assert(delivered && delivered < band && delivered <= foreground);
            sraRgnDestroy(inside);
            foreground -= delivered;
            if (count == 1) {
                sraRegion *wanted = sraRgnCreateRect(0, 178, 1280, 267);
                check_region(client->modifiedRegion, wanted);
                sraRgnDestroy(wanted);
                // Pull one pixel at the top left of the focused pane. The
                // remainder stays dirty until requested by the next pull.
                const unsigned char one[10] = {3, 1, 1, 112, 0, 218, 0, 1, 0, 1};
                assert(send(peer, one, sizeof(one), 0) == sizeof(one));
                rfbProcessClientMessage(client);
                assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
                assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) > 0);
                assert(region_pixels(refine) == before - 1);
                assert(region_pixels(client->modifiedRegion) == band - 1);
            }
        }
        assert(send(peer, full, 10, 0) == 10);
        rfbProcessClientMessage(client);
        assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
        assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) > 0);
        assert(sraRgnEmpty(client->modifiedRegion));
        assert((refine ? region_pixels(refine) : 0) == before - band);
    }
    assert(!foreground && !scroll_focus);

    // A lock or layout change replaces the scene while a band is queued.
    // A second incremental request cannot narrow the mandatory full refresh.
    refine = sraRgnCreateRect(0, 40, PITCH, ROWS);
    refine_after_scroll(client);
    assert(refine && region_pixels(client->modifiedRegion) <= 192 * 1024);
    unsigned char reset[10];
    memcpy(reset, full, sizeof(reset));
    reset[1] = 0;
    assert(send(peer, reset, sizeof(reset), 0) == sizeof(reset));
    rfbProcessClientMessage(client);
    assert(send(peer, full, 10, 0) == 10);
    rfbProcessClientMessage(client);
    assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
    assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) > 0);
    assert(!refine && sraRgnEmpty(client->modifiedRegion));

    // A confirmed constrained preview can arm protection before a large
    // write stalls. Keep the outstanding repaint through disconnect.
    slow_delivery_until = 0;
    client->tightQualityLevel = 1;
    client->turboQualityLevel = 15;
    rfbMarkRectAsModified(client->screen, 0, 64, PITCH, 384);
    assert(send(peer, full, 10, 0) == 10);
    rfbProcessClientMessage(client);
    assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
    assert(recv(peer, wire, sizeof(wire), MSG_DONTWAIT) > 0);
    assert(refine && slow_delivery_until > monotonic_us());
    client->tightQualityLevel = client->turboQualityLevel = -1;
    refine_after_scroll(client);
    assert(refine && region_pixels(client->modifiedRegion) <= 192 * 1024);
}

// Use the actual RFB sender. A one-pixel request can retire CopyRect even
// though the probe does not cover any part of the scrolling pane.
static void check_probe_delivery(rfbScreenInfoPtr screen) {
    int sockets[2], channel[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, sockets));
    assert(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, channel));
    screen->displayHook = track_scroll_damage;
    screen->displayFinishedHook = finish_delivery;
    rfbClientPtr client = rfbNewClient(screen, sockets[0]);
    unsigned char wire[128];
    assert(client && recv(sockets[1], wire, sizeof(wire), MSG_DONTWAIT) == 12);
    client->state = RFB_NORMAL;
    client->format = screen->serverFormat;
    client->format.depth = 24;
    assert(rfbSetTranslateFunction(client));
    client->enableCursorShapeUpdates = client->useCopyRect = TRUE;
    client->cursorWasChanged = FALSE;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = 3;
    client->turboQualityLevel = 39;
    sraRgnMakeEmpty(client->modifiedRegion);
    memset(backing, 0, sizeof(backing));
    char byte;
    const unsigned char probe[] = {3, 0, 0, 0, 0, 0, 0, 1, 0, 1};
    // A 2x Notes repaint can arrive between ServerInit and DesktopSize.
    // The new viewer has no full-sized pull to unblock the next capture.
    client->clientFramebufferUpdateRequestHook = viewer_pull;
    negotiating_layout = 1;
    int waiting = -1;
    viewer = sockets[0];
    assert(send(sockets[1], probe, sizeof(probe), 0) == sizeof(probe));
    rfbProcessClientMessage(client);
    assert(negotiating_layout);
    send_partial(channel[1], backing, 1200, 800);
    assert(!frame(channel[0], screen, &waiting));
    assert(!awaiting_pull && !awaiting_copy);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
    viewer = -1;
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    rfbScheduleCopyRect(screen, 8, 8, 16, 16, 0, 8);
    awaiting_copy = 1;
    sraRegion *expected = sraRgnCreateRect(8, 8, 16, 16);
    sraRegion *corner = sraRgnCreateRect(0, 0, 1, 1);
    sraRgnOr(expected, corner);
    sraRgnDestroy(corner);
    for (int i = 0; i < 2; ++i) {
        if (i) {
            // A new dirty pixel supersedes the queued destination.
            backing[8][8] = 0x112233;
            rfbMarkRectAsModified(screen, 8, 8, 9, 9);
        }
        assert(send(sockets[1], probe, sizeof(probe), 0) == sizeof(probe));
        rfbProcessClientMessage(client);
        check_small_update(client, sockets[1], 0, 0, 1, rfbEncodingTight,
                           (unsigned char[]){0x80,0,0,0});
        assert(!resume_capture(channel[0], client) && awaiting_copy);
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
        assert(client->copyDY == 8 && region_pixels(client->copyRegion) == (size_t)(64 - i));
        assert(region_pixels(client->modifiedRegion) == (size_t)i);
        assert(refine);
        check_region(refine, expected);
    }
    const unsigned char pull[] = {3, 1, 0, 0, 0, 0, PITCH >> 8, PITCH & 255, ROWS >> 8, ROWS & 255};
    assert(send(sockets[1], pull, sizeof(pull), 0) == sizeof(pull));
    rfbProcessClientMessage(client);
    assert(!negotiating_layout);
    assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
    assert(recv(sockets[1], wire, sizeof(wire), MSG_DONTWAIT) == 52);
    assert(rfbStatGetEncodingCountSent(client, rfbEncodingCopyRect) == 2);
    const unsigned char dirty[] = {0,8,0,8, 0,1,0,1, 0,0,0,7, 0x80,0x33,0x22,0x11};
    assert(!memcmp(wire + 36, dirty, sizeof(dirty)));
    assert(refine);
    check_region(refine, expected);
    client->tightQualityLevel = -1;
    refine_after_scroll(client);
    assert(!refine);
    check_damage_and_clear(client, expected);
    client->tightQualityLevel = 3;
    sraRgnDestroy(expected);
    assert(!resume_capture(channel[0], client) && !awaiting_copy);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
    assert(!resume_capture(channel[0], client));
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    // A probe can also arrive first. Neither a source nor a destination
    // containing its pixel may survive as a queued copy.
    for (int bottom = 0; bottom <= 8; bottom += 8) {
        assert(send(sockets[1], probe, sizeof(probe), 0) == sizeof(probe));
        rfbProcessClientMessage(client);
        rfbScheduleCopyRect(screen, 0, bottom, 8, bottom + 8, 0, bottom ? 8 : -8);
        assert(region_pixels(client->copyRegion) == 64);
        awaiting_copy = 1;
        assert(rfbSendFramebufferUpdate(client, client->modifiedRegion));
        assert(recv(sockets[1], wire, sizeof(wire), MSG_DONTWAIT) == 20);
        assert(sraRgnEmpty(client->copyRegion));
        assert(region_pixels(client->modifiedRegion) == (size_t)(bottom ? 64 : 63));
        assert(!resume_capture(channel[0], client) && !awaiting_copy);
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
        sraRgnMakeEmpty(client->modifiedRegion);
    }
    check_reverse_delivery(client, sockets[1], channel, pull);
    check_repaint_delivery(client, sockets[1], pull);
    disconnected(client);
    assert(!refine && !background_due && !slow_delivery_until);
    rfbCloseClient(client);
    rfbClientConnectionGone(client);
    close(sockets[1]);
    close(channel[0]);
    close(channel[1]);
    screen->displayHook = NULL;
    screen->displayFinishedHook = NULL;
}

// Send the same sealed partial frame as the compositor while the viewer
// has requested only its one-pixel connection probe.
static void check_probe_pacing(rfbScreenInfoPtr screen, rfbClientPtr client,
                               const void *pixels, uint16_t width, uint16_t height, int prepare) {
    int channel[2], waiting = -1, previous = viewer;
    assert(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, channel));
    viewer = channel[1];
    sraRgnMakeEmpty(client->requestedRegion);
    sraRegion *probe = sraRgnCreateRect(0, 0, 1, 1);
    sraRgnOr(client->requestedRegion, probe);
    sraRgnDestroy(probe);
    send_partial(channel[1], pixels, width, height);
    assert(!frame(channel[0], screen, &waiting));
    assert(!sraRgnEmpty(client->copyRegion));
    assert(awaiting_copy == prepare && awaiting_pull == !prepare);
    assert(!resume_capture(channel[0], client));
    char byte;
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRegion *saved = sraRgnCreateRgn(client->copyRegion);
    sraRgnMakeEmpty(client->copyRegion);
    if (!prepare) {
        assert(!resume_capture(channel[0], client));
        assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
        sraRgnOr(client->requestedRegion, saved);
    }
    assert(!resume_capture(channel[0], client));
    sraRgnMakeEmpty(client->requestedRegion);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
    assert(!resume_capture(channel[0], client));
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    sraRgnOr(client->copyRegion, saved);
    sraRgnDestroy(saved);
    viewer = previous;
    close(channel[0]);
    close(channel[1]);
}

// A browser toolbar update can extend a scrolling pane above the search budget.
static void check_tall_damage(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { WIDTH = 2200, HEIGHT = 1010, HEADER = 80, SIDE = 352 };
    static uint32_t frame[HEIGHT][WIDTH];
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = 1;
    assert(!oversized_scroll(NULL, WIDTH * HEIGHT));
    assert(!oversized_scroll(client, MAX_SCROLL_PIXELS));
    assert(oversized_scroll(client, MAX_SCROLL_PIXELS + 1));
    assert(oversized_scroll(client, MAX_SCROLL_PIXELS * 4 / 3));
    assert(!oversized_scroll(client, MAX_SCROLL_PIXELS * 4 / 3 + 1));
    client->tightQualityLevel = -1;
    assert(!oversized_scroll(client, WIDTH * HEIGHT));
    client->tightQualityLevel = 0;
    assert(oversized_scroll(client, 2240 * 1212));
    client->tightQualityLevel = 1;
    for (int dy = -404; dy <= 404; dy += 808) {
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                backing[Y + y][X + x] = y * WIDTH + x;
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                frame[y][x] = y < HEADER || x < SIDE ? backing[Y + y][X + x] :
                    y - dy < HEADER || y - dy >= HEIGHT ? UINT32_MAX : backing[Y + y - dy][X + x];
        frame[4][63] ^= 1;
        if (dy > 0) check_probe_pacing(screen, client, frame, WIDTH, HEIGHT, 1);
        else refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, 1);
        assert(client->copyDY == dy);
        int top = Y + HEADER + (dy > 0 ? dy : 0);
        int bottom = Y + HEIGHT + (dy < 0 ? dy : 0);
        sraRegion *pane = sraRgnCreateRect(X + SIDE, top, X + WIDTH, bottom);
        check_region(client->copyRegion, pane);
        sraRgnDestroy(pane);
        sraRegion *header = sraRgnCreateRect(X + 63, Y + 4, X + 64, Y + 5);
        sraRgnSubtract(header, client->modifiedRegion);
        assert(sraRgnEmpty(header));
        sraRgnDestroy(header);
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y + y][X], sizeof(frame[y])));
    }
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
}

// The hover box disappears as the first wheel step moves the tiles.
static void check_grid_hover(rfbScreenInfoPtr screen, rfbClientPtr client, int hd, int hover_height) {
    enum { WIDTH = 892, LEFT = 449, RIGHT = 663 };
    const int HEIGHT = hd ? 920 : 604, TOP = hd ? 328 : 208, END = TOP + hover_height;
    static uint32_t frame[920][WIDTH];
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    if (hd) {
        client->preferredEncoding = rfbEncodingTight;
        client->tightQualityLevel = 1;
    }
    const struct { int dy, waiting; } cases[] = {
        {-2, 0}, {2, 0}, {-12, 0}, {12, 0}, {-2, 1}, {2, 1},
        {-24, 0}, {24, 0}, {-24, 1}, {24, 1},
        {-25, 0}, {25, 0}, {-48, 0}, {48, 0}, {-48, 1}, {48, 1}, {-49, 0}, {49, 0},
        {-96, 0}, {96, 0}, {-96, 1}, {96, 1}, {-97, 0}, {97, 0}
    };
    for (size_t i = 0; i < sizeof(cases)/sizeof(*cases); ++i) {
        int dy = cases[i].dy;
        if (abs(dy) >= 96 && (hd || hover_height != 202)) continue;
        if (abs(dy) == 49 && hover_height != 150) continue;
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                backing[Y + y][X + x] = y * WIDTH + x;
        for (int y = 0; y < HEIGHT; ++y) {
            int inset = y == TOP || y == END - 1 ? 7 : 0;
            for (int x = 0; x < WIDTH; ++x) {
                int hover = y >= TOP && y < END && x >= LEFT + inset && x < RIGHT - inset;
                frame[y][x] = y - dy < 0 || y - dy >= HEIGHT || hover
                    ? UINT32_MAX : backing[Y + y - dy][X + x];
            }
        }
        awaiting_pull = cases[i].waiting;
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, 1);
        awaiting_pull = 0;
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y + y][X], sizeof(frame[y])));
        assert(client->copyDY == dy);
        sraRegion *copy = sraRgnCreateRect(X, Y + (dy > 0 ? dy : 0),
                                           X + WIDTH, Y + HEIGHT + (dy < 0 ? dy : 0));
        // At 60 rows and a 24-row shift, the safety strips leave
        // too little reusable area to justify splitting this rectangle.
        int split = abs(dy) <= 48 && !(hover_height == 60 && abs(dy) >= 24)
                    && !(hover_height == 72 && abs(dy) == 48);
        const int columns = abs(dy) == 96;
        sraRegion *hole = sraRgnCreateRect(X + (split || columns ? LEFT : 0), Y + TOP,
                                           X + (split || columns ? RIGHT : WIDTH), Y + END);
        sraRgnSubtract(copy, hole);
        for (int boundary = TOP; split && boundary <= END; boundary += END - TOP) {
            sraRegion *strip = sraRgnCreateRect(X, Y + boundary + (dy < 0 ? dy : 0),
                                               X + WIDTH, Y + boundary + (dy > 0 ? dy : 0));
            sraRgnSubtract(copy, strip);
            sraRgnDestroy(strip);
        }
        if (columns) {
            // The viewer must read every source before a preceding
            // rectangle can overwrite it. Verify the actual RFB order.
            assert(client->ublen == 0);
            assert(rfbSendCopyRegion(client, client->copyRegion, 0, dy));
            assert(client->ublen == 4 * 16);
            sraRegion *written = sraRgnCreate();
            for (int k = 0; k < 4; ++k) {
                uint16_t rect[8];
                memcpy(rect, client->updateBuf + k * 16, sizeof(rect));
                int x = ntohs(rect[0]), y = ntohs(rect[1]), w = ntohs(rect[2]), h = ntohs(rect[3]);
                assert(ntohs(rect[6]) == x && ntohs(rect[7]) == y - dy);
                sraRegion *src = sraRgnCreateRect(x, y - dy, x + w, y - dy + h);
                sraRgnAnd(src, written);
                assert(sraRgnEmpty(src));
                sraRgnDestroy(src);
                sraRegion *dst = sraRgnCreateRect(x, y, x + w, y + h);
                sraRgnOr(written, dst);
                sraRgnDestroy(dst);
            }
            check_region(written, copy);
            sraRgnDestroy(written);
            client->ublen = 0;
        }
        check_region(client->copyRegion, copy);
        sraRegion *damage = sraRgnCreateRect(X, Y, X + WIDTH, Y + HEIGHT);
        sraRgnSubtract(damage, copy);
        // The strips at both edges must not invalidate copied columns.
        check_damage_and_clear(client, damage);
        sraRgnDestroy(damage);
        sraRgnDestroy(hole);
        sraRgnDestroy(copy);
    }
    sraRgnMakeEmpty(client->copyRegion);
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

// A tile at the top or bottom has only one full-width neighbour.
// Verify both scroll directions, the source gap and the fallback for
// wide or disjoint changes. Every changed pixel must still be sent.
static void check_grid_edge(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { WIDTH = 888, HEIGHT = 604, EDGE = 190, LEFT = 448, RIGHT = 664 };
    static uint32_t frame[HEIGHT][WIDTH];
    const int steps[] = {-49, -48, -12, -2, 2, 12, 48, 49};
    for (size_t i = 0; i < sizeof(steps)/sizeof(*steps); ++i)
    for (int first = 0; first <= 1; ++first)
    for (int edge = 0; edge < 3; ++edge) {
        int l = LEFT + (edge == 1), r = RIGHT - (edge == 1);
        int wide = edge == 2;
        int dy = steps[i];
        int start = dy > 0 ? dy : 0, stop = dy < 0 ? HEIGHT + dy : HEIGHT;
        int a = first ? start : stop - EDGE, b = first ? start + EDGE : stop;
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                backing[Y + y][X + x] = y * WIDTH + x;
        for (int y = 0; y < HEIGHT; ++y) {
            for (int x = 0; x < WIDTH; ++x) {
                int tile = y >= a && y < b && ((x >= l && x < r) || (wide && x == 4));
                frame[y][x] = y < start || y >= stop || tile ? UINT32_MAX : backing[Y + y - dy][X + x];
            }
        }
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, PARTIAL_FRAME);
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y + y][X], sizeof(frame[y])));
        assert(client->copyDY == dy);
        sraRegion *copy = sraRgnCreateRect(X, Y + (first ? b : start), X + WIDTH, Y + (first ? stop : a));
        if (!wide && abs(dy) <= 48) {
            int lo = Y + a + (first ? 0 : abs(dy)), hi = Y + b - (first ? abs(dy) : 0);
            sraRegion *sides = sraRgnCreateRect(X, lo, X + WIDTH, hi);
            sraRegion *hole = sraRgnCreateRect(X + l, lo, X + r, hi);
            sraRgnSubtract(sides, hole);
            sraRgnOr(copy, sides);
            sraRgnDestroy(hole);
            sraRgnDestroy(sides);
        }
        check_region(client->copyRegion, copy);
        sraRegion *damage = sraRgnCreateRect(X, Y, X + WIDTH, Y + HEIGHT);
        sraRgnSubtract(damage, copy);
        check_damage_and_clear(client, damage);
        sraRgnDestroy(damage);
        sraRgnDestroy(copy);
    }
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
}

// A delayed frame can combine six or more 48-row steps. Exercise both
// directions, the limit, and the lossless fallback beyond it.
static void check_grid_jump(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { WIDTH = 870, HEIGHT = 632 };
    static uint32_t frame[HEIGHT][WIDTH];
    const int steps[] = {-385, -384, -288, -257, 257, 288, 384, 385};
    for (size_t i = 0; i < sizeof(steps)/sizeof(*steps); ++i) {
        int dy = steps[i];
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        for (int y = 0; y < HEIGHT; ++y)
            for (int x = 0; x < WIDTH; ++x)
                backing[Y+y][X+x] = y * WIDTH + x;
        for (int y = 0; y < HEIGHT; ++y) {
            int src = y - dy;
            if (src < 0 || src >= HEIGHT) memset(frame[y], 0xff, sizeof(frame[y]));
            else memcpy(frame[y], &backing[Y+src][X], sizeof(frame[y]));
        }
        refresh(screen, (const char *)frame, WIDTH, HEIGHT, X, Y, PARTIAL_FRAME);
        for (int y = 0; y < HEIGHT; ++y)
            assert(!memcmp(frame[y], &backing[Y+y][X], sizeof(frame[y])));
        sraRegion *copy = sraRgnCreate();
        if (abs(dy) <= 384) {
            assert(client->copyDY == dy);
            sraRegion *rows = sraRgnCreateRect(X, Y + (dy > 0 ? dy : 0),
                                                X + WIDTH, Y + HEIGHT + (dy < 0 ? dy : 0));
            sraRgnOr(copy, rows);
            sraRgnDestroy(rows);
        }
        check_region(client->copyRegion, copy);
        sraRegion *damage = sraRgnCreateRect(X, Y, X + WIDTH, Y + HEIGHT);
        sraRgnSubtract(damage, copy);
        check_damage_and_clear(client, damage);
        sraRgnDestroy(damage);
        sraRgnDestroy(copy);
    }
    sraRgnMakeEmpty(client->copyRegion);
}

static void check_sparse_grid(rfbScreenInfoPtr screen, rfbClientPtr client) {
    static uint32_t frame[832][W];
    frame[7][4] = 1;
    frame[24][4] = 2;
    for (int wait = 0; wait <= 1; ++wait) {
        memset(backing, 0, sizeof(backing));
        awaiting_pull = wait;
        refresh(screen, (const char *)frame, W, 832, X, Y, 1);
        awaiting_pull = 0;
        sraRegion *bounds = sraRgnCreateRect(X + 4, Y + 7, X + 5, Y + (wait ? 8 : 25));
        if (wait) {
            sraRegion *second = sraRgnCreateRect(X + 4, Y + 24, X + 5, Y + 25);
            sraRgnOr(bounds, second);
            sraRgnDestroy(second);
        }
        check_damage_and_clear(client, bounds);
        sraRgnDestroy(bounds);
        for (int row = 0; row < 832; ++row)
            assert(!memcmp(frame[row], &backing[Y + row][X], sizeof(frame[row])));
    }
}

// Opaque artwork can move farther than half a viewport between updates.
// The surrounding material changes independently, even within one tile.
static void check_grid_scroll(rfbScreenInfoPtr screen, rfbClientPtr client) {
    enum { HEIGHT = 832 };
    static uint32_t frame[HEIGHT][W];
    const struct { int dy, waiting, copy; } cases[] = {
        {448, 1, 1}, {-448, 1, 1}, {65, 1, 0}, {-65, 1, 0},
        {32, 1, 0}, {-32, 1, 0}, {448, 0, 0},
        {416, 1, 1}, {480, 1, 0},
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(*cases); ++i) {
        int dy = cases[i].dy;
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        for (int y = 0; y < ROWS; ++y)
            for (int x = 0; x < PITCH; ++x)
                backing[y][x] = y * PITCH + x;
        // Force all sampled spans into one bucket while retaining distinct
        // interiors. In the last case, duplicate every valid source too.
        if (dy == 416 || dy == 480) {
            for (int y = 0; y < HEIGHT; ++y)
                for (int col = 8; col + 8 <= W; col += 37)
                    backing[Y + y][X + col] = backing[Y + y][X + col + 7] = 0;
            if (dy == 480)
                memcpy(backing[Y + 160], backing[Y + 32], 96 * sizeof(backing[0]));
        }
        memcpy(expected, backing, sizeof(backing));
        int top = dy > 0 ? 512 : 64;
        for (int y = 0; y < HEIGHT; ++y) {
            for (int x = 0; x < W; ++x) {
                int icon = y >= top && y < top + 96 &&
                           ((x >= 80 && x < 176) || (x >= 368 && x < 464));
                uint32_t value = backing[Y + y - (icon ? dy : 0)][X + x];
                if (!icon || (x == 80 && y == top)) value ^= 0xff000000;
                frame[y][x] = expected[Y + y][X + x] = value;
            }
        }
        awaiting_pull = cases[i].waiting;
        refresh(screen, (const char *)frame, W, HEIGHT, X, Y, 1);
        awaiting_pull = 0;
        assert(!memcmp(expected, backing, sizeof(backing)));
        if (!cases[i].copy) {
            // Small displacements and pipelined frames use ordinary damage.
            assert(sraRgnEmpty(client->copyRegion));
            sraRegion *full = sraRgnCreateRect(X, Y, X + W, Y + HEIGHT);
            check_damage_and_clear(client, full);
            sraRgnDestroy(full);
            continue;
        }
        assert(client->copyDY == dy);
        sraRegion *icons = sraRgnCreateRect(X + 80, Y + top, X + 176, Y + top + 96);
        sraRegion *other = sraRgnCreateRect(X + 368, Y + top, X + 464, Y + top + 96);
        sraRegion *edge = sraRgnCreateRect(X + 80, Y + top, X + 88, Y + top + 16);
        sraRgnOr(icons, other);
        sraRgnSubtract(icons, edge);
        check_region(client->copyRegion, icons);
        sraRegion *rest = sraRgnCreateRect(X, Y, X + W, Y + HEIGHT);
        sraRgnSubtract(rest, icons);
        check_damage_and_clear(client, rest);
        sraRgnDestroy(icons);
        sraRgnDestroy(other);
        sraRgnDestroy(edge);
        sraRgnDestroy(rest);
    }
}

// Marks in separate 32-row bands should merge only for medium Tight JPEG updates.
static void check_tight_bands(rfbScreenInfoPtr screen, rfbClientPtr client) {
    static uint32_t frame[385][512];
    const int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    frame[2][5] = 1;
    frame[95][8] = 2;
    frame[96][16] = 3;
    const int heights[] = {256, 257, 316, 384, 385};
    for (int mode = 0; mode < 3; ++mode) {
        client->preferredEncoding = mode == 2 ? rfbEncodingRaw : rfbEncodingTight;
        client->tightQualityLevel = mode == 1 ? -1 : 7;
        for (size_t i = 0; i < sizeof(heights)/sizeof(*heights); ++i) {
            int height = heights[i];
            memset(backing, 0, sizeof(backing));
            refresh(screen, (const char *)frame, 512, height, X, Y, 1);
            for (int row = 0; row < height; ++row)
                assert(!memcmp(frame[row], &backing[Y + row][X], sizeof(frame[row])));
            sraRegion *bounds;
            if (mode == 0 && height > 256 && height <= 384) {
                bounds = sraRgnCreateRect(X + 5, Y + 2, X + 9, Y + 96);
            } else {
                bounds = sraRgnCreateRect(X + 5, Y + 2, X + 6, Y + 3);
                sraRegion *other = sraRgnCreateRect(X + 8, Y + 95, X + 9, Y + 96);
                sraRgnOr(bounds, other);
                sraRgnDestroy(other);
            }
            // Row 96 starts a fresh band in every encoding.
            sraRegion *next = sraRgnCreateRect(X + 16, Y + 96, X + 17, Y + 97);
            sraRgnOr(bounds, next);
            sraRgnDestroy(next);
            check_damage_and_clear(client, bounds);
            sraRgnDestroy(bounds);
        }
    }
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_dock_bands(rfbScreenInfoPtr screen, rfbClientPtr client) {
    const int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    uint32_t pixels[144][128] = {0};
    pixels[3][1] = pixels[119][5] = pixels[132][2] = pixels[30][90] = 1;
    for (int mode = 0; mode < 4; ++mode) {
        int y = ROWS - (mode == 1 ? 225 : 224);
        client->preferredEncoding = mode == 2 ? rfbEncodingRaw : rfbEncodingTight;
        client->tightQualityLevel = mode == 3 ? -1 : 6;
        memset(backing, 0, sizeof(backing));
        refresh(screen, (const char *)pixels, 128, 144, X, y, 1);
        for (int row = 0; row < 144; ++row)
            assert(!memcmp(pixels[row], &backing[y + row][X], sizeof(pixels[row])));
        sraRegion *damage = sraRgnCreateRect(X+1, y+3, X+(mode ? 2 : 6), y+(mode ? 4 : 133));
        sraRegion *lower = sraRgnCreateRect(X+5, y+119, X+6, y+120);
        sraRegion *next = sraRgnCreateRect(X+2, y+132, X+3, y+133);
        sraRegion *far = sraRgnCreateRect(X+90, y+30, X+91, y+31);
        if (mode) {
            sraRgnOr(damage, lower);
            sraRgnOr(damage, next);
        }
        sraRgnOr(damage, far);
        check_damage_and_clear(client, damage);
        sraRgnDestroy(damage);
        sraRgnDestroy(lower);
        sraRgnDestroy(next);
        sraRgnDestroy(far);
    }
    // A label and icon overlap horizontally but have different widths.
    // Keep the unchanged corners out of the preview.
    static uint32_t label[140][192];
    label[11][80] = label[43][119] = label[60][0] = label[122][191] = 1;
    for (int i = 81; i < 119; ++i) label[12][i] = 1;
    for (int i = 1; i < 191; ++i) label[61][i] = 1;
    int old_width = screen->width;
    screen->width = 1280;
    client->tightQualityLevel = 6;
    memset(backing, 0, sizeof(backing));
    refresh(screen, (const char *)label, 192, 140, X, ROWS-140, PARTIAL_FRAME);
    sraRegion *hint = sraRgnCreateRect(X+80, ROWS-129, X+120, ROWS-96);
    sraRegion *icons = sraRgnCreateRect(X, ROWS-80, X+192, ROWS-17);
    sraRgnOr(hint, icons);
    check_damage_and_clear(client, hint);
    sraRgnDestroy(icons);
    sraRgnDestroy(hint);
    screen->width = old_width;
    // A simultaneous panel change makes the lower band full width.
    // Keep two icons separate, but combine the rows of each icon.
    static uint32_t band[160][PITCH];
    band[3][1] = band[119][5] = band[159][2] = band[30][25] = 1;
    client->preferredEncoding = rfbEncodingTight;
    for (int level = 4; level <= 6; level += 2) {
        client->tightQualityLevel = level;
        int y = ROWS - 160;
        memset(backing, 0, sizeof(backing));
        refresh(screen, (const char *)band, PITCH, 160, 0, y, FRAME_BAND);
        assert(!memcmp(band, backing[y], sizeof(band)));
        sraRegion *damage = sraRgnCreateRect(1, y+3, 6, y+160);
        sraRegion *neighbor = sraRgnCreateRect(25, y+30, 26, y+31);
        sraRgnOr(damage, neighbor);
        check_damage_and_clear(client, damage);
        sraRgnDestroy(neighbor);
        sraRgnDestroy(damage);
    }
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_scroll_refinement(rfbClientPtr client, int scroll_level) {
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    sraRegion *first = sraRgnCreateRect(8, 8, 250, 60);
    sraRegion *second = sraRgnCreateRect(12, 80, 380, 125);
    sraRgnOr(client->modifiedRegion, first);
    client->tightQualityLevel = 7;
    track_scroll_damage(client);
    assert(!refine);
    client->tightQualityLevel = scroll_level;
    sraRgnOr(client->modifiedRegion, second);
    track_scroll_damage(client);
    check_region(refine, client->modifiedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    client->tightQualityLevel = -1;
    refine_after_scroll(client);
    sraRegion *expected = sraRgnCreateRgn(first);
    sraRgnOr(expected, second);
    check_damage_and_clear(client, expected);
    // Standard mode also needs to replace temporary low-quality pixels.
    client->tightQualityLevel = scroll_level;
    sraRgnOr(client->modifiedRegion, expected);
    track_scroll_damage(client);
    sraRgnMakeEmpty(client->modifiedRegion);
    client->tightQualityLevel = 7;
    refine_after_scroll(client);
    assert(!refine);
    check_damage_and_clear(client, expected);
    client->tightQualityLevel = scroll_level;
    int limit = client->screen->maxRectsPerUpdate;
    client->screen->maxRectsPerUpdate = 1;
    sraRgnOr(client->modifiedRegion, expected);
    track_scroll_damage(client);
    sraRegion *bounds = sraRgnBBox(expected);
    check_region(refine, bounds);
    sraRgnDestroy(bounds);
    sraRgnDestroy(expected);
    client->screen->maxRectsPerUpdate = limit;
    clear_refinement();
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->modifiedRegion, first);
    track_scroll_damage(client);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->copyRegion, second);
    track_scroll_damage(client);
    sraRgnMakeEmpty(client->copyRegion);
    refine_after_scroll(client);
    assert(refine && sraRgnEmpty(client->modifiedRegion));
    client->tightQualityLevel = -1;
    refine_after_scroll(client);
    assert(!refine);
    sraRgnOr(first, second);
    check_damage_and_clear(client, first);
    refine_after_scroll(client);
    assert(sraRgnEmpty(client->modifiedRegion));
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
    sraRgnDestroy(first);
    sraRgnDestroy(second);
}

static void check_distant_refinement(rfbClientPtr client, int limit) {
    int previous_limit = client->screen->maxRectsPerUpdate;
    client->screen->maxRectsPerUpdate = limit;
    int quality = client->tightQualityLevel, encoding = client->preferredEncoding;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = 4;
    // A panel redraw followed by many independent Dock icon updates.
    sraRegion *panel = sraRgnCreateRect(24, 4, 1240, 96);
    sraRgnOr(client->modifiedRegion, panel);
    // Separate changes can also arrive in a single update below the
    // encoder's rectangle limit. Do not inflate these into a full frame.
    for (int i = 0; i < 8; ++i) {
        sraRegion *icon = sraRgnCreateRect(i*8, ROWS-160, i*8+6, ROWS-16);
        sraRgnOr(client->modifiedRegion, icon);
        sraRgnDestroy(icon);
    }
    track_scroll_damage(client);
    check_region(refine, client->modifiedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    for (int i = 8; i < limit; ++i) {
        sraRegion *icon = sraRgnCreateRect(i*8, ROWS-160, i*8+6, ROWS-16);
        sraRgnOr(client->modifiedRegion, icon);
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnDestroy(icon);
    }
    client->tightQualityLevel = -1;
    refine_after_scroll(client);
    sraRegion *dock = sraRgnCreateRect(0, ROWS-160, (limit-1)*8+6, ROWS-16);
    sraRgnOr(panel, dock);
    check_damage_and_clear(client, panel);
    sraRgnDestroy(panel);
    sraRgnDestroy(dock);
    client->screen->maxRectsPerUpdate = previous_limit;
    client->tightQualityLevel = quality;
    client->preferredEncoding = encoding;
}

static void check_panel_and_scroll(rfbClientPtr client) {
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    int limit = client->screen->maxRectsPerUpdate;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = 1;
    sraRegion *panel = sraRgnCreateRect(2100, 16, 2208, 40);
    sraRegion *edge = sraRgnCreateRect(592, 370, 1944, 490);
    sraRegion *copy = sraRgnCreateRect(592, 490, 1944, 990);
    sraRgnOr(client->modifiedRegion, panel);
    sraRgnOr(client->modifiedRegion, edge);
    sraRgnOr(client->copyRegion, copy);
    sraRgnOr(edge, copy);
    sraRgnOr(edge, panel);
    for (int cap = 2; cap <= 3; ++cap) {
        client->screen->maxRectsPerUpdate = cap;
        track_scroll_damage(client);
        sraRegion *wanted = cap == 2 ? sraRgnBBox(edge) : sraRgnCreateRgn(edge);
        check_region(refine, wanted);
        clear_refinement();
        sraRgnDestroy(wanted);
    }
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnMakeEmpty(client->copyRegion);
    // At quality 3 a fragmented pane may update without a CopyRect.
    client->tightQualityLevel = 3;
    sraRgnOr(client->modifiedRegion, panel);
    for (int i = 0; i < 13; ++i) {
        sraRegion *band = sraRgnCreateRect(592, 370+i*46, 1944, 414+i*46);
        sraRgnOr(client->modifiedRegion, band);
        sraRgnDestroy(band);
    }
    assert(sraRgnCountRects(client->modifiedRegion) == 14);
    for (int cap = 13; cap <= 14; ++cap) {
        client->screen->maxRectsPerUpdate = cap;
        track_scroll_damage(client);
        sraRegion *wanted = cap == 13 ? sraRgnBBox(client->modifiedRegion) :
                                       sraRgnCreateRgn(client->modifiedRegion);
        check_region(refine, wanted);
        clear_refinement();
        sraRgnDestroy(wanted);
    }
    // The same panel tick can coincide with a mixed HD scroll.
    // Count both inputs, including a copy adjacent to the final band.
    sraRegion *tail = sraRgnCreateRect(592, 966, 1944, 990);
    sraRegion *whole = sraRgnCreateRect(0, 0, client->screen->width, client->screen->height);
    sraRgnOr(client->copyRegion, tail);
    sraRgnOr(tail, client->modifiedRegion);
    assert(sraRgnCountRects(tail) == 14);
    // Repeat the panel tick on both constrained links. A full pull
    // can preserve the pieces up to the encoder limit. Partial pulls
    // and lower limits must keep the whole bounding rectangle.
    const int qualities[] = {0, 1, 3};
    for (size_t i = 0; i < sizeof(qualities)/sizeof(*qualities); ++i) {
        client->tightQualityLevel = qualities[i];
        for (int cap = 14; cap <= 16; ++cap) {
            client->screen->maxRectsPerUpdate = cap;
            sraRgnOr(client->requestedRegion, cap == 16 ? panel : whole);
            track_scroll_damage(client);
            sraRegion *wanted = cap == 15 ? sraRgnCreateRgn(tail) : sraRgnBBox(tail);
            check_region(refine, wanted);
            clear_refinement();
            sraRgnDestroy(wanted);
            sraRgnMakeEmpty(client->requestedRegion);
        }
    }
    // Two disjoint slices can split the copy even when the original
    // regions fit the limit. Keep the conservative repaint in that case.
    client->screen->maxRectsPerUpdate = 15;
    sraRegion *left = sraRgnCreateRect(592, 0, 724, 1024);
    sraRegion *right = sraRgnCreateRect(1612, 0, 1944, 1024);
    sraRgnOr(client->requestedRegion, left);
    sraRgnOr(client->requestedRegion, right);
    track_scroll_damage(client);
    sraRegion *bounds = sraRgnBBox(tail);
    check_region(refine, bounds);
    clear_refinement();
    sraRgnDestroy(bounds);
    sraRgnDestroy(left);
    sraRgnDestroy(right);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnDestroy(tail);
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);

    // Keep the measured 1534x784 copy, 1528x192 exposure and 16x23
    // panel tick, translating them to the fixture's 2240x1024 desktop.
    int dy = client->copyDY;
    sraRegion *tick = sraRgnCreateRect(2194, 0, 2210, 23);
    sraRegion *single = sraRgnCreateRect(2194, 0, 2195, 1);
    sraRegion *slices = sraRgnCreateRect(0, 0, 128, ROWS);
    sraRegion *other = sraRgnCreateRect(800, 0, 928, ROWS);
    sraRgnOr(slices, other);
    const struct { int quality, shift, cap; sraRegion *pull; int sparse; } cases[] = {
        {6, 192, 3, whole, 1}, {6, -192, 3, whole, 1},
        {6, 192, 2, whole, 0}, {6, 192, 3, slices, 0},
        {6, 192, 3, single, 0}, {4, 192, 3, whole, 0},
    };
    for (size_t i = 0; i < sizeof(cases)/sizeof(*cases); ++i) {
        client->tightQualityLevel = cases[i].quality;
        client->copyDY = cases[i].shift;
        client->screen->maxRectsPerUpdate = cases[i].cap;
        int start = client->copyDY > 0 ? 240 : 48;
        int exposed = client->copyDY > 0 ? 48 : 832;
        sraRegion *pane = sraRgnCreateRect(0, start, 1534, start + 784);
        sraRegion *fresh = sraRgnCreateRect(0, exposed, 1528, exposed + 192);
        sraRgnOr(client->modifiedRegion, tick);
        sraRgnOr(client->modifiedRegion, fresh);
        sraRgnOr(client->copyRegion, pane);
        sraRgnOr(client->requestedRegion, cases[i].pull);
        sraRgnOr(pane, client->modifiedRegion);
        assert(region_pixels(pane) == 1496400);
        sraRegion *target = cases[i].sparse ? sraRgnCreateRgn(pane) : sraRgnBBox(pane);
        track_scroll_damage(client);
        check_region(refine, target);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->requestedRegion);
        client->tightQualityLevel = -1;
        refine_after_scroll(client);
        assert(!refine);
        check_damage_and_clear(client, target);
        sraRgnDestroy(target);
        sraRgnDestroy(fresh);
        sraRgnDestroy(pane);
    }
    // A compact pane and a panel update can arrive at quality 6
    // before continuous scrolling changes the preview setting. A 48 px
    // step leaves a copy just below the HD refinement threshold.
    sraRegion *small = sraRgnCreateRect(162, 410, 1032, 1010);
    sraRegion *top_edge = sraRgnCreateRect(162, 362, 1032, 410);
    sraRgnOr(client->copyRegion, small);
    sraRgnOr(client->modifiedRegion, top_edge);
    sraRgnOr(client->modifiedRegion, tick);
    sraRgnOr(small, client->modifiedRegion);
    sraRgnOr(client->requestedRegion, whole);
    client->tightQualityLevel = 6;
    client->copyDY = 48;
    client->screen->maxRectsPerUpdate = 3;
    track_scroll_damage(client);
    assert(!hd_grid_copy);
    check_region(refine, small);
    clear_refinement();
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnDestroy(top_edge);
    sraRgnDestroy(small);

    // A single wheel update can include a disjoint Dock repaint. The
    // gap is less than half of the damage but costs over 256K pixels.
    sraRegion *band = sraRgnCreateRect(400, 0, 2090, 620);
    sraRegion *exposed = sraRgnCreateRect(400, 620, 2090, 720);
    sraRegion *dock = sraRgnCreateRect(720, 914, 1230, 1000);
    const struct { int cap; sraRegion *pull; int sparse; } gaps[] = {
        {3, whole, 1}, {2, whole, 0}, {3, slices, 0}
    };
    for (size_t i = 0; i < sizeof(gaps)/sizeof(*gaps); ++i) {
        client->screen->maxRectsPerUpdate = gaps[i].cap;
        client->tightQualityLevel = 3;
        client->copyDY = -100;
        sraRgnOr(client->copyRegion, band);
        sraRgnOr(client->modifiedRegion, exposed);
        sraRgnOr(client->modifiedRegion, dock);
        sraRgnOr(client->requestedRegion, gaps[i].pull);
        sraRegion *dirty = sraRgnCreateRgn(band);
        sraRgnOr(dirty, client->modifiedRegion);
        sraRegion *box = sraRgnBBox(dirty);
        assert(region_pixels(box) - region_pixels(dirty) >= 256 * 1024);
        assert(region_pixels(box) < region_pixels(dirty) * 3 / 2);
        track_scroll_damage(client);
        check_region(refine, gaps[i].sparse ? dirty : box);
        clear_refinement();
        sraRgnDestroy(dirty);
        sraRgnDestroy(box);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->requestedRegion);
    }
    sraRgnDestroy(dock);
    sraRgnDestroy(exposed);
    sraRgnDestroy(band);
    client->copyDY = dy;
    sraRgnDestroy(tick);
    sraRgnDestroy(single);
    sraRgnDestroy(slices);
    sraRgnDestroy(other);
    sraRgnDestroy(whole);
    sraRgnDestroy(copy);
    sraRgnDestroy(edge);
    sraRgnDestroy(panel);
    client->screen->maxRectsPerUpdate = limit;
    client->tightQualityLevel = quality;
    client->preferredEncoding = encoding;
}

static void check_partial_lossless_pull(rfbClientPtr client) {
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = -1;
    assert(!refine && sraRgnEmpty(client->requestedRegion));
    refine = sraRgnCreateRect(0, 0, 320, 120);
    sraRegion *request = sraRgnCreateRect(0, 0, 240, 120);
    sraRegion *dirty = sraRgnCreateRect(0, 0, 320, 80);
    sraRegion *copy = sraRgnCreateRect(24, 16, 160, 48);
    sraRegion *expected = sraRgnCreateRgn(refine);
    sraRgnOr(client->requestedRegion, request);
    sraRgnOr(client->modifiedRegion, dirty);
    sraRgnOr(client->copyRegion, copy);
    sraRgnAnd(dirty, request);
    sraRgnSubtract(expected, dirty);
    sraRgnOr(expected, copy);
    track_scroll_damage(client);
    check_region(refine, expected);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnMakeEmpty(client->copyRegion);
    refine_after_scroll(client);
    check_damage_and_clear(client, expected);
    assert(!refine);
    refine = sraRgnCreateRgn(request);
    sraRgnOr(client->requestedRegion, request);
    sraRgnOr(client->modifiedRegion, request);
    track_scroll_damage(client);
    assert(!refine);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnDestroy(request);
    sraRgnDestroy(dirty);
    sraRgnDestroy(copy);
    sraRgnDestroy(expected);
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_focus_refinement(rfbClientPtr client, int menu) {
    int width = client->screen->width, encoding = client->preferredEncoding;
    int quality = client->tightQualityLevel, dy = client->copyDY;
    client->screen->width = 1280;
    client->preferredEncoding = rfbEncodingTight;
    client->copyDY = -12;
    sraRegion *full = sraRgnCreateRect(0, 0, 1280, 960);
    sraRegion *pane = menu ? sraRgnCreateRect(50, 70, 388, 352)
                           : sraRgnCreateRect(352, 96, 1248, 944);
    sraRegion *focus = menu ? sraRgnCreateRect(50, 62, 388, 360) : sraRgnCreateRgn(pane);
    sraRegion *edge = sraRgnCreateRect(50, 340, 388, 352);
    sraRegion *rest = sraRgnCreateRgn(full);
    sraRgnSubtract(rest, focus);
    for (int repeat = 0; repeat < 2; ++repeat) {
        client->tightQualityLevel = menu ? 4 : 6;
        sraRgnOr(client->modifiedRegion, full);
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnOr(client->copyRegion, pane);
        if (menu) {
            sraRgnSubtract(client->copyRegion, edge);
            sraRgnOr(client->modifiedRegion, edge);
        }
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        client->tightQualityLevel = -1;
        refine_after_scroll(client);
        refine_after_scroll(client);
        assert(awaiting_refinement);
        check_region(refine, rest);
        check_damage_and_clear(client, focus);
        if (repeat) {
            client->tightQualityLevel = menu ? 4 : 6;
            sraRgnOr(client->modifiedRegion, pane);
        }
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->modifiedRegion);
        client->tightQualityLevel = -1;
        if (!repeat) {
            assert(background_due);
            background_due = INT64_MAX;
            refine_after_scroll(client);
            assert(sraRgnEmpty(client->modifiedRegion));
            background_due = 1;
        }
        refine_after_scroll(client);
        if (repeat) {
            sraRegion *remaining = sraRgnCreateRgn(rest);
            sraRgnOr(remaining, pane);
            check_damage_and_clear(client, remaining);
            sraRgnDestroy(remaining);
        } else {
            sraRegion *sent = sraRgnCreate();
            size_t pixels = 0;
            int pulls = 0;
            for (;;) {
                assert(!sraRgnEmpty(client->modifiedRegion));
                pixels += region_pixels(client->modifiedRegion);
                sraRgnOr(sent, client->modifiedRegion);
                ++pulls;
                if (!refine) break;
                assert(awaiting_refinement && pulls < 4);
                track_scroll_damage(client);
                sraRgnMakeEmpty(client->modifiedRegion);
                assert(background_due);
                background_due = 1;
                refine_after_scroll(client);
            }
            sraRgnMakeEmpty(client->modifiedRegion);
            assert(pulls > 1 && pixels == region_pixels(rest));
            check_region(sent, rest);
            sraRgnDestroy(sent);
        }
        assert(!refine && !scroll_focus && !awaiting_refinement && !next_band && !background_due);
    }
    if (menu) {
        // The background alone falls between the menu and pane thresholds.
        sraRegion *small = sraRgnCreateRect(0, 70, 640, 352);
        refine = sraRgnCreateRgn(small);
        client->tightQualityLevel = 4;
        sraRgnOr(client->copyRegion, pane);
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->copyRegion);
        client->tightQualityLevel = -1;
        refine_after_scroll(client);
        assert(awaiting_refinement);
        check_damage_and_clear(client, pane);
        sraRgnSubtract(small, pane);
        check_region(refine, small);
        clear_refinement();
        sraRgnDestroy(small);
    }
    sraRgnDestroy(rest);
    sraRgnDestroy(edge);
    sraRgnDestroy(focus);
    sraRgnDestroy(pane);
    sraRgnDestroy(full);
    client->screen->width = width;
    client->copyDY = dy;
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_column_refinement(rfbClientPtr client) {
    int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    sraRegion *pane = sraRgnCreateRect(64, 8, 2080, 968);
    sraRegion *photo = sraRgnCreateRect(128, 8, 384, 968);
    sraRegion *text = sraRgnCreateRgn(pane);
    sraRgnSubtract(text, photo);
    memset(backing, 0, sizeof(backing));
    for (int y = 8; y < 968; ++y)
        for (int x = 128; x < 384; ++x) backing[y][x] = x;
    for (int level = webp_enabled ? 3 : 1; level <= 3; level += 2) {
        client->tightQualityLevel = level;
        sraRgnOr(client->modifiedRegion, pane);
        track_scroll_damage(client);
        sraRgnMakeEmpty(client->modifiedRegion);
        client->tightQualityLevel = -1;
        refine_after_scroll(client);
        if (webp_enabled) {
            assert(text_pending && text_job.running && dense_pending && dense.running);
            check_region(text_pending, text);
            check_region(refine, pane);
            assert(sraRgnEmpty(client->modifiedRegion));
            assert(!pthread_join(text_job.thread, NULL));
            assert(!pthread_join(dense.thread, NULL));
            text_job.running = dense.running = 0;
            clear_refinement();
            discard_text();
            discard_dense();
            assert(!medium_scroll);
        } else if (level == 1) {
            check_damage_and_clear(client, text);
            assert(awaiting_refinement);
            check_region(refine, photo);
            track_scroll_damage(client);
            assert(background_due);
            background_due = 1;
            refine_after_scroll(client);
            check_damage_and_clear(client, photo);
        } else check_damage_and_clear(client, pane);
        assert(!refine && !background_due && !awaiting_refinement);
    }
    sraRgnDestroy(pane);
    sraRgnDestroy(photo);
    sraRgnDestroy(text);
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_text_snapshot(rfbClientPtr client) {
    sraRegion *pane = sraRgnCreateRect(128, 8, 1840, 968);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    memset(backing, 0, sizeof(backing));
    assert(!start_text(client->screen, pane));
    dense_pending = 1;
    assert(start_text(client->screen, pane));
    text_pending = pane;
    assert(!pthread_join(text_job.thread, NULL));
    text_job.running = 0;
    assert(text_job.count == 4);
    sraRegion *partial = sraRgnCreateRect(128, 8, 1840, 967);
    sraRgnOr(client->requestedRegion, partial);
    sraRgnDestroy(partial);
    assert(!send_text(client));
    sraRgnOr(client->requestedRegion, pane);
    backing[967][1839] ^= 1;
    assert(!send_text(client));
    backing[967][1839] ^= 1;
    assert(send_text(client) && sraRgnEmpty(client->requestedRegion));
    clear_refinement();
    discard_text();
    assert(!text_job.count && !text_pending);
    // A new gesture must invalidate both encodes without losing damage.
    pane = sraRgnCreateRect(128, 8, 1840, 968);
    refine = sraRgnCreateRgn(pane);
    dense_pending = 1;
    assert(start_text(client->screen, pane));
    text_pending = pane;
    forget_focus();
    assert(!text_pending && region_pixels(refine) == 1712*960);
    assert(!pthread_join(text_job.thread, NULL));
    text_job.running = 0;
    discard_text();
    clear_refinement();
}

static void *hold_grid_worker(void *lock) {
    assert(!pthread_mutex_lock(lock));
    assert(!pthread_mutex_unlock(lock));
    return NULL;
}

static void check_grid_snapshot(rfbClientPtr client) {
    int quality = client->tightQualityLevel;
    client->tightQualityLevel = -1;
    // Exercise both the smaller focused grid and an HD grid copy.
    for (int variant = 0; variant < 4; ++variant) {
        int hd = variant >= 2, stale = variant % 2;
        int right = hd ? 1400 : 888;
        hd_grid_copy = hd;
        refine = sraRgnCreateRect(32, 8, right, 640);
        if (!hd) scroll_focus = sraRgnCreateRgn(refine);
        sraRgnOr(client->requestedRegion, refine);
        refine_after_scroll(client);
        assert(text_pending && text_job.running && text_job.count == 16 && !dense_pending);
        backing[639][right-1] ^= stale;
        assert(!pthread_join(text_job.thread, NULL));
        text_job.running = 0;
        background_due = 0;
        refine_after_scroll(client);
        assert(!refine && !text_pending && !scroll_focus && !hd_grid_copy);
        if (stale) {
            assert(region_pixels(client->modifiedRegion) == (size_t)(right-32)*632);
            backing[639][right-1] ^= 1;
            sraRgnMakeEmpty(client->modifiedRegion);
            sraRgnMakeEmpty(client->requestedRegion);
        } else {
            assert(sraRgnEmpty(client->requestedRegion) && sraRgnEmpty(client->modifiedRegion));
        }
        discard_text();
    }
    // Only a full smaller desktop gets the longer encoding window.
    rfbScreenInfoPtr s = client->screen;
    int width = s->width, height = s->height;
    s->width = 1280;
    s->height = 960;
    for (int shrink = 0; shrink <= 1; ++shrink) {
        shrink_pending = shrink;
        refine = sraRgnCreateRect(0, 0, s->width, s->height);
        sraRgnOr(client->requestedRegion, refine);
        refine_after_scroll(client);
        if (shrink) {
            assert(text_pending && text_job.running && text_job.budget_ms == 400);
            assert(!pthread_join(text_job.thread, NULL));
            text_job.running = 0;
            background_due = 0;
            refine_after_scroll(client);
            assert(sraRgnEmpty(client->requestedRegion) && sraRgnEmpty(client->modifiedRegion));
            discard_text();
        } else {
            assert(!text_pending && region_pixels(client->modifiedRegion) == 1280*960);
            sraRgnMakeEmpty(client->modifiedRegion);
            sraRgnMakeEmpty(client->requestedRegion);
        }
        assert(!refine && !shrink_pending);
    }
    s->width = width;
    s->height = height;
    // An overloaded encoder must not consume the next pull or block
    // the capture thread. Hold a worker past a synthetic deadline.
    pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    assert(!pthread_mutex_lock(&lock));
    refine = sraRgnCreateRect(32, 8, 888, 640);
    text_pending = sraRgnCreateRgn(refine);
    sraRgnOr(client->requestedRegion, refine);
    text_job.running = text_job.budget_ms = 1;
    text_job.deadline = monotonic_ms() - 1;
    assert(!pthread_create(&text_job.thread, NULL, hold_grid_worker, &lock));
    refine_after_scroll(client);
    assert(!refine && !text_pending && region_pixels(client->modifiedRegion) == 856*632);
    assert(!sraRgnEmpty(client->requestedRegion));
    assert(!pthread_mutex_unlock(&lock));
    assert(!pthread_join(text_job.thread, NULL));
    assert(!pthread_mutex_destroy(&lock));
    text_job.running = 0;
    discard_text();
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnMakeEmpty(client->requestedRegion);

    // A new JPEG gesture cancels the snapshot even before its first
    // CopyRect. Keep the entire old region for the next refinement.
    refine = sraRgnCreateRect(32, 8, 888, 640);
    scroll_focus = sraRgnCreateRgn(refine);
    refine_after_scroll(client);
    assert(text_pending && text_job.running);
    client->tightQualityLevel = 6;
    int encoding = client->preferredEncoding;
    client->preferredEncoding = rfbEncodingTight;
    track_scroll_damage(client);
    assert(!text_pending && region_pixels(refine) == 856*632);
    assert(!pthread_join(text_job.thread, NULL));
    text_job.running = 0;
    discard_text();
    clear_refinement();
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_dense_snapshot(rfbClientPtr client, int peer) {
    if (!encode_rgb || !free_webp) return; // Optional system library.
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->requestedRegion);
    refine = sraRgnCreateRect(32, 8, 128, 72);
    start_dense(client->screen);
    assert(!dense_pending);
    assert(enable_webp(client, NULL, LUMA_WEBP));
    clear_refinement();
    check_column_refinement(client);
    check_text_snapshot(client);
    check_grid_snapshot(client);
    refine = sraRgnCreateRect(32, 8, 128, 72);
    start_dense(client->screen);
    assert(dense_pending && dense.running);
    // The worker must only read its snapshot, and never restore stale pixels.
    backing[8][32] ^= 1;
    assert(!pthread_join(dense.thread, NULL));
    dense.running = 0;
    assert(dense.length > 25 && !memcmp(dense.data, "RIFF", 4));
    sraRgnOr(client->requestedRegion, refine);
    assert(send_dense(client) < 0);
    backing[8][32] ^= 1;
    sraRgnMakeEmpty(client->requestedRegion);
    assert(!send_dense(client));
    sraRgnOr(client->requestedRegion, refine);
    uint8_t packet[4096];
    while (recv(peer, packet, sizeof(packet), MSG_DONTWAIT) > 0) {}
    assert(dense.length + 20 < sizeof(packet));
    for (int pass = 0; pass < 4; ++pass) {
        // Legacy, cache fill, identical reference, changed cached bytes.
        if (pass == 1) assert(enable_webp(client, NULL, LUMA_DENSE));
        if (pass == 3) last_dense[24] ^= 1;
        assert(send_dense(client) > 0 && sraRgnEmpty(client->requestedRegion));
        size_t len = pass == 2 ? 0 : dense.length;
        assert(recv(peer, packet, sizeof(packet), MSG_DONTWAIT) == (ssize_t)(20 + len));
        uint32_t fields[2];
        memcpy(fields, packet + 12, sizeof(fields));
        assert(ntohl(fields[0]) == (pass ? LUMA_DENSE : LUMA_WEBP));
        assert(ntohl(fields[1]) == len && !memcmp(packet + 20, dense.data, len));
        sraRgnOr(client->requestedRegion, refine);
    }
    int quality = client->tightQualityLevel;
    client->tightQualityLevel = -1;
    backing[8][32] ^= 1;
    refine_after_scroll(client);
    assert(dense_pending && dense.running && dense_retried);
    assert(!pthread_join(dense.thread, NULL));
    dense.running = 0;
    backing[8][32] ^= 1;
    background_due = 1;
    refine_after_scroll(client);
    assert(!dense_pending && !refine && !sraRgnEmpty(client->modifiedRegion));
    // A copy during the first encode expands the damage to a whole pane.
    sraRgnMakeEmpty(client->modifiedRegion);
    memset(backing, 0, sizeof(backing));
    for (int y = 8; y < 968; ++y)
        for (int x = 128; x < 384; ++x) backing[y][x] = x;
    refine = sraRgnCreateRect(128, 8, 384, 968);
    start_dense(client->screen);
    assert(dense.running && !pthread_join(dense.thread, NULL));
    dense.running = 0;
    sraRegion *pane = sraRgnCreateRect(64, 8, 2080, 968);
    sraRgnOr(refine, pane);
    sraRgnOr(client->requestedRegion, pane);
    refine_after_scroll(client);
    assert(dense.running && dense_retried && awaiting_refinement);
    assert(!pthread_join(dense.thread, NULL));
    dense.running = 0;
    sraRgnMakeEmpty(client->modifiedRegion);
    track_scroll_damage(client);
    sraRgnOr(refine, pane);
    background_due = 1;
    refine_after_scroll(client);
    assert(!dense_pending && !refine && !dense.running);
    check_damage_and_clear(client, pane);
    sraRgnDestroy(pane);
    client->tightQualityLevel = quality;
    clear_refinement();
    discard_dense();
    assert(!dense_pending && !dense.pixels);
    disconnected(client);
    assert(!webp_enabled && !dense_cache_enabled && !last_dense && !last_dense_length);
}

static void check_strip(rfbClientPtr client, int level) {
    int quality = client->tightQualityLevel;
    sraRegion *full = sraRgnCreateRect(0, 0, PITCH, ROWS);
    sraRegion *icon = sraRgnCreateRect(10, ROWS-100, 110, ROWS);
    clear_strip();
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->requestedRegion, full);
    client->tightQualityLevel = level;
    save_strip(client);
    assert(!strip.pixels);
    assert(enable_strip(client, NULL, LUMA_SWEEP));
    assert(strip.sweep && !strip.enabled);
    assert(enable_strip(client, NULL, LUMA_STRIP));
    assert(strip.sweep && strip.enabled);
    assert(!enable_strip(client, NULL, 0));
    assert(!strip.enabled && !strip.sweep);
    assert(enable_strip(client, NULL, LUMA_STRIP));
    assert(!strip.sweep);
    strip.lossy = 1;
    save_strip(client);
    assert(!strip.pixels);
    int encoding = client->preferredEncoding;
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = -1;
    sraRgnOr(client->modifiedRegion, icon);
    track_scroll_damage(client);
    assert(strip.lossy);
    sraRgnOr(client->modifiedRegion, full);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnOr(client->requestedRegion, icon);
    track_scroll_damage(client);
    assert(strip.lossy);
    sraRgnOr(client->requestedRegion, full);
    track_scroll_damage(client);
    assert(!strip.lossy);
    sraRgnMakeEmpty(client->modifiedRegion);
    // Full-width lossless bands can recover the cache after a compressed
    // startup. A gap, failed write, copy or another JPEG invalidates credit.
    sraRegion *first_half = sraRgnCreateRect(0, ROWS-STRIP_ROWS, PITCH, ROWS-120);
    sraRegion *last_half = sraRgnCreateRect(0, ROWS-120, PITCH, ROWS);
    sraRegion *gap = sraRgnCreateRect(0, ROWS-119, PITCH, ROWS);
    invalidate_unsaved_strip();
    sraRgnOr(client->modifiedRegion, first_half);
    track_strip_repaint(client);
    assert(strip.lossy && strip.recovered == STRIP_ROWS-120);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->modifiedRegion, gap);
    track_strip_repaint(client);
    assert(strip.lossy && strip.recovered == STRIP_ROWS-120);
    finish_delivery(client, 0);
    assert(strip.lossy && !strip.recovered);
    sraRgnOr(client->modifiedRegion, first_half);
    track_strip_repaint(client);
    assert(strip.recovered == STRIP_ROWS-120);
    sraRgnOr(client->copyRegion, icon);
    track_strip_repaint(client);
    assert(strip.lossy && !strip.recovered);
    sraRgnMakeEmpty(client->copyRegion);
    track_strip_repaint(client);
    client->tightQualityLevel = level;
    track_strip_repaint(client);
    assert(strip.lossy && !strip.recovered);
    client->tightQualityLevel = -1;
    track_strip_repaint(client);
    assert(strip.lossy && strip.recovered == STRIP_ROWS-120);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->modifiedRegion, last_half);
    track_strip_repaint(client);
    assert(!strip.lossy && !strip.recovered);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnDestroy(first_half);
    sraRgnDestroy(last_half);
    sraRgnDestroy(gap);
    client->preferredEncoding = encoding;
    client->tightQualityLevel = level;
    sraRgnOr(client->modifiedRegion, icon);
    save_strip(client);
    assert(!strip.pixels);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRegion *panel = sraRgnCreateRect(0, 0, 64, 48);
    sraRgnOr(client->modifiedRegion, panel);
    sraRgnDestroy(panel);
    track_scroll_damage(client);
    assert(strip.pixels && !strip.staged && !strip.lossy);
    clear_refinement();
    sraRgnMakeEmpty(client->modifiedRegion);
    // Only the departing edge is reusable. The first changed pixel
    // on either boundary row must remain in the normal Tight update.
    client->preferredEncoding = rfbEncodingTight;
    client->tightQualityLevel = level;
    sraRegion *pair = sraRgnCreateRect(0, ROWS-128, 256, ROWS);
    // All-clean frames must still complete the normal update. A dirty
    // pixel at each outer edge also rules out a contiguous edge restore.
    sraRgnOr(client->modifiedRegion, pair);
    restore_sweep_edge(client);
    check_region(client->modifiedRegion, pair);
    backing[ROWS-1][0] ^= 1;
    backing[ROWS-128][255] ^= 1;
    restore_sweep_edge(client);
    check_region(client->modifiedRegion, pair);
    backing[ROWS-1][0] ^= 1;
    backing[ROWS-128][255] ^= 1;
    sraRgnMakeEmpty(client->modifiedRegion);
    for (int side = 0; side < 2; ++side) {
        int x = side ? 127 : 128;
        int y = side ? ROWS-1 : ROWS-128;
        backing[y][x] ^= 1;
        sraRgnOr(client->modifiedRegion, pair);
        sraRgnOr(client->copyRegion, icon);
        restore_sweep_edge(client);
        check_region(client->modifiedRegion, pair);
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->requestedRegion);
        sraRgnOr(client->requestedRegion, icon);
        restore_sweep_edge(client);
        check_region(client->modifiedRegion, pair);
        sraRgnOr(client->requestedRegion, full);
        restore_sweep_edge(client);
        sraRegion *kept = sraRgnCreateRect(side ? 0 : 128, ROWS-128, side ? 128 : 256, ROWS);
        check_region(client->modifiedRegion, level == 4 ? kept : pair);
        if (level == 6) {
            assert(enable_strip(client, NULL, LUMA_SWEEP));
            restore_sweep_edge(client);
            check_region(client->modifiedRegion, pair);
            refine = sraRgnCreateRgn(pair);
            restore_sweep_edge(client);
            check_region(client->modifiedRegion, kept);
            clear_refinement();
            strip.sweep = 0;
        }
        sraRgnDestroy(kept);
        sraRgnMakeEmpty(client->modifiedRegion);
        backing[y][x] ^= 1;
    }
    sraRgnDestroy(pair);
    client->preferredEncoding = encoding;
    client->tightQualityLevel = -1;
    // A changed pixel at each end of a center band must prevent cache
    // reuse there. Reuse the matching spans on both sides, never the panel.
    refine = sraRgnCreateRect(0, ROWS-160, 1000, ROWS);
    sraRegion *header = sraRgnCreateRect(0, 10, 1000, 30);
    sraRgnOr(refine, header);
    sraRegion *original = sraRgnCreateRgn(refine);
    backing[ROWS-1][500] ^= 1;
    backing[ROWS-160][550] ^= 1;
    sraRgnMakeEmpty(client->requestedRegion);
    refine_after_scroll(client);
    assert(refine && sraRgnEmpty(client->modifiedRegion));
    check_region(refine, original);
    sraRgnOr(client->requestedRegion, icon);
    assert(restore_hover(client));
    check_region(refine, original);
    sraRgnOr(client->requestedRegion, full);
    sraRgnOr(client->copyRegion, icon);
    assert(restore_hover(client));
    check_region(refine, original);
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnOr(client->modifiedRegion, icon);
    assert(restore_hover(client));
    check_region(client->modifiedRegion, icon);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRegion *middle = sraRgnCreateRect(500, ROWS-160, 551, ROWS);
    sraRgnOr(middle, header);
    check_region(refine, middle);
    assert(!sraRgnEmpty(client->requestedRegion));
    clear_refinement();
    backing[ROWS-1][500] ^= 1;
    backing[ROWS-160][550] ^= 1;
    refine = sraRgnCreateRect(0, ROWS-160, 1000, ROWS);
    refine_after_scroll(client);
    assert(!refine && sraRgnEmpty(client->requestedRegion) && sraRgnEmpty(client->modifiedRegion));
    sraRgnOr(client->requestedRegion, full);
    refine = sraRgnCreateRect(0, ROWS-160, 1000, ROWS);
    sraRgnOr(client->modifiedRegion, header);
    refine_after_scroll(client);
    assert(!refine && !sraRgnEmpty(client->requestedRegion));
    check_damage_and_clear(client, header);
    // Five single-pixel changes split six clean icons into separate runs.
    refine = sraRgnCreateRect(0, ROWS-128, 768, ROWS);
    sraRegion *seams = sraRgnCreate();
    for (int x = 128; x < 768; x += 128) {
        backing[ROWS-1][x] ^= 1;
        sraRegion *column = sraRgnCreateRect(x, ROWS-128, x+1, ROWS);
        sraRgnOr(seams, column);
        sraRgnDestroy(column);
    }
    assert(restore_hover(client));
    check_region(refine, seams);
    assert(!sraRgnEmpty(client->requestedRegion));
    for (int x = 128; x < 768; x += 128) backing[ROWS-1][x] ^= 1;
    clear_refinement();
    sraRgnDestroy(seams);
    // A short reversal leaves one small unchanged icon and one changed.
    refine = sraRgnCreateRect(400, ROWS-128, 656, ROWS);
    for (int x = 528; x < 656; ++x) backing[ROWS-1][x] ^= 1;
    sraRegion *changed_icon = sraRgnCreateRect(528, ROWS-128, 656, ROWS);
    assert(restore_hover(client));
    check_region(refine, changed_icon);
    assert(!sraRgnEmpty(client->requestedRegion));
    for (int x = 528; x < 656; ++x) backing[ROWS-1][x] ^= 1;
    refine_after_scroll(client);
    assert(!refine && sraRgnEmpty(client->requestedRegion) && sraRgnEmpty(client->modifiedRegion));
    sraRgnDestroy(changed_icon);
    if (encode_rgb && free_webp) {
        assert(enable_webp(client, NULL, LUMA_WEBP));
        sraRgnOr(client->requestedRegion, full);
        int right = level == 6 ? 960 : 640;
        refine = sraRgnCreateRect(0, ROWS-160, right, ROWS);
        // A narrow hint above a fragmented icon must not fill both
        // corners of a wide bounding box.
        if (level == 6) {
            sraRegion *hint = sraRgnCreateRect(400, ROWS-240, 560, ROWS-200);
            sraRgnOr(refine, hint);
            sraRgnDestroy(hint);
        }
        // Level 6 also leaves 40 single-pixel holes. The WebP snapshot
        // may fill them, but a stale fallback must retain exact damage.
        if (level == 6) {
            for (int y = ROWS-159; y < ROWS-1; y += 4) {
                sraRegion *hole = sraRgnCreateRect(400, y, 401, y+1);
                sraRgnSubtract(refine, hole);
                sraRgnDestroy(hole);
            }
            assert(sraRgnCountRects(refine) > 32);
        }
        for (int x = 320; x < right; ++x) backing[ROWS-1][x] ^= 1;
        refine_after_scroll(client);
        size_t icon_pixels = (right - 320) * 160 + (level == 6 ? 160 * 40 : 0);
        assert(text_pending && text_job.running);
        assert(text_job.budget_ms == (level == 6 ? 90 : 60));
        if (level == 4) assert(text_job.count == 5);
        sraRegion *snapshot = sraRgnCreateRect(320, ROWS-160, right, ROWS);
        if (level == 6) {
            sraRegion *hint = sraRgnCreateRect(400, ROWS-240, 560, ROWS-200);
            sraRgnOr(snapshot, hint);
            sraRgnDestroy(hint);
        }
        check_region(text_pending, snapshot);
        sraRgnDestroy(snapshot);
        assert(region_pixels(text_pending) == icon_pixels);
        assert(!pthread_join(text_job.thread, NULL));
        text_job.running = 0;
        sraRegion *needed = sraRgnCreateRgn(refine);
        assert(region_pixels(needed) == icon_pixels - (level == 6 ? 40 : 0));
        // A later icon change must invalidate the entire queued snapshot.
        for (int x = 320; x < right; ++x) backing[ROWS-1][x] ^= 1;
        background_due = 0;
        refine_after_scroll(client);
        assert(!refine);
        check_region(client->modifiedRegion, needed);
        sraRgnDestroy(needed);
        sraRgnMakeEmpty(client->modifiedRegion);
        discard_text();
        assert(!enable_webp(client, NULL, 0));
    }
    sraRgnOr(client->requestedRegion, full);
    sraRgnDestroy(middle);
    sraRgnDestroy(original);
    sraRgnDestroy(header);
    // Exit can remove a tooltip and restore the icon at the same time.
    // Keep the request alive for the hint, including a changed pixel
    // inside the saved strip and a hint above the snapshot boundary.
    for (int height = 200; height <= 260; height += 60) {
        sraRegion *hint = sraRgnCreateRect(20, ROWS-height, 80, ROWS-height+12);
        sraRgnOr(client->modifiedRegion, hint);
        sraRgnOr(client->modifiedRegion, icon);
        backing[ROWS-height+11][25] ^= 1;
        strip.pending = 1;
        restore_strip(client);
        assert(!strip.pending && !sraRgnEmpty(client->requestedRegion));
        check_region(client->modifiedRegion, hint);
        assert(strip.rect.y1 == (height == 200 ? ROWS-188 : ROWS-240));
        assert(strip.rect.y2 == ROWS);
        backing[ROWS-height+11][25] ^= 1;
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnDestroy(hint);
    }
    strip.pending = 1;
    sraRgnOr(client->modifiedRegion, full);
    restore_strip(client);
    assert(!strip.pending && !sraRgnEmpty(client->modifiedRegion));
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnOr(client->modifiedRegion, icon);
    backing[ROWS-1][109] ^= 1;
    strip.pending = 1;
    restore_strip(client);
    assert(!strip.pending && !sraRgnEmpty(client->modifiedRegion));
    backing[ROWS-1][109] ^= 1;
    // A second capture can add a disjoint icon before the pull arrives.
    // Never overwrite unrelated pixels between the two icons.
    sraRegion *other = sraRgnCreateRect(160, ROWS-120, 200, ROWS-20);
    sraRgnOr(client->modifiedRegion, other);
    sraRgnDestroy(other);
    backing[ROWS-50][130] ^= 1;
    strip.pending = 1;
    restore_strip(client);
    assert(!strip.pending && !sraRgnEmpty(client->modifiedRegion));
    backing[ROWS-50][130] ^= 1;
    sraRgnMakeEmpty(client->requestedRegion);
    strip.pending = 1;
    restore_strip(client);
    assert(strip.pending);
    sraRgnOr(client->requestedRegion, full);
    restore_strip(client);
    assert(!strip.pending && sraRgnEmpty(client->modifiedRegion) && sraRgnEmpty(client->requestedRegion));
    assert(strip.rect.x1 == 10 && strip.rect.x2 == 200);
    assert(strip.rect.y1 == ROWS-120 && strip.rect.y2 == ROWS);
    clear_strip();

    // A late pull must save the pre-hover image before any JPEG damage.
    assert(enable_strip(client, NULL, LUMA_STRIP));
    client->tightQualityLevel = level;
    save_strip(client);
    assert(strip.staged && strip.pixels);
    backing[ROWS-1][109] ^= 1;
    sraRgnOr(client->modifiedRegion, icon);
    sraRgnOr(client->requestedRegion, full);
    track_scroll_damage(client);
    assert(!strip.staged && strip.pixels && !strip.lossy);
    assert(memcmp(strip.pixels, &backing[ROWS-STRIP_ROWS], STRIP_ROWS*sizeof(backing[0])));
    backing[ROWS-1][109] ^= 1;
    clear_refinement();
    clear_strip();
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    assert(enable_strip(client, NULL, LUMA_STRIP));
    save_strip(client);
    assert(strip.staged);
    sraRgnOr(client->requestedRegion, icon);
    sraRgnOr(client->modifiedRegion, icon);
    track_scroll_damage(client);
    assert(!strip.staged && !strip.pixels && strip.lossy);
    clear_refinement();
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    clear_strip();
    client->tightQualityLevel = quality;
    sraRgnDestroy(icon);
    sraRgnDestroy(full);
}

// A pane one row above the grid limit groups sparse changes into one
// preview band. A lossless repaint must retain the narrow damage bounds.
static void check_pane_threshold(rfbScreenInfoPtr screen, rfbClientPtr client) {
    static uint32_t frame[769][1024];
    const int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    frame[2][3] = frame[90][3] = 1;
    for (int height = 768; height <= 769; ++height) {
        for (int preview = 0; preview <= 1; ++preview) {
            memset(backing, 0, sizeof(backing));
            client->tightQualityLevel = preview ? 3 : -1;
            refresh(screen, (const char *)frame, 1024, height, X, Y, 1);
            sraRegion *bounds = sraRgnCreateRect(X + 3, Y + 2, X + 4, Y + 91);
            if (!preview || height == 768) {
                sraRegion *gap = sraRgnCreateRect(X + 3, Y + 3, X + 4, Y + 90);
                sraRgnSubtract(bounds, gap);
                sraRgnDestroy(gap);
            }
            check_region(client->modifiedRegion, bounds);
            sraRgnMakeEmpty(client->modifiedRegion);
            sraRgnDestroy(bounds);
        }
    }
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_compact_text(rfbScreenInfoPtr screen, rfbClientPtr client) {
    static uint32_t frame[282][338];
    const int encoding = client->preferredEncoding, quality = client->tightQualityLevel;
    client->preferredEncoding = rfbEncodingTight;
    frame[2][3] = frame[50][3] = 1;
    for (int level = -1; level <= 7; ++level) {
        memset(backing, 0, sizeof(backing));
        client->tightQualityLevel = level;
        refresh(screen, (const char *)frame, 338, 282, X, Y, 1);
        sraRegion *bounds = sraRgnCreateRect(X + 3, Y + 2, X + 4, Y + 51);
        if (level != 7) {
            sraRegion *gap = sraRgnCreateRect(X + 3, Y + 3, X + 4, Y + 50);
            sraRgnSubtract(bounds, gap);
            sraRgnDestroy(gap);
        }
        check_damage_and_clear(client, bounds);
        sraRgnDestroy(bounds);
    }
    client->preferredEncoding = encoding;
    client->tightQualityLevel = quality;
}

static void check_flat_strips(rfbClientPtr client) {
    int encoding = client->preferredEncoding, level = client->tightQualityLevel;
    int quality = client->turboQualityLevel;
    int compression = client->tightCompressLevel;
    client->preferredEncoding = rfbEncodingTight;
    client->format = client->screen->serverFormat;
    assert(rfbSetTranslateFunction(client));
    client->turboQualityLevel = 79;
    client->tightQualityLevel = 6;
    client->copyDY = -12;
    sraRegion *body = sraRgnCreateRect(0, 0, 1600, 500);
    sraRegion *edge = sraRgnCreateRect(0, 500, 800, 512);
    memset(backing, 0, sizeof(backing));
    sraRgnOr(client->modifiedRegion, edge);
    assert(!flat_scroll_strips(client));
    sraRgnOr(client->copyRegion, edge);
    assert(!flat_scroll_strips(client));
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnOr(client->copyRegion, body);
    // Exercise the real Tight encoder, which can lower the compression
    // level when JPEG is disabled. Preserve each incoming setting.
    for (int setting = 1; setting <= 3; ++setting) {
        for (int success = 0; success <= 1; ++success) {
            client->tightCompressLevel = setting;
            track_scroll_damage(client);
            assert(client->turboQualityLevel == -1 && refine);
            assert(rfbSendRectEncodingTight(client, 0, 500, 800, 12));
            assert(client->ublen > 0);
            client->ublen = 0;
            finish_delivery(client, success);
            assert(client->turboQualityLevel == 79 && saved_jpeg_quality == -1);
            assert(client->tightCompressLevel == setting);
        }
    }
    client->tightQualityLevel = 4;
    assert(!flat_scroll_strips(client));
    client->tightQualityLevel = 6;
    for (int y = 500; y < 512; ++y)
        for (int x = 0; x < 800; ++x) backing[y][x] = x;
    assert(!flat_scroll_strips(client));
    memset(backing, 0, sizeof(backing));
    sraRgnOr(client->modifiedRegion, body);
    assert(!flat_scroll_strips(client));
    clear_refinement();
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    // A standard menu copies the rows on both sides of a changed
    // selection. Keep normal quality for one band or high-detail content.
    client->tightQualityLevel = 7;
    client->tightCompressLevel = 1;
    sraRegion *upper = sraRgnCreateRect(0, 0, 338, 110);
    sraRegion *lower = sraRgnCreateRect(0, 174, 338, 282);
    sraRegion *selection = sraRgnCreateRect(0, 110, 338, 174);
    sraRgnOr(client->modifiedRegion, selection);
    sraRgnOr(client->copyRegion, upper);
    assert(!flat_scroll_strips(client));
    sraRgnOr(client->copyRegion, lower);
    for (int y = 110; y < 174; ++y)
        for (int x = 0; x < 338; ++x) backing[y][x] = x;
    assert(!flat_scroll_strips(client));
    memset(backing, 0, sizeof(backing));
    for (int success = 0; success <= 1; ++success) {
        track_scroll_damage(client);
        assert(!refine && client->turboQualityLevel == -1);
        assert(rfbSendRectEncodingTight(client, 0, 110, 338, 64));
        assert(client->ublen > 0);
        client->ublen = 0;
        finish_delivery(client, success);
        assert(client->turboQualityLevel == 79 && client->tightCompressLevel == 1);
    }
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    // A stalled viewer can leave the entire pending copy overwritten.
    // Partial coverage must not select the merged-text path.
    sraRgnOr(client->copyRegion, upper);
    sraRgnOr(client->copyRegion, lower);
    sraRgnOr(client->modifiedRegion, upper);
    sraRgnOr(client->modifiedRegion, selection);
    sraRegion *part = sraRgnCreateRect(0, 174, 338, 240);
    sraRgnOr(client->modifiedRegion, part);
    sraRgnDestroy(part);
    assert(!flat_scroll_strips(client));
    sraRgnOr(client->modifiedRegion, lower);
    track_scroll_damage(client);
    assert(!refine && client->turboQualityLevel == -1);
    finish_delivery(client, 1);
    assert(client->turboQualityLevel == 79);
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnDestroy(selection);
    sraRgnDestroy(lower);
    sraRgnDestroy(upper);
    sraRgnDestroy(body);
    sraRgnDestroy(edge);
    client->copyDY = 0;
    // A list hover splits the first copy into two bands. Only the
    // uncovered flat text qualifies, never a large merged repaint.
    for (int width = 640; width <= 641; ++width) {
        sraRegion *top = sraRgnCreateRect(0, 0, width, 256);
        sraRegion *bottom = sraRgnCreateRect(0, 300, width, 556);
        sraRegion *row = sraRgnCreateRect(0, 256, width, 300);
        sraRgnOr(client->modifiedRegion, row);
        client->copyDY = -12;
        sraRgnOr(client->copyRegion, top);
        assert(!flat_scroll_strips(client));
        sraRgnOr(client->copyRegion, bottom);
        assert(flat_scroll_strips(client) == (width == 640));
        sraRgnOr(client->modifiedRegion, top);
        assert(!flat_scroll_strips(client));
        sraRgnMakeEmpty(client->copyRegion);
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnDestroy(top);
        sraRgnDestroy(bottom);
        sraRgnDestroy(row);
    }
    client->copyDY = 0;
    // A flat popup in the upper half can arrive in a launch preview.
    // A photo, a wider combined repaint and the Dock keep their encoding.
    for (int popup_level = 4; popup_level <= 7; popup_level += 3) {
        client->tightQualityLevel = popup_level;
        sraRegion *popup = sraRgnCreateRect(8, 28, 430, 394);
        sraRgnOr(client->modifiedRegion, popup);
        track_scroll_damage(client);
        assert(!!refine == (popup_level == 4) && client->turboQualityLevel == -1);
        finish_delivery(client, 1);
        assert(client->turboQualityLevel == 79);
        clear_refinement();
        if (popup_level == 4) {
            sraRegion *half = sraRgnCreateRect(8, 28, 219, 394);
            sraRegion *rest = sraRgnCreateRect(219, 28, 430, 394);
            sraRgnOr(client->requestedRegion, half);
            track_scroll_damage(client);
            finish_delivery(client, 0);
            check_region(refine, popup);
            track_scroll_damage(client);
            finish_delivery(client, 1);
            check_region(refine, rest);
            sraRgnOr(client->requestedRegion, rest);
            track_scroll_damage(client);
            finish_delivery(client, 1);
            assert(!refine);
            sraRgnMakeEmpty(client->requestedRegion);
            sraRgnDestroy(half);
            sraRgnDestroy(rest);
        }
        sraRegion *far = sraRgnCreateRect(620, 28, 640, 48);
        sraRgnOr(client->modifiedRegion, far);
        assert(!flat_scroll_strips(client));
        sraRgnSubtract(client->modifiedRegion, far);
        for (int row = 28; row < 394; ++row)
            for (int col = 8; col < 430; ++col) backing[row][col] = col;
        assert(!flat_scroll_strips(client));
        memset(backing, 0, sizeof(backing));
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRegion *dock = sraRgnCreateRect(8, ROWS-100, 430, ROWS);
        sraRgnOr(client->modifiedRegion, dock);
        assert(!flat_scroll_strips(client));
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnDestroy(dock);
        sraRgnDestroy(far);
        sraRgnDestroy(popup);
    }
    client->tightCompressLevel = compression;
    client->turboQualityLevel = quality;
    client->tightQualityLevel = level;
    client->preferredEncoding = encoding;
}

static void check_fragmented_text(rfbClientPtr client) {
    int encoding = client->preferredEncoding, level = client->tightQualityLevel;
    int quality = client->turboQualityLevel;
    sraRegion *lines = sraRgnCreate();
    for (int i = 0; i < 300; ++i) {
        sraRegion *line = sraRgnCreateRect(100 + (i & 1), 2*i, 436, 2*i + 1);
        sraRgnOr(lines, line);
        sraRgnDestroy(line);
    }
    sraRegion *box = sraRgnBBox(lines);
    sraRegion *edge = sraRgnCreateRect(1800, 0, 1808, 600);
    sraRgnOr(client->modifiedRegion, lines);
    client->preferredEncoding = rfbEncodingRaw;
    assert(!compact_tight_damage(client));
    client->preferredEncoding = rfbEncodingTight;
    sraRgnOr(client->copyRegion, edge);
    assert(!compact_tight_damage(client));
    sraRgnMakeEmpty(client->copyRegion);
    sraRgnOr(client->modifiedRegion, edge);
    assert(!compact_tight_damage(client));
    sraRgnSubtract(client->modifiedRegion, edge);
    check_region(client->modifiedRegion, lines);
    client->tightQualityLevel = 6;
    client->turboQualityLevel = 79;
    track_scroll_damage(client);
    assert(client->turboQualityLevel == -1);
    assert(sraRgnCountRects(client->modifiedRegion) == 1);
    check_region(client->modifiedRegion, box);
    check_region(refine, box);
    finish_delivery(client, TRUE);
    assert(client->turboQualityLevel == 79);
    clear_refinement();
    sraRgnMakeEmpty(client->modifiedRegion);
    // A paste at the end extends the last line. Do not fill the entire
    // right side or drop any rows as the left column crosses band edges.
    sraRegion *column = sraRgnCreateRect(100, 0, 260, 600);
    sraRegion *last = sraRgnCreateRect(100, 568, 1100, 600);
    sraRgnOr(lines, column);
    sraRgnOr(lines, last);
    sraRgnOr(client->modifiedRegion, lines);
    assert(compact_tight_damage(client));
    sraRegion *missing = sraRgnCreateRgn(lines);
    sraRgnSubtract(missing, client->modifiedRegion);
    assert(sraRgnEmpty(missing));
    assert(sraRgnCountRects(client->modifiedRegion) <= 19);
    assert(region_pixels(client->modifiedRegion) <= 2 * region_pixels(lines));
    sraRgnDestroy(missing);
    sraRgnDestroy(column);
    sraRgnDestroy(last);
    sraRgnMakeEmpty(client->modifiedRegion);
    sraRgnDestroy(lines);
    sraRgnDestroy(box);
    sraRgnDestroy(edge);
    client->turboQualityLevel = quality;
    client->tightQualityLevel = level;
    client->preferredEncoding = encoding;
}

static void check_damage(rfbScreenInfoPtr screen) {
    int sockets[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0);
    rfbClientPtr client = rfbNewClient(screen, sockets[0]);
    assert(client);
    sraRgnMakeEmpty(client->modifiedRegion);
    check_flat_strips(client);
    check_fragmented_text(client);
    check_panel_and_scroll(client);
    check_partial_lossless_pull(client);
    check_distant_refinement(client, 50);
    check_distant_refinement(client, 128);
    check_scroll_refinement(client, 0);
    check_scroll_refinement(client, 1);
    check_scroll_refinement(client, 3);
    check_scroll_refinement(client, 4);
    check_scroll_refinement(client, 6);
    check_focus_refinement(client, 0);
    check_focus_refinement(client, 1);
    check_column_refinement(client);
    check_tight_bands(screen, client);
    check_dock_bands(screen, client);
    check_compact_text(screen, client);
    check_pane_threshold(screen, client);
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
    check_damage_and_clear(client, left);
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
        check_damage_and_clear(client, bounds);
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
    check_damage_and_clear(client, left);
    sraRgnDestroy(left);
    sraRgnDestroy(right);
    sraRgnDestroy(bottom);
    // A large update may contain a smaller scrolling pane. Test both sides
    // of the browser copy budget, including partial reuse without a sidebar.
    enum { LARGE = 960, WIDE = 2185 };
    static uint32_t shifted[LARGE * WIDE];
    const struct { int width, sidebar, waiting, rows; } panes[] = {
        {W, 0, 0, 819}, // floor(512 Ki / 640)
        {638, 0, 0, LARGE - 36}, // 589512 pixels fit the whole-scroll allowance
        {639, 0, 0, 820}, // 590436 pixels fall back to floor(512 Ki / 639)
        {638, 0, 1, LARGE - 36},
        {639, 0, 1, 820},
        {W, 128, 0, LARGE - 36},
        {824, 0, 0, LARGE - 36},
        {824, 0, 1, LARGE - 36},
        {1093, 0, 0, LARGE - 36},
        {2144, 352, 1, LARGE - 36},
        {WIDE - 1, 0, 0, LARGE - 36},
        {WIDE - 1, 0, 1, LARGE - 36},
        {WIDE, 0, 0, 0}, // above the 2 Mi-pixel search limit
        {WIDE, 0, 1, 0},
    };
    client->useCopyRect = TRUE;
    // A 2x browser damage rectangle includes a stationary 56-row header.
    // Only 109 rows of the 818-row viewport survive a 709-row jump.
    const int jumps[] = {-710, -709, 709, 710};
    for (size_t j = 0; j < sizeof(jumps) / sizeof(*jumps); ++j) {
        int dy = jumps[j];
        enum { PW = 1376, PH = 874, HEADER = 56 };
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
        for (int row = 0; row < PH; ++row)
            for (int col = 0; col < PW; ++col)
                backing[Y + row][X + col] = row * PW + col;
        memcpy(expected, backing, sizeof(backing));
        for (int row = 0; row < PH; ++row) {
            int src = row < HEADER ? row : row - dy;
            for (int col = 0; col < PW; ++col)
                shifted[row * PW + col] = expected[Y + row][X + col] =
                    row >= HEADER && (src < HEADER || src >= PH) ? UINT32_MAX : backing[Y + src][X + col];
        }
        refresh(screen, (const char *)shifted, PW, PH, X, Y, PARTIAL_FRAME);
        assert(!memcmp(expected, backing, sizeof(backing)));
        assert(region_pixels(client->copyRegion) == (abs(dy) == 709 ? PW * 109 : 0));
        if (abs(dy) == 709) assert(client->copyDY == dy);
    }
    for (size_t i = 0; i < sizeof(panes) / sizeof(*panes); ++i) {
        int width = panes[i].width, sidebar = panes[i].sidebar;
        awaiting_pull = panes[i].waiting;
        const int shifts[] = {-36, 36, -257, 257, -258, 258, -479, 479, -480, 480, -481, 481, -640, 640, -641, 641, -768, 768, -769, 769, -840, 840, -841, 841};
        const size_t count = (width == 2144 || width == 824) ? sizeof(shifts) / sizeof(*shifts) : 2;
        for (size_t j = 0; j < count; ++j) {
            int dy = shifts[j];
            int rows = j < 2 ? panes[i].rows : abs(dy) <= LARGE - LARGE / 8 ? LARGE - abs(dy) : 0;
            sraRgnMakeEmpty(client->modifiedRegion);
            sraRgnMakeEmpty(client->copyRegion);
            for (int row = 0; row < ROWS; ++row)
                for (int col = 0; col < PITCH; ++col)
                    backing[row][col] = row * PITCH + col;
            memcpy(expected, backing, sizeof(backing));
            for (int row = 0; row < LARGE; ++row) {
                int source = row - dy;
                for (int col = 0; col < width; ++col)
                    shifted[row * width + col] = expected[Y + row][X + col] =
                        col < sidebar ? backing[Y + row][X + col] :
                        source < 0 || source >= LARGE ? UINT32_MAX : backing[Y + source][X + col];
            }
            if (width == 2144 && abs(dy) <= 480) {
                // Level 1 remains pull-paced for both small and large
                // repaints. Levels 0 and 3 can prepare a bounded copy.
                int quality = client->tightQualityLevel;
                int constrained = abs(dy) == 258 || abs(dy) == 479;
                client->tightQualityLevel = constrained ? 1 : abs(dy) == 36 ? 0 : 3;
                check_probe_pacing(screen, client, shifted, width, LARGE, !constrained && abs(dy) < 480);
                client->tightQualityLevel = quality;
                awaiting_pull = panes[i].waiting;
            } else {
                refresh(screen, (const char *)shifted, width, LARGE, X, Y, 1);
            }
            assert(!memcmp(expected, backing, sizeof(backing)));
            if (rows) assert(client->copyDY == dy);
            int top = Y + (dy > 0 ? LARGE - rows : 0);
            sraRegion *copied = rows ? sraRgnCreateRect(X + sidebar, top, X + width, top + rows) : sraRgnCreate();
            check_region(client->copyRegion, copied);
            sraRegion *remaining = sraRgnCreateRect(X + sidebar, Y, X + width, Y + LARGE);
            sraRgnSubtract(remaining, client->copyRegion);
            check_damage_and_clear(client, remaining);
            sraRgnDestroy(remaining);
            sraRgnDestroy(copied);
        }
    }
    awaiting_pull = 0;
    check_split_scroll(screen, client, 1905, 982, 395, 587);
    check_split_scroll(screen, client, 1714, 806, 339, 467);
    check_split_scroll(screen, client, 1714, 806, 395, 411);
    check_split_scroll(screen, client, 888, 632, 222, 410);
    check_grid_header(screen, client);
    check_split_scroll(screen, client, 888, 632, 216, 430);
    check_split_scroll(screen, client, 892, 632, 313, 319);
    check_panel_scroll(screen, client, 0);
    check_panel_scroll(screen, client, 1);
    check_split_scroll(screen, client, 700, 554, 132, 307);
    check_split_scroll(screen, client, 338, 282, 110, 174);
    check_hd_bands(screen, client, 460, 1);
    check_hd_bands(screen, client, 460, 24);
    check_hd_bands(screen, client, 460, 0);
    check_hd_bands(screen, client, 230, 0);
    check_hd_bands(screen, client, 690, 0);
    check_tall_damage(screen, client);
    check_grid_edge(screen, client);
    check_grid_hover(screen, client, 0, 202);
    check_grid_hover(screen, client, 1, 202);
    check_grid_hover(screen, client, 1, 150);
    check_grid_hover(screen, client, 0, 72);
    check_grid_hover(screen, client, 1, 72);
    check_grid_hover(screen, client, 1, 60);
    check_grid_jump(screen, client);
    check_sparse_grid(screen, client);
    check_grid_scroll(screen, client);
    check_sidebar_controls(screen, client);
    check_scroll_edges(screen, client);
    check_sparse_pane(screen, client, 2);
    // A pending copy gets one bounded opportunity to service the viewer
    // before the next frame. The poll must leave all bytes for LibVNC.
    assert(!copy_request_ready(client, -1, POLLIN));
    assert(!copy_request_ready(client, sockets[0], 0));
    assert(send(sockets[1], "R", 1, 0) == 1);
    assert(copy_request_ready(client, sockets[0], 0));
    char byte;
    assert(recv(sockets[0], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'R');
    assert(copy_request_ready(client, sockets[0], POLLHUP));
    sraRgnMakeEmpty(client->copyRegion);
    assert(!copy_request_ready(client, sockets[0], POLLIN));
    // A deferred grid readback must resume exactly once, even if no
    // pixels changed and the viewer keeps its existing request open.
    int channel[2];
    assert(socketpair(AF_UNIX, SOCK_SEQPACKET, 0, channel) == 0);
    assert(!grid_update(0, 892 * 632) && grid_update(1, 892 * 632));
    assert(!grid_update(1, 512 * 1024) && !grid_update(1, 768 * 1024 + 1));
    assert(!pipeline_update(1, 100));
    assert(!pipeline_update(2, 300));
    assert(pipeline_update(3, 332));
    assert(pipeline_update(3, 427));
    assert(!pipeline_update(3, 428));
    assert(!pipeline_update(4, 700));
    assert(pipeline_update(5, 764) && fast_intervals == 1);
    assert(pipeline_update(6, 804) && fast_intervals == 2);
    assert(pipeline_update(6, 812) && fast_intervals == 2);
    assert(pipeline_update(7, 844) && fast_intervals == 3);
    assert(pipeline_update(8, 884) && fast_intervals == 3);
    sraRgnMakeEmpty(client->requestedRegion);
    awaiting_pull = 1;
    assert(!resume_capture(channel[0], client) && awaiting_pull);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    // A slow viewer can probe while the exporter waits for a full pull.
    sraRegion *pixel = sraRgnCreateRect(0, 0, 1, 1);
    sraRgnOr(client->requestedRegion, pixel);
    sraRgnDestroy(pixel);
    sraRegion *copy = sraRgnCreateRect(64, 64, 256, 128);
    sraRgnOr(client->copyRegion, copy);
    sraRgnDestroy(copy);
    assert(!resume_capture(channel[0], client) && awaiting_pull);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    sraRgnMakeEmpty(client->copyRegion);
    sraRegion *request = sraRgnCreateRect(0, 0, W, H);
    sraRgnOr(client->requestedRegion, request);
    sraRgnDestroy(request);
    assert(!resume_capture(channel[0], client) && !awaiting_pull);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
    assert(!resume_capture(channel[0], client));
    // A pending copy can outlast a request for a disjoint health pixel.
    // Resume immediately once the copy drains, even without a fresh pull.
    awaiting_copy = 1;
    sraRgnMakeEmpty(client->requestedRegion);
    sraRegion *pending = sraRgnCreateRect(64, 64, 256, 128);
    sraRgnOr(client->copyRegion, pending);
    sraRgnDestroy(pending);
    assert(!resume_capture(channel[0], client) && awaiting_copy);
    sraRegion *probe = sraRgnCreateRect(0, 0, 1, 1);
    sraRgnOr(client->requestedRegion, probe);
    sraRgnDestroy(probe);
    assert(!resume_capture(channel[0], client) && awaiting_copy);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    sraRgnMakeEmpty(client->requestedRegion);
    sraRgnMakeEmpty(client->copyRegion);
    assert(!resume_capture(channel[0], client) && !awaiting_copy);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) == 1 && byte == 'N');
    assert(!resume_capture(channel[0], client));
    awaiting_copy = 1;
    disconnected(client);
    assert(!awaiting_copy);
    awaiting_pull = 1;
    disconnected(client);
    assert(!pipeline_update(1, 900) && !fast_intervals);
    assert(!resume_capture(channel[0], client) && !awaiting_pull);
    assert(recv(channel[1], &byte, 1, MSG_DONTWAIT) < 0 && errno == EAGAIN);
    close(channel[0]);
    close(channel[1]);
    register_webp();
    check_strip(client, 4);
    check_strip(client, 6);
    check_dense_snapshot(client, sockets[1]);
    rfbCloseClient(client);
    rfbClientConnectionGone(client);
    close(sockets[1]);
}

// Exercise a real resize with an outstanding copy on the old bottom
// edge, then a live partial page, a pending peer and a complete discard.
static void check_framebuffer_trim(void) {
    int page = sysconf(_SC_PAGESIZE);
    assert(page > 0 && page % 1024 == 0 && 3 * page <= MAX_FRAME_BYTES);
    const int rows = page / 1024;
    int count = 1;
    char *args[] = {"trim-test", NULL};
    rfbScreenInfoPtr screen = rfbGetScreen(&count, args, 256, 3 * rows, 8, 3, 4);
    assert(screen);
    char *pixels = mmap(NULL, MAX_FRAME_BYTES, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(pixels != MAP_FAILED);
    screen->frameBuffer = pixels;
    rfbSetCursor(screen, NULL);
    int sockets[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, sockets));
    viewer = sockets[0];
    rfbClientPtr client = rfbNewClient(screen, viewer);
    assert(client);
    client->enableCursorShapeUpdates = TRUE;
    client->useCopyRect = client->useNewFBSize = TRUE;
    client->state = RFB_NORMAL;
    sraRgnMakeEmpty(client->modifiedRegion);
    rfbScheduleCopyRect(screen, 0, 2 * rows, 8, 3 * rows, 0, rows);
    assert(!sraRgnEmpty(client->copyRegion));

    size_t retained = 0;
    memset(pixels, 42, 3 * page);
    trim_framebuffer(screen, -1, &retained);
    assert(retained == (size_t)3 * page);
    char *source = malloc(2 * page);
    assert(source);
    memset(source, 43, 2 * page);
    refresh(screen, source, 256, 2 * rows, 0, 0, FULL_FRAME);
    assert(screen->frameBuffer == pixels && sraRgnEmpty(client->copyRegion));
    assert(region_pixels(client->modifiedRegion) == (size_t)256 * 2 * rows);
    trim_framebuffer(screen, -1, &retained);
    for (int i = 0; i < 3 * page; ++i) assert(pixels[i] == (i < 2 * page ? 43 : 0));
    refresh(screen, source, 260, rows, 0, 0, FULL_FRAME);
    trim_framebuffer(screen, -1, &retained);
    assert(pixels[page + 3] == 43);
    viewer = -1;
    trim_framebuffer(screen, -1, &retained);
    assert(pixels[page + 3] == 43);
    rfbCloseClient(client);
    rfbClientConnectionGone(client);
    close(sockets[1]);
    trim_framebuffer(screen, 7, &retained);
    assert(pixels[page + 3] == 43);
    trim_framebuffer(screen, -1, &retained);
    assert(!retained);
    for (int i = 0; i < 2 * page; ++i) assert(!pixels[i]);
    free(source);
    rfbScreenCleanup(screen);
    assert(!munmap(pixels, MAX_FRAME_BYTES));
}

int main(int argc, char **argv) {
    rfbScreenInfoPtr screen = rfbGetScreen(&argc, argv, PITCH, ROWS, 8, 3, 4);
    assert(screen);
    screen->frameBuffer = (char *)backing;
    check_framebuffer_trim();
    check_retired_pull(screen);
    if (argc == 2 && !strcmp(argv[1], "--bench-pane")) {
        int sockets[2];
        assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0);
        rfbClientPtr client = rfbNewClient(screen, sockets[0]);
        assert(client);
        client->useCopyRect = TRUE;
        check_sparse_pane(screen, client, 40);
        rfbCloseClient(client);
        rfbClientConnectionGone(client);
        close(sockets[1]);
        rfbScreenCleanup(screen);
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "--bench-art")) {
        // Feed a 2x launcher crop as raw RGBA. Model an exact translation
        // and a translucent redraw with no identical shifted pixels.
        enum { WIDTH = 892, HEIGHT = 632 };
        static uint32_t frame[HEIGHT][WIDTH];
        for (int y = 0; y < HEIGHT; ++y)
            assert(fread(backing[Y + y] + X, 4, WIDTH, stdin) == WIDTH);
        for (int redraw = 0; redraw <= 1; ++redraw) {
            for (int y = 0; y < HEIGHT; ++y)
                for (int x = 0; x < WIDTH; ++x)
                    frame[y][x] = backing[Y + (y + 24) % HEIGHT][X + x] ^ redraw;
            clock_t start = clock();
            for (int i = 0; i < 400; ++i)
                assert(!copy_grid(screen, (const char *)frame, X, Y, WIDTH, HEIGHT));
            printf("art redraw %d: %.1f us/frame\n", redraw,
                   (clock() - start) * 1e6 / CLOCKS_PER_SEC / 400);
        }
        rfbScreenCleanup(screen);
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "--bench-grid")) {
        static uint32_t frame[832][W];
        for (int y = 0; y < ROWS; ++y)
            for (int x = 0; x < PITCH; ++x)
                backing[y][x] = y * PITCH + x;
        // Neither a complete repaint nor a short scroll can use fragmented copies.
        for (int shift = 0; shift <= 64; shift += 64) {
            for (int y = 0; y < 832; ++y)
                for (int x = 0; x < W; ++x)
                    frame[y][x] = shift && y >= shift ? backing[Y + y - shift][X + x] : UINT32_MAX;
            clock_t start = clock();
            for (int i = 0; i < 400; ++i)
                assert(!copy_grid(screen, (const char *)frame, X, Y, W, 832));
            printf("grid shift %d: %.1f us/frame\n", shift,
                   (clock() - start) * 1e6 / CLOCKS_PER_SEC / 400);
        }
        rfbScreenCleanup(screen);
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "--bench")) {
        // Isolate the damage scan from transport and scroll matching.
        static uint32_t frames[2][576][1152];
        for (int span = 64; span <= 1152; span += 544) {
            memset(backing, 0, sizeof(backing));
            for (int y = 0; y < 576; ++y)
                for (int x = 0; x < span; ++x)
                    frames[1][y][x] = 1;
            clock_t start = clock();
            for (int i = 0; i < 400; ++i)
                refresh(screen, (const char *)frames[!(i & 1)], 1152, 576, X, Y, 1);
            printf("%d columns: %.1f us/frame\n", span,
                   (clock() - start) * 1e6 / CLOCKS_PER_SEC / 400);
            assert(!memcmp(backing, expected, sizeof(backing)));
        }
        rfbScreenCleanup(screen);
        return 0;
    }
    const int margins[] = {0, 1, 15, 32, 175, 176, 191, 192};
    for (size_t i = 0; i < sizeof(margins)/sizeof(*margins); ++i)
        for (size_t j = 0; j < sizeof(margins)/sizeof(*margins); ++j)
            for (int shift = -95; shift <= 95; shift += 19)
                if (shift) check(screen, shift, margins[i], margins[j]);
    check_run_margins(screen, 70);
    check_run_margins(screen, 100);
    check_run_margins(screen, 130);
    check_repeated_rows(screen, 155, 0, 583, 36);
    check_repeated_rows(screen, -2, 0, 583, 36);
    check_repeated_rows(screen, 2, 0, 583, 36);
    const int periods[] = {30, 34, 36, 38};
    for (size_t i = 0; i < sizeof(periods)/sizeof(*periods); ++i) {
        int period = periods[i];
        for (int phase = 0; phase < period; ++phase) {
            for (int dy = -period; dy <= period; dy += 2 * period) {
                check_repeated_rows(screen, dy, phase, 417, period);
                check_repeated_rows(screen, dy, phase, 557, period);
                check_repeated_rows(screen, dy, phase, 583, period);
            }
        }
    }
    check_probe_delivery(screen);
    check_damage(screen);
    rfbScreenCleanup(screen);
    puts("scroll copy margins and damage bounds passed");
}
