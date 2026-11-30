#!/usr/bin/env bash
# Restore missing or damaged Debian archives with the caller's cache lock held.
restore_terminal_debs() (
    local lock="$1"
    if sha256sum --check --status "$lock.sha256" 2>/dev/null; then
        return 0
    fi

    local -A pins=()
    local spec checksum archive package
    while read -r spec; do
        pins["${spec%%=*}"]=$spec
    done < "$lock.txt"

    local -a needed=() archives=() expected=()
    while read -r checksum archive; do
        if printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check --status 2>/dev/null; then
            continue
        fi
        package="${archive%%_*}"
        if [[ -z "${pins[$package]:-}" ]]; then
            printf 'Missing locked package version for %s\n' "$archive" >&2
            return 1
        fi
        needed+=("${pins[$package]}")
        archives+=("$archive")
        expected+=("$checksum  $archive")
    done < "$lock.sha256"

    download=$(mktemp -d "$PWD/.download.XXXXXXXX")
    trap 'rm -rf -- "$download"' EXIT
    (
        cd "$download"
        apt-get download "${needed[@]}"
        printf '%s\n' "${expected[@]}" | sha256sum --check
    )
    for archive in "${archives[@]}"; do
        mv -T -- "$download/$archive" "$archive"
    done
    sha256sum --check --status "$lock.sha256"
)
