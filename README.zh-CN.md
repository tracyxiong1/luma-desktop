# Luma Desktop

[English](README.md) · **简体中文**

Luma 是一套可以通过浏览器访问的 Linux 桌面环境。它在独立会话中运行，用 Rust 和 Smithay 管理 Wayland 窗口、输入和显示，用 Qt Quick 实现菜单栏、Dock 和应用启动器。

![Luma 桌面的菜单栏与 Dock](docs/images/desktop.png)

**开发者预览版** · 已在兼容 Debian 12 的 x86-64 Linux 环境中测试。建议先用临时会话和测试文件体验。实体触控板、GPU 性能和长时间运行的稳定性仍需验证。

## 功能

- **管理窗口**。将窗口拖到屏幕边缘即可平铺，也可以按 Alt+Space 用键盘操作窗口。
- **浏览文件**。在 Files 中选中文件，按空格键[快速预览](files/README.md#快速预览)。在系统设置中按 Ctrl+F 可查找设置项。
- **跨设备访问**。关闭浏览器标签页后，重新连接即可回到仍在运行的桌面。剪贴板、文件传输和音频均可按需开启。

## 快速启动

请先核对[构建依赖](docs/guide.md#构建依赖)，再从仓库根目录执行以下命令。首次安装会下载指定版本的依赖并编译 Qt 组件。预览会话与宿主桌面独立运行。

```sh
scripts/bootstrap.sh
scripts/build.sh
scripts/bootstrap-remote.sh
scripts/run-session.sh --desktop-preview --with-remote
```

保持终端运行。启动器会打印会话目录，在同一台主机的浏览器里打开该目录下 `remote-url` 文件中的链接。**链接包含会话凭据，请勿分享。** 从其他电脑访问时，请使用 [SSH 端口转发](docs/guide.md#浏览器连接)。

在启动终端按 **Ctrl+C** 结束会话。仅关闭浏览器会保留运行中的桌面。

如果只需要本地预览，执行前两条构建命令后即可启动桌面。

```sh
scripts/run-session.sh --desktop-preview
```

## 文档

| 主题 | 入口 |
| --- | --- |
| 保存设置、配置输入法与排查问题 | [使用手册](docs/guide.md) |
| 合成器、Shell 与远程访问 | [运行时架构](docs/architecture.md) |
| 内置应用 | [文件管理器](files/README.md) · [系统设置](settings/README.md) |
| 测量滚动停顿 | [滚动诊断](harness/README.zh-CN.md) |

本地检查和参与开发的方式见[贡献指南](CONTRIBUTING.md)。涉及安全或隐私的问题，请按[安全报告流程](SECURITY.md)私下反馈。

## 许可证

除文件另有声明外，Luma 自有源代码采用 [Apache License 2.0](LICENSE)。第三方代码、协议与素材的许可见[第三方声明](THIRD_PARTY.md)和[美术资源与字体清单](docs/assets.md)。
