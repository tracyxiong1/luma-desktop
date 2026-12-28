# Luma 持续集成方案

## 1. 目标与边界

首要验收场景是没有物理显示器的 Devbox。用户在本机浏览器里连接 Luma，然后在远端应用里输入、选择、滚动、打开网页和恢复会话。测试需要分别观察外层浏览器、合成器与应用状态。外层 Chrome 能连接桌面，只说明查看器可用，无法证明远端 Chrome 收到了按键或使用了代理。

本方案参考 [GNOME Shell 的无头交互测试](https://github.com/GNOME/gnome-shell/blob/main/tests/meson.build)、[KWin 的分项交互用例](https://github.com/KDE/kwin/blob/master/autotests/integration/CMakeLists.txt)、[Weston 的测试和诊断产物](https://github.com/wayland-mirror/weston/blob/main/.gitlab-ci.yml)和 [noVNC 的浏览器矩阵](https://github.com/novnc/noVNC/blob/master/.github/workflows/test.yml)。上游调研基线对应 Luma 的 `d38bc4d27`，当时托管任务已覆盖协议、单元测试、启动、锁屏和网关重连。交互专项主要由开发者本地运行。

## 2. 任务与触发方式

| 层次 | 触发方式 | 任务及通过条件 |
| --- | --- | --- |
| 基础检查 | PR、main、手动、定时、版本标签 | 保留 portable。检查来源、变更范围、Wayland 协议、Rust 构建和 Rust、Python、Node 测试。 |
| Devbox 交互 | 同上 | desktop 使用同一次 Release 构建。验证无头启动、连接、缩放、锁屏、重连、2× Notes 选择与输入、应用真实网络请求。任一场景失败均使任务失败。 |
| 扩展回归 | main、手动、定时、版本标签 | 增加另一种倍率、桌面内 Chrome、Firefox 查看器和 Core 故障恢复。将快测与扩展测试分开报告，记录各场景耗时。 |
| 发行验收 | 版本标签与可信的本地发行环境 | 标签触发完整托管测试。在带有前后两份独立发行包的本地测试仓库验证升级、回滚和安装包重连。标签不自动发布软件。 |

普通 PR 只在 GitHub 托管环境运行。合并前若希望强制要求两个任务通过，需在仓库分支规则中指定相应检查。受信任的 Devbox 使用独立的私有测试目录和临时用户配置，保留在用的桌面。无需在个人 Devbox 注册可执行外部 PR 的常驻 runner。

## 3. 场景与证据

- **查看器到应用**。从画布发出真实鼠标和键盘输入。读取 Notes 选区、滚动位置和文档摘要，检查反向滚动、拖选、松开停止、Unicode 复制以及输入法代报的句点。Chrome 使用本地 HTML，通过客体页面上报的选择与输入结果验收。
- **代理**。只在测试会话注入回环代理和直连例外。测试服务不转发请求，分别验证哪些请求真正到达代理和源站。外网搜索结果受网络和人机验证影响，留作单独的人工观察项。
- **恢复**。网关重启后保留原编辑器。Core 故障是独立路径，验证旧连接失效、首帧遮挡、锁定和解锁后的输入。
- **诊断**。按场景记录提交号、状态、耗时和失败位置。仅发布结构化报告及限定的合成测试画面，禁止上传整个会话、连接链接、浏览器目录、代理地址、原始输入或调试日志。

## 4. 性能与独立桌面

共享托管机的构建、启动和测试耗时用于发现流水线变慢。体验测量使用固定机器、相同分辨率和网络条件，复用 [输入延迟](../scripts/measure-latency.py)与[滚动测量](../scripts/measure-viewer-scroll.py)，分别跟踪输入到画面的延迟、可见更新间隔 P95 和最长停顿。建立可重复的基线后再决定阻断阈值。独立桌面的真实 GPU、多屏热插拔、物理输入设备保留独立验证入口，软件渲染的结果只代表虚拟桌面。

## 5. 使用与排障

[Desktop checks](../.github/workflows/ci.yml) 并行运行 `portable` 和 `desktop`。每天 UTC 19:17（北京时间次日 03:17）计划运行一次。在 Actions 中手动选择分支也能跑完整流程。相同事件与引用的新运行会取消旧运行，定时任务不会取消主干推送。扩展测试在快测通过后执行，两组共用一次构建和封装好的 Qt 缓存。

准备好本地开发环境、系统安装的 Google Chrome 和 Chromium 后，在可信工作区运行以下命令。它会做离线构建、基础检查、快测和已有的带窗口查看器、Files 与预览恢复测试。将基线设为待检查变更之前的提交。

```sh
LUMA_CI_BASE=origin/main scripts/check-ci.sh --devbox
```

已有 Release 构建时，可以单跑与托管环境相同的场景。快测无需下载 Firefox。扩展组中的 Firefox 使用项目锁定的 Playwright 版本，浏览器缓存与其他项目隔离。

```sh
source scripts/env.sh
export LIBGL_ALWAYS_SOFTWARE=1
export LUMA_TEST_CHROMIUM="$(command -v google-chrome)"
python scripts/ci_desktop.py --suite smoke
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.local/ci-browsers"
python -m playwright install firefox
python scripts/ci_desktop.py --suite extended
```

- 在 Actions 摘要中查看失败场景及脚本位置。每组继续收集其余场景，单项上限 240 秒，不自动重试。构建、依赖准备失败时直接查看相应步骤。
- 下载运行附带的 `desktop-checks-*` 获取 JSON 与 JUnit XML，保留 7 天。仅 Notes 场景失败且画布可用时附带画布截图。私有日志只能在本地复跑时读取，目录由脚本打印。排查问题先用同一提交、浏览器版本、倍率复现。
- 在隔离的测试发行仓库预先准备 `before`、`after` 两个不同版本后，执行 `python scripts/verify-release-bundle.py --store "$TEST_STORE" --before before --after after`。该命令会切换测试仓库的版本，禁止指向体验环境。
- 若新检查持续阻塞正常开发，先用相同提交手动复现，区分依赖故障和产品回归。需要撤回时回退对应 CI 提交，保留原有启动、重连和单元检查。
