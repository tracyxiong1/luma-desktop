#!/usr/bin/env bash
# Unpack the optional server and its own browser viewer without changing the host.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
version=1.5.2
asset="kasmvncserver_debian_bookworm_${version}_amd64.deb"
sha256=5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993
destination="$root/.local/kasmvnc"

if [[ $(uname -sm) != "Linux x86_64" ]]; then
    echo "The pinned KasmVNC package needs a Debian Bookworm compatible x86_64 host." >&2
    exit 2
fi
if [[ -d $destination ]]; then
    if [[ -x $destination/usr/bin/Xkasmvnc && -x $destination/usr/bin/kasmvncpasswd &&
          -f $destination/usr/share/kasmvnc/www/index.html && -f $destination/.archive-sha256 &&
          $(<"$destination/.archive-sha256") == "$sha256" ]]; then
        echo "$destination"
        exit 0
    fi
    echo "Existing KasmVNC directory differs from the pinned package. Left untouched." >&2
    exit 1
fi
mkdir -p "$root/.local"
work=$(mktemp -d "$root/.local/kasmvnc.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
curl --proto '=https' --proto-redir '=https' --fail --location --retry 2 --max-time 180 \
    --output "$work/$asset" "https://github.com/kasmtech/KasmVNC/releases/download/v$version/$asset"
(cd "$work" && echo "$sha256  $asset" | sha256sum --check --strict -)
dpkg-deb --extract "$work/$asset" "$work/unpacked"
"$work/unpacked/usr/bin/Xkasmvnc" -version
echo "$sha256" > "$work/unpacked/.archive-sha256"
mv -T "$work/unpacked" "$destination"
echo "$destination"
