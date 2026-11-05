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

