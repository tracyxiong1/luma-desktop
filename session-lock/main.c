// The compositor starts this foreground client on a private WAYLAND_SOCKET.
#define _GNU_SOURCE
#include "accessibility.h"
#include "auth.h"
#include "ext-session-lock-v1-client.h"
#include "view.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <locale.h>
#include <poll.h>
#include <pwd.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon-compose.h>
#include <xkbcommon/xkbcommon-keysyms.h>
#include <xkbcommon/xkbcommon.h>

#define AUTH_TIMEOUT_MS 15000

struct locker;
struct lock_output {
    struct wl_list link;
    struct locker *locker;
    uint32_t name;
    int scale, width, height;
    struct wl_output *output;
    struct wl_surface *surface;
    struct ext_session_lock_surface_v1 *role;
};

struct locker {
    struct wl_display *display;
    struct wl_compositor *compositor;
    struct wl_shm *shm;
    struct wl_seat *seat;
    struct wl_keyboard *keyboard;
    struct ext_session_lock_manager_v1 *manager;
    struct ext_session_lock_v1 *lock;
    struct wl_list outputs;
    struct xkb_context *xkb;
    struct xkb_state *keys;
    struct xkb_compose_state *compose;
    struct auth_attempt attempt;
    const char *account;
    int64_t deadline_ms;
    int health_fd;
    char password[PASSWORD_CAPACITY];
    size_t length, entered;
    bool dirty, locked, finished, approved, authenticating;
    bool focused, cancelled_attempt;
    enum view_status status;
    time_t minute;
};

static bool draw(struct lock_output *output)
{
    struct locker *locker = output->locker;
    if (output->width <= 0 || output->height <= 0)
        return true;
    int scale = output->scale;
    if (scale > 8 || output->width > 4096 || output->height > 4096)
        return false;
    while (output->width*scale > 4096 || output->height*scale > 4096)
        --scale;
    int width = output->width*scale;
    int height = output->height*scale;
    int bytes = width*height*4;
    int fd = memfd_create("luma-lock-frame", MFD_CLOEXEC);
    if (fd == -1)
        return false;
    if (ftruncate(fd, bytes) == -1) {
        close(fd);
        return false;
    }
    void *data = mmap(NULL, (size_t)bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED) {
        close(fd);
        return false;
    }
    struct lock_view view = {
        .account = locker->account,
        .entered = locker->entered,
        .status = locker->status,
    };
    int rendered = draw_lock_view(data, width, height, scale, &view);
    munmap(data, (size_t)bytes);
    if (rendered == -1) {
        close(fd);
        return false;
    }
    struct wl_shm_pool *pool = wl_shm_create_pool(locker->shm, fd, bytes);
    close(fd);
    if (!pool)
        return false;
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(
        pool, 0, width, height, width*4, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    if (!buffer)
        return false;
    wl_surface_set_buffer_scale(output->surface, scale);
    wl_surface_attach(output->surface, buffer, 0, 0);
    wl_surface_damage(output->surface, 0, 0, output->width, output->height);
    wl_surface_commit(output->surface);
    // Each frame uses fresh backing storage. The compositor retains its copy.
    wl_buffer_destroy(buffer);
    return true;
}

static void configured(void *data, struct ext_session_lock_surface_v1 *role,
                       uint32_t serial, uint32_t width, uint32_t height)
{
    struct lock_output *output = data;
    ext_session_lock_surface_v1_ack_configure(role, serial);
    output->width = width <= INT32_MAX ? (int)width : 0;
    output->height = height <= INT32_MAX ? (int)height : 0;
    output->locker->dirty = true;
}

static const struct ext_session_lock_surface_v1_listener role_listener = { .configure = configured };

static void place(struct lock_output *output)
{
    struct locker *locker = output->locker;
    output->surface = wl_compositor_create_surface(locker->compositor);
    if (!output->surface) {
        locker->finished = true;
        return;
    }
    output->role = ext_session_lock_v1_get_lock_surface(locker->lock, output->surface, output->output);
    if (!output->role || ext_session_lock_surface_v1_add_listener(output->role, &role_listener, output) < 0)
        locker->finished = true;
}

static void geometry(void *data, struct wl_output *output, int32_t x, int32_t y,
                     int32_t width, int32_t height, int32_t subpixel, const char *make,
                     const char *model, int32_t transform)
{
    (void)data; (void)output; (void)x; (void)y; (void)width; (void)height;
    (void)subpixel; (void)make; (void)model; (void)transform;
}

static void mode(void *data, struct wl_output *output, uint32_t flags,
                 int32_t width, int32_t height, int32_t refresh)
{
    (void)data; (void)output; (void)flags; (void)width; (void)height; (void)refresh;
}

static void done(void *data, struct wl_output *output)
{
    (void)data; (void)output;
}

static void scale(void *data, struct wl_output *output, int32_t factor)
{
    (void)output;
    struct lock_output *screen = data;
    if (factor > 0 && screen->scale != factor) {
        screen->scale = factor;
        screen->locker->dirty = true;
    }
}

static const struct wl_output_listener output_listener = {
    .geometry = geometry, .mode = mode, .done = done, .scale = scale,
};

static void clear_password(struct locker *locker)
{
    explicit_bzero(locker->password, sizeof(locker->password));
    locker->length = 0;
    locker->entered = 0;
    if (locker->compose)
        xkb_compose_state_reset(locker->compose);
    locker->dirty = true;
}

static int64_t monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return -1;
    return (int64_t)now.tv_sec*1000 + now.tv_nsec/1000000;
}

static void begin_authentication(struct locker *locker)
{
    if (!locker->length)
        return;
    int64_t now = monotonic_ms();
    bool started = now >= 0 && auth_start(&locker->attempt, locker->account, locker->password);
    clear_password(locker);
    locker->authenticating = locker->attempt.pid > 0;
    locker->cancelled_attempt = !started;
    locker->deadline_ms = now + AUTH_TIMEOUT_MS;
    locker->status = started ? VIEW_CHECKING : VIEW_UNAVAILABLE;
}

static void cancel_authentication(struct locker *locker, enum view_status status)
{
    if (!locker->authenticating || locker->cancelled_attempt)
        return;
    locker->cancelled_attempt = true;
    auth_cancel(&locker->attempt);
    locker->status = status;
    locker->dirty = true;
}

static int authentication_wait(struct locker *locker)
{
    if (!locker->authenticating || locker->cancelled_attempt)
        return 1000;
    int64_t now = monotonic_ms();
    int64_t remaining = locker->deadline_ms - now;
    if (now < 0 || remaining <= 0) {
        cancel_authentication(locker, now < 0 ? VIEW_UNAVAILABLE : VIEW_TIMED_OUT);
        return 0;
    }
    return remaining < 1000 ? (int)remaining : 1000;
}

static void keymap(void *data, struct wl_keyboard *keyboard, uint32_t format,
                   int32_t fd, uint32_t size)
{
    (void)keyboard;
    struct locker *locker = data;
    struct xkb_state *state = NULL;
    if (format == WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1 && size > 0 && size <= 4*1024*1024) {
        const char *text = mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0);
        if (text != MAP_FAILED) {
            size_t length = size - (text[size-1] == '\0');
            struct xkb_keymap *map = xkb_keymap_new_from_buffer(
                locker->xkb, text, length, XKB_KEYMAP_FORMAT_TEXT_V1, XKB_KEYMAP_COMPILE_NO_FLAGS);
            if (map) {
                state = xkb_state_new(map);
                xkb_keymap_unref(map);
            }
            munmap((void *)text, size);
        }
    }
    close(fd);
    xkb_state_unref(locker->keys);
    locker->keys = state;
    clear_password(locker);
}

static void enter(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                  struct wl_surface *surface, struct wl_array *keys)
{
    (void)keyboard; (void)serial; (void)surface; (void)keys;
    ((struct locker *)data)->focused = true;
}

static void leave(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                  struct wl_surface *surface)
{
    (void)keyboard; (void)serial; (void)surface;
    struct locker *locker = data;
    locker->focused = false;
    cancel_authentication(locker, VIEW_READY);
    clear_password(locker);
}

static int key_text(struct locker *locker, xkb_keycode_t key, xkb_keysym_t symbol,
                    char utf8[64])
{
    if (locker->compose &&
        xkb_compose_state_feed(locker->compose, symbol) == XKB_COMPOSE_FEED_ACCEPTED) {
        switch (xkb_compose_state_get_status(locker->compose)) {
        case XKB_COMPOSE_COMPOSING:
            return 0;
        case XKB_COMPOSE_COMPOSED: {
            int bytes = xkb_compose_state_get_utf8(locker->compose, utf8, 64);
            xkb_compose_state_reset(locker->compose);
            return bytes;
        }
        case XKB_COMPOSE_CANCELLED:
            xkb_compose_state_reset(locker->compose);
            return 0;
        case XKB_COMPOSE_NOTHING:
            break;
        }
    }
    return xkb_state_key_get_utf8(locker->keys, key, utf8, 64);
}

static void key(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                uint32_t time, uint32_t code, uint32_t state)
{
    (void)keyboard; (void)serial; (void)time;
    struct locker *locker = data;
    if (!locker->locked || !locker->focused || !locker->keys ||
        state != WL_KEYBOARD_KEY_STATE_PRESSED)
        return;
    xkb_keycode_t keycode = code+8;
    xkb_keysym_t symbol = xkb_state_key_get_one_sym(locker->keys, keycode);
    bool ctrl = xkb_state_mod_name_is_active(locker->keys, XKB_MOD_NAME_CTRL, XKB_STATE_MODS_EFFECTIVE) > 0;
    if (locker->authenticating) {
        if (symbol == XKB_KEY_Escape)
            cancel_authentication(locker, VIEW_READY);
        return;
    }
    if (symbol == XKB_KEY_Escape || (ctrl && (symbol == XKB_KEY_u || symbol == XKB_KEY_U))) {
        clear_password(locker);
        return;
    }
    if (ctrl || xkb_state_mod_name_is_active(locker->keys, XKB_MOD_NAME_LOGO, XKB_STATE_MODS_EFFECTIVE) > 0)
        return;
    if (symbol == XKB_KEY_Return || symbol == XKB_KEY_KP_Enter) {
        begin_authentication(locker);
        return;
    }
    if (symbol == XKB_KEY_BackSpace) {
        if (locker->compose)
            xkb_compose_state_reset(locker->compose);
        if (locker->length > 0) {
            size_t end = locker->length;
            do {
                --locker->length;
            } while (locker->length > 0 && (locker->password[locker->length] & 0xc0) == 0x80);
            explicit_bzero(locker->password+locker->length, end-locker->length);
            --locker->entered;
            locker->dirty = true;
        }
        return;
    }
    char text[64] = {0};
    int size = key_text(locker, keycode, symbol, text);
    if (size > 0 && size < (int)sizeof(text) && (unsigned char)text[0] >= ' ' &&
        text[0] != 0x7f && locker->length+(size_t)size < sizeof(locker->password)) {
        memcpy(locker->password+locker->length, text, (size_t)size);
        locker->length += (size_t)size;
        // Composed strings can contain multiple Unicode code points.
        for (int i = 0; i < size; ++i) {
            if ((text[i] & 0xc0) != 0x80)
                ++locker->entered;
        }
        locker->status = VIEW_READY;
        locker->dirty = true;
    }
    explicit_bzero(text, sizeof(text));
}

static void modifiers(void *data, struct wl_keyboard *keyboard, uint32_t serial,
                      uint32_t depressed, uint32_t latched, uint32_t locked, uint32_t group)
{
    (void)keyboard; (void)serial;
    struct locker *locker = data;
    if (locker->keys)
        xkb_state_update_mask(locker->keys, depressed, latched, locked, 0, 0, group);
}

static const struct wl_keyboard_listener keyboard_listener = {
    .keymap = keymap, .enter = enter, .leave = leave, .key = key, .modifiers = modifiers,
};

static void seat_capabilities(void *data, struct wl_seat *seat, uint32_t caps)
{
    struct locker *locker = data;
    if (caps & WL_SEAT_CAPABILITY_KEYBOARD) {
        if (!locker->keyboard) {
            locker->keyboard = wl_seat_get_keyboard(seat);
            if (!locker->keyboard || wl_keyboard_add_listener(locker->keyboard, &keyboard_listener, locker) < 0)
                locker->finished = true;
        }
    } else if (locker->keyboard) {
        wl_keyboard_release(locker->keyboard);
        locker->keyboard = NULL;
        locker->focused = false;
        cancel_authentication(locker, VIEW_READY);
        clear_password(locker);
    }
}

static void seat_name(void *data, struct wl_seat *seat, const char *name)
{
    (void)data; (void)seat; (void)name;
}

static const struct wl_seat_listener seat_listener = { .capabilities = seat_capabilities, .name = seat_name };

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    struct locker *locker = data;
    if (strcmp(interface, wl_compositor_interface.name) == 0 && version >= 3) {
        locker->compositor = wl_registry_bind(registry, name, &wl_compositor_interface, 3);
    } else if (strcmp(interface, wl_shm_interface.name) == 0) {
        locker->shm = wl_registry_bind(registry, name, &wl_shm_interface, 1);
    } else if (strcmp(interface, wl_output_interface.name) == 0) {
        struct lock_output *output = calloc(1, sizeof(*output));
        if (!output) {
            locker->finished = true;
            return;
        }
        output->locker = locker;
        output->name = name;
        output->scale = 1;
        output->output = wl_registry_bind(registry, name, &wl_output_interface, version >= 3 ? 3 : version);
        wl_list_insert(locker->outputs.prev, &output->link);
        if (!output->output || wl_output_add_listener(output->output, &output_listener, output) < 0)
            locker->finished = true;
        else if (locker->lock)
            place(output);
    } else if (strcmp(interface, wl_seat_interface.name) == 0 && version >= 3 && !locker->seat) {
        locker->seat = wl_registry_bind(registry, name, &wl_seat_interface, 3);
        if (!locker->seat || wl_seat_add_listener(locker->seat, &seat_listener, locker) < 0)
            locker->finished = true;
    } else if (strcmp(interface, ext_session_lock_manager_v1_interface.name) == 0) {
        locker->manager = wl_registry_bind(registry, name, &ext_session_lock_manager_v1_interface, 1);
    }
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)registry;
    struct locker *locker = data;
    struct lock_output *output, *next;
    wl_list_for_each_safe(output, next, &locker->outputs, link) {
        if (output->name != name)
            continue;
        if (output->role)
            ext_session_lock_surface_v1_destroy(output->role);
        if (output->surface)
            wl_surface_destroy(output->surface);
        if (wl_output_get_version(output->output) >= 3)
            wl_output_release(output->output);
        else
            wl_output_destroy(output->output);
        wl_list_remove(&output->link);
        free(output);
        break;
    }
}

static const struct wl_registry_listener registry_listener = {
    .global = global, .global_remove = global_remove,
};

static void locked_event(void *data, struct ext_session_lock_v1 *resource)
{
    (void)resource;
    ((struct locker *)data)->locked = true;
}

static void finished_event(void *data, struct ext_session_lock_v1 *resource)
{
    (void)resource;
    ((struct locker *)data)->finished = true;
}

static const struct ext_session_lock_v1_listener lock_listener = {
    .locked = locked_event, .finished = finished_event,
};

static bool update(struct locker *locker)
{
    time_t minute = time(NULL)/60;
    if (locker->minute != minute) {
        locker->minute = minute;
        locker->dirty = true;
    }
    if (locker->dirty) {
        struct lock_output *output;
        wl_list_for_each(output, &locker->outputs, link) {
            if (!draw(output))
                return false;
        }
        locker->dirty = false;
    }
    return true;
}

static bool finish_authentication(struct locker *locker)
{
    enum auth_result result;
    if (!auth_finish(&locker->attempt, &result))
        return true;
    // Dispatch queued focus changes before using a successful credential.
    if (!locker->cancelled_attempt && locker->focused && result == AUTH_APPROVED) {
        if (wl_display_roundtrip(locker->display) < 0)
            return false;
        (void)authentication_wait(locker);
    }
    locker->authenticating = false;
    if (locker->cancelled_attempt || !locker->focused)
        return true;
    if (result == AUTH_APPROVED) {
        locker->approved = true;
    } else {
        locker->status = result == AUTH_DENIED ? VIEW_DENIED : VIEW_UNAVAILABLE;
        locker->dirty = true;
    }
    return true;
}

static bool process_events(struct locker *locker)
{
    struct pollfd events[] = {
        { .fd = wl_display_get_fd(locker->display), .events = POLLIN },
        { .fd = locker->attempt.pidfd, .events = POLLIN },
        { .fd = locker->health_fd, .events = POLLIN },
    };
    if (wl_display_flush(locker->display) < 0) {
        if (errno != EAGAIN)
            return false;
        events[0].events |= POLLOUT;
    }
    int count = poll(events, sizeof(events)/sizeof(events[0]), authentication_wait(locker));
    if (count < 0)
        return errno == EINTR;
    if (events[0].revents & (POLLERR | POLLHUP | POLLNVAL))
        return false;
    if ((events[0].revents & POLLIN) && wl_display_dispatch(locker->display) < 0)
        return false;
    (void)authentication_wait(locker);
    if (events[1].revents & (POLLERR | POLLNVAL))
        return false;
    if (locker->authenticating && (locker->attempt.pidfd < 0 || events[1].revents & (POLLIN | POLLHUP)) &&
        !finish_authentication(locker))
        return false;
    if (events[2].revents & (POLLERR | POLLHUP | POLLNVAL))
        return false;
    if (events[2].revents & POLLIN) {
        uint8_t probe[8];
        ssize_t length = recv(locker->health_fd, probe, sizeof(probe), MSG_DONTWAIT);
        if (length == (ssize_t)sizeof(probe) &&
            send(locker->health_fd, probe, sizeof(probe), MSG_DONTWAIT | MSG_NOSIGNAL) < 0 &&
            errno != EAGAIN && errno != EINTR)
            return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    bool checking = argc == 2 && strcmp(argv[1], "--check") == 0;
    if ((!checking && argc != 1) || !auth_ready()) {
        fputs("luma-lock requires a root-owned /etc/pam.d/luma-lock policy\n", stderr);
        return 1;
    }
    const struct passwd *account = getpwuid(getuid());
    if (!account || getuid() != geteuid())
        return 1;
    if (checking)
        return 0;
    if (!getenv("WAYLAND_SOCKET") || prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == -1)
        return 1;
    struct locker locker = { .account = strdup(account->pw_name), .health_fd = -1,
                             .attempt = { .pidfd = -1, .result_fd = -1, .cancel_fd = -1 } };
    const char *health = getenv("LUMA_LOCK_HEALTH_FD");
    if (health) {
        char *end;
        long fd = strtol(health, &end, 10);
        if (fd < 3 || fd > INT_MAX || *end || fcntl((int)fd, F_SETFD, FD_CLOEXEC) < 0)
            return 1;
        locker.health_fd = (int)fd;
    }
    if (!locker.account)
        return 1;
    // The kernel may decline to lock memory in a constrained user session.
    (void)mlock(locker.password, sizeof(locker.password));
    locker.xkb = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    if (!locker.xkb)
        return 1;
    const char *locale = setlocale(LC_CTYPE, "");
    struct xkb_compose_table *table = xkb_compose_table_new_from_locale(
        locker.xkb, locale ? locale : "C", XKB_COMPOSE_COMPILE_NO_FLAGS);
    if (table) {
        locker.compose = xkb_compose_state_new(table, XKB_COMPOSE_STATE_NO_FLAGS);
        xkb_compose_table_unref(table);
    }

    wl_list_init(&locker.outputs);
    locker.display = wl_display_connect(NULL);
    if (!locker.display)
        return 1;
    struct wl_registry *registry = wl_display_get_registry(locker.display);
    if (!registry || wl_registry_add_listener(registry, &registry_listener, &locker) < 0 ||
        wl_display_roundtrip(locker.display) < 0 || locker.finished ||
        !locker.compositor || !locker.shm || !locker.seat || !locker.manager)
        return 1;
    locker.lock = ext_session_lock_manager_v1_lock(locker.manager);
    if (!locker.lock || ext_session_lock_v1_add_listener(locker.lock, &lock_listener, &locker) < 0)
        return 1;
    struct lock_output *output;
    wl_list_for_each(output, &locker.outputs, link)
        place(output);

    struct lock_accessibility accessibility = lock_accessibility_start();
    while (!locker.finished && !locker.approved &&
           wl_display_dispatch_pending(locker.display) >= 0 && update(&locker)) {
        if (locker.locked)
            lock_accessibility_update(&accessibility, locker.focused, locker.status);
        if (!process_events(&locker))
            break;
    }
    auth_cancel(&locker.attempt);
    lock_accessibility_close(&accessibility);

    clear_password(&locker);
    if (locker.finished || !locker.approved || !locker.locked)
        return 1;
    ext_session_lock_v1_unlock_and_destroy(locker.lock);
    return wl_display_roundtrip(locker.display) >= 0 ? 0 : 1;
}
