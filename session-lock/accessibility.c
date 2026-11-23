#define _GNU_SOURCE
#include "accessibility.h"

#include <errno.h>
#include <spawn.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

struct lock_accessibility lock_accessibility_start(void)
{
    struct lock_accessibility bridge = { .fd = -1, .last_state = -1 };
    char *helper = getenv("LUMA_LOCK_ACCESSIBILITY_HELPER");
    char *bus = getenv("LUMA_LOCK_ACCESSIBILITY_BUS");
    if (!helper || !bus)
        return bridge;

    int pair[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | SOCK_NONBLOCK, 0, pair) < 0)
        return bridge;
    if (shutdown(pair[0], SHUT_RD) < 0 || shutdown(pair[1], SHUT_WR) < 0)
        goto close_pair;
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions) != 0)
        goto close_pair;
    int error = posix_spawn_file_actions_adddup2(&actions, pair[1], STDIN_FILENO);
    if (!error)
        error = posix_spawn_file_actions_addclosefrom_np(&actions, STDERR_FILENO + 1);
    if (!error) {
        char *args[] = { "python3", "-E", "-s", "-B", helper, bus, NULL };
        pid_t child;
        error = posix_spawn(&child, "/usr/bin/python3", &actions, NULL, args, environ);
        if (!error) {
            bridge.fd = pair[0];
            bridge.child = child;
        }
    }
    posix_spawn_file_actions_destroy(&actions);
close_pair:
    close(pair[1]);
    if (bridge.fd < 0)
        close(pair[0]);
    return bridge;
}

void lock_accessibility_update(struct lock_accessibility *bridge, bool focused,
                               enum view_status status)
{
    if (bridge->child && waitpid(bridge->child, NULL, WNOHANG) > 0)
        bridge->child = 0;
    int state = 2 * status + focused;
    if (bridge->fd < 0 || bridge->last_state == state)
        return;

    // Only keyboard focus and the public view status cross the socket.
    unsigned char snapshot[] = { focused, status };
    if (send(bridge->fd, snapshot, sizeof(snapshot), MSG_NOSIGNAL) == sizeof(snapshot))
        bridge->last_state = state;
    else if (errno != EAGAIN && errno != EINTR)
        lock_accessibility_close(bridge);
}

void lock_accessibility_close(struct lock_accessibility *bridge)
{
    if (bridge->fd >= 0) {
        close(bridge->fd);
        bridge->fd = -1;
    }
}
