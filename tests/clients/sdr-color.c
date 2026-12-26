#define _GNU_SOURCE
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>
#include "color-management-v1-client.h"
#include "xdg-shell-client.h"

enum { WIDTH = 192, HEIGHT = 120, OUTPUTS = 8 };

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_subcompositor *subcompositor;
static struct wl_surface *child;
static struct wl_shm *shm;
static struct xdg_wm_base *shell;
static struct wp_color_manager_v1 *manager;
static uint32_t version, tf;
static unsigned capabilities;
static struct wl_surface *window;
static struct wp_color_management_surface_v1 *tag;
static struct wp_color_management_surface_feedback_v1 *feedback;
static bool configured;

struct output {
    uint32_t global;
    int32_t refresh;
    bool removed;
    char name[64];
    struct wl_output *wl;
    struct wp_color_management_output_v1 *color;
};

static struct output outputs[OUTPUTS];
static unsigned output_count;

static void intent(void *p, struct wp_color_manager_v1 *m, uint32_t value) {
    assert(value == WP_COLOR_MANAGER_V1_RENDER_INTENT_PERCEPTUAL);
    assert(!(capabilities & 1));
    capabilities |= 1;
}

static void feature(void *p, struct wp_color_manager_v1 *m, uint32_t value) {
    assert(value == WP_COLOR_MANAGER_V1_FEATURE_PARAMETRIC);
    assert(!(capabilities & 2));
    capabilities |= 2;
}

static void transfer(void *p, struct wp_color_manager_v1 *m, uint32_t value) {
    assert(value == tf && !(capabilities & 4));
    capabilities |= 4;
}

static void primaries(void *p, struct wp_color_manager_v1 *m, uint32_t value) {
    assert(value == WP_COLOR_MANAGER_V1_PRIMARIES_SRGB && !(capabilities & 8));
    capabilities |= 8;
}

static void manager_done(void *p, struct wp_color_manager_v1 *m) {
    assert(capabilities == 15);
    capabilities |= 16;
}

static const struct wp_color_manager_v1_listener manager_listener = {
    .supported_intent = intent, .supported_feature = feature,
    .supported_tf_named = transfer, .supported_primaries_named = primaries,
    .done = manager_done,
};

static void geometry(void *p, struct wl_output *o, int32_t x, int32_t y,
                     int32_t w, int32_t h, int32_t sub, const char *make,
                     const char *model, int32_t transform) {}
static void mode(void *p, struct wl_output *o, uint32_t flags, int32_t w, int32_t h, int32_t refresh) {
    if (flags & WL_OUTPUT_MODE_CURRENT)
        ((struct output *)p)->refresh = refresh;
}
static void output_done(void *p, struct wl_output *o) {}
static void scale(void *p, struct wl_output *o, int32_t factor) {}
static void name(void *p, struct wl_output *o, const char *name) {
    struct output *item = p;
    snprintf(item->name, sizeof(item->name), "%s", name);
}
static void output_description(void *p, struct wl_output *o, const char *name) {}

static const struct wl_output_listener output_listener = {
    .geometry = geometry, .mode = mode, .done = output_done, .scale = scale,
    .name = name, .description = output_description,
};

static void global(void *p, struct wl_registry *registry, uint32_t id,
                   const char *interface, uint32_t offered) {
    if (!strcmp(interface, wl_compositor_interface.name))
        compositor = wl_registry_bind(registry, id, &wl_compositor_interface, 4);
    else if (!strcmp(interface, wl_subcompositor_interface.name))
        subcompositor = wl_registry_bind(registry, id, &wl_subcompositor_interface, 1);
    else if (!strcmp(interface, wl_shm_interface.name))
        shm = wl_registry_bind(registry, id, &wl_shm_interface, 1);
    else if (!strcmp(interface, xdg_wm_base_interface.name))
        shell = wl_registry_bind(registry, id, &xdg_wm_base_interface, 1);
    else if (!strcmp(interface, wp_color_manager_v1_interface.name)) {
        assert(offered == 2);
        manager = wl_registry_bind(registry, id, &wp_color_manager_v1_interface, version);
        wp_color_manager_v1_add_listener(manager, &manager_listener, NULL);
    } else if (!strcmp(interface, wl_output_interface.name)) {
        assert(output_count < OUTPUTS && offered >= 4);
        struct output *item = &outputs[output_count++];
        item->global = id;
        item->wl = wl_registry_bind(registry, id, &wl_output_interface, 4);
        wl_output_add_listener(item->wl, &output_listener, item);
    }
}

static void global_remove(void *p, struct wl_registry *registry, uint32_t id) {
    for (unsigned i = 0; i < output_count; i++)
        if (outputs[i].global == id)
            outputs[i].removed = true;
}

static const struct wl_registry_listener registry_listener = {global, global_remove};

struct description {
    uint32_t identity;
    int failed;
    unsigned info;
};

static void image_failed(void *p, struct wp_image_description_v1 *i, uint32_t reason, const char *msg) {
    ((struct description *)p)->failed = (int)reason;
}
static void image_ready(void *p, struct wp_image_description_v1 *i, uint32_t identity) {
    assert(version == 1);
    ((struct description *)p)->identity = identity;
}
static void image_ready2(void *p, struct wp_image_description_v1 *i, uint32_t hi, uint32_t lo) {
    assert(version == 2 && hi == 0);
    ((struct description *)p)->identity = lo;
}
static const struct wp_image_description_v1_listener image_listener = {
    .failed = image_failed, .ready = image_ready, .ready2 = image_ready2,
};

static void check_xy(int32_t rx, int32_t ry, int32_t gx, int32_t gy,
                     int32_t bx, int32_t by, int32_t wx, int32_t wy) {
    assert(rx == 640000 && ry == 330000 && gx == 300000 && gy == 600000);
    assert(bx == 150000 && by == 60000 && wx == 312700 && wy == 329000);
}
static void info_xy(void *p, struct wp_image_description_info_v1 *i,
                    int32_t rx, int32_t ry, int32_t gx, int32_t gy,
                    int32_t bx, int32_t by, int32_t wx, int32_t wy) {
    check_xy(rx, ry, gx, gy, bx, by, wx, wy);
    ((struct description *)p)->info |= 1;
}
static void info_named(void *p, struct wp_image_description_info_v1 *i, uint32_t value) {
    assert(value == WP_COLOR_MANAGER_V1_PRIMARIES_SRGB);
    ((struct description *)p)->info |= 2;
}
static void info_transfer(void *p, struct wp_image_description_info_v1 *i, uint32_t value) {
    assert(value == tf);
    ((struct description *)p)->info |= 4;
}
static void info_luminances(void *p, struct wp_image_description_info_v1 *i,
                            uint32_t min, uint32_t max, uint32_t white) {
    assert(min == 2000 && max == 80 && white == 80);
    ((struct description *)p)->info |= 8;
}
static void info_target_xy(void *p, struct wp_image_description_info_v1 *i,
                           int32_t rx, int32_t ry, int32_t gx, int32_t gy,
                           int32_t bx, int32_t by, int32_t wx, int32_t wy) {
    check_xy(rx, ry, gx, gy, bx, by, wx, wy);
    ((struct description *)p)->info |= 16;
}
static void info_target_luminance(void *p, struct wp_image_description_info_v1 *i, uint32_t min, uint32_t max) {
    assert(min == 2000 && max == 80);
    ((struct description *)p)->info |= 32;
}
static void info_done(void *p, struct wp_image_description_info_v1 *i) {
    assert(((struct description *)p)->info == 63);
    ((struct description *)p)->info |= 64;
    wp_image_description_info_v1_destroy(i);
}
static const struct wp_image_description_info_v1_listener info_listener = {
    .done = info_done, .primaries = info_xy, .primaries_named = info_named,
    .tf_named = info_transfer, .luminances = info_luminances,
    .target_primaries = info_target_xy, .target_luminance = info_target_luminance,
};

static void sync_display(void) { assert(wl_display_roundtrip(display) >= 0); }

static void inspect(struct wp_image_description_v1 *image, int error, bool information) {
    struct description description = {.failed = -1};
    wp_image_description_v1_add_listener(image, &image_listener, &description);
    sync_display();
    assert(description.failed == error && description.identity == (error == -1 ? 1u : 0u));
    if (information) {
        struct wp_image_description_info_v1 *info = wp_image_description_v1_get_information(image);
        wp_image_description_info_v1_add_listener(info, &info_listener, &description);
        while (!(description.info & 64))
            assert(wl_display_dispatch(display) >= 0);
        assert(description.info == 127);
    }
}

static struct output *lookup(bool secondary, bool removed) {
    for (unsigned i = output_count; i > 0; i--)
        if (outputs[i-1].removed == removed &&
            !strcmp(outputs[i-1].name, secondary ? "winit-right" : "winit"))
            return &outputs[i-1];
    return NULL;
}

static void check_output(struct output *item, int error) {
    assert(item && item->refresh == 60000);
    if (!item->color)
        item->color = wp_color_manager_v1_get_output(manager, item->wl);
    struct wp_image_description_v1 *image = wp_color_management_output_v1_get_image_description(item->color);
    inspect(image, error, error == -1);
    wp_image_description_v1_destroy(image);
}

static struct wp_image_description_v1 *make_image(bool light_metadata) {
    struct wp_image_description_creator_params_v1 *p = wp_color_manager_v1_create_parametric_creator(manager);
    wp_image_description_creator_params_v1_set_tf_named(p, tf);
    wp_image_description_creator_params_v1_set_primaries_named(p, WP_COLOR_MANAGER_V1_PRIMARIES_SRGB);
    if (light_metadata)
        wp_image_description_creator_params_v1_set_max_cll(p, 70);
    return wp_image_description_creator_params_v1_create(p);
}

static void ping(void *p, struct xdg_wm_base *base, uint32_t serial) { xdg_wm_base_pong(base, serial); }
static const struct xdg_wm_base_listener xdg_listener = {.ping = ping};

static void configure_surface(void *p, struct xdg_surface *surface, uint32_t serial) {
    xdg_surface_ack_configure(surface, serial);
    *(bool *)p = true;
}
static const struct xdg_surface_listener surface_listener = {.configure = configure_surface};

static void configure_toplevel(void *p, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {}
static void close_toplevel(void *p, struct xdg_toplevel *t) {}
static const struct xdg_toplevel_listener toplevel_listener = {
    .configure = configure_toplevel, .close = close_toplevel,
};

static struct wl_buffer *paint_buffer(int width, int height, int left, int rest,
                                      enum wl_shm_format format, bool alpha_test) {
    const uint32_t samples[] = {0x115dc9, 0x32b647, 0xda462b, 0x040404, 0x808080, 0xf4e9de};
    size_t length = width * height * 4;
    int fd = memfd_create("luma-sdr-swatches", MFD_CLOEXEC);
    assert(fd >= 0 && ftruncate(fd, (off_t)length) == 0);
    uint32_t *pixels = mmap(NULL, length, PROT_WRITE, MAP_SHARED, fd, 0);
    assert(pixels != MAP_FAILED);
    for (int y = 0; y < height; y++)
        for (int x = 0; x < width; x++) {
            uint32_t rgb = samples[left < 0 ? 3*(y/60)+x/64 : (x < 48 ? left : rest)];
            // Zero represents transparent black in ARGB, opaque black in XRGB.
            pixels[y*width+x] = alpha_test ? (x < 96 ? 0xff000000 | rgb : 0) : rgb;
        }
    munmap(pixels, length);
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, (int)length);
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(pool, 0, width, height, width*4, format);
    wl_shm_pool_destroy(pool);
    close(fd);
    return buffer;
}

static struct wl_buffer *swatch_buffer(int width, int height, int left, int rest) {
    return paint_buffer(width, height, left, rest, WL_SHM_FORMAT_XRGB8888, false);
}

static void map_swatches(void) {
    struct wl_buffer *buffer = swatch_buffer(WIDTH, HEIGHT, -1, -1);
    window = wl_compositor_create_surface(compositor);
    struct xdg_surface *surface = xdg_wm_base_get_xdg_surface(shell, window);
    xdg_surface_add_listener(surface, &surface_listener, &configured);
    struct xdg_toplevel *toplevel = xdg_surface_get_toplevel(surface);
    xdg_toplevel_add_listener(toplevel, &toplevel_listener, NULL);
    xdg_toplevel_set_app_id(toplevel, "org.luma.SdrProbe");
    xdg_toplevel_set_title(toplevel, "SDR Swatches");
    wl_surface_commit(window);
    while (!configured)
        assert(wl_display_dispatch(display) >= 0);
    wl_surface_attach(window, buffer, 0, 0);
    wl_surface_damage(window, 0, 0, WIDTH, HEIGHT);
    wl_surface_commit(window);
    sync_display();
}

static void present(struct wl_buffer *buffer, int damaged_width, int height) {
    struct wl_surface *surface = child ? child : window;
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage_buffer(surface, 0, 0, damaged_width, height);
    wl_surface_commit(surface);
    if (child)
        wl_surface_commit(window);  // Apply each synchronized commit separately.
}

static void resize_burst(const char *command) {
    enum { BLUE, GREEN, RED };
    bool initial = !strcmp(command, "subsurface");
    bool partial = !strcmp(command, "partial");
    bool resize = partial || !strcmp(command, "full");
    assert(initial || resize || !strcmp(command, "stripe"));
    if (initial) {
        assert(!child && subcompositor);
        child = wl_compositor_create_surface(compositor);
        struct wl_subsurface *sub = wl_subcompositor_get_subsurface(subcompositor, child, window);
        wl_subsurface_set_sync(sub);
        wl_subsurface_set_position(sub, 16, 12);
    }
    int w = child ? 160 : WIDTH, h = child ? 96 : HEIGHT;
    int bw = child ? w : w+64, bh = child ? h+32 : h;
    bool stripe = partial || !strcmp(command, "stripe");
    struct wl_buffer *big = resize ? swatch_buffer(bw, bh, GREEN, GREEN) : NULL;
    struct wl_buffer *last = swatch_buffer(w, h, stripe ? RED : BLUE, partial ? GREEN : BLUE);
    // Flush setup before queuing B and A together. A partial A keeps B's green
    // outside the new red stripe. The older A texture has different pixels there.
    sync_display();
    if (big)
        present(big, bw, bh);
    present(last, stripe ? 48 : w, h);
}

static void alpha_pair(const char *command) {
    static struct wl_surface *rows[2];
    static struct wl_subsurface *subs[2];
    enum { BLUE, GREEN, RED, GRAY = 4 };
    bool start = !strcmp(command, "alpha-start");
    bool swap = !strcmp(command, "alpha-swap");
    bool hold = !strcmp(command, "alpha-hold");
    bool back = !strcmp(command, "alpha-return");
    assert(start || swap || hold || back || !strcmp(command, "alpha-stripe"));
    for (int i = 0; i < 2; i++) {
        if (start) {
            rows[i] = wl_compositor_create_surface(compositor);
            subs[i] = wl_subcompositor_get_subsurface(subcompositor, rows[i], window);
            wl_subsurface_set_sync(subs[i]);
            wl_subsurface_set_position(subs[i], 16, 12+48*i);
        }
        // Opposite initial formats exercise both cache directions in the same frame.
        enum wl_shm_format format = (i == 0) == (swap || hold) ? WL_SHM_FORMAT_ARGB8888 : WL_SHM_FORMAT_XRGB8888;
        int stripe = hold ? GRAY : (start || back ? RED : GREEN);
        struct wl_buffer *buffer = paint_buffer(160, 48, stripe, start ? BLUE : RED, format, true);
        wl_surface_attach(rows[i], buffer, 0, 0);
        wl_surface_damage_buffer(rows[i], 0, 0, start || swap ? 160 : 48, 48);
        // On return the opaque middle keeps the color from the swap, not the first frame.
        if (back) {
            // Require a redraw of the unchanged middle from texture storage.
            // Otherwise the previous on-screen red could hide a stale blue upload.
            wl_subsurface_set_position(subs[i], 24, 12+48*i);
            wl_surface_damage_buffer(rows[i], 96, 0, 64, 48);
        }
        wl_surface_commit(rows[i]);
    }
    wl_surface_commit(window);
}

static void protocol_error(const char *scenario) {
    struct wl_surface *plain = wl_compositor_create_surface(compositor);
    const struct wl_interface *interface = NULL;
    uint32_t code = UINT32_MAX;
    if (!strcmp(scenario, "duplicate")) {
        wp_color_manager_v1_get_surface(manager, plain);
        wp_color_manager_v1_get_surface(manager, plain);
        interface = &wp_color_manager_v1_interface;
        code = WP_COLOR_MANAGER_V1_ERROR_SURFACE_EXISTS;
    } else if (!strcmp(scenario, "inert")) {
        struct wp_color_management_surface_v1 *surface = wp_color_manager_v1_get_surface(manager, plain);
        wl_surface_destroy(plain);
        wp_color_management_surface_v1_unset_image_description(surface);
        interface = &wp_color_management_surface_v1_interface;
        code = WP_COLOR_MANAGEMENT_SURFACE_V1_ERROR_INERT;
    } else if (!strcmp(scenario, "hdr")) {
        struct wp_image_description_creator_params_v1 *p = wp_color_manager_v1_create_parametric_creator(manager);
        wp_image_description_creator_params_v1_set_tf_named(p, WP_COLOR_MANAGER_V1_TRANSFER_FUNCTION_ST2084_PQ);
        interface = &wp_image_description_creator_params_v1_interface;
        code = WP_IMAGE_DESCRIPTION_CREATOR_PARAMS_V1_ERROR_INVALID_TF;
    } else if (!strcmp(scenario, "information")) {
        struct wp_image_description_v1 *image = make_image(false);
        inspect(image, -1, false);
        wp_image_description_v1_get_information(image);
        interface = &wp_image_description_v1_interface;
        code = WP_IMAGE_DESCRIPTION_V1_ERROR_NO_INFORMATION;
    }
    assert(interface && wl_display_roundtrip(display) == -1);
    const struct wl_interface *received = NULL;
    assert(wl_display_get_protocol_error(display, &received, NULL) == code && received == interface);
    puts("protocol-error-ok");
}

int main(int argc, char **argv) {
    assert(argc >= 2 && (!strcmp(argv[1], "1") || !strcmp(argv[1], "2")));
    setvbuf(stdout, NULL, _IOLBF, 0);
    version = *argv[1] == '1' ? 1 : 2;
    tf = version == 1 ? WP_COLOR_MANAGER_V1_TRANSFER_FUNCTION_SRGB
                      : WP_COLOR_MANAGER_V1_TRANSFER_FUNCTION_COMPOUND_POWER_2_4;
    display = wl_display_connect(NULL);
    assert(display);
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    sync_display();
    sync_display();
    assert(compositor && shm && shell && manager && capabilities == 31);
    xdg_wm_base_add_listener(shell, &xdg_listener, NULL);
    if (argc == 3) {
        protocol_error(argv[2]);
        wl_display_disconnect(display);
        return 0;
    }

    struct output *left = lookup(false, false);
    struct output *right = lookup(true, false);
    check_output(left, -1);
    if (right) {
        check_output(right, -1);
        wl_output_release(right->wl);
        right->wl = NULL;
        check_output(right, -1);
    }
    struct wp_image_description_v1 *unsupported = make_image(true);
    inspect(unsupported, WP_IMAGE_DESCRIPTION_V1_CAUSE_UNSUPPORTED, false);
    wp_image_description_v1_destroy(unsupported);

    map_swatches();
    tag = wp_color_manager_v1_get_surface(manager, window);
    feedback = wp_color_manager_v1_get_surface_feedback(manager, window);
    struct wp_image_description_v1 *preferred =
        wp_color_management_surface_feedback_v1_get_preferred_parametric(feedback);
    inspect(preferred, -1, true);
    wp_image_description_v1_destroy(preferred);
    puts("ready");

    char command[64];
    while (fgets(command, sizeof(command), stdin)) {
        command[strcspn(command, "\n")] = '\0';
        sync_display();
        if (!strcmp(command, "set")) {
            struct wp_image_description_v1 *image = make_image(false);
            inspect(image, -1, false);
            wp_color_management_surface_v1_set_image_description(tag, image, WP_COLOR_MANAGER_V1_RENDER_INTENT_PERCEPTUAL);
            wp_image_description_v1_destroy(image);
        } else if (!strcmp(command, "clear")) {
            wp_color_management_surface_v1_unset_image_description(tag);
        } else if (!strcmp(command, "rebind")) {
            wp_color_management_surface_v1_destroy(tag);
            tag = wp_color_manager_v1_get_surface(manager, window);
        } else if (!strcmp(command, "commit")) {
            wl_surface_commit(window);
        } else if (!strcmp(command, "remove")) {
            assert(right && right->removed);
            check_output(left, -1);
            check_output(right, WP_IMAGE_DESCRIPTION_V1_CAUSE_NO_OUTPUT);
        } else if (!strcmp(command, "reconnect")) {
            sync_display();
            assert(right && right->removed && lookup(true, false) != right);
            check_output(right, WP_IMAGE_DESCRIPTION_V1_CAUSE_NO_OUTPUT);
            check_output(lookup(true, false), -1);
        } else if (!strncmp(command, "alpha-", 6)) {
            assert(subcompositor);
            alpha_pair(command);
        } else
            resize_burst(command);
        sync_display();
        puts(command);
    }
    wl_display_disconnect(display);
    return 0;
}
