/* Hold real xdg-shell configures and commit selected sizes on command. */
#define _GNU_SOURCE
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <poll.h>
#include <signal.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client.h"

enum action { NONE, RESIZE, MOVE };
enum commit_mode { MATCH_CONFIGURE, ACK_WITH_OLD_SIZE, ATTACH_AFTER_ACK };

struct configuration {
    uint32_t serial;
    int width, height;
    bool resizing;
};

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct wl_pointer *pointer;
static struct xdg_wm_base *wm;
static struct wl_surface *surface;
static struct xdg_surface *xdg;
static struct xdg_toplevel *top;
static const char *destination;
static int width = 600, height = 400;
static struct configuration pending, configs[128];
static enum action next_action;
static int edge, sequence, count, final_index = -1;
static bool armed, seen_resize, focused;
static uint32_t press_serial, last_commit;

static void save(void)
{
    char temporary[4096];
    if (snprintf(temporary, sizeof temporary, "%s.tmp", destination) >= (int)sizeof temporary)
        abort();
    FILE *out = fopen(temporary, "w");
    if (!out)
        abort();
    fprintf(out, "{\"pid\":%d,\"sequence\":%d,\"width\":%d,\"height\":%d,"
                 "\"pointer\":%s,\"press_serial\":%u,\"last_commit\":%u,"
                 "\"final_index\":%d,\"configures\":[",
            getpid(), sequence, width, height, focused ? "true" : "false",
            press_serial, last_commit, final_index);
    for (int i = 0; i < count; i++) {
        struct configuration c = configs[i];
        fprintf(out, "%s{\"serial\":%u,\"width\":%d,\"height\":%d,\"resizing\":%s}",
                i ? "," : "", c.serial, c.width, c.height, c.resizing ? "true" : "false");
    }
    fputs("]}\n", out);
    if (fclose(out) || rename(temporary, destination))
        abort();
}

static void release_buffer(void *data, struct wl_buffer *buffer)
{
    (void)data;
    wl_buffer_destroy(buffer);
}

static const struct wl_buffer_listener buffer_listener = { .release = release_buffer };

static void commit(struct configuration c, enum commit_mode mode)
{
    if (mode != ACK_WITH_OLD_SIZE && c.width > 0)
        width = c.width;
    if (mode != ACK_WITH_OLD_SIZE && c.height > 0)
        height = c.height;
    if (width > 4096 || height > 4096)
        abort();

    size_t size = (size_t)width * height * 4;
    int fd = memfd_create("luma-resize-timing", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, size))
        abort();
    uint32_t *pixels = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED)
        abort();
    for (size_t i = 0; i < size / 4; i++)
        pixels[i] = 0xff4979e6;

    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, size);
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(
        pool, 0, width, height, width * 4, WL_SHM_FORMAT_ARGB8888);
    wl_buffer_add_listener(buffer, &buffer_listener, NULL);
    wl_shm_pool_destroy(pool);
    munmap(pixels, size);
    close(fd);

    if (mode != ATTACH_AFTER_ACK) {
        xdg_surface_ack_configure(xdg, c.serial);
        last_commit = c.serial;
    } else if (c.serial != last_commit) {
        abort();
    }
    xdg_surface_set_window_geometry(xdg, 0, 0,
                                    c.width > 0 ? c.width : width,
                                    c.height > 0 ? c.height : height);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, width, height);
    wl_surface_commit(surface);
}

static void configure(void *data, struct xdg_surface *s, uint32_t serial)
{
    (void)data;
    (void)s;
    pending.serial = serial;
    if (!armed) {
        commit(pending, MATCH_CONFIGURE);
    } else {
        if (count >= (int)(sizeof configs / sizeof configs[0]))
            abort();
        configs[count] = pending;
        if (pending.resizing)
            seen_resize = true;
        else if (seen_resize && final_index < 0)
            final_index = count;
        count++;
    }
    save();
}

static const struct xdg_surface_listener surface_listener = { .configure = configure };

static void top_configure(void *data, struct xdg_toplevel *t, int32_t w, int32_t h,
                          struct wl_array *states)
{
    (void)data;
    (void)t;
    pending = (struct configuration){ .width = w, .height = h };
    uint32_t *state;
    wl_array_for_each(state, states) {
        if (*state == XDG_TOPLEVEL_STATE_RESIZING)
            pending.resizing = true;
    }
}

static void top_close(void *data, struct xdg_toplevel *t)
{
    (void)data;
    (void)t;
}

static const struct xdg_toplevel_listener top_listener = {
    .configure = top_configure,
    .close = top_close,
};

static void enter(void *data, struct wl_pointer *p, uint32_t serial, struct wl_surface *s,
                  wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)p; (void)serial; (void)x; (void)y;
    focused = s == surface;
    save();
}

static void leave(void *data, struct wl_pointer *p, uint32_t serial, struct wl_surface *s)
{
    (void)data; (void)p; (void)serial; (void)s;
    focused = false;
    save();
}

static void motion(void *data, struct wl_pointer *p, uint32_t time, wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)p; (void)time; (void)x; (void)y;
}

static void button(void *data, struct wl_pointer *p, uint32_t serial, uint32_t time,
                   uint32_t code, uint32_t state)
{
    (void)data; (void)p; (void)time;
    if (!focused || code != 0x110 || state != WL_POINTER_BUTTON_STATE_PRESSED)
        return;
    press_serial = serial;
    if (next_action == RESIZE)
        xdg_toplevel_resize(top, seat, serial, edge);
    else if (next_action == MOVE)
        xdg_toplevel_move(top, seat, serial);
    next_action = NONE;
    save();
}

static void axis(void *data, struct wl_pointer *p, uint32_t time, uint32_t name, wl_fixed_t value)
{
    (void)data; (void)p; (void)time; (void)name; (void)value;
}

static const struct wl_pointer_listener pointer_listener = {
    .enter = enter, .leave = leave, .motion = motion, .button = button, .axis = axis,
};

static void capabilities(void *data, struct wl_seat *s, uint32_t caps)
{
    (void)data;
    if ((caps & WL_SEAT_CAPABILITY_POINTER) && !pointer) {
        pointer = wl_seat_get_pointer(s);
        wl_pointer_add_listener(pointer, &pointer_listener, NULL);
    }
}

static void seat_name(void *data, struct wl_seat *s, const char *name)
{
    (void)data; (void)s; (void)name;
}

static const struct wl_seat_listener seat_listener = {
    .capabilities = capabilities, .name = seat_name,
};

static void ping(void *data, struct xdg_wm_base *base, uint32_t serial)
{
    (void)data;
    xdg_wm_base_pong(base, serial);
}

static const struct xdg_wm_base_listener wm_listener = { .ping = ping };

static void global(void *data, struct wl_registry *r, uint32_t id, const char *name,
                   uint32_t version)
{
    (void)data;
    (void)version;
    if (!strcmp(name, "wl_compositor")) {
        compositor = wl_registry_bind(r, id, &wl_compositor_interface, 4);
    } else if (!strcmp(name, "wl_shm")) {
        shm = wl_registry_bind(r, id, &wl_shm_interface, 1);
    } else if (!strcmp(name, "wl_seat")) {
        seat = wl_registry_bind(r, id, &wl_seat_interface, 4);
        wl_seat_add_listener(seat, &seat_listener, NULL);
    } else if (!strcmp(name, "xdg_wm_base")) {
        wm = wl_registry_bind(r, id, &xdg_wm_base_interface, 1);
        xdg_wm_base_add_listener(wm, &wm_listener, NULL);
    }
}

static void removed(void *data, struct wl_registry *r, uint32_t id)
{
    (void)data; (void)r; (void)id;
}

static const struct wl_registry_listener registry_listener = {
    .global = global, .global_remove = removed,
};

static bool command(void)
{
    char line[80], name[24];
    int index;
    if (!fgets(line, sizeof line, stdin))
        return false;
    int fields = sscanf(line, "%23s %d", name, &index);
    if (fields == 1 && !strcmp(name, "quit"))
        return false;
    if (fields == 2 && !strcmp(name, "arm") && !armed) {
        armed = true;
        next_action = RESIZE;
        edge = index;
    } else if (fields == 1 && !strcmp(name, "move")) {
        next_action = MOVE;
    } else if (fields == 1 && !strcmp(name, "hold")) {
        armed = true;
    } else if (fields == 2 && index >= 0 && index < count) {
        if (!strcmp(name, "commit"))
            commit(configs[index], MATCH_CONFIGURE);
        else if (!strcmp(name, "ack-old"))
            commit(configs[index], ACK_WITH_OLD_SIZE);
        else if (!strcmp(name, "attach-acked"))
            commit(configs[index], ATTACH_AFTER_ACK);
        else
            abort();
    } else {
        abort();
    }
    if (wl_display_roundtrip(display) < 0)
        abort();
    sequence++;
    save();
    return true;
}

int main(void)
{
    pid_t parent = getppid();
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent)
        return 1;
    destination = getenv("LUMA_RESIZE_PROTOCOL_LOG");
    if (!destination)
        return 2;
    display = wl_display_connect(NULL);
    if (!display)
        return 3;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !wm || !seat)
        return 4;

    surface = wl_compositor_create_surface(compositor);
    xdg = xdg_wm_base_get_xdg_surface(wm, surface);
    xdg_surface_add_listener(xdg, &surface_listener, NULL);
    top = xdg_surface_get_toplevel(xdg);
    xdg_toplevel_add_listener(top, &top_listener, NULL);
    xdg_toplevel_set_title(top, "Luma resize timing");
    xdg_toplevel_set_app_id(top, "org.luma.ResizeTiming");
    wl_surface_commit(surface);
    save();

    for (;;) {
        while (wl_display_prepare_read(display)) {
            if (wl_display_dispatch_pending(display) < 0)
                return 5;
        }
        if (wl_display_flush(display) < 0) {
            wl_display_cancel_read(display);
            return 6;
        }
        struct pollfd fds[] = {{wl_display_get_fd(display), POLLIN, 0}, {STDIN_FILENO, POLLIN, 0}};
        if (poll(fds, 2, -1) < 0 || (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL))) {
            wl_display_cancel_read(display);
            return 7;
        }
        if (fds[0].revents & POLLIN) {
            if (wl_display_read_events(display) < 0)
                return 8;
        } else {
            wl_display_cancel_read(display);
        }
        if (wl_display_dispatch_pending(display) < 0)
            return 9;
        if ((fds[1].revents & (POLLIN | POLLHUP)) && !command())
            break;
    }
    xdg_toplevel_destroy(top);
    xdg_surface_destroy(xdg);
    wl_surface_destroy(surface);
    wl_display_disconnect(display);
    return 0;
}
