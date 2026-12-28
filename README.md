# Luma Desktop

**English** · [简体中文](README.zh-CN.md)

Luma is a Linux desktop you can run in an isolated session and access from a browser. A Rust compositor built on Smithay manages Wayland windows, input and displays. A Qt Quick shell provides the menu bar, Dock and app launcher.

![Luma desktop with the menu bar and Dock](docs/images/desktop.png)

**Developer preview** · Tested on x86-64 Linux with a Debian 12 compatible user space. Use a disposable session and test documents. Physical trackpads, GPU performance and long-running sessions still need testing.

## What you can do

- **Organize windows.** Drag a window to a screen edge to tile it, or press Alt+Space to manage it from the keyboard.
- **Browse files.** Press Space in Files for a [quick preview](files/README.md#快速预览). Open System Settings and press Ctrl+F to find a preference.
- **Reconnect from a browser.** Close the tab and return to the same running desktop. Clipboard, file transfer and audio are opt-in.

## Quick start

Run these commands from the repository root. Check the [build prerequisites](docs/guide.md#构建依赖) first. Setup downloads pinned dependencies and compiles Qt components. The preview runs alongside your existing desktop.

```sh
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

Keep the terminal open. The launcher prints a session directory. Open the link stored in its `remote-url` file in a browser on the same machine. **The link contains session credentials. Keep it private.** For another machine, use [SSH port forwarding](docs/guide.md#浏览器连接).

Press **Ctrl+C** in the launcher terminal to end the session. Closing the browser leaves it running.

For a local preview without browser access, run only the first two setup commands, then run the following command.

```sh
scripts/run-session.sh --desktop-preview
```

## Documentation

| Topic | Guide |
| --- | --- |
| Session profiles, input methods and troubleshooting | [User guide](docs/guide.md) |
| Compositor, shell and remote access | [Architecture](docs/architecture.md) |
| Built-in apps | [Files](files/README.md) · [System Settings](settings/README.md) |
| Measuring scroll stalls | [Scroll diagnostics](harness/README.md) |

Most detailed guides are in Chinese. For local checks and contributions, see [Contributing](CONTRIBUTING.md). Report sensitive issues through the [private reporting process](SECURITY.md).

## License

Luma's own source code is available under the [Apache License 2.0](LICENSE) unless otherwise noted. See [third-party notices](THIRD_PARTY.md) and the [artwork and font inventory](docs/assets.md) for separate terms.
