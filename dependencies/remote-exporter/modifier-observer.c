#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/keysym.h>
#include <stdio.h>

int main(void) {
    Display *display = XOpenDisplay(NULL);
    if (!display) return 2;
    Window window = XCreateSimpleWindow(display, DefaultRootWindow(display),
        0, 0, 640, 480, 0, 0, 0xffffff);
    XSelectInput(display, window, KeyPressMask | KeyReleaseMask |
        ButtonPressMask | ButtonReleaseMask | PointerMotionMask);
    XMapWindow(display, window);
    XSetInputFocus(display, window, RevertToParent, CurrentTime);
    XSync(display, False);
    setvbuf(stdout, NULL, _IOLBF, 0);
    printf("{\"ready\":true,\"window\":%lu,\"f23\":%u,\"shift\":%u,\"mode\":%u,\"iso\":%u,\"a\":%u}\n",
        window, XKeysymToKeycode(display, XK_F23), XKeysymToKeycode(display, XK_Shift_L),
        XKeysymToKeycode(display, XK_Mode_switch), XKeysymToKeycode(display, XK_ISO_Level3_Shift),
        XKeysymToKeycode(display, XK_a));
    unsigned long sequence = 0;
    for (;;) {
        XEvent event;
        XNextEvent(display, &event);
        if (event.type == KeyPress || event.type == KeyRelease) {
            char bytes[128]; KeySym symbol = NoSymbol;
            int length = XLookupString(&event.xkey, bytes, sizeof(bytes), &symbol, NULL);
            printf("{\"seq\":%lu,\"kind\":\"key\",\"down\":%s,\"code\":%u,\"state\":%u,\"symbol\":%lu,\"text_hex\":\"",
                ++sequence, event.type == KeyPress ? "true" : "false", event.xkey.keycode,
                event.xkey.state, symbol);
            for (int i = 0; i < length; i++) printf("%02x", (unsigned char)bytes[i]);
            printf("\"}\n");
        } else if (event.type == ButtonPress || event.type == ButtonRelease) {
            printf("{\"seq\":%lu,\"kind\":\"button\",\"down\":%s,\"code\":%u}\n",
                ++sequence, event.type == ButtonPress ? "true" : "false", event.xbutton.button);
        } else if (event.type == MotionNotify) {
            printf("{\"seq\":%lu,\"kind\":\"motion\",\"x\":%d,\"y\":%d}\n",
                ++sequence, event.xmotion.x, event.xmotion.y);
        } else if (event.type == MappingNotify) {
            XRefreshKeyboardMapping(&event.xmapping);
        }
    }
}
