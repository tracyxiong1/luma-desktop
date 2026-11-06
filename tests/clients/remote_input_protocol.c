/* Native input observer for private remote-lease tests; no simulated seat API. */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client.h"

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm;
static struct wl_seat *seat;
static struct wl_keyboard *keyboard;
static struct wl_pointer *pointer;
static struct wl_surface *surface;
static struct xdg_surface *xdg;
static struct xdg_toplevel *top;
static struct wl_buffer *buffer;
static const char *destination, *mode;
static FILE *events;
static int control_fd = -1, sequence, sync_sequence;
static int width = 520, height = 360;
static bool visible, focused, pointer_focused, registered;
static uint32_t depressed, latched, locked, group;
static uint32_t enter_keys[768];
static size_t enter_key_count;
static unsigned event_count, keys, releases, enters, leaves, motions, buttons, button_releases;

static uint64_t now_ns(void) {
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time)) abort();
    return (uint64_t)time.tv_sec * 1000000000ULL + (uint64_t)time.tv_nsec;
}
static void array(FILE *file, const uint32_t *values, size_t size) {
    fputc('[', file);
    for (size_t i = 0; i < size; i++) fprintf(file, "%s%u", i ? "," : "", values[i]);
    fputc(']', file);
}
static void save(void) {
    char temporary[4096];
    if (snprintf(temporary, sizeof temporary, "%s.tmp", destination) >= (int)sizeof temporary) abort();
    FILE *out = fopen(temporary, "w");
    if (!out) abort();
    fprintf(out, "{\"pid\":%d,\"mode\":\"%s\",\"seq\":%d,\"sync_seq\":%d,\"events\":%u,"
            "\"visible\":%s,\"focused\":%s,\"pointer_focused\":%s,\"registered_shell\":%s,"
            "\"width\":%d,\"height\":%d,\"keys\":%u,\"releases\":%u,\"enters\":%u,\"leaves\":%u,"
            "\"motions\":%u,\"buttons\":%u,\"button_releases\":%u,"
            "\"modifiers\":{\"depressed\":%u,\"latched\":%u,\"locked\":%u,\"group\":%u},\"enter_keys\":",
            getpid(), mode, sequence, sync_sequence, event_count, visible ? "true" : "false",
            focused ? "true" : "false", pointer_focused ? "true" : "false", registered ? "true" : "false",
            width, height, keys, releases, enters, leaves, motions, buttons, button_releases,
            depressed, latched, locked, group);
    array(out, enter_keys, enter_key_count);
    fputs("}\n", out);
    if (fclose(out) || rename(temporary, destination)) abort();
}
static void begin(const char *kind, uint32_t serial) {
    if (++event_count > 16384) { fputs("fixture event limit\n", stderr); exit(20); }
    fprintf(events, "{\"event\":\"%s\",\"n\":%u,\"seq\":%d,\"serial\":%u,\"time_ns\":%llu",
            kind, event_count, sequence, serial, (unsigned long long)now_ns());
}
static void end(void) {
    fputs("}\n", events);
    if (fflush(events)) abort();
    save();
}
static void keymap(void *data, struct wl_keyboard *object, uint32_t format, int fd, uint32_t size) {
    (void)data; (void)object; close(fd);
    begin("keymap", 0); fprintf(events, ",\"format\":%u,\"bytes\":%u", format, size); end();
}
static void key_enter(void *data, struct wl_keyboard *object, uint32_t serial,
                      struct wl_surface *target, struct wl_array *held) {
    (void)data; (void)object;
    if (target != surface || held->size % sizeof(uint32_t) || held->size > sizeof enter_keys) abort();
    focused = true; enters++;
    enter_key_count = held->size / sizeof(uint32_t);
    if (held->size) memcpy(enter_keys, held->data, held->size);
    begin("keyboard_enter", serial); fputs(",\"keys\":", events); array(events, enter_keys, enter_key_count); end();
}
static void key_leave(void *data, struct wl_keyboard *object, uint32_t serial, struct wl_surface *target) {
    (void)data; (void)object;
    if (target != surface) abort();
    focused = false; leaves++; begin("keyboard_leave", serial); end();
}
static void key(void *data, struct wl_keyboard *object, uint32_t serial, uint32_t timestamp,
                uint32_t code, uint32_t state) {
    (void)data; (void)object;
    if (state == WL_KEYBOARD_KEY_STATE_PRESSED) keys++; else releases++;
    begin("key", serial);
    fprintf(events, ",\"code\":%u,\"state\":%u,\"protocol_time\":%u,\"focused\":%s",
            code, state, timestamp, focused ? "true" : "false"); end();
}
static void modifiers(void *data, struct wl_keyboard *object, uint32_t serial,
                      uint32_t d, uint32_t l, uint32_t locked_value, uint32_t g) {
    (void)data; (void)object;
    depressed=d; latched=l; locked=locked_value; group=g;
    begin("modifiers", serial);
    fprintf(events, ",\"depressed\":%u,\"latched\":%u,\"locked\":%u,\"group\":%u",
            depressed, latched, locked, group); end();
}
static void repeat(void *data, struct wl_keyboard *object, int32_t rate, int32_t delay) {
    (void)data; (void)object;
    begin("repeat_info", 0); fprintf(events, ",\"rate\":%d,\"delay\":%d", rate, delay); end();
}
static const struct wl_keyboard_listener keyboard_listener = {
    .keymap=keymap, .enter=key_enter, .leave=key_leave, .key=key, .modifiers=modifiers, .repeat_info=repeat
};
static void pointer_enter(void *data, struct wl_pointer *object, uint32_t serial,
                          struct wl_surface *target, wl_fixed_t x, wl_fixed_t y) {
    (void)data; (void)object;
    if (target != surface) abort();
    pointer_focused=true; begin("pointer_enter", serial);
    fprintf(events, ",\"x_fixed\":%d,\"y_fixed\":%d", x, y); end();
}
static void pointer_leave(void *data, struct wl_pointer *object, uint32_t serial, struct wl_surface *target) {
    (void)data; (void)object;
    if (target != surface) abort();
    pointer_focused=false; begin("pointer_leave", serial); end();
}
static void motion(void *data, struct wl_pointer *object, uint32_t timestamp, wl_fixed_t x, wl_fixed_t y) {
    (void)data; (void)object; motions++; begin("motion", 0);
    fprintf(events, ",\"x_fixed\":%d,\"y_fixed\":%d,\"protocol_time\":%u", x, y, timestamp); end();
}
static void button(void *data, struct wl_pointer *object, uint32_t serial, uint32_t timestamp,
                   uint32_t code, uint32_t state) {
    (void)data; (void)object;
    if (state == WL_POINTER_BUTTON_STATE_PRESSED) buttons++; else button_releases++;
    begin("button", serial); fprintf(events, ",\"code\":%u,\"state\":%u,\"protocol_time\":%u", code, state, timestamp); end();
}
static void axis(void *data, struct wl_pointer *object, uint32_t timestamp, uint32_t axis_id, wl_fixed_t value) {
    (void)data; (void)object; begin("axis", 0);
    fprintf(events, ",\"axis\":%u,\"value_fixed\":%d,\"protocol_time\":%u", axis_id, value, timestamp); end();
}
static const struct wl_pointer_listener pointer_listener = {
    .enter=pointer_enter, .leave=pointer_leave, .motion=motion, .button=button, .axis=axis
};
static void capabilities(void *data, struct wl_seat *object, uint32_t flags) {
    (void)data;
    if ((flags & WL_SEAT_CAPABILITY_KEYBOARD) && !keyboard) {
        keyboard=wl_seat_get_keyboard(object); wl_keyboard_add_listener(keyboard, &keyboard_listener, NULL);
    }
    if ((flags & WL_SEAT_CAPABILITY_POINTER) && !pointer) {
        pointer=wl_seat_get_pointer(object); wl_pointer_add_listener(pointer, &pointer_listener, NULL);
    }
}
static void seat_name(void *data, struct wl_seat *object, const char *name) { (void)data; (void)object; (void)name; }
static const struct wl_seat_listener seat_listener = {.capabilities=capabilities, .name=seat_name};
static void ping(void *data, struct xdg_wm_base *object, uint32_t serial) { (void)data; xdg_wm_base_pong(object,serial); }
static const struct xdg_wm_base_listener wm_listener = {.ping=ping};
static void global(void *data, struct wl_registry *registry, uint32_t id, const char *name, uint32_t version) {
    (void)data;
    if (!strcmp(name, "wl_compositor")) compositor=wl_registry_bind(registry,id,&wl_compositor_interface,version<4?version:4);
    else if (!strcmp(name,"wl_shm")) shm=wl_registry_bind(registry,id,&wl_shm_interface,1);
    else if (!strcmp(name,"xdg_wm_base")) { wm=wl_registry_bind(registry,id,&xdg_wm_base_interface,1); xdg_wm_base_add_listener(wm,&wm_listener,NULL); }
    else if (!strcmp(name,"wl_seat")) { seat=wl_registry_bind(registry,id,&wl_seat_interface,version<4?version:4); wl_seat_add_listener(seat,&seat_listener,NULL); }
}
static void removed(void *data, struct wl_registry *registry, uint32_t id) { (void)data; (void)registry; (void)id; }
static const struct wl_registry_listener registry_listener = {.global=global,.global_remove=removed};
static void configure(void *data, struct xdg_surface *object, uint32_t serial) {
    (void)data; xdg_surface_ack_configure(object,serial);
    int fd=memfd_create("luma-remote-input",MFD_CLOEXEC);
    size_t bytes=(size_t)width*height*4;
    if (fd<0 || ftruncate(fd,bytes)) abort();
    uint32_t *pixels=mmap(NULL,bytes,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
    if (pixels==MAP_FAILED) abort();
    for (size_t i=0;i<bytes/4;i++) pixels[i]=!strcmp(mode,"app-a")?0xff285078:0xff506838;
    struct wl_shm_pool *pool=wl_shm_create_pool(shm,fd,(int)bytes);
    if (buffer) wl_buffer_destroy(buffer);
    buffer=wl_shm_pool_create_buffer(pool,0,width,height,width*4,WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool); munmap(pixels,bytes); close(fd);
    wl_surface_attach(surface,buffer,0,0); wl_surface_damage(surface,0,0,width,height); wl_surface_commit(surface);
    visible=true; begin("configure",serial); end();
}
static const struct xdg_surface_listener surface_listener={.configure=configure};
static void top_configure(void *data, struct xdg_toplevel *object, int32_t w, int32_t h, struct wl_array *states) {
    (void)data; (void)object; (void)states;
    if (w>0 && h>0 && w<=1600 && h<=1200) { width=w; height=h; }
}
static void top_close(void *data, struct xdg_toplevel *object) { (void)data; (void)object; begin("close_request",0); end(); }
static const struct xdg_toplevel_listener top_listener={.configure=top_configure,.close=top_close};
static void control_line(char *line, size_t size) {
    size_t n=0;
    while (n+1<size) {
        if (read(control_fd,line+n,1)!=1) exit(22);
        if (line[n++]=='\n') { line[n]=0; return; }
    }
    exit(23);
}
static void register_shell(void) {
    const char *runtime=getenv("XDG_RUNTIME_DIR"), *token=getenv("LUMA_CONTROL_TOKEN");
    if (!runtime || !token || strspn(token,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.")!=strlen(token)) exit(24);
    struct sockaddr_un address={.sun_family=AF_UNIX};
    if (snprintf(address.sun_path,sizeof address.sun_path,"%s/control.sock",runtime)>=(int)sizeof address.sun_path) exit(25);
    control_fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC,0);
    struct timeval timeout={.tv_sec=3};
    if (control_fd<0 || setsockopt(control_fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout) ||
        setsockopt(control_fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout) || connect(control_fd,(struct sockaddr *)&address,sizeof address)) exit(26);
    char request[1024], response[65536], epoch[128];
    int n=snprintf(request,sizeof request,"{\"id\":1,\"command\":\"hello\",\"version\":1,\"token\":\"%s\"}\n",token);
    if (n<=0 || n>=(int)sizeof request || write(control_fd,request,n)!=n) exit(27);
    control_line(response,sizeof response);
    const char *start=strstr(response,"\"epoch\":\"");
    if (!strstr(response,"\"status\":\"accepted\"") || !start) exit(28);
    start+=9; const char *epoch_end=strchr(start,'"');
    if (!epoch_end || epoch_end-start>=(int)sizeof epoch) exit(29);
    memcpy(epoch,start,(size_t)(epoch_end-start)); epoch[epoch_end-start]=0;
    n=snprintf(request,sizeof request,"{\"id\":2,\"command\":\"register_shell\",\"epoch\":\"%s\"}\n",epoch);
    if (n<=0 || n>=(int)sizeof request || write(control_fd,request,n)!=n) exit(30);
    control_line(response,sizeof response);
    if (!strstr(response,"\"status\":\"accepted\"")) exit(31);
    registered=true; begin("registered_shell",0); end();
}
static void synced(void *data, struct wl_callback *callback, uint32_t serial) {
    sync_sequence=*(int *)data; free(data); wl_callback_destroy(callback); begin("sync_done",serial); end();
}
static const struct wl_callback_listener sync_listener={.done=synced};
int main(int argc, char **argv) {
    if (argc!=2 || (strcmp(argv[1],"app-a") && strcmp(argv[1],"app-b") && strcmp(argv[1],"shell"))) return 2;
    mode=argv[1]; destination=getenv("LUMA_REMOTE_INPUT_LOG"); const char *event_path=getenv("LUMA_REMOTE_INPUT_EVENTS");
    if (!destination || !event_path || !(events=fopen(event_path,"wx"))) return 3;
    if (!strcmp(mode,"shell")) { height=88; register_shell(); }
    display=wl_display_connect(NULL); if (!display) return 4;
    struct wl_registry *registry=wl_display_get_registry(display); wl_registry_add_listener(registry,&registry_listener,NULL);
    if (wl_display_roundtrip(display)<0 || !compositor || !shm || !wm || !seat) return 5;
    surface=wl_compositor_create_surface(compositor); xdg=xdg_wm_base_get_xdg_surface(wm,surface);
    xdg_surface_add_listener(xdg,&surface_listener,NULL); top=xdg_surface_get_toplevel(xdg);
    xdg_toplevel_add_listener(top,&top_listener,NULL);
    char title[80]; snprintf(title,sizeof title,"Luma Remote Input %s",mode);
    xdg_toplevel_set_title(top,title); xdg_toplevel_set_app_id(top,title); wl_surface_commit(surface); save();
    for (;;) {
        while (wl_display_prepare_read(display)) if (wl_display_dispatch_pending(display)<0) return 6;
        if (wl_display_flush(display)<0 && errno!=EAGAIN) { wl_display_cancel_read(display); return 7; }
        struct pollfd descriptors[2]={{wl_display_get_fd(display),POLLIN,0},{STDIN_FILENO,POLLIN,0}};
        if (poll(descriptors,2,-1)<0) { wl_display_cancel_read(display); return 8; }
        if (descriptors[0].revents&POLLIN) { if (wl_display_read_events(display)<0) return 9; }
        else wl_display_cancel_read(display);
        if (wl_display_dispatch_pending(display)<0) return 10;
        if (descriptors[0].revents&(POLLERR|POLLHUP)) return 11;
        if (descriptors[1].revents&(POLLIN|POLLHUP)) {
            char line[64];
            if (!fgets(line,sizeof line,stdin) || !strcmp(line,"quit\n")) break;
            if (strcmp(line,"sync\n")) return 12;
            int *saved=malloc(sizeof *saved); if (!saved) abort(); *saved=++sequence;
            struct wl_callback *callback=wl_display_sync(display); wl_callback_add_listener(callback,&sync_listener,saved); save();
        }
    }
    xdg_toplevel_destroy(top); xdg_surface_destroy(xdg); wl_surface_destroy(surface);
    if (buffer) wl_buffer_destroy(buffer);
    wl_display_flush(display); wl_display_disconnect(display);
    if (control_fd>=0) close(control_fd);
    fclose(events); return 0;
}
