/* One ordinary Wayland data device, a toplevel, an ungrabbed popup and a subsurface.
 * The driver controls surface changes only. Only a real wl_data_device.drop reads data. */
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

struct view {
    struct wl_surface *wl;
    struct xdg_surface *xdg;
    struct wl_buffer *buffer;
    int width, height;
};
static struct view root = {.width=480, .height=320}, popup, child;
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_subcompositor *subcompositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct xdg_wm_base *wm;
static struct wl_data_device_manager *manager;
static struct wl_data_offer *active;
static struct xdg_popup *role;
static struct wl_subsurface *sub;
static const char *payload;
static const char mime[] = "text/uri-list";

static void format(void *d, struct wl_data_offer *o, const char *type) {
    (void)d;
    /* Mark only this offer. Clipboard traffic may use the same device. */
    if (!strcmp(type, mime)) wl_data_offer_set_user_data(o, o);
}
static void action(void *d, struct wl_data_offer *o, uint32_t value) {
    (void)d; (void)o; (void)value;
}
static const struct wl_data_offer_listener formats = {.offer=format, .source_actions=action, .action=action};
static void offer(void *d, struct wl_data_device *v, struct wl_data_offer *o) {
    (void)d; (void)v;
    wl_data_offer_add_listener(o, &formats, NULL);
}
static void enter(void *d, struct wl_data_device *v, uint32_t serial, struct wl_surface *surface,
                  wl_fixed_t x, wl_fixed_t y, struct wl_data_offer *o) {
    (void)d; (void)v;
    if (!o || wl_data_offer_get_user_data(o) != o || active) exit(10);
    active = o;
    wl_data_offer_accept(o, serial, mime);
    wl_data_offer_set_actions(o, WL_DATA_DEVICE_MANAGER_DND_ACTION_COPY, WL_DATA_DEVICE_MANAGER_DND_ACTION_COPY);
    const char *name = surface == root.wl ? "root" : surface == popup.wl ? "popup" :
                       surface == child.wl ? "child" : "unknown";
    printf("enter %s %d %d\n", name, wl_fixed_to_int(x), wl_fixed_to_int(y));
}
static void leave(void *d, struct wl_data_device *v) {
    (void)d; (void)v;
    if (active) wl_data_offer_destroy(active);
    active = NULL;
    puts("leave");
}
static void motion(void *d, struct wl_data_device *v, uint32_t t, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)v; (void)t; (void)x; (void)y;
}
static void selection(void *d, struct wl_data_device *v, struct wl_data_offer *o) {
    (void)d; (void)v;
    if (o) wl_data_offer_destroy(o);
}
static void drop(void *d, struct wl_data_device *v) {
    (void)d; (void)v;
    puts("drop");
    int fds[2];
    if (!active || pipe2(fds, O_CLOEXEC)) exit(11);
    wl_data_offer_receive(active, mime, fds[1]);
    close(fds[1]);
    if (wl_display_flush(display) < 0) exit(12);
    char bytes[8192], expected[8192];
    size_t total = 0;
    for (;;) {
        struct pollfd p = {fds[0], POLLIN, 0};
        if (total == sizeof(bytes) || poll(&p, 1, 2500) != 1) exit(13);
        ssize_t n = read(fds[0], bytes + total, sizeof(bytes) - total);
        if (n < 0) exit(14);
        if (!n) break;
        total += (size_t)n;
    }
    close(fds[0]);
    FILE *f = fopen(payload, "rb");
    if (!f || !total || fread(expected, 1, sizeof(expected), f) != total ||
        memcmp(bytes, expected, total)) exit(15);
    fclose(f);
    wl_data_offer_finish(active);
    wl_data_offer_destroy(active);
    active = NULL;
    printf("read %zu\n", total);
}
static const struct wl_data_device_listener device = {
    .data_offer=offer, .enter=enter, .leave=leave, .motion=motion, .drop=drop, .selection=selection
};

static void ping(void *d, struct xdg_wm_base *base, uint32_t serial) {
    (void)d; xdg_wm_base_pong(base, serial);
}
static const struct xdg_wm_base_listener wm_events = {.ping=ping};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t version) {
    (void)d;
#define BIND(type, field, ver) \
    if (!strcmp(name, #type) && version >= ver) field = wl_registry_bind(r, id, &type##_interface, ver)
    BIND(wl_compositor, compositor, 4);
    BIND(wl_subcompositor, subcompositor, 1);
    BIND(wl_shm, shm, 1);
    BIND(wl_seat, seat, 1);
    BIND(wl_data_device_manager, manager, 3);
    BIND(xdg_wm_base, wm, 3);
#undef BIND
}
static void removed(void *d, struct wl_registry *r, uint32_t id) { (void)d; (void)r; (void)id; }
static const struct wl_registry_listener globals = {.global=global, .global_remove=removed};

static void draw(struct view *s) {
    int fd = memfd_create("xdnd-site", MFD_CLOEXEC);
    int bytes = s->width * s->height * 4;
    if (fd < 0 || ftruncate(fd, bytes)) exit(16);
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, bytes);
    if (s->buffer) wl_buffer_destroy(s->buffer);
    s->buffer = wl_shm_pool_create_buffer(pool, 0, s->width, s->height, s->width * 4, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    close(fd);
    wl_surface_attach(s->wl, s->buffer, 0, 0);
    wl_surface_damage(s->wl, 0, 0, s->width, s->height);
    wl_surface_commit(s->wl);
}
static void configured(void *d, struct xdg_surface *surface, uint32_t serial) {
    xdg_surface_ack_configure(surface, serial);
    draw(d);
}
static const struct xdg_surface_listener surface_events = {.configure=configured};
static void setup(struct view *v) {
    v->wl = wl_compositor_create_surface(compositor);
    v->xdg = xdg_wm_base_get_xdg_surface(wm, v->wl);
    xdg_surface_add_listener(v->xdg, &surface_events, v);
}
static void size(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {
    (void)d; (void)t; (void)states;
    if (w > 0 && h > 0 && w <= 4096 && h <= 4096) { root.width = w; root.height = h; }
}
static void quit(void *d, struct xdg_toplevel *t) { (void)d; (void)t; exit(17); }
static const struct xdg_toplevel_listener top_events = {.configure=size, .close=quit};
static void geometry(void *d, struct xdg_popup *p, int32_t x, int32_t y, int32_t w, int32_t h) {
    (void)d; (void)p;
    if (w <= 0 || w > 512 || h <= 0 || h > 512) exit(18);
    popup.width = w; popup.height = h;
    printf("popup %d %d %d %d\n", x, y, w, h);
}
static void done(void *d, struct xdg_popup *p) { (void)d; (void)p; exit(19); }
static void repositioned(void *d, struct xdg_popup *p, uint32_t token) {
    (void)d; (void)p; printf("repositioned %u\n", token);
}
static const struct xdg_popup_listener popup_events = {
    .configure=geometry, .popup_done=done, .repositioned=repositioned
};
/* The input-transparent hint extends beyond the parent's right edge. Both real
 * popup sizes fit inside the parent and keep the same target origin. */
static void show(bool hint, bool resize) {
    struct xdg_positioner *pos = xdg_wm_base_create_positioner(wm);
    xdg_positioner_set_size(pos, resize ? 124 : 144, 120);
    xdg_positioner_set_anchor_rect(pos, root.width - (hint ? 110 : 200), 86, 8, 8);
    xdg_positioner_set_anchor(pos, XDG_POSITIONER_ANCHOR_RIGHT);
    xdg_positioner_set_gravity(pos, XDG_POSITIONER_GRAVITY_RIGHT);
    if (resize) {
        xdg_popup_reposition(role, pos, 1);
    } else {
        setup(&popup);
        role = xdg_surface_get_popup(popup.xdg, root.xdg, pos);
        xdg_popup_add_listener(role, &popup_events, NULL);
        if (hint) {
            struct wl_region *empty = wl_compositor_create_region(compositor);
            wl_surface_set_input_region(popup.wl, empty);
            wl_region_destroy(empty);
        }
        wl_surface_commit(popup.wl);
    }
    xdg_positioner_destroy(pos);
}
static void command(const char *op) {
    if (!strcmp(op, "hint")) show(true, false);
    else if (!strcmp(op, "popup")) show(false, false);
    else if (!strcmp(op, "resize")) show(false, true);
    else if (!strcmp(op, "close")) {
        xdg_popup_destroy(role);
        xdg_surface_destroy(popup.xdg);
        wl_surface_destroy(popup.wl);
        wl_buffer_destroy(popup.buffer);
        popup = (struct view){0};
    } else if (!strcmp(op, "child")) {
        child = (struct view){.wl=wl_compositor_create_surface(compositor), .width=78, .height=60};
        sub = wl_subcompositor_get_subsurface(subcompositor, child.wl, popup.wl);
        wl_subsurface_set_position(sub, 20, 28);
        draw(&child);
        wl_surface_commit(popup.wl);
    } else if (!strcmp(op, "remove")) {
        wl_subsurface_destroy(sub);
        wl_surface_destroy(child.wl);
        wl_buffer_destroy(child.buffer);
        child = (struct view){0};
        wl_surface_commit(popup.wl);
    } else if (strcmp(op, "sync")) exit(20);
    /* First wait for configure, then for the corresponding surface commit. */
    if (wl_display_roundtrip(display) < 0 || wl_display_roundtrip(display) < 0) exit(21);
    printf("done %s\n", op);
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    setvbuf(stdout, NULL, _IOLBF, 0);
    payload = argv[1];
    display = wl_display_connect(NULL);
    if (!display) return 3;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &globals, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !subcompositor || !shm || !seat || !manager || !wm) return 4;
    xdg_wm_base_add_listener(wm, &wm_events, NULL);
    struct wl_data_device *data = wl_data_device_manager_get_data_device(manager, seat);
    wl_data_device_add_listener(data, &device, NULL);
    setup(&root);
    struct xdg_toplevel *top = xdg_surface_get_toplevel(root.xdg);
    xdg_toplevel_add_listener(top, &top_events, NULL);
    xdg_toplevel_set_title(top, "XDND Site Probe");
    xdg_toplevel_set_app_id(top, "org.luma.XdndSiteProbe");
    wl_surface_commit(root.wl);
    for (;;) {
        while (wl_display_prepare_read(display)) if (wl_display_dispatch_pending(display) < 0) return 5;
        if (wl_display_flush(display) < 0) return 6;
        struct pollfd fds[] = {{wl_display_get_fd(display), POLLIN, 0}, {STDIN_FILENO, POLLIN, 0}};
        if (poll(fds, 2, -1) < 0) return 7;
        if (fds[0].revents & POLLIN) {
            if (wl_display_read_events(display) < 0) return 8;
        } else wl_display_cancel_read(display);
        if (fds[0].revents & (POLLERR|POLLHUP)) return 9;
        if (fds[1].revents & (POLLIN|POLLHUP)) {
            char op[16];
            if (!fgets(op, sizeof(op), stdin)) break;
            op[strcspn(op, "\n")] = 0;
            command(op);
        }
    }
    wl_display_disconnect(display);
    return 0;
}
