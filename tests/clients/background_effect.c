/* A real xdg-shell client exercising the standard background effect protocol. */
#define _GNU_SOURCE
#include <assert.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>

#include "background-effect-client.h"
#include "xdg-shell-client.h"

enum { WIDTH = 600, HEIGHT = 240 };
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm;
static struct wl_surface *surface;
static struct wl_buffer *buffer;
static struct ext_background_effect_manager_v1 *manager;
static struct ext_background_effect_surface_v1 *effect;
static int running = 1;

static void capability(void *data, struct ext_background_effect_manager_v1 *object, uint32_t flags)
{
    (void)data; (void)object;
    printf("capability %u\n", flags);
}
static const struct ext_background_effect_manager_v1_listener manager_events = { capability };

static void ping(void *data, struct xdg_wm_base *base, uint32_t serial)
{
    (void)data;
    xdg_wm_base_pong(base, serial);
}
static const struct xdg_wm_base_listener wm_events = { ping };

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    (void)data; (void)version;
    if (!strcmp(interface, wl_compositor_interface.name))
        compositor = wl_registry_bind(registry, name, &wl_compositor_interface, 3);
    else if (!strcmp(interface, wl_shm_interface.name))
        shm = wl_registry_bind(registry, name, &wl_shm_interface, 1);
    else if (!strcmp(interface, xdg_wm_base_interface.name)) {
        wm = wl_registry_bind(registry, name, &xdg_wm_base_interface, 1);
        xdg_wm_base_add_listener(wm, &wm_events, NULL);
    } else if (!strcmp(interface, ext_background_effect_manager_v1_interface.name)) {
        manager = wl_registry_bind(registry, name, &ext_background_effect_manager_v1_interface, 1);
        ext_background_effect_manager_v1_add_listener(manager, &manager_events, NULL);
    }
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data; (void)registry; (void)name;
}
static const struct wl_registry_listener registry_events = { global, global_remove };

static void configure(void *data, struct xdg_surface *xdg, uint32_t serial)
{
    (void)data;
    xdg_surface_ack_configure(xdg, serial);
    xdg_surface_set_window_geometry(xdg, 0, 0, WIDTH, HEIGHT);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, WIDTH, HEIGHT);
    wl_surface_commit(surface);
}
static const struct xdg_surface_listener surface_events = { configure };

static void top_configure(void *data, struct xdg_toplevel *top, int32_t w, int32_t h,
                          struct wl_array *states)
{
    (void)data; (void)top; (void)w; (void)h; (void)states;
}
static void top_close(void *data, struct xdg_toplevel *top)
{
    (void)data; (void)top;
    running = 0;
}
static const struct xdg_toplevel_listener top_events = {
    .configure = top_configure, .close = top_close,
};

static struct wl_buffer *paint(void)
{
    size_t size = WIDTH*HEIGHT*4;
    int fd = memfd_create("luma-background-effect", MFD_CLOEXEC);
    assert(fd >= 0 && ftruncate(fd, size) == 0);
    uint32_t *pixels = mmap(NULL, size, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0);
    assert(pixels != MAP_FAILED);
    for (size_t i = 0; i < size/4; ++i)
        pixels[i] = 0x603c5058;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, size);
    struct wl_buffer *buf = wl_shm_pool_create_buffer(pool, 0, WIDTH, HEIGHT, WIDTH*4,
                                                      WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool);
    munmap(pixels, size);
    close(fd);
    return buf;
}

static void command(const char *line)
{
    if (!strcmp(line, "stage")) {
        if (!effect)
            effect = ext_background_effect_manager_v1_get_background_effect(manager, surface);
        struct wl_region *region = wl_compositor_create_region(compositor);
        wl_region_add(region, -4096, 20, 8192, 100);
        wl_region_subtract(region, 230, 60, 140, 24);
        ext_background_effect_surface_v1_set_blur_region(effect, region);
        wl_region_destroy(region);
    } else if (!strcmp(line, "fill")) {
        assert(effect);
        struct wl_region *region = wl_compositor_create_region(compositor);
        wl_region_add(region, 0, 0, WIDTH, HEIGHT);
        ext_background_effect_surface_v1_set_blur_region(effect, region);
        wl_region_destroy(region);
    } else if (!strcmp(line, "oversized")) {
        assert(effect);
        struct wl_region *region = wl_compositor_create_region(compositor);
        for (int i = 0; i < 40; ++i)
            wl_region_add(region, i, 20, 600, 100);
        ext_background_effect_surface_v1_set_blur_region(effect, region);
        wl_region_destroy(region);
    } else if (!strcmp(line, "clear")) {
        assert(effect);
        ext_background_effect_surface_v1_set_blur_region(effect, NULL);
    } else if (!strcmp(line, "destroy")) {
        assert(effect);
        ext_background_effect_surface_v1_destroy(effect);
        effect = NULL;
    } else if (!strcmp(line, "duplicate")) {
        assert(effect);
        ext_background_effect_manager_v1_get_background_effect(manager, surface);
    } else if (!strcmp(line, "commit")) {
        wl_surface_commit(surface);
    } else if (!strcmp(line, "quit")) {
        running = 0;
    } else {
        abort();
    }
    if (wl_display_roundtrip(display) < 0)
        exit(2);
    printf("done %s\n", line);
}

int main(void)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    display = wl_display_connect(NULL);
    assert(display);
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_events, NULL);
    assert(wl_display_roundtrip(display) >= 0);
    assert(compositor && wm && shm && manager);
    surface = wl_compositor_create_surface(compositor);
    buffer = paint();
    struct xdg_surface *xdg = xdg_wm_base_get_xdg_surface(wm, surface);
    xdg_surface_add_listener(xdg, &surface_events, NULL);
    struct xdg_toplevel *top = xdg_surface_get_toplevel(xdg);
    xdg_toplevel_add_listener(top, &top_events, NULL);
    xdg_toplevel_set_app_id(top, "org.luma.BackgroundEffectProbe");
    xdg_toplevel_set_title(top, "Background Effect Probe");
    wl_surface_commit(surface);
    assert(wl_display_roundtrip(display) >= 0);

    struct pollfd fds[] = {
        { .fd = wl_display_get_fd(display), .events = POLLIN },
        { .fd = STDIN_FILENO, .events = POLLIN },
    };
    char line[64];
    while (running && wl_display_dispatch_pending(display) >= 0) {
        assert(wl_display_flush(display) >= 0);
        if (poll(fds, 2, -1) < 0)
            break;
        if ((fds[0].revents & POLLIN) && wl_display_dispatch(display) < 0)
            break;
        if ((fds[0].revents & (POLLERR|POLLHUP)) || (fds[1].revents & (POLLERR|POLLHUP)))
            break;
        if ((fds[1].revents & POLLIN) && fgets(line, sizeof line, stdin)) {
            line[strcspn(line, "\n")] = 0;
            command(line);
        }
    }
    wl_display_disconnect(display);
    return 0;
}
