#!/bin/sh
# GitHub Actions embeds the release pins and tested Debian package list.
# Keep all operations in one function so a partial download cannot start the install.
install_luma() {
    set -efu
    umask 077
    version='@VERSION@'
    launcher_sha='@LAUNCHER_SHA256@'
    archive_sha='@ARCHIVE_SHA256@'
    runtime_packages='@RUNTIME_PACKAGES@'
    base="https://github.com/tracyxiong1/luma-desktop/releases/download/$version"
    archive=luma-linux-x86_64.tar.gz
    case "$version" in
        v[0-9]*) ;;
        *) echo 'Use the installer from a published Luma release.' >&2; exit 1 ;;
    esac
    case "$(uname -s)/$(uname -m)" in
        Linux/x86_64) ;;
        *) echo 'Luma requires x86-64 Linux.' >&2; exit 1 ;;
    esac
    offline=
    case "$#:${1:-}" in
        0:) ;;
        2:--offline) offline=$(cd -- "$2" && pwd -P) ;;
        *) echo 'Usage: sh install.sh [--offline DIRECTORY]' >&2; exit 2 ;;
    esac

    missing_runtime() {
        # A minimal image may have no interpreter, or only python3-minimal.
        # In that case use the package database to make one installation plan.
        if [ -x /usr/bin/python3 ] &&
           ! /usr/bin/python3 -I -S -c 'import sys; sys.exit(sys.version_info[:2] != (3, 11))'; then
            echo 'The system interpreter /usr/bin/python3 must be Python 3.11.' >&2
            return 1
        fi
        if ! /usr/bin/python3 -I -S -c 'import ctypes, pathlib, shutil' 2>/dev/null; then
            for pkg in $runtime_packages; do
                case "$pkg" in curl|ca-certificates) [ -z "$offline" ] || continue ;; esac
                status=$(dpkg-query -W -f='${db:Status-Status}' "$pkg" 2>/dev/null || :)
                if [ "$pkg" = python3 ] || [ "$status" != installed ]; then
                    echo "$pkg"
                fi
            done
            return
        fi
        /usr/bin/python3 -I -S - "$offline" <<'PYTHON'
import ctypes
from pathlib import Path
import shutil
import sys

libraries = {
    'libgtk-3.so.0': 'libgtk-3-0', 'libGL.so.1': 'libgl1', 'libEGL.so.1': 'libegl1',
    'libicuuc.so.72': 'libicu72', 'liblzo2.so.2': 'liblzo2-2', 'libX11-xcb.so.1': 'libx11-xcb1',
    'libwayland-server.so.0': 'libwayland-server0', 'libwayland-client.so.0': 'libwayland-client0',
    'libwayland-cursor.so.0': 'libwayland-cursor0', 'libwayland-egl.so.1': 'libwayland-egl1',
    'libxkbcommon.so.0': 'libxkbcommon0', 'libSM.so.6': 'libsm6', 'libICE.so.6': 'libice6',
    'libgnutls.so.30': 'libgnutls30', 'libgcrypt.so.20': 'libgcrypt20',
    'libfontconfig.so.1': 'libfontconfig1', 'libpangoft2-1.0.so.0': 'libpangoft2-1.0-0',
    'libpangocairo-1.0.so.0': 'libpangocairo-1.0-0',
}
commands = {'dbus-daemon': 'dbus-daemon', 'dbus-send': 'dbus-bin', 'flock': 'util-linux'}
files = {
    '/usr/share/X11/xkb/rules/evdev': 'xkb-data',
    '/usr/lib/x86_64-linux-gnu/dri/swrast_dri.so': 'libgl1-mesa-dri',
    '/usr/share/mime/packages/freedesktop.org.xml': 'shared-mime-info',
}
if not sys.argv[1]:
    commands['curl'] = 'curl'
    files['/etc/ssl/certs/ca-certificates.crt'] = 'ca-certificates'
missing = []
for library, package in libraries.items():
    try:
        ctypes.CDLL(library)
    except OSError:
        missing.append(package)
missing.extend(package for command, package in commands.items() if not shutil.which(command))
missing.extend(package for file, package in files.items() if not Path(file).is_file())
print(' '.join(missing))
PYTHON
    }

    # Only APT needs administrator access. Never elevate the installer itself.
    run_apt() (
        umask 022
        cd /
        if [ "$(id -u)" = 0 ]; then
            /usr/bin/apt-get "$@"
        else
            /usr/bin/sudo -- /usr/bin/apt-get "$@"
        fi
    )

    install_missing() {
        printf 'Update APT and install these packages and their dependencies (sudo if needed)? [y/N] ' >&2
        IFS= read -r reply || return 1
        case "$reply" in
            y|Y|yes|YES|Yes) ;;
            *) echo 'Cancelled. No packages installed.' >&2; return 1 ;;
        esac
        run_apt update || return 1
        case " $* " in
            *" python3 "*)
                if ! LC_ALL=C /usr/bin/apt-cache policy python3 | grep -Eq '^[[:space:]]*Candidate: 3\.11([.+~-]|$)'; then
                    echo 'The configured APT sources must supply Python 3.11 as python3.' >&2
                    return 1
                fi
                ;;
        esac
        run_apt install --no-install-recommends --no-remove --no-upgrade -y "$@" || return 1
    }

    missing=$(missing_runtime)
    if [ -n "$missing" ]; then
        # Never accept APT options or package names outside the tested list.
        set --
        for pkg in $missing; do
            case " $runtime_packages " in
                *" $pkg "*) set -- "$@" "$pkg" ;;
                *) echo 'Unexpected runtime dependency.' >&2; exit 1 ;;
            esac
        done
        echo "Missing Debian runtime packages: $*" >&2
        echo "Administrator command: apt-get update && apt-get install --no-install-recommends --no-remove --no-upgrade $*" >&2
        if [ -n "$offline" ] || [ ! -x /usr/bin/apt-get ] ||
           [ "$(dpkg --print-architecture 2>/dev/null || :)" != amd64 ] ||
           { [ "$(id -u)" != 0 ] && [ ! -x /usr/bin/sudo ]; } || ! ( : </dev/tty ) 2>/dev/null; then
            echo 'Ask your administrator to provide the Debian 12 runtime, then retry.' >&2
            exit 1
        fi
        # stdin can still be the script itself (curl | sh).
        install_missing "$@" </dev/tty
        missing=$(missing_runtime)
        if [ -n "$missing" ]; then
            echo "Still missing after installation: $missing" >&2
            exit 1
        fi
    fi
    work=$(mktemp -d "${TMPDIR:-/tmp}/luma-install.XXXXXXXX")
    trap 'rm -rf -- "$work"' EXIT
    trap 'exit 1' HUP INT TERM

    fetch_luma() {
        file=$1
        if [ -n "$offline" ]; then
            cp -- "$offline/$file" "$work/$file"
        else
            echo "Downloading $file ($version)..." >&2
            # Slow HTTP/2 streams can reset repeatedly on the same network.
            # Use a regular output file so curl discards partial responses on retry.
            curl -q --proto '=https' --http1.1 -fsSL --retry 3 --retry-all-errors --connect-timeout 20 \
                --speed-limit 1024 --speed-time 120 --max-time 7200 \
                "$base/$file" -o "$work/$file"
        fi
        (cd "$work" && printf '%s  %s\n' "$2" "$file" | sha256sum --check --strict)
    }
    fetch_luma luma.pyz "$launcher_sha"
    fetch_luma "$archive" "$archive_sha"
    /usr/bin/python3 -I "$work/luma.pyz" --install "$work/$archive" "$archive_sha" "$version"
}
install_luma "$@"
