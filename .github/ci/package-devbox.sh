#!/usr/bin/env bash
# Build in a throwaway Debian environment. Run the exact assets offline in
# another container with only runtime libraries, without source or a compiler.
set -euo pipefail
cd "$(dirname "$0")/../.."
version=$1
output=$(realpath -m "$2")
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
test -z "$(git status --porcelain)"
mkdir -p "$(dirname "$output")"
mkdir "$output"
docker build -t luma-devbox-runtime -f .github/ci/devbox.Dockerfile .github/ci
cache=()
if [[ ${GITHUB_REF:-} != refs/tags/* && -f .local/qt-wayland/build.json ]]; then
    cache=(-v "$PWD/.local/qt-wayland:/qt:ro")
fi
docker run --rm --user 0:0 --workdir / --env HOME=/root --env GITHUB_SHA \
    -v "$PWD:/source:ro" -v "$output:/output" \
    -v "$(readlink -f "$(command -v rustup)"):/runner-rustup:ro" "${cache[@]}" \
    luma-devbox-runtime bash /source/.github/ci/build-devbox.sh "$version"
docker run --rm --network none --env LIBGL_ALWAYS_SOFTWARE=1 \
    -v "$output/assets:/assets:ro" -v "$PWD/.github/ci/verify-devbox.py:/verify.py:ro" \
    luma-devbox-runtime /usr/bin/python3 -I /verify.py /assets "$version" "$GITHUB_SHA"
(cd "$output/assets" && sha256sum --check --strict SHA256SUMS)
