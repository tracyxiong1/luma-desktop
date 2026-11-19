#!/usr/bin/env bash
# Source this file. All tool and library changes are scoped to the invoking shell.
LUMA_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${LUMA_ENV_ROOT:-}" == "$LUMA_ROOT" ]]; then
    return 0
fi
export LUMA_ENV_ROOT="$LUMA_ROOT"
export CARGO_HOME="$LUMA_ROOT/.local/cargo"
export RUSTUP_HOME="$LUMA_ROOT/.local/rustup"
export PATH="$CARGO_HOME/bin:$LUMA_ROOT/.local/venv/bin:$LUMA_ROOT/.local/terminal/bin:$PATH"
export PKG_CONFIG_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
export PKG_CONFIG_SYSROOT_DIR="$LUMA_ROOT/.local/sysroot"
export LIBRARY_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu${LIBRARY_PATH:+:$LIBRARY_PATH}"
export LD_LIBRARY_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
