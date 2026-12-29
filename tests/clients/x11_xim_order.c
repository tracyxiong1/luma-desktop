/* Exercise Xlib's input filter with a burst queued while a client was busy. */
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <locale.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    if (!setlocale(LC_ALL, "") || !XSetLocaleModifiers("")) return 1;
    Display *display = XOpenDisplay(NULL);
    if (!display) return 1;
    XIM im = XOpenIM(display, NULL, NULL, NULL);
    if (!im) return 1;
    Window window = XCreateSimpleWindow(display, DefaultRootWindow(display), 0, 0, 32, 32, 0, 0, 0);
    XIC ic = XCreateIC(im, XNInputStyle, XIMPreeditNothing | XIMStatusNothing,
                       XNClientWindow, window, XNFocusWindow, window, NULL);
    if (!ic) return 1;
    long mask = 0;
    XGetICValues(ic, XNFilterEvents, &mask, NULL);
    XSelectInput(display, window, mask | KeyPressMask | KeyReleaseMask);
    XSetICFocus(ic);
    XSync(display, False);

    /* Queue events privately, without mapping a window or injecting desktop input. */
    const char word[] = "folder0x42mno";
    for (int i = (int)strlen(word) * 2 - 1; i >= 0; --i) {
        XEvent event = {.xkey = {
            .type = i % 2 ? KeyRelease : KeyPress, .display = display,
            .window = window, .root = DefaultRootWindow(display), .same_screen = True,
            .time = 1000 + i, .keycode = XKeysymToKeycode(display, word[i / 2])
        }};
        XPutBackEvent(display, &event);
    }
    int pending = 0;
    size_t received = 0;
    while (received < 2 * strlen(word)) {
        XEvent event;
        XNextEvent(display, &event);
        int key = event.type == KeyPress || event.type == KeyRelease;
        if (XFilterEvent(&event, None)) {
            if (key && pending++) {
                fputs("A second physical key overtook the outstanding XIM event\n", stderr);
                return 1;
            }
            continue;
        }
        if (!key) continue;
        if (pending != 1 || event.type != (received % 2 ? KeyRelease : KeyPress) ||
            event.xkey.keycode != XKeysymToKeycode(display, word[received / 2])) {
            fprintf(stderr, "Unexpected XIM event at position %zu\n", received);
            return 1;
        }
        if (event.type == KeyPress) {
            char buf[16];
            KeySym sym;
            Status status;
            int size = Xutf8LookupString(ic, &event.xkey, buf, sizeof(buf), &sym, &status);
            if (size != 1 || buf[0] != word[received / 2]) return 1;
        }
        pending = 0;
        ++received;
    }
    XUnsetICFocus(ic);
    XDestroyIC(ic);
    /* XDestroyIC waits for the server. A dialog which is closing must
       complete this round trip even when no more keys are delivered. */
    for (int i = 0; i < 32; ++i) {
        ic = XCreateIC(im, XNInputStyle, XIMPreeditNothing | XIMStatusNothing,
                       XNClientWindow, window, XNFocusWindow, window, NULL);
        if (!ic) return 1;
        XSetICFocus(ic);
        XUnsetICFocus(ic);
        XDestroyIC(ic);
    }
    XCloseIM(im);
    XDestroyWindow(display, window);
    XCloseDisplay(display);
    return 0;
}
