# Third-party sources

The initial Rust compositor is adapted from Smithay's Smallvil example, tag
`v0.7.0`, commit `a166cf4c94b5aedc332a65aa1dd753e8148829c3`:
https://github.com/Smithay/smithay/tree/v0.7.0/smallvil

Its MIT notice is retained in `licenses/Smithay-MIT.txt`. Luma changes to these
files include the independent session, window policy, control state and runtime
verification as documented in Git history. Upstream examples are not evidence
that Luma passes the feature acceptance criteria.

Rust dependencies are fixed by `Cargo.lock`. Qt for Python / PySide6 Essentials
and Shiboken are downloaded as unmodified wheels into the local environment;
their bundled notices remain with the distributions. Qt licensing information:
https://doc.qt.io/qtforpython-6/licenses.html

Native libraries are extracted from the host's configured Debian-compatible
package repositories. Their copyright files remain under the local sysroot's
`usr/share/doc`; package versions and hashes are recorded during bootstrap.
No downloaded dependencies or host user data are committed to this repository.

The popup-grab and X11 integration follows Smithay's Anvil example at the same
`v0.7.0` tag, with Luma's focus policy, private authenticated session launcher,
clipboard scope and lifecycle handling. The Smithay MIT notice also covers that
reference implementation.

The software XWayland build uses the unmodified X.Org release archives
`xwayland-24.1.14` and `xorgproto-2024.1`. Their SHA-256 hashes are in
`dependencies/xwayland-sources.sha256`; download URLs and build options are in
`scripts/bootstrap-xwayland.sh`. Source license notices remain in the extracted
archives. XWayland upstream: https://gitlab.freedesktop.org/xorg/xserver .
This validation build disables glamor, GLX and DRI3 and is not a GPU acceptance
result or a finished distribution package.

Native IME validation uses the host's unmodified Fcitx 5.0.21, Chinese Addons
5.0.16 and libime 1.0.16 packages. Exact Debian package versions are checked
against `dependencies/ime-host-packages.tsv`; upstream copyright and license
files remain in `/usr/share/doc` for those installed packages. No input method
binary, dictionary or personal user data is redistributed here. Each test uses
its own XDG directories and D-Bus session. The compositor's protocol delegation
uses Smithay v0.7.0 with Luma's permission, popup placement and lifecycle policy.
