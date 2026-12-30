#!/usr/bin/env bash
# The caller holds the Backports cache lock. Build a private Qt 5 client
# for the compositor's Fcitx session, leaving Debian's plugins untouched.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
source "$root/scripts/terminal-package-cache.sh"
frontend="$root/scripts/fcitx_qt5.py"
bundle=$(/usr/bin/python3 -B "$frontend")
if [[ -e "$bundle" ]]; then
    exec /usr/bin/python3 -B "$frontend" --check
fi

cd "$root/.local/fcitx-backports-debs"
lock="$root/dependencies/fcitx5/qt5-build-packages"
restore_terminal_debs "$lock"
mkdir -p "$(dirname "$bundle")"
stage=$(mktemp -d "$(dirname "$bundle")/.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
while read -r _ package; do
    dpkg-deb -x "$package" "$stage/sdk"
done < "$lock.sha256"

cd "$stage"
sdk="$stage/sdk/usr"
qt="$sdk/include/x86_64-linux-gnu/qt5"
xml="$sdk/share/wayland-protocols/unstable/text-input/text-input-unstable-v3.xml"
"$sdk/bin/wayland-scanner" client-header "$xml" text-input.h
"$sdk/bin/wayland-scanner" private-code "$xml" text-input.c
cc -O2 -fPIC -I"$sdk/include" -c text-input.c
flags=(-I. -I"$sdk/include" -I"$qt" -I"$qt/QtCore" -I"$qt/QtGui"
       -I"$qt/QtGui/5.15.8" -I"$qt/QtGui/5.15.8/QtGui"
       -I"$qt/QtCore/5.15.8" -I"$qt/QtCore/5.15.8/QtCore" -DQT_NO_DEBUG)
src="$root/ime/qt5_input.cpp"
"$sdk/lib/qt5/bin/moc" "${flags[@]}" "$src" -o qt5_input.moc
mkdir -p package/platforminputcontexts
module=platforminputcontexts/liblumaqt5input.so
c++ -std=c++17 -O2 -Wall -Wextra -Werror -fPIC -fvisibility=hidden -ffile-prefix-map="$root"=/usr/src/luma \
    "${flags[@]}" -shared -Wl,-z,defs,-z,relro,-z,now "$src" text-input.o \
    -L"$sdk/lib/x86_64-linux-gnu" -l:libQt5Core.so.5 -l:libQt5Gui.so.5 -l:libwayland-client.so.0 \
    -o "package/$module"
sha256sum "package/$module" | cut -d' ' -f1 > package/module.sha256
mv -T -- package "$bundle"
/usr/bin/python3 -B "$frontend" --check
