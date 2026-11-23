#ifndef LUMA_LOCK_AUTH_H
#define LUMA_LOCK_AUTH_H

#include <stdbool.h>
#include <sys/types.h>

#define PASSWORD_CAPACITY 512

enum auth_result {
    AUTH_DENIED,
    AUTH_APPROVED,
    AUTH_UNAVAILABLE,
};

struct auth_attempt {
    pid_t pid;
    int pidfd, result_fd, cancel_fd;
};

bool auth_ready(void);
bool auth_start(struct auth_attempt *attempt, const char *account, char password[PASSWORD_CAPACITY]);
void auth_cancel(struct auth_attempt *attempt);
bool auth_finish(struct auth_attempt *attempt, enum auth_result *result);

#endif
