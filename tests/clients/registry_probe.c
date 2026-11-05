/* Read registry visibility or attempt an explicitly named global bind. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <wayland-client.h>

static uint32_t input_method_global;

static void global(void *data, struct wl_registry *registry, uint32_t id,
                   const char *interface, uint32_t version) {
    (void)data; (void)registry;
    printf("%u %s %u\n", id, interface, version);
    if (strcmp(interface, "zwp_input_method_manager_v2") == 0) input_method_global = id;
}
static void removed(void *data, struct wl_registry *registry, uint32_t id) {
    (void)data; (void)registry; (void)id;
}
static const struct wl_registry_listener listener = {global, removed};

int main(int argc, char **argv) {
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) return 2;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &listener, NULL);
    if (wl_display_roundtrip(display) < 0) return 3;
    int status = 0;
    if (argc == 3 && strcmp(argv[1], "revoke") == 0) {
        if (!input_method_global) return 6;
        const struct wl_interface interface = {"zwp_input_method_manager_v2", 1, 0, NULL, 0, NULL};
        struct wl_proxy *manager = wl_registry_bind(registry, input_method_global, &interface, 1);
        if (wl_display_roundtrip(display) < 0) return 7;
        close(atoi(argv[2]));
        status = 5;
        for (int i = 0; i < 100; i++) {
            if (wl_display_roundtrip(display) < 0) { status = 0; break; }
            usleep(10000);
        }
        wl_proxy_destroy(manager);
    } else if (argc == 3) {
        const struct wl_interface interface = {argv[2], 1, 0, NULL, 0, NULL};
        struct wl_proxy *proxy = wl_registry_bind(registry, (uint32_t)strtoul(argv[1], NULL, 10), &interface, 1);
        status = wl_display_roundtrip(display) < 0 ? 4 : 0;
        if (proxy) wl_proxy_destroy(proxy);
    }
    wl_registry_destroy(registry);
    wl_display_disconnect(display);
    return status;
}
