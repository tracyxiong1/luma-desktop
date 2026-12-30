#!/usr/bin/env bash
# Run as root only inside the disposable Debian build container.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1
mkdir /out
# Rebuild Qt from locked sources for public releases. For PR checks it is
# sufficient to validate the sealed Debian runtime from Desktop checks.
if [[ -f /qt/build.json ]]; then
    cp -a /qt/. /out/
else
    bash /source/.github/ci/build-qt.sh
fi
apt-get update -qq
apt-get install -y -qq --no-install-recommends git build-essential patch pkg-config python3-venv python3-pip zlib1g-dev
# git-upload-pack checks the Git directory of this read-only runner mount.
git config --global --add safe.directory /source/.git
git init -q /product
cd /product
git fetch -q --depth=1 --no-tags /source "$GITHUB_SHA"
git checkout -q --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"

mkdir -p .local/cargo/bin .local/devbox-wheels
mv /out .local/qt-wayland
/usr/bin/python3 -m pip download --require-hashes --only-binary=:all: --no-deps \
    -r dependencies/devbox-wheels.txt -r shell/search-requirements.txt -d .local/devbox-wheels
/usr/bin/python3 -m venv --without-pip .local/venv
/usr/bin/python3 -m pip --python .local/venv/bin/python install --require-hashes --only-binary=:all: \
    --no-index --find-links .local/devbox-wheels --no-deps -r dependencies/devbox-wheels.txt -r shell/search-requirements.txt
# The runner supplies rustup, never its toolchain or compiled targets.
cp /runner-rustup .local/cargo/bin/rustup
for proxy in cargo rustc rustdoc; do ln -s rustup ".local/cargo/bin/$proxy"; done
source scripts/env.sh
channel=$(/usr/bin/python3 -c 'import tomllib; print(tomllib.load(open("rust-toolchain.toml", "rb"))["toolchain"]["channel"])')
rustup toolchain install "$channel" --profile minimal --no-self-update
export RUSTUP_AUTO_INSTALL=0 RUSTUP_TOOLCHAIN="$channel" CARGO_INCREMENTAL=0
bash .github/ci/build-release.sh
/usr/bin/python3 .github/ci/prepare-debs.py devbox
/usr/bin/python3 -B scripts/package_devbox.py "$1" /output/assets
/usr/bin/python3 -B .github/ci/devbox-sources.py /output/assets
cd /output/assets
sha256sum install.sh luma.pyz luma-linux-x86_64.tar.gz luma-sources.tar > SHA256SUMS
chmod 755 .
chmod 644 install.sh luma.pyz luma-linux-x86_64.tar.gz luma-sources.tar SHA256SUMS
