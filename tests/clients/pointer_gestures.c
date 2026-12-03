/* A mapped Wayland application that records semantic pointer gestures. */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include "wayland-client-protocol.h"
#include "pointer-gestures-client.h"
#include "xdg-shell-client.h"

static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct xdg_wm_base *shell;
static struct zwp_pointer_gestures_v1 *manager;
static struct wl_surface *surface;
static int record_scroll;
static int scroll_frame;

static void pointer_enter(void *data, struct wl_pointer *pointer, uint32_t serial,
                          struct wl_surface *target, wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)pointer; (void)serial; (void)target; (void)x; (void)y;
}

static void pointer_leave(void *data, struct wl_pointer *pointer, uint32_t serial,
                          struct wl_surface *target)
{
    (void)data; (void)pointer; (void)serial; (void)target;
}

static void pointer_motion(void *data, struct wl_pointer *pointer, uint32_t time, wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)pointer; (void)time; (void)x; (void)y;
}

static void pointer_button(void *data, struct wl_pointer *pointer, uint32_t serial, uint32_t time,
                           uint32_t button, uint32_t state)
{
    (void)data; (void)pointer; (void)serial; (void)time;
    printf("button %u %u\n", button, state);
}

static void pointer_axis(void *data, struct wl_pointer *pointer, uint32_t time,
                         uint32_t axis, wl_fixed_t value)
{
    (void)data; (void)pointer; (void)time;
    scroll_frame = 1;
    printf("axis value %u %.3f\n", axis, wl_fixed_to_double(value));
}

static void pointer_frame(void *data, struct wl_pointer *pointer)
{
    (void)data; (void)pointer;
    if (scroll_frame)
        puts("axis frame");
    scroll_frame = 0;
}

static void pointer_source(void *data, struct wl_pointer *pointer, uint32_t source)
{
    (void)data; (void)pointer;
    printf("axis source %u\n", source);
}

static void pointer_stop(void *data, struct wl_pointer *pointer, uint32_t time, uint32_t axis)
{
    (void)data; (void)pointer; (void)time;
    scroll_frame = 1;
    printf("axis stop %u\n", axis);
}

static void pointer_value120(void *data, struct wl_pointer *pointer, uint32_t axis, int32_t value)
{
    (void)data; (void)pointer;
    printf("axis ticks %u %d\n", axis, value);
}

static void pointer_direction(void *data, struct wl_pointer *pointer, uint32_t axis, uint32_t direction)
{
    (void)data; (void)pointer;
    printf("axis direction %u %u\n", axis, direction);
}

static const struct wl_pointer_listener pointer_listener = {
    .enter = pointer_enter, .leave = pointer_leave, .motion = pointer_motion, .button = pointer_button,
    .axis = pointer_axis, .frame = pointer_frame, .axis_source = pointer_source,
    .axis_stop = pointer_stop, .axis_value120 = pointer_value120, .axis_relative_direction = pointer_direction,
};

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

static void seat_name(void *data, struct wl_seat *proxy, const char *name)
{
    (void)data; (void)proxy; (void)name;
}

static const struct wl_seat_listener seat_listener = {
    .capabilities = seat_capabilities, .name = seat_name,
};

static void ping(void *data, struct xdg_wm_base *base, uint32_t serial)
{
    (void)data;
    xdg_wm_base_pong(base, serial);
}

static const struct xdg_wm_base_listener shell_listener = { .ping = ping };

static void configure(void *data, struct xdg_surface *xdg, uint32_t serial)
{
    const int *dimensions = data;
    const int width = dimensions[0], height = dimensions[1], length = width * height * 4;
    xdg_surface_ack_configure(xdg, serial);
    static int drawn;
    if (drawn++)
        return;
    int fd = memfd_create("gesture-probe", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, length))
        abort();
    uint32_t *pixels = mmap(NULL, length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED)
        abort();
    for (int index = 0; index < length / 4; index++)
        pixels[index] = 0xff4278cf;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, length);
    struct wl_buffer *buffer = wl_shm_pool_create_buffer(pool, 0, width, height, width * 4,
                                                          WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    munmap(pixels, length);
    close(fd);
    wl_surface_attach(surface, buffer, 0, 0);
    wl_surface_damage(surface, 0, 0, width, height);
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
        seat = wl_registry_bind(registry, name, &wl_seat_interface, record_scroll && version >= 9 ? 9 : 1);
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
    int fullscreen = argc == 2 && !strcmp(argv[1], "--fullscreen-touch");
    record_scroll = fullscreen || (argc == 2 && !strcmp(argv[1], "--scroll"));
    int dimensions[2] = { fullscreen ? 2800 : 400, fullscreen ? 480 : 250 };
    struct wl_display *display = wl_display_connect(NULL);
    if (!display)
        return 1;
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !compositor || !shm || !seat || !shell || !manager)
        return 2;
    if (fullscreen || (argc == 2 && !strcmp(argv[1], "--touch"))) {
        if (wl_display_roundtrip(display) < 0 || !(capabilities & WL_SEAT_CAPABILITY_TOUCH)) {
            fputs("seat did not advertise touch\n", stderr);
            return 3;
        }
        struct wl_touch *touch = wl_seat_get_touch(seat);
        wl_touch_add_listener(touch, &touch_listener, NULL);
    }
    xdg_wm_base_add_listener(shell, &shell_listener, NULL);
    struct wl_pointer *pointer = wl_seat_get_pointer(seat);
    if (record_scroll && wl_pointer_get_version(pointer) < 9)
        return 4;
    wl_pointer_add_listener(pointer, &pointer_listener, NULL);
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
    if (fullscreen)
        xdg_toplevel_set_fullscreen(window, NULL);
    xdg_surface_add_listener(xdg, &surface_listener, dimensions);
    wl_surface_commit(surface);
    while (wl_display_dispatch(display) >= 0)
        ;
    return 0;
}
