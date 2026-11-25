/* Admit only the authenticated portal and its session's frame publisher. */
#define _GNU_SOURCE
#include <errno.h>
#include <limits.h>
#include <pipewire/impl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

struct access {
    struct spa_hook context_listener;
    struct spa_hook module_listener;
    struct stat frontend, publisher;
    pid_t frontend_pid, supervisor_pid;
};

static pid_t process_parent(pid_t pid)
{
    char path[64], info[4096];
    snprintf(path, sizeof(path), "/proc/%d/stat", pid);
    FILE *file = fopen(path, "re");
    if (file == NULL)
        return -1;
    bool read = fgets(info, sizeof(info), file) != NULL;
    fclose(file);
    char *name_end = read ? strrchr(info, ')') : NULL;
    int parent;
    return name_end && sscanf(name_end + 1, " %*c %d", &parent) == 1 ? parent : -1;
}

static bool matches_executable(pid_t pid, const struct stat *expected)
{
    char path[64];
    struct stat actual;
    snprintf(path, sizeof(path), "/proc/%d/exe", pid);
    return stat(path, &actual) == 0 && actual.st_dev == expected->st_dev && actual.st_ino == expected->st_ino;
}

static void check_access(void *data, struct pw_impl_client *client)
{
    struct access *access = data;
    const struct pw_properties *props = pw_impl_client_get_properties(client);
    int pid, uid;
    if (props == NULL || pw_properties_fetch_int32(props, PW_KEY_SEC_PID, &pid) < 0 || pid <= 0
        || pw_properties_fetch_int32(props, PW_KEY_SEC_UID, &uid) < 0 || (uid_t)uid != getuid())
        goto rejected;
    if ((pid == access->frontend_pid && matches_executable(pid, &access->frontend))
        || (getppid() == access->supervisor_pid && process_parent(pid) == access->supervisor_pid
            && matches_executable(pid, &access->publisher))) {
        struct pw_permission permissions[] = { PW_PERMISSION_INIT(PW_ID_ANY, PW_PERM_ALL) };
        struct spa_dict_item entry[] = { SPA_DICT_ITEM_INIT(PW_KEY_ACCESS, "luma-screencast") };
        pw_impl_client_update_properties(client, &SPA_DICT_INIT_ARRAY(entry));
        pw_impl_client_update_permissions(client, 1, permissions);
        return;
    }
rejected:
    /* Permit protocol setup and an empty registry. No factory, node or port
     * is readable, and the core cannot be used to create objects. */
    struct pw_permission empty[] = {
        PW_PERMISSION_INIT(PW_ID_CORE, PW_PERM_R | PW_PERM_X),
        PW_PERMISSION_INIT(PW_ID_ANY, 0),
    };
    pw_impl_client_update_permissions(client, 2, empty);
}

static const struct pw_context_events context_events = {
    PW_VERSION_CONTEXT_EVENTS,
    .check_access = check_access,
};

static void destroy(void *data)
{
    struct access *access = data;
    spa_hook_remove(&access->context_listener);
    spa_hook_remove(&access->module_listener);
    free(access);
}

static const struct pw_impl_module_events module_events = {
    PW_VERSION_IMPL_MODULE_EVENTS,
    .destroy = destroy,
};

SPA_EXPORT int pipewire__module_init(struct pw_impl_module *module, const char *args)
{
    struct access *access = calloc(1, sizeof(*access));
    if (access == NULL)
        return -ENOMEM;
    const char *frontend_pid = getenv("LUMA_CAST_FRONTEND_PID");
    const char *frontend = getenv("LUMA_CAST_FRONTEND_EXE");
    const char *publisher = getenv("LUMA_CAST_PUBLISHER_EXE");
    char *end = NULL;
    long pid = frontend_pid ? strtol(frontend_pid, &end, 10) : -1;
    if (pid <= 0 || pid > INT_MAX || *end || frontend == NULL || publisher == NULL
        || stat(frontend, &access->frontend) != 0 || stat(publisher, &access->publisher) != 0) {
        free(access);
        return -EINVAL;
    }
    access->frontend_pid = pid;
    access->supervisor_pid = getppid();
    struct pw_context *context = pw_impl_module_get_context(module);
    pw_context_add_listener(context, &access->context_listener, &context_events, access);
    pw_impl_module_add_listener(module, &access->module_listener, &module_events, access);
    return 0;
}
