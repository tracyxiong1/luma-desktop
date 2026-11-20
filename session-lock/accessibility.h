#ifndef LUMA_LOCK_ACCESSIBILITY_H
#define LUMA_LOCK_ACCESSIBILITY_H

#include <stdbool.h>
#include <sys/types.h>

#include "view.h"

struct lock_accessibility {
    int fd;
    pid_t child;
    int last_state;
};

struct lock_accessibility lock_accessibility_start(void);
void lock_accessibility_update(struct lock_accessibility *bridge, bool focused,
                               enum view_status status);
void lock_accessibility_close(struct lock_accessibility *bridge);

#endif
