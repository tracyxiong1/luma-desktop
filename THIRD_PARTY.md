# Third-party sources

## Current defaults

Use the selectors and locks in the source revision being built. The notes below
also describe older builds retained for comparison. A patch on disk does not
establish that it is applied. Check a bundle's manifest for optional components.

| Component | Default and build inputs |
| --- | --- |
| Compositor | [Smithay](dependencies/smithay/source.json), [winit](dependencies/winit/source.json) and [Smithay Client Toolkit](dependencies/smithay-client-toolkit/source.json) use the ordered patches in their locks. Other Rust versions are in [Cargo.lock](Cargo.lock). |
| Qt | [QtBase](dependencies/qt-wayland/source.json) supplies the locally built libraries and plugin. [PySide6 Essentials](shell/requirements.txt) supplies the stock runtime. Selection depends on the client. |
| Terminal | [VTE](dependencies/terminal-runtime.txt) from Debian [libvte-2.91-0 and related packages](dependencies/terminal-vte-packages.txt). |
| Portal | [xdg-desktop-portal](dependencies/portal/default-version) from [upstream sources with a private GLib build](dependencies/portal/modern-source.json). |
| Screen reader | [Debian Orca](dependencies/orca/default-runtime.txt) and [Speech Dispatcher](dependencies/orca-packages.txt) from the unmodified packages. |
| Input method | [Debian Backports Fcitx](dependencies/ime-runtime.txt) with [pinned packages](dependencies/ime-backports-packages.txt) and [host components](dependencies/ime-host-packages.tsv). |
| Browser preview | [Debian remote packages](dependencies/remote-packages.txt) and [noVNC assets](dependencies/novnc-assets.json). New builds use system browsers. |
| Fonts and artwork | See the [asset inventory](docs/assets.md) and [font source lock](dependencies/fonts/source.json). |

This source inventory does not cover every file in a binary distribution.
Before distributing a bundle, verify the actual contents, notices, source
availability and rebuilding instructions for that version.

## Source patches and protocols

The repository includes patch files for current and older builds. The table
identifies the terms of the upstream sources represented in those patches.
Consult each file's notices for exceptions and the corresponding lock for
the version and patch order.

| Source | License texts |
| --- | --- |
| [Smithay](dependencies/smithay/) and [Smithay Client Toolkit](dependencies/smithay-client-toolkit/) | [Smithay MIT](licenses/Smithay-MIT.txt) and [Toolkit MIT](licenses/Smithay-Client-Toolkit-MIT.txt) |
| [winit](dependencies/winit/) | [Apache-2.0](LICENSE) |
| [Qt Wayland](dependencies/qt-wayland/) | Qt library sources include [LGPL 3.0](licenses/LGPL-3.0-only.txt), [GPL 2.0](licenses/GPL-2.0.txt) and [GPL 3.0](licenses/GPL-3.0-only.txt) options. The platform plugin's CMake file uses [BSD-3-Clause](licenses/Qt-BSD-3-Clause.txt). |
| [GTK 3](dependencies/gtk3/) and [xdg-desktop-portal](dependencies/portal/) | [Library GPL 2.0](licenses/Gtk-COPYING) or later, with individual file notices |
| [Fcitx 5](dependencies/fcitx5/), [Fcitx GTK 4](dependencies/fcitx-gtk4/) and [Orca](dependencies/orca/) | [LGPL 2.1](licenses/Qt-AppMenu-LGPL-2.1.txt) or later |
| [Foot](dependencies/terminal/) | [MIT](licenses/Foot-MIT.txt) |
| [x11vnc](dependencies/remote-exporter/patches/) | [GPL 2.0](licenses/GPL-2.0.txt) |

Luma's [shell input protocol](protocols/luma-shell-input-v1.xml) carries its
own [MIT notice](licenses/Luma-Shell-Input-MIT.txt).

### Retired browser integrations

Earlier commits contain diffs against Chromium and noVNC. Current builds use
system browsers and the distribution's unmodified noVNC package. Neither
historical patch set is part of the current source archive.

- The Chromium clipboard experiments touched Blink's `clipboard_commands.cc`
  and `clipboard_commands_test.cc`. The [upstream BSD notices](licenses/Chromium-Blink-BSD.txt)
  cover the original source and tests. The Chromium revisions were
  `4744b886309d987d292e43232776d2206cccb13d` (151) and
  `03768130ff041b65ae5b9ec12e4f1902756ffb44` (158).
  The remaining [runtime lock](dependencies/chromium/runtime-lock.json) is
  used when verifying previously built bundles.
- The noVNC initial update hook changed `core/rfb.js` in version 1.3.0.
  Copyright (C) 2020 The noVNC Authors. See the [Mozilla Public License 2.0](licenses/MPL-2.0.txt).
  The current implementation lives in [Luma's viewer](remote/viewer.js).

## Source and compatibility notes

The historical Orca compatibility runtime applies the patch in `dependencies/orca`
to the extracted Debian Orca `43.1-1` package. The patched Orca source retains
its LGPL-2.1-or-later notice. The package copyright file is available under
`usr/share/doc/orca/copyright` in the supplied runtime.
[Debian package and source](https://packages.debian.org/bookworm/orca)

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

The built-in locker uses the staging `ext-session-lock-v1` XML and the file chooser
uses the `xdg-foreign-unstable-v2` XML distributed by `wayland-protocols 0.32.13`.
The copies in `protocols/` retain their upstream MIT notices.
[Background effects](protocols/ext-background-effect-v1.xml) include the
copyright and permission notice in the XML. [KDE appmenu](protocols/kde-appmenu.xml)
declares LGPL-2.1-or-later. See the [license text](licenses/Qt-AppMenu-LGPL-2.1.txt).

The application catalog uses pypinyin 0.55.0 for offline Mandarin search.
The unmodified wheel is pinned by version and SHA-256 in
`shell/search-requirements.txt` and retains its bundled MIT notice and data.
[Source and distribution](https://pypi.org/project/pypinyin/0.55.0/).

Luma builds **Qt 6.11.3** Gui, Wayland Client and the xdg-shell integration
plugin from the official QtBase source archive. The SDK archive supplies
matching headers, CMake helpers and build tools. Core, DBus and the remaining
Qt modules come from the pinned PySide wheel. `scripts/bootstrap-qt-wayland.sh`
contains the download URLs. `dependencies/qt-wayland-sources.sha256` locks the
archives. The source SHA-256
and SDK SHA-1 were also checked against Qt's published sidecars before locking.

`dependencies/qt-wayland/0001-order-native-keys-before-ime.patch` changes native
key delivery and completed pointer button frames so queued input keeps its order
with synchronous IME edits. The patch is based on QtBase tag `v6.11.3`, file
`src/plugins/platforms/wayland/qwaylandinputdevice.cpp`. Upstream:
https://github.com/qt/qtbase/tree/v6.11.3/src/plugins/platforms/wayland .
`0002-order-text-input-focus-activation.patch` changes `qwaylanddisplay.cpp` and
`qwaylandtextinputv3.cpp`: publish keyboard focus before subsequent native keys,
wait for a matching Qt focus before enabling text input, and avoid enabling an
already enabled surface twice. Both patches are included in the build manifest.
Qt's source SPDX notices are retained. The complete source LICENSES directory
is copied beside the local libraries. The archive, source lock and ordered
patches allow the source to be reconstructed. Rebuilding or upgrading this
private-API component requires the input and application regression checks.

The active patch set is listed in [the Qt source lock](dependencies/qt-wayland/source.json).
Historical builds retain `0012-release-gil-during-native-notify.patch` for
reproduction. Builds with the v5 manifest use Luma's [notification helper](shell/gui_notify.cpp)
and its separate ABI check. The helper calls the public Qt Gui event API and
is loaded only by Luma clients using input receipts.

The module build uses Qt's original source list, protocol generation, private
headers and symbol version script, with the small wrapper in
`dependencies/qt-wayland/`. The launcher checks build-input and wheel hashes and
selects the library only for its owned Qt processes. This does not patch host
Qt, Fcitx, or independently installed third-party Qt applications.

Native libraries are extracted from the host's configured Debian-compatible
package repositories. Their copyright files remain under the local sysroot's
`usr/share/doc`; package versions and hashes are recorded during bootstrap.
No downloaded dependencies or host user data are committed to this repository.

The popup-grab and X11 integration follows Smithay's Anvil example at the same
`v0.7.0` tag, with Luma's focus policy, private authenticated session launcher,
clipboard scope and lifecycle handling. The Smithay MIT notice also covers that
reference implementation.

Smithay remains version `0.7.0` / commit
`a166cf4c94b5aedc332a65aa1dd753e8148829c3`, with a small Luma XWM patch in
`dependencies/smithay/0001-x11-modal-state.patch`. It reads the initial modal hint
at map request, exposes a modal setter/request callback, and handles EWMH modal
add/remove/toggle messages. `0002-keyboard-focus-cleared.patch` also delivers
the missing `SeatHandler::focus_changed(None)` callback when keyboard focus is
cleared, keeping activation and clipboard focus in sync after the last window
is minimized or the background is clicked. Upstream keyboard source:
https://github.com/Smithay/smithay/blob/v0.7.0/src/input/keyboard/mod.rs .
`0003-x11-iconify-lifecycle.patch` adds managed client/frame iconification,
ignores WM-originated unmap events while retaining client withdrawal, handles
MapWindow deiconification, and keeps remapped clients unique in the root lists.
`0004-x11-layout-state.patch` reads initial maximize/fullscreen states and exposes
independent horizontal/vertical state requests and setters, including EWMH
add/remove/toggle in either atom slot. Override-redirect clients remain unmanaged.
`dependencies/smithay/source.json` pins the official
crate archive and patch SHA-256 values. The archive checksum is the same one previously
locked by Cargo. Upstream source:
https://github.com/Smithay/smithay/tree/v0.7.0/src/xwayland/xwm .

`scripts/bootstrap-smithay.py` verifies and extracts that source into the ignored
`.local/smithay-patched` directory; Cargo's patch table selects it. The original
MIT notice stays in the source and in `licenses/Smithay-MIT.txt`. No Cargo cache
or host installation is edited. Preparation verifies the complete file tree and
refuses to overwrite local changes. Build and bootstrap scripts prepare it
before Cargo; standalone Cargo commands require this preparation first.

Nested Wayland scrolling uses the pinned Smithay Client Toolkit 0.19.2,
Winit 0.30.13, and Smithay 0.7.0. Their locked patches carry per-axis scroll
metadata from the host pointer to the Luma input backend. The toolkit source
is prepared under `.local/smithay-client-toolkit-patched` with its upstream
MIT notice in `LICENSE.txt`. The original archive and patch hashes are in
`dependencies/smithay-client-toolkit/source.json`.

`0009-forwarded-key-state.patch` adds read-only accessors for keys already
forwarded to a keyboard target/grab and the pointer's held buttons. Luma uses
them to drain both seat bookkeeping sets after withdrawing remote input focus;
the accessors do not change normal event dispatch. The patch is checksum-locked
in the same Smithay manifest and retains the upstream MIT notice.

`0011-x11-window-instance-lifecycle.patch` adds an exact `X11Surface` instance
comparison that remains usable for destruction callbacks without changing
existing `PartialEq` semantics. Pending X11/Wayland serial associations retain
the original surface and serial, reject replacement objects reusing its XID,
and retire on client withdrawal, destruction or a newer serial for that same
instance. WM iconification retains its existing association. The patch includes
server-free lifetime tests and is checksum-locked in the Smithay manifest; it
does not add the separate post-XRes XWM ordering barrier. The upstream MIT notice
also covers these XWM and xwayland-shell changes.

The software XWayland build uses the unmodified X.Org release archives
`xwayland-24.1.14` and `xorgproto-2024.1`. Their SHA-256 hashes are in
`dependencies/xwayland-sources.sha256`; download URLs and build options are in
`scripts/bootstrap-xwayland.sh`. Source license notices remain in the extracted
archives. XWayland upstream: https://gitlab.freedesktop.org/xorg/xserver .
For GLX the private X server loads a software rasterizer built from the
unmodified Mesa 22.3.6 source archive (Debian original tarball, checksum in
the same manifest). The server uses softpipe without LLVM. Direct-rendering
clients keep their own drivers. Glamor, DRM and DRI3 remain disabled.
The [Mesa licenses](https://docs.mesa3d.org/license.html) and source notices
are also available in the extracted source tree.

The default XIM frontend for sessions using the private Backports runtime is
[part of Luma](ime/xim.cpp). It links to Fcitx 5, xcb-imdkit, XCB and
xkbcommon using the [pinned development packages](dependencies/fcitx5/xim-build-packages.txt).
The build stores the frontend separately from the unmodified Debian runtime.

For external Qt 5 Wayland applications the Backports session supplies a
[Luma text-input-v3 client](ime/qt5_input.cpp). It is built against unmodified
[Debian Qt 5 and Wayland packages](dependencies/fcitx5/qt5-build-packages.txt).
The [build](scripts/build-fcitx-qt5.sh) uses wayland-scanner and the packaged
[text-input-unstable-v3 protocol](licenses/Wayland-text-input-v3.txt).
Applications supply their own Qt libraries.
The Debian Fcitx Qt plugin in the [compatibility packages](dependencies/compat-packages.txt)
remains available for XCB and stock sessions.

Early native IME validation used the host's unmodified Fcitx 5.0.21, Chinese Addons
5.0.16 and libime 1.0.16 packages. Exact Debian package versions are checked
against `dependencies/ime-host-packages.tsv`; upstream copyright and license
files remain in `/usr/share/doc` for those installed packages. No input method
binary, dictionary or personal user data is redistributed here. Each test uses
its own XDG directories and D-Bus session. The compositor's protocol delegation
uses Smithay v0.7.0 with Luma's permission, popup placement and lifecycle policy.

Earlier terminal builds used Foot 1.13.1 with Debian's `1.13.1-2+deb12u1` patch series
and a Luma patch for text-input-v3 delivery within the active IME interval.
`dependencies/terminal/` pins the Debian source archives and build packages by
SHA-256. The build copies Foot's MIT license to `.local/terminal-ime/LICENSE`.
The original Debian runtime packages remain in the user-local terminal profile.
[Debian source](https://sources.debian.org/src/foot/1.13.1-2%2Bdeb12u1/) ·
[Foot upstream](https://codeberg.org/dnkl/foot)

The M0 browser reference extracts unmodified Debian x11vnc 0.9.16-9,
LibVNCServer/Client 0.9.14+dfsg-1+deb12u2, noVNC 1:1.3.0-1 and websockify
0.10.0+dfsg1-4+b1 packages under `.local/remote`. Exact versions and SHA-256
hashes are in `dependencies/remote-packages.*`; notices remain in the packages'
`usr/share/doc` directories. No third-party binaries or JavaScript bundles are
committed. Upstream projects: https://github.com/LibVNC/x11vnc ,
https://github.com/LibVNC/libvncserver , https://github.com/novnc/noVNC and
https://github.com/novnc/websockify .

Hosted desktop tests extract Debian Bookworm's [libjpeg62-turbo](https://packages.debian.org/bookworm/libjpeg62-turbo)
1:2.1.5-2 next to LibVNCServer. The [CI lock](dependencies/ci-desktop-packages.sha256)
pins the unmodified archive. Its IJG, BSD and zlib notices remain in
`usr/share/doc/libjpeg62-turbo/copyright` within the extracted package.

`remote/viewer.js` subclasses the pinned noVNC RFB class to negotiate lossless
encodings and clear pending mouse/key state on focus loss. It uses private
noVNC 1.3 members, so a version upgrade requires actual browser regression
checks. `remote/gateway.py` subclasses websockify's request handler to add
loopback authentication, origin checks and single-viewer input ownership.
Playwright and Pillow are verification-only wheel dependencies with exact
versions in `dependencies/remote-test-requirements.txt`; their original notices
remain in the project virtual environment. Browser tests use the existing host
Chromium with a new profile and retain the Chromium sandbox.

The full desktop checks run the distribution packages for
[Mousepad](https://docs.xfce.org/apps/mousepad/start) and
[FeatherPad](https://github.com/tsujan/FeatherPad). They also install the
[Microsoft Visual Studio Code](https://code.visualstudio.com/) Linux amd64
package on the ephemeral runner. The [workflow](.github/workflows/ci.yml)
pins its version and SHA-256 digest, declines the optional apt source and
Copilot command, and checks the Electron sandbox helper before launch.
The Microsoft binary is subject to the [Visual Studio Code license](https://code.visualstudio.com/license).
These editors are used only for verification and are not included in Luma releases.

Offline encoding measurements extract FFmpeg `7:5.1.9-0+deb12u1`, x264
`2:0.164.3095+gitbaee400-3`, libvpx `1.12.0-1+deb12u5` and their missing runtime
packages under `.local/video`. `dependencies/video-packages.txt` and
`video-packages.sha256` pin all downloaded packages; their copyright notices
remain under `usr/share/doc`. The binary is invoked by absolute path with a
private library search path, without replacing host FFmpeg or installing host
packages. The benchmark records binary hashes and browser version. FFmpeg's
upstream encoder documentation for this release is at
https://github.com/FFmpeg/FFmpeg/blob/n5.1.9/doc/encoders.texi .
The Debian build enables GPL components; no media binaries are committed.

The legacy desktop portal frontend built from Debian 12's xdg-desktop-portal
`1.16.0-2` source package. The [source lock](dependencies/portal/frontend-source.json)
identifies the upstream archive, Debian changes, build dependencies, and Luma's
Screenshot, OpenURI, OpenFile, OpenDirectory, and request lifetime patches. The current `scripts/portal_frontend.py` selects the version listed above by default. Package copyright notices and LGPL
license references are retained in the Debian runtime tree beside the patched
binary's release directory. [Debian source package](https://packages.debian.org/source/bookworm/xdg-desktop-portal)

The optional ScreenCast transport uses programs, modules, and development
headers from Debian 12's PipeWire `0.3.65-3+deb12u1`. Their archive hashes are
pinned in [the PipeWire package lock](dependencies/screencast/pipewire-debs.sha256).
The transport uses the matching `libpipewire-0.3.so.0` from the portal runtime.
The development build extracts selected files into `.local`. [Debian source and copyright links](https://packages.debian.org/bookworm/pipewire-bin)

`protocols/gtk-shell.xml` is copied unchanged from GTK tag `3.24.38`,
[`gdk/wayland/protocol/gtk-shell.xml`](https://github.com/GNOME/gtk/blob/3.24.38/gdk/wayland/protocol/gtk-shell.xml).
The upstream [`COPYING`](https://github.com/GNOME/gtk/blob/3.24.38/COPYING)
is retained as `licenses/Gtk-COPYING`; both files are pinned in
`dependencies/gtk-shell-sources.sha256`. Rust server bindings are generated at
build time with the already locked wayland-scanner version. Luma advertises
version 4, supplies modal hints and configure metadata, and advertises no
global-menu capabilities. Startup tokens, menu integration and titlebar gesture
handling are separate, unfinished features. The GTK client implementation used
to check event ordering is the same tag's
[`gdk/wayland/gdkwindow-wayland.c`](https://github.com/GNOME/gtk/blob/3.24.38/gdk/wayland/gdkwindow-wayland.c).

Current sessions use the distribution GTK3 libraries. Earlier builds compiled GTK and GDK from GTK 3.24.38 with
Debian's `3.24.38-2~deb12u3` patches and Luma's transient-parent, symbolic
icon cache, Wayland input context, and X11 clipboard lifetime fixes.
The [GTK3 build inputs](dependencies/gtk3/) retain the source and build-dependency
SHA-256 locks and patches for those versions. The historical build scripts kept
GTK's LGPL license beside the built libraries.
[Debian source manifest](https://deb.debian.org/debian/pool/main/g/gtk+3.0/gtk+3.0_3.24.38-2~deb12u3.dsc)

GTK3 patch `0005-preserve-wayland-transient-parent-inheritance.patch` separates a disappearing parent surface from explicit parent removal. The historical runtime used GTK and GDK as a pair.

Smithay 第十二份补丁 `0012-xwm-post-proof-lifecycle-fence.patch` 在专用 XWM reader 上增加真实 round-trip、事件排空与原 FIFO typed marker，提供有界异步 lifecycle fence、原期限/取消和 tracking health。渲染线程入队不等待 X11 reply；外部 ClientMessage 仅唤醒，不提供完成身份。固定 reader/waker 与关闭顺序、未知生命周期错误失效分别有局部/隔离服务器检查。正常关闭窗口后，已处理清理请求的限定异步 BadWindow 诊断不使整个 source 失效；实际 lifecycle prepare/handle 错误及其他异步错误仍使其失效。同一客户端复用 XID 时，元数据的归属由下述第十三份补丁继续处理。

Smithay 第十三份补丁 `0013-xwm-metadata-window-birth.patch` 为原 Create/Map/metadata Property 与 serial 事件携带 reader 出生身份。元数据查询完成后先排空连接中已积压的生命周期事件，保留最多 4096 个原始 envelope，再交付单个 prepared payload；main 按原身份拒绝已退役或未关联的结果。只以服务器真实 Create/Destroy 更新出生表，带 synthetic 标记的同类包不得创建或撤销身份；真实 withdrawal 的 Unmap 路径保持原处理。出生表上限 16384，溢出使 source 失效并关闭；只有已观察到原退役的 BadWindow 不使整个追踪永久失效，未知失败仍拒绝归属授权。

Smithay 补丁 `0028-xdg-output-logical-geometry.patch` 让 `Space::output_geometry` 与 `xdg-output` 共用逻辑尺寸计算。对输出应用旋转和分数缩放后，整数逻辑边界包含最后一个部分覆盖的像素。`xdg-output` 在首次绑定和更新时都基于该逻辑尺寸换算客户端坐标。

Smithay 补丁 `0029-winit-touch-coordinates-and-cancel.patch` 用窗口高度归一化 Winit 触点纵坐标。触摸序列的取消会清理已经提交帧的活跃触点，正常释放的槽位在发送末帧后移除。

Smithay 补丁 `0046-draw-requested-x11-window-captions.patch` 为在映射时通过 Motif hints 请求标题栏的普通 X11 窗口扩展 XWM 的现有外框。外框保留客户区尺寸，绘制标题及窗口按钮，并发布实际的 `_NET_FRAME_EXTENTS`。全屏时客户区占满外框。

Smithay 补丁 `0047-rasterize-x11-caption-text.patch` 让 Luma 提供 X11 标题文字位图。合成器链接宿主的 Pango、Cairo 和 Fontconfig，在私有字体映射中加载会话的锁定字体。Debian 发布包声明所需运行库。

Smithay 补丁 `0048-refresh-live-x11-window-captions.patch` 允许已有 X11 外框更新标题栏和可用按钮。Luma 按新装饰重新配置同一外框，并保留浮动还原所用的客户区尺寸。

Smithay 补丁 `0049-serve-xdnd-uris-to-the-hovered-window.patch` 支持读取 URI 来决定是否接受拖放的 X11 客户端。释放前的 `text/uri-list` 转换绑定实际命中的目标窗口。

## Devbox preview assets

The [Devbox packager](scripts/package_devbox.py) combines the headless
compositor and capture adapter with the Qt and Wayland build, the [pinned
Python wheels](dependencies/devbox-wheels.txt), [pypinyin](shell/search-requirements.txt),
the font profile, VTE and its [GTK bindings](dependencies/devbox-compat.txt),
the portal Python bindings, PDF preview runtime, noVNC, websockify,
LibVNCServer and libjpeg-turbo. Package notices are retained in the installed
runtime, including Debian `usr/share/doc` directories and Python distribution
metadata. The [host libraries](.github/ci/devbox-runtime.txt) come from the
target system.

The release's separate `luma-sources.tar` contains the exact Git tree with
the build scripts and patches, Rust crate archives matched to `Cargo.lock`,
and [Qt, PySide and Debian source archives](dependencies/devbox-sources.sha256).
See the [source collector](.github/ci/devbox-sources.py) and [rebuild
instructions](docs/delivery.md#发布-devbox-预览版). To test a modified dependency,
use a separate checkout, update its sources and corresponding pins and build
a new test package. Each installed version is checked against its own manifest.
