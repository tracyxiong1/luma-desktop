#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

gtk_lock="$LUMA_ROOT/dependencies/gtk3"
gtk_downloads="$LUMA_ROOT/.local/gtk3-downloads"
gtk_builds="$LUMA_ROOT/.local/gtk3-builds"
gtk_runtime="$LUMA_ROOT/scripts/gtk3_runtime.py"
mkdir -p "$gtk_downloads" "$gtk_builds"
exec 10>"$gtk_downloads/build.lock"
flock 10
gtk_bundle=$(/usr/bin/python3 "$gtk_runtime")

if [[ ! -e "$gtk_bundle" ]]; then
    cd "$gtk_downloads"
    while read -r checksum archive; do
        if [[ ! -f "$archive" ]]; then
            curl --fail --location --retry 2 --connect-timeout 10 \
                "https://deb.debian.org/debian/pool/main/g/gtk+3.0/$archive" -o "$archive.part"
            printf '%s  %s\n' "$checksum" "$archive.part" | sha256sum --check
            mv -T "$archive.part" "$archive"
        fi
    done < "$gtk_lock/source.sha256"
    sha256sum --check "$gtk_lock/source.sha256"
    if ! sha256sum --check --status "$gtk_lock/build-packages.sha256" 2>/dev/null; then
        mapfile -t gtk_packages < "$gtk_lock/build-packages.txt"
        apt-get download "${gtk_packages[@]}"
    fi
    sha256sum --check "$gtk_lock/build-packages.sha256"

    gtk_stage=$(mktemp -d "$gtk_builds/.stage.XXXXXXXX")
    trap 'rm -rf -- "$gtk_stage"' EXIT
    gtk_source="$gtk_stage/source"
    gtk_deps="$gtk_stage/deps"
    gtk_arch=x86_64-linux-gnu
    mkdir -p "$gtk_source" "$gtk_deps" "$gtk_stage/package/lib"
    tar -xJf 'gtk+3.0_3.24.38.orig.tar.xz' -C "$gtk_source" --strip-components=1
    tar -xJf 'gtk+3.0_3.24.38-2~deb12u3.debian.tar.xz' -C "$gtk_source"
    (
        cd "$gtk_source"
        while read -r patch_name; do
            patch --batch --fuzz=0 -p1 -i "debian/patches/$patch_name"
        done < debian/patches/series
        patch --batch --fuzz=0 -p1 -i "$gtk_lock/0001-wayland-clear-transient-parent.patch"
        patch --batch --fuzz=0 -p1 -i "$gtk_lock/0002-bound-symbolic-pixbuf-cache.patch"
        patch --batch --fuzz=0 -p1 -i "$gtk_lock/0003-preserve-wayland-input-on-mouse-release.patch"
        patch --batch --fuzz=0 -p1 -i "$gtk_lock/0004-release-x11-selection-windows.patch"
        patch --batch --fuzz=0 -p1 -i "$gtk_lock/0005-preserve-wayland-transient-parent-inheritance.patch"
    )
    while read -r _ package; do
        dpkg-deb -x "$package" "$gtk_deps"
    done < "$gtk_lock/build-packages.sha256"
    for link in "$gtk_deps/usr/lib/$gtk_arch"/*.so; do
        if [[ -L "$link" && ! -e "$link" ]]; then
            soname=$(basename "$(readlink "$link")")
            host="/usr/lib/$gtk_arch/$soname"
            if [[ -f "$host" ]]; then
                ln -s "$host" "$(dirname "$link")/$soname"
            fi
        fi
    done
    (
        export PATH="$gtk_deps/usr/bin:$PATH"
        export LD_LIBRARY_PATH="$gtk_deps/usr/lib/$gtk_arch"
        export PYTHONPATH="$gtk_deps/usr/lib/python3/dist-packages"
        export PKG_CONFIG_LIBDIR="$gtk_deps/usr/lib/$gtk_arch/pkgconfig:$gtk_deps/usr/share/pkgconfig"
        export PKG_CONFIG_SYSROOT_DIR="$gtk_deps"
        unset PKG_CONFIG_PATH
        meson setup "$gtk_stage/build" "$gtk_source" --wrap-mode=nofallback --buildtype=release \
            --prefix=/usr --libdir="lib/$gtk_arch" --sysconfdir=/etc \
            -Dintrospection=false -Dtests=false -Ddemos=false -Dexamples=false \
            -Dbuiltin_immodules=wayland \
            -Dwayland_backend=true -Dx11_backend=true -Dbroadway_backend=true \
            -Dprint_backends=cups,file -Dcolord=yes
        meson compile -C "$gtk_stage/build" -j 16 gtk-3 gdk-3
    )
    install -m 755 "$gtk_stage/build/gtk/libgtk-3.so.0" "$gtk_stage/package/lib/"
    install -m 755 "$gtk_stage/build/gdk/libgdk-3.so.0" "$gtk_stage/package/lib/"
    "$gtk_deps/usr/bin/patchelf" --remove-rpath "$gtk_stage/package/lib/libgtk-3.so.0"
    "$gtk_deps/usr/bin/patchelf" --remove-rpath "$gtk_stage/package/lib/libgdk-3.so.0"
    install -m 644 "$gtk_source/COPYING" "$gtk_stage/package/"
    /usr/bin/python3 "$gtk_runtime" --write-manifest "$gtk_stage/package"
    mv -T "$gtk_stage/package" "$gtk_bundle"
fi
/usr/bin/python3 "$gtk_runtime" --check
