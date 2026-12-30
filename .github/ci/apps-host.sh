#!/usr/bin/env bash
# Environment setup on a disposable Ubuntu runner only.
set -euo pipefail
[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
if [[ ! -x /usr/bin/bwrap ]]; then
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends bubblewrap
fi

# Both the desktop and WebKit's subprocess sandbox need a private loopback
# and mount namespace. Test nesting before paying for downloads or builds.
check_namespaces() {
    local -a options=(
        --unshare-user --unshare-net --unshare-pid --unshare-ipc --unshare-uts
        --clearenv --die-with-parent --cap-drop ALL
        --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64
        --proc /proc --dev /dev --tmpfs /tmp --chdir /tmp --
    )
    "$1" "${options[@]}" /usr/bin/bwrap "${options[@]}" /usr/bin/true
}

if ! check_namespaces /usr/bin/bwrap; then
    # Ubuntu 24.04 mediates unprivileged user namespaces. Grant userns to
    # this job's root-owned launcher only, without changing the system bwrap
    # profile, kernel settings or the privileges of the calling user.
    test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
    launcher=/usr/local/libexec/luma-ci/bwrap
    sudo install -D -m 0755 /usr/bin/bwrap "$launcher"
    sudo apparmor_parser --add <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>
profile luma-ci-bwrap /usr/local/libexec/luma-ci/bwrap flags=(unconfined) {
    userns,
}
PROFILE
    check_namespaces "$launcher"
    echo "LUMA_CI_BWRAP=$launcher" >> "$GITHUB_ENV"
fi
