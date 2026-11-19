/* Attach placement metadata on Qt's owning Wayland connection. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wayland-client.h>

#include "luma-window-placement-v1-client.h"
#include "luma-folder-open-v1-client.h"

struct discovery {
    const struct wl_interface *interface;
    struct wl_proxy *manager;
};

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    struct discovery *discovery = data;
    if (!discovery->manager && version >= 1 && !strcmp(interface, discovery->interface->name)) {
        discovery->manager = wl_registry_bind(registry, name, discovery->interface, 1);
    }
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener listener = { global, global_remove };

static struct wl_proxy *connect_manager(struct wl_display *display,
                                       const struct wl_interface *interface)
{
    struct discovery discovery = { .interface = interface };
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
                if (wl_display_roundtrip_queue(display, queue) < 0 && discovery.manager) {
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

struct luma_window_placement_v1 *files_placement_connect(struct wl_display *display)
{
    return (struct luma_window_placement_v1 *)connect_manager(display, &luma_window_placement_v1_interface);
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

typedef void (*folder_callback)(uint32_t slot, const char *request, const char *content);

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
    receiver->receive(receiver->slot, request, content);
}

static const struct luma_folder_target_v1_listener folder_events = { open_folder };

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

void files_folder_release(struct folder_receiver *receiver)
{
    luma_folder_target_v1_destroy(receiver->target);
    free(receiver);
}

void files_folder_disconnect(struct luma_folder_open_v1 *manager)
{
    luma_folder_open_v1_destroy(manager);
}
