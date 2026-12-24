# Luma Desktop

**English** · [简体中文](README.zh-CN.md)

Luma is an independent Linux desktop environment. A Wayland compositor built with Rust and Smithay manages windows, while Qt Quick powers the menu bar, Dock, and system apps. Luma takes interaction cues from modern macOS, with a focus on window management, keyboard navigation, and multiple displays.

[Quick start](#quick-start) · [Scroll diagnostics](#scroll-diagnostics) · [Guide](GUIDE.md) · [Architecture](docs/architecture.md) · [Progress](docs/progress/status.md)

![Luma desktop with a translucent menu bar and floating Dock over a coastal wallpaper](docs/images/luma-coast.png)

This [desktop capture](docs/verification/2026-12-21-desktop-preview.md) shows the browser preview below. To try the [blue Tide wallpaper](docs/images/luma-tide.png), open **System Settings → Wallpaper → Tide**. If you have multiple displays, select a display first.

## Quick start

Luma has been tested on an x86_64 veLinux 2 host compatible with Debian 12. Check the [build and display prerequisites](GUIDE.md#构建和运行当前-devbox) first. Run the commands from the repository root. The preview starts an isolated session and leaves your host desktop running.

### Open the desktop in a browser

```bash
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

Keep the terminal open. The launcher prints a session directory. Open the full link from the `remote-url` file in that directory in a browser on the same machine. **The link contains credentials.** Keep it out of public logs and version control.

On a Devbox without a GPU, use `scripts/run-session.sh --direct-desktop` for the [direct preview](GUIDE.md#高清与轻量直连). Its generated link enables HD, a local pointer, and automatic reconnection. On a slow connection, clear the **高清** (HD) checkbox.

To keep your Dock layout and settings between direct sessions, run the same command each time with a private profile directory. Omit the profile for a fresh temporary desktop.

```bash
scripts/run-session.sh --direct-desktop --session-profile "$PWD/.local/desktop-profile"
```

For HD, X11 apps and Chinese input, prepare the extra components once after the setup above. Then run `./luma desktop` for each session.

```bash
scripts/build.sh --release
scripts/bootstrap-xwayland.sh
scripts/bootstrap-compat.sh
./luma desktop
```

To reopen supported apps and local documents on your next login, run `./luma desktop --session-profile .local/desktop-profile --restore-apps --restore-documents` each time. Either option works independently.

Add `--screen-keyboard` for an on-screen keyboard, `--widgets` for the clock and uptime, or `--usage-time` for local usage controls. Tracking starts off in a fresh profile.

On a slower connection, start with `./luma desktop --low-bandwidth`. Turn on **高清** (HD) in the viewer when you need sharper text.

Add `--session-profile .local/desktop-profile` to keep your settings. Use `--clipboard`, `--files` or `--audio` to enable individual browser tools. See the [desktop guide](GUIDE.md#高清与轻量直连) to launch a named bundle.

To connect from another computer, follow the [SSH port forwarding instructions](GUIDE.md#浏览器连接). Press **Ctrl+C** in the launcher terminal to stop the session.

### Run locally

For a local session, run the first two setup commands above and skip the remote components. The default build uses the debug profile. Run `scripts/build.sh` again after changing Rust code.

```bash
scripts/run-session.sh --desktop-preview
```

Each preview starts with a fresh desktop. To keep settings between sessions, replace `--desktop-preview` with `--session-profile "$PWD/.local/desktop-profile"`. To explore the demo windows, replace it with `--with-demo`.

## Things to try

| Task | Action |
| --- | --- |
| Open Notes | Click the notebook with a yellow header in the Dock. |
| Switch windows in one app | Right-click the app in the Dock and select a window. |
| Move or tile a window | Drag the title bar to a screen edge. Press Esc to cancel the preview. |
| Manage windows from the keyboard | Press Alt+Space, select an action with the arrow keys, then press Enter. |
| Preview a file | Select a file in Files and press Space for [Quick Look](files/README.md#快速预览). |
| Find a setting | Press Ctrl+F in System Settings and enter a page name or keyword. |

## Scroll diagnostics

The [scroll harness](harness/README.md) measures stalls in the HD launcher grid and compares Chrome scrolling on Luma and TigerVNC under the same network conditions. Use the following commands to preview each test without starting a desktop.

```bash
./luma bench grid --dry-run
./luma bench pair --dry-run
```

Once the remote components, browsers, and test dependencies are ready, run `scripts/build.sh --release` and omit `--dry-run` to collect measurements. To analyze existing data offline, use `./luma report <run-directory-or-result-file>`.

Each run writes `index.html` and `report.json` under `.local/harness/`. The report separates script execution from the performance diagnosis. A gap above 150 ms between consecutive visual changes raises a warning even when the script succeeds.

## Development and verification

Software regression runs cover M1 through M5 across several builds. The [M5 suite](docs/tasks/m5-software.md) passed 19 checks. [Firefox click latency](docs/verification/2026-12-25-remote-comparison.md) still exceeds the 120 ms target. Physical trackpads and reference GPU hardware still need testing. Screenshots alone cannot establish pixel parity with macOS. See the [milestone status](docs/progress/status.md) and [latest handoff](HANDOFF.md).

Most detailed project documents are in Chinese.

| Resource | Contents |
| --- | --- |
| [Architecture](docs/architecture.md) | Compositor, shell, system apps, and code entry points |
| [Feature catalog](docs/research/03-feature-catalog.md) · [CSV](docs/research/features.csv) | Goals and scope for 72 desktop features |
| [Validation roadmap](docs/research/05-validation-and-roadmap.md) | Milestone criteria, performance, and compatibility tests |
| [Document permissions](docs/tasks/m3-document-recovery.md) | Recovery after signing back in and remaining verification gaps |
| [Full guide](GUIDE.md) | Build options, input methods, remote access, releases, and regression commands |

Write commit messages in English using [Conventional Commits](AGENTS.md#提交信息), for example `fix(shell): prevent menu items from overlapping the clock on narrow screens`.
