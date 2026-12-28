# Luma Desktop

**English** · [简体中文](README.zh-CN.md)

Luma is an independent Linux desktop environment. A Wayland compositor built with Rust and Smithay manages windows, while Qt Quick powers the menu bar, Dock, and system apps. Luma takes interaction cues from modern macOS, with a focus on window management, keyboard navigation, and multiple displays.

[Quick start](#quick-start) · [Guide](GUIDE.md) · [Architecture](docs/architecture.md) · [Scroll diagnostics](#scroll-diagnostics) · [Development and verification](#development-and-verification)

## Quick start

Luma has been tested on an x86_64 veLinux 2 host compatible with Debian 12. Check the [build and display prerequisites](GUIDE.md#构建和运行) first. Run the commands from the repository root. The preview starts an isolated session and leaves your host desktop running.

### Open the desktop in a browser

```bash
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

Keep the terminal open. The launcher prints a session directory. Open the full link from the `remote-url` file in that directory in a browser on the same machine. **The link contains credentials.** Keep it out of public logs and version control.

On a host without a GPU, use `scripts/run-session.sh --direct-desktop` for the [direct preview](GUIDE.md#高清与轻量直连). Its generated link enables HD, a local pointer, and automatic reconnection. On a slow connection, clear the **高清** (HD) checkbox.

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
| Change the wallpaper | Open **System Settings → Wallpaper → Tide**. On multiple displays, select the display first. |

## Scroll diagnostics

The [scroll harness](harness/README.md) measures stalls in the HD launcher grid and compares Chrome scrolling on Luma and TigerVNC under the same network conditions. Use the following commands to preview each test without starting a desktop.

```bash
./luma bench grid --dry-run
./luma bench pair --dry-run
```

Once the remote components, browsers, and test dependencies are ready, run `scripts/build.sh --release` and omit `--dry-run` to collect measurements. To analyze existing data offline, use `./luma report <run-directory-or-result-file>`.

Each run writes `index.html` and `report.json` under `.local/harness/`. The report separates script execution from the performance diagnosis. A gap above 150 ms between consecutive visual changes raises a warning even when the script succeeds.

## Development and verification

This is a developer preview. Firefox remote click latency still needs work. Physical trackpads, reference GPU hardware and long-running sessions need further testing. Use test files and a separate profile.

Most detailed guides are in Chinese.

- [Verification and diagnostics](GUIDE.md#验证与诊断) covers local checks and diagnostic output.
- [Runtime architecture](docs/architecture.md) explains how the compositor, shell, apps and browser communicate.
- [Files](files/README.md) and [System Settings](settings/README.md) describe app controls and limitations.
- [Third-party components](THIRD_PARTY.md) lists dependency sources and license notices.

Write commit messages in English using Conventional Commits, for example `fix(shell): prevent menu items from overlapping the clock on narrow screens`.
