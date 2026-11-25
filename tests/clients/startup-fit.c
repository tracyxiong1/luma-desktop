/* Delay the replacement of an oversized Wayland buffer after a resize. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <poll.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client.h"

static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *shell;
static struct wl_surface *surface;
static struct xdg_surface *xdg;
static struct wl_buffer *buffer;
static int width, height;
static int drawn_width, drawn_height;
static bool first_buffer, waiting, replacement_ready, draw_allowed, remapping;
static bool replaced;

static void frame_done(void *data, struct wl_callback *callback, uint32_t time)
{
    (void)data;
    (void)time;
    wl_callback_destroy(callback);
    replacement_ready = true;
}

static const struct wl_callback_listener frame_listener = {.done = frame_done};

static void draw(int w, int h)
{
    drawn_width = w;
    drawn_height = h;
    int length = w * h * 4;
    int fd = memfd_create("startup-fit", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, length) < 0)
        abort();
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, length);
    if (buffer)
        wl_buffer_destroy(buffer);
    buffer = wl_shm_pool_create_buffer(pool, 0, w, h, w * 4, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    close(fd);
    xdg_surface_set_window_geometry(xdg, 0, 0, w, h);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, w, h);
    wl_surface_commit(surface);
}

static void configure_surface(void *data, struct xdg_surface *object, uint32_t serial)
{
    (void)data;
    xdg_surface_ack_configure(object, serial);
    if (!first_buffer) {
        first_buffer = true;
        draw(remapping ? 500 : 900, remapping ? 300 : 620);
    } else if (replaced && width > 0 && height > 0) {
        if (width != drawn_width || height != drawn_height)
            draw(width, height);
    } else if (width > 0 && height > 0 && (waiting || width < 900 || height < 620)) {
        if (!waiting) {
            waiting = true;
            wl_callback_add_listener(wl_surface_frame(surface), &frame_listener, NULL);
        }
        xdg_surface_set_window_geometry(object, 0, 0, width, height);
        wl_surface_commit(surface);
        puts("stale buffer committed");
        fflush(stdout);
    }
}

static void configure_top(void *data, struct xdg_toplevel *top, int32_t w, int32_t h,
                          struct wl_array *states)
{
    (void)data;
    (void)top;
    (void)states;
    width = w;
    height = h;
}

static void ping(void *data, struct xdg_wm_base *wm, uint32_t serial)
{
    (void)data;
    xdg_wm_base_pong(wm, serial);
}

static void global(void *data, struct wl_registry *registry, uint32_t id,
                   const char *name, uint32_t version)
{
    (void)data;
    (void)version;
    if (!strcmp(name, "wl_compositor"))
        compositor = wl_registry_bind(registry, id, &wl_compositor_interface, 1);
    else if (!strcmp(name, "wl_shm"))
        shm = wl_registry_bind(registry, id, &wl_shm_interface, 1);
    else if (!strcmp(name, "xdg_wm_base"))
        shell = wl_registry_bind(registry, id, &xdg_wm_base_interface, 1);
}

static const struct wl_registry_listener registry_listener = {.global = global};
static const struct xdg_wm_base_listener shell_listener = {.ping = ping};
static const struct xdg_surface_listener surface_listener = {.configure = configure_surface};
static const struct xdg_toplevel_listener top_listener = {.configure = configure_top};

int main(int argc, char **argv)
{
    int commands = argc == 2 ? open(argv[1], O_RDONLY | O_NONBLOCK) : -1;
    struct wl_display *display = wl_display_connect(NULL);
    if (!display || commands < 0)
        return 1;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !shell)
        return 2;
    xdg_wm_base_add_listener(shell, &shell_listener, NULL);
    surface = wl_compositor_create_surface(compositor);
    xdg = xdg_wm_base_get_xdg_surface(shell, surface);
    xdg_surface_add_listener(xdg, &surface_listener, NULL);
    struct xdg_toplevel *top = xdg_surface_get_toplevel(xdg);
    xdg_toplevel_add_listener(top, &top_listener, NULL);
    xdg_toplevel_set_app_id(top, "org.luma.StartupFitProbe");
    wl_surface_commit(surface);

    struct pollfd fds[] = {{wl_display_get_fd(display), POLLIN, 0}, {commands, POLLIN, 0}};
    for (;;) {
        if (wl_display_dispatch_pending(display) < 0 || wl_display_flush(display) < 0 || poll(fds, 2, -1) < 0)
            return 3;
        if (fds[0].revents && wl_display_dispatch(display) < 0)
            return 4;
        if (fds[1].revents) {
            char command;
            if (read(commands, &command, 1) != 1 || command == 'q')
                break;
            switch (command) {
            case 'f':
                if (!waiting || width < 1 || height < 1)
                    return 5;
                draw_allowed = true;
                break;
            case 'u':
                wl_surface_attach(surface, NULL, 0, 0);
                wl_surface_commit(surface);
                break;
            case 'r':
                first_buffer = false;
                remapping = true;
                xdg_toplevel_set_app_id(top, "org.luma.StartupFitProbe");
                wl_surface_commit(surface);
                break;
            default:
                return 5;
            }
        }
        if (draw_allowed && replacement_ready) {
            draw_allowed = false;
            replaced = true;
            draw(width, height);
        }
    }
    xdg_toplevel_destroy(top);
    xdg_surface_destroy(xdg);
    wl_surface_destroy(surface);
    wl_display_flush(display);
    wl_display_disconnect(display);
    close(commands);
    return 0;
}
