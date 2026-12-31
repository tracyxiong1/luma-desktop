# Luma Desktop

[English](README.md) · **简体中文**

Luma 是一套可以通过浏览器访问的 Linux 桌面环境。它在独立会话中运行，用 Rust 和 Smithay 管理 Wayland 窗口、输入和显示，用 Qt Quick 实现菜单栏、Dock 和应用启动器。

![Luma 桌面的菜单栏与 Dock](docs/images/desktop.png)

**Beta 测试版** · 已在兼容 Debian 12 的 x86-64 Linux 环境中测试。建议先用临时会话和测试文件体验。使用 Firefox 远程访问时，点击可能有延迟。实体触控板、GPU 性能和长时间运行的稳定性仍需验证。

## 桌面功能

- 将窗口拖到屏幕边缘即可平铺。在内置应用中按 **Alt+Space** 可以打开窗口菜单。
- 在文件管理器中选中文件，按空格键即可[快速预览](files/README.md#快速预览)。在系统设置中按 **Ctrl+F** 可查找设置项。
- 在 **系统设置 → 外观 → 界面语言** 选择简体中文、English 或跟随系统。[浏览器工具栏](docs/guide.md#界面语言)的语言可以单独指定。
- 关闭浏览器标签页后，重新连接即可回到原来的桌面。剪贴板、文件传输和音频均可按需开启。

## 在 Devbox 一键安装

> **Beta.3 已知问题**　桌面内的 Luma 终端启动时会退出。如果依赖该终端，请继续使用 Beta.2。上一版是 Beta.2 时，也可以[回滚](docs/devbox.md#更新与回滚)。

在 x86-64、Debian 12 兼容的 Devbox 上，用自己的普通账号执行一次。已有系统 Python 3.11 和[桌面运行库](.github/ci/devbox-runtime.txt)时，无需 sudo 或编译工具。如果[缺少系统依赖](docs/devbox.md#缺少系统依赖时)，安装器会列出缺少的包，等你确认后用 APT 补装。

```sh
curl -fsSL https://github.com/tracyxiong1/luma-desktop/releases/download/v0.1.0-beta.3/install.sh | sh
```

运行 `~/.local/bin/luma start` 启动。保持终端打开，按[连接说明](docs/devbox.md#启动和连接)在个人电脑用 SSH 转发端口，在浏览器打开会话目录中 `remote-url` 的私密链接。个人电脑无需安装 Luma。

[安装指南](docs/devbox.md)列出了支持范围、离线安装和回滚方法。已发布和待发布的改动见[更新日志](CHANGELOG.md)。

## 从源码构建

并行开发可使用 [worktree 桌面预览](docs/development.md)。同一克隆首次运行 `./luma dev setup --bootstrap`，随后在各自的工作区运行 `./luma dev start`。用 `./luma dev stop` 结束当前预览。下面介绍完整构建流程。

请先核对[构建依赖](docs/guide.md#构建依赖)，再从仓库根目录执行以下命令。首次安装会下载指定版本的依赖并编译 Qt 组件。预览会话与宿主桌面独立运行。

```sh
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

启动器会打印会话目录。保持终端运行，在同一台主机的浏览器里打开该目录下 `remote-url` 文件中的链接。**链接包含会话凭据，请勿分享。** 从其他电脑访问时，请使用 [SSH 端口转发](docs/guide.md#浏览器连接)。

在启动终端按 **Ctrl+C** 结束会话。仅关闭浏览器会保留运行中的桌面。

在源码工作区可用 `./luma password set` 设置[固定访问密码](docs/guide.md#固定访问密码)，再用 `./luma desktop --password` 为本次会话启用密码登录。连接时点「网络」查看实时质量。获准观看后，你可以用[指示和画笔](docs/collaboration.md#远程指示和画笔)标注画面，也可以让 [Agent 圈出位置](docs/collaboration.md#让-agent-标注画面)，无需交出键鼠控制权。

## 文档

| 主题 | 入口 |
| --- | --- |
| 观看、接手、收回控制与 Codex 操作 | [桌面协作](docs/collaboration.md) |
| 为多个 Agent 分配桌面、管理浏览器任务、安装 Skill | [Agent 桌面](docs/agent-desktop.md) |
| 保存设置、配置输入法与排查问题 | [使用手册](docs/guide.md) |
| 合成器、Shell 与远程访问 | [运行时架构](docs/architecture.md) |
| 内置应用 | [文件管理器](files/README.md) · [系统设置](settings/README.md) |
| 测量滚动停顿 | [滚动诊断](harness/README.zh-CN.md) |
| 提交 PR、设置代码审查与验收发行包 | [审查与合并](docs/review.md) · [交付与审核](docs/delivery.md) · [持续集成](docs/ci.md) |

本地检查和参与开发的方式见[贡献指南](CONTRIBUTING.md)。涉及安全或隐私的问题，请按[安全报告流程](SECURITY.md)私下反馈。

## 许可证

除文件另有声明外，Luma 自有代码、文档和美术素材采用 [Apache License 2.0](LICENSE)。第三方代码、协议与素材的许可见[第三方声明](THIRD_PARTY.md)和[美术资源与字体清单](docs/assets.md)。
