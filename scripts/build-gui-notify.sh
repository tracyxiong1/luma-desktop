#!/usr/bin/env bash
# Qt owns the application root until shutdown. Keep its vtable resident and
# export just the two C functions, excluding weak inline Qt symbols.
set -euo pipefail
if [[ $# != 3 ]]; then
    echo "Usage: $0 QT_SDK QT_WHEEL_LIB OUTPUT_LIB_DIR" >&2
    exit 2
fi
root="$(cd "$(dirname "$0")/.." && pwd)"
sdk="$1"
libs="$2"
name=libluma-gui-notify.so.1
unset CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH OBJC_INCLUDE_PATH LIBRARY_PATH
/usr/bin/c++ -std=c++17 -O2 -fPIC -fvisibility=hidden -shared \
    -I"$sdk/include" -I"$sdk/include/QtCore" -I"$sdk/include/QtGui" \
    -Wl,-soname,"$name" -Wl,-z,defs -Wl,-z,relro -Wl,-z,now -Wl,-z,nodelete \
    -Wl,--version-script="$root/shell/gui_notify.map" \
    -o "$3/$name" "$root/shell/gui_notify.cpp" "$root/shell/accessible_root.cpp" \
    -L"$libs" -l:libQt6Gui.so.6 -l:libQt6Core.so.6
