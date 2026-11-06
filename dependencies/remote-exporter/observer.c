#include <X11/Xlib.h>
#include <X11/keysym.h>
#include <stdio.h>
#include <stdlib.h>

int main(void) {
    Display *display = XOpenDisplay(NULL);
    if (!display) return 2;
    Window window = XCreateSimpleWindow(display, DefaultRootWindow(display),
        0, 0, 640, 480, 0, 0, 0xffffff);
    XSelectInput(display, window, KeyPressMask | KeyReleaseMask |
        ButtonPressMask | ButtonReleaseMask | PointerMotionMask);
    XStoreName(display, window, "Luma fence prototype observer");
    XMapWindow(display, window);
    XSetInputFocus(display, window, RevertToParent, CurrentTime);
    XSync(display, False);
    setvbuf(stdout, NULL, _IOLBF, 0);
    printf("{\"ready\":true,\"window\":%lu,\"f23_keycode\":%u}\n",
        window, XKeysymToKeycode(display, XK_F23));
    unsigned long sequence = 0;
    for (;;) {
        XEvent event;
        XNextEvent(display, &event);
        if (event.type == KeyPress || event.type == KeyRelease) {
            printf("{\"seq\":%lu,\"kind\":\"key\",\"down\":%s,\"code\":%u,\"time\":%lu,\"serial\":%lu}\n",
                ++sequence, event.type == KeyPress ? "true" : "false",
                event.xkey.keycode, event.xkey.time, event.xkey.serial);
        } else if (event.type == ButtonPress || event.type == ButtonRelease) {
            printf("{\"seq\":%lu,\"kind\":\"button\",\"down\":%s,\"code\":%u,\"time\":%lu,\"serial\":%lu}\n",
                ++sequence, event.type == ButtonPress ? "true" : "false",
                event.xbutton.button, event.xbutton.time, event.xbutton.serial);
        } else if (event.type == MotionNotify) {
            printf("{\"seq\":%lu,\"kind\":\"motion\",\"x\":%d,\"y\":%d,\"time\":%lu,\"serial\":%lu}\n",
                ++sequence, event.xmotion.x, event.xmotion.y,
                event.xmotion.time, event.xmotion.serial);
        }
    }
}
