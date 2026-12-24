# Luma Desktop

[English](README.md) · **简体中文**

Luma 是独立的 Linux 桌面环境。它用 Rust 和 Smithay 管理 Wayland 窗口，用 Qt Quick 实现菜单栏、Dock 和系统应用。项目以现代 macOS 为交互参考，重点打磨窗口管理、键盘操作和多屏体验。

[快速启动](#快速启动) · [滚动诊断](#滚动诊断) · [使用与验证手册](GUIDE.md) · [架构](docs/architecture.md) · [开发进度](docs/progress/status.md)

![Luma 远程桌面实拍，海岸壁纸上方是透明菜单栏，底部为悬浮 Dock](docs/images/luma-coast.png)

[上图](docs/verification/2026-12-21-desktop-preview.md)来自下方的浏览器预览命令。要换成[蓝色 Tide 壁纸](docs/images/luma-tide.png)，打开 **System Settings → Wallpaper → Tide**。多屏时先选择要更改的显示器。

## 快速启动

以下命令适用于已验证的 veLinux 2 / Debian 12 兼容 x86_64 开发环境。请先核对[编译工具、图形库和显示依赖](GUIDE.md#构建和运行当前-devbox)。在仓库根目录运行，脚本会启动独立测试会话，保留宿主桌面。

### 在浏览器里体验

```bash
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

启动器会打印会话目录。保持终端运行，在同一台机器的浏览器中打开该目录下 `remote-url` 文件里的完整链接。链接包含认证凭据，请勿贴到公开日志或提交到仓库。

在没有 GPU 的 Devbox 上体验[高清直连](GUIDE.md#高清与轻量直连)时，用 `scripts/run-session.sh --direct-desktop` 启动。生成的链接默认启用高清、本地箭头和自动重连。带宽有限时可取消勾选 **高清**。

要在直连桌面重启后保留 Dock 布局和设置，每次用同一个私有配置目录启动。省略配置目录即可打开临时桌面。

```bash
scripts/run-session.sh --direct-desktop --session-profile "$PWD/.local/desktop-profile"
```

需要高清直连、X11 应用和中文输入时，完成上面的环境准备后，再执行一次下列前三条命令。以后只需运行 `./luma desktop`。

```bash
scripts/build.sh --release
scripts/bootstrap-xwayland.sh
scripts/bootstrap-compat.sh
./luma desktop
```

希望重登后继续上次的工作，可每次运行 `./luma desktop --session-profile .local/desktop-profile --restore-apps --restore-documents`。应用和文档恢复可以分别开启。

按需添加 `--screen-keyboard` 显示屏幕键盘按钮，`--widgets` 显示时钟和开机时长，`--usage-time` 提供本地使用时间设置。新配置默认不记录使用时间。

带宽有限时用 `./luma desktop --low-bandwidth` 启动。需要看清小字时，可在浏览器工具栏勾选 **高清**。

追加 `--session-profile .local/desktop-profile` 可保留设置。剪贴板、文件传输和声音分别用 `--clipboard`、`--files`、`--audio` 按需开启。也可以[启动指定安装包](GUIDE.md#高清与轻量直连)。

从另一台电脑访问时，按[浏览器连接说明](GUIDE.md#浏览器连接)建立 SSH 端口转发。结束体验时，在启动终端按 **Ctrl+C**。

### 只运行本地测试会话

完成上面的依赖准备和构建后，可跳过远程组件，直接运行以下命令。默认构建使用 debug 配置，修改 Rust 代码后需重新执行 `scripts/build.sh`。

```bash
scripts/run-session.sh --desktop-preview
```

预览会话每次从新桌面开始。要跨会话保留设置，把 `--desktop-preview` 换成 `--session-profile "$PWD/.local/desktop-profile"`。要测试示例窗口，把 `--desktop-preview` 换成 `--with-demo`。

## 试试这些操作

| 想做什么 | 操作 |
| --- | --- |
| 打开备忘录 | 点击 Dock 中黄色页眉的笔记本图标 |
| 切换同一应用的多个窗口 | 右键点击 Dock 中的应用，选择目标窗口 |
| 移动或平铺窗口 | 拖动标题栏到屏幕侧边，按 Esc 取消预览 |
| 用键盘管理窗口 | 按 Alt+Space 打开窗口菜单，方向键选择，Enter 执行 |
| 预览文件 | 在 Files 中选中文件，按空格键打开[快速预览](files/README.md#快速预览) |
| 找到系统设置 | 在 System Settings 中按 Ctrl+F，输入页面名称或关键词 |

## 滚动诊断

[滚动诊断工具](harness/README.zh-CN.md)可以测量高清启动器的滚动停顿，也可以在相同网络条件下对照 Luma 和 TigerVNC 中的 Chrome。先预览命令，这两行不会启动桌面。

```bash
./luma bench grid --dry-run
./luma bench pair --dry-run
```

准备好远程组件、浏览器和测试依赖后，执行 `scripts/build.sh --release`，去掉 `--dry-run` 即可采集。已有数据可用 `./luma report <运行目录或结果文件>` 离线分析。

每轮在 `.local/harness/` 下生成 `index.html` 和 `report.json`。报告分别展示脚本执行结果和性能诊断。即使脚本运行成功，连续画面变化间隔超过 150 毫秒也会触发提示。

## 开发与验证

M1 至 M5 已有不同版本的软件回归记录。[M5 整包检查](docs/tasks/m5-software.md)通过 19 项，[Firefox 远程点击延迟](docs/verification/2026-12-25-remote-comparison.md)仍超过 120 毫秒目标。实体触控板和参考 GPU 仍需实测，当前截图也不能证明与 macOS 逐像素一致。具体进度见[阶段状态](docs/progress/status.md)和[最近交接记录](HANDOFF.md)。

| 入口 | 内容 |
| --- | --- |
| [运行时架构](docs/architecture.md) | 合成器、Shell、系统应用与代码入口 |
| [功能清单](docs/research/03-feature-catalog.md) · [CSV](docs/research/features.csv) | 72 项桌面功能的目标与范围 |
| [验证路线](docs/research/05-validation-and-roadmap.md) | 阶段门槛、性能与兼容性验证 |
| [文档授权恢复](docs/tasks/m3-document-recovery.md) | 重登后的授权选择与待验证边界 |
| [完整手册](GUIDE.md) | 构建参数、输入法、远程访问、发布与回归命令 |

提交遵循 [Conventional Commits 约定](AGENTS.md#提交信息)，例如 `fix(shell): prevent menu items from overlapping the clock on narrow screens`。
