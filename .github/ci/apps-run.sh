#!/usr/bin/env bash
# One networkless, disposable machine per invocation. No Actions credentials,
# workflow command files, user profiles or writable checkout inside the container.
set -euo pipefail
exec docker run --rm --init --read-only --network=none --shm-size=1g \
    --security-opt "seccomp=$RUNNER_TEMP/playwright-seccomp.json" \
    --tmpfs /tmp:exec,mode=1777 --tmpfs /var/tmp:mode=1777 \
    --tmpfs "/home/luma:mode=0700,uid=$(id -u),gid=$(id -g)" \
    -v "$PWD:/luma:ro" --tmpfs "/luma/.local/verification:exec,mode=0700,uid=$(id -u),gid=$(id -g)" \
    -e LIBGL_ALWAYS_SOFTWARE=1 -e PYTHONDONTWRITEBYTECODE=1 luma-apps \
    timeout -k 5 225 bash -ec '
        mkdir -m 1777 /tmp/.X11-unix
        source scripts/env.sh
        export PATH="$PATH:/usr/games"
        exec python -B "$@"
    ' apps "$@"
