# 在 Devbox 安装 Luma

> **Beta.3 已知问题**　桌面内的 Luma 终端启动时会退出。需要该终端时，请暂留在 Beta.2。若已升级且 `luma status` 显示上一版为 Beta.2，可[回滚](#更新与回滚)后新开会话。回滚保留已有配置。

在运行桌面的 **Devbox** 上安装一次 Luma 桌面、浏览器网关和启动器。个人电脑只需要浏览器和能登录 Devbox 的 SSH 客户端。安装包已包含 noVNC，个人电脑和 Devbox 均无需另装。安装命令不会启动桌面或打开公网端口。

## 一条命令安装

在兼容 Debian 12 的 x86-64 Devbox 上，用自己的普通账号执行。下面的命令需要 `curl`、HTTPS 证书和 GitHub Releases 访问权限。请预留约 1 GB 可用空间。

```sh
curl -fsSL https://github.com/tracyxiong1/luma-desktop/releases/download/v0.1.0-beta.3/install.sh | sh
```

安装脚本会先检查平台和运行库，再下载桌面包和启动器（合计约 172 MiB），核对两者的 SHA-256，最后安装到 `~/.local/share/luma-desktop/devbox`。无需安装 Git、Rust、C++ 编译器、pip 或 Qt 开发工具。安装器保留已有的同名命令。遇到冲突时请先确认 `~/.local/bin/luma` 的用途。

## 缺少系统依赖时

已有[运行依赖](../.github/ci/devbox-runtime.txt)时，安装器不会调用 APT 或 `sudo`。

从 Beta.2 起，在有交互终端的 Devbox 上，在线安装器会列出缺少的包，询问是否更新 APT 索引并安装。按回车或输入 `n` 会取消，输入 `y` 后才会用 `sudo` 调用 `apt-get`。APT 会一并安装这些包所需的依赖。安装器复查通过后，继续用原账号下载和安装 Luma。

请勿用 `sudo` 运行整个安装脚本。没有管理员权限、没有交互终端或使用 `--offline` 时，可将缺包清单交给管理员。离线安装不会调用 APT。

Luma 需要系统 Python 3.11（`/usr/bin/python3`）。如果系统缺少 Python，且 APT 软件源提供的 `python3` 是 3.11，安装器也能一并补装。已有的系统 Python 版本不兼容时，安装器会停止，保留原解释器。

## 启动和连接

在 Devbox 上运行以下命令并保持终端打开。如果 `~/.local/bin` 已在 `PATH` 中，可以直接用 `luma start`。

```sh
~/.local/bin/luma start
```

启动器打印本次会话目录。在另一个终端里查看该目录下的 `remote-url`。**链接含有会话凭据，只能自己使用。** 网关只监听 Devbox 的回环地址。

- 浏览器和桌面在同一台机器上时，直接打开链接。
- 在个人电脑上访问时，先建立 [SSH 端口转发](guide.md#浏览器连接)。例如链接的端口为 `18442` 时，在个人电脑执行下列命令，把 `my-devbox` 换成自己的 SSH 地址。保留这个终端，在浏览器里打开原链接。端口随会话变化，两处 `18442` 都要换成实际值。

```sh
ssh -N -L 127.0.0.1:18442:127.0.0.1:18442 my-devbox
```

关掉标签页后可重连。要结束桌面会话，请在启动桌面的终端按 **Ctrl+C**。

### 选择文件和剪贴板权限

文件和剪贴板传输默认关闭。Beta.3 支持[按方向授权](guide.md#文件与剪贴板传输权限)。下面的命令任选一条，也可以只保留需要的参数。

| 允许的方向 | 启动命令 |
|---|---|
| 从浏览器发送到桌面 | `luma start --file-upload --clipboard-send` |
| 从桌面取回到浏览器 | `luma start --file-download --clipboard-receive` |
| 双向传输 | `luma start --files --clipboard` |

`--files` 同时允许上传和下载，`--clipboard` 同时允许发送和读取。权限会叠加。只允许一个方向时，请省略对应的双向参数。

用 `luma --version` 确认当前桌面版本，用 `luma start --help` 查看已安装启动器的选项。回滚只切换桌面版本。回到 Beta.2 后，即使帮助中仍列出单向参数，也只能用 `--files` 和 `--clipboard` 分别开启双向传输。

### 安装包的功能范围

此安装包使用无头 Wayland 桌面和 VTE 终端，包含内置应用、字体和浏览器网关。暂不附带 XWayland、Fcitx、音频转发或内置浏览器。

预编译版 `luma start` 不提供以下三个选项。需要时，请先按[源码构建和运行](guide.md#构建和运行)准备环境，再从源码目录启动。

- 虚拟双屏可运行 `scripts/run-session.sh --desktop-preview --with-remote --with-virtual-dual-output`，详见[选择显示方式](guide.md#选择显示方式)。
- 要在空闲 30 分钟后断开并提前 2 分钟预警，运行 `./luma desktop --remote-idle-timeout 1800 --remote-idle-warning 120`。两个参数均以秒为单位，详见[空闲自动断开](guide.md#空闲自动断开)。
- [离席自动锁屏](guide.md#控制者离开后自动锁屏)需先配置锁屏器，并在临时会话确认能锁定和解锁。普通重连须在桌面收回控制权后 5 秒内重新取得控制权，超过这个时间需要解锁。

## 更新与回滚

[更新日志](../CHANGELOG.md)按版本记录变化。`Unreleased` 是尚未发布的改动。`-beta.N` 是测试版，`-rc.N` 是候选版，两者都标记为 GitHub **Pre-release**。没有后缀的版本号代表正式版。

已经安装早期预览包的用户可以直接执行上面的一键安装命令升级，无需卸载桌面。

在 [GitHub Releases](https://github.com/tracyxiong1/luma-desktop/releases) 选择目标版本，执行该版本说明中的安装命令。重复安装同一版本不会覆盖回滚记录。新选择在下次启动时生效。已运行的会话继续使用启动时的版本，个人配置保存在安装目录的 `profile` 中。

```sh
~/.local/bin/luma --version
~/.local/bin/luma status
~/.local/bin/luma rollback
```

`status` 显示当前和上一个版本。只有安装过不同版本后才可以回滚。回滚切换程序版本，保留用户文件和配置。

## 离线安装与校验

在线安装时，每个文件单次下载限时 2 小时。连接中断或连续 120 秒低于 1 KiB/s 时，安装器会重新下载当前文件，最多重试 3 次。如果仍然超时，可以先下载完整的安装文件，再按下面的步骤离线安装。

从同一个[发布版本](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-beta.3)下载 `install.sh`、`luma.pyz`、`luma-linux-x86_64.tar.gz` 和 `SHA256SUMS`，放在同一目录。`luma-sources.tar` 只在查看或重建源码时需要。

也可以在空目录中用下面的命令下载这四个文件。将 `<tag>` 替换为发布页上的完整版本号，保留开头的 `v`。

```sh
curl -fLO --retry 3 'https://github.com/tracyxiong1/luma-desktop/releases/download/<tag>/{install.sh,luma.pyz,luma-linux-x86_64.tar.gz,SHA256SUMS}'
```

核对发布说明中的 `SHA256SUMS` 摘要，检查脚本，再执行安装。

```sh
sha256sum SHA256SUMS
sha256sum --check --strict --ignore-missing SHA256SUMS
sh install.sh --offline .
```

维护者可查看[安装包构建和发布步骤](delivery.md#发布-devbox-版本)以及[第三方组件说明](../THIRD_PARTY.md#devbox-preview-assets)。
