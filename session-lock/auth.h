#ifndef LUMA_LOCK_AUTH_H
#define LUMA_LOCK_AUTH_H

#include <stdbool.h>

#define PASSWORD_CAPACITY 512

enum auth_result {
    AUTH_DENIED,
    AUTH_APPROVED,
    AUTH_UNAVAILABLE,
};

struct auth_attempt {
    const char *account;
    int completed;
    char password[PASSWORD_CAPACITY];
    enum auth_result result;
};

bool auth_ready(void);
void *auth_worker(void *data);

#endif
