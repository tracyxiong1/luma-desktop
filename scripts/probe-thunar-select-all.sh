#!/usr/bin/env bash
# Observe activation on an independent X11 desktop with a private MIME handler.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .local/verification
run=$(mktemp -d "$PWD/.local/verification/thunar-select-all-XXXXXXXX")
echo "$run"
cd "$run"
mkdir -p home/.config home/.local/share/applications runtime 'final draft'
chmod 700 runtime
file='报告 #1 + %2F.html'
echo '<!doctype html><title>Test</title>' > "final draft/$file"
cat >home/.local/share/applications/probe.desktop <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Activation probe
Exec=/usr/bin/python3 -c "import os,sys,pathlib; pathlib.Path(os.environ['HOME'],'opened').write_text(sys.argv[1])" %f
MimeType=text/html;
DESKTOP
printf '[Default Applications]\ntext/html=probe.desktop;\n' >home/.config/mimeapps.list
env -i HOME="$PWD/home" PATH=/usr/bin:/bin LANG=C.UTF-8 GDK_BACKEND=x11 \
    XDG_RUNTIME_DIR="$PWD/runtime" FILE="$file" \
    xvfb-run -a dbus-run-session -- bash -eu <<'TEST' 2>process.log | tee result.txt
dpkg-query -W thunar
xfwm4 --compositor=off &
sleep .6
thunar "$PWD/final draft" &
win=$(timeout 10 xdotool search --sync --onlyvisible --name '^final draft - Thunar$' | head -1)
timeout 5 xdotool windowactivate --sync "$win"
sleep .5
xdotool key ctrl+a F2
dialog=$(timeout 5 xdotool search --sync --onlyvisible --name '报告' | head -1)
title=$(xdotool getwindowname "$dialog")
echo "$title"
[[ $title == *"$FILE"* ]]
xdotool key Escape
sleep .5
probe() {
    local select=$1 action=$2
    test "$(xdotool getactivewindow)" = "$win"
    xdotool key "$select" "$action"
    sleep 2
    if test -f "$HOME/opened"; then
        test "$(cat "$HOME/opened")" = "$PWD/final draft/$FILE"
        echo "$select $action opened $FILE"
        mv "$HOME/opened" "$select-$action.opened"
    else
        echo "$select $action no activation observed"
    fi
}
probe ctrl+a Return
probe ctrl+a ctrl+o
probe Home Return
test -f ctrl+a-ctrl+o.opened
test -f Home-Return.opened
TEST
