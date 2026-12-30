/* Use a real xdg-activation token before mapping either of two toplevels. */
#define _GNU_SOURCE
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-activation-client.h"
#include "xdg-shell-client.h"

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *shell;
static struct xdg_activation_v1 *activation;
static struct wl_seat *seat;

struct window {
    struct wl_surface *surface;
    struct xdg_surface *role;
    struct xdg_toplevel *top;
    bool configured;
};

static void configure(void *data, struct xdg_surface *surface, uint32_t serial) {
    struct window *window = data;
    xdg_surface_ack_configure(surface, serial);
    window->configured = true;
}
static const struct xdg_surface_listener surface_listener = {.configure = configure};

static void registry_global(void *unused, struct wl_registry *registry, uint32_t id,
                            const char *name, uint32_t version) {
    (void)unused;
    (void)version;
    if (!strcmp(name, wl_compositor_interface.name))
        compositor = wl_registry_bind(registry, id, &wl_compositor_interface, 1);
    else if (!strcmp(name, wl_shm_interface.name))
        shm = wl_registry_bind(registry, id, &wl_shm_interface, 1);
    else if (!strcmp(name, xdg_wm_base_interface.name))
        shell = wl_registry_bind(registry, id, &xdg_wm_base_interface, 1);
    else if (!strcmp(name, xdg_activation_v1_interface.name))
        activation = wl_registry_bind(registry, id, &xdg_activation_v1_interface, 1);
    else if (!strcmp(name, wl_seat_interface.name))
        seat = wl_registry_bind(registry, id, &wl_seat_interface, 1);
}
static const struct wl_registry_listener registry_listener = {.global = registry_global};

static void ping(void *unused, struct xdg_wm_base *base, uint32_t serial) {
    (void)unused;
    xdg_wm_base_pong(base, serial);
}
static const struct xdg_wm_base_listener shell_listener = {.ping = ping};

static void roundtrip(void) {
    if (wl_display_roundtrip(display) < 0)
        exit(3);
}

static void create_window(struct window *window, const char *application, const char *title) {
    window->surface = wl_compositor_create_surface(compositor);
    window->role = xdg_wm_base_get_xdg_surface(shell, window->surface);
    window->top = xdg_surface_get_toplevel(window->role);
    xdg_surface_add_listener(window->role, &surface_listener, window);
    xdg_toplevel_set_app_id(window->top, application);
    xdg_toplevel_set_title(window->top, title);
    wl_surface_commit(window->surface);
}

static void show(struct window *window, uint32_t color) {
    enum { width = 360, height = 170, bytes = width * height * 4 };
    while (!window->configured)
        roundtrip();
    int fd = memfd_create("luma-launch-token-test", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, bytes) < 0)
        exit(4);
    uint32_t *pixels = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED)
        exit(4);
    for (int i = 0; i < width * height; ++i)
        pixels[i] = color;
    munmap(pixels, bytes);
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, bytes);
    struct wl_buffer *buffer =
        wl_shm_pool_create_buffer(pool, 0, width, height, width * 4, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    close(fd);
    wl_surface_attach(window->surface, buffer, 0, 0);
    wl_surface_damage(window->surface, 0, 0, width, height);
    wl_surface_commit(window->surface);
    roundtrip();
}

static void wait_for_file(const char *file) {
    while (access(file, F_OK) != 0) {
        roundtrip();
        usleep(20000);
    }
}

static void record(const char *file, const char *text) {
    FILE *output = fopen(file, "w");
    if (!output || fputs(text, output) < 0 || fclose(output) != 0)
        exit(5);
}

static void connect_windows(struct window *sibling, struct window *target, const char *application) {
    display = wl_display_connect(NULL);
    if (!display)
        exit(3);
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    roundtrip();
    if (!compositor || !shm || !shell || !activation)
        exit(3);
    xdg_wm_base_add_listener(shell, &shell_listener, NULL);
    create_window(sibling, application, "Launch token sibling");
    create_window(target, application, "Launch token target");
    roundtrip();
}

static struct window bus_sibling, bus_target;
static struct window unrelated;

/* Loaded by the D-Bus fixture in the actual bus service process. */
void token_probe_start(const char *application, const char *token) {
    connect_windows(&bus_sibling, &bus_target, application);
    create_window(&unrelated, "org.luma.UnrelatedTokenProbe", "Unrelated activation target");
    roundtrip();
    xdg_activation_v1_activate(activation, token, unrelated.surface);
    roundtrip();
    xdg_activation_v1_activate(activation, token, bus_target.surface);
    roundtrip();
    show(&bus_sibling, 0xff6a4545);
}

void token_probe_show_target(void) {
    show(&bus_target, 0xff456a54);
}

static void token_done(void *data, struct xdg_activation_token_v1 *request, const char *token) {
    xdg_activation_v1_activate(activation, token, data);
    xdg_activation_token_v1_destroy(request);
}
static const struct xdg_activation_token_v1_listener token_listener = {.done = token_done};

static void record_serial(const char *path, uint32_t serial) {
    char value[16];
    snprintf(value, sizeof(value), "%u", serial);
    record(path, value);
}

static void keyboard_keymap(void *data, struct wl_keyboard *keyboard, uint32_t format,
                            int fd, uint32_t size) {
    (void)data; (void)keyboard; (void)format; (void)size;
    close(fd);
}

static void keyboard_enter(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                           struct wl_surface *surface, struct wl_array *keys) {
    (void)data; (void)keyboard; (void)surface;
    record_serial("key-enter", serial);
    record_serial("held-on-enter", keys->size / sizeof(uint32_t));
}

static void keyboard_key(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                         uint32_t time, uint32_t key, uint32_t state) {
    (void)data; (void)keyboard; (void)time;
    if (key == 29 && state == WL_KEYBOARD_KEY_STATE_RELEASED)
        record_serial("control-up", serial);
    if ((key == 125 || key == 126) && state == WL_KEYBOARD_KEY_STATE_RELEASED)
        record_serial("logo-up", serial);
    record_serial(state == WL_KEYBOARD_KEY_STATE_PRESSED ? "key-down" : "key-up", serial);
}

static void keyboard_leave(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                           struct wl_surface *surface) {
    (void)data; (void)keyboard; (void)serial; (void)surface;
}

static void keyboard_modifiers(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                               uint32_t depressed, uint32_t latched, uint32_t locked, uint32_t group) {
    (void)data; (void)keyboard; (void)serial; (void)depressed; (void)latched; (void)locked; (void)group;
}

static void pointer_enter(void *data, struct wl_pointer *pointer, uint32_t serial,
                          struct wl_surface *surface, wl_fixed_t x, wl_fixed_t y) {
    (void)data; (void)pointer; (void)serial; (void)surface; (void)x; (void)y;
}

static void pointer_leave(void *data, struct wl_pointer *pointer, uint32_t serial,
                          struct wl_surface *surface) {
    (void)data; (void)pointer; (void)serial; (void)surface;
}

static void pointer_motion(void *data, struct wl_pointer *pointer, uint32_t time,
                           wl_fixed_t x, wl_fixed_t y) {
    (void)data; (void)pointer; (void)time; (void)x; (void)y;
}

static void pointer_button(void *data, struct wl_pointer *pointer, uint32_t serial,
                           uint32_t time, uint32_t button, uint32_t state) {
    (void)data; (void)pointer; (void)time; (void)button;
    record_serial(state == WL_POINTER_BUTTON_STATE_PRESSED ? "button-down" : "button-up", serial);
}

static void pointer_axis(void *data, struct wl_pointer *pointer, uint32_t time,
                         uint32_t axis, wl_fixed_t value) {
    (void)data; (void)pointer; (void)time; (void)axis; (void)value;
}

static const struct wl_keyboard_listener keyboard_listener = {
    .keymap = keyboard_keymap, .enter = keyboard_enter, .leave = keyboard_leave,
    .key = keyboard_key, .modifiers = keyboard_modifiers,
};
static const struct wl_pointer_listener pointer_listener = {
    .enter = pointer_enter, .leave = pointer_leave, .motion = pointer_motion,
    .button = pointer_button, .axis = pointer_axis,
};

static void export_token(void *data, struct xdg_activation_token_v1 *request, const char *token) {
    (void)data;
    record("token", token);
    xdg_activation_token_v1_destroy(request);
}

static const struct xdg_activation_token_v1_listener export_listener = {.done = export_token};

static int client_input(const char *application) {
    struct window windows[2] = {0};
    connect_windows(&windows[0], &windows[1], application);
    if (!seat)
        return 2;
    wl_keyboard_add_listener(wl_seat_get_keyboard(seat), &keyboard_listener, NULL);
    wl_pointer_add_listener(wl_seat_get_pointer(seat), &pointer_listener, NULL);
    show(&windows[0], 0xff6a4545);
    record("ready", "connected");
    for (;;) {
        unsigned serial, index;
        char command[12], value[33];
        wait_for_file("request");
        FILE *input = fopen("request", "r");
        if (!input || fscanf(input, "%11s %u", command, &index) != 2 || index > 1)
            return 5;
        if (!strcmp(command, "issue")) {
            if (fscanf(input, "%u %32s", &serial, value) != 2)
                return 5;
            struct xdg_activation_token_v1 *request = xdg_activation_v1_get_activation_token(activation);
            xdg_activation_token_v1_add_listener(request, &export_listener, NULL);
            xdg_activation_token_v1_set_serial(request, serial, seat);
            if (strcmp(value, "omit"))
                xdg_activation_token_v1_set_surface(request, windows[index].surface);
            xdg_activation_token_v1_set_app_id(request, application);
            xdg_activation_token_v1_commit(request);
        } else if (!strcmp(command, "apply")) {
            if (fscanf(input, "%32s", value) != 1)
                return 5;
            xdg_activation_v1_activate(activation, value, windows[index].surface);
        } else if (!strcmp(command, "show")) {
            show(&windows[index], 0xff456a54);
        } else if (!strcmp(command, "minimize")) {
            xdg_toplevel_set_minimized(windows[index].top);
        } else if (!strcmp(command, "replace")) {
            xdg_toplevel_destroy(windows[index].top);
            xdg_surface_destroy(windows[index].role);
            wl_surface_destroy(windows[index].surface);
            windows[index] = (struct window){0};
            create_window(&windows[index], application, index ? "Launch token target" : "Launch token sibling");
        } else {
            return 5;
        }
        fclose(input);
        unlink("request");
        roundtrip();
        roundtrip();
        record("done", "complete");
    }
}

int main(int argc, char **argv) {
    if (argc != 3)
        return 2;
    const char *directory = getenv("LUMA_APPLICATION_STATE_DIR");
    const char *delivered = getenv("XDG_ACTIVATION_TOKEN");
    if (!directory || chdir(directory) != 0)
        return 2;
    if (!strcmp(argv[2], "client-input")) {
        unsetenv("XDG_ACTIVATION_TOKEN");
        umask(0077);
        return client_input(argv[1]);
    }
    if (!delivered || strlen(delivered) != 32)
        return 2;
    char *token = strdup(delivered);
    if (!token)
        return 2;
    unsetenv("XDG_ACTIVATION_TOKEN");
    struct window sibling = {0}, target = {0};
    connect_windows(&sibling, &target, argv[1]);
    record("ready", "received");
    if (!strcmp(argv[2], "startup")) {
        free(token);
        if (!seat)
            return 2;
        wl_pointer_add_listener(wl_seat_get_pointer(seat), &pointer_listener, NULL);
        show(&sibling, 0xff6a4545);
        wait_for_file("dismiss");
        xdg_toplevel_destroy(sibling.top);
        xdg_surface_destroy(sibling.role);
        wl_surface_destroy(sibling.surface);
        roundtrip();
        wait_for_file("show-target");
        show(&target, 0xff456a54);
        // GTK choosers can run on a second connection in the editor process.
        wait_for_file("choose");
        struct wl_display *original = display;
        struct window chooser = {0}, later = {0};
        connect_windows(&chooser, &later, argv[1]);
        xdg_toplevel_set_title(chooser.top, "Launch token chooser");
        show(&chooser, 0xff404080);
        wait_for_file("later");
        xdg_toplevel_set_title(later.top, "Launch token background");
        show(&later, 0xff804040);
        wait_for_file("exit");
        wl_display_disconnect(display);
        wl_display_disconnect(original);
        return 0;
    }
    if (!strcmp(argv[2], "late"))
        wait_for_file("request");
    xdg_activation_v1_activate(activation, token, target.surface);
    roundtrip();
    show(&sibling, 0xff6a4545);
    record("first", "mapped");
    wait_for_file("show-target");
    show(&target, 0xff456a54);
    wait_for_file("replay");
    xdg_activation_v1_activate(activation, token, sibling.surface);
    roundtrip();
    free(token);
    record("replayed", "submitted");
    wait_for_file("untrusted");
    struct xdg_activation_token_v1 *request = xdg_activation_v1_get_activation_token(activation);
    xdg_activation_token_v1_add_listener(request, &token_listener, sibling.surface);
    xdg_activation_token_v1_set_surface(request, sibling.surface);
    xdg_activation_token_v1_commit(request);
    roundtrip();
    roundtrip();
    record("untrusted-sent", "submitted");
    wait_for_file("exit");
    wl_display_disconnect(display);
    return 0;
}
