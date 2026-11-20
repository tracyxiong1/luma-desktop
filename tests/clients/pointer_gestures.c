/* A mapped Wayland application that records semantic pointer gestures. */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>
#include "pointer-gestures-client.h"
#include "xdg-shell-client.h"

static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct xdg_wm_base *shell;
static struct zwp_pointer_gestures_v1 *manager;
static struct wl_surface *surface;

static void begin(const char *kind, struct wl_surface *target, uint32_t fingers)
{
    if (target != surface)
        abort();
    printf("%s begin %u\n", kind, fingers);
}

static void end(const char *kind, int32_t cancelled)
{
    printf("%s end %d\n", kind, cancelled);
}

#define EDGES(KIND) \
static void KIND##_begin(void *data, struct zwp_pointer_gesture_##KIND##_v1 *proxy, \
                         uint32_t serial, uint32_t time, struct wl_surface *target, uint32_t fingers) \
{ \
    (void)data; (void)proxy; (void)serial; (void)time; \
    begin(#KIND, target, fingers); \
} \
static void KIND##_end(void *data, struct zwp_pointer_gesture_##KIND##_v1 *proxy, \
                       uint32_t serial, uint32_t time, int32_t cancelled) \
{ \
    (void)data; (void)proxy; (void)serial; (void)time; \
    end(#KIND, cancelled); \
}

EDGES(swipe)
EDGES(pinch)
EDGES(hold)

static void swipe_update(void *data, struct zwp_pointer_gesture_swipe_v1 *proxy,
                         uint32_t time, wl_fixed_t dx, wl_fixed_t dy)
{
    (void)data; (void)proxy; (void)time;
    printf("swipe update %.3f %.3f\n", wl_fixed_to_double(dx), wl_fixed_to_double(dy));
}

static void pinch_update(void *data, struct zwp_pointer_gesture_pinch_v1 *proxy,
                         uint32_t time, wl_fixed_t dx, wl_fixed_t dy,
                         wl_fixed_t scale, wl_fixed_t rotation)
{
    (void)data; (void)proxy; (void)time;
    printf("pinch update %.3f %.3f %.3f %.3f\n", wl_fixed_to_double(dx),
           wl_fixed_to_double(dy), wl_fixed_to_double(scale), wl_fixed_to_double(rotation));
}

static const struct zwp_pointer_gesture_swipe_v1_listener swipe_listener =
    { swipe_begin, swipe_update, swipe_end };
static const struct zwp_pointer_gesture_pinch_v1_listener pinch_listener =
    { pinch_begin, pinch_update, pinch_end };
static const struct zwp_pointer_gesture_hold_v1_listener hold_listener = { hold_begin, hold_end };

static void touch_down(void *data, struct wl_touch *touch, uint32_t serial, uint32_t time,
                       struct wl_surface *target, int32_t id, wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)touch; (void)serial; (void)time;
    if (target != surface)
        abort();
    printf("touch down %d %.3f %.3f\n", id, wl_fixed_to_double(x), wl_fixed_to_double(y));
}

static void touch_up(void *data, struct wl_touch *touch, uint32_t serial, uint32_t time, int32_t id)
{
    (void)data; (void)touch; (void)serial; (void)time;
    printf("touch up %d\n", id);
}

static void touch_motion(void *data, struct wl_touch *touch, uint32_t time, int32_t id,
                         wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)touch; (void)time;
    printf("touch motion %d %.3f %.3f\n", id, wl_fixed_to_double(x), wl_fixed_to_double(y));
}

static void touch_frame(void *data, struct wl_touch *touch)
{
    (void)data; (void)touch;
    puts("touch frame");
}

static void touch_cancel(void *data, struct wl_touch *touch)
{
    (void)data; (void)touch;
    puts("touch cancel");
}

static const struct wl_touch_listener touch_listener = {
    .down = touch_down, .up = touch_up, .motion = touch_motion, .frame = touch_frame,
    .cancel = touch_cancel,
};

static uint32_t capabilities;

static void seat_capabilities(void *data, struct wl_seat *proxy, uint32_t value)
{
    (void)data; (void)proxy;
    capabilities = value;
}

static const struct wl_seat_listener seat_listener = { .capabilities = seat_capabilities };

static void ping(void *data, struct xdg_wm_base *base, uint32_t serial)
{
    (void)data;
    xdg_wm_base_pong(base, serial);
}

static const struct xdg_wm_base_listener shell_listener = { .ping = ping };

static void configure(void *data, struct xdg_surface *xdg, uint32_t serial)
{
    (void)data;
    xdg_surface_ack_configure(xdg, serial);
    static int drawn;
    if (drawn++)
        return;
    enum { WIDTH = 400, HEIGHT = 250, LENGTH = WIDTH * HEIGHT * 4 };
    int fd = memfd_create("gesture-probe", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, LENGTH))
        abort();
    uint32_t *pixels = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED)
        abort();
    for (int index = 0; index < LENGTH / 4; index++)
        pixels[index] = 0xff4278cf;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, LENGTH);
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(pool, 0, WIDTH, HEIGHT, WIDTH * 4,
                                                          WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    munmap(pixels, LENGTH);
    close(fd);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, WIDTH, HEIGHT);
    wl_surface_commit(surface);
}

static const struct xdg_surface_listener surface_listener = { .configure = configure };

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    (void)data;
    if (!strcmp(interface, wl_compositor_interface.name))
        compositor = wl_registry_bind(registry, name, &wl_compositor_interface, 1);
    else if (!strcmp(interface, wl_shm_interface.name))
        shm = wl_registry_bind(registry, name, &wl_shm_interface, 1);
    else if (!strcmp(interface, wl_seat_interface.name)) {
        seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
        wl_seat_add_listener(seat, &seat_listener, NULL);
    }
    else if (!strcmp(interface, xdg_wm_base_interface.name))
        shell = wl_registry_bind(registry, name, &xdg_wm_base_interface, 1);
    else if (!strcmp(interface, zwp_pointer_gestures_v1_interface.name) && version >= 3)
        manager = wl_registry_bind(registry, name, &zwp_pointer_gestures_v1_interface, 3);
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data; (void)registry; (void)name;
}

static const struct wl_registry_listener registry_listener = { global, global_remove };

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    struct wl_display *display = wl_display_connect(NULL);
    if (!display)
        return 1;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !seat || !shell || !manager)
        return 2;
    if (argc == 2 && !strcmp(argv[1], "--touch")) {
        if (wl_display_roundtrip(display) < 0 || !(capabilities & WL_SEAT_CAPABILITY_TOUCH)) {
            fputs("seat did not advertise touch\n", stderr);
            return 3;
        }
        struct wl_touch *touch = wl_seat_get_touch(seat);
        wl_touch_add_listener(touch, &touch_listener, NULL);
    }
    xdg_wm_base_add_listener(shell, &shell_listener, NULL);
    struct wl_pointer *pointer = wl_seat_get_pointer(seat);
    struct zwp_pointer_gesture_swipe_v1 *swipe = zwp_pointer_gestures_v1_get_swipe_gesture(manager, pointer);
    struct zwp_pointer_gesture_pinch_v1 *pinch = zwp_pointer_gestures_v1_get_pinch_gesture(manager, pointer);
    struct zwp_pointer_gesture_hold_v1 *hold = zwp_pointer_gestures_v1_get_hold_gesture(manager, pointer);
    zwp_pointer_gesture_swipe_v1_add_listener(swipe, &swipe_listener, NULL);
    zwp_pointer_gesture_pinch_v1_add_listener(pinch, &pinch_listener, NULL);
    zwp_pointer_gesture_hold_v1_add_listener(hold, &hold_listener, NULL);
    surface = wl_compositor_create_surface(compositor);
    struct xdg_surface *xdg = xdg_wm_base_get_xdg_surface(shell, surface);
    struct xdg_toplevel *window = xdg_surface_get_toplevel(xdg);
    xdg_toplevel_set_title(window, "Gesture Probe");
    xdg_toplevel_set_app_id(window, "org.luma.GestureProbe");
    xdg_surface_add_listener(xdg, &surface_listener, NULL);
    wl_surface_commit(surface);
    while (wl_display_dispatch(display) >= 0)
        ;
    return 0;
}
