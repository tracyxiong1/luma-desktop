/* Pause the verifier's Xvfb after its filesystem socket can accept connects. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

int listen(int fd, int backlog)
{
    int (*real_listen)(int, int) = dlsym(RTLD_NEXT, "listen");
    int status = real_listen(fd, backlog);
    const char *gate = getenv("LUMA_TEST_XVFB_GATE");
    if (status != 0 || gate == NULL)
        return status;

    struct sockaddr_un address = {0};
    socklen_t size = sizeof(address);
    const char prefix[] = "/tmp/.X11-unix/X";
    if (getsockname(fd, (struct sockaddr *)&address, &size) != 0 ||
        address.sun_family != AF_UNIX ||
        strncmp(address.sun_path, prefix, sizeof(prefix) - 1) != 0)
        return status;

    char ready[4096], release[4096];
    if (snprintf(ready, sizeof(ready), "%s/listening", gate) >= (int)sizeof(ready) ||
        snprintf(release, sizeof(release), "%s/release", gate) >= (int)sizeof(release))
        return status;
    int marker = open(ready, O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (marker < 0)
        return status;
    dprintf(marker, "%d %s\n", getpid(), address.sun_path);
    close(marker);

    const struct timespec interval = {.tv_nsec = 10 * 1000 * 1000};
    for (int tries = 0; tries < 2000 && access(release, F_OK) != 0; ++tries)
        nanosleep(&interval, NULL);
    return status;
}
