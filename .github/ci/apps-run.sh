#!/usr/bin/env bash
# Give each test a private Linux desktop. WebKit needs its own nested
# bubblewrap sandbox, which cannot mount inside a default Docker container.
set -euo pipefail
exec timeout -k 5 225 "${LUMA_CI_BWRAP:-/usr/bin/bwrap}" \
    --unshare-user --unshare-pid --unshare-net --unshare-ipc --unshare-uts --unshare-cgroup-try \
    --die-with-parent --new-session --cap-drop ALL --clearenv \
    --ro-bind "$RUNNER_TEMP/apps-root" / --proc /proc --dev /dev \
    --tmpfs /run --tmpfs /tmp --tmpfs /var/tmp \
    --tmpfs /home/luma --ro-bind "$PWD" /luma --tmpfs /luma/.local/verification \
    --setenv PATH /usr/local/bin:/usr/bin:/bin:/usr/games --setenv HOME /home/luma \
    --setenv USER luma --setenv LOGNAME luma --setenv SHELL /bin/bash \
    --setenv LANG C.UTF-8 --setenv LC_ALL C.UTF-8 --setenv PYTHONDONTWRITEBYTECODE 1 \
    --setenv LIBGL_ALWAYS_SOFTWARE 1 --chdir /luma -- /bin/bash -ec '
        mkdir -m 1777 /tmp/.X11-unix
        source scripts/env.sh
        exec python -B "$@"
    ' apps "$@"
