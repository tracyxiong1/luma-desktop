#!/usr/bin/env bash
# Source this file. All tool and library changes are scoped to the invoking shell.
LUMA_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${LUMA_ENV_ROOT:-}" == "$LUMA_ROOT" ]]; then
    return 0
fi
# A live desktop may still load plugins through .local/qt-wayland. An
# explicit workspace selection applies only to fresh development shells,
# and expires when the active prefix changes. Never source its contents.
_luma_builds="$LUMA_ROOT/.local/qt-wayland-builds"
if [[ -z "${LUMA_QT_RUNTIME_PREFIX:-}" && -f "$_luma_builds/workspace-selection" ]]; then
    mapfile -t _luma_qt < "$_luma_builds/workspace-selection" || return 1
    if [[ ${#_luma_qt[@]} != 2 || ! ${_luma_qt[1]} =~ ^build-[a-zA-Z0-9-]+$ ]]; then
        printf 'Invalid workspace Qt selection. Run python3 scripts/select-workspace-qt.py --clear\n' >&2
        return 1
    fi
    if [[ "${_luma_qt[0]}" == "$(readlink -f "$LUMA_ROOT/.local/qt-wayland")" ]]; then
        export LUMA_QT_RUNTIME_PREFIX="$_luma_builds/${_luma_qt[1]}/runtime"
    fi
    unset _luma_qt
fi
unset _luma_builds
export LUMA_ENV_ROOT="$LUMA_ROOT"
export CARGO_HOME="$LUMA_ROOT/.local/cargo"
export RUSTUP_HOME="$LUMA_ROOT/.local/rustup"
export PATH="$CARGO_HOME/bin:$LUMA_ROOT/.local/venv/bin:$LUMA_ROOT/.local/terminal/bin:$PATH"
export PKG_CONFIG_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
export PKG_CONFIG_SYSROOT_DIR="$LUMA_ROOT/.local/sysroot"
export LIBRARY_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu${LIBRARY_PATH:+:$LIBRARY_PATH}"
export LD_LIBRARY_PATH="$LUMA_ROOT/.local/sysroot/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
