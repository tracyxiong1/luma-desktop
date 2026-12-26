/* Test-only byte-exact Wayland selection client. Use only a private Luma session. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client.h"
#include "primary-selection-client.h"
#include "text-input-client.h"

#define MAX_SENDS 16
#define IO_BUDGET (256 * 1024)
struct offer {
    struct wl_data_offer *object;
    struct zwp_primary_selection_offer_v1 *primary_object;
    char **mimes;
    size_t count;
    struct offer *next;
};
struct payload {
    char *mime;
    void *mapping;
    size_t size;
    bool sent;
};
struct source {
    struct wl_data_source *object;
    struct zwp_primary_selection_source_v1 *primary_object;
    struct payload formats[3];
    unsigned generation, users;
    bool cancelled, send_once, serial_sends;
    struct source *next;
};
struct send_job {
    int fd;
    struct source *source;
    char *mime;
    const void *mapping;
    uint64_t id, bytes, size;
    unsigned generation;
    bool active, done, blocked;
    char error[160];
};
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct wl_keyboard *keyboard;
static struct wl_pointer *pointer;
static struct xdg_wm_base *wm;
static struct wl_data_device_manager *manager;
static struct wl_data_device *device;
static struct zwp_primary_selection_device_manager_v1 *primary_manager;
static struct zwp_primary_selection_device_v1 *primary_device;
static struct zwp_text_input_manager_v3 *text_input_manager;
static struct zwp_text_input_v3 *text_input;
static bool text_input_focus, switch_field_on_click;
static uint32_t text_commits, text_done_serial;
static uint32_t text_enters, text_leaves, keyboard_leaves;
static char committed_text[256];
static char preedit_text[256];
static struct wl_surface *surface;
static struct xdg_surface *xdg;
static struct xdg_toplevel *top;
static struct wl_buffer *buffer;
static int window_width = 360, window_height = 240;
static struct offer *offers, *selection, *held_selection;
static struct offer *primary_selection, *held_primary_selection;
static struct source *sources, *current_source;
static struct send_job sends[MAX_SENDS];
static char held_send_mime[256];
static int receive_fd = -1, output_fd = -1, receive_capacity;
static int parked_receive_fd = -1, parked_output_fd = -1;
static bool running = true, ready, keyboard_focus, pointer_focus, active;
static bool receiving, reading, receive_eof;
static uint32_t input_serial;
static unsigned seq, sync_seq, offer_generation, source_generation;
static uint64_t receive_bytes, send_bytes, send_completed, send_id, blocked_events;
static char command_error[160], receive_error[160];
static const char *log_path;

static void json_string(FILE *out, const char *text) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)text; *p; p++) {
        if (*p == '"' || *p == '\\') fprintf(out, "\\%c", *p);
        else if (*p < 32) fprintf(out, "\\u%04x", *p);
        else fputc(*p, out);
    }
    fputc('"', out);
}
static void json_mimes(FILE *out, const struct offer *offer) {
    if (offer) for (size_t i = 0; i < offer->count; i++) {
        if (i) fputc(',', out);
        json_string(out, offer->mimes[i]);
    }
}
static void save(void) {
    char temporary[4096];
    if (snprintf(temporary, sizeof temporary, "%s.tmp", log_path) >= (int)sizeof temporary) abort();
    FILE *out = fopen(temporary, "w");
    if (!out) abort();
    unsigned sending = 0; bool blocked = false;
    for (int i = 0; i < MAX_SENDS; i++) {
        sending += sends[i].active;
        blocked |= sends[i].active && sends[i].blocked;
    }
    fprintf(out, "{\"seq\":%u,\"sync_seq\":%u,\"ready\":%s,\"active\":%s,"
            "\"keyboard_focus\":%s,\"input_serial\":%u,\"offer_generation\":%u,\"mimes\":[",
            seq, sync_seq, ready ? "true" : "false", active ? "true" : "false",
            keyboard_focus ? "true" : "false", input_serial, offer_generation);
    json_mimes(out, selection);
    fputs("],\"primary_mimes\":[", out);
    json_mimes(out, primary_selection);
    fprintf(out, "],\"receive\":{\"pipe_capacity\":%d,\"bytes\":%" PRIu64 ",\"eof\":%s,\"reading\":%s,\"active\":%s,\"error\":",
            receive_capacity, receive_bytes, receive_eof ? "true" : "false", reading ? "true" : "false", receiving ? "true" : "false");
    json_string(out, receive_error);
    fprintf(out, "},\"source\":{\"generation\":%u,\"offered\":%s,\"mime\":", source_generation,
            current_source && !current_source->cancelled ? "true" : "false");
    json_string(out, current_source ? current_source->formats[0].mime : "");
    fprintf(out, ",\"size\":%zu},\"send\":{\"bytes\":%" PRIu64 ",\"active\":%u,\"completed\":%" PRIu64
            ",\"blocked\":%s,\"blocked_events\":%" PRIu64 ",\"transfers\":[",
            current_source ? current_source->formats[0].size : 0, send_bytes, sending, send_completed,
            blocked ? "true" : "false", blocked_events);
    bool first = true;
    for (int i = 0; i < MAX_SENDS; i++) if (sends[i].id) {
        struct send_job *job = &sends[i];
        fprintf(out, "%s{\"id\":%" PRIu64 ",\"source_generation\":%u,\"bytes\":%" PRIu64
                ",\"size\":%" PRIu64 ",\"active\":%s,\"done\":%s,\"blocked\":%s,\"error\":",
                first ? "" : ",", job->id, job->generation, job->bytes, job->size,
                job->active ? "true" : "false", job->done ? "true" : "false", job->blocked ? "true" : "false");
        json_string(out, job->error);
        fputs(",\"mime\":", out); json_string(out, job->mime);
        fputc('}', out); first = false;
    }
    fprintf(out, "]},\"text_input\":{\"focused\":%s,\"committed\":",
            text_input_focus ? "true" : "false");
    json_string(out, committed_text);
    fprintf(out, ",\"commits\":%u,\"done_serial\":%u", text_commits, text_done_serial);
    fprintf(out, ",\"enters\":%u,\"leaves\":%u,\"keyboard_leaves\":%u",
            text_enters, text_leaves, keyboard_leaves);
    fputs(",\"preedit\":", out); json_string(out, preedit_text);
    fputs("},\"command_error\":", out); json_string(out, command_error); fputs("}\n", out);
    if (fclose(out) != 0 || rename(temporary, log_path) != 0) abort();
}
static int nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags < 0 ? -1 : fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}
static void receive_close(void) {
    if (receive_fd >= 0) close(receive_fd);
    if (output_fd >= 0) close(output_fd);
    receive_fd = output_fd = -1; receiving = reading = false;
}
static void receive_pump(void) {
    unsigned char bytes[65536]; size_t budget = IO_BUDGET;
    while (receiving && reading && budget) {
        ssize_t size = read(receive_fd, bytes, budget < sizeof bytes ? budget : sizeof bytes);
        if (size < 0 && errno == EINTR) continue;
        if (size < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
        if (size <= 0) {
            if (size == 0) receive_eof = true;
            else snprintf(receive_error, sizeof receive_error, "read: %s", strerror(errno));
            receive_close(); break;
        }
        size_t offset = 0;
        while (offset < (size_t)size) {
            ssize_t written = write(output_fd, bytes + offset, (size_t)size - offset);
            if (written < 0 && errno == EINTR) continue;
            if (written <= 0) {
                snprintf(receive_error, sizeof receive_error, "file write: %s", strerror(errno));
                receive_close(); break;
            }
            offset += (size_t)written; receive_bytes += (uint64_t)written;
        }
        budget -= (size_t)size;
    }
}
static void source_release(struct source *source) {
    if (!source->cancelled || source->users) return;
    struct source **entry = &sources;
    while (*entry && *entry != source) entry = &(*entry)->next;
    if (*entry) *entry = source->next;
    if (current_source == source) current_source = NULL;
    for (size_t i = 0; i < sizeof source->formats / sizeof source->formats[0]; i++) {
        struct payload *format = &source->formats[i];
        if (format->mapping) munmap(format->mapping, format->size);
        free(format->mime);
    }
    free(source);
}
static void send_close(struct send_job *job, bool done) {
    close(job->fd); job->fd = -1; job->active = job->blocked = false; job->done = done;
    if (done) send_completed++;
    struct source *source = job->source; job->source = NULL;
    source->users--; source_release(source);
}
static bool send_ready(const struct send_job *job) {
    if (!job->active || !strcmp(job->mime, held_send_mime)) return false;
    if (job->source->serial_sends)
        for (int i = 0; i < MAX_SENDS; i++)
            if (sends[i].active && sends[i].source == job->source && sends[i].id < job->id)
                return false;
    return true;
}
static void send_pump(struct send_job *job) {
    if (!send_ready(job)) return;
    size_t budget = IO_BUDGET;
    while (job->active && job->bytes < job->size && budget) {
        size_t amount = (size_t)(job->size - job->bytes);
        if (amount > budget) amount = budget;
        ssize_t written = write(job->fd, (const unsigned char *)job->mapping + job->bytes, amount);
        if (written < 0 && errno == EINTR) continue;
        if (written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!job->blocked) blocked_events++;
            job->blocked = true; break;
        }
        if (written <= 0) {
            snprintf(job->error, sizeof job->error, "write: %s", strerror(errno));
            send_close(job, false); break;
        }
        job->bytes += (uint64_t)written; send_bytes += (uint64_t)written;
        budget -= (size_t)written; job->blocked = false;
    }
    if (job->active && job->bytes == job->size) send_close(job, true);
}
static void source_target(void *data, struct wl_data_source *object, const char *mime) {
    (void)data; (void)object; (void)mime;
}
static void start_send(struct source *source, const char *mime, int fd) {
    struct payload *format = NULL;
    for (size_t i = 0; i < sizeof source->formats / sizeof source->formats[0]; i++) {
        if (source->formats[i].mime && !strcmp(mime, source->formats[i].mime)) {
            format = &source->formats[i];
            break;
        }
    }
    struct send_job *job = NULL;
    for (int i = 0; i < MAX_SENDS; i++) if (!sends[i].active && (!job || sends[i].id < job->id)) job = &sends[i];
    if (!job || !format || nonblocking(fd) < 0) {
        close(fd); snprintf(command_error, sizeof command_error, "send rejected: capacity, MIME or FD error"); save(); return;
    }
    char *sent_mime = strdup(format->mime); if (!sent_mime) abort();
    size_t size = source->send_once && format->sent ? 0 : format->size;
    free(job->mime);
    *job = (struct send_job){.fd=fd, .source=source, .mime=sent_mime, .mapping=format->mapping, .id=++send_id, .size=size,
                             .generation=source->generation, .active=true};
    format->sent = true;
    source->users++; send_pump(job); save();
}
static void source_send(void *data, struct wl_data_source *object, const char *mime, int fd) {
    (void)object; start_send(data, mime, fd);
}
static void source_cancelled(void *data, struct wl_data_source *object) {
    struct source *source = data;
    wl_data_source_destroy(object); source->object = NULL; source->cancelled = true;
    source_release(source); save();
}
static const struct wl_data_source_listener source_listener = {
    .target=source_target, .send=source_send, .cancelled=source_cancelled
};
static void primary_send(void *data, struct zwp_primary_selection_source_v1 *object, const char *mime, int fd) {
    (void)object; start_send(data, mime, fd);
}
static void primary_cancelled(void *data, struct zwp_primary_selection_source_v1 *object) {
    struct source *source = data;
    zwp_primary_selection_source_v1_destroy(object);
    source->primary_object = NULL;
    source->cancelled = true;
    source_release(source); save();
}
static const struct zwp_primary_selection_source_v1_listener primary_source_listener = {
    .send=primary_send, .cancelled=primary_cancelled
};
static struct offer *allocate_offer(void) {
    struct offer *offer = calloc(1, sizeof *offer); if (!offer) abort();
    offer->next = offers; offers = offer;
    return offer;
}
static void remember_mime(struct offer *offer, const char *mime) {
    if (offer->count >= 1024) { snprintf(command_error, sizeof command_error, "offer exceeds fixture capacity"); return; }
    char **values = realloc(offer->mimes, (offer->count + 1) * sizeof *values);
    if (!values) abort();
    offer->mimes = values; offer->mimes[offer->count++] = strdup(mime);
    if (!offer->mimes[offer->count - 1]) abort();
}
static void destroy_offer(struct offer *offer);
static void primary_offer_mime(void *data, struct zwp_primary_selection_offer_v1 *offer, const char *mime) {
    (void)offer; remember_mime(data, mime);
}
static const struct zwp_primary_selection_offer_v1_listener primary_offer_listener = {.offer=primary_offer_mime};
static void primary_data_offer(void *data, struct zwp_primary_selection_device_v1 *dev,
                               struct zwp_primary_selection_offer_v1 *offer) {
    (void)data; (void)dev;
    struct offer *value = allocate_offer();
    value->primary_object = offer;
    zwp_primary_selection_offer_v1_add_listener(offer, &primary_offer_listener, value);
}
static void primary_changed(void *data, struct zwp_primary_selection_device_v1 *dev,
                            struct zwp_primary_selection_offer_v1 *offer) {
    (void)data; (void)dev;
    struct offer *next = offer ? zwp_primary_selection_offer_v1_get_user_data(offer) : NULL;
    if (primary_selection && primary_selection != next && primary_selection != held_primary_selection)
        destroy_offer(primary_selection);
    primary_selection = next; save();
}
static const struct zwp_primary_selection_device_v1_listener primary_device_listener = {
    .data_offer=primary_data_offer, .selection=primary_changed
};
static void offer_mime(void *data, struct wl_data_offer *object, const char *mime) {
    (void)object; remember_mime(data, mime);
}
static const struct wl_data_offer_listener offer_listener = {.offer=offer_mime};
static void device_offer(void *data, struct wl_data_device *object, struct wl_data_offer *value) {
    (void)data; (void)object;
    struct offer *offer = allocate_offer();
    offer->object = value;
    wl_data_offer_add_listener(value, &offer_listener, offer);
}
static void destroy_offer(struct offer *offer) {
    struct offer **entry = &offers;
    while (*entry && *entry != offer) entry = &(*entry)->next;
    if (*entry) *entry = offer->next;
    if (offer->primary_object) zwp_primary_selection_offer_v1_destroy(offer->primary_object);
    else wl_data_offer_destroy(offer->object);
    for (size_t i = 0; i < offer->count; i++) free(offer->mimes[i]);
    free(offer->mimes); free(offer);
}
static void device_selection(void *data, struct wl_data_device *object, struct wl_data_offer *value) {
    (void)data; (void)object;
    struct offer *next = value ? wl_data_offer_get_user_data(value) : NULL;
    if (selection && selection != next && selection != held_selection) destroy_offer(selection);
    selection = next; offer_generation++; save();
}
static void device_enter(void *d, struct wl_data_device *v, uint32_t s, struct wl_surface *w,
                         wl_fixed_t x, wl_fixed_t y, struct wl_data_offer *o) {
    (void)d; (void)v; (void)s; (void)w; (void)x; (void)y; (void)o;
}
static void device_leave(void *d, struct wl_data_device *v) { (void)d; (void)v; }
static void device_motion(void *d, struct wl_data_device *v, uint32_t t, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)v; (void)t; (void)x; (void)y;
}
static void device_drop(void *d, struct wl_data_device *v) { (void)d; (void)v; }
static const struct wl_data_device_listener device_listener = {
    .data_offer=device_offer, .enter=device_enter, .leave=device_leave,
    .motion=device_motion, .drop=device_drop, .selection=device_selection
};
static void keymap(void *d, struct wl_keyboard *k, uint32_t f, int fd, uint32_t size) {
    (void)d; (void)k; (void)f; (void)size; close(fd);
}
static void key_enter(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *w, struct wl_array *keys) {
    (void)d; (void)k; (void)s; (void)keys; keyboard_focus = w == surface; save();
}
static void key_leave(void *d, struct wl_keyboard *k, uint32_t s, struct wl_surface *w) {
    (void)d; (void)k; (void)s;
    if (w == surface) keyboard_leaves++;
    keyboard_focus = false; input_serial = 0; save();
}
static void key(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t t, uint32_t code, uint32_t state) {
    (void)d; (void)k; (void)t; (void)code;
    if (keyboard_focus && state == WL_KEYBOARD_KEY_STATE_PRESSED) input_serial = serial;
    save();
}
static void modifiers(void *d, struct wl_keyboard *k, uint32_t s, uint32_t a, uint32_t b, uint32_t c, uint32_t g) {
    (void)d; (void)k; (void)s; (void)a; (void)b; (void)c; (void)g;
}
static void repeat(void *d, struct wl_keyboard *k, int32_t r, int32_t t) { (void)d; (void)k; (void)r; (void)t; }
static const struct wl_keyboard_listener keyboard_listener = {
    .keymap=keymap, .enter=key_enter, .leave=key_leave, .key=key, .modifiers=modifiers, .repeat_info=repeat
};
static void pointer_enter(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *w, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)p; (void)s; (void)x; (void)y; pointer_focus = w == surface;
}
static void pointer_leave(void *d, struct wl_pointer *p, uint32_t s, struct wl_surface *w) {
    (void)d; (void)p; (void)s; (void)w; pointer_focus = false;
}
static void motion(void *d, struct wl_pointer *p, uint32_t t, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)p; (void)t; (void)x; (void)y;
}
static void button(void *d, struct wl_pointer *p, uint32_t s, uint32_t t, uint32_t b, uint32_t state) {
    (void)d; (void)p; (void)t;
    if (pointer_focus && state == WL_POINTER_BUTTON_STATE_PRESSED) input_serial = s;
    if (switch_field_on_click && pointer_focus && keyboard_focus && text_input_focus
            && b == 0x110 && state == WL_POINTER_BUTTON_STATE_RELEASED) {
        switch_field_on_click = false;
        // Model a busy editor switching fields on release in the same wl_surface.
        usleep(12000);
        zwp_text_input_v3_disable(text_input);
        zwp_text_input_v3_commit(text_input);
        zwp_text_input_v3_enable(text_input);
        zwp_text_input_v3_set_surrounding_text(text_input, "second-field", 12, 12);
        zwp_text_input_v3_commit(text_input);
        text_commits += 2;
    }
    save();
}
static void axis(void *d, struct wl_pointer *p, uint32_t t, uint32_t a, wl_fixed_t v) {
    (void)d; (void)p; (void)t; (void)a; (void)v;
}
static const struct wl_pointer_listener pointer_listener = {
    .enter=pointer_enter, .leave=pointer_leave, .motion=motion, .button=button, .axis=axis
};
static void capabilities(void *d, struct wl_seat *value, uint32_t caps) {
    (void)d;
    if ((caps & WL_SEAT_CAPABILITY_KEYBOARD) && !keyboard) {
        keyboard = wl_seat_get_keyboard(value); wl_keyboard_add_listener(keyboard, &keyboard_listener, NULL);
    }
    if ((caps & WL_SEAT_CAPABILITY_POINTER) && !pointer) {
        pointer = wl_seat_get_pointer(value); wl_pointer_add_listener(pointer, &pointer_listener, NULL);
    }
}
static void seat_name(void *d, struct wl_seat *s, const char *name) { (void)d; (void)s; (void)name; }
static const struct wl_seat_listener seat_listener = {.capabilities=capabilities, .name=seat_name};
static void ping(void *d, struct xdg_wm_base *base, uint32_t serial) { (void)d; xdg_wm_base_pong(base, serial); }
static const struct xdg_wm_base_listener wm_listener = {.ping=ping};
static void text_enter(void *data, struct zwp_text_input_v3 *input, struct wl_surface *focused) {
    (void)data; (void)input;
    text_input_focus = focused == surface;
    if (text_input_focus) text_enters++;
    save();
}
static void text_leave(void *data, struct zwp_text_input_v3 *input, struct wl_surface *focused) {
    (void)data; (void)input;
    if (focused == surface) text_leaves++;
    text_input_focus = false;
    switch_field_on_click = false;
    save();
}
static void text_preedit(void *data, struct zwp_text_input_v3 *input, const char *text, int32_t begin, int32_t end) {
    (void)data; (void)input; (void)begin; (void)end;
    snprintf(preedit_text, sizeof preedit_text, "%s", text ? text : "");
}
static void text_commit_string(void *data, struct zwp_text_input_v3 *input, const char *text) {
    (void)data; (void)input;
    snprintf(committed_text, sizeof committed_text, "%s", text ? text : "");
}
static void text_delete(void *data, struct zwp_text_input_v3 *input, uint32_t before, uint32_t after) {
    (void)data; (void)input; (void)before; (void)after;
}
static void text_done(void *data, struct zwp_text_input_v3 *input, uint32_t serial) {
    (void)data; (void)input;
    text_done_serial = serial;
    save();
}
static const struct zwp_text_input_v3_listener text_listener = {
    .enter=text_enter, .leave=text_leave, .preedit_string=text_preedit,
    .commit_string=text_commit_string, .delete_surrounding_text=text_delete, .done=text_done,
};
static uint32_t capped(uint32_t value, uint32_t maximum) { return value < maximum ? value : maximum; }
static void global(void *d, struct wl_registry *registry, uint32_t id, const char *name, uint32_t version) {
    (void)d;
    if (!strcmp(name, "wl_compositor")) compositor = wl_registry_bind(registry, id, &wl_compositor_interface, capped(version, 4));
    else if (!strcmp(name, "wl_shm")) shm = wl_registry_bind(registry, id, &wl_shm_interface, 1);
    else if (!strcmp(name, "xdg_wm_base")) {
        wm = wl_registry_bind(registry, id, &xdg_wm_base_interface, 1); xdg_wm_base_add_listener(wm, &wm_listener, NULL);
    } else if (!strcmp(name, "wl_seat")) {
        seat = wl_registry_bind(registry, id, &wl_seat_interface, capped(version, 4));
        wl_seat_add_listener(seat, &seat_listener, NULL);
    } else if (!strcmp(name, "wl_data_device_manager")) {
        /* Version 1 avoids DND action events; this fixture only handles clipboard. */
        manager = wl_registry_bind(registry, id, &wl_data_device_manager_interface, 1);
    } else if (!strcmp(name, zwp_primary_selection_device_manager_v1_interface.name)) {
        primary_manager = wl_registry_bind(registry, id, &zwp_primary_selection_device_manager_v1_interface, 1);
    } else if (getenv("LUMA_SELECTION_TEXT_INPUT") && !strcmp(name, zwp_text_input_manager_v3_interface.name)) {
        text_input_manager = wl_registry_bind(registry, id, &zwp_text_input_manager_v3_interface, 1);
    }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) { (void)d; (void)r; (void)id; }
static const struct wl_registry_listener registry_listener = {.global=global, .global_remove=removed};
static void configured(void *d, struct xdg_surface *value, uint32_t serial) {
    (void)d; xdg_surface_ack_configure(value, serial);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, window_width, window_height);
    wl_surface_commit(surface); ready = true; save();
}
static const struct xdg_surface_listener surface_listener = {.configure=configured};
static void top_configure(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {
    (void)d; (void)t; (void)w; (void)h; uint32_t *state; active = false;
    wl_array_for_each(state, states) if (*state == XDG_TOPLEVEL_STATE_ACTIVATED) active = true;
    save();
}
static void top_close(void *d, struct xdg_toplevel *t) { (void)d; (void)t; running = false; }
static const struct xdg_toplevel_listener top_listener = {.configure=top_configure, .close=top_close};
static void sync_done(void *data, struct wl_callback *callback, uint32_t serial) {
    (void)serial; sync_seq = (unsigned)(uintptr_t)data; wl_callback_destroy(callback); save();
}
static const struct wl_callback_listener sync_listener = {.done=sync_done};
static bool has_mime(const struct offer *offer, const char *mime) {
    if (offer) for (size_t i = 0; i < offer->count; i++) if (!strcmp(mime, offer->mimes[i])) return true;
    return false;
}
static void watch_primary(void) {
    if (!primary_device) {
        primary_device = zwp_primary_selection_device_manager_v1_get_device(primary_manager, seat);
        zwp_primary_selection_device_v1_add_listener(primary_device, &primary_device_listener, NULL);
    }
}
static void set_primary_source(struct source *source) {
    watch_primary();
    source->primary_object = zwp_primary_selection_device_manager_v1_create_source(primary_manager);
    zwp_primary_selection_source_v1_add_listener(source->primary_object, &primary_source_listener, source);
    zwp_primary_selection_source_v1_offer(source->primary_object, source->formats[0].mime);
    zwp_primary_selection_device_v1_set_selection(primary_device, source->primary_object, input_serial);
}
static bool load_payload(struct payload *format, const char *mime, const char *path) {
    struct stat statbuf;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0 || fstat(fd, &statbuf) < 0 || !S_ISREG(statbuf.st_mode) ||
        statbuf.st_size < 0 || (uintmax_t)statbuf.st_size > SIZE_MAX) {
        if (fd >= 0) close(fd);
        snprintf(command_error, sizeof command_error, "offer requires a readable regular file");
        return false;
    }
    size_t size = (size_t)statbuf.st_size;
    void *mapping = size ? mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0) : NULL;
    close(fd);
    if (mapping == MAP_FAILED) {
        snprintf(command_error, sizeof command_error, "mmap: %s", strerror(errno));
        return false;
    }
    format->mime = strdup(mime); if (!format->mime) abort();
    format->mapping = mapping; format->size = size;
    return true;
}
static void text_command(char **words, size_t count) {
    if (!text_input || !text_input_focus)
        snprintf(command_error, sizeof command_error, "text input requires focus");
    else if (!strcmp(words[0], "text-switch-on-click") && count == 1)
        switch_field_on_click = true;
    else if (!strcmp(words[0], "text-enable") && count == 1)
        zwp_text_input_v3_enable(text_input);
    else if (!strcmp(words[0], "text-disable") && count == 1)
        zwp_text_input_v3_disable(text_input);
    else if (!strcmp(words[0], "text-sensitive") && count == 1)
        zwp_text_input_v3_set_content_type(text_input,
            ZWP_TEXT_INPUT_V3_CONTENT_HINT_HIDDEN_TEXT | ZWP_TEXT_INPUT_V3_CONTENT_HINT_SENSITIVE_DATA,
            ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_PASSWORD);
    else if (!strcmp(words[0], "text-surrounding") && count == 2 && strlen(words[1]) < 4000)
        zwp_text_input_v3_set_surrounding_text(text_input, words[1], strlen(words[1]), strlen(words[1]));
    else if (!strcmp(words[0], "text-cursor") && count == 5) {
        int32_t rectangle[4];
        for (size_t i = 0; i < 4; i++) {
            char *end;
            errno = 0;
            long value = strtol(words[i + 1], &end, 10);
            if (errno || *end || value < INT32_MIN || value > INT32_MAX) {
                snprintf(command_error, sizeof command_error, "invalid text cursor coordinate");
                return;
            }
            rectangle[i] = value;
        }
        zwp_text_input_v3_set_cursor_rectangle(text_input, rectangle[0], rectangle[1], rectangle[2], rectangle[3]);
    } else if (!strcmp(words[0], "text-commit") && count == 1) {
        text_commits++;
        zwp_text_input_v3_commit(text_input);
    } else
        snprintf(command_error, sizeof command_error, "invalid text input command");
}
static void command(char *line) {
    char *words[9], *context = NULL; size_t count = 0;
    for (char *word = strtok_r(line, " \t\r", &context); word && count < 9; word = strtok_r(NULL, " \t\r", &context)) words[count++] = word;
    seq++; command_error[0] = 0;
    if (!count) snprintf(command_error, sizeof command_error, "empty command");
    else if (!strncmp(words[0], "text-", 5)) text_command(words, count);
    else if (!strcmp(words[0], "hold-send") && count == 2 && strlen(words[1]) < sizeof held_send_mime) {
        strcpy(held_send_mime, words[1]);
    } else if (!strcmp(words[0], "resume-send") && count == 1) {
        held_send_mime[0] = 0;
    } else if (!strcmp(words[0], "abort-send") && count == 1) {
        for (int i = 0; i < MAX_SENDS; i++)
            if (sends[i].active) send_close(&sends[i], false);
    } else if ((!strcmp(words[0], "send-once") || !strcmp(words[0], "send-in-order")) && count == 1) {
        if (!current_source)
            snprintf(command_error, sizeof command_error, "no current clipboard source");
        else if (!strcmp(words[0], "send-once"))
            current_source->send_once = true;
        else
            current_source->serial_sends = true;
    } else if (!strcmp(words[0], "clear-selection") && count == 1) {
        if (!keyboard_focus || !input_serial)
            snprintf(command_error, sizeof command_error, "clear requires a real focused key/button press");
        else
            wl_data_device_set_selection(device, NULL, input_serial);
    } else if ((!strcmp(words[0], "retire-source") || !strcmp(words[0], "send-and-retire")) && count == 1) {
        struct source *source = current_source;
        if (!source || !source->object)
            snprintf(command_error, sizeof command_error, "no current clipboard source");
        else {
            if (!strcmp(words[0], "send-and-retire")) {
                held_send_mime[0] = 0;
                for (int i = 0; i < MAX_SENDS; i++) {
                    if (!sends[i].active || sends[i].source != source) continue;
                    send_pump(&sends[i]);
                    if (!sends[i].done)
                        snprintf(command_error, sizeof command_error, "the send could not finish in one dispatch");
                }
            }
            /* An already received send descriptor outlives its Wayland source. */
            wl_data_source_destroy(source->object);
            source->object = NULL;
            source->cancelled = true;
            source_release(source);
        }
    } else if (!strcmp(words[0], "watch-primary") && count == 1) {
        if (primary_manager) watch_primary();
        else snprintf(command_error, sizeof command_error, "primary selection unavailable");
    } else if ((!strcmp(words[0], "hold-offer") || !strcmp(words[0], "hold-primary")) && count == 1) {
        bool primary = !strcmp(words[0], "hold-primary");
        struct offer *current = primary ? primary_selection : selection;
        struct offer **held = primary ? &held_primary_selection : &held_selection;
        if (!current) snprintf(command_error, sizeof command_error, "no current offer");
        else {
            if (*held && *held != current) destroy_offer(*held);
            *held = current;
        }
    } else if ((!strcmp(words[0], "receive") || !strcmp(words[0], "receive-held") ||
                !strcmp(words[0], "receive-primary") || !strcmp(words[0], "receive-primary-held")) &&
               (count == 4 || (count == 5 && !strcmp(words[4], "page")))) {
        struct offer *offer = selection;
        if (!strcmp(words[0], "receive-held")) offer = held_selection;
        if (!strcmp(words[0], "receive-primary")) offer = primary_selection;
        if (!strcmp(words[0], "receive-primary-held")) offer = held_primary_selection;
        if (receiving) snprintf(command_error, sizeof command_error, "receive already active; cancel first");
        else if (!has_mime(offer, words[1])) snprintf(command_error, sizeof command_error, "MIME absent from current offer");
        else if (strcmp(words[3], "0") && strcmp(words[3], "1")) snprintf(command_error, sizeof command_error, "paused must be 0 or 1");
        else {
            struct stat statbuf; int fds[2];
            output_fd = open(words[2], O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NONBLOCK, 0600);
            if (output_fd < 0 || fstat(output_fd, &statbuf) < 0 || !S_ISREG(statbuf.st_mode) || pipe2(fds, O_CLOEXEC | O_NONBLOCK) < 0) {
                snprintf(command_error, sizeof command_error, "cannot open receive file or pipe"); receive_close();
            } else if (count == 5 && fcntl(fds[0], F_SETPIPE_SZ, 4096) < 0) {
                close(fds[0]); close(fds[1]); receive_close();
                snprintf(command_error, sizeof command_error, "cannot bound the receive pipe to one page");
            } else {
                receive_fd = fds[0]; receive_capacity = fcntl(receive_fd, F_GETPIPE_SZ); receiving = true; reading = !strcmp(words[3], "0");
                receive_bytes = 0; receive_eof = false; receive_error[0] = 0;
                if (offer->primary_object) zwp_primary_selection_offer_v1_receive(offer->primary_object, words[1], fds[1]);
                else wl_data_offer_receive(offer->object, words[1], fds[1]);
                close(fds[1]);
            }
        }
    } else if (!strcmp(words[0], "read") && count == 1) {
        if (receiving) reading = true; else snprintf(command_error, sizeof command_error, "no active receive");
    } else if (!strcmp(words[0], "pause") && count == 1) {
        if (receiving) reading = false; else snprintf(command_error, sizeof command_error, "no active receive");
    } else if (!strcmp(words[0], "park-receive") && count == 1) {
        if (!receiving || reading || receive_bytes || parked_receive_fd >= 0)
            snprintf(command_error, sizeof command_error, "parking requires a paused unread receive and an empty slot");
        else {
            parked_receive_fd = receive_fd;
            parked_output_fd = output_fd;
            receive_fd = output_fd = -1;
            receiving = false;
        }
    } else if (!strcmp(words[0], "resume-parked-receive") && count == 1) {
        if (receiving || parked_receive_fd < 0)
            snprintf(command_error, sizeof command_error, "resuming requires an idle receiver and a parked receive");
        else {
            receive_fd = parked_receive_fd;
            output_fd = parked_output_fd;
            parked_receive_fd = parked_output_fd = -1;
            receive_capacity = fcntl(receive_fd, F_GETPIPE_SZ);
            receiving = reading = true;
            receive_bytes = 0;
            receive_eof = false;
            receive_error[0] = 0;
        }
    } else if (!strcmp(words[0], "cancel") && count == 1) receive_close();
    else if ((!strcmp(words[0], "offer") && count >= 3 && count <= 8)
             || (!strcmp(words[0], "transient-offer") && (count == 3 || count == 4))
             || (!strcmp(words[0], "offer-primary") && count == 3)) {
        bool primary = !strcmp(words[0], "offer-primary");
        if (!keyboard_focus || !input_serial) snprintf(command_error, sizeof command_error, "offer requires a real focused key/button press");
        else if (primary && !primary_manager) snprintf(command_error, sizeof command_error, "primary selection unavailable");
        else {
            struct source *value = calloc(1, sizeof *value); if (!value) abort();
            size_t formats = (count - 1) / 2;
            bool loaded = true;
            for (size_t i = 0; loaded && i < formats; i++)
                loaded = load_payload(&value->formats[i], words[i * 2 + 1], words[i * 2 + 2]);
            if (!loaded) {
                value->cancelled = true;
                source_release(value);
            } else {
                value->generation = ++source_generation;
                value->next = sources; sources = current_source = value;
                if (primary) set_primary_source(value);
                else {
                    value->object = wl_data_device_manager_create_data_source(manager);
                    wl_data_source_add_listener(value->object, &source_listener, value);
                    for (size_t i = 0; i < formats; i++)
                        wl_data_source_offer(value->object, value->formats[i].mime);
                    if (count % 2 == 0) wl_data_source_offer(value->object, words[count - 1]);
                    wl_data_device_set_selection(device, value->object, input_serial);
                    if (!strcmp(words[0], "transient-offer")) {
                        wl_data_source_destroy(value->object);
                        value->object = NULL;
                    }
                }
            }
        }
    } else if (!strcmp(words[0], "sync") && count == 1) {
        struct wl_callback *callback = wl_display_sync(display);
        wl_callback_add_listener(callback, &sync_listener, (void *)(uintptr_t)seq);
    } else if (!strcmp(words[0], "quit") && count == 1) running = false;
    else snprintf(command_error, sizeof command_error, "invalid command or arguments");
    save();
}
int main(void) {
    log_path = getenv("LUMA_SELECTION_PROTOCOL_LOG");
    if (!log_path || !getenv("WAYLAND_DISPLAY") || !getenv("XDG_RUNTIME_DIR")) return 2;
    signal(SIGPIPE, SIG_IGN);
    if (nonblocking(STDIN_FILENO) < 0) return 2;
    display = wl_display_connect(NULL); if (!display) return 3;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !wm || !seat || !manager) return 4;
    device = wl_data_device_manager_get_data_device(manager, seat);
    wl_data_device_add_listener(device, &device_listener, NULL);
    if (text_input_manager) {
        text_input = zwp_text_input_manager_v3_get_text_input(text_input_manager, seat);
        zwp_text_input_v3_add_listener(text_input, &text_listener, NULL);
    }
    const char *fixed_size = getenv("LUMA_SELECTION_FIXED_SIZE");
    char trailing;
    if (fixed_size && (sscanf(fixed_size, "%4dx%4d%c", &window_width, &window_height, &trailing) != 2
        || window_width <= 0 || window_width > 4096 || window_height <= 0 || window_height > 4096))
        return 4;
    int fd = memfd_create("luma-selection-protocol", MFD_CLOEXEC);
    size_t size = (size_t)window_width * window_height * 4;
    if (fd < 0 || ftruncate(fd, (off_t)size) < 0) return 4;
    uint32_t *pixels = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED) return 4;
    for (size_t i = 0; i < size / 4; i++) pixels[i] = 0xff286b59;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, (int32_t)size);
    buffer = wl_shm_pool_create_buffer(pool, 0, window_width, window_height, window_width * 4,
                                      WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool); munmap(pixels, size); close(fd);
    surface = wl_compositor_create_surface(compositor);
    xdg = xdg_wm_base_get_xdg_surface(wm, surface); xdg_surface_add_listener(xdg, &surface_listener, NULL);
    top = xdg_surface_get_toplevel(xdg); xdg_toplevel_add_listener(top, &top_listener, NULL);
    if (fixed_size) xdg_toplevel_set_min_size(top, window_width, window_height);
    xdg_toplevel_set_title(top, "Luma Selection Probe");
    const char *app_id = getenv("LUMA_SELECTION_APP_ID");
    xdg_toplevel_set_app_id(top, app_id ? app_id : "org.luma.SelectionProtocol");
    wl_surface_commit(surface); save();
    char input[8192]; size_t used = 0; int result = 0;
    while (running) {
        while (wl_display_prepare_read(display) != 0) if (wl_display_dispatch_pending(display) < 0) { result = 5; goto finish; }
        int flushed = wl_display_flush(display);
        if (flushed < 0 && errno != EAGAIN) { wl_display_cancel_read(display); result = 5; break; }
        struct pollfd fds[3 + MAX_SENDS] = {
            {wl_display_get_fd(display), POLLIN | (flushed < 0 ? POLLOUT : 0), 0}, {STDIN_FILENO, POLLIN, 0},
            {receiving && reading ? receive_fd : -1, POLLIN, 0}
        };
        for (int i = 0; i < MAX_SENDS; i++) {
            struct send_job *job = &sends[i];
            fds[3 + i] = (struct pollfd){send_ready(job) ? job->fd : -1, POLLOUT, 0};
        }
        int polled = poll(fds, 3 + MAX_SENDS, -1);
        if (polled < 0) { wl_display_cancel_read(display); if (errno == EINTR) continue; result = 6; break; }
        if (fds[0].revents & POLLIN) {
            if (wl_display_read_events(display) < 0) { result = 7; break; }
        } else wl_display_cancel_read(display);
        if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) { result = 7; break; }
        if (wl_display_dispatch_pending(display) < 0) { result = 8; break; }
        bool changed = false;
        if (fds[2].revents && receiving && reading) { receive_pump(); changed = true; }
        for (int i = 0; i < MAX_SENDS; i++) if (fds[3 + i].revents && sends[i].active) { send_pump(&sends[i]); changed = true; }
        if (changed) save();
        if (fds[1].revents & (POLLIN | POLLHUP)) {
            ssize_t amount = read(STDIN_FILENO, input + used, sizeof input - used - 1);
            if (amount < 0 && (errno == EINTR || errno == EAGAIN)) continue;
            if (amount <= 0) break;
            used += (size_t)amount; input[used] = 0;
            char *start = input, *newline;
            while (running && (newline = strchr(start, '\n'))) { *newline = 0; command(start); start = newline + 1; }
            size_t remaining = used - (size_t)(start - input); memmove(input, start, remaining); used = remaining;
            if (used == sizeof input - 1) { snprintf(command_error, sizeof command_error, "command too long"); save(); result = 9; break; }
        }
    }
finish:
    receive_close();
    if (parked_receive_fd >= 0) close(parked_receive_fd);
    if (parked_output_fd >= 0) close(parked_output_fd);
    for (int i = 0; i < MAX_SENDS; i++) if (sends[i].active) send_close(&sends[i], false);
    while (offers) destroy_offer(offers);
    selection = primary_selection = NULL;
    while (sources) {
        struct source *value = sources;
        if (value->object) wl_data_source_destroy(value->object);
        if (value->primary_object) zwp_primary_selection_source_v1_destroy(value->primary_object);
        value->cancelled = true; source_release(value);
    }
    if (primary_device) zwp_primary_selection_device_v1_destroy(primary_device);
    if (primary_manager) zwp_primary_selection_device_manager_v1_destroy(primary_manager);
    if (text_input) zwp_text_input_v3_destroy(text_input);
    if (text_input_manager) zwp_text_input_manager_v3_destroy(text_input_manager);
    ready = false; save();
    for (int i = 0; i < MAX_SENDS; i++) free(sends[i].mime);
    wl_display_disconnect(display); return result;
}
