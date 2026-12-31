// Private view-only RFB exporter for Luma's surfaceless Wayland output.
// The authenticated gateway handles all input. No TCP or HTTP listener here.
#define _GNU_SOURCE
#include <rfb/rfb.h>
#include <rfb/rfbregion.h>
#include <endian.h>
#include <dlfcn.h>
#include <pthread.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

// A 1080-wide browser at 2x can damage over two million pixels per
// scroll. Bound the search and copy to the same viewport budget.
// Above the grid budget, coalesced wheel steps can cross most of a pane.
// Use the same boundary for matching, copying, JPEG bands and pull pacing.
enum { MAX_GRID_PIXELS = 768 * 1024, MAX_SCROLL_PIXELS = 2 * 1024 * 1024 };

enum { MAX_FRAME_WIDTH = 3200, MAX_FRAME_HEIGHT = 2400,
       MAX_FRAME_BYTES = MAX_FRAME_WIDTH * MAX_FRAME_HEIGHT * 4 };

static int viewer = -1;
static int negotiating_layout;
static int awaiting_pull = 0;
static int awaiting_copy = 0;
static int cancel_pull = 0;
static int pull_count, fast_intervals;
static int64_t last_pull_ms, pipeline_until_ms;

// Two closely spaced requests indicate that capture can overlap delivery.
// Expire the fast path when the viewer falls behind or becomes idle.
static int pipeline_update(int requests, int64_t now) {
    if (requests != pull_count) {
        if (pull_count && now - last_pull_ms <= 64) {
            if (fast_intervals < 3) ++fast_intervals;
            pipeline_until_ms = now + 96;
        } else {
            fast_intervals = 0;
        }
        pull_count = requests;
        last_pull_ms = now;
    }
    return now < pipeline_until_ms;
}

static int dock_quality(rfbClientPtr client) {
    return client->tightQualityLevel == 4 || client->tightQualityLevel == 6;
}

// The viewer negotiates quality 0, 1, 3, 4 or 6 during scrolls or Dock sweeps. Keep a bounded
// region of possible JPEG pixels, including destinations of later copies.
// Repaint it after SetEncodings returns to lossless, even on a static desktop.
static int scroll_quality(rfbClientPtr client) {
    return client->tightQualityLevel == 0 || client->tightQualityLevel == 1 ||
           client->tightQualityLevel == 3 || dock_quality(client);
}

// A toolbar can push a partial scroll above the normal pacing budget.
// A compact list can still cost a full round trip for each uncopied half.
static int compact_scroll_pane(int area) {
    return area > 128 * 1024 && area <= 512 * 1024;
}

// Protect pending copies for exactly the oversized panes we still search.
static int oversized_scroll(rfbClientPtr client, int area) {
    return area > MAX_SCROLL_PIXELS && area <= MAX_SCROLL_PIXELS * 4 / 3 &&
           client && scroll_quality(client);
}

static sraRegion *refine, *scroll_focus, *text_pending;
static int dense_pending, dense_retried, shrink_pending;
static int awaiting_refinement, next_band, constrained_scroll, medium_scroll, hd_grid_copy;
static int64_t background_due;

static int64_t monotonic_ms(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int64_t monotonic_us(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000;
}

static void forget_focus(void) {
    if (scroll_focus) sraRgnDestroy(scroll_focus);
    scroll_focus = NULL;
    if (text_pending) sraRgnDestroy(text_pending);
    text_pending = NULL;
    dense_pending = dense_retried = 0;
    next_band = 0;
    constrained_scroll = medium_scroll = hd_grid_copy = 0;
    background_due = 0;
    awaiting_refinement = 0;
}

static size_t region_pixels(sraRegion *region) {
    sraRectangleIterator *it = sraRgnGetIterator(region);
    sraRect rect;
    size_t pixels = 0;
    while (sraRgnIteratorNext(it, &rect))
        pixels += (size_t)(rect.x2 - rect.x1) * (rect.y2 - rect.y1);
    sraRgnReleaseIterator(it);
    return pixels;
}

static void clear_refinement(void) {
    shrink_pending = 0;
    forget_focus();
    if (refine) sraRgnDestroy(refine);
    refine = NULL;
}

// The exporter serves one viewer synchronously. A Tight copy can expose
// several small strips. Avoid asynchronous JPEG decodes for flat UI pixels,
// keeping the negotiated quality for photographs and the following update.
static sraRegion *lossless_popup;
static int trace_enabled, saved_jpeg_quality = -1, saved_tight_compression;
static int trace_segments;
static int64_t encode_started;
static unsigned encode_initial_bytes;
static int64_t slow_delivery_until;
static unsigned long long latest_export;
static unsigned captures_since_encode;
static int flat_scroll_strips(rfbClientPtr client) {
    int level = client->tightQualityLevel;
    if (client->turboQualityLevel < 0) return 0;
    // A newly opened menu has no copy yet. Preserve flat upper-screen
    // text during both the launch preview and ordinary standard JPEG.
    int popup = (level == 4 || level == 7) && sraRgnEmpty(client->copyRegion);
    if (!popup && ((level != 6 && level != 7) || !client->copyDY)) return 0;
    size_t copied = region_pixels(client->copyRegion);
    size_t changed = region_pixels(client->modifiedRegion);
    if (!changed || changed > 160 * 1024 ||
        sraRgnCountRects(client->modifiedRegion) > (size_t)client->screen->maxRectsPerUpdate) return 0;
    int merged = level == 7 && changed >= 64 * 1024;
    int compact = popup || merged;
    if (level == 7 && !popup) {
        if (copied < 32 * 1024 || copied > (merged ? 128 : 320) * 1024u) return 0;
        if (merged) {
            // Several scrolls without a pull can invalidate an entire
            // queued copy. Preserve the final text in that case.
            sraRegion *missing = sraRgnCreateRgn(client->copyRegion);
            sraRgnSubtract(missing, client->modifiedRegion);
            int covered = sraRgnEmpty(missing);
            sraRgnDestroy(missing);
            if (!covered) return 0;
        } else if (sraRgnCountRects(client->copyRegion) != 2) {
            // A moving highlight separates two copied bands.
            return 0;
        }
    } else if (!popup && copied <= MAX_GRID_PIXELS) return 0;
    if (!compact && changed > 48 * 1024) return 0;
    rfbScreenInfoPtr s = client->screen;
    size_t edges = 0, pixels = 0;
    sraRectangleIterator *it = sraRgnGetIterator(client->modifiedRegion);
    sraRect r;
    int left = s->width, right = 0;
    while (sraRgnIteratorNext(it, &r)) {
        if (r.x1 < left) left = r.x1;
        if (r.x2 > right) right = r.x2;
        if ((popup && r.y2 > s->height / 2) || (compact && right - left > 512)) {
            sraRgnReleaseIterator(it);
            return 0;
        }
        for (int y = r.y1; y < r.y2; ++y) {
            const char *line = s->frameBuffer + y * s->paddedWidthInBytes;
            pixels += r.x2 - r.x1;
            for (int x = r.x1 + 1; x < r.x2; ++x)
                edges += memcmp(line + 4*x, line + 4*x - 4, 4) != 0;
        }
    }
    sraRgnReleaseIterator(it);
    if (compact) return pixels >= 256 && edges <= 24 * 1024 && 4 * edges <= pixels;
    return edges <= 8192 && 3 * edges <= pixels;
}

// LibVNCServer converts unsent CopyRects to modified pixels on every
// update. A one-pixel probe must not retire a queued scroll. This exporter
// serves one client synchronously, including both display callbacks.
static sraRegion *probe_copy;
static int probe_dx, probe_dy;

static void hold_probe_copy(rfbClientPtr client) {
    if (!awaiting_copy || client->tightQualityLevel != 3 || !client->useCopyRect ||
        sraRgnEmpty(client->copyRegion) || region_pixels(client->requestedRegion) != 1) return;
    sraRegion *probe = sraRgnCreateRect(0, 0, 1, 1);
    sraRgnAnd(probe, client->requestedRegion);
    sraRgnAnd(probe, client->modifiedRegion);
    if (sraRgnEmpty(probe)) {
        sraRgnDestroy(probe);
        return;
    }
    // A probe touching either a source or a destination invalidates
    // the copy. Map the source test into destination coordinates.
    sraRgnOffset(probe, client->copyDX, client->copyDY);
    sraRgnOr(probe, client->requestedRegion);
    sraRgnAnd(probe, client->copyRegion);
    if (sraRgnEmpty(probe)) {
        probe_dx = client->copyDX;
        probe_dy = client->copyDY;
        probe_copy = sraRgnCreateRgn(client->copyRegion);
        sraRgnSubtract(probe_copy, client->modifiedRegion);
        sraRgnMakeEmpty(client->copyRegion);
    }
    sraRgnDestroy(probe);
}

// This synchronous exporter writes to a local gateway. A large transfer
// that actually blocks here has already filled the intervening buffers.
// Expire the estimate rather than penalizing a recovered link indefinitely.
static void observe_delivery(int64_t now, unsigned bytes) {
    int64_t elapsed = now - encode_started;
    if (bytes < 64 * 1024 || elapsed < 120000) return;
    if (bytes * 8LL <= elapsed * 10) slow_delivery_until = now + 6000000; // <= 10 Mbit/s
}

static void invalidate_unsaved_strip(void);

static void finish_delivery(rfbClientPtr client, int result) {
    if (!result) invalidate_unsaved_strip();
    if (probe_copy) {
        if (result && !sraRgnEmpty(probe_copy)) {
            client->copyDX = probe_dx;
            client->copyDY = probe_dy;
            sraRgnOr(client->copyRegion, probe_copy);
        } else {
            sraRgnOr(client->modifiedRegion, probe_copy);
        }
        sraRgnDestroy(probe_copy);
        probe_copy = NULL;
    }
    if (lossless_popup) {
        // The encoder consumes requestedRegion before this callback.
        // Keep failed deliveries and any unrequested pixels in the repaint.
        if (result && refine) {
            sraRgnSubtract(refine, lossless_popup);
            if (sraRgnEmpty(refine)) clear_refinement();
        }
        sraRgnDestroy(lossless_popup);
        lossless_popup = NULL;
    }
    if (saved_jpeg_quality >= 0) {
        client->turboQualityLevel = saved_jpeg_quality;
        client->tightCompressLevel = saved_tight_compression;
        saved_jpeg_quality = -1;
        if (trace_enabled) fprintf(stderr, "flat strips %d\n", result);
    }
    const int64_t finished = monotonic_us();
    const unsigned encoded = (unsigned)rfbStatGetSentBytes(client) - encode_initial_bytes;
    if (result) {
        observe_delivery(finished, encoded);
        // The viewer can already have measured a slow link when compressed
        // scrolls fit into the gateway buffer. Protect the first repaint too.
        if (encoded && (client->tightQualityLevel == 0 || client->tightQualityLevel == 1))
            slow_delivery_until = finished + 6000000;
    }
    if (trace_segments) {
        // An update may contain several captures or no new desktop pixels.
        // Preserve those distinctions for the offline correlation.
        fprintf(stderr, "delivery_encode %llu %lld %lld %u %d %u\n", latest_export,
                (long long)encode_started, (long long)finished, captures_since_encode, !!result, encoded);
        captures_since_encode = 0;
    }
    if (!trace_enabled) return;
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    fprintf(stderr, "encode_end %lld\n", (long long)monotonic_ms());
    fprintf(stderr, "send %ld %d %d %d %d\n", t.tv_sec*1000+t.tv_nsec/1000000, client->tightQualityLevel,
        rfbStatGetMessageCountRcvd(client, rfbFramebufferUpdateRequest), rfbStatGetSentBytes(client), result);
}

// A cache entry is valid only for the client that received the save
// marker. Store the first clean, lossless strip before any JPEG motion.
enum { LUMA_STRIP = 0x4c535452, LUMA_SWEEP = 0x4c535750, STRIP_ROWS = 240 };
static struct {
    int enabled, sweep, width, height, lossy, pending, staged, recovered;
    sraRect rect;
    char *pixels;
} strip;

static void clear_strip(void) {
    free(strip.pixels);
    memset(&strip, 0, sizeof(strip));
}

static void invalidate_unsaved_strip(void) {
    if (!strip.pixels) {
        strip.lossy = 1;
        strip.recovered = 0;
    }
}

static rfbBool enable_strip(rfbClientPtr client, void **data, int encoding) {
    (void)client;
    (void)data;
    if (!encoding) strip.enabled = strip.sweep = 0;
    if (encoding == LUMA_SWEEP) {
        strip.sweep = 1;
        return TRUE;
    }
    if (encoding != LUMA_STRIP) return FALSE;
    strip.enabled = 1;
    return TRUE;
}

static void register_strip(void) {
    static int encodings[] = { LUMA_STRIP, LUMA_SWEEP, 0 };
    static rfbProtocolExtension extension = {
        .pseudoEncodings = encodings, .enablePseudoEncoding = enable_strip
    };
    rfbRegisterProtocolExtension(&extension);
}

static int strip_message(rfbClientPtr client, int restore) {
    sraRect r = restore ? strip.rect : (sraRect){0, strip.height - STRIP_ROWS, strip.width, strip.height};
    const uint16_t header[] = {0, htons(1), htons(r.x1), htons(r.y1),
        htons(r.x2 - r.x1), htons(r.y2 - r.y1), htons(LUMA_STRIP >> 16), htons(LUMA_STRIP & 65535)};
    uint8_t packet[sizeof(header) + 1];
    memcpy(packet, header, sizeof(header));
    packet[sizeof(header)] = restore;
    if (rfbWriteExact(client, (const char *)packet, sizeof(packet)) <= 0) {
        rfbCloseClient(client);
        return 0;
    }
    if (trace_enabled) fprintf(stderr, "strip %d\n", restore);
    return 1;
}

static int full_strip_requested(rfbClientPtr client) {
    rfbScreenInfoPtr screen = client->screen;
    sraRegion *area = sraRgnCreateRect(0, screen->height - STRIP_ROWS, screen->width, screen->height);
    sraRgnSubtract(area, client->requestedRegion);
    int full = sraRgnEmpty(area);
    sraRgnDestroy(area);
    return full;
}

// The startup repaint can arrive in several full-width bands. Only
// advance past contiguous lossless rows. A partial pull cannot certify
// its whole damage region. A copy may propagate a lossy source again.
static void track_strip_repaint(rfbClientPtr client) {
    if (strip.pixels) return;
    if (client->tightQualityLevel >= 0 && !sraRgnEmpty(client->modifiedRegion))
        invalidate_unsaved_strip();
    if (!strip.lossy) return;
    rfbScreenInfoPtr s = client->screen;
    if (s->width != strip.width || s->height != strip.height) {
        strip.width = s->width;
        strip.height = s->height;
        strip.recovered = 0;
    }
    if (!sraRgnEmpty(client->copyRegion) || client->preferredEncoding != rfbEncodingTight) {
        strip.recovered = 0;
        return;
    }
    if (client->tightQualityLevel >= 0 || s->height < STRIP_ROWS ||
        sraRgnEmpty(client->modifiedRegion) || !full_strip_requested(client)) return;
    int top = s->height - STRIP_ROWS;
    sraRegion *missing = sraRgnCreateRect(0, top + strip.recovered, s->width, s->height);
    sraRgnSubtract(missing, client->modifiedRegion);
    if (sraRgnEmpty(missing)) {
        strip.lossy = strip.recovered = 0;
    } else {
        sraRegion *box = sraRgnBBox(missing);
        sraRect r;
        if (sraRgnPopRect(box, &r, 0)) strip.recovered = r.y1 - top;
        sraRgnDestroy(box);
    }
    sraRgnDestroy(missing);
}

static void save_strip(rfbClientPtr client) {
    rfbScreenInfoPtr s = client->screen;
    if (!strip.enabled || strip.pixels || strip.lossy || refine || s->height < STRIP_ROWS ||
        !dock_quality(client) || !sraRgnEmpty(client->copyRegion)) return;
    if (!sraRgnEmpty(client->modifiedRegion)) {
        sraRegion *bottom = sraRgnCreateRect(0, s->height - STRIP_ROWS, s->width, s->height);
        sraRgnAnd(bottom, client->modifiedRegion);
        int dirty = !sraRgnEmpty(bottom);
        sraRgnDestroy(bottom);
        if (dirty) return;
    }
    if (!sraRgnEmpty(client->requestedRegion) && !full_strip_requested(client)) return;
    size_t len = STRIP_ROWS * s->paddedWidthInBytes;
    strip.pixels = malloc(len);
    if (!strip.pixels) return;
    strip.width = s->width;
    strip.height = s->height;
    memcpy(strip.pixels, s->frameBuffer + (s->height - STRIP_ROWS)*s->paddedWidthInBytes, len);
    // The pointer can arrive before the next pull. Preserve the clean
    // pixels now, but only announce them before the next full-strip update.
    strip.staged = sraRgnEmpty(client->requestedRegion);
    if (strip.staged && trace_enabled) fprintf(stderr, "strip staged\n");
    if (!strip.staged && !strip_message(client, 0)) clear_strip();
}

static void restore_strip(rfbClientPtr client) {
    if (!client || client->sock < 0 || !strip.pending || !strip.pixels) return;
    rfbScreenInfoPtr s = client->screen;
    if (sraRgnEmpty(client->requestedRegion)) return;
    strip.pending = 0;
    if (!strip.enabled || strip.staged || refine || client->tightQualityLevel >= 0 ||
        strip.width != s->width || strip.height != s->height ||
        !sraRgnEmpty(client->copyRegion) || sraRgnEmpty(client->modifiedRegion) ||
        !full_strip_requested(client)) return;
    // Exit can combine a full capture (tooltip removal) with a later
    // icon update before the next pull. Check all outstanding damage,
    // including gaps in its bounds, against the saved desktop.
    sraRegion *box = sraRgnBBox(client->modifiedRegion);
    sraRect r;
    int found = sraRgnPopRect(box, &r, 0);
    sraRgnDestroy(box);
    if (!found || r.x1 < 0 || r.y1 < s->height - 320 ||
        r.x2 > s->width || r.y2 > s->height || r.x1 >= r.x2 || r.y1 >= r.y2) return;
    // A tooltip can extend above the cached strip or still be changing.
    // Keep its rows dirty and only reuse a verified suffix of the update.
    const int first = r.y1;
    if (r.y1 < s->height - STRIP_ROWS) r.y1 = s->height - STRIP_ROWS;
    for (int y = r.y2 - 1; y >= r.y1; --y) {
        const char *old = strip.pixels + (y - s->height + STRIP_ROWS)*s->paddedWidthInBytes;
        const char *now = s->frameBuffer + y*s->paddedWidthInBytes;
        if (memcmp(old + 4*r.x1, now + 4*r.x1, 4*(r.x2-r.x1))) {
            if (trace_enabled) fprintf(stderr, "strip mismatch y %d in %d %d %d %d\n", y, r.x1, r.y1, r.x2, r.y2);
            r.y1 = y + 1;
            break;
        }
    }
    if (r.y1 != first) {
        if (r.y1 > s->height - 160 || r.y1 >= r.y2) return;
        sraRegion *icons = sraRgnCreateRect(r.x1, r.y1, r.x2, r.y2);
        sraRgnAnd(icons, client->modifiedRegion);
        if (region_pixels(icons) >= 8192) {
            strip.rect = r;
            if (strip_message(client, 1)) {
                sraRgnSubtract(client->modifiedRegion, icons);
                if (trace_enabled) fprintf(stderr, "exit_icons %zu\n", region_pixels(icons));
            }
        }
        sraRgnDestroy(icons);
        return;
    }
    strip.rect = r;
    if (strip_message(client, 1)) {
        sraRgnMakeEmpty(client->modifiedRegion);
        sraRgnMakeEmpty(client->requestedRegion);
    }
}

// Compact accumulated damage without joining the panel and Dock across
// an unchanged wallpaper. Only split between complete framebuffer updates:
// within one update Tight may already have encoded the intervening pixels.
static sraRegion *refinement_bounds(rfbScreenInfoPtr screen, sraRegion *damage) {
    int middle = screen->height / 2;
    sraRegion *top = sraRgnCreateRect(0, 0, screen->width, middle);
    sraRgnAnd(top, damage);
    sraRegion *bottom = sraRgnCreateRgn(damage);
    sraRgnSubtract(bottom, top);
    sraRegion *bounds = sraRgnBBox(damage);
    if (!sraRgnEmpty(top) && !sraRgnEmpty(bottom)) {
        sraRegion *upper = sraRgnBBox(top), *lower = sraRgnBBox(bottom);
        sraRgnOr(upper, lower);
        if (region_pixels(upper) * 2 < region_pixels(bounds)) {
            sraRgnDestroy(bounds);
            bounds = upper;
        } else sraRgnDestroy(upper);
        sraRgnDestroy(lower);
    }
    sraRgnDestroy(top);
    sraRgnDestroy(bottom);
    return bounds;
}

static int compact_menu(int width, int height) {
    return width >= 256 && width <= 384 && height >= 200 && width * height <= 128 * 1024;
}

static int matches_strip_column(rfbScreenInfoPtr s, sraRect r, int x) {
    int top = s->height - STRIP_ROWS;
    for (int y = r.y1; y < r.y2; ++y) {
        const char *old = strip.pixels + (y-top)*s->paddedWidthInBytes + x*4;
        const char *now = s->frameBuffer + y*s->paddedWidthInBytes + x*4;
        if (memcmp(old, now, 4)) return 0;
    }
    return 1;
}

// During a sweep the departing icon often returns to its cached size.
// Reuse one outside edge only, so Tight cannot merge across a restored gap.
static void restore_sweep_edge(rfbClientPtr client) {
    rfbScreenInfoPtr s = client->screen;
    // A departing icon can already be at rest before the viewer receives
    // the first hover frame. Only pair this quality-6 edge with clients
    // that defer its presentation until the next rectangle arrives.
    int entry = client->tightQualityLevel == 6 && strip.sweep && refine;
    if (!strip.enabled || strip.staged || !strip.pixels || strip.width != s->width ||
        strip.height != s->height || (client->tightQualityLevel != 4 && !entry) ||
        client->preferredEncoding != rfbEncodingTight || !sraRgnEmpty(client->copyRegion) ||
        region_pixels(client->modifiedRegion) < 16 * 1024 || !full_strip_requested(client)) return;
    sraRegion *box = sraRgnBBox(client->modifiedRegion);
    sraRect r;
    int found = sraRgnPopRect(box, &r, 0);
    sraRgnDestroy(box);
    if (!found || r.y1 < s->height - 160 || r.y2 > s->height ||
        r.x1 < 0 || r.x2 > s->width || r.x2 - r.x1 > 512) return;
    int left = r.x1, right = r.x2;
    while (left < right && matches_strip_column(s, r, left)) ++left;
    if (left == right) return;
    while (right > left && matches_strip_column(s, r, right - 1)) --right;
    if (left - r.x1 >= r.x2 - right) r.x2 = left;
    else r.x1 = right;
    if (r.x2 - r.x1 < 64) return;
    sraRegion *edge = sraRgnCreateRect(r.x1, r.y1, r.x2, r.y2);
    sraRgnAnd(edge, client->modifiedRegion);
    if (region_pixels(edge) >= 8192) {
        strip.rect = r;
        // A matching viewer can paint this edge with the following
        // Tight update instead of displaying an intermediate frame.
        if (strip_message(client, strip.sweep ? 2 : 1)) {
            sraRgnSubtract(client->modifiedRegion, edge);
            if (trace_enabled) fprintf(stderr, "sweep_edge %zu %d\n", region_pixels(edge), client->tightQualityLevel);
        }
    }
    sraRgnDestroy(edge);
}

static void viewer_pull(rfbClientPtr client, rfbFramebufferUpdateRequestMsg *request) {
    if (request->w == client->screen->width && request->h == client->screen->height)
        negotiating_layout = 0;
    if (trace_enabled)
        fprintf(stderr, "pull_ms %lld %d\n", (long long)monotonic_ms(), request->incremental);
}

// A partial pull can split a copy into extra pieces and force a bounding
// rectangle. A single-pixel reply cannot contain two such pieces.
static int single_pixel_or_full_pull(rfbClientPtr client) {
    size_t pixels = region_pixels(client->requestedRegion);
    return pixels == 1 || pixels == (size_t)client->screen->width * client->screen->height;
}

// A longer line at the end of a document can double the bounding box
// of an otherwise narrow pane. Bound each horizontal band separately.
static sraRegion *text_bands(sraRegion *damage) {
    enum { rows = 32, bands = 2400 / rows }; // Same height cap as the capture.
    sraRect bounds[bands] = {{0}};
    sraRectangleIterator *it = sraRgnGetIterator(damage);
    sraRect r;
    while (sraRgnIteratorNext(it, &r)) {
        if (r.y1 < 0 || r.y2 > rows * bands) {
            sraRgnReleaseIterator(it);
            return sraRgnCreateRgn(damage);
        }
        for (int y = r.y1; y < r.y2;) {
            int i = y / rows;
            sraRect *band = &bounds[i];
            if (!band->y2) *band = (sraRect){r.x1, y, r.x2, y};
            if (r.x1 < band->x1) band->x1 = r.x1;
            if (r.x2 > band->x2) band->x2 = r.x2;
            if (y < band->y1) band->y1 = y;
            y = r.y2 < (i + 1)*rows ? r.y2 : (i + 1)*rows;
            if (y > band->y2) band->y2 = y;
        }
    }
    sraRgnReleaseIterator(it);
    sraRegion *result = sraRgnCreate();
    for (int i = 0; i < bands; ++i) {
        sraRect b = bounds[i];
        if (!b.y2) continue;
        sraRegion *box = sraRgnCreateRect(b.x1, b.y1, b.x2, b.y2);
        sraRgnOr(result, box);
        sraRgnDestroy(box);
    }
    return result;
}

// Tight splits large rectangles itself and does not use maxRectsPerUpdate.
// Sub-tile damage from scrolling text can otherwise produce hundreds of
// independent compressed rectangles in one small pane.
static int compact_tight_damage(rfbClientPtr client) {
    sraRegion *damage = client->modifiedRegion;
    if (client->preferredEncoding != rfbEncodingTight || !sraRgnEmpty(client->copyRegion)) return 0;
    size_t count = sraRgnCountRects(damage);
    if (count < 40) return 0;
    size_t area = region_pixels(damage);
    if (area > 320 * 1024) return 0;
    size_t budget = area < 160 * 1024 ? 2 * area : 320 * 1024;
    sraRegion *box = sraRgnBBox(damage);
    if (region_pixels(box) > budget) {
        sraRgnDestroy(box);
        box = text_bands(damage);
    }
    int compact = region_pixels(box) <= budget && 2 * sraRgnCountRects(box) <= count;
    if (compact) {
        // A union alone can retain the old scanline boundaries.
        sraRgnMakeEmpty(damage);
        sraRgnOr(damage, box);
    }
    sraRgnDestroy(box);
    return compact;
}

static void track_scroll_damage(rfbClientPtr client) {
    encode_initial_bytes = (unsigned)rfbStatGetSentBytes(client);
    encode_started = monotonic_us();
    if (trace_enabled) fprintf(stderr, "encode_start %lld\n", (long long)monotonic_ms());
    if (strip.staged) {
        // This hook runs before the first intervening framebuffer update.
        // Never pair a later viewer image with an earlier server snapshot.
        strip.staged = 0;
        if (!strip.enabled || strip.width != client->screen->width ||
            strip.height != client->screen->height || !sraRgnEmpty(client->copyRegion) ||
            !full_strip_requested(client) || !strip_message(client, 0)) {
            free(strip.pixels);
            strip.pixels = NULL;
        }
    }
    // A panel highlight can be the first JPEG update after Dock entry.
    // Save the untouched bottom before this unrelated update starts refinement.
    if (!strip.pixels && !sraRgnEmpty(client->modifiedRegion) && !sraRgnEmpty(client->requestedRegion))
        save_strip(client);
    track_strip_repaint(client);
    restore_sweep_edge(client);
    int compact = compact_tight_damage(client);
    if (client->preferredEncoding == rfbEncodingTight &&
        ((compact && client->tightQualityLevel == 6 && client->turboQualityLevel >= 0) ||
         flat_scroll_strips(client))) {
        // Only the flat popup path has no CopyRect that could propagate
        // earlier JPEG pixels. Snapshot the requested intersection.
        if (client->tightQualityLevel == 4 && sraRgnEmpty(client->copyRegion)) {
            lossless_popup = sraRgnCreateRgn(client->modifiedRegion);
            sraRgnAnd(lossless_popup, client->requestedRegion);
        }
        saved_jpeg_quality = client->turboQualityLevel;
        // Lossless Tight can clamp the compression level on the client.
        saved_tight_compression = client->tightCompressLevel;
        client->turboQualityLevel = -1;
    }
    if (client->preferredEncoding != rfbEncodingTight || !scroll_quality(client)) {
        // A pending pull can send the final scroll position losslessly
        // before refine_after_scroll runs. Only credit requested lossless pixels.
        // Copies may still carry JPEG pixels and must remain in the repaint.
        if (refine && client->preferredEncoding == rfbEncodingTight &&
            client->tightQualityLevel < 0 && !sraRgnEmpty(client->modifiedRegion)) {
            sraRegion *sent = sraRgnCreateRgn(client->modifiedRegion);
            sraRgnAnd(sent, client->requestedRegion);
            sraRgnSubtract(refine, sent);
            sraRgnDestroy(sent);
        }
        // A copy can be sent in the same dispatch as the lossless switch.
        if (refine) sraRgnOr(refine, client->copyRegion);
        if (refine && sraRgnEmpty(refine)) clear_refinement();
        if (awaiting_refinement) background_due = monotonic_ms() + 140;
        awaiting_refinement = 0;
        return;
    }
    // A new preview can start between lossless updates.
    // Keep the outstanding damage in refine and track the new scroll.
    if (awaiting_refinement || next_band || text_pending) forget_focus();
    sraRegion *pending = sraRgnCreateRgn(client->modifiedRegion);
    sraRgnOr(pending, client->copyRegion);
    if (!sraRgnEmpty(client->copyRegion) && client->copyDY &&
        client->screen->width * client->screen->height <= 2 * 1024 * 1024) {
        forget_focus();
        if (region_pixels(client->copyRegion) >= 512 * 1024)
            scroll_focus = sraRgnBBox(client->copyRegion);
        else if (dock_quality(client) && refine) {
            // A compact menu can share the launch preview with a much
            // larger window. Include the newly exposed edge in its first
            // lossless update, without pulling in distant damage.
            sraRegion *box = sraRgnBBox(pending);
            sraRect r;
            if (sraRgnPopRect(box, &r, 0) && compact_menu(r.x2 - r.x1, r.y2 - r.y1)) {
                // The final copy may omit unchanged rows at either edge.
                // Clip this margin to outstanding damage before sending.
                scroll_focus = sraRgnCreateRect(r.x1, r.y1 - 8, r.x2, r.y2 + 8);
                if (trace_enabled) fprintf(stderr, "menu_focus %d %d %d %d\n", r.x1, r.y1, r.x2, r.y2);
            }
            sraRgnDestroy(box);
        }
    }
    medium_scroll = client->tightQualityLevel == 3;
    constrained_scroll = client->tightQualityLevel == 0 || client->tightQualityLevel == 1;
    // A single HD wheel step starts at quality 6 before sustained
    // scrolling switches to 0 or 1. Both can leave the same grid to restore.
    if (client->copyDY && !sraRgnEmpty(client->copyRegion))
        hd_grid_copy = (constrained_scroll || client->tightQualityLevel == 6) &&
            client->screen->width * client->screen->height > 2 * 1024 * 1024 &&
            region_pixels(client->copyRegion) >= 512 * 1024;
    if (!sraRgnEmpty(pending)) {
        if (!refine) refine = sraRgnCreate();
        // Keep sparse updates separate so a distant hover and scroll do
        // not force a lossless repaint of the whole area between them.
        // Use bounds for fragmented updates the encoder may coalesce.
        int count = sraRgnCountRects(pending);
        if (sraRgnEmpty(client->copyRegion) && (count <= 8 || dock_quality(client)) &&
            count <= client->screen->maxRectsPerUpdate) {
            sraRgnOr(refine, pending);
        } else {
            sraRegion *bounds = sraRgnBBox(pending);
            // A panel tick and a browser scroll can share one update.
            // The union may hide many adjacent pieces, so check both
            // input regions against the encoder limit before using it.
            size_t pieces = sraRgnCountRects(client->modifiedRegion) +
                            sraRgnCountRects(client->copyRegion);
            // Keep the entire queued copy in the repaint without joining a
            // one-pixel health probe to the distant scrolling pane.
            int limit = client->screen->maxRectsPerUpdate;
            // An HD pane can share the first wheel update with a small
            // Dock repaint. Even a narrow gap can cost a full refinement
            // band. Keep the same encoder and pull safety checks below.
            size_t area = region_pixels(pending), box = region_pixels(bounds);
            int wide_gap = client->copyDY && !sraRgnEmpty(client->copyRegion) &&
                box >= area + 256 * 1024 && single_pixel_or_full_pull(client);
            int sparse = limit > 0 && pieces <= (size_t)limit &&
                (box > area * 3 / 2 || wide_gap) &&
                (sraRgnEmpty(client->copyRegion) || (constrained_scroll && count <= 8) ||
                 // A panel tick can also arrive with a fragmented grid
                 // at low quality. Avoid a full-height repaint if the
                 // request cannot split these pieces any further.
                 ((constrained_scroll || medium_scroll) && count <= limit &&
                  single_pixel_or_full_pull(client)) ||
                 // The first wheel step can use quality 6 even on a small
                 // output. A distant panel tick must stay separate there too.
                 (client->tightQualityLevel == 6 && client->copyDY &&
                  !sraRgnEmpty(client->copyRegion) && count <= limit &&
                  region_pixels(client->requestedRegion) ==
                      (size_t)client->screen->width * client->screen->height));
            if (trace_enabled && sparse)
                fprintf(stderr, "sparse %zu %zu %zu\n", pieces, area, box);
            sraRgnOr(refine, sparse ? pending : bounds);
            sraRgnDestroy(bounds);
        }
        if (trace_enabled && count > 8) fprintf(stderr, "fragments %d %zu\n", count, region_pixels(refine));
        // Bound the final repaint before the server collapses it into
        // one rectangle. Keep the existing cap on other scroll traffic.
        int limit = client->screen->maxRectsPerUpdate;
        size_t cap = dock_quality(client) && limit > 1 && limit < 128 ? (size_t)limit : 128;
        if (sraRgnCountRects(refine) > cap) {
            sraRegion *bounds = refinement_bounds(client->screen, refine);
            clear_refinement();
            refine = bounds;
        }
    }
    sraRgnDestroy(pending);
    hold_probe_copy(client);
}

// On narrow links a column of photographs can delay every text row.
// Sample adjacent colours inside damaged columns. This only reorders
// lossless updates: the second pull still covers every deferred pixel.
static sraRegion *sparse_columns(rfbScreenInfoPtr screen, sraRegion *damage) {
    enum { stripe = 32, columns = 3200 / stripe };
    unsigned samples[columns] = {0}, edges[columns] = {0};
    sraRectangleIterator *it = sraRgnGetIterator(damage);
    sraRect r;
    while (sraRgnIteratorNext(it, &r)) {
        for (int y = r.y1; y < r.y2; y += 8) {
            const char *line = screen->frameBuffer + y * screen->paddedWidthInBytes;
            for (int x = r.x1; x + 1 < r.x2; x += 4) {
                samples[x / stripe]++;
                edges[x / stripe] += memcmp(line + 4*x, line + 4*x + 4, 4) != 0;
            }
        }
    }
    sraRgnReleaseIterator(it);
    sraRegion *early = sraRgnCreateRgn(damage);
    for (int i = 0; i < columns; ++i) {
        if (samples[i] < 128 || edges[i] * 4 < samples[i]) continue;
        sraRegion *dense = sraRgnCreateRect(i * stripe, 0, (i + 1) * stripe, screen->height);
        sraRgnSubtract(early, dense);
        sraRgnDestroy(dense);
    }
    return early;
}

// Negotiated only on the private single-viewer socket. Keep Tight available
// when the optional system encoder is absent or the damage is fragmented.
enum { LUMA_WEBP = 0x4c574250, LUMA_DENSE = 0x4c444e53 };
static size_t (*encode_rgb)(const uint8_t *, int, int, int, uint8_t **);
static void (*free_webp)(void *);
static int webp_enabled, dense_cache_enabled;
// The private socket has one viewer. Only LUMA_DENSE writes this slot.
// SetEncodings changes during each gesture, but the connection survives.
static uint8_t *last_dense;
static size_t last_dense_length;

static rfbBool enable_webp(rfbClientPtr client, void **data, int encoding) {
    (void)client;
    (void)data;
    if (!encoding) webp_enabled = dense_cache_enabled = 0;
    if (encoding == LUMA_DENSE) {
        dense_cache_enabled = 1;
        return TRUE;
    }
    if (encoding != LUMA_WEBP) return FALSE;
    webp_enabled = 1;
    return TRUE;
}

static void register_webp(void) {
    static int encodings[] = { LUMA_WEBP, LUMA_DENSE, 0 };
    static rfbProtocolExtension extension = {
        .pseudoEncodings = encodings, .enablePseudoEncoding = enable_webp
    };
    void *lib = dlopen("libwebp.so.7", RTLD_LOCAL | RTLD_NOW);
    if (!lib) return;
    encode_rgb = dlsym(lib, "WebPEncodeLosslessRGB");
    free_webp = dlsym(lib, "WebPFree");
    if (encode_rgb && free_webp) rfbRegisterProtocolExtension(&extension);
    else dlclose(lib);
}

// Each worker owns a private snapshot. Only the capture thread
// touches the socket, damage regions and live pixels.
static struct {
    pthread_t thread;
    sraRect rect;
    uint8_t *pixels, *data;
    size_t length;
    int running;
} dense;

static size_t encode_snapshot(const uint8_t *pixels, sraRect r, uint8_t **data) {
    int w = r.x2 - r.x1, h = r.y2 - r.y1;
    uint8_t *rgb = malloc(3*w*h);
    if (!rgb) return 0;
    for (int i = 0; i < w*h; ++i) memcpy(rgb + 3*i, pixels + 4*i, 3);
    size_t length = encode_rgb(rgb, w, h, 3*w, data);
    free(rgb);
    return length;
}

static void *encode_dense(void *unused) {
    (void)unused;
    dense.length = encode_snapshot(dense.pixels, dense.rect, &dense.data);
    return NULL;
}

static void discard_dense(void) {
    if (dense.running) {
        if (pthread_tryjoin_np(dense.thread, NULL)) return;
        dense.running = 0;
    }
    free(dense.pixels);
    if (dense.data) free_webp(dense.data);
    memset(&dense, 0, sizeof(dense));
}

static void start_dense(rfbScreenInfoPtr screen) {
    if (!webp_enabled || sraRgnEmpty(refine) || screen->serverFormat.redShift != 0 ||
        screen->serverFormat.greenShift != 8 || screen->serverFormat.blueShift != 16) return;
    discard_dense();
    if (dense.running) return;
    sraRegion *box = sraRgnBBox(refine);
    sraRect r;
    int found = sraRgnPopRect(box, &r, 0);
    sraRgnDestroy(box);
    if (!found) return;
    int w = r.x2 - r.x1, h = r.y2 - r.y1;
    if (r.x1 < 0 || r.y1 < 0 || r.x2 > screen->width || r.y2 > screen->height ||
        w <= 0 || h <= 0 || w*h > 512*1024 || (size_t)(w*h) > region_pixels(refine)*2) return;
    dense.pixels = malloc(4*w*h);
    if (!dense.pixels) return;
    dense.rect = r;
    for (int y = 0; y < h; y++)
        memcpy(dense.pixels + 4*w*y,
               screen->frameBuffer + (r.y1+y)*screen->paddedWidthInBytes + 4*r.x1, 4*w);
    if (pthread_create(&dense.thread, NULL, encode_dense, NULL)) {
        discard_dense();
        return;
    }
    dense.running = dense_pending = 1;
    if (trace_enabled) fprintf(stderr, "snapshot %d %d %d\n", w, h, dense_retried);
}

// A new copy, resize or input can supersede the snapshot while encoding.
// Only consume a pull covering the whole rectangle and all outstanding damage.
static int send_dense(rfbClientPtr client) {
    rfbScreenInfoPtr screen = client->screen;
    if (!webp_enabled || !sraRgnEmpty(client->copyRegion) || !sraRgnEmpty(client->modifiedRegion))
        return 0;
    sraRect r = dense.rect;
    int w = r.x2 - r.x1, h = r.y2 - r.y1;
    if (r.x2 > screen->width || r.y2 > screen->height) return 0;
    sraRegion *box = sraRgnCreateRect(r.x1, r.y1, r.x2, r.y2);
    sraRegion *rest = sraRgnCreateRgn(refine);
    sraRgnSubtract(rest, box);
    sraRgnSubtract(box, client->requestedRegion);
    int covered = sraRgnEmpty(box) && sraRgnEmpty(rest);
    sraRgnDestroy(rest);
    sraRgnDestroy(box);
    if (!covered) return 0;
    for (int y = 0; y < h; y++)
        if (memcmp(dense.pixels + 4*w*y,
                   screen->frameBuffer + (r.y1+y)*screen->paddedWidthInBytes + 4*r.x1, 4*w)) return -1;
    size_t len = dense.length;
    if (!len || len > 1024*1024) return 0;
    // A zero length references the last complete dense WebP. Compare
    // after checking every live row; equal geometry alone proves nothing.
    int reuse = dense_cache_enabled && last_dense_length == len && !memcmp(last_dense, dense.data, len);
    size_t payload = reuse ? 0 : len;
    unsigned encoding = dense_cache_enabled ? LUMA_DENSE : LUMA_WEBP;
    uint16_t header[] = {0, htons(1), htons(r.x1), htons(r.y1), htons(w), htons(h),
        htons(encoding >> 16), htons(encoding & 65535), htons(payload >> 16), htons(payload & 65535)};
    int ok = rfbWriteExact(client, (char *)header, sizeof(header)) > 0 &&
        (reuse || rfbWriteExact(client, (char *)dense.data, len) > 0);
    if (trace_enabled) fprintf(stderr, "dense %d %d %zu %d\n", w, h, payload, ok);
    if (!ok) rfbCloseClient(client);
    else {
        if (dense_cache_enabled && !reuse) {
            free(last_dense);
            last_dense = malloc(len);
            last_dense_length = last_dense ? len : 0;
            if (last_dense) memcpy(last_dense, dense.data, len);
        }
        sraRgnMakeEmpty(client->requestedRegion);
    }
    return 1;
}

// Capture the sparse columns separately so the downlink can carry text
// while the dense image is encoding. Each tile fits the viewer's pixel cap.
enum { TEXT_TILES = 40 };
struct text_tile {
    sraRect rect;
    uint8_t *pixels, *data;
    size_t length;
};
static struct {
    pthread_t thread;
    int running, count, budget_ms;
    int64_t deadline;
    struct text_tile tiles[TEXT_TILES];
} text_job;

static void *encode_tiles(void *arg) {
    atomic_int *next = arg;
    for (;;) {
        int i = atomic_fetch_add(next, 1);
        if (i >= text_job.count) return NULL;
        struct text_tile *tile = &text_job.tiles[i];
        tile->length = encode_snapshot(tile->pixels, tile->rect, &tile->data);
    }
}

static void *encode_text(void *unused) {
    (void)unused;
    // Complete the grid snapshot before a delayed hover redraw makes
    // it stale. A failed thread creation just leaves more work here.
    atomic_int next = 0;
    pthread_t helpers[3];
    int count = 0;
    // A split pane already has a dense-image worker. Use at most one
    // extra worker for its independent text tiles, and retain the grid
    // deadline's existing worker budget.
    int limit = text_job.budget_ms ? 3 : 1;
    while (count < limit && count + 1 < text_job.count &&
           !pthread_create(&helpers[count], NULL, encode_tiles, &next))
        ++count;
    encode_tiles(&next);
    while (count) pthread_join(helpers[--count], NULL);
    return NULL;
}

static void discard_text(void) {
    if (text_job.running && pthread_tryjoin_np(text_job.thread, NULL)) return;
    for (int i = 0; i < text_job.count; ++i) {
        free(text_job.tiles[i].pixels);
        if (text_job.tiles[i].data) free_webp(text_job.tiles[i].data);
    }
    memset(&text_job, 0, sizeof(text_job));
}

static int start_tiles(rfbScreenInfoPtr s, sraRegion *region, int budget_ms) {
    if (trace_enabled) fprintf(stderr, "early %zu %zu\n", region_pixels(region), sraRgnCountRects(region));
    if (!webp_enabled || s->serverFormat.redShift != 0 || s->serverFormat.greenShift != 8 ||
        s->serverFormat.blueShift != 16 || region_pixels(region) > 2 * 1024 * 1024 || sraRgnCountRects(region) > 32)
        return 0;
    discard_text();
    if (text_job.running) return 0;
    // Avoid splitting every thin Dock fragment into 16 more rectangles.
    int compact = budget_ms && region_pixels(region) <= 128 * 1024;
    sraRectangleIterator *it = sraRgnGetIterator(region);
    sraRect r;
    while (sraRgnIteratorNext(it, &r)) {
        int w = r.x2 - r.x1;
        if (w <= 0 || r.x1 < 0 || r.x2 > s->width || r.y1 < 0 || r.y2 > s->height) goto fail;
        int rows = 512 * 1024 / w;
        if (budget_ms) rows = compact ? 12288 / w : (r.y2 - r.y1 + 15) / 16;
        if (!rows) goto fail;
        for (int y = r.y1; y < r.y2; y += rows) {
            if (text_job.count == TEXT_TILES) goto fail;
            int h = r.y2 - y < rows ? r.y2 - y : rows;
            struct text_tile *tile = &text_job.tiles[text_job.count++];
            tile->rect = (sraRect){r.x1, y, r.x2, y+h};
            tile->pixels = malloc(4*w*h);
            if (!tile->pixels) goto fail;
            for (int j = 0; j < h; ++j)
                memcpy(tile->pixels + 4*w*j, s->frameBuffer + (y+j)*s->paddedWidthInBytes + 4*r.x1, 4*w);
        }
    }
    text_job.budget_ms = budget_ms;
    text_job.deadline = monotonic_ms() + budget_ms;
    if (!text_job.count || pthread_create(&text_job.thread, NULL, encode_text, NULL)) goto fail;
    text_job.running = 1;
    sraRgnReleaseIterator(it);
    return 1;
fail:
    sraRgnReleaseIterator(it);
    discard_text();
    return 0;
}

static int start_text(rfbScreenInfoPtr s, sraRegion *region) {
    return dense_pending && start_tiles(s, region, 0);
}

static int send_text(rfbClientPtr client) {
    rfbScreenInfoPtr s = client->screen;
    if (!webp_enabled || !sraRgnEmpty(client->modifiedRegion) || !sraRgnEmpty(client->copyRegion)) return 0;
    sraRegion *rest = sraRgnCreateRgn(text_pending);
    sraRgnSubtract(rest, client->requestedRegion);
    int covered = sraRgnEmpty(rest);
    sraRgnDestroy(rest);
    if (!covered) return 0;
    size_t bytes = 0;
    for (int i = 0; i < text_job.count; ++i) {
        struct text_tile *tile = &text_job.tiles[i];
        sraRect r = tile->rect;
        if (!tile->length || tile->length > 1024*1024 || r.x2 > s->width || r.y2 > s->height) return 0;
        int w = r.x2 - r.x1;
        for (int y = r.y1; y < r.y2; ++y)
            if (memcmp(tile->pixels + 4*w*(y-r.y1), s->frameBuffer + y*s->paddedWidthInBytes + 4*r.x1, 4*w))
                return 0;
        bytes += tile->length;
        if (bytes > 1024*1024) return 0;
    }
    uint16_t header[] = {0, htons(text_job.count)};
    int ok = rfbWriteExact(client, (char *)header, sizeof(header)) > 0;
    for (int i = 0; ok && i < text_job.count; ++i) {
        struct text_tile *tile = &text_job.tiles[i];
        sraRect r = tile->rect;
        uint16_t rect[] = {htons(r.x1), htons(r.y1), htons(r.x2-r.x1), htons(r.y2-r.y1),
            htons(LUMA_WEBP >> 16), htons(LUMA_WEBP & 65535), htons(tile->length >> 16), htons(tile->length & 65535)};
        ok = rfbWriteExact(client, (char *)rect, sizeof(rect)) > 0 &&
             rfbWriteExact(client, (char *)tile->data, tile->length) > 0;
    }
    if (trace_enabled) fprintf(stderr, "text %d %zu %d\n", text_job.count, bytes, ok);
    if (!ok) rfbCloseClient(client);
    else sraRgnMakeEmpty(client->requestedRegion);
    return 1;
}

// Bound each remaining group separately so a merged rectangle never
// spans an icon that just came from the viewer's cache.
static sraRegion *hover_bounds(rfbScreenInfoPtr s, const sraRect *runs, int count) {
    int top = s->height - STRIP_ROWS;
    sraRegion *bounds = sraRgnCreateRect(0, 0, s->width, top);
    sraRgnAnd(bounds, refine);
    int left = 0;
    for (int i = 0; i <= count; ++i) {
        int right = i < count ? runs[i].x1 : s->width;
        // Bound the tooltip and the wider icon row independently. A
        // single tall box can include large empty corners beside the hint.
        const int band = STRIP_ROWS / 12;
        for (int y = top; left < right && y < s->height; y += band) {
            sraRegion *part = sraRgnCreateRect(left, y, right, y + band);
            sraRgnAnd(part, refine);
            if (!sraRgnEmpty(part)) {
                sraRegion *box = sraRgnBBox(part);
                sraRgnOr(bounds, box);
                sraRgnDestroy(box);
            }
            sraRgnDestroy(part);
        }
        if (i < count) left = runs[i].x2;
    }
    return bounds;
}

// After a sweep most icons are back at rest. The magnified icon
// prevents restoring the whole strip. Verify every row, even gaps in
// the damage, before drawing a column from the viewer's clean snapshot.
// Return false while waiting for a pull or a lossless encoding job.
static int restore_hover(rfbClientPtr client) {
    rfbScreenInfoPtr s = client->screen;
    if (!strip.enabled || strip.staged || !strip.pixels || strip.width != s->width ||
        strip.height != s->height || !sraRgnEmpty(client->copyRegion)) return 1;
    // A new hover can arrive while the old sweep is being refined.
    // Matching columns are safe to restore against the current buffer.
    // Leave every pending modification and its pull intact.
    sraRegion *area = sraRgnCreateRect(0, s->height - STRIP_ROWS, s->width, s->height);
    sraRgnAnd(area, refine);
    // With a full pull, even a single icon can meet the restore minimum.
    // Only large sweeps should wait for a pull after SetEncodings.
    size_t pixels = region_pixels(area);
    if (pixels < 8192 || !full_strip_requested(client)) {
        sraRgnDestroy(area);
        return pixels < 64 * 1024 || !sraRgnEmpty(client->requestedRegion);
    }
    sraRegion *box = sraRgnBBox(area);
    sraRect r;
    int found = sraRgnPopRect(box, &r, 0);
    sraRgnDestroy(box);
    sraRgnDestroy(area);
    if (!found) return 1;
    size_t restored = 0;
    // Thin changed seams can split a clean Dock into one run per icon.
    enum { MAX_HOVER_RUNS = 12 };
    sraRect runs[MAX_HOVER_RUNS];
    int sent = 0;
    for (int x = r.x1; x < r.x2 && sent < MAX_HOVER_RUNS; ++x) {
        int start = x;
        while (x < r.x2 && matches_strip_column(s, r, x)) ++x;
        if (x - start < 64) continue;
        sraRegion *run = sraRgnCreateRect(start, r.y1, x, r.y2);
        sraRgnAnd(run, refine);
        size_t matched = region_pixels(run);
        if (matched >= 8192) {
            strip.rect = (sraRect){start, r.y1, x, r.y2};
            if (!strip_message(client, 1)) {
                sraRgnDestroy(run);
                break;
            }
            restored += matched;
            sraRgnSubtract(refine, run);
            runs[sent++] = strip.rect;
        }
        sraRgnDestroy(run);
    }
    if (trace_enabled) fprintf(stderr, "hover_area %zu %zu\n", pixels, restored);
    size_t remaining = sent ? region_pixels(refine) : 0;
    if (sent && trace_enabled) fprintf(stderr, "hover %d %zu\n", sent, remaining);
    // Limit the largest icon tiles so workers can share the refinement.
    // A new input can interrupt the job before it reaches the socket.
    if (remaining >= 32 * 1024 && remaining <= 128 * 1024 &&
        webp_enabled && sraRgnEmpty(client->modifiedRegion)) {
        sraRegion *tiles = sraRgnCountRects(refine) > 32 ? hover_bounds(s, runs, sent) : sraRgnCreateRgn(refine);
        size_t expanded = region_pixels(tiles);
        if (trace_enabled) fprintf(stderr, "hover_tiles %zu %zu\n", remaining, expanded);
        // Large hover jobs often finish near 60 ms. Allow three more
        // polling intervals before falling back to a much larger Tight
        // update. A new motion preview can still cancel the job.
        int budget = expanded >= 96 * 1024 ? 90 : 60;
        if (expanded <= 128 * 1024 && expanded <= remaining * 5 / 4 && start_tiles(s, tiles, budget)) {
            text_pending = tiles;
            background_due = monotonic_ms() + 10;
            return 0;
        }
        sraRgnDestroy(tiles);
    }
    if (sent && sraRgnEmpty(refine) && sraRgnEmpty(client->modifiedRegion))
        sraRgnMakeEmpty(client->requestedRegion);
    return 1;
}

// On a narrow link a single HD lossless repaint can block the next
// motion request for seconds. Only split sharpening of pixels already
// shown during a preview. New desktop damage (including lock and resize)
// and the viewer's requested region always remain intact.
static void queue_repaint_band(rfbClientPtr client) {
    sraRegion *box = sraRgnBBox(refine);
    sraRect r;
    int found = sraRgnPopRect(box, &r, 0);
    sraRgnDestroy(box);
    if (!found) return;
    const int rows = (112 * 1024) / (r.x2 - r.x1);
    // A launch and a large scroll can share the same preview. Start
    // sharpening at the scrolled rows. Include damaged side columns in
    // each band to avoid spending a slow link on many narrow updates.
    if (scroll_focus && region_pixels(scroll_focus) >= 512 * 1024) {
        sraRegion *pending = sraRgnCreateRgn(scroll_focus);
        if (sraRgnAnd(pending, refine)) {
            sraRegion *bounds = sraRgnBBox(pending);
            sraRect first;
            // Keep the original band boundaries. Cutting at the exact
            // top of the pane would leave an extra short band above it.
            if (sraRgnPopRect(bounds, &first, 0) && rows > 0)
                r.y1 += (first.y1 - r.y1) / rows * rows;
            sraRgnDestroy(bounds);
        }
        sraRgnDestroy(pending);
    }
    sraRegion *band = sraRgnCreateRect(r.x1, r.y1, r.x2, r.y1 + rows);
    sraRgnAnd(band, refine);
    rfbMarkRegionAsModified(client->screen, band);
    // track_scroll_damage credits exactly the delivered intersection.
    // Until then, repeated calls queue the same band and a new motion
    // preview can supersede it without losing any outstanding pixels.
    if (sraRgnAnd(band, client->requestedRegion)) background_due = monotonic_ms() + 1;
    sraRgnDestroy(band);
}

static void refine_after_scroll(rfbClientPtr client) {
    if (!refine || !client || scroll_quality(client)) return;
    // Standard mode returns to Tight level 7. Replace the temporary scroll
    // pixels at normal quality even if the application has stopped drawing.
    if (client->preferredEncoding == rfbEncodingTight && client->tightQualityLevel == 7) {
        sraRgnOr(refine, client->copyRegion);
        rfbMarkRegionAsModified(client->screen, refine);
        clear_refinement();
        return;
    }
    if (client->tightQualityLevel < 0) {
        if (trace_enabled) fprintf(stderr, "refine %zu %zu %d\n", region_pixels(refine),
                                   sraRgnCountRects(refine), client->screen->maxRectsPerUpdate);
        sraRgnOr(refine, client->copyRegion);
        if (awaiting_refinement || (background_due && monotonic_ms() < background_due)) return;
        background_due = 0;
        if (client->preferredEncoding == rfbEncodingTight && !text_pending && !dense_pending &&
            monotonic_us() < slow_delivery_until && region_pixels(refine) > 192 * 1024) {
            queue_repaint_band(client);
            return;
        }
        if (text_pending) {
            if (sraRgnEmpty(client->requestedRegion)) return;
            if (text_job.running && pthread_tryjoin_np(text_job.thread, NULL)) {
                // A delayed hover can consume the pending request. Use
                // Tight before that happens if the CPU is still busy.
                if (text_job.budget_ms && monotonic_ms() >= text_job.deadline) {
                    if (trace_enabled) fprintf(stderr, "tile_timeout %d %d\n", text_job.budget_ms, text_job.count);
                    rfbMarkRegionAsModified(client->screen, refine);
                    clear_refinement();
                    return;
                }
                background_due = monotonic_ms() + 10;
                return;
            }
            text_job.running = 0;
            if (text_job.budget_ms && trace_enabled)
                fprintf(stderr, "tile wait %ld ms\n", (long)(monotonic_ms() - text_job.deadline + text_job.budget_ms));
            if (!send_text(client)) {
                sraRgnAnd(text_pending, refine);
                if (!sraRgnEmpty(text_pending)) {
                    rfbMarkRegionAsModified(client->screen, text_pending);
                    awaiting_refinement = 1;
                } else background_due = monotonic_ms() + 10;
            }
            sraRgnSubtract(refine, text_pending);
            sraRgnDestroy(text_pending);
            text_pending = NULL;
            if (sraRgnEmpty(refine)) clear_refinement();
            return;
        }
        int resplit = 0;
        if (dense_pending && webp_enabled) {
            if (sraRgnEmpty(client->requestedRegion)) return;
            if (dense.running && pthread_tryjoin_np(dense.thread, NULL)) {
                background_due = monotonic_ms() + 10;
                return;
            }
            dense.running = 0;
            int sent = send_dense(client);
            if (sent < 0 && !dense_retried) {
                // Smooth scrolling can commit one last change during the
                // first encode. Retry once, still rechecking every pixel.
                dense_pending = 0;
                dense_retried = 1;
                start_dense(client->screen);
                if (dense_pending) {
                    background_due = monotonic_ms() + 10;
                    return;
                }
            }
            // A final CopyRect can expand the damage beyond the snapshot.
            // Reclassify the expanded pane once rather than sending stale pixels.
            resplit = !dense_retried && !sent;
            if (sent > 0) {
                clear_refinement();
                return;
            }
        }
        // A quality-3 HD feed can stall the capture thread on a single
        // large Tight repaint. Split only when the viewer accepts WebP.
        if ((constrained_scroll || resplit || (medium_scroll && webp_enabled)) &&
            region_pixels(refine) >= 1024 * 1024) {
            sraRegion *early = sparse_columns(client->screen, refine);
            size_t area = region_pixels(early);
            if (area >= 512 * 1024 && region_pixels(refine) - area >= 128 * 1024 &&
                sraRgnCountRects(early) <= 32) {
                sraRgnSubtract(refine, early);
                forget_focus();
                dense_retried = resplit;
                start_dense(client->screen);
                next_band = 4; // The dense remainder needs only one pull.
                if (!resplit && start_text(client->screen, early)) {
                    text_pending = early;
                    // Interrupted jobs leave every unsent pixel in refine.
                    sraRgnOr(refine, early);
                    background_due = monotonic_ms() + 10;
                } else {
                    rfbMarkRegionAsModified(client->screen, early);
                    sraRgnDestroy(early);
                    awaiting_refinement = 1;
                }
                return;
            }
            sraRgnDestroy(early);
        }
        // A launch and scroll may share one JPEG interval. Send the
        // scrolled pane first and queue the rest after its display hook.
        if (scroll_focus) {
            sraRgnAnd(scroll_focus, refine);
            sraRegion *rest = sraRgnCreateRgn(refine);
            sraRgnSubtract(rest, scroll_focus);
            // A small menu can be surrounded by sparse, expensive
            // wallpaper and window damage from the preceding launch.
            size_t focus_pixels = region_pixels(scroll_focus);
            size_t threshold = focus_pixels <= 128 * 1024 ? 64 * 1024 : 256 * 1024;
            if (focus_pixels && region_pixels(rest) >= threshold) {
                if (trace_enabled) fprintf(stderr, "focus %zu %zu\n", focus_pixels, region_pixels(rest));
                rfbMarkRegionAsModified(client->screen, scroll_focus);
                sraRgnDestroy(refine);
                refine = rest;
                forget_focus();
                next_band = 1;
                awaiting_refinement = 1;
                return;
            }
            sraRgnDestroy(rest);
        }
        // A compressed shrink leaves the entire smaller desktop to
        // restore. Allow more encoding time than for a moving icon grid.
        if (!next_band && !dense_pending && (shrink_pending || scroll_focus || hd_grid_copy) &&
            sraRgnCountRects(refine) == 1) {
            size_t area = region_pixels(refine);
            int budget = 0;
            if (shrink_pending && area >= 1024 * 1024 &&
                area == (size_t)client->screen->width * client->screen->height)
                budget = 400;
            else if (hd_grid_copy && area >= MAX_GRID_PIXELS && area < 1024 * 1024)
                budget = 300;
            else if (scroll_focus && area >= 512 * 1024 && area <= MAX_GRID_PIXELS)
                budget = 120;
            if (budget && start_tiles(client->screen, refine, budget)) {
                text_pending = sraRgnCreateRgn(refine);
                background_due = monotonic_ms() + 10;
                return;
            }
        }
        // Leave opportunities for new input between background updates.
        // Bound the number of extra pulls even if new damage arrives.
        while (next_band && next_band < 4 && region_pixels(refine) > 256 * 1024) {
            int bottom = client->screen->height * next_band++ / 4;
            sraRegion *part = sraRgnCreateRect(0, 0, client->screen->width, bottom);
            sraRgnAnd(part, refine);
            if (!sraRgnEmpty(part)) {
                rfbMarkRegionAsModified(client->screen, part);
                sraRgnSubtract(refine, part);
                sraRgnDestroy(part);
                if (sraRgnEmpty(refine)) clear_refinement();
                else awaiting_refinement = 1;
                return;
            }
            sraRgnDestroy(part);
        }
        if (!restore_hover(client)) return;
        if (!sraRgnEmpty(refine)) rfbMarkRegionAsModified(client->screen, refine);
    }
    clear_refinement();
}

// Forward standard shape names independently of image damage. A new
// viewer gets the latest name only after negotiating the extension.
enum { LUMA_CURSOR = 0x4c435552 };
static char cursor_name[16] = "default";
static int cursor_enabled, cursor_dirty;

static rfbBool enable_cursor(rfbClientPtr client, void **data, int encoding) {
    (void)client;
    (void)data;
    if (!encoding) cursor_enabled = 0;
    if (encoding != LUMA_CURSOR) return FALSE;
    cursor_enabled = 1;
    return TRUE;
}

static void register_cursor(void) {
    static int encodings[] = { LUMA_CURSOR, 0 };
    static rfbProtocolExtension extension = {
        .pseudoEncodings = encodings, .enablePseudoEncoding = enable_cursor
    };
    rfbRegisterProtocolExtension(&extension);
}

static void send_cursor(rfbClientPtr client) {
    if (!cursor_enabled || !cursor_dirty || !client || client->sock < 0 ||
        !rfbStatGetMessageCountRcvd(client, rfbFramebufferUpdateRequest)) return;
    uint16_t header[] = {0, htons(1), 0, 0, htons(1), htons(1),
                         htons(LUMA_CURSOR >> 16), htons(LUMA_CURSOR & 65535)};
    uint8_t packet[sizeof(header) + sizeof(cursor_name)];
    memcpy(packet, header, sizeof(header));
    memcpy(packet + sizeof(header), cursor_name, sizeof(cursor_name));
    if (rfbWriteExact(client, (char *)packet, sizeof(packet)) <= 0) rfbCloseClient(client);
    cursor_dirty = 0;
}

static void disconnected(rfbClientPtr client) {
    slow_delivery_until = 0;
    if (probe_copy) sraRgnDestroy(probe_copy);
    probe_copy = NULL;
    cursor_enabled = 0;
    cursor_dirty = memcmp(cursor_name, "default", 8) != 0;
    (void) client;
    saved_jpeg_quality = -1;
    clear_refinement();
    clear_strip();
    webp_enabled = dense_cache_enabled = 0;
    free(last_dense);
    last_dense = NULL;
    last_dense_length = 0;
    if (viewer >= 0) cancel_pull = 1;
    viewer = -1;
    negotiating_layout = 0;
    awaiting_copy = 0;
    awaiting_pull = 0;
    pull_count = fast_intervals = 0;
    pipeline_until_ms = 0;
}

static int listen_local(const char *path) {
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    if (strlen(path) >= sizeof(address.sun_path)) return -1;
    strcpy(address.sun_path, path);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0 || bind(fd, (struct sockaddr *)&address, sizeof(address)) || listen(fd, 1))
        return -1;
    return fd;
}

struct copied_area {
    int left, top, right, bottom;
    int split_edges[4];
    int middle_start, middle_end; // absolute rows enclosing a partial-width band
};

// Bound all mismatches between a destination band and its scrolled
// source. Columns outside the box must agree on every row.
static int scroll_hole(const char *pixels, const char *old, int width, int start, int end, int dy,
                       size_t stride, size_t pitch, int *first, int *last) {
    int left = width, right = 0;
    for (int row = start; row < end; ++row) {
        const char *line = pixels + row * stride;
        const char *source = old + (row - dy) * pitch;
        int col = 0;
        while (col < left && !memcmp(line + col * 4, source + col * 4, 4)) ++col;
        left = col;
        col = width;
        while (col > right && !memcmp(line + (col - 1) * 4, source + (col - 1) * 4, 4)) --col;
        right = col;
        if (right - left > width / 2) return 0;
    }
    *first = left;
    *last = right;
    return left < right;
}

// Copy the two longest disjoint runs together, in LibVNCServer's scroll
// order. Verify both runs across the proposed copy width.
static int copy_split_rows(rfbScreenInfoPtr screen, const char *pixels, const char *old,
                           int x, int y, int width, int height, int dy, size_t stride, struct copied_area *copied) {
    const size_t bytes = width * 4, pitch = screen->width * 4;
    const int end = dy < 0 ? height + dy : height;
    int top = 0, length = 0, other = 0, second = 0;
    for (int row = dy > 0 ? dy : 0; row < end; ++row) {
        int start = row;
        while (row < end && !memcmp(pixels + row * stride, old + (row - dy) * pitch, bytes))
            ++row;
        int count = row - start;
        if (count > length) {
            other = top;
            second = length;
            top = start;
            length = count;
        } else if (count > second) {
            other = start;
            second = count;
        }
    }
    // A simultaneous panel update adds a stationary header above a compact
    // list. Accept a shorter verified upper band for small displacements.
    const int compact = y < 32 && compact_scroll_pane(width * height) && abs(dy) <= 48;
    const int launcher = width * height > 512 * 1024 && width * height <= 576 * 1024;
    if (second < height / 8) return 0;
    // Do not make either destination a source for the other rectangle.
    // Widen a narrow gap on the side that would be overwritten first.
    if (top > other) {
        int swap = top;
        top = other;
        other = swap;
        swap = length;
        length = second;
        second = swap;
    }
    // Removing a hover fill can interrupt matching rows for a whole
    // tile. Verify the columns beside it and exclude the changed box.
    // Two coalesced 12 logical pixel steps move 48 rows on a 2x grid.
    const int gap = other - top - length;
    const int shift = abs(dy);
    // An off-center hover tile leaves a shorter band on one side.
    const int separated = launcher && shift <= height / 4 && gap >= shift;
    if (!compact && !separated && (length < height / 5 || second < height / 5)) return 0;
    // Two full-width safety strips are needed around a partial copy.
    // Skip scanning short rows when even a zero-width hole cannot pay for them.
    const int min_saved = 8 * 1024;
    const int columns = separated && shift > 48 && shift <= 96;
    if (columns || (shift <= 48 && shift < length && shift < second && length + second >= height / 2 &&
        (gap - 2 * shift) * width >= min_saved)) {
        int left = 0, right = width;
        int narrow = scroll_hole(pixels, old, width, top + length, other, dy, stride, pitch, &left, &right);
        // Move the backing rows once. Copying a region with a hole can
        // overwrite a later source in the local buffer. The RFB encoder
        // orders CopyRects by displacement, so send all four matching
        // sides and repaint the entire hole, even its unchanged pixels.
        if (narrow && columns &&
            gap * width - (other + second - top) * (right - left) >= min_saved) {
            int a = y + top, b = y + other + second;
            rfbDoCopyRect(screen, x, a, x + width, b, 0, dy);
            sraRegion *hole = sraRgnCreateRect(x + left, y + top + length, x + right, y + other);
            sraRgnSubtract(screen->clientHead->copyRegion, hole);
            rfbMarkRectAsModified(screen, x + left, y + top + length, x + right, y + other);
            sraRgnDestroy(hole);
            copied->split_edges[0] = a;
            copied->split_edges[1] = y + top + length;
            copied->split_edges[2] = y + other;
            copied->split_edges[3] = b;
            if (trace_enabled)
                fprintf(stderr, "scroll-columns %d %d %d %d %d\n", width, height, dy, left, right);
            return 1;
        }
        const int saved = (gap - shift) * (width - (right - left)) - shift * width;
        if (narrow && !columns && saved >= min_saved) {
            // Keep source and destination bands disjoint across the
            // change in width, regardless of rectangle traversal order.
            int above = dy < 0 ? -dy : 0, below = dy > 0 ? dy : 0;
            sraRegion *region = sraRgnCreateRect(x, y + top, x + width, y + top + length - above);
            sraRegion *lower = sraRgnCreateRect(x, y + other + below, x + width, y + other + second);
            sraRgnOr(region, lower);
            sraRgnDestroy(lower);
            int a = y + top + length + below, b = y + other - above;
            sraRegion *middle = sraRgnCreateRect(x, a, x + width, b);
            sraRegion *hole = sraRgnCreateRect(x + left, a, x + right, b);
            sraRgnSubtract(middle, hole);
            sraRgnOr(region, middle);
            sraRgnDestroy(middle);
            rfbDoCopyRegion(screen, region, 0, dy);
            sraRgnDestroy(hole);
            sraRgnDestroy(region);
            copied->middle_start = a;
            copied->middle_end = b;
            return 1;
        }
    }
    // Two 32 px selection rows plus the exposed edge can occupy
    // slightly more than one quarter of a short menu.
    // On HD panes a fixed band plus a coalesced wheel step can also
    // exceed a quarter. Keep at least an eighth in each surviving strip.
    const int hd = width * height > MAX_GRID_PIXELS;
    // Fast wheel bursts can leave two shorter bands around a floating
    // toolbar. Neither needs trimming when the gap spans the displacement.
    // A stationary hover tile can also interrupt a launcher scroll.
    // Only relax the coverage threshold when the two source and
    // destination bands are independent, even after a coalesced step.
    const int independent = separated || (hd && gap >= shift && shift <= height / 4);
    const int minimum = compact ? height * 3 / 5 : independent ? 2 * (height / 5) :
        (hd || compact_menu(width, height) ? height * 2 / 3 : height * 3 / 4);
    if (length + second < minimum) return 0;
    int overlap = abs(dy) - gap;
    if (overlap > 0) {
        if (length + second - overlap < minimum) return 0;
        if ((hd || compact) && (dy > 0 ? second : length) - overlap < height / 8) return 0;
        if (dy > 0) {
            other += overlap;
            second -= overlap;
        } else {
            length -= overlap;
        }
    }
    if (hd || (launcher && independent)) {
        copied->split_edges[0] = y + top;
        copied->split_edges[1] = y + top + length;
        copied->split_edges[2] = y + other;
        copied->split_edges[3] = y + other + second;
    }
    if (trace_enabled && launcher && independent && length + second < height * 3 / 4)
        fprintf(stderr, "split-launcher %d %d %d %d %d\n", width, height, dy, length, second);
    if (trace_enabled && hd && length + second < height * 3 / 4)
        fprintf(stderr, "split-hd %d %d %d %d %d\n", width, height, dy, length, second);
    sraRegion *both = sraRgnCreateRect(x, y + top, x + width, y + top + length);
    sraRegion *extra = sraRgnCreateRect(x, y + other, x + width, y + other + second);
    sraRgnOr(both, extra);
    rfbDoCopyRegion(screen, both, 0, dy);
    sraRgnDestroy(extra);
    sraRgnDestroy(both);
    return 1;
}

// A probe spans 32 bytes even when the row ends in a partial block.
static size_t differing_span(const char *line, const char *other, size_t bytes) {
    size_t offset = 0;
    while (offset + 32 < bytes && !memcmp(line + offset, other + offset, 32))
        offset += 32;
    return offset + 32 > bytes ? bytes - 32 : offset;
}

// A vertically scrolled list often retains whole scanlines. Find a candidate
// displacement on a few changed rows, then verify every byte before telling
// the client to copy pixels. Leave edge controls to the normal tile pass.
static int try_copy_scroll(rfbScreenInfoPtr screen, const char *pixels, int x, int y,
                           int width, int height, int inset, int trailing,
                           struct copied_area *copied) {
    const size_t bytes = (width - inset - trailing) * 4;
    const size_t stride = width * 4, pitch = screen->width * 4;
    const char *old = screen->frameBuffer + y * pitch + (x + inset) * 4;
    pixels += inset * 4;
    // On a 2x browser pane a few coalesced wheel steps can move more
    // than 256 physical rows. Keep the smaller search on compact views.
    enum { max_shift = 896 };
    int votes[2 * max_shift + 1] = {0}, best = 0;
    // A fixed header can leave only an eighth of a fast HD scroll reusable.
    const int large_pane = width * height > MAX_GRID_PIXELS;
    // Only extend the search where the existing edge probes cover the
    // entire last eighth. Taller windows keep their original probe budget.
    // Coalesced 2x launcher input can also cross 256 rows. Reuse up to
    // two thirds of a grid's height as displacement, retaining at least
    // one third for full-row verification and the usual copy budget.
    const int grid = !large_pane && width * height > 512 * 1024 && width >= 800 && height >= 576;
    const int cap = large_pane ? (height <= 1024 ? max_shift : 768) : grid ? 384 : 256;
    const int min_rows = height / (large_pane ? 8 : 3);
    const int range = large_pane || grid ? height - min_rows : height / 2;
    const int limit = range < cap ? range : cap;
    // Bound the search even on a large output with no reusable lines.
    const int step = height > 416 ? height / 32 : 13;
    // Vary the offset to avoid repeatedly sampling whitespace between
    // labels. Alternating backgrounds can change even on blank lines.
    // Keep the usual probe spacing odd. A 17-row band plus one row
    // otherwise samples just two positions in every 36-row list item.
    int offset = 0;
    const int wide_search = large_pane && limit >= height * 3 / 4;
    // Leave space for the staggered probe and its half-step fallback.
    const int margin = wide_search ? height / (height > 416 ? 12 : 6) : height / 4;
    const int stop = wide_search ? height - margin : height * 3 / 4;
    for (int band = margin; band < stop; band += step) {
        int row = band + offset;
        offset = (offset + (step % 2 ? 2 : 1)) % step;
        const char *line = pixels + row * stride;
        if (!memcmp(line, old + row * pitch, bytes)) {
            row += step / 2;
            line = pixels + row * stride;
            if (!memcmp(line, old + row * pitch, bytes)) continue;
        }
        int match = 0;
        for (int probe = 0; probe < 2; ++probe) {
            int ambiguous = 0;
            // In a wide pane the usual probe can land on a blank gutter.
            // Prefer a changed span, still verifying every candidate in full.
            size_t anchor = bytes / 3;
            const char *previous = old + row * pitch;
            if (large_pane && !memcmp(line + anchor, previous + anchor, 32))
                anchor = differing_span(line, previous, bytes);
            int retried = 0;
            for (int src = row > limit ? row - limit : 0; src <= row + limit && src < height; ++src) {
                const char *candidate = old + src * pitch;
                if (memcmp(line + anchor, candidate + anchor, 32)) continue;
                if (!memcmp(line, candidate, bytes)) {
                    if (match) { match = 0; ambiguous = 1; break; }
                    match = row - src;
                } else if (large_pane && !retried) {
                    // Repeating patterns can pass the probe on hundreds
                    // of rows. Switch once to a span that rejected this
                    // candidate. Every surviving row still needs a full check.
                    retried = 1;
                    anchor = differing_span(line, candidate, bytes);
                }
            }
            // Repeated blank rows can match at several offsets. Vary the
            // second probe across bands so it doesn't repeat the same phase.
            if (!ambiguous || probe) break;
            int index = (band - margin) / step;
            row += 1 + (index * 3) % step;
            if (row >= height) break;
            line = pixels + row * stride;
            if (!memcmp(line, old + row * pitch, bytes)) break;
        }
        if (match && ++votes[max_shift + match] > votes[max_shift + best]) best = match;
        if (votes[max_shift + best] >= 3) break;
    }
    // Three votes end the search early. Even one unique match is worth
    // checking on sparse lists: the full run is still verified below.
    if (!best) return 0;
    int top = 0, length = 0, run = 0;
    int left = 0, right = width, run_left = 0, run_right = width;
    const int panel = y < 32 && width >= 640 && compact_scroll_pane(width * height) && abs(best) <= 48;
    int shared_left = 0, shared_right = width, long_runs = 0;
    const int end = width - trailing;
    for (int row = best > 0 ? best : 0; row < height && row - best < height; ++row) {
        if (memcmp(pixels + row * stride, old + (row - best) * pitch, bytes)) {
            run = 0;
            run_left = 0;
            run_right = width;
            continue;
        }
        // Check margins while this scanline is hot. A sidebar can share a
        // boundary tile with moving text. Intersect only within this run.
        const char *line = pixels + row * stride - inset * 4;
        const char *source = old + (row - best) * pitch - inset * 4;
        if (run_left < inset && memcmp(line + run_left * 4, source + run_left * 4, (inset - run_left) * 4)) {
            int col = inset - 1;
            while (col > run_left && !memcmp(line + col * 4, source + col * 4, 4)) --col;
            run_left = col + 1;
        }
        if (run_right > end && memcmp(line + end * 4, source + end * 4, (run_right - end) * 4)) {
            int col = end;
            while (col + 1 < run_right && !memcmp(line + col * 4, source + col * 4, 4)) ++col;
            run_right = col;
        }
        ++run;
        // Long bands above and below a floating control can meet
        // different sidebar labels. Retain the common verified columns.
        if ((large_pane || panel) && run >= height / 5) {
            if (run == height / 5) ++long_runs;
            if (run_left > shared_left) shared_left = run_left;
            if (run_right < shared_right) shared_right = run_right;
        }
        if (run > length) {
            length = run;
            top = row + 1 - run;
            left = run_left;
            right = run_right;
        }
    }
    // A highlight following a parked pointer can invalidate two menu
    // rows. Reuse matching rows on both sides of the selection change.
    if (compact_menu(width, height) &&
        length >= height / 3 && length < height * 2 / 3 &&
        copy_split_rows(screen, pixels - inset * 4, old - inset * 4, x, y, width, height, best, stride, copied)) {
        if (trace_enabled) fprintf(stderr, "split-menu %d %d %d %d\n", width, height, best, length);
        return 1;
    }
    // A stationary overlay can split a grid scroll into two long runs.
    // Keep copied empty in this case so the damage pass checks all rows.
    if (length >= height / 4 && length < height * 2 / 3 &&
        width * height > 512 * 1024 && width * height <= 576 * 1024 &&
        copy_split_rows(screen, pixels - inset * 4, old - inset * 4, x, y, width, height, best, stride, copied))
        return 1;
    // A hover change can split a compact list or HD pane into two reusable bands.
    // Exclude stationary margins and recheck both bands at the original stride.
    // An off-center change can leave one band longer than two thirds.
    // Only rescan if a second band can fit on either side of this run.
    const int above = top - (best > 0 ? best : 0);
    const int below = height + (best < 0 ? best : 0) - top - length;
    const int paired = long_runs >= 2 && abs(best) <= height / 4;
    if ((large_pane || compact_scroll_pane(width * height)) &&
        (paired || length >= height / 3) && (above >= height / 5 || below >= height / 5)) {
        // Bound the width traded for a second band. Always keep the
        // longest run's full width for the single-copy fallback.
        const int common = shared_right - shared_left;
        const int use_shared = common < right - left && common * 10 >= (right - left) * (panel ? 7 : 9);
        const int start = use_shared ? shared_left : left;
        const int span = use_shared ? common : right - left;
        if (copy_split_rows(screen, pixels + (start - inset) * 4, old + (start - inset) * 4,
                            x + start, y, span, height, best, stride, copied)) {
            if (trace_enabled && use_shared)
                fprintf(stderr, "shared-hd %d %d %d %d %d\n", width, height, best, right - left, span);
            return 1;
        }
    }
    // A stationary sidebar can match the lower band by coincidence but
    // contain labels alongside the upper band. Probe inside the pane before
    // accepting a single full-width copy. The larger inset prevents recursion.
    if (panel &&
        left == 0 && right == width && top >= height / 3 && length >= min_rows &&
        inset == 32 && trailing == 32) {
        if (try_copy_scroll(screen, pixels - inset * 4, x, y, width, height,
                            width / 4, 32, copied))
            return 1;
    }
    // A blinking caret above a scrolling grid can extend the damage
    // upwards. Only on the final failed probe, retry the two-band match
    // within the original grid budget. The ordinary damage pass still
    // checks every row of the header and both margins.
    if (grid && width * height > 576 * 1024 && length >= height / 4 && length < min_rows &&
        inset == width / 4 && trailing == inset && abs(best) <= 48 &&
        sraRgnEmpty(screen->clientHead->copyRegion)) {
        const int rows = 576 * 1024 / width;
        const int skip = height - rows;
        if (top >= skip &&
            copy_split_rows(screen, pixels - inset * 4 + skip * stride, old - inset * 4 + skip * pitch,
                            x, y + skip, width, rows, best, stride, copied)) {
            if (trace_enabled)
                fprintf(stderr, "split-header %d %d %d %d\n", width, height, best, skip);
            return 1;
        }
    }
    if (length < min_rows) return 0;

    // A large update can include a static sidebar or header. Cap the
    // verified moving region to avoid expensive overlapping canvas copies.
    // On a large pane the network cost of repainting the
    // remaining strip dominates the extra canvas copy.
    // If a whole scroll just exceeds the normal budget, avoid encoding
    // an additional strip of stationary artwork beside the newly exposed row.
    const int fits = length * (right - left) <= 576 * 1024;
    const int max_rows = (large_pane ? MAX_SCROLL_PIXELS : (fits ? 576 : 512) * 1024) / (right - left);
    if (length > max_rows) {
        // Leave the excess beside the newly exposed rows so that the
        // normal damage pass can send both in a single contiguous strip.
        if (best > 0) top += length - max_rows;
        length = max_rows;
    }
    // A hover in the first or last row of a grid has no second
    // full-width run. Copy the verified side columns too, leaving a
    // displacement-wide strip between the two regions so neither
    // can overwrite a source still needed by the other.
    int shift = abs(best);
    if (grid && width * height <= 576 * 1024 && !left && right == width &&
        shift <= 48 && length >= height / 2 &&
        (above >= height / 5 || below >= height / 5) &&
        sraRgnEmpty(screen->clientHead->copyRegion)) {
        int start = above > below ? top - above : top + length + shift;
        int stop = above > below ? top - shift : top + length + below;
        int l, r;
        if (scroll_hole(pixels - inset * 4, old - inset * 4, width, start, stop, best, stride, pitch, &l, &r) &&
            (stop - start) * (width - (r - l)) >= 8 * 1024) {
            sraRegion *region = sraRgnCreateRect(x, y + start, x + width, y + stop);
            sraRegion *hole = sraRgnCreateRect(x + l, y + start, x + r, y + stop);
            sraRegion *main = sraRgnCreateRect(x, y + top, x + width, y + top + length);
            sraRgnSubtract(region, hole);
            sraRgnOr(region, main);
            rfbDoCopyRegion(screen, region, 0, best);
            sraRgnDestroy(main);
            sraRgnDestroy(hole);
            sraRgnDestroy(region);
            copied->split_edges[0] = y + start;
            copied->split_edges[1] = y + stop;
            copied->split_edges[2] = y + top;
            copied->split_edges[3] = y + top + length;
            if (trace_enabled) fprintf(stderr, "grid-edge %d %d %d %d %d\n", width, height, best, l, r);
            return 1;
        }
    }
    rfbDoCopyRect(screen, x + left, y + top, x + right, y + top + length, 0, best);
    *copied = (struct copied_area){.left = left, .top = top, .right = right, .bottom = top + length};
    return 1;
}

// Use the ends of an eight-pixel sample only to select a bucket. Repeated
// background colors and collisions still need the full comparison.
static unsigned grid_bucket(const char *span) {
    uint32_t first, last;
    memcpy(&first, span, 4);
    memcpy(&last, span + 28, 4);
    return (first * 2654435761u + last * 2246822519u) >> 24;
}

// A translucent grid can move opaque artwork without moving its background.
// Vote on distinctive short spans, then verify every byte of each copy tile.
static int copy_grid(rfbScreenInfoPtr screen, const char *pixels, int x, int y,
                     int width, int height) {
    const size_t pitch = screen->width * 4, stride = width * 4;
    const char *old = screen->frameBuffer + y * pitch + x * 4;
    // The source and destination must be disjoint and shifts stop at 512.
    if (height > 1024) return 0;
    // A short scroll usually wins on the first few probes. Index only
    // columns that would otherwise repeat a long scan. The grid area is
    // bounded to 768 Ki pixels and the capture width to 3200.
    int16_t columns[width / 37 + 1][256 + height];
    int probes[3200 / 37 + 1] = {0};
    int votes[1025] = {0}, best = 0;
    for (int row = 8; row < height && votes[512 + best] < 6; row += 23) {
        for (int col = 8; col + 8 <= width; col += 37) {
            const char *line = pixels + row * stride + col * 4;
            if (!memcmp(line, old + row * pitch + col * 4, 32)) continue;
            int match = 0;
            const int slot = col / 37;
            const int start = row > 512 ? row - 512 : 0;
            if (probes[slot] < 4) {
                int src = start;
                for (; src <= row + 512 && src < height; ++src) {
                    const char *candidate = old + src * pitch + col * 4;
                    if (memcmp(line, candidate, 4) || memcmp(line + 4, candidate + 4, 28)) continue;
                    if (match) { match = 0; break; }
                    match = row - src;
                }
                // Repeated colors often terminate after just two rows.
                if (src - start >= 128) ++probes[slot];
            } else {
                int16_t *heads = columns[slot], *next = heads + 256;
                if (probes[slot]++ == 4) {
                    for (int i = 0; i < 256; ++i) heads[i] = -1;
                    for (int i = height - 1; i >= 0; --i) {
                        unsigned key = grid_bucket(old + i * pitch + col * 4);
                        next[i] = heads[key];
                        heads[key] = i;
                    }
                }
                for (int src = heads[grid_bucket(line)]; src >= 0 && src <= row + 512; src = next[src]) {
                    if (src < start || memcmp(line, old + src * pitch + col * 4, 32)) continue;
                    if (match) { match = 0; break; }
                    match = row - src;
                }
            }
            if (match && ++votes[512 + match] > votes[512 + best]) best = match;
        }
    }
    // Keep the complete source and destination bands disjoint, including
    // between rectangles with different widths on successive rows.
    if (votes[512 + best] < 3 || abs(best) * 2 < height) return 0;
    sraRegion *region = sraRgnCreate();
    // Limit both the number of copy rectangles and total canvas work.
    int runs = 0, remaining = 512 * 1024;
    for (int row = 0; row + 16 <= height && runs < 64; row += 16) {
        if (row - best < 0 || row - best + 16 > height) continue;
        int start = -1;
        for (int col = 0; col <= width && runs < 64; col += 8) {
            int match = col + 8 <= width, changed = 0;
            for (int r = row; match && r < row + 16; ++r) {
                const char *line = pixels + r * stride + col * 4;
                match = !memcmp(line, old + (r - best) * pitch + col * 4, 32);
                changed = changed || memcmp(line, old + r * pitch + col * 4, 32);
            }
            if (match && changed) {
                if (start < 0) start = col;
            } else if (start >= 0) {
                int area = (col - start) * 16;
                if (col - start >= 16 && area <= remaining) {
                    remaining -= area;
                    sraRegion *rect = sraRgnCreateRect(x + start, y + row, x + col, y + row + 16);
                    sraRgnOr(region, rect);
                    sraRgnDestroy(rect);
                    ++runs;
                }
                start = -1;
            }
        }
    }
    if (runs) rfbDoCopyRegion(screen, region, 0, best);
    sraRgnDestroy(region);
    return runs;
}

static void copy_scroll(rfbScreenInfoPtr screen, const char *pixels, int x, int y,
                        int width, int height, struct copied_area *copied) {
    if (width < 256 || height < 128 || !screen->clientHead || !screen->clientHead->useCopyRect)
        return;
    // Bound the search separately from the browser copy budget.
    if (width * height > MAX_SCROLL_PIXELS) return;
    if (try_copy_scroll(screen, pixels, x, y, width, height, 32, 32, copied) || width < 512)
        return;

    // A fixed sidebar may be on either side of the scrolling viewport.
    // Estimate the changing columns on sparse rows. This only selects a
    // candidate strip; try_copy_scroll still verifies every copied byte.
    const size_t pitch = (size_t)screen->width * 4, stride = (size_t)width * 4;
    const char *base = screen->frameBuffer + y * pitch + x * 4;
    int left = width / 2, right = width / 2;
    for (int row = height / 4; row < height * 3 / 4; row += 13) {
        const char *line = pixels + row * stride;
        const char *old = base + row * pitch;
        if (!memcmp(line, old, stride)) continue;
        for (int col = 32; col < left; col += 16) {
            if (memcmp(line + col * 4, old + col * 4, 64)) {
                left = col;
                break;
            }
        }
        for (int col = 32; col < right; col += 16) {
            if (memcmp(line + stride - col * 4 - 64, old + stride - col * 4 - 64, 64)) {
                right = col;
                break;
            }
        }
    }
    // Skip the mixed boundary tile. Keep enough text for a unique match.
    if (width - (left + 16) - (right + 16) >= 192 && (left > 80 || right > 80)) {
        if (try_copy_scroll(screen, pixels, x, y, width, height, left + 16, right + 16, copied))
            return;
    } else if (try_copy_scroll(screen, pixels, x, y, width, height, 96, 96, copied)) {
        return;
    }
    // Concurrent chrome or scrollbar changes can widen the sampled strip
    // across a stationary sidebar. Retry inside the pane and verify both
    // margins as usual before extending the copy.
    if (width >= 800)
        try_copy_scroll(screen, pixels, x, y, width, height, width / 4, width / 4, copied);
}

// rfbDoCopyRect already moved the verified pixels in the backing buffer.
// Only compare the margins on these rows, including any moving scrollbar.
static int same_row(const char *base, const char *pixels, size_t pitch, size_t stride,
                    int row, const struct copied_area *copied) {
    base += row * pitch;
    pixels += row * stride;
    if (row < copied->top || row >= copied->bottom) return !memcmp(base, pixels, stride);
    size_t end = (size_t)copied->right * 4;
    return (!copied->left || !memcmp(base, pixels, copied->left * 4)) &&
           (end == stride || !memcmp(base + end, pixels + end, stride - end));
}

static int grid_update(int partial, int area) {
    return partial && area > 512 * 1024 && area <= MAX_GRID_PIXELS;
}

// A dense redraw can change every tile in a band. Check for one
// difference per tile, then tighten and copy the run in scanline order.
// The first and last tiles each contain at least one changed pixel.
static void refresh_run(rfbScreenInfoPtr screen, const char *pixels, char *base,
                        int x, int y0, size_t pitch, size_t stride,
                        int left, int right, int row, int bottom) {
    const size_t len = (right - left) * 4;
    while (row < bottom && !memcmp(base + row * pitch + left * 4, pixels + row * stride + left * 4, len))
        ++row;
    if (row == bottom) return;
    while (bottom > row + 1 &&
           !memcmp(base + (bottom - 1) * pitch + left * 4, pixels + (bottom - 1) * stride + left * 4, len))
        --bottom;
    int start = right, end = left;
    for (int y = row; y < bottom; ++y) {
        char *dst = base + y * pitch;
        const char *src = pixels + y * stride;
        int l = left, r = right;
        while (l < start && !memcmp(dst + l * 4, src + l * 4, 4)) ++l;
        while (r > end && !memcmp(dst + (r - 1) * 4, src + (r - 1) * 4, 4)) --r;
        start = l;
        end = r;
        memcpy(dst + left * 4, src + left * 4, len);
    }
    rfbMarkRectAsModified(screen, x + start, y0 + row, x + end, y0 + bottom);
}

// Compare small tiles so a caret blink does not encode a whole desktop.
// LibVNCServer owns the update regions. We own the writable backing pixels.
enum refresh_mode { FULL_FRAME, PARTIAL_FRAME, FRAME_BAND };

static void refresh(rfbScreenInfoPtr screen, const char *pixels, int width, int height,
                    int x, int y0, enum refresh_mode mode) {
    // Bands share one publication. Disable scroll copies across the pair.
    const int partial = mode == PARTIAL_FRAME;
    size_t stride = (size_t)width * 4;
    if (mode == FULL_FRAME && (width != screen->width || height != screen->height)) {
        memcpy(screen->frameBuffer, pixels, stride * height);
        clear_refinement();
        shrink_pending = width * height < screen->width * screen->height &&
            screen->clientHead && dock_quality(screen->clientHead);
        rfbNewFramebuffer(screen, screen->frameBuffer, width, height, 8, 3, 4);
        return;
    }
    struct copied_area copied = {0};
    if (partial) {
        // A toolbar change above a scrolling browser can push the combined
        // damage over budget. Search only the bottom pane, then translate
        // its verified rows back for the full damage pass below.
        int skip = 0;
        if (oversized_scroll(screen->clientHead, width * height))
            skip = height - MAX_SCROLL_PIXELS / width;
        copy_scroll(screen, pixels + skip * stride, x, y0 + skip, width, height - skip, &copied);
        if (copied.right) {
            copied.top += skip;
            copied.bottom += skip;
        }
    }
    // Most input updates leave entire scanlines alone. Skip them in one
    // comparison and coalesce adjacent dirty tiles before notifying LibVNC.
    size_t pitch = (size_t)screen->width * 4;
    char *base = screen->frameBuffer + y0 * pitch + x * 4;
    // Small lossless updates need short bands. For large HiDPI icon grids,
    // retain narrow columns between icons but group more rows per rectangle
    // to reduce work in the browser's RFB decoder.
    const int area = width * height;
    const int small = partial && area <= 128 * 1024;
    const int grid = grid_update(partial, area);
    rfbClientPtr client = screen->clientHead;
    // Restrict fragmented copies to pull-paced frames. Never stack
    // another displacement on a copy that has not reached the viewer.
    const int artwork = grid && awaiting_pull && !copied.right && width >= 512 && height >= 128 &&
        client && client->useCopyRect && sraRgnEmpty(client->copyRegion) &&
        copy_grid(screen, pixels, x, y0, width, height);
    // In medium 1x updates, group more of each icon into a single Tight
    // rectangle. Keep lossless sessions and verified scroll margins narrow.
    const int compact_grid = partial && !small && area <= 192 * 1024 && !copied.right &&
        client && client->preferredEncoding == rfbEncodingTight && client->tightQualityLevel >= 0;
    // On pull-paced HD grids, skip more unchanged background between icons.
    const int sparse_grid = grid && awaiting_pull && !artwork && !copied.right;
    const int jpeg_pane = area > MAX_GRID_PIXELS && partial && client &&
        client->preferredEncoding == rfbEncodingTight && scroll_quality(client);
    // During bottom-edge magnification, group the height of an HD icon
    // into one Tight rectangle but keep gaps between neighbours intact.
    // When the pointer leaves the panel for the Dock, the compositor
    // may publish both strips together. The lower strip spans the output
    // even when only one icon changed. Use the same icon tiles there.
    const int dock_preview = (small || mode == FRAME_BAND) &&
        y0 >= screen->height - 224 && height <= 160 &&
        !copied.right && client && client->preferredEncoding == rfbEncodingTight && dock_quality(client);
    // Group nearby text lines in compact standard-quality menus. Separate
    // 16-row Tight rectangles can cost more than the gaps between glyphs.
    const int compact_text = partial && compact_menu(width, height) &&
        !copied.right && client && client->preferredEncoding == rfbEncodingTight &&
        client->tightQualityLevel == 7;
    const int tile = dock_preview ? height : jpeg_pane ? 192 : sparse_grid ? 8 :
        compact_text ? 64 : small || artwork ? 16 : compact_grid ? 96 : 32;
    const int tile_width = jpeg_pane ? 64 : small || grid || dock_preview ? 8 : 32;
    // Never merge a full-width safety strip with the smaller hover
    // damage beside verified copies, even when both share a tile.
    for (int top = 0, next; top < height; top = next) {
        next = top + tile < height ? top + tile : height;
        // A compact bottom update can include both the label and its
        // magnified icon. Bound each separately without splitting a
        // full-width panel band or the taller 2x icon updates.
        int label_edge = screen->height - 90 - y0;
        if (dock_preview && small && screen->width * screen->height <= 2 * 1024 * 1024 &&
            y0 >= screen->height - 160 && label_edge >= 22 && top < label_edge && next > label_edge)
            next = label_edge;
        if (y0 + top < copied.middle_start && y0 + next > copied.middle_start)
            next = copied.middle_start - y0;
        else if (y0 + top < copied.middle_end && y0 + next > copied.middle_end)
            next = copied.middle_end - y0;
        // A dirty sidebar must not merge with an exposed strip across
        // a copy boundary, or the entire band gets repainted.
        if (copied.split_edges[3])
            for (int i = 0; i < 4; ++i) {
                int edge = copied.split_edges[i] - y0;
                if (top < edge && edge < next) next = edge;
            }
        int bottom = next;
        int row = top;
        while (row < bottom && same_row(base, pixels, pitch, stride, row, &copied))
            ++row;
        if (row == bottom) continue;
        while (bottom > row + 1 && same_row(base, pixels, pitch, stride, bottom - 1, &copied))
            --bottom;
        // Separated runs in a band can change on different scanlines.
        // Retain one rectangle per run but exclude its own unchanged rows.
        int start = width, end = 0;
        for (int left = 0; left < width; left += tile_width) {
            // Skip clean groups between icons without merging separate runs.
            if (tile_width == 8 && !end && !(left % 64) && left + 64 <= width) {
                int y = row;
                while (y < bottom && !memcmp(base + y * pitch + left * 4,
                                             pixels + y * stride + left * 4, 256))
                    ++y;
                if (y == bottom) {
                    left += 64 - tile_width;
                    continue;
                }
            }
            int right = left + tile_width < width ? left + tile_width : width;
            size_t bytes = (right - left) * 4;
            int changed = 0;
            // Even when a margin changed, whole tiles inside the verified
            // copy are clean. Keep the normal run boundary at the first one.
            int covered = row >= copied.top && bottom <= copied.bottom &&
                          left >= copied.left && right <= copied.right;
            for (int y = row; !covered && y < bottom; ++y) {
                const char *src = pixels + y * stride + left * 4;
                char *dst = base + y * pitch + left * 4;
                if (bytes == 32 ? memcmp(dst, src, 32) : memcmp(dst, src, bytes)) {
                    changed = 1;
                    break;
                }
            }
            if (changed) {
                if (!end) start = left;
                end = right;
            } else if (end) {
                refresh_run(screen, pixels, base, x, y0, pitch, stride, start, end, row, bottom);
                end = 0;
            }
        }
        if (end) refresh_run(screen, pixels, base, x, y0, pitch, stride, start, end, row, bottom);
    }
}

static int receive_fd(int channel, void *header, size_t length) {
    union { struct cmsghdr alignment; char bytes[CMSG_SPACE(sizeof(int))]; } control;
    struct iovec body = {.iov_base = header, .iov_len = length};
    struct msghdr msg = {.msg_iov = &body, .msg_iovlen = 1,
                          .msg_control = control.bytes, .msg_controllen = sizeof(control.bytes)};
    if (recvmsg(channel, &msg, MSG_CMSG_CLOEXEC) != (ssize_t)length ||
        (msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC))) return -1;
    struct cmsghdr *item = CMSG_FIRSTHDR(&msg);
    if (!item || item->cmsg_level != SOL_SOCKET || item->cmsg_type != SCM_RIGHTS ||
        item->cmsg_len != CMSG_LEN(sizeof(int))) return -1;
    int fd;
    memcpy(&fd, CMSG_DATA(item), sizeof(fd));
    return fd;
}

enum request_reason { AFTER_CONNECT = 1, PIPELINED, COPY_DRAINED, VIEWER_PULL };

static int request_next(int channel, rfbClientPtr client, unsigned long long trigger,
                        enum request_reason reason) {
    static unsigned long long sequence;
    int64_t start = trace_segments ? monotonic_us() : 0;
    if (send(channel, "N", 1, MSG_NOSIGNAL) != 1) return -1;
    if (trace_segments) {
        int64_t sent = monotonic_us();
        int pulls = client ? rfbStatGetMessageCountRcvd(client, rfbFramebufferUpdateRequest) : 0;
        // trigger is the frame that prompted this pull, not its future reply.
        fprintf(stderr, "delivery_request %llu %lld %lld %llu %d %d\n",
                trigger, (long long)start, (long long)sent, ++sequence, reason, pulls);
    }
    return 0;
}

static int frame(int channel, rfbScreenInfoPtr screen, int *waiting) {
    unsigned char header[9];
    if (recv(channel, header, 1, MSG_PEEK) == 1 && header[0] == 'C') {
        char packet[17];
        if (recv(channel, packet, sizeof(packet), MSG_TRUNC) != sizeof(packet)) return -1;
        if (memcmp(cursor_name, packet + 1, sizeof(cursor_name))) {
            memcpy(cursor_name, packet + 1, sizeof(cursor_name));
            cursor_dirty = 1;
        }
        return 0;
    }
    int64_t received = trace_segments ? monotonic_us() : 0;
    int fd = receive_fd(channel, header, sizeof(header));
    if (fd < 0) return -1;
    // A previous viewer may have left a next-frame request in flight. Never
    // initialize the next connection with pixels from that request.
    if ((*waiting >= 0 && header[0] != 'F') || (*waiting < 0 && viewer < 0)) {
        close(fd);
        return 0;
    }
    uint32_t size[2];
    memcpy(size, header + 1, sizeof(size));
    uint32_t width = le32toh(size[0]), height = le32toh(size[1]);
    int x = 0, y = 0, partial = header[0] == 'P';
    int first_height = 0, second_y = 0;
    if (header[0] == 'B') {
        // Two full-width ranges, packed top-first in the same sealed fd.
        uint16_t rows[4];
        memcpy(rows, header + 1, sizeof(rows));
        y = le16toh(rows[0]);
        first_height = le16toh(rows[1]);
        second_y = le16toh(rows[2]);
        int second_height = le16toh(rows[3]);
        if (!first_height || !second_height || y + first_height >= second_y ||
            second_y + second_height > screen->height) return -1;
        width = screen->width;
        height = first_height + second_height;
    } else if (partial) {
        uint16_t rect[4];
        memcpy(rect, header + 1, sizeof(rect));
        x = le16toh(rect[0]);
        y = le16toh(rect[1]);
        width = le16toh(rect[2]);
        height = le16toh(rect[3]);
        if (x + (int)width > screen->width || y + (int)height > screen->height) return -1;
    } else if (header[0] != 'F' && header[0] != 'N') return -1;
    if (!width || !height || width > MAX_FRAME_WIDTH || height > MAX_FRAME_HEIGHT) return -1;
    size_t bytes = (size_t)width * height * 4;
    struct stat st;
    int seals = fcntl(fd, F_GET_SEALS);
    int required = F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL;
    if (seals < 0 || (seals & required) != required || fstat(fd, &st) || st.st_size != (off_t)bytes)
        return -1;
    void *pixels = mmap(NULL, bytes, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (pixels == MAP_FAILED) return -1;
    // Merge large grid and pane updates while waiting for the viewer.
    // Fast streams can pipeline the same verified copies as slow ones.
    // A new viewer sends only one-pixel probes until it sees DesktopSize.
    // Keep pulling the compositor through damage to the old layout, even
    // if that damage looks like a scroll. Otherwise neither side can advance.
    const int paced_area = !negotiating_layout && partial &&
        width * height > 512 * 1024 && width * height <= MAX_SCROLL_PIXELS;
    awaiting_pull = paced_area;
    if (awaiting_pull && screen->clientHead) {
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        int requests = rfbStatGetMessageCountRcvd(screen->clientHead, rfbFramebufferUpdateRequest);
        int fast = pipeline_update(requests, (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000);
        // A single cheap copy can elicit another request on a slow link.
        // Require sustained demand before switching a large pane back.
        awaiting_pull = !fast || (width * height > MAX_GRID_PIXELS && fast_intervals < 3);
    }
    // A second scroll can invalidate an unsent CopyRect. If no
    // request beyond a one-pixel health probe is available, wait until
    // the pending copy drains before reading back another frame.
    const int compact_pane = partial && compact_scroll_pane(width * height) &&
        screen->clientHead && (screen->clientHead->tightQualityLevel == 3 || screen->clientHead->tightQualityLevel == 7);
    int defer = *waiting < 0 && !negotiating_layout && !awaiting_pull &&
        (paced_area || compact_pane || (partial && oversized_scroll(screen->clientHead, width * height))) &&
        screen->clientHead && region_pixels(screen->clientHead->requestedRegion) <= 1;
    if (*waiting < 0 && !awaiting_pull && !defer &&
        request_next(channel, screen->clientHead, st.st_ino, PIPELINED)) {
        munmap(pixels, bytes);
        return -1;
    }
    rfbClientPtr current = screen->clientHead;
    int previous_damage = trace_segments && current &&
        (!sraRgnEmpty(current->copyRegion) || !sraRgnEmpty(current->modifiedRegion));
    strip.pending = 0;
    if (current) save_strip(current);
    if (current && trace_enabled) {
        struct timespec stamp;
        clock_gettime(CLOCK_REALTIME, &stamp);
        fprintf(stderr, "capture %ld %d %d %d %d %d %zu %zu %d\n",
            stamp.tv_sec * 1000 + stamp.tv_nsec / 1000000, x, y, width, height,
            awaiting_pull, region_pixels(current->copyRegion), region_pixels(current->modifiedRegion),
            !sraRgnEmpty(current->requestedRegion));
    }
    int64_t refresh_start = trace_enabled ? monotonic_ms() : 0;
    int64_t refresh_begin = trace_segments ? monotonic_us() : 0;
    if (*waiting >= 0 && header[0] == 'F' && !current && !screen->scaledScreenNext &&
        (int)width == screen->width && (int)height == screen->height) {
        // No viewer has received this image yet. The new client starts
        // with the entire framebuffer dirty, so no old-pixel diff is needed.
        memcpy(screen->frameBuffer, pixels, bytes);
    } else if (first_height) {
        refresh(screen, pixels, width, first_height, 0, y, FRAME_BAND);
        refresh(screen, (const char *)pixels + (size_t)width * first_height * 4,
                width, height - first_height, 0, second_y, FRAME_BAND);
    } else {
        refresh(screen, pixels, width, height, x, y, partial ? PARTIAL_FRAME : FULL_FRAME);
    }
    if (trace_segments) {
        latest_export = (unsigned long long)st.st_ino;
        ++captures_since_encode;
        const long long ready = (long long)monotonic_us();
        fprintf(stderr, "delivery_capture %llu %lld %lld %lld %zu %d\n",
                latest_export, (long long)received, (long long)refresh_begin,
                ready, bytes, previous_damage);
        // Snapshot the viewer's actual request state before any later
        // negotiation or encoding. Region sizes include pending damage.
        if (current)
            fprintf(stderr, "delivery_damage %llu %lld %d %zu %zu %d\n", latest_export, ready,
                    current->tightQualityLevel, region_pixels(current->copyRegion),
                    region_pixels(current->modifiedRegion), current->copyDY);
    }
    if (current && trace_enabled) {
        fprintf(stderr, "refresh_ms %lld %lld\n", (long long)refresh_start, (long long)monotonic_ms());
        fprintf(stderr, "damage %zu %zu %d\n", region_pixels(current->copyRegion),
            region_pixels(current->modifiedRegion), current->copyDY);
        if (current->copyDY && y < 32 && height > 256) {
            for (int k = 0; k < 2; ++k) {
                sraRectangleIterator *it = sraRgnGetIterator(k ? current->modifiedRegion : current->copyRegion);
                sraRect r;
                while (sraRgnIteratorNext(it, &r))
                    fprintf(stderr, "panel-%s %d %d %d %d\n", k ? "dirty" : "copy", r.x1, r.y1, r.x2, r.y2);
                sraRgnReleaseIterator(it);
            }
        }
    }
    if (current && strip.pixels && !refine && current->tightQualityLevel < 0 &&
        !sraRgnEmpty(current->modifiedRegion)) {
        strip.pending = 1;
        restore_strip(current);
    }
    munmap(pixels, bytes);
    // During rapid HD scrolling, prepare one frame as soon as the verified
    // copy drains. Waiting for another pull here adds a network round trip.
    // Keep full repaints pull-paced so slow links cannot queue stale frames.
    if (awaiting_pull && current && width * height > MAX_GRID_PIXELS &&
        !sraRgnEmpty(current->copyRegion)) {
        // Quality 3 can also run out of prepared frames after a mostly
        // copied pane. Bound both the reusable area and remaining paint.
        const int mostly_copy = current->tightQualityLevel == 3 &&
            region_pixels(current->copyRegion) >= MAX_GRID_PIXELS &&
            region_pixels(current->modifiedRegion) <= MAX_GRID_PIXELS;
        if (current->tightQualityLevel == 0 || mostly_copy) {
            awaiting_pull = 0;
            defer = 1;
            if (mostly_copy && trace_enabled) fprintf(stderr, "prepare-hd-copy\n");
        }
    }
    if (defer) awaiting_copy = 1;

    if (*waiting >= 0) {
        int peer = *waiting;
        *waiting = -1;
        rfbClientPtr client = rfbNewClient(screen, peer);
        if (!client) return 0;
        client->viewOnly = TRUE;
        client->clientGoneHook = disconnected;
        negotiating_layout = 1;
        client->clientFramebufferUpdateRequestHook = viewer_pull;
        viewer = peer;
        return request_next(channel, client, latest_export, AFTER_CONNECT);
    }
    return 0;
}

// Applying another scroll over an unsent CopyRect can force a full pixel
// update. Give the viewer up to one frame to request the pending copy, only
// when a new frame is already waiting. Also service disconnects immediately.
static int copy_request_ready(rfbClientPtr client, int peer, short events) {
    if (peer < 0 || !client || sraRgnEmpty(client->copyRegion)) return 0;
    struct pollfd request = {peer, POLLIN, 0};
    return events || poll(&request, 1, 16) > 0;
}

static int resume_capture(int channel, rfbClientPtr client) {
    // Retire a possible outstanding N on the same ordered channel, before
    // the next accept can send F. A reply already in flight is dropped by frame().
    if (cancel_pull) {
        cancel_pull = 0;
        return send(channel, "D", 1, MSG_NOSIGNAL) == 1 ? 0 : -1;
    }
    if (awaiting_copy && client) {
        if (!sraRgnEmpty(client->copyRegion)) return 0;
        awaiting_copy = 0;
        return request_next(channel, client, latest_export, COPY_DRAINED);
    }
    // Process the current update first. An unchanged frame leaves the
    // request outstanding, so keep sampling even without new socket data.
    if (!awaiting_pull || !client || sraRgnEmpty(client->requestedRegion)) return 0;
    if (!sraRgnEmpty(client->copyRegion) && region_pixels(client->requestedRegion) == 1) return 0;
    awaiting_pull = 0;
    return request_next(channel, client, latest_export, VIEWER_PULL);
}

// Keep the framebuffer address stable for LibVNCServer. Only the prefix
// containing current pixels survives a resize. After the last viewer has
// gone, frame() requires a fresh sealed full image before rfbNewClient().
// Run outside LibVNCServer callbacks. Encoder jobs have their own copies.
static void trim_framebuffer(rfbScreenInfoPtr screen, int waiting, size_t *retained) {
    const size_t keep = viewer < 0 && waiting < 0 && !screen->clientHead
        ? 0 : (size_t)screen->paddedWidthInBytes * screen->height;
    if (keep < *retained) {
        long page = sysconf(_SC_PAGESIZE);
        if (page > 0) {
            // The last partial page still contains valid pixels.
            size_t start = (keep + page - 1) / page * page;
            if (start < MAX_FRAME_BYTES)
                (void)madvise(screen->frameBuffer + start, MAX_FRAME_BYTES - start, MADV_DONTNEED);
        }
    }
    *retained = keep;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    int channel = atoi(argv[1]);
    umask(0077);
    int supervisor = atoi(argv[2]);
    int listener = listen_local(argv[3]);
    if (channel < 3 || supervisor < 3 || listener < 0) return 1;
    pid_t gateway = -1;
    int lifetime = -1;
    int count = 1;
    rfbScreenInfoPtr screen = rfbGetScreen(&count, argv, 1280, 800, 8, 3, 4);
    if (!screen) return 1;
    screen->frameBuffer = mmap(NULL, MAX_FRAME_BYTES, PROT_READ | PROT_WRITE,
                               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (screen->frameBuffer == MAP_FAILED) return 1;
    size_t retained = 0;
    screen->displayHook = track_scroll_damage;
    const char *trace = getenv("LUMA_TRACE_DELIVERY");
    trace_segments = trace && !strcmp(trace, "segments");
    trace_enabled = trace && !trace_segments;
    screen->displayFinishedHook = finish_delivery;
    screen->desktopName = "Luma Desktop";
    screen->port = screen->ipv6port = screen->httpPort = screen->http6Port = 0;
    screen->deferUpdateTime = 0;
    screen->maxClientWait = 3000;
    screen->alwaysShared = TRUE;
    rfbSetCursor(screen, NULL);
    register_cursor();
    register_strip();
    register_webp();
    rfbInitServer(screen);
    int waiting = -1;
    for (;;) {
        struct pollfd pollset[] = {
            {viewer < 0 && waiting < 0 ? listener : -1, POLLIN, 0},
            {channel, POLLIN, 0},
            {viewer, POLLIN, 0},
            {supervisor, POLLIN, 0},
        };
        if (!dense_pending && dense.pixels) discard_dense();
        if (!text_pending && text_job.count) discard_text();
        int timeout = ((!dense_pending && dense.running) || (!text_pending && text_job.running)) ? 50 : -1;
        if (background_due && screen->clientHead && !scroll_quality(screen->clientHead)) {
            int64_t remaining = background_due - monotonic_ms();
            timeout = remaining > 0 ? (int)remaining : 0;
        }
        if (poll(pollset, 4, timeout) < 0) {
            if (errno == EINTR) continue;
            return 1;
        }
        // The private runtime is shared with desktop applications. A pathname
        // alone must not grant access. Only the supervisor's live gateway can
        // request a frame, even after a gateway restart or numeric PID reuse.
        if (pollset[3].revents) {
            if (lifetime >= 0) close(lifetime);
            lifetime = receive_fd(supervisor, &gateway, sizeof(gateway));
            if (lifetime < 0 || gateway <= 0) return 1;
        }
        if (pollset[0].revents) {
            int peer = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
            if (peer < 0) {
                if (errno == EINTR || errno == ECONNABORTED) continue;
                return 1;
            }
            struct ucred identity;
            socklen_t len = sizeof(identity);
            struct pollfd alive = {lifetime, POLLIN, 0};
            if (peer >= FD_SETSIZE || lifetime < 0 ||
                getsockopt(peer, SOL_SOCKET, SO_PEERCRED, &identity, &len) ||
                identity.uid != getuid() || identity.pid != gateway || poll(&alive, 1, 0) != 0) {
                close(peer);
            } else {
                waiting = peer;
                if (send(channel, "F", 1, MSG_NOSIGNAL) != 1) return 1;
            }
        }
        if (pollset[1].revents == POLLIN &&
            copy_request_ready(screen->clientHead, viewer, pollset[2].revents))
            rfbProcessEvents(screen, 0);
        if (pollset[1].revents && frame(channel, screen, &waiting)) return 1;
        // Queue timed damage before dispatch so an already pending pull
        // can drain it even when the desktop and socket are otherwise idle.
        if (background_due) refine_after_scroll(screen->clientHead);
        // The disappearing name hint may already have consumed the pull.
        // Read the next request before LibVNCServer encodes the pending damage.
        if (strip.pending && viewer >= 0 && pollset[2].revents) {
            rfbCheckFds(screen, 0);
            restore_strip(screen->clientHead);
        }
        if (viewer >= 0) rfbProcessEvents(screen, 0);
        if (viewer >= 0) send_cursor(screen->clientHead);
        if (!background_due) refine_after_scroll(screen->clientHead);
        if (resume_capture(channel, screen->clientHead)) return 1;
        trim_framebuffer(screen, waiting, &retained);
    }
}
