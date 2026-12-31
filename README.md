# Luma Desktop

**English** · [简体中文](README.zh-CN.md)

Luma is a Linux desktop you can run in an isolated session and access from a browser. A Rust compositor built on Smithay manages Wayland windows, input and displays. A Qt Quick shell provides the menu bar, Dock and app launcher.

![Luma desktop with the menu bar and Dock](docs/images/desktop.png)

**Beta** · Tested on x86-64 Linux with a Debian 12 compatible user space. Use a disposable session and test documents. Remote clicks can lag in Firefox. Physical trackpads, GPU performance and long-running sessions still need testing.

## What you can do

- **Organize windows.** Drag a window to a screen edge to tile it, or press **Alt+Space** in a built-in app to open its window menu.
- **Explore the built-in apps.** Press **Space** in Files for a [quick preview](files/README.md#快速预览). Use **Ctrl+F** in System Settings to find a preference.
- **Change the language.** Go to **System Settings → Appearance → Display language** to choose English, Simplified Chinese or the system default. The [browser toolbar](docs/guide.md#界面语言) follows the browser’s language preferences.
- **Reconnect from a browser.** Close the tab and return to the same running desktop. Clipboard, file transfer and audio are opt-in.

## Install on a Devbox

> **Beta.3 limitation**  Luma Terminal closes at launch. If you need the desktop terminal, keep Beta.2 installed. If Beta.2 appears as the previous version in `luma status`, you can [roll back](docs/devbox.md#更新与回滚).

On an x86-64 Debian 12 compatible Devbox, run this once under your own account.
With system Python 3.11 and the [desktop runtime libraries](.github/ci/devbox-runtime.txt)
in place, installation needs neither sudo nor a compiler.
If [packages are missing](docs/devbox.md#缺少系统依赖时), the installer lists them and asks before running APT with sudo.

```sh
curl -fsSL https://github.com/tracyxiong1/luma-desktop/releases/download/v0.1.0-beta.3/install.sh | sh
```

Start with `~/.local/bin/luma start`. Keep the terminal open and use the private
`remote-url` in the printed session directory. For another computer, [forward the port over SSH](docs/guide.md#浏览器连接)
and open the link in a browser. No client app is required.
This [headless package](docs/devbox.md) includes VTE, the built-in apps and
the browser gateway. XWayland, Fcitx and audio forwarding are outside this package.

See the [changelog](CHANGELOG.md) for released and upcoming changes.

## Build from source

For parallel development, use [worktree previews](docs/development.md).
Run `./luma dev setup --bootstrap` once, then `./luma dev start` in each trusted
checkout. Stop each preview with `./luma dev stop`. The full setup follows.

Run these commands from the repository root. Check the [build prerequisites](docs/guide.md#构建依赖) first. Setup downloads pinned dependencies and compiles Qt components. The preview runs alongside your existing desktop.

```sh
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

Keep the terminal open. The launcher prints a session directory. Open the link stored in its `remote-url` file in a browser on the same machine. **The link contains session credentials. Keep it private.** For another machine, use [SSH port forwarding](docs/guide.md#浏览器连接).

Press **Ctrl+C** in the launcher terminal to end the session. Closing the browser leaves it running.

In a source checkout, run `./luma password set`, then `./luma desktop --password` to enable [password access](docs/guide.md#固定访问密码) for that session. Use the Network panel to check live connection quality. Approved viewers can [point and draw](docs/collaboration.md#远程指示和画笔). An [agent can highlight a control](docs/collaboration.md#让-agent-标注画面) while you keep the keyboard and mouse.

## Documentation

| Topic | Guide |
| --- | --- |
| Session profiles, input methods and troubleshooting | [User guide](docs/guide.md) |
| View a running desktop, pass control and work with Codex | [Desktop collaboration](docs/collaboration.md) |
| Manage Agent desktops, delegate browser tasks and install the optional Skill | [Agent desktops](docs/agent-desktop.md) |
| Compositor, shell and remote access | [Architecture](docs/architecture.md) |
| Built-in apps | [Files](files/README.md) · [System Settings](settings/README.md) |
| Measuring scroll stalls | [Scroll diagnostics](harness/README.md) |
| Pull requests, review settings and release checks | [Review and merge](docs/review.md) · [Delivery guide](docs/delivery.md) · [CI suites](docs/ci.md) |

Most detailed guides are in Chinese. For local checks and contributions, see [Contributing](CONTRIBUTING.md). Report sensitive issues through the [private reporting process](SECURITY.md).

## License

Luma's own code, documentation and artwork are available under the [Apache License 2.0](LICENSE) unless otherwise noted. See [third-party notices](THIRD_PARTY.md) and the [artwork and font inventory](docs/assets.md) for separate terms.
