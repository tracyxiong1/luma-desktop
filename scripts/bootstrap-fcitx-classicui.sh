#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

lock="$LUMA_ROOT/dependencies/fcitx5"
builds="$LUMA_ROOT/.local/fcitx-classicui"
cache="$LUMA_ROOT/.local/fcitx-classicui-downloads"
runtime="$LUMA_ROOT/scripts/fcitx_classicui_runtime.py"
mkdir -p "$builds" "$cache"
exec 10>"$cache/build.lock"
flock 10
bundle=$(/usr/bin/python3 "$runtime")

if [[ ! -e "$bundle" ]]; then
    cd "$cache"
    read -r checksum archive < "$lock/source.sha256"
    if [[ ! -f "$archive" ]]; then
        curl --fail --location --retry 2 --connect-timeout 10 \
            "https://deb.debian.org/debian/pool/main/f/fcitx5/$archive" -o "$archive.part"
        printf '%s  %s\n' "$checksum" "$archive.part" | sha256sum --check
        mv -T "$archive.part" "$archive"
    fi
    sha256sum --check "$lock/source.sha256"
    stage=$(mktemp -d "$builds/.stage.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    src="$stage/source"
    deps="$stage/deps"
    lib="$deps/usr/lib/x86_64-linux-gnu"
    mkdir -p "$src" "$deps" "$stage/package"
    tar -xJf "$cache/$archive" -C "$src" --strip-components=1
    patch --batch --fuzz=0 -d "$src" -p1 -i "$lock/0001-finish-cairo-device-before-xcb-disconnect.patch"
    patch --batch --fuzz=0 -d "$src" -p1 -i "$lock/0002-defer-overdue-first-repeat.patch"

    extract_build_packages() (
        mkdir -p "$1"
        cd "$1"
        if ! sha256sum --check --status "$2/build-packages.sha256" 2>/dev/null; then
            mapfile -t packages < "$2/build-packages.txt"
            apt-get download "${packages[@]}"
        fi
        sha256sum --check --status "$2/build-packages.sha256"
        while read -r _ package; do
            dpkg-deb -x "$package" "$deps"
        done < "$2/build-packages.sha256"
    )
    gtk_cache="$LUMA_ROOT/.local/gtk3-downloads"
    gtk_ime_cache="$LUMA_ROOT/.local/fcitx-gtk4-downloads"
    mkdir -p "$gtk_cache" "$gtk_ime_cache"
    (
        flock 11
        extract_build_packages "$gtk_cache" "$LUMA_ROOT/dependencies/gtk3"
    ) 11>"$gtk_cache/build.lock"
    (
        flock 11
        extract_build_packages "$gtk_ime_cache" "$LUMA_ROOT/dependencies/fcitx-gtk4"
    ) 11>"$gtk_ime_cache/build.lock"
    extract_build_packages "$cache" "$lock"
    for link in "$lib"/*.so; do
        if [[ -L "$link" && ! -e "$link" ]]; then
            soname=$(basename "$(readlink "$link")")
            host="/usr/lib/x86_64-linux-gnu/$soname"
            if [[ -f "$host" ]]; then
                ln -sf "$host" "$lib/$soname"
            fi
        fi
    done
    (
        export PATH="$deps/usr/bin:$PATH"
        export LD_LIBRARY_PATH="$lib"
        export PKG_CONFIG_LIBDIR="$lib/pkgconfig:$deps/usr/share/pkgconfig"
        export PKG_CONFIG_SYSROOT_DIR="$deps"
        unset PKG_CONFIG_PATH
        prefix_map="-ffile-prefix-map=\"$stage\"=/usr/src/luma-fcitx5"
        cmake -S "$src" -B "$stage/build" -G Ninja \
            -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$deps/usr" \
            -DCMAKE_INCLUDE_PATH="$deps/usr/include/x86_64-linux-gnu" \
            -DCMAKE_LIBRARY_PATH="$lib" -DCMAKE_INSTALL_PREFIX=/usr \
            -DCMAKE_INSTALL_LIBDIR=lib/x86_64-linux-gnu -DCMAKE_SKIP_RPATH=ON \
            -DCMAKE_C_FLAGS="$prefix_map" -DCMAKE_CXX_FLAGS="$prefix_map" \
            -DENABLE_TEST=OFF -DENABLE_ENCHANT=OFF -DENABLE_EMOJI=OFF -DENABLE_XDGAUTOSTART=OFF
        cmake --build "$stage/build" --target classicui waylandim --parallel 12
    )
    install -m 755 "$stage/build/src/ui/classic/libclassicui.so" "$stage/package/"
    install -m 755 "$stage/build/src/frontend/waylandim/libwaylandim.so" "$stage/package/"
    cp -r "$src/LICENSES" "$stage/package/"
    /usr/bin/python3 "$runtime" --write-manifest "$stage/package"
    mv -T "$stage/package" "$bundle"
fi
/usr/bin/python3 "$runtime" --check
