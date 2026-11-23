// An isolated test locker. Its one-key credential belongs only to this fixture.
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/input-event-codes.h>
#include <stdbool.h>
#include <stdint.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>
#include "ext-session-lock-v1-client.h"

struct lock_output {
    struct wl_output *output;
    struct wl_surface *surface;
    struct ext_session_lock_surface_v1 *role;
    struct wl_callback *frame;
    uint32_t name, serial, width, height;
    bool painted;
};

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct ext_session_lock_manager_v1 *manager;
static struct ext_session_lock_v1 *lock;
static struct lock_output outputs[8];

static const char *directory;
static bool locked, unlocked, finished, drawn, retired;
static uint32_t credential;

static void path_for(const char *name, char path[PATH_MAX])
{
    int length = snprintf(path, PATH_MAX, "%s/%s", directory, name);
    assert(length > 0 && length < PATH_MAX);
}

static void mark_value(const char *name, unsigned long value)
{
    char path[PATH_MAX];
    path_for(name, path);
    FILE *file = fopen(path, "w");
    assert(file);
    fprintf(file, "%lu\n", value);
    assert(fclose(file) == 0);
}

static void mark(const char *name)
{
    mark_value(name, (unsigned long)getpid());
}

static bool commanded(const char *name)
{
    char path[PATH_MAX];
    path_for(name, path);
    return access(path, F_OK) == 0;
}

static bool take_command(const char *name)
{
    char path[PATH_MAX];
    path_for(name, path);
    if (unlink(path) == 0)
        return true;
    assert(errno == ENOENT);
    return false;
}

static void keymap(void *data, struct wl_keyboard *keyboard, uint32_t format,
                   int32_t fd, uint32_t size)
{
    (void)data; (void)keyboard; (void)format; (void)size;
    close(fd);
}

static void enter(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                  struct wl_surface *surface, struct wl_array *keys)
{
    (void)data; (void)keyboard; (void)serial; (void)surface;
    mark_value("enter-keys", keys->size / sizeof(uint32_t));
    mark("keyboard");
}

static void leave(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                  struct wl_surface *surface)
{
    (void)data; (void)keyboard; (void)serial; (void)surface;
    credential = 0;
    mark("keyboard-left");
}

static void key(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                uint32_t time, uint32_t code, uint32_t state)
{
    (void)data; (void)keyboard; (void)serial; (void)time;
    if (state != WL_KEYBOARD_KEY_STATE_PRESSED || !locked || unlocked)
        return;
    if (code != KEY_ENTER) {
        credential = credential == 0 ? code : UINT32_MAX;
        mark("credential-started");
        return;
    }
    if (credential == KEY_A) {
        ext_session_lock_v1_unlock_and_destroy(lock);
        unlocked = true;
    } else {
        mark("rejected");
    }
    credential = 0;
}

static void modifiers(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                      uint32_t depressed, uint32_t latched, uint32_t locked_mods,
                      uint32_t group)
{
    (void)data; (void)keyboard; (void)serial;
    (void)latched; (void)locked_mods; (void)group;
    mark_value("depressed-modifiers", depressed);
}

static const struct wl_keyboard_listener keyboard_listener = {
    .keymap = keymap, .enter = enter, .leave = leave, .key = key, .modifiers = modifiers,
};

static void seat_capabilities(void *data, struct wl_seat *seat, uint32_t caps)
{
    (void)data;
    if (caps & WL_SEAT_CAPABILITY_KEYBOARD) {
        struct wl_keyboard *keyboard = wl_seat_get_keyboard(seat);
        assert(wl_keyboard_add_listener(keyboard, &keyboard_listener, NULL) == 0);
    }
}

static const struct wl_seat_listener seat_listener = { .capabilities = seat_capabilities };

static void place(struct lock_output *output);

static void global(void *data, struct wl_registry *registry, uint32_t id,
                   const char *interface, uint32_t version)
{
    (void)data; (void)version;
    if (strcmp(interface, wl_compositor_interface.name) == 0) {
        compositor = wl_registry_bind(registry, id, &wl_compositor_interface, 1);
    } else if (strcmp(interface, wl_shm_interface.name) == 0) {
        shm = wl_registry_bind(registry, id, &wl_shm_interface, 1);
    } else if (strcmp(interface, wl_output_interface.name) == 0) {
        struct lock_output *slot = NULL;
        for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i) {
            if (!outputs[i].output) {
                slot = &outputs[i];
                break;
            }
        }
        assert(slot);
        slot->name = id;
        slot->output = wl_registry_bind(registry, id, &wl_output_interface, 1);
        if (drawn && !retired)
            place(slot);
    } else if (strcmp(interface, wl_seat_interface.name) == 0 && directory) {
        struct wl_seat *seat = wl_registry_bind(registry, id, &wl_seat_interface, 1);
        assert(wl_seat_add_listener(seat, &seat_listener, NULL) == 0);
    } else if (strcmp(interface, ext_session_lock_manager_v1_interface.name) == 0) {
        manager = wl_registry_bind(registry, id, &ext_session_lock_manager_v1_interface, 1);
    }
}

static void destroy_surface(struct lock_output *output)
{
    if (output->frame)
        wl_callback_destroy(output->frame);
    if (output->role)
        ext_session_lock_surface_v1_destroy(output->role);
    if (output->surface)
        wl_surface_destroy(output->surface);
    output->frame = NULL;
    output->role = NULL;
    output->surface = NULL;
    output->serial = 0;
    output->painted = false;
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t id)
{
    (void)data; (void)registry;
    for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i) {
        struct lock_output *output = &outputs[i];
        if (output->output && output->name == id) {
            destroy_surface(output);
            wl_output_destroy(output->output);
            *output = (struct lock_output){0};
            mark("output-removed");
            return;
        }
    }
}

static const struct wl_registry_listener registry_listener = {
    .global = global, .global_remove = global_remove,
};

static void paint(struct lock_output *output)
{
    uint32_t width = output->width, height = output->height;
    struct wl_surface *surface = output->surface;
    assert(width > 0 && height > 0 && width <= 4096 && height <= 4096);
    size_t pixels = (size_t)width * height;
    size_t size = pixels * sizeof(uint32_t);
    int fd = memfd_create("luma-test-lock", MFD_CLOEXEC);
    assert(fd >= 0 && ftruncate(fd, (off_t)size) == 0);
    uint32_t *memory = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    assert(memory != MAP_FAILED);
    for (size_t i = 0; i < pixels; ++i)
        memory[i] = 0xff224b5c;
    assert(munmap(memory, size) == 0);
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, (int32_t)size);
    close(fd);
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(
        pool, 0, width, height, width * 4, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    ext_session_lock_surface_v1_ack_configure(output->role, output->serial);
    output->serial = 0;
    output->painted = true;
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, width, height);
    wl_surface_commit(surface);
    wl_buffer_destroy(buffer);
    mark("painted");
}

static void frame_done(void *data, struct wl_callback *callback, uint32_t time)
{
    (void)time;
    struct lock_output *output = data;
    wl_callback_destroy(callback);
    output->frame = NULL;
    mark("resize-frame");
    if (output->serial && !commanded("hold-resize"))
        paint(output);
}

static const struct wl_callback_listener frame_listener = { .done = frame_done };

static void configured(void *data, struct ext_session_lock_surface_v1 *role,
                       uint32_t serial, uint32_t width, uint32_t height)
{
    (void)role;
    struct lock_output *output = data;
    output->serial = serial;
    output->width = width;
    output->height = height;
    if (output->painted && commanded("pace-resize")) {
        if (!output->frame) {
            output->frame = wl_surface_frame(output->surface);
            assert(wl_callback_add_listener(output->frame, &frame_listener, output) == 0);
            // Keep the buffer and acknowledgement from the previous configure.
            wl_surface_commit(output->surface);
        }
        mark("resize-pending");
    } else if (output->painted && commanded("hold-resize")) {
        mark("resize-pending");
    } else {
        paint(output);
    }
}

static const struct ext_session_lock_surface_v1_listener surface_listener = {
    .configure = configured,
};

static void place(struct lock_output *output)
{
    output->surface = wl_compositor_create_surface(compositor);
    output->role = ext_session_lock_v1_get_lock_surface(lock, output->surface, output->output);
    assert(ext_session_lock_surface_v1_add_listener(output->role, &surface_listener, output) == 0);
}

static void draw(void)
{
    for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i)
        if (outputs[i].output)
            place(&outputs[i]);
}

static void locked_event(void *data, struct ext_session_lock_v1 *resource)
{
    (void)data; (void)resource;
    locked = true;
    mark("locked");
}

static void finished_event(void *data, struct ext_session_lock_v1 *resource)
{
    (void)data; (void)resource;
    finished = true;
}

static const struct ext_session_lock_v1_listener lock_listener = {
    .locked = locked_event, .finished = finished_event,
};

int main(int argc, char **argv)
{
    assert(argc == 2);
    bool probe = strcmp(argv[1], "--probe") == 0;
    if (!probe)
        directory = argv[1];
    if (!probe && take_command("stall-startup")) {
        mark("stalled");
        raise(SIGSTOP);
    }
    display = wl_display_connect(NULL);
    assert(display);
    struct wl_registry *registry = wl_display_get_registry(display);
    assert(wl_registry_add_listener(registry, &registry_listener, NULL) == 0);
    assert(wl_display_roundtrip(display) >= 0);
    if (probe) {
        bool hidden = !manager;
        wl_display_disconnect(display);
        return hidden ? 0 : 1;
    }

    assert(manager && compositor && shm && outputs[0].output);
    lock = ext_session_lock_manager_v1_lock(manager);
    assert(ext_session_lock_v1_add_listener(lock, &lock_listener, NULL) == 0);
    mark("pid");
    if (commanded("premature")) {
        ext_session_lock_v1_unlock_and_destroy(lock);
        assert(wl_display_roundtrip(display) < 0);
        assert(wl_display_get_error(display) == EPROTO);
        mark("protocol-error");
        wl_display_disconnect(display);
        return 0;
    }
    while (!unlocked && !finished && wl_display_roundtrip(display) >= 0) {
        if (locked && take_command("disconnect")) {
            wl_display_disconnect(display);
            for (;;)
                pause();
        }
        if (locked && !drawn && commanded("draw")) {
            draw();
            drawn = true;
        }
        if (drawn && !retired && commanded("retire")) {
            // Keep wl_surface alive to exercise the role's separate lifetime.
            for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i) {
                if (outputs[i].role) {
                    ext_session_lock_surface_v1_destroy(outputs[i].role);
                    outputs[i].role = NULL;
                }
            }
            assert(wl_display_roundtrip(display) >= 0);
            mark("retired");
            retired = true;
        }
        if (retired && commanded("replace")) {
            for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i)
                destroy_surface(&outputs[i]);
            draw();
            retired = false;
            // The harness clears retire before creating replace.
            mark("replaced");
        }
        if (!commanded("hold-resize")) {
            for (size_t i = 0; i < sizeof(outputs) / sizeof(outputs[0]); ++i) {
                struct lock_output *output = &outputs[i];
                if (output->role && output->serial && !output->frame)
                    paint(output);
            }
        }
        usleep(16000);
    }

    if (unlocked && wl_display_roundtrip(display) >= 0)
        mark("unlocked");
    wl_display_disconnect(display);
    return unlocked ? 0 : 1;
}
