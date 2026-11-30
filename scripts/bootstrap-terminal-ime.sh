#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
source "$LUMA_ROOT/scripts/terminal-package-cache.sh"

terminal_lock="$LUMA_ROOT/dependencies/terminal"
terminal_download="$LUMA_ROOT/.local/terminal-ime-debs"
terminal_builds="$LUMA_ROOT/.local/terminal-ime-builds"
terminal_current="$LUMA_ROOT/.local/terminal-ime"
mkdir -p "$terminal_download" "$terminal_builds"
exec 10>"$terminal_download/install.lock"
flock 10

terminal_id=$(
    sha256sum "$terminal_lock"/{source.sha256,build-packages.*,0001-ime-apply-current-focus-batches.patch} \
        "$LUMA_ROOT/dependencies/terminal-packages.sha256" "$LUMA_ROOT/scripts/bootstrap-terminal-ime.sh" |
        sha256sum | cut -d' ' -f1
)
terminal_bundle="$terminal_builds/$terminal_id"
if [[ -e "$terminal_current" && ! -L "$terminal_current" ]]; then
    printf 'Expected a managed symlink at %s\n' "$terminal_current" >&2
    exit 1
fi

if [[ ! -d "$terminal_bundle" ]]; then
    cd "$terminal_download"
    while read -r checksum archive; do
        if [[ ! -f "$archive" ]]; then
            curl --fail --location --retry 2 "https://deb.debian.org/debian/pool/main/f/foot/$archive" -o "$archive.part"
            printf '%s  %s\n' "$checksum" "$archive.part" | sha256sum --check
            mv -T "$archive.part" "$archive"
        fi
    done < "$terminal_lock/source.sha256"
    sha256sum --check "$terminal_lock/source.sha256"
    restore_terminal_debs "$terminal_lock/build-packages"

    terminal_stage=$(mktemp -d "$terminal_builds/.stage.XXXXXXXX")
    trap 'rm -rf -- "$terminal_stage"' EXIT
    terminal_source="$terminal_stage/source"
    terminal_deps="$terminal_stage/deps"
    mkdir -p "$terminal_source" "$terminal_deps"
    tar -xzf foot_1.13.1.orig.tar.gz -C "$terminal_source" --strip-components=1
    tar -xf foot_1.13.1-2+deb12u1.debian.tar.xz -C "$terminal_source"
    (
        cd "$terminal_source"
        while read -r patch_file; do
            patch --batch --fuzz=0 -p1 -i "$terminal_source/debian/patches/$patch_file"
        done < debian/patches/series
        patch --batch --fuzz=0 -p1 -i "$terminal_lock/0001-ime-apply-current-focus-batches.patch"
    )

    while read -r _ package; do
        dpkg-deb -x "$package" "$terminal_deps"
    done < "$terminal_lock/build-packages.sha256"
    (
        terminal_cache="$LUMA_ROOT/.local/terminal-debs"
        mkdir -p "$terminal_cache"
        cd "$terminal_cache"
        exec 9>install.lock
        flock 9
        restore_terminal_debs "$LUMA_ROOT/dependencies/terminal-packages"
        dpkg-deb -x libfcft4_3.1.5-3_amd64.deb "$terminal_deps"
        dpkg-deb -x libutf8proc2_2.8.0-1_amd64.deb "$terminal_deps"
    )
    for link in "$terminal_deps"/usr/lib/x86_64-linux-gnu/*.so; do
        if [[ -L "$link" && ! -e "$link" ]]; then
            soname=$(readlink "$link")
            host_library="/usr/lib/x86_64-linux-gnu/$soname"
            if [[ -f "$host_library" ]]; then
                ln -s "$host_library" "$(dirname "$link")/$soname"
            fi
        fi
    done
    (
        export PATH="$terminal_deps/usr/bin:$PATH"
        export PYTHONPATH="$terminal_deps/usr/lib/python3/dist-packages"
        export PKG_CONFIG_PATH="$terminal_deps/usr/lib/x86_64-linux-gnu/pkgconfig:$terminal_deps/usr/share/pkgconfig"
        export PKG_CONFIG_SYSROOT_DIR="$terminal_deps"
        meson setup "$terminal_stage/build" "$terminal_source" --wrap-mode=nofallback -Dbuildtype=release \
            -Ddocs=disabled -Dterminfo=disabled -Dthemes=false -Dtests=false -Dwerror=false
        meson compile -C "$terminal_stage/build" foot
    )

    mkdir -p "$terminal_stage/package/bin"
    install -m 755 "$terminal_stage/build/foot" "$terminal_stage/package/foot"
    install -m 644 "$terminal_source/LICENSE" "$terminal_stage/package/LICENSE"
    cat > "$terminal_stage/package/bin/foot" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
bundle=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
runtime="$bundle/../terminal"
if [[ ! -d "$runtime" ]]; then
    runtime="$bundle/../../terminal"
fi
runtime=$(cd -- "$runtime" && pwd -P)
export TERMINFO_DIRS="$runtime/usr/share/terminfo:${TERMINFO_DIRS:-}"
exec /lib64/ld-linux-x86-64.so.2 --library-path "$runtime/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" "$bundle/foot" "$@"
WRAPPER
    chmod +x "$terminal_stage/package/bin/foot"
    (
        cd "$terminal_stage/package"
        sha256sum foot bin/foot LICENSE > checksums
    )
    mv -T "$terminal_stage/package" "$terminal_bundle"
fi
(cd "$terminal_bundle" && sha256sum --check checksums)
"$terminal_bundle/bin/foot" --version
if [[ -L "$terminal_current" && $(readlink -- "$terminal_current") == "$terminal_bundle" ]]; then
    exit 0
fi
terminal_link=$(mktemp -d "$terminal_builds/.link.XXXXXXXX")
ln -s "$terminal_bundle" "$terminal_link/current"
mv -Tf "$terminal_link/current" "$terminal_current"
rmdir "$terminal_link"
