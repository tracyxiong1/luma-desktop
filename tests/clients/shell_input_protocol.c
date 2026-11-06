/* Raw, same-PID Shell registration and private receipt protocol probe. */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client.h"
#include "luma-shell-input-client.h"

struct pending {
    bool valid;
    uint32_t surface, serial, code, state, feed;
    uint64_t receipt;
};
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm;
static struct wl_seat *seat;
static struct wl_keyboard *keyboard;
static struct wl_pointer *pointer;
static struct luma_shell_input_manager_v1 *manager;
static struct luma_shell_keyboard_v1 *key_feed;
static struct luma_shell_pointer_v1 *button_feed;
static struct wl_surface *surface;
static struct xdg_surface *xdg;
static struct xdg_toplevel *top;
static struct wl_buffer *buffer;
static struct pending key_pending, button_pending;
static uint32_t key_focus, pointer_focus, capabilities_mask;
static uint64_t generation, sync_ns;
static unsigned seq, sync_seq, events_count, configures, device_generation, feed_generation;
static unsigned keys, key_releases, buttons, button_releases, receipts, matched, mismatched, keymaps;
static uint32_t protocol_error;
static const char *protocol_interface = "", *mode, *destination;
static int control_fd = -1, width = 520, height = 180, exit_code;
static bool registered;
static FILE *events;

static uint64_t now_ns(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}
static uint32_t proxy_id(const void *proxy) {
    return proxy ? wl_proxy_get_id((struct wl_proxy *)proxy) : 0;
}
static void save(void) {
    char path[4096];
    if (snprintf(path, sizeof path, "%s.tmp", destination) >= (int)sizeof path) abort();
    FILE *out = fopen(path, "w");
    if (!out) abort();
    fprintf(out, "{\"pid\":%d,\"seq\":%u,\"sync_seq\":%u,\"sync_ns\":%llu,"
        "\"event_count\":%u,\"configured\":%u,\"surface\":%u,\"keyboard_focus\":%u,\"pointer_focus\":%u,"
        "\"registered\":%s,\"shell_generation\":\"%llu\",\"device_generation\":%u,\"feed_generation\":%u,"
        "\"keyboard\":%u,\"pointer\":%u,\"keyboard_feed\":%u,\"pointer_feed\":%u,"
        "\"keys\":%u,\"key_releases\":%u,\"buttons\":%u,\"button_releases\":%u,"
        "\"receipts\":%u,\"matched\":%u,\"mismatched\":%u,\"keymaps\":%u,\"exit_code\":%d,"
        "\"protocol_error\":%u,\"protocol_interface\":\"%s\"}\n",
        getpid(), seq, sync_seq, (unsigned long long)sync_ns, events_count, configures,
        proxy_id(surface), key_focus, pointer_focus, registered ? "true" : "false",
        (unsigned long long)generation, device_generation, feed_generation,
        proxy_id(keyboard), proxy_id(pointer), proxy_id(key_feed), proxy_id(button_feed),
        keys, key_releases, buttons, button_releases, receipts, matched, mismatched, keymaps,
        exit_code, protocol_error, protocol_interface);
    if (fclose(out) || rename(path, destination)) abort();
}
static void record(const char *kind, uint32_t focus, uint32_t device, uint32_t feed,
                   uint32_t serial, uint32_t time, uint32_t code, uint32_t state,
                   uint64_t receipt, bool exact) {
    if (++events_count > 4096) exit(20);
    fprintf(events, "{\"event\":\"%s\",\"n\":%u,\"seq\":%u,\"time_ns\":%llu,"
        "\"surface\":%u,\"device\":%u,\"feed\":%u,\"device_generation\":%u,\"feed_generation\":%u,"
        "\"serial\":%u,\"event_time\":%u,\"code\":%u,\"state\":%u,\"receipt\":",
        kind, events_count, seq, (unsigned long long)now_ns(), focus, device, feed,
        device_generation, feed_generation, serial, time, code, state);
    if (receipt) fprintf(events, "\"%llu\"", (unsigned long long)receipt);
    else fputs("null", events);
    fprintf(events, ",\"matched\":%s}\n", exact ? "true" : "false");
    fflush(events);
    save();
}
static uint64_t consume(struct pending *pending, uint32_t focus, uint32_t serial,
                        uint32_t code, uint32_t state, uint32_t *feed) {
    uint64_t receipt = 0;
    *feed = 0;
    if (pending->valid) {
        if (pending->surface == focus && pending->serial == serial &&
            pending->code == code && pending->state == state) {
            receipt = pending->receipt; *feed = pending->feed; matched++;
        } else mismatched++;
    }
    pending->valid = false;
    return receipt;
}
static void key_receipt(void *d, struct luma_shell_keyboard_v1 *feed, struct wl_surface *s,
                        uint32_t serial, uint32_t code, uint32_t state, uint32_t hi, uint32_t lo) {
    (void)d;
    if (key_pending.valid) mismatched++;
    key_pending = (struct pending){true, proxy_id(s), serial, code, state, proxy_id(feed),
                                  ((uint64_t)hi << 32) | lo};
    receipts++;
    record("receipt_key", proxy_id(s), proxy_id(keyboard), proxy_id(feed), serial, 0,
           code, state, key_pending.receipt, false);
}
static void button_receipt(void *d, struct luma_shell_pointer_v1 *feed, struct wl_surface *s,
                           uint32_t serial, uint32_t code, uint32_t state, uint32_t hi, uint32_t lo) {
    (void)d;
    if (button_pending.valid) mismatched++;
    button_pending = (struct pending){true, proxy_id(s), serial, code, state, proxy_id(feed),
                                     ((uint64_t)hi << 32) | lo};
    receipts++;
    record("receipt_button", proxy_id(s), proxy_id(pointer), proxy_id(feed), serial, 0,
           code, state, button_pending.receipt, false);
}
static const struct luma_shell_keyboard_v1_listener key_feed_listener = {.input=key_receipt};
static const struct luma_shell_pointer_v1_listener button_feed_listener = {.input=button_receipt};
static void keymap(void *d, struct wl_keyboard *k, uint32_t f, int fd, uint32_t size) {
    (void)d; close(fd); keymaps++;
    record("keymap", 0, proxy_id(k), 0, 0, 0, size, f, 0, false);
}
static void key_enter(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s, struct wl_array *held) {
    (void)d; key_focus = proxy_id(s);
    record("enter", key_focus, proxy_id(k), 0, serial, 0, (uint32_t)(held->size / 4), 0, 0, false);
}
static void key_leave(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s) {
    (void)d; key_focus = 0; key_pending.valid = false;
    record("leave", proxy_id(s), proxy_id(k), 0, serial, 0, 0, 0, 0, false);
}
static void key(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d;
    if (state) keys++; else key_releases++;
    uint32_t feed;
    uint64_t receipt = consume(&key_pending, key_focus, serial, code, state, &feed);
    record("key", key_focus, proxy_id(k), feed, serial, time, code, state, receipt, receipt != 0);
}
static void modifiers(void *d, struct wl_keyboard *k, uint32_t s, uint32_t a, uint32_t b, uint32_t c, uint32_t g) {
    (void)d; (void)k; (void)s; (void)a; (void)b; (void)c; (void)g;
}
static void repeat(void *d, struct wl_keyboard *k, int32_t rate, int32_t delay) {
    (void)d; (void)k; (void)rate; (void)delay;
}
static const struct wl_keyboard_listener keyboard_listener = {
    .keymap=keymap, .enter=key_enter, .leave=key_leave, .key=key, .modifiers=modifiers, .repeat_info=repeat
};
static void pointer_enter(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)x; (void)y; pointer_focus = proxy_id(s);
    record("pointer_enter", pointer_focus, proxy_id(p), 0, serial, 0, 0, 0, 0, false);
}
static void pointer_leave(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s) {
    (void)d; pointer_focus = 0; button_pending.valid = false;
    record("pointer_leave", proxy_id(s), proxy_id(p), 0, serial, 0, 0, 0, 0, false);
}
static void motion(void *d, struct wl_pointer *p, uint32_t t, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)p; (void)t; (void)x; (void)y;
}
static void button(void *d, struct wl_pointer *p, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d;
    if (state) buttons++; else button_releases++;
    uint32_t feed;
    uint64_t receipt = consume(&button_pending, pointer_focus, serial, code, state, &feed);
    record("button", pointer_focus, proxy_id(p), feed, serial, time, code, state, receipt, receipt != 0);
}
static void axis(void *d, struct wl_pointer *p, uint32_t t, uint32_t a, wl_fixed_t v) {
    (void)d; (void)p; (void)t; (void)a; (void)v;
}
static const struct wl_pointer_listener pointer_listener = {
    .enter=pointer_enter, .leave=pointer_leave, .motion=motion, .button=button, .axis=axis
};
static void devices_on(void) {
    if (!keyboard && (capabilities_mask & WL_SEAT_CAPABILITY_KEYBOARD)) {
        keyboard = wl_seat_get_keyboard(seat);
        wl_keyboard_add_listener(keyboard, &keyboard_listener, NULL);
    }
    if (!pointer && (capabilities_mask & WL_SEAT_CAPABILITY_POINTER)) {
        pointer = wl_seat_get_pointer(seat);
        wl_pointer_add_listener(pointer, &pointer_listener, NULL);
    }
    device_generation++;
}
static void devices_off(void) {
    if (keyboard) wl_keyboard_release(keyboard);
    if (pointer) wl_pointer_release(pointer);
    keyboard = NULL; pointer = NULL; key_focus = pointer_focus = 0;
    key_pending.valid = button_pending.valid = false;
}
static void feeds_on(void) {
    if (keyboard && !key_feed) {
        key_feed = luma_shell_input_manager_v1_get_keyboard(manager, keyboard);
        luma_shell_keyboard_v1_add_listener(key_feed, &key_feed_listener, NULL);
    }
    if (pointer && !button_feed) {
        button_feed = luma_shell_input_manager_v1_get_pointer(manager, pointer);
        luma_shell_pointer_v1_add_listener(button_feed, &button_feed_listener, NULL);
    }
    feed_generation++;
}
static void feeds_off(void) {
    if (key_feed) luma_shell_keyboard_v1_destroy(key_feed);
    if (button_feed) luma_shell_pointer_v1_destroy(button_feed);
    key_feed = NULL; button_feed = NULL;
    key_pending.valid = button_pending.valid = false;
}
static void capabilities(void *d, struct wl_seat *s, uint32_t caps) {
    (void)d; (void)s; capabilities_mask = caps; devices_on();
}
static void seat_name(void *d, struct wl_seat *s, const char *n) { (void)d; (void)s; (void)n; }
static const struct wl_seat_listener seat_listener = {.capabilities=capabilities, .name=seat_name};
static void ping(void *d, struct xdg_wm_base *b, uint32_t serial) { (void)d; xdg_wm_base_pong(b, serial); }
static const struct xdg_wm_base_listener wm_listener = {.ping=ping};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t v) {
    (void)d;
    if (!strcmp(name, "wl_compositor")) compositor = wl_registry_bind(r, id, &wl_compositor_interface, v < 4 ? v : 4);
    else if (!strcmp(name, "wl_shm")) shm = wl_registry_bind(r, id, &wl_shm_interface, 1);
    else if (!strcmp(name, "xdg_wm_base")) {
        wm = wl_registry_bind(r, id, &xdg_wm_base_interface, 1); xdg_wm_base_add_listener(wm, &wm_listener, NULL);
    } else if (!strcmp(name, "wl_seat")) {
        seat = wl_registry_bind(r, id, &wl_seat_interface, v < 4 ? v : 4); wl_seat_add_listener(seat, &seat_listener, NULL);
    } else if (!strcmp(name, "luma_shell_input_manager_v1")) {
        manager = wl_registry_bind(r, id, &luma_shell_input_manager_v1_interface, 1);
    }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) { (void)d; (void)r; (void)id; }
static const struct wl_registry_listener registry_listener = {.global=global, .global_remove=removed};
static void configure(void *d, struct xdg_surface *s, uint32_t serial) {
    (void)d; xdg_surface_ack_configure(s, serial);
    int fd = memfd_create("luma-shell-input", MFD_CLOEXEC);
    size_t bytes = (size_t)width * height * 4;
    if (fd < 0 || ftruncate(fd, (off_t)bytes)) abort();
    uint32_t *pixels = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED) abort();
    for (size_t i = 0; i < bytes / 4; i++) pixels[i] = !strcmp(mode, "shell") ? 0xff285078 : 0xff508028;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, (int)bytes);
    if (buffer) wl_buffer_destroy(buffer);
    buffer = wl_shm_pool_create_buffer(pool, 0, width, height, width * 4, WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool); munmap(pixels, bytes); close(fd);
    wl_surface_attach(surface, buffer, 0, 0); wl_surface_damage(surface, 0, 0, width, height);
    wl_surface_commit(surface); configures++;
    record("configure", proxy_id(surface), 0, 0, serial, 0, 0, 0, 0, false);
}
static const struct xdg_surface_listener surface_listener = {.configure=configure};
static void top_configure(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {
    (void)d; (void)t; (void)states;
    if (w > 0 && h > 0 && w <= 1600 && h <= 1200) { width = w; height = h; }
}
static void top_close(void *d, struct xdg_toplevel *t) { (void)d; (void)t; }
static const struct xdg_toplevel_listener top_listener = {.configure=top_configure, .close=top_close};
static void control_line(char *out, size_t capacity) {
    size_t n = 0;
    while (n + 1 < capacity) {
        ssize_t got = read(control_fd, out + n, 1);
        if (got < 0 && errno == EINTR) continue;
        if (got != 1) exit(22);
        if (out[n++] == '\n') { out[n] = 0; return; }
    }
    exit(23);
}
static void register_shell(void) {
    if (control_fd >= 0) exit(24);
    const char *runtime = getenv("XDG_RUNTIME_DIR"), *token = getenv("LUMA_CONTROL_TOKEN");
    if (!runtime || !token || strspn(token, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.") != strlen(token)) exit(25);
    struct sockaddr_un address = {.sun_family=AF_UNIX};
    if (snprintf(address.sun_path, sizeof address.sun_path, "%s/control.sock", runtime) >= (int)sizeof address.sun_path) exit(26);
    control_fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct timeval timeout = {.tv_sec=3};
    if (control_fd < 0 || setsockopt(control_fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout) ||
        setsockopt(control_fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout) ||
        connect(control_fd, (struct sockaddr *)&address, sizeof address)) exit(27);
    char request[1024], response[65536], epoch[128];
    int n = snprintf(request, sizeof request, "{\"id\":1,\"command\":\"hello\",\"version\":1,\"token\":\"%s\"}\n", token);
    if (n <= 0 || n >= (int)sizeof request || write(control_fd, request, n) != n) exit(28);
    control_line(response, sizeof response);
    const char *start = strstr(response, "\"epoch\":\"");
    if (!strstr(response, "\"status\":\"accepted\"") || !start) exit(29);
    start += 9; const char *end = strchr(start, '"');
    if (!end || end - start >= (int)sizeof epoch) exit(30);
    memcpy(epoch, start, (size_t)(end - start)); epoch[end - start] = 0;
    n = snprintf(request, sizeof request, "{\"id\":2,\"command\":\"register_shell\",\"epoch\":\"%s\"}\n", epoch);
    if (n <= 0 || n >= (int)sizeof request || write(control_fd, request, n) != n) exit(31);
    control_line(response, sizeof response);
    start = strstr(response, "\"shell_generation\":");
    if (!strstr(response, "\"status\":\"accepted\"") || !start) exit(32);
    generation = strtoull(start + strlen("\"shell_generation\":"), NULL, 10);
    if (!generation) exit(33);
    registered = true;
    record("register", 0, 0, 0, 0, 0, 0, 0, 0, false);
}
static void synced(void *data, struct wl_callback *callback, uint32_t serial) {
    wl_callback_destroy(callback); sync_seq = (unsigned)(uintptr_t)data; sync_ns = now_ns();
    record("sync", 0, 0, 0, serial, 0, 0, 0, 0, false);
}
static const struct wl_callback_listener sync_listener = {.done=synced};
static int fail(int code) {
    const struct wl_interface *interface = NULL;
    protocol_error = wl_display_get_protocol_error(display, &interface, NULL);
    if (interface) protocol_interface = interface->name;
    exit_code = code; save(); return code;
}
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    mode = argv[1]; destination = getenv("LUMA_SHELL_INPUT_LOG");
    const char *path = getenv("LUMA_SHELL_INPUT_EVENTS");
    if (!destination || !path || !(events = fopen(path, "wx"))) return 3;
    display = wl_display_connect(NULL); if (!display) return 4;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || wl_display_roundtrip(display) < 0 ||
        !compositor || !shm || !wm || !seat || !manager || !keyboard || !pointer) return fail(5);
    feeds_on();
    surface = wl_compositor_create_surface(compositor);
    xdg = xdg_wm_base_get_xdg_surface(wm, surface); xdg_surface_add_listener(xdg, &surface_listener, NULL);
    top = xdg_surface_get_toplevel(xdg); xdg_toplevel_add_listener(top, &top_listener, NULL);
    char title[128]; snprintf(title, sizeof title, "Luma Shell Input %s", mode);
    xdg_toplevel_set_title(top, title); xdg_toplevel_set_app_id(top, title);
    wl_surface_commit(surface); save();
    for (;;) {
        while (wl_display_prepare_read(display)) if (wl_display_dispatch_pending(display) < 0) return fail(6);
        if (wl_display_flush(display) < 0 && errno != EAGAIN) { wl_display_cancel_read(display); return fail(7); }
        struct pollfd fds[2] = {{wl_display_get_fd(display), POLLIN, 0}, {STDIN_FILENO, POLLIN, 0}};
        if (poll(fds, 2, -1) < 0) { wl_display_cancel_read(display); if (errno == EINTR) continue; return fail(8); }
        if (fds[0].revents & POLLIN) { if (wl_display_read_events(display) < 0) return fail(9); }
        else wl_display_cancel_read(display);
        if (wl_display_dispatch_pending(display) < 0) return fail(10);
        if (fds[0].revents & (POLLERR | POLLHUP)) return fail(11);
        if (fds[1].revents & (POLLIN | POLLHUP)) {
            char line[128], op[48];
            if (!fgets(line, sizeof line, stdin)) break;
            if (sscanf(line, "%47s", op) != 1) return fail(12);
            if (!strcmp(op, "quit")) break;
            seq++;
            if (!strcmp(op, "register")) register_shell();
            else if (!strcmp(op, "revoke")) {
                if (control_fd >= 0) close(control_fd);
                control_fd = -1; registered = false;
            } else if (!strcmp(op, "feeds_off")) feeds_off();
            else if (!strcmp(op, "feeds_on")) feeds_on();
            else if (!strcmp(op, "devices_off")) devices_off();
            else if (!strcmp(op, "devices_on")) devices_on();
            else if (!strcmp(op, "duplicate_keyboard")) {
                struct luma_shell_keyboard_v1 *duplicate = luma_shell_input_manager_v1_get_keyboard(manager, keyboard);
                luma_shell_keyboard_v1_add_listener(duplicate, &key_feed_listener, NULL);
            } else if (strcmp(op, "sync")) return fail(13);
            struct wl_callback *callback = wl_display_sync(display);
            wl_callback_add_listener(callback, &sync_listener, (void *)(uintptr_t)seq); save();
        }
    }
    feeds_off(); devices_off();
    xdg_toplevel_destroy(top); xdg_surface_destroy(xdg); wl_surface_destroy(surface);
    if (buffer) wl_buffer_destroy(buffer);
    wl_display_flush(display); wl_display_disconnect(display);
    if (control_fd >= 0) close(control_fd);
    fclose(events); return 0;
}
