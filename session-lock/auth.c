#define _GNU_SOURCE
#include "auth.h"

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <security/pam_appl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

#define LOCK_PAM_SERVICE "luma-lock"
#define RESULT_FD 3
#define CANCEL_FD 4

bool auth_ready(void)
{
    struct stat policy;
    return lstat("/etc/pam.d/" LOCK_PAM_SERVICE, &policy) == 0 &&
        S_ISREG(policy.st_mode) && policy.st_uid == 0 && !(policy.st_mode & 022);
}

struct password_prompt {
    const char *password;
    bool used;
};

static int respond(int count, const struct pam_message **messages,
                   struct pam_response **returned, void *data)
{
    struct password_prompt *prompt = data;
    if (count <= 0 || count > PAM_MAX_NUM_MSG)
        return PAM_CONV_ERR;
    struct pam_response *responses = calloc((size_t)count, sizeof(*responses));
    if (!responses)
        return PAM_BUF_ERR;
    for (int i = 0; i < count; ++i) {
        switch (messages[i]->msg_style) {
        case PAM_PROMPT_ECHO_OFF:
            if (prompt->used)
                goto unsupported;
            prompt->used = true;
            responses[i].resp = strdup(prompt->password);
            if (!responses[i].resp)
                goto unsupported;
            break;
        case PAM_TEXT_INFO:
        case PAM_ERROR_MSG:
            break;
        default:
            goto unsupported;
        }
    }
    *returned = responses;
    return PAM_SUCCESS;

unsupported:
    for (int i = 0; i < count; ++i) {
        if (responses[i].resp) {
            explicit_bzero(responses[i].resp, strlen(responses[i].resp));
            free(responses[i].resp);
        }
    }
    free(responses);
    return PAM_CONV_ERR;
}

static enum auth_result authenticate(const char *account, const char *password)
{
    if (!auth_ready())
        return AUTH_UNAVAILABLE;
    pam_handle_t *pam = NULL;
    struct password_prompt prompt = { .password = password };
    const struct pam_conv conversation = { .conv = respond, .appdata_ptr = &prompt };
    if (pam_start(LOCK_PAM_SERVICE, account, &conversation, &pam) != PAM_SUCCESS)
        return AUTH_UNAVAILABLE;
    int status = pam_authenticate(pam, PAM_DISALLOW_NULL_AUTHTOK);
    if (status == PAM_SUCCESS)
        status = pam_acct_mgmt(pam, PAM_DISALLOW_NULL_AUTHTOK);
    const void *authenticated = NULL;
    bool same_account = pam_get_item(pam, PAM_USER, &authenticated) == PAM_SUCCESS &&
        authenticated && strcmp(authenticated, account) == 0;
    int ended = pam_end(pam, status);
    if (status == PAM_SUCCESS && same_account && prompt.used && ended == PAM_SUCCESS)
        return AUTH_APPROVED;
    if (status == PAM_SYSTEM_ERR || status == PAM_AUTHINFO_UNAVAIL ||
        status == PAM_OPEN_ERR || status == PAM_SERVICE_ERR || status == PAM_ABORT)
        return AUTH_UNAVAILABLE;
    return AUTH_DENIED;
}

static _Noreturn void run_worker(pid_t parent, const char *account, char password[PASSWORD_CAPACITY])
{
    close(CANCEL_FD);
    if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0) < 0 || getppid() != parent)
        _exit(1);
    (void)mlock(password, PASSWORD_CAPACITY);
    unsigned char reply = authenticate(account, password);
    explicit_bzero(password, PASSWORD_CAPACITY);
    ssize_t written;
    do {
        written = write(RESULT_FD, &reply, sizeof(reply));
    } while (written < 0 && errno == EINTR);
    _exit(written == sizeof(reply) ? 0 : 1);
}

static pid_t wait_for_child(pid_t pid, int *status, int options)
{
    pid_t ended;
    do {
        ended = waitpid(pid, status, options);
    } while (ended < 0 && errno == EINTR);
    return ended;
}

static bool retire_helpers(void)
{
    // After its PAM worker exits, the dedicated subreaper adopts even helpers that called setsid().
    while (true) {
        pid_t reaped;
        do {
            reaped = wait_for_child(-1, NULL, WNOHANG);
        } while (reaped > 0);
        if (reaped < 0)
            return errno == ECHILD;

        FILE *children = fopen("/proc/thread-self/children", "r");
        if (!children)
            return false;
        int pid;
        bool found = false;
        while (fscanf(children, "%d", &pid) == 1 && pid > 0) {
            // Confirm ownership in our PID namespace and leave the PID reserved until we reap it.
            siginfo_t info;
            int status;
            do {
                status = waitid(P_PID, (id_t)pid, &info, WEXITED | WNOWAIT | WNOHANG);
            } while (status < 0 && errno == EINTR);
            if (status == 0) {
                found = true;
                (void)kill(pid, SIGKILL);
            }
        }
        bool complete = feof(children) && !ferror(children);
        fclose(children);
        if (!complete || !found)
            return false;
        if (wait_for_child(-1, NULL, 0) < 0)
            return errno == ECHILD;
    }
}

static _Noreturn void supervise_authentication(int result, int cancel, const char *account,
                                                char password[PASSWORD_CAPACITY])
{
    // Copy both pipes before relocating them, then close all inherited session descriptors.
    int writer = fcntl(result, F_DUPFD_CLOEXEC, CANCEL_FD + 1);
    int reader = fcntl(cancel, F_DUPFD_CLOEXEC, CANCEL_FD + 1);
    if (writer < 0 || reader < 0 || dup3(writer, RESULT_FD, O_CLOEXEC) < 0 ||
        dup3(reader, CANCEL_FD, O_CLOEXEC) < 0 || prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) < 0)
        _exit(1);
    // Session shutdown can signal the entire Core group before the locker exits.
    // Keep the reaper alive to observe the cancellation pipe closing and retire its descendants.
    if (setpgid(0, 0) < 0)
        _exit(1);
    if (result < RESULT_FD)
        close(result);
    if (cancel < RESULT_FD)
        close(cancel);
    closefrom(CANCEL_FD + 1);

    (void)mlock(password, PASSWORD_CAPACITY);
    pid_t parent = getpid();
    pid_t worker = fork();
    if (worker == 0)
        run_worker(parent, account, password);
    explicit_bzero(password, PASSWORD_CAPACITY);
    close(RESULT_FD);
    if (worker < 0)
        _exit(1);

    int pidfd = syscall(SYS_pidfd_open, worker, 0);
    struct pollfd events[] = {
        { .fd = pidfd, .events = POLLIN },
        { .fd = CANCEL_FD, .events = POLLIN },
    };
    int ready = -1;
    if (pidfd >= 0) {
        do {
            ready = poll(events, sizeof(events)/sizeof(events[0]), -1);
        } while (ready < 0 && errno == EINTR);
    }
    bool finished = ready > 0 && (events[0].revents & POLLIN) && !events[1].revents;
    if (!finished)
        (void)kill(worker, SIGKILL);
    int status;
    bool exited = wait_for_child(worker, &status, 0) == worker && WIFEXITED(status) && WEXITSTATUS(status) == 0;
    bool cleaned = retire_helpers();
    _exit(finished && exited && cleaned ? 0 : 1);
}

bool auth_start(struct auth_attempt *attempt, const char *account, char password[PASSWORD_CAPACITY])
{
    int result[2], cancel[2];
    if (pipe2(result, O_CLOEXEC | O_NONBLOCK) < 0)
        return false;
    if (pipe2(cancel, O_CLOEXEC) < 0) {
        close(result[0]);
        close(result[1]);
        return false;
    }

    // The single-threaded UI forks a private copy of the password and wipes its own copy immediately.
    pid_t pid = fork();
    if (pid == 0) {
        close(result[0]);
        close(cancel[1]);
        supervise_authentication(result[1], cancel[0], account, password);
    }
    close(result[1]);
    close(cancel[0]);
    if (pid < 0) {
        close(result[0]);
        close(cancel[1]);
        return false;
    }

    *attempt = (struct auth_attempt){ .pid = pid, .pidfd = syscall(SYS_pidfd_open, pid, 0),
                                      .result_fd = result[0], .cancel_fd = cancel[1] };
    if (attempt->pidfd >= 0)
        return true;
    auth_cancel(attempt);
    return false;
}

void auth_cancel(struct auth_attempt *attempt)
{
    // The pipe also closes if the locker exits or is killed.
    if (attempt->cancel_fd >= 0) {
        close(attempt->cancel_fd);
        attempt->cancel_fd = -1;
    }
}

bool auth_finish(struct auth_attempt *attempt, enum auth_result *result)
{
    int status;
    pid_t ended = wait_for_child(attempt->pid, &status, WNOHANG);
    if (!ended)
        return false;

    // A PAM module that exits early cannot signal approval through its exit status.
    *result = AUTH_UNAVAILABLE;
    unsigned char reply;
    if (ended == attempt->pid && WIFEXITED(status) && WEXITSTATUS(status) == 0 &&
        read(attempt->result_fd, &reply, sizeof(reply)) == sizeof(reply) && reply <= AUTH_UNAVAILABLE)
        *result = (enum auth_result)reply;
    close(attempt->result_fd);
    if (attempt->pidfd >= 0)
        close(attempt->pidfd);
    auth_cancel(attempt);
    *attempt = (struct auth_attempt){ .pidfd = -1, .result_fd = -1, .cancel_fd = -1 };
    return true;
}
