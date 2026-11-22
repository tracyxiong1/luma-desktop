#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

source_lock="$LUMA_ROOT/dependencies/fcitx-gtk4"
gtk_build_lock="$LUMA_ROOT/dependencies/gtk3"
cache="$LUMA_ROOT/.local/fcitx-gtk4-downloads"
gtk_cache="$LUMA_ROOT/.local/gtk3-downloads"
builds="$LUMA_ROOT/.local/fcitx-gtk4"
runtime="$LUMA_ROOT/scripts/fcitx_gtk4_runtime.py"
mkdir -p "$cache" "$gtk_cache" "$builds"
exec 10>"$cache/build.lock"
flock 10
bundle=$(/usr/bin/python3 "$runtime")

if [[ ! -e "$bundle" ]]; then
    cd "$cache"
    read -r checksum archive < "$source_lock/source.sha256"
    if [[ ! -f "$archive" ]]; then
        curl --fail --location --retry 2 --connect-timeout 10 \
            "https://deb.debian.org/debian/pool/main/f/fcitx5-gtk/$archive" -o "$archive.part"
        printf '%s  %s\n' "$checksum" "$archive.part" | sha256sum --check
        mv -T "$archive.part" "$archive"
    fi
    sha256sum --check "$source_lock/source.sha256"
    stage=$(mktemp -d "$cache/.stage.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    src="$stage/source"
    deps="$stage/deps"
    arch=x86_64-linux-gnu
    lib="$deps/usr/lib/$arch"
    mkdir -p "$src" "$deps" "$stage/package"
    tar -xJf "$cache/$archive" -C "$src" --strip-components=1
    patch --batch --fuzz=0 -d "$src" -p1 -i "$source_lock/0001-discard-x11-preedit-on-focus-out.patch"
    patch --batch --fuzz=0 -d "$src" -p1 -i "$source_lock/0002-discard-gtk3-x11-preedit-on-focus-out.patch"

    extract_build_packages() (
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
    (
        flock 11
        extract_build_packages "$gtk_cache" "$gtk_build_lock"
    ) 11>"$gtk_cache/build.lock"
    extract_build_packages "$cache" "$source_lock"
    (
        cd "$LUMA_ROOT/.local/compat-debs"
        while read -r checksum package; do
            case "$package" in
                libgtk-4-1_*|libgraphene-1.0-0_*)
                    printf '%s  %s\n' "$checksum" "$package" | sha256sum --check
                    dpkg-deb -x "$package" "$deps"
                    ;;
            esac
        done < "$LUMA_ROOT/dependencies/compat-packages.sha256"
    )
    for link in "$lib"/*.so; do
        if [[ -L "$link" && ! -e "$link" ]]; then
            soname=$(basename "$(readlink "$link")")
            host="/usr/lib/$arch/$soname"
            if [[ -f "$host" ]]; then
                ln -s "$host" "$lib/$soname"
            fi
        fi
    done
    (
        export PATH="$deps/usr/bin:$PATH"
        export LD_LIBRARY_PATH="$lib"
        export PKG_CONFIG_LIBDIR="$lib/pkgconfig:$deps/usr/share/pkgconfig"
        export PKG_CONFIG_SYSROOT_DIR="$deps"
        unset PKG_CONFIG_PATH
        prefix_map="-ffile-prefix-map=\"$stage\"=/usr/src/luma-fcitx-gtk4"
        cmake -S "$src" -B "$stage/build" -G Ninja \
            -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$deps/usr" \
            -DCMAKE_C_FLAGS="$prefix_map" -DCMAKE_CXX_FLAGS="$prefix_map" \
            -DX11_X11_INCLUDE_PATH="$deps/usr/include" -DX11_X11_LIB="$lib/libX11.so" \
            -DENABLE_GTK2_IM_MODULE=OFF -DENABLE_GIR=OFF \
            -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_SKIP_RPATH=ON
        cmake --build "$stage/build" --target im-fcitx5-gtk3 im-fcitx5-gtk4 --parallel 8
    )
    install -D -m 755 "$stage/build/gtk3/im-fcitx5.so" "$stage/package/3.0.0/immodules/im-fcitx5.so"
    install -D -m 755 "$stage/build/gtk4/libim-fcitx5.so" "$stage/package/4.0.0/immodules/libim-fcitx5.so"
    cp -r "$src/LICENSES" "$stage/package/"
    /usr/bin/python3 "$runtime" --write-manifest "$stage/package"
    mv -T "$stage/package" "$bundle"
fi
/usr/bin/python3 "$runtime" --check
