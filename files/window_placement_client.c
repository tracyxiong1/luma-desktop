/* Attach placement metadata on Qt's owning Wayland connection. */
#include <stdint.h>
#include <string.h>
#include <wayland-client.h>

#include "luma-window-placement-v1-client.h"

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    struct luma_window_placement_v1 **manager = data;
    if (!*manager && version >= 1 && !strcmp(interface, luma_window_placement_v1_interface.name)) {
        *manager = wl_registry_bind(registry, name, &luma_window_placement_v1_interface, 1);
    }
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener listener = { global, global_remove };

struct luma_window_placement_v1 *files_placement_connect(struct wl_display *display)
{
    struct luma_window_placement_v1 *manager = NULL;
    struct wl_event_queue *queue = wl_display_create_queue(display);
    if (!queue) return NULL;
    /* A private queue keeps discovery from dispatching Qt's callbacks. */
    struct wl_proxy *wrapper = wl_proxy_create_wrapper(display);
    if (wrapper) {
        wl_proxy_set_queue(wrapper, queue);
        struct wl_registry *registry = wl_display_get_registry((struct wl_display *)wrapper);
        wl_proxy_wrapper_destroy(wrapper);
        if (registry) {
            if (wl_registry_add_listener(registry, &listener, &manager) == 0) {
                if (wl_display_roundtrip_queue(display, queue) < 0 && manager) {
                    wl_proxy_destroy((struct wl_proxy *)manager);
                    manager = NULL;
                }
            }
            wl_registry_destroy(registry);
        }
    }
    if (manager) wl_proxy_set_queue((struct wl_proxy *)manager, NULL);
    wl_event_queue_destroy(queue);
    return manager;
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
