/* Test-only native Wayland client; deliberately does not filter modal input. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>
#include "fractional-scale-client.h"
#include "viewporter-client.h"
#include "xdg-shell-client.h"
#include "xdg-dialog-client.h"
#include "xdg-foreign-client.h"

struct window {
    struct wl_surface *surface;
    struct xdg_surface *xdg;
    struct xdg_toplevel *top;
    struct xdg_dialog_v1 *dialog;
    struct wl_buffer *buffer;
    struct wp_fractional_scale_v1 *fractional_scale;
    struct wp_viewport *viewport;
    struct zxdg_exported_v2 *export;
    struct zxdg_imported_v2 *import;
    char handle[64];
    bool revoked;
    unsigned keys, key_releases, keyboard_enters, presses, releases, configures;
    uint32_t first_held, last_held;
    uint32_t preferred_scale, configure_scale, first_buffer_scale;
    unsigned scale_updates;
    bool hold_configures;
    int width, height;
    int configured_width, configured_height;
    int first_width, first_height;
    bool active, visible, resizing;
};
static struct window windows[4];
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wp_fractional_scale_manager_v1 *fractional_scale_manager;
static struct wp_viewporter *viewporter;
static struct xdg_wm_base *wm;
static struct xdg_wm_dialog_v1 *dialogs;
static struct zxdg_exporter_v2 *exporter;
static struct zxdg_importer_v2 *importer;
static struct wl_keyboard *keyboard;
static struct wl_pointer *pointer;
static struct wl_seat *input_seat;
static uint32_t press_serial;
static int keyboard_focus = -1, pointer_focus = -1, sequence;
static const char *destination;
static const char *title_prefix;
static const char *app_id;
static bool fit_configures;
static bool track_fractional_scale;

struct output {
    struct wl_output *wl;
    uint32_t global;
    char name[64];
};
static struct output outputs[8];
static size_t output_count;

static void output_geometry(void *data, struct wl_output *output, int32_t x, int32_t y,
                            int32_t width, int32_t height, int32_t subpixel, const char *make,
                            const char *model, int32_t transform) {
    (void)data; (void)output; (void)x; (void)y; (void)width; (void)height;
    (void)subpixel; (void)make; (void)model; (void)transform;
}
static void output_mode(void *data, struct wl_output *output, uint32_t flags,
                        int32_t width, int32_t height, int32_t refresh) {
    (void)data; (void)output; (void)flags; (void)width; (void)height; (void)refresh;
}
static void output_done(void *data, struct wl_output *output) { (void)data; (void)output; }
static void output_scale(void *data, struct wl_output *output, int32_t scale) {
    (void)data; (void)output; (void)scale;
}
static void output_name(void *data, struct wl_output *output, const char *name) {
    (void)output;
    struct output *item = data;
    snprintf(item->name, sizeof item->name, "%s", name);
}
static void output_description(void *data, struct wl_output *output, const char *description) {
    (void)data; (void)output; (void)description;
}
static const struct wl_output_listener output_listener = {
    .geometry=output_geometry, .mode=output_mode, .done=output_done, .scale=output_scale,
    .name=output_name, .description=output_description,
};

static struct wl_output *output_named(const char *name) {
    for (size_t i = 0; i < output_count; i++)
        if (outputs[i].wl && !strcmp(outputs[i].name, name)) return outputs[i].wl;
    fprintf(stderr, "Output is not available: %s\n", name);
    abort();
}

static int index_of(struct wl_surface *surface) {
    for (int i = 0; i < 4; i++) if (windows[i].surface == surface) return i;
    return -1;
}
static void save(void) {
    char temporary[4096];
    if (snprintf(temporary, sizeof temporary, "%s.tmp", destination) >= (int)sizeof temporary) abort();
    FILE *out = fopen(temporary, "w");
    if (!out) abort();
    fprintf(out, "{\"sequence\":%d,\"keyboard\":%d,\"pointer\":%d,\"windows\":[", sequence, keyboard_focus, pointer_focus);
    for (int i = 0; i < 4; i++) {
        fprintf(out, "%s{\"keys\":%u,\"key_releases\":%u,\"keyboard_enters\":%u,\"presses\":%u,\"releases\":%u,\"active\":%s,\"visible\":%s,\"resizing\":%s,\"configures\":%u,\"handle\":\"%s\",\"revoked\":%s",
                i ? "," : "", windows[i].keys, windows[i].key_releases, windows[i].keyboard_enters,
                windows[i].presses, windows[i].releases,
                windows[i].active ? "true" : "false", windows[i].visible ? "true" : "false",
                windows[i].resizing ? "true" : "false", windows[i].configures,
                windows[i].handle, windows[i].revoked ? "true" : "false");
        if (track_fractional_scale)
            fprintf(out, ",\"preferred_scale\":%u,\"configure_scale\":%u,\"first_buffer_scale\":%u,\"scale_updates\":%u",
                    windows[i].preferred_scale, windows[i].configure_scale,
                    windows[i].first_buffer_scale, windows[i].scale_updates);
        fputc('}', out);
    }
    fputs("]}\n", out); fclose(out);
    if (rename(temporary, destination) != 0) abort();
}
static void keymap(void *d, struct wl_keyboard *k, uint32_t format, int fd, uint32_t size) {
    (void)d; (void)k; (void)format; (void)size; close(fd);
}
static void key_enter(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s, struct wl_array *keys) {
    (void)d; (void)k; (void)serial; (void)keys;
    keyboard_focus = index_of(s);
    if (keyboard_focus >= 0) windows[keyboard_focus].keyboard_enters++;
    save();
}
static void key_leave(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s) {
    (void)d; (void)k; (void)serial; (void)s; keyboard_focus = -1; save();
}
static void key(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d; (void)k; (void)serial; (void)time; (void)code;
    if (keyboard_focus >= 0) {
        if (state == WL_KEYBOARD_KEY_STATE_PRESSED) windows[keyboard_focus].keys++;
        else windows[keyboard_focus].key_releases++;
    }
    save();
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
    (void)d; (void)p; (void)serial; (void)x; (void)y; pointer_focus = index_of(s); save();
}
static void pointer_leave(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s) {
    (void)d; (void)p; (void)serial; (void)s; pointer_focus = -1; save();
}
static void motion(void *d, struct wl_pointer *p, uint32_t time, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)p; (void)time; (void)x; (void)y;
}
static void button(void *d, struct wl_pointer *p, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d; (void)p; (void)serial; (void)time; (void)code;
    if (pointer_focus >= 0) {
        if (state == WL_POINTER_BUTTON_STATE_PRESSED) { windows[pointer_focus].presses++; press_serial = serial; }
        else windows[pointer_focus].releases++;
    }
    save();
}
static void axis(void *d, struct wl_pointer *p, uint32_t time, uint32_t axis, wl_fixed_t value) {
    (void)d; (void)p; (void)time; (void)axis; (void)value;
}
static const struct wl_pointer_listener pointer_listener = {
    .enter=pointer_enter, .leave=pointer_leave, .motion=motion, .button=button, .axis=axis
};
static void capabilities(void *d, struct wl_seat *seat, uint32_t caps) {
    (void)d;
    if ((caps & WL_SEAT_CAPABILITY_KEYBOARD) && !keyboard) {
        keyboard = wl_seat_get_keyboard(seat); wl_keyboard_add_listener(keyboard, &keyboard_listener, NULL);
    }
    if ((caps & WL_SEAT_CAPABILITY_POINTER) && !pointer) {
        pointer = wl_seat_get_pointer(seat); wl_pointer_add_listener(pointer, &pointer_listener, NULL);
    }
}
static void seat_name(void *d, struct wl_seat *seat, const char *name) { (void)d; (void)seat; (void)name; }
static const struct wl_seat_listener seat_listener = {.capabilities=capabilities, .name=seat_name};
static void ping(void *d, struct xdg_wm_base *base, uint32_t serial) { (void)d; xdg_wm_base_pong(base, serial); }
static const struct xdg_wm_base_listener wm_listener = {.ping=ping};
static void exported_handle(void *data, struct zxdg_exported_v2 *exported, const char *handle) {
    (void)exported;
    struct window *window = data;
    if (strlen(handle) >= sizeof window->handle ||
        strspn(handle, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") != strlen(handle))
        abort();
    strcpy(window->handle, handle);
    save();
}
static const struct zxdg_exported_v2_listener export_listener = { .handle=exported_handle };
static void import_revoked(void *data, struct zxdg_imported_v2 *imported) {
    (void)imported;
    struct window *window = data;
    window->revoked = true;
    save();
}
static const struct zxdg_imported_v2_listener import_listener = { .destroyed=import_revoked };
/* Only the independent reference probe needs exact notification identity. */
static void reference_revoked(void *data, struct zxdg_imported_v2 *imported) {
    struct window *slot = data;
    if (slot->import != imported || slot->revoked) abort();
    import_revoked(data, imported);
}
static const struct zxdg_imported_v2_listener reference_listener = { .destroyed=reference_revoked };
static void preferred_scale(void *data, struct wp_fractional_scale_v1 *fractional_scale, uint32_t scale) {
    (void)fractional_scale;
    struct window *w = data;
    w->preferred_scale = scale;
    w->scale_updates++;
    save();
}
static const struct wp_fractional_scale_v1_listener fractional_scale_listener = {
    .preferred_scale=preferred_scale,
};

static void global(void *d, struct wl_registry *registry, uint32_t id, const char *name, uint32_t version) {
    (void)d; (void)version;
    if (!strcmp(name,"wl_compositor")) compositor = wl_registry_bind(registry,id,&wl_compositor_interface,4);
    else if (!strcmp(name,"wl_shm")) shm = wl_registry_bind(registry,id,&wl_shm_interface,1);
    else if (track_fractional_scale && !strcmp(name,"wp_fractional_scale_manager_v1"))
        fractional_scale_manager = wl_registry_bind(registry,id,&wp_fractional_scale_manager_v1_interface,1);
    else if (track_fractional_scale && !strcmp(name,"wp_viewporter"))
        viewporter = wl_registry_bind(registry,id,&wp_viewporter_interface,1);
    else if (!strcmp(name,"xdg_wm_base")) {
        wm = wl_registry_bind(registry,id,&xdg_wm_base_interface,1); xdg_wm_base_add_listener(wm,&wm_listener,NULL);
    } else if (!strcmp(name,"xdg_wm_dialog_v1")) dialogs = wl_registry_bind(registry,id,&xdg_wm_dialog_v1_interface,1);
    else if (!strcmp(name,"zxdg_exporter_v2")) exporter = wl_registry_bind(registry,id,&zxdg_exporter_v2_interface,1);
    else if (!strcmp(name,"zxdg_importer_v2")) importer = wl_registry_bind(registry,id,&zxdg_importer_v2_interface,1);
    else if (!strcmp(name,"wl_seat")) {
        input_seat = wl_registry_bind(registry,id,&wl_seat_interface,4);
        wl_seat_add_listener(input_seat,&seat_listener,NULL);
    } else if (fit_configures && !strcmp(name,"wl_output")) {
        if (version < 4 || output_count >= sizeof outputs / sizeof outputs[0]) abort();
        struct output *item = &outputs[output_count++];
        item->global = id;
        item->wl = wl_registry_bind(registry,id,&wl_output_interface,4);
        wl_output_add_listener(item->wl,&output_listener,item);
    }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) {
    (void)d; (void)r;
    for (size_t i = 0; i < output_count; i++) {
        if (outputs[i].global == id && outputs[i].wl) {
            wl_output_release(outputs[i].wl);
            outputs[i].wl = NULL;
        }
    }
}
static const struct wl_registry_listener registry_listener = {.global=global, .global_remove=removed};
static void make_buffer(struct window *w, uint32_t color);

static void draw(struct window *w) {
    int id = (int)(w - windows);
    int logical_width = w->width, logical_height = w->height;
    if (fit_configures) {
        logical_width = w->configured_width > 0 ? w->configured_width : (id < 2 ? 520 : 320);
        logical_height = w->configured_height > 0 ? w->configured_height : (id < 2 ? 360 : 200);
        uint32_t scale = w->preferred_scale ? w->preferred_scale : 120;
        int width = (logical_width * scale + 60) / 120;
        int height = (logical_height * scale + 60) / 120;
        if (w->viewport) {
            wp_viewport_set_destination(w->viewport, logical_width, logical_height);
            if (!w->first_buffer_scale) w->first_buffer_scale = scale;
        }
        if (width != w->width || height != w->height) {
            wl_buffer_destroy(w->buffer);
            w->width = width;
            w->height = height;
            make_buffer(w, 0xff204060 + id * 0x00301008);
        }
    }
    wl_surface_attach(w->surface, w->buffer, 0, 0);
    wl_surface_damage(w->surface, 0, 0, logical_width, logical_height);
    wl_surface_commit(w->surface);
}
static void configure(void *data, struct xdg_surface *surface, uint32_t serial) {
    struct window *w = data;
    w->configure_scale = w->preferred_scale;
    if (w->hold_configures) {
        if (!w->first_held) {
            w->first_held = serial;
            w->first_width = w->configured_width;
            w->first_height = w->configured_height;
        }
        w->last_held = serial; w->configures++; save(); return;
    }
    xdg_surface_ack_configure(surface, serial);
    w->configures++;
    save();
    if (!w->visible) return;
    draw(w);
}
static const struct xdg_surface_listener surface_listener = {.configure=configure};
static void top_configure(void *data, struct xdg_toplevel *top, int32_t width, int32_t height, struct wl_array *states) {
    (void)top;
    struct window *w = data; w->active = w->resizing = false; uint32_t *s;
    w->configured_width = width;
    w->configured_height = height;
    wl_array_for_each(s, states) {
        if (*s == XDG_TOPLEVEL_STATE_ACTIVATED) w->active = true;
        if (*s == XDG_TOPLEVEL_STATE_RESIZING) w->resizing = true;
    }
    save();
}
static void top_close(void *d, struct xdg_toplevel *top) { (void)d; (void)top; }
static const struct xdg_toplevel_listener top_listener = {.configure=top_configure, .close=top_close};
static void show(int id, int parent, int modal) {
    struct window *w = &windows[id];
    w->visible = true;
    w->first_buffer_scale = 0;
    char title[64]; snprintf(title,sizeof title,"%s %d",title_prefix,id);
    xdg_toplevel_set_title(w->top,title); xdg_toplevel_set_app_id(w->top,app_id);
    xdg_toplevel_set_parent(w->top,parent < 0 ? NULL : windows[parent].top);
    if (!w->dialog) w->dialog = xdg_wm_dialog_v1_get_xdg_dialog(dialogs,w->top);
    if (modal) xdg_dialog_v1_set_modal(w->dialog); else xdg_dialog_v1_unset_modal(w->dialog);
    wl_surface_commit(w->surface);
}
static void make_buffer(struct window *w, uint32_t color) {
    int fd = memfd_create("luma-modal-protocol", MFD_CLOEXEC);
    const size_t size = (size_t)w->width * w->height * 4;
    if (fd < 0 || ftruncate(fd, size) != 0) abort();
    uint32_t *pixels = mmap(NULL,size,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
    if (pixels == MAP_FAILED) abort();
    for (size_t i = 0; i < size/4; i++) pixels[i] = color;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm,fd,size);
    w->buffer = wl_shm_pool_create_buffer(pool,0,w->width,w->height,w->width*4,WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool); munmap(pixels,size); close(fd);
}
static void prepare(int id) {
    if (id < 0 || id >= 4 || windows[id].surface) abort();
    struct window *w = &windows[id];
    w->width = id < 2 ? 520 : 320;
    w->height = id < 2 ? 360 : 200;
    make_buffer(w, 0xff204060 + id * 0x00301008);
    w->surface = wl_compositor_create_surface(compositor);
    w->xdg = xdg_wm_base_get_xdg_surface(wm,w->surface); xdg_surface_add_listener(w->xdg,&surface_listener,w);
    w->top = xdg_surface_get_toplevel(w->xdg); xdg_toplevel_add_listener(w->top,&top_listener,w);
    if (track_fractional_scale) {
        w->viewport = wp_viewporter_get_viewport(viewporter,w->surface);
        w->fractional_scale = wp_fractional_scale_manager_v1_get_fractional_scale(fractional_scale_manager,w->surface);
        wp_fractional_scale_v1_add_listener(w->fractional_scale,&fractional_scale_listener,w);
    }
}
static void create_on(int id, int parent, int modal, struct wl_output *fullscreen_output) {
    if (parent >= 4) abort();
    prepare(id);
    if (fullscreen_output) xdg_toplevel_set_fullscreen(windows[id].top, fullscreen_output);
    show(id,parent,modal);
}
static void create(int id, int parent, int modal) { create_on(id, parent, modal, NULL); }
int main(void) {
    destination = getenv("LUMA_MODAL_PROTOCOL_LOG"); if (!destination) return 2;
    title_prefix = getenv("LUMA_MODAL_PROTOCOL_TITLE");
    app_id = getenv("LUMA_MODAL_PROTOCOL_APP_ID");
    fit_configures = getenv("LUMA_MODAL_PROTOCOL_FIT_CONFIGURES") != NULL;
    track_fractional_scale = getenv("LUMA_MODAL_PROTOCOL_FRACTIONAL_SCALE") != NULL;
    if (!title_prefix) title_prefix = "Luma Protocol";
    if (!app_id) app_id = "org.luma.ModalProtocol";
    display = wl_display_connect(NULL); if (!display) return 3;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry,&registry_listener,NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !wm || !dialogs) return 4;
    if (track_fractional_scale && (!fit_configures || !fractional_scale_manager || !viewporter)) return 4;
    create(0,-1,0); save();
    for (;;) {
        while (wl_display_prepare_read(display) != 0) if (wl_display_dispatch_pending(display) < 0) return 5;
        wl_display_flush(display);
        struct pollfd fds[2] = {{wl_display_get_fd(display),POLLIN,0},{STDIN_FILENO,POLLIN,0}};
        if (poll(fds,2,-1) < 0) return 6;
        if (fds[0].revents & POLLIN) { if (wl_display_read_events(display) < 0) return 7; }
        else wl_display_cancel_read(display);
        if (wl_display_dispatch_pending(display) < 0) return 8;
        if (fds[1].revents & (POLLIN|POLLHUP)) {
            char line[128], op[32]; int id=0, value=0, modal=0;
            if (!fgets(line,sizeof line,stdin)) break;
            int fields = sscanf(line,"%31s %d %d %d",op,&id,&value,&modal);
            if (fields < 1) return 9;
            if (id < 0 || id >= 4) return 10;
            struct window *w = &windows[id];
            if (!strcmp(op,"create")) create(id,value,modal);
            else if (!strcmp(op,"prepare")) prepare(id);
            else if (!strcmp(op,"export") || !strcmp(op,"export_as")) {
                int source = id;
                if (!strcmp(op,"export_as")) {
                    if (fields != 3 || value < 0 || value >= 4) abort();
                    source = value;
                }
                if (!exporter || !windows[source].surface || w->export) abort();
                w->export = zxdg_exporter_v2_export_toplevel(exporter, windows[source].surface);
                zxdg_exported_v2_add_listener(w->export, &export_listener, w);
            } else if (!strcmp(op,"drop_export")) {
                if (!w->export) abort();
                zxdg_exported_v2_destroy(w->export);
                w->export = NULL;
                w->handle[0] = '\0';
            } else if (!strcmp(op,"import_ref")) {
                /* A slot owns a reference independently of its eventual children. */
                if (fields != 3 || value < 0 || value >= 4 || !importer || w->import ||
                    !windows[value].export || !windows[value].handle[0]) abort();
                w->revoked = false;
                w->import = zxdg_importer_v2_import_toplevel(importer, windows[value].handle);
                zxdg_imported_v2_add_listener(w->import, &reference_listener, w);
            } else if (!strcmp(op,"bind_import")) {
                if (fields != 3 || value < 0 || value >= 4 || !w->import ||
                    !windows[value].top || !windows[value].surface) abort();
                zxdg_imported_v2_set_parent_of(w->import, windows[value].surface);
            } else if (!strcmp(op,"import")) {
                char handle[64];
                if (!importer || !w->surface || w->import ||
                    sscanf(line,"%31s %d %63s",op,&id,handle) != 3) abort();
                w->revoked = false;
                w->import = zxdg_importer_v2_import_toplevel(importer, handle);
                zxdg_imported_v2_add_listener(w->import, &import_listener, w);
                zxdg_imported_v2_set_parent_of(w->import, w->surface);
            } else if (!strcmp(op,"drop_import")) {
                if (!w->import) abort();
                zxdg_imported_v2_destroy(w->import);
                w->import = NULL;
            }
            else if (!strcmp(op,"hide")) {
                w->visible = false;
                wl_surface_attach(w->surface,NULL,0,0); wl_surface_commit(w->surface);
            } else if (!strcmp(op,"show")) show(id,value,modal);
            else if (!strcmp(op,"move")) xdg_toplevel_move(w->top,input_seat,press_serial);
            else if (!strcmp(op,"hold")) {
                w->hold_configures = true; w->first_held = w->last_held = 0;
            } else if (!strcmp(op,"ack_without_buffer")) {
                if (!w->hold_configures || !w->last_held) abort();
                xdg_surface_ack_configure(w->xdg,w->last_held);
                w->first_held = w->last_held = 0;
                wl_surface_commit(w->surface);
            } else if (!strcmp(op,"draw_held")) {
                if (!w->hold_configures || w->last_held) abort();
                w->hold_configures = false;
                draw(w);
            } else if (!strcmp(op,"draw_size")) {
                if (!fit_configures || value < 1 || value > 4096 || modal < 1 || modal > 4096)
                    abort();
                int width = w->configured_width, height = w->configured_height;
                w->configured_width = value;
                w->configured_height = modal;
                draw(w);
                w->configured_width = width;
                w->configured_height = height;
            } else if (!strcmp(op,"viewport_held")) {
                if (!w->hold_configures || w->last_held || !w->viewport ||
                    w->configured_width < 1 || w->configured_height < 1 ||
                    value < 0 || value > 128 || modal < 0 || modal > 128) abort();
                w->hold_configures = false;
                wp_viewport_set_destination(w->viewport,w->configured_width+value,w->configured_height+modal);
                wl_surface_commit(w->surface);
            } else if (!strcmp(op,"ack_offset_geometry")) {
                if (!w->hold_configures || !w->last_held || !w->viewport ||
                    w->configured_width < 1 || w->configured_height < 1 ||
                    value < 0 || value > 128 || modal < 0 || modal > 128) abort();
                xdg_surface_set_window_geometry(w->xdg,value,modal,w->configured_width,w->configured_height);
                xdg_surface_ack_configure(w->xdg,w->last_held);
                w->first_held = w->last_held = 0;
                wl_surface_attach(w->surface,w->buffer,0,0);
                wl_surface_damage(w->surface,0,0,w->configured_width,w->configured_height);
                wl_surface_commit(w->surface);
            } else if (!strcmp(op,"ack_first") || !strcmp(op,"ack_latest")) {
                bool latest = !strcmp(op,"ack_latest");
                uint32_t serial = latest ? w->last_held : w->first_held;
                if (!serial) abort();
                if (latest) w->hold_configures = false;
                xdg_surface_ack_configure(w->xdg,serial);
                int width = w->configured_width, height = w->configured_height;
                if (!latest) {
                    w->configured_width = w->first_width;
                    w->configured_height = w->first_height;
                }
                draw(w);
                w->configured_width = width;
                w->configured_height = height;
            }
            else if (!strcmp(op,"maximize")) xdg_toplevel_set_maximized(w->top);
            else if (!strcmp(op,"unmaximize")) xdg_toplevel_unset_maximized(w->top);
            else if (!strcmp(op,"fullscreen")) xdg_toplevel_set_fullscreen(w->top,NULL);
            else if (!strcmp(op,"fullscreen_on") || !strcmp(op,"create_fullscreen")) {
                char name[64];
                if (sscanf(line,"%31s %d %63s",op,&id,name) != 3) return 13;
                struct wl_output *output = output_named(name);
                if (!strcmp(op,"create_fullscreen")) create_on(id,-1,0,output);
                else xdg_toplevel_set_fullscreen(w->top,output);
            }
            else if (!strcmp(op,"unfullscreen")) xdg_toplevel_unset_fullscreen(w->top);
            else if (!strcmp(op,"min_size")) {
                xdg_toplevel_set_min_size(w->top,value,modal);
                wl_surface_commit(w->surface);
            }
            else if (!strcmp(op,"alpha")) {
                wl_buffer_destroy(w->buffer);
                make_buffer(w, value ? 0x80102030 : 0xff204060);
                wl_surface_attach(w->surface,w->buffer,0,0);
                wl_surface_damage(w->surface,0,0,w->width,w->height);
                wl_surface_commit(w->surface);
            }
            else if (!strcmp(op,"appid") || !strcmp(op,"title")) {
                char text[80];
                if (sscanf(line,"%31s %d %79s",op,&id,text) != 3) return 13;
                if (!strcmp(op,"appid")) xdg_toplevel_set_app_id(w->top,text);
                else xdg_toplevel_set_title(w->top,text);
            }
            else if (!strcmp(op,"minimize")) xdg_toplevel_set_minimized(w->top);
            else if (!strcmp(op,"resize")) xdg_toplevel_resize(w->top,input_seat,press_serial,XDG_TOPLEVEL_RESIZE_EDGE_TOP_LEFT);
            else if (!strcmp(op,"destroy")) {
                if (w->dialog) xdg_dialog_v1_destroy(w->dialog);
                if (w->fractional_scale) wp_fractional_scale_v1_destroy(w->fractional_scale);
                if (w->viewport) wp_viewport_destroy(w->viewport);
                w->fractional_scale=NULL; w->viewport=NULL;
                xdg_toplevel_destroy(w->top); xdg_surface_destroy(w->xdg);
                wl_surface_destroy(w->surface); wl_buffer_destroy(w->buffer);
                w->dialog=NULL; w->top=NULL; w->xdg=NULL; w->surface=NULL; w->buffer=NULL; w->visible=false;
            }
            else if (!strcmp(op,"parent")) xdg_toplevel_set_parent(w->top,value < 0 ? NULL : windows[value].top);
            else if (!strcmp(op,"modal")) {
                if (value) xdg_dialog_v1_set_modal(w->dialog); else xdg_dialog_v1_unset_modal(w->dialog);
            } else if (!strcmp(op,"drop_hint")) { xdg_dialog_v1_destroy(w->dialog); w->dialog=NULL; }
            else if (!strcmp(op,"sync")) { /* Roundtrip below is the barrier. */ }
            else if (!strcmp(op,"quit")) break;
            else return 11;
            if (wl_display_roundtrip(display) < 0) return 12;
            sequence++; save();
        }
    }
    wl_display_disconnect(display);
    return 0;
}
