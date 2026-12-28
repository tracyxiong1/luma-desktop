/* Wayland protocol helpers on Qt's owning Wayland connection. */
#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <wayland-client.h>

#include "luma-window-placement-v1-client.h"
#include "luma-folder-open-v1-client.h"
#include "ext-background-effect-v1-client.h"
#include "xdg-foreign-unstable-v2-client.h"

struct discovery {
    const struct wl_interface *interface;
    struct wl_proxy *manager;
    void (*bound)(struct wl_proxy *, void *);
    void *context;
};

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    struct discovery *discovery = data;
    if (!discovery->manager && version >= 1 && !strcmp(interface, discovery->interface->name)) {
        uint32_t supported = (uint32_t)discovery->interface->version;
        discovery->manager = wl_registry_bind(registry, name, discovery->interface,
                                               version < supported ? version : supported);
        if (discovery->manager && discovery->bound)
            discovery->bound(discovery->manager, discovery->context);
    }
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener listener = { global, global_remove };

static struct wl_proxy *discover_manager(struct wl_display *display,
                                        const struct wl_interface *interface,
                                        void (*bound)(struct wl_proxy *, void *), void *context)
{
    struct discovery discovery = { .interface = interface, .bound = bound, .context = context };
    struct wl_event_queue *queue = wl_display_create_queue(display);
    if (!queue) return NULL;
    /* A private queue keeps discovery from dispatching Qt's callbacks. */
    struct wl_proxy *wrapper = wl_proxy_create_wrapper(display);
    if (wrapper) {
        wl_proxy_set_queue(wrapper, queue);
        struct wl_registry *registry = wl_display_get_registry((struct wl_display *)wrapper);
        wl_proxy_wrapper_destroy(wrapper);
        if (registry) {
            if (wl_registry_add_listener(registry, &listener, &discovery) == 0) {
                int status = wl_display_roundtrip_queue(display, queue);
                if (status >= 0 && discovery.manager && bound)
                    status = wl_display_roundtrip_queue(display, queue);
                if (status < 0 && discovery.manager) {
                    wl_proxy_destroy(discovery.manager);
                    discovery.manager = NULL;
                }
            }
            wl_registry_destroy(registry);
        }
    }
    if (discovery.manager) wl_proxy_set_queue(discovery.manager, NULL);
    wl_event_queue_destroy(queue);
    return discovery.manager;
}

static struct wl_proxy *connect_manager(struct wl_display *display,
                                       const struct wl_interface *interface)
{
    return discover_manager(display, interface, NULL, NULL);
}

static void foreign_parent_revoked(void *data, struct zxdg_imported_v2 *parent)
{
    (void)data;
    (void)parent;
    /* The compositor detaches the chooser. It remains usable on its own. */
}

struct zxdg_imported_v2 *files_foreign_parent_import(struct wl_display *display, const char *handle)
{
    static const struct zxdg_imported_v2_listener events = { foreign_parent_revoked };
    struct zxdg_importer_v2 *importer = (struct zxdg_importer_v2 *)
        connect_manager(display, &zxdg_importer_v2_interface);
    if (!importer) return NULL;
    struct zxdg_imported_v2 *parent = zxdg_importer_v2_import_toplevel(importer, handle);
    zxdg_importer_v2_destroy(importer);
    if (parent && zxdg_imported_v2_add_listener(parent, &events, NULL) < 0) {
        zxdg_imported_v2_destroy(parent);
        return NULL;
    }
    return parent;
}

void files_foreign_parent_attach(struct zxdg_imported_v2 *parent, struct wl_surface *surface)
{
    zxdg_imported_v2_set_parent_of(parent, surface);
}

void files_foreign_parent_release(struct zxdg_imported_v2 *parent)
{
    zxdg_imported_v2_destroy(parent);
}

struct luma_window_placement_v1 *files_placement_connect(struct wl_display *display)
{
    return (struct luma_window_placement_v1 *)connect_manager(display, &luma_window_placement_v1_interface);
}

struct layout_query {
    struct wl_surface *surface;
    uint32_t available;
};

static void layouts(void *data, struct luma_window_placement_v1 *manager, uint32_t available)
{
    (void)manager;
    ((struct layout_query *)data)->available = available;
}

static void query_layout(struct wl_proxy *proxy, void *data)
{
    static const struct luma_window_placement_v1_listener callbacks = { .layouts = layouts };
    struct luma_window_placement_v1 *manager = (struct luma_window_placement_v1 *)proxy;
    struct layout_query *query = data;
    if (wl_proxy_get_version(proxy) >= LUMA_WINDOW_PLACEMENT_V1_QUERY_LAYOUT_SINCE_VERSION &&
        luma_window_placement_v1_add_listener(manager, &callbacks, query) == 0)
        luma_window_placement_v1_query_layout(manager, query->surface);
}

/* Only the private discovery queue runs during a query. The manager is
 * destroyed before returning, so no listener outlives its stack context. */
uint32_t luma_window_layout(struct wl_display *display, struct wl_surface *surface, uint32_t choice)
{
    struct layout_query query = { .surface = surface };
    struct luma_window_placement_v1 *manager = (struct luma_window_placement_v1 *)
        discover_manager(display, &luma_window_placement_v1_interface,
                         choice ? NULL : query_layout, &query);
    if (!manager) return 0;
    if (choice && luma_window_placement_v1_get_version(manager) >=
                  LUMA_WINDOW_PLACEMENT_V1_APPLY_LAYOUT_SINCE_VERSION)
        luma_window_placement_v1_apply_layout(manager, surface, choice);
    luma_window_placement_v1_destroy(manager);
    return query.available;
}

void files_placement_tag(struct luma_window_placement_v1 *manager,
                         struct wl_surface *surface, uint32_t slot, const char *identity)
{
    luma_window_placement_v1_set_slot(manager, surface, slot, identity);
}

void files_placement_disconnect(struct luma_window_placement_v1 *manager)
{
    luma_window_placement_v1_destroy(manager);
}

typedef void (*folder_callback)(uint32_t slot, const char *request, const char *content,
                                uint32_t start_in_trash);

struct folder_receiver {
    struct luma_folder_target_v1 *target;
    folder_callback receive;
    uint32_t slot;
};

static void open_folder(void *data, struct luma_folder_target_v1 *target,
                        const char *request, const char *content)
{
    (void)target;
    struct folder_receiver *receiver = data;
    receiver->receive(receiver->slot, request, content, 0);
}

static void new_window(void *data, struct luma_folder_target_v1 *target, const char *request)
{
    (void)target;
    struct folder_receiver *receiver = data;
    receiver->receive(receiver->slot, request, NULL, 0);
}

static void open_trash(void *data, struct luma_folder_target_v1 *target, const char *request)
{
    (void)target;
    struct folder_receiver *receiver = data;
    receiver->receive(receiver->slot, request, NULL, 1);
}

static void open_folder_fd(void *data, struct luma_folder_target_v1 *target,
                           const char *request, int fd, uint32_t size)
{
    char content[6144 + 1];
    ssize_t count = -1;
    if (size > 0 && size < sizeof content) {
        do {
            count = pread(fd, content, size, 0);
        } while (count < 0 && errno == EINTR);
    }
    close(fd);
    if (count != (ssize_t)size) {
        luma_folder_target_v1_finished(target, request, 0);
        return;
    }
    content[count] = '\0';
    open_folder(data, target, request, content);
}

static const struct luma_folder_target_v1_listener folder_events = {
    open_folder, new_window, open_trash, open_folder_fd,
};

struct luma_folder_open_v1 *files_folder_connect(struct wl_display *display)
{
    return (struct luma_folder_open_v1 *)connect_manager(display, &luma_folder_open_v1_interface);
}

struct folder_receiver *files_folder_target(struct luma_folder_open_v1 *manager,
                                           struct wl_surface *surface, uint32_t slot,
                                           folder_callback callback)
{
    struct folder_receiver *receiver = calloc(1, sizeof *receiver);
    if (!receiver) return NULL;
    receiver->target = luma_folder_open_v1_get_target(manager, surface);
    if (!receiver->target) {
        free(receiver);
        return NULL;
    }
    receiver->receive = callback;
    receiver->slot = slot;
    luma_folder_target_v1_add_listener(receiver->target, &folder_events, receiver);
    return receiver;
}

void files_folder_finished(struct folder_receiver *receiver, const char *request, uint32_t opened)
{
    luma_folder_target_v1_finished(receiver->target, request, opened);
}

void files_window_created(struct folder_receiver *receiver, const char *request,
                          struct wl_surface *surface)
{
    luma_folder_target_v1_window_created(receiver->target, request, surface);
}

int files_folder_reuse_trash(struct folder_receiver *receiver, const char *request,
                             struct wl_surface *surface)
{
    if (luma_folder_target_v1_get_version(receiver->target)
        < LUMA_FOLDER_TARGET_V1_REUSE_TRASH_WINDOW_SINCE_VERSION)
        return 0;
    luma_folder_target_v1_reuse_trash_window(receiver->target, request, surface);
    return 1;
}

void files_folder_set_trash_visible(struct folder_receiver *receiver, uint32_t visible)
{
    if (luma_folder_target_v1_get_version(receiver->target)
        >= LUMA_FOLDER_TARGET_V1_SET_TRASH_VISIBLE_SINCE_VERSION)
        luma_folder_target_v1_set_trash_visible(receiver->target, visible);
}

void files_folder_release(struct folder_receiver *receiver)
{
    luma_folder_target_v1_destroy(receiver->target);
    free(receiver);
}

void files_folder_disconnect(struct luma_folder_open_v1 *manager)
{
    luma_folder_open_v1_destroy(manager);
}

typedef void (*blur_capability_callback)(uint32_t);

struct titlebar_blur {
    struct wl_compositor *compositor;
    struct ext_background_effect_manager_v1 *manager;
    blur_capability_callback notify;
};

static void blur_capabilities(void *data, struct ext_background_effect_manager_v1 *manager,
                              uint32_t capabilities)
{
    (void)manager;
    struct titlebar_blur *blur = data;
    blur->notify(capabilities & EXT_BACKGROUND_EFFECT_MANAGER_V1_CAPABILITY_BLUR);
}

static void watch_blur(struct wl_proxy *proxy, void *data)
{
    static const struct ext_background_effect_manager_v1_listener events = { blur_capabilities };
    ext_background_effect_manager_v1_add_listener((struct ext_background_effect_manager_v1 *)proxy,
                                                   &events, data);
}

struct titlebar_blur *luma_titlebar_blur_connect(struct wl_display *display,
                                                 blur_capability_callback notify)
{
    struct titlebar_blur *blur = calloc(1, sizeof *blur);
    if (!blur) return NULL;
    blur->notify = notify;
    blur->compositor = (struct wl_compositor *)connect_manager(display, &wl_compositor_interface);
    if (blur->compositor)
        blur->manager = (struct ext_background_effect_manager_v1 *)discover_manager(
            display, &ext_background_effect_manager_v1_interface, watch_blur, blur);
    if (!blur->manager) {
        if (blur->compositor) wl_compositor_destroy(blur->compositor);
        free(blur);
        return NULL;
    }
    return blur;
}

struct ext_background_effect_surface_v1 *luma_titlebar_blur_create(struct titlebar_blur *blur,
                                                                   struct wl_surface *surface)
{
    return ext_background_effect_manager_v1_get_background_effect(blur->manager, surface);
}

int luma_titlebar_blur_set_regions(struct titlebar_blur *blur, struct ext_background_effect_surface_v1 *effect,
                          int x, int y, int width, int height, int radius,
                          int side_width, int side_y, int side_height)
{
    if (width <= 0 || height <= 0) {
        ext_background_effect_surface_v1_set_blur_region(effect, NULL);
        return 1;
    }
    if (radius < 0 || radius > 20 || radius > width/2 || radius > height)
        return 0;
    struct wl_region *region = wl_compositor_create_region(blur->compositor);
    if (!region) return 0;
    /* Seven inward-rounded bands per corner plus two bodies fit the
       compositor's 16 rectangles. Use finer steps near the steep tip. */
    const int ends[] = {1, 2, 4, 6, 9, 13, 20};
    int sidebar = side_width > radius && side_width <= width
        && side_y >= y+height && side_height > radius;
    int row = 0;
    for (size_t i = 0; row < radius && i < sizeof(ends)/sizeof(ends[0]); ++i) {
        int end = ends[i] < radius ? ends[i] : radius;
        int offset = radius-row;
        int inset = radius - (int)sqrt(radius*radius - offset*offset);
        if (width > 2*inset)
            wl_region_add(region, x+inset, y+row, width-2*inset, end-row);
        if (sidebar)
            wl_region_add(region, x+inset, side_y+side_height-end, side_width-inset, end-row);
        row = end;
    }
    if (height > radius)
        wl_region_add(region, x, y+radius, width, height-radius);
    if (sidebar)
        wl_region_add(region, x, side_y, side_width, side_height-radius);
    ext_background_effect_surface_v1_set_blur_region(effect, region);
    wl_region_destroy(region);
    return 1;
}

void luma_titlebar_blur_release(struct ext_background_effect_surface_v1 *effect)
{
    ext_background_effect_surface_v1_destroy(effect);
}

void luma_titlebar_blur_disconnect(struct titlebar_blur *blur)
{
    ext_background_effect_manager_v1_destroy(blur->manager);
    wl_compositor_destroy(blur->compositor);
    free(blur);
}

/* Keep this listener separate from the short-lived layout query binding. */
struct menu_watch {
    struct luma_window_placement_v1 *manager;
    void (*notify)(uint32_t cookie, uint32_t presented);
    void (*controls)(uint32_t cookie, uint32_t available);
};

static void menu_state(void *data, struct luma_window_placement_v1 *manager,
                       uint32_t cookie, uint32_t presented)
{
    (void)manager;
    ((struct menu_watch *)data)->notify(cookie, presented);
}

static void controls(void *data, struct luma_window_placement_v1 *manager,
                     uint32_t cookie, uint32_t available)
{
    (void)manager;
    struct menu_watch *watch = data;
    if (watch->controls) watch->controls(cookie, available);
}

struct menu_watch *luma_menu_connect(struct wl_display *display,
                                     void (*notify)(uint32_t, uint32_t))
{
    static const struct luma_window_placement_v1_listener listener = {
        .menu_state = menu_state, .controls = controls
    };
    struct luma_window_placement_v1 *manager = files_placement_connect(display);
    if (!manager) return NULL;
    if (luma_window_placement_v1_get_version(manager) >= LUMA_WINDOW_PLACEMENT_V1_WATCH_MENU_SINCE_VERSION) {
        struct menu_watch *watch = calloc(1, sizeof(*watch));
        if (watch) {
            watch->manager = manager;
            watch->notify = notify;
            if (!luma_window_placement_v1_add_listener(manager, &listener, watch)) return watch;
            free(watch);
        }
    }
    files_placement_disconnect(manager);
    return NULL;
}

void luma_menu_watch(struct menu_watch *watch, struct wl_surface *surface, uint32_t cookie)
{
    luma_window_placement_v1_watch_menu(watch->manager, surface, cookie);
}

void luma_window_controls(struct menu_watch *watch, struct wl_surface *surface, uint32_t offered,
                          void (*callback)(uint32_t, uint32_t))
{
    if (luma_window_placement_v1_get_version(watch->manager) <
        LUMA_WINDOW_PLACEMENT_V1_SET_CONTROLS_SINCE_VERSION) return;
    watch->controls = callback;
    luma_window_placement_v1_set_controls(watch->manager, surface, offered);
}

int luma_window_fullscreen(struct menu_watch *watch, struct wl_surface *surface, uint32_t enabled)
{
    if (luma_window_placement_v1_get_version(watch->manager) <
        LUMA_WINDOW_PLACEMENT_V1_SET_FULLSCREEN_SINCE_VERSION) return 0;
    luma_window_placement_v1_set_fullscreen(watch->manager, surface, enabled);
    return 1;
}

void luma_menu_disconnect(struct menu_watch *watch)
{
    files_placement_disconnect(watch->manager);
    free(watch);
}
