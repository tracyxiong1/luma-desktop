/* Private native popup contract fixture; each application/Shell has its own PID. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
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

#define SURFACES 3
struct surface {
    struct wl_surface *wl;
    struct xdg_surface *xdg;
    struct xdg_toplevel *top;
    struct xdg_popup *popup;
    struct wl_buffer *buffer;
    unsigned keys, key_releases, enters, leaves, presses, releases, configures, done;
    int width, height;
    bool visible;
};
static struct surface surfaces[SURFACES];
static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm;
static struct wl_seat *seat;
static struct wl_keyboard *keyboard;
static struct wl_pointer *pointer;
static const char *destination, *mode;
static FILE *events;
static int focus = -1, pointer_focus = -1, seq, sync_seq, control_fd = -1;
static uint32_t input_serial;
static unsigned event_count;
static uint64_t command_ns, sync_ns;
static bool registered;

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}
static int index_of(struct wl_surface *surface) {
    for (int i = 0; i < SURFACES; i++) if (surfaces[i].wl == surface) return i;
    return -1;
}
static void save(void) {
    char path[4096];
    if (snprintf(path, sizeof path, "%s.tmp", destination) >= (int)sizeof path) abort();
    FILE *out = fopen(path, "w");
    if (!out) abort();
    fprintf(out, "{\"pid\":%d,\"seq\":%d,\"sync_seq\":%d,\"command_ns\":%llu,\"sync_ns\":%llu,"
        "\"event_count\":%u,\"registered_shell\":%s,\"keyboard\":%d,\"pointer\":%d,\"input_serial\":%u,\"surfaces\":[",
        getpid(), seq, sync_seq, (unsigned long long)command_ns, (unsigned long long)sync_ns,
        event_count, registered ? "true" : "false", focus, pointer_focus, input_serial);
    for (int i = 0; i < SURFACES; i++) {
        struct surface *s = &surfaces[i];
        fprintf(out, "%s{\"created\":%s,\"visible\":%s,\"keys\":%u,\"key_releases\":%u,\"enters\":%u,"
            "\"leaves\":%u,\"presses\":%u,\"releases\":%u,\"configures\":%u,\"done\":%u}", i ? "," : "",
            s->wl ? "true" : "false", s->visible ? "true" : "false", s->keys, s->key_releases,
            s->enters, s->leaves, s->presses, s->releases, s->configures, s->done);
    }
    fputs("]}\n", out);
    if (fclose(out) || rename(path, destination)) abort();
}
static void record(const char *kind, int id, uint32_t serial, uint32_t code, uint32_t state) {
    if (++event_count > 4096) { fputs("event budget exceeded\n", stderr); exit(20); }
    fprintf(events, "{\"event\":\"%s\",\"n\":%u,\"seq\":%d,\"surface\":%d,\"serial\":%u,"
        "\"code\":%u,\"state\":%u,\"time_ns\":%llu}\n", kind, event_count, seq, id, serial,
        code, state, (unsigned long long)now_ns());
    fflush(events); save();
}
static void keymap(void *d, struct wl_keyboard *k, uint32_t f, int fd, uint32_t size) {
    (void)d; (void)k; (void)f; (void)size; close(fd);
}
static void key_enter(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s, struct wl_array *keys) {
    (void)d; (void)k; (void)keys; focus = index_of(s);
    if (focus >= 0) surfaces[focus].enters++;
    record("enter", focus, serial, 0, 0);
}
static void key_leave(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s) {
    (void)d; (void)k; int id = index_of(s);
    if (id >= 0) surfaces[id].leaves++;
    focus = -1; record("leave", id, serial, 0, 0);
}
static void key(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d; (void)k; (void)time;
    if (state == WL_KEYBOARD_KEY_STATE_PRESSED) input_serial = serial;
    if (focus >= 0) {
        if (state == WL_KEYBOARD_KEY_STATE_PRESSED) surfaces[focus].keys++;
        else surfaces[focus].key_releases++;
    }
    record("key", focus, serial, code, state);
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
    (void)d; (void)p; (void)serial; (void)x; (void)y; pointer_focus=index_of(s); save();
}
static void pointer_leave(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s) {
    (void)d; (void)p; (void)serial; (void)s; pointer_focus=-1; save();
}
static void motion(void *d, struct wl_pointer *p, uint32_t time, wl_fixed_t x, wl_fixed_t y) {
    (void)d; (void)p; (void)time; (void)x; (void)y;
}
static void button(void *d, struct wl_pointer *p, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    (void)d; (void)p; (void)time;
    if (state == WL_POINTER_BUTTON_STATE_PRESSED) input_serial=serial;
    if (pointer_focus >= 0) {
        if (state == WL_POINTER_BUTTON_STATE_PRESSED) surfaces[pointer_focus].presses++;
        else surfaces[pointer_focus].releases++;
    }
    record("button", pointer_focus, serial, code, state);
}
static void axis(void *d, struct wl_pointer *p, uint32_t time, uint32_t axis, wl_fixed_t value) {
    (void)d; (void)p; (void)time; (void)axis; (void)value;
}
static const struct wl_pointer_listener pointer_listener = {
    .enter=pointer_enter, .leave=pointer_leave, .motion=motion, .button=button, .axis=axis
};
static void capabilities(void *d, struct wl_seat *s, uint32_t caps) {
    (void)d;
    if ((caps & WL_SEAT_CAPABILITY_KEYBOARD) && !keyboard) {
        keyboard=wl_seat_get_keyboard(s); wl_keyboard_add_listener(keyboard,&keyboard_listener,NULL);
    }
    if ((caps & WL_SEAT_CAPABILITY_POINTER) && !pointer) {
        pointer=wl_seat_get_pointer(s); wl_pointer_add_listener(pointer,&pointer_listener,NULL);
    }
}
static void seat_name(void *d, struct wl_seat *s, const char *name) { (void)d; (void)s; (void)name; }
static const struct wl_seat_listener seat_listener = {.capabilities=capabilities,.name=seat_name};
static void ping(void *d, struct xdg_wm_base *b, uint32_t serial) { (void)d; xdg_wm_base_pong(b,serial); }
static const struct xdg_wm_base_listener wm_listener = {.ping=ping};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t version) {
    (void)d; (void)version;
    if (!strcmp(name,"wl_compositor")) compositor=wl_registry_bind(r,id,&wl_compositor_interface,4);
    else if (!strcmp(name,"wl_shm")) shm=wl_registry_bind(r,id,&wl_shm_interface,1);
    else if (!strcmp(name,"xdg_wm_base")) { wm=wl_registry_bind(r,id,&xdg_wm_base_interface,1); xdg_wm_base_add_listener(wm,&wm_listener,NULL); }
    else if (!strcmp(name,"wl_seat")) { seat=wl_registry_bind(r,id,&wl_seat_interface,4); wl_seat_add_listener(seat,&seat_listener,NULL); }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) { (void)d; (void)r; (void)id; }
static const struct wl_registry_listener registry_listener = {.global=global,.global_remove=removed};
static void make_buffer(struct surface *s) {
    int fd=memfd_create("luma-popup-focus",MFD_CLOEXEC);
    size_t bytes=(size_t)s->width*s->height*4;
    if (fd<0 || ftruncate(fd,bytes)) abort();
    uint32_t *pixels=mmap(NULL,bytes,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
    if (pixels==MAP_FAILED) abort();
    for (size_t i=0;i<bytes/4;i++) pixels[i]=0xff285078;
    struct wl_shm_pool *pool=wl_shm_create_pool(shm,fd,(int)bytes);
    if (s->buffer) wl_buffer_destroy(s->buffer);
    s->buffer=wl_shm_pool_create_buffer(pool,0,s->width,s->height,s->width*4,WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool); munmap(pixels,bytes); close(fd);
}
static void configure(void *data, struct xdg_surface *xdg, uint32_t serial) {
    struct surface *s=data; xdg_surface_ack_configure(xdg,serial); s->configures++;
    make_buffer(s); wl_surface_attach(s->wl,s->buffer,0,0);
    wl_surface_damage(s->wl,0,0,s->width,s->height); wl_surface_commit(s->wl);
    s->visible=true; record("configure",(int)(s-surfaces),serial,0,0);
}
static const struct xdg_surface_listener surface_listener={.configure=configure};
static void top_configure(void *data, struct xdg_toplevel *top, int32_t w, int32_t h, struct wl_array *states) {
    (void)top; (void)states; struct surface *s=data;
    if (w>0 && h>0 && w<=1600 && h<=1200) { s->width=w; s->height=h; }
}
static void top_close(void *d, struct xdg_toplevel *top) { (void)d; (void)top; }
static const struct xdg_toplevel_listener top_listener={.configure=top_configure,.close=top_close};
static void popup_configure(void *d, struct xdg_popup *p, int32_t x, int32_t y, int32_t w, int32_t h) {
    (void)p; (void)x; (void)y; struct surface *s=d;
    if (w>0 && h>0 && w<=1600 && h<=1200) { s->width=w; s->height=h; }
}
static void popup_done(void *d, struct xdg_popup *p) {
    (void)p; struct surface *s=d; s->done++; record("popup_done",(int)(s-surfaces),0,0,0);
}
static const struct xdg_popup_listener popup_listener={.configure=popup_configure,.popup_done=popup_done};
static void create(int id, int parent) {
    if (id<0 || id>=SURFACES || surfaces[id].wl || (id && (parent<0 || parent>=id || !surfaces[parent].xdg || !input_serial))) exit(21);
    struct surface *s=&surfaces[id]; s->width=id?240:520; s->height=id?140:(!strcmp(mode,"shell")?88:360);
    s->wl=wl_compositor_create_surface(compositor); s->xdg=xdg_wm_base_get_xdg_surface(wm,s->wl);
    xdg_surface_add_listener(s->xdg,&surface_listener,s);
    if (!id) {
        char title[80]; snprintf(title,sizeof title,"Luma Popup Focus %s",mode);
        s->top=xdg_surface_get_toplevel(s->xdg); xdg_toplevel_add_listener(s->top,&top_listener,s);
        xdg_toplevel_set_title(s->top,title); xdg_toplevel_set_app_id(s->top,title);
    } else {
        struct xdg_positioner *pos=xdg_wm_base_create_positioner(wm);
        xdg_positioner_set_size(pos,s->width,s->height);
        xdg_positioner_set_anchor_rect(pos,0,0,32,32);
        xdg_positioner_set_anchor(pos,XDG_POSITIONER_ANCHOR_TOP_LEFT);
        xdg_positioner_set_gravity(pos,XDG_POSITIONER_GRAVITY_TOP_RIGHT);
        xdg_positioner_set_constraint_adjustment(pos,XDG_POSITIONER_CONSTRAINT_ADJUSTMENT_SLIDE_X|XDG_POSITIONER_CONSTRAINT_ADJUSTMENT_SLIDE_Y);
        s->popup=xdg_surface_get_popup(s->xdg,surfaces[parent].xdg,pos);
        xdg_popup_add_listener(s->popup,&popup_listener,s);
        xdg_popup_grab(s->popup,seat,input_serial); xdg_positioner_destroy(pos);
    }
    wl_surface_commit(s->wl); record("create",id,input_serial,0,0);
}
static void destroy(int id) {
    struct surface *s=&surfaces[id];
    if (!s->wl) return;
    record("destroy_request",id,0,0,0);
    if (s->popup) xdg_popup_destroy(s->popup);
    if (s->top) xdg_toplevel_destroy(s->top);
    xdg_surface_destroy(s->xdg); wl_surface_destroy(s->wl);
    if (s->buffer) wl_buffer_destroy(s->buffer);
    s->popup=NULL; s->top=NULL; s->xdg=NULL; s->wl=NULL; s->buffer=NULL; s->visible=false;
}
static void control_line(char *out, size_t size) {
    size_t n=0;
    while (n+1<size) {
        ssize_t got=read(control_fd,out+n,1);
        if (got!=1) exit(22);
        if (out[n++]=='\n') { out[n]=0; return; }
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
    start+=9; const char *end=strchr(start,'"');
    if (!end || end-start>=(int)sizeof epoch) exit(29);
    memcpy(epoch,start,(size_t)(end-start)); epoch[end-start]=0;
    n=snprintf(request,sizeof request,"{\"id\":2,\"command\":\"register_shell\",\"epoch\":\"%s\"}\n",epoch);
    if (n<=0 || n>=(int)sizeof request || write(control_fd,request,n)!=n) exit(30);
    control_line(response,sizeof response);
    if (!strstr(response,"\"status\":\"accepted\"")) exit(31);
    registered=true; record("registered_shell",0,0,0,0);
}
static void synced(void *d, struct wl_callback *callback, uint32_t serial) {
    (void)d; wl_callback_destroy(callback); sync_seq=seq; sync_ns=now_ns(); record("sync_done",-1,serial,0,0);
}
static const struct wl_callback_listener sync_listener={.done=synced};
int main(int argc, char **argv) {
    if (argc!=2 || (strcmp(argv[1],"app-a") && strcmp(argv[1],"app-b") && strcmp(argv[1],"shell"))) return 2;
    mode=argv[1]; destination=getenv("LUMA_POPUP_FOCUS_LOG"); const char *event_path=getenv("LUMA_POPUP_FOCUS_EVENTS");
    if (!destination || !event_path || !(events=fopen(event_path,"wx"))) return 3;
    if (!strcmp(mode,"shell")) register_shell();
    display=wl_display_connect(NULL); if (!display) return 4;
    struct wl_registry *registry=wl_display_get_registry(display); wl_registry_add_listener(registry,&registry_listener,NULL);
    if (wl_display_roundtrip(display)<0 || !compositor || !shm || !wm || !seat) return 5;
    create(0,-1); save();
    for (;;) {
        while (wl_display_prepare_read(display)) if (wl_display_dispatch_pending(display)<0) return 6;
        if (wl_display_flush(display)<0 && errno!=EAGAIN) { wl_display_cancel_read(display); return 7; }
        struct pollfd fds[2]={{wl_display_get_fd(display),POLLIN,0},{STDIN_FILENO,POLLIN,0}};
        if (poll(fds,2,-1)<0) { wl_display_cancel_read(display); return 8; }
        if (fds[0].revents&POLLIN) { if (wl_display_read_events(display)<0) return 9; }
        else wl_display_cancel_read(display);
        if (wl_display_dispatch_pending(display)<0) return 10;
        if (fds[0].revents&(POLLERR|POLLHUP)) return 11;
        if (fds[1].revents&(POLLIN|POLLHUP)) {
            char line[128], op[32]; int id=0,parent=0;
            if (!fgets(line,sizeof line,stdin)) break;
            if (sscanf(line,"%31s %d %d",op,&id,&parent)<1 || id<0 || id>=SURFACES) return 12;
            if (!strcmp(op,"quit")) break;
            seq++; command_ns=now_ns();
            if (!strcmp(op,"open")) create(id,parent);
            else if (!strcmp(op,"close")) destroy(id);
            else if (!strcmp(op,"minimize") && surfaces[0].top) xdg_toplevel_set_minimized(surfaces[0].top);
            else if (!strcmp(op,"revoke")) { if (control_fd>=0) close(control_fd); control_fd=-1; registered=false; }
            else if (strcmp(op,"sync")) return 13;
            struct wl_callback *callback=wl_display_sync(display); wl_callback_add_listener(callback,&sync_listener,NULL); save();
        }
    }
    for (int i=SURFACES-1;i>=0;i--) destroy(i);
    wl_display_flush(display); wl_display_disconnect(display);
    if (control_fd>=0) close(control_fd);
    fclose(events); return 0;
}
