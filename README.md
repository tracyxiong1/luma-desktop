# Luma Desktop

Luma 是一个独立的 Linux 桌面环境项目，目标是在统一的视觉、交互、清晰度和稳定性上对齐现代 macOS 的桌面体验。

## 当前阶段

项目已完成第一轮调研，正在进入 **M0 技术验证**。当前技术主线是 Wayland、Rust/Smithay 合成器、独立 Qt Quick Shell，以及配套 UI SDK 和系统应用。技术选型需要通过原型验证，不代表所有能力已实现。

## 项目资料

- [持续开发与交付 Handoff](HANDOFF.md)
- [调研总览](docs/research/README.md)
- [各桌面的架构比较](docs/research/01-desktop-architectures.md)
- [macOS 体验基线](docs/research/02-macos-27-baseline.md)
- [72 项 feature](docs/research/03-feature-catalog.md) / [CSV](docs/research/features.csv)
- [技术方案与架构](docs/research/04-architecture.md)
- [验证计划与阶段门槛](docs/research/05-validation-and-roadmap.md)
- [M0 启动任务与上下文](docs/tasks/m0-bootstrap.md)

调研资料保留原始检索日期。涉及操作系统版本、依赖版本和功能状态的结论，应在实现前用当前官方资料或实际依赖复核。

## 第一阶段目标

在独立测试会话中，逐步验证窗口管理、Qt/GTK/Chrome/XWayland 兼容、中文输入、2× 输出、Shell 重启和浏览器访问链路。现有 devbox 桌面作为对照环境保留。

运行说明、实际完成范围和测试结果会随 M0 实现补充到仓库。
