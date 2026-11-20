#define _GNU_SOURCE
#include "auth.h"

#include <errno.h>
#include <security/pam_appl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/stat.h>

#define LOCK_PAM_SERVICE "luma-lock"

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

void *auth_worker(void *data)
{
    struct auth_attempt *attempt = data;
    attempt->result = authenticate(attempt->account, attempt->password);
    explicit_bzero(attempt->password, sizeof(attempt->password));
    while (eventfd_write(attempt->completed, 1) < 0 && errno == EINTR) {}
    return NULL;
}
