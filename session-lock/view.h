#ifndef LUMA_LOCK_VIEW_H
#define LUMA_LOCK_VIEW_H

#include <stddef.h>

enum view_status {
    VIEW_READY,
    VIEW_CHECKING,
    VIEW_DENIED,
    VIEW_UNAVAILABLE,
    VIEW_TIMED_OUT,
};

struct lock_view {
    const char *account;
    size_t entered;
    enum view_status status;
};

int draw_lock_view(void *pixels, int width, int height, int scale,
                   const struct lock_view *view);

#endif
