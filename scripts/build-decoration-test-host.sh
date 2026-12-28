#!/usr/bin/env bash
# Build the group D verifier without replacing the normal debug compositor.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
trial="$LUMA_ROOT/.local/ssd-trial-d"
mkdir -p "$trial/scripts" "$trial/.local"
# run-session resolves its own directory to select target/debug. Only the
# session entry point needs a separate path. Share the runtime read-only.
cp scripts/run-session.py "$trial/scripts/"
for path in scripts/*; do
    case "$path" in scripts/run-session.py|scripts/__pycache__) continue ;; esac
    ln -sfnT "$LUMA_ROOT/$path" "$trial/$path"
done
for path in dependencies files portal protocols remote screen_text session-lock settings shell src ui \
    .local/{cargo,fonts-current,qt-wayland,qt-wayland-builds,remote,rustup,sysroot,terminal,terminal-ime,terminal-vte,venv,xwayland}; do
    ln -sfnT "$LUMA_ROOT/$path" "$trial/$path"
done
cargo build --locked --offline -p luma-compositor --features decoration-test-host --target-dir "$trial/target"
sha256sum "$trial/target/debug/luma-compositor"
