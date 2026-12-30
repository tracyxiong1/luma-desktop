# Luma Desktop 更新日志

有关安装、连接和回滚步骤，请参阅 [Devbox 使用指南](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/devbox.md)。

<!-- 维护约定
影响用户的改动随 PR 写入 Unreleased，说明用户能做什么、行为有何变化或升级时需要做什么。
验证公开安装包后，用 ./luma release sync 归档版本并更新安装链接。
-->

## [Unreleased](https://github.com/tracyxiong1/luma-desktop/compare/v0.1.0-preview.1...main)

### 安装与升级

- 在兼容 Debian 12 的 x86-64 Devbox 上，用一条命令安装 Luma 桌面、浏览器网关和启动器。个人电脑通过 SSH 和浏览器连接，无需安装客户端。[安装指南](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/devbox.md)
- 已安装早期预览包的用户可以直接升级。运行中的桌面继续使用原版本，下次启动时切换到 Beta。保留旧版安装的用户可用 `~/.local/bin/luma rollback` 回滚。
- 此包使用无头 Wayland 桌面，需要系统 Python 3.11 和[桌面运行库](https://github.com/tracyxiong1/luma-desktop/blob/main/.github/ci/devbox-runtime.txt)，暂不附带 XWayland、Fcitx、音频转发或内置浏览器。

### 新增

- 从源码运行时，可为不同 Agent 启动独立桌面，从一个管理页查看、接手和交还。随仓库提供的 Skill 支持按窗口操作、笔记和文件处理，以及为独立浏览器任务授权。详见 [Agent 桌面](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/agent-desktop.md)。
- 笔记可在紧凑的保存面板里选位置，展开后浏览文件夹。打印前可预览内容，将当前页或全部页面保存为 PDF。
- 文件管理器增加分栏、画廊和子文件夹名称搜索。遇到同名文件时可以比较内容，符合条件的文件夹可以合并。一次拷贝多项后，可以整批撤销和重做。
- 窗口总览显示各桌面的应用和窗口数。全局搜索会说明文件查找范围，还可以计算简单算式。用 Mac 键盘连接时，可用 ⌘ 空格搜索、左 ⌥⌘D 切换 Dock 自动隐藏。宿主可能先接收部分快捷键。
- 维护者可用 `./luma release` 预览 Beta、RC 和正式版的版本号与发布说明。查看[发布步骤](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/delivery.md#发布-devbox-版本)。
- Codex 在笔记和文件管理器中执行操作后，可以等待应用返回结果。粘贴文件遇到重名时，可以识别需要用户决定的冲突项。[#14](https://github.com/tracyxiong1/luma-desktop/pull/14)

### 修复

- 在小屏幕上用启动器搜索应用时，列表会标出按回车将打开的项目。点搜索框内的 × 可以清空关键词并继续输入。通知中心移除最后一条匹配结果后，也可以接着输入。
- 在系统设置里从搜索跳到选项或用 Tab 切换时，窗口会滚到当前控件。缩窄文件列表或画廊时，正在浏览的选中项会留在视野内。手动滚开后，调整窗口不会把页面拉回。
- 文件管理器、笔记和系统设置的工具栏统一了悬停、按下和键盘焦点反馈。高对比度下能看清开关的两种状态。打开「减少动态效果」后，窄窗口的侧栏直接展开，加载指示器保持静止。
- 在文件列表中按回车就地改名，保留扩展名。打开文件请用双击、⌘O 或 Ctrl+O。选中文件拷贝后，可在目标目录用左 ⌥⌘V 移动。
- 同一批拷贝或移动替换了互为硬链接的文件时，撤销可以恢复原件及其链接关系。若原件被外部程序改动，仍会停止恢复。
- 笔记保存前会重新检查文稿是否被外部修改。切换应用和关闭窗口后，快捷键不会再把多余字母写进文稿。
- 修复了笔记导出的 PDF 在其他阅读器中可能搜不到「中文」「方案」等词的问题，保留原有字体和版式。
- 修复了更换桌面壁纸时偶尔短暂显示默认壁纸的问题。
- 从源码部署并使用 Backports Fcitx 时，Qt 5 Wayland 编辑器按原顺序接收按键，输入后立即保存也能保留刚输入的文字。[#16](https://github.com/tracyxiong1/luma-desktop/pull/16)
- 在桌面协作中切换窗口、输入框或弹窗后，Luma 会拒绝发给旧目标的输入，避免文字误入新窗口。[#14](https://github.com/tracyxiong1/luma-desktop/pull/14)

## [v0.1.0-preview.1](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-preview.1) - 2026-12-30

首个面向 Devbox 的预编译预览版。[#13](https://github.com/tracyxiong1/luma-desktop/pull/13)

### 新增

- 在 Devbox 上用一条命令安装桌面、浏览器网关和启动器，无需管理员权限或本地编译。也支持下载后离线安装。
- 运行 `~/.local/bin/luma start` 启动桌面。个人电脑可通过 SSH 端口转发和浏览器连接，关闭标签页后可以重连。
- 升级或执行 `~/.local/bin/luma rollback` 回滚时，已启动的桌面继续运行原版本。下次启动时使用新选择的版本，保留个人配置和文件。

### 兼容性

- 需要 x86-64、Debian 12 兼容环境、系统 Python 3.11 和[桌面运行库](https://github.com/tracyxiong1/luma-desktop/blob/v0.1.0-preview.1/.github/ci/devbox-runtime.txt)。
- 此预览包使用无头 Wayland 桌面，暂不包含 XWayland、Fcitx、音频转发或内置浏览器。
