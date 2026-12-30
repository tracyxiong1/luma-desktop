# 用 Git worktree 并行预览 Luma 桌面

每个任务使用一个工作区，按需启动一个独立的浏览器桌面。同一克隆下的工作区复用工具链和编译缓存，分别保存桌面设置、会话和测试报告。日常使用的桌面可以继续运行。

## 1. 创建工作区

先核对 Linux 主机的 [构建依赖](guide.md#构建依赖)，另需 Git、Chromium 和可用的用户命名空间。只在可信的代码上运行本机预览。它会执行工作区中的脚本，其他工作区也能写入同一份编译缓存。外部 PR 按[贡献指南](../CONTRIBUTING.md#pull-requests)在隔离的 CI 环境验证。

```sh
git fetch origin main
git worktree add --no-track -b fix/viewer-focus ../luma-focus FETCH_HEAD
cd ../luma-focus
```

使用 fork 时把第一行改为 `git fetch upstream main`。已经由 Codex 建立工作区时，直接从该工作区根目录执行后续命令。

## 2. 准备依赖

| 本机状态 | 执行一次 |
| --- | --- |
| 主工作区已完成构建和远程测试环境安装 | `./luma dev setup` |
| 另有已准备好的可信工作区 | `./luma dev setup --from ../luma-prepared` |
| 首次构建，或已有依赖与当前版本不兼容 | `./luma dev setup --bootstrap` |

安装会检查锁定版本和 Qt 构建记录。首次从网络安装需要下载工具并编译 Qt。后续构建可以复用主工作区或开发缓存中校验通过的 Qt 源码包。安装完成后，其他工作区可以直接启动。缺少的 Cargo 包和原生组件依赖可能仍需联网下载。

要中断安装或编译，按一次 Ctrl+C 并等待命令退出。工具会先停止本次构建的子进程，再释放共享缓存。其他工作区可以继续使用已准备好的依赖。

预览环境包含 Portal D-Bus 绑定。涉及完整 Portal、硬件或发行构建的改动，请使用[完整构建流程](guide.md#构建和运行)。

开发构建按当前进程可用的逻辑 CPU 数减一设置并行度，至少使用一个作业。Cargo 最多用 8 个，Qt 最多用 6 个。并行运行多个桌面时，可用 `CARGO_BUILD_JOBS=2 ./luma dev start` 或 `LUMA_QT_BUILD_JOBS=2 ./luma dev setup --bootstrap` 进一步降低编译负载。

## 3. 启动与协作

```sh
./luma dev start
./luma dev status
./luma dev collaborate
```

在同一台主机上，用浏览器打开 `status` 指出的 `remote-url` 文件中的链接。远程访问按[浏览器连接](guide.md#浏览器连接)转发端口。链接包含凭据，请勿粘贴到聊天、日志和 PR。剪贴板与文件传输默认关闭，需要时用 `./luma dev start --clipboard --files` 启动。

`collaborate` 查看当前工作区的协作状态。`./luma dev collaborate --stdio` 使用[协作客户端](collaboration.md)的逐行 JSON 接口。已有控制者时，观看和接手都需要对方同意。重启会生成新的会话目录，请重新连接。

在双核环境中，2× 软件渲染时可能出现启动器输入延迟或字符重复。可以先取消查看器工具栏的**高清**，再确认输入内容。验证高清交互时请恢复高清，关闭闲置预览并等并行构建结束。

启动时复制当前工作区的普通文件，包括已修改和未被 Git 忽略的新源码。保存改动后执行 `./luma dev stop` 和 `./luma dev start` 刷新预览。仅改 QML 时，Cargo 会检查并复用已有产物。调试版预览默认省去 Rust 调试信息，需要符号时使用常规构建。已有本机 sccache 的开发者可以给 `start` 或 `test` 加上 `--sccache`。

## 4. 从 Codex 运行

仓库提供 [Codex 本地环境](../.codex/environments/environment.toml)。在支持本地环境的客户端选择 **Luma Desktop**。初始化命令 `./luma dev setup --if-available` 可在未安装依赖时保留纯源码工作区。第一次需要预览时，按上表准备依赖。

**Run** 启动预览，**Status** 查看会话位置，**Test preview** 运行默认测试，**Stop preview** 结束桌面。归档前先保存文件、停止预览并确认清理结果。客户端没有这些入口时，终端命令提供相同功能。

## 5. 验证与提交

| 命令 | 本机检查 |
| --- | --- |
| `./luma dev test` | 调试版远程桌面、浏览器输入、锁屏与恢复 |
| `./luma dev test --suite collaboration` | 发布版双浏览器交接、Codex 授权与撤销、[多 Agent 桌面和标签页](agent-desktop.md) |
| `./luma dev test --suite applications` | 发布版 GTK 3 窗口、Mousepad、FeatherPad、VS Code 粘贴与 2× 慢帧恢复，共 5 个场景。先安装[应用回归依赖](linux-applications.md) |
| `./luma dev test --suite all` | 使用发布版运行 CI 的 `smoke` 和 `collaboration` 桌面场景。覆盖启动、重连、Notes 2× 选择与滚动、代理、应用启动焦点、Chrome 粘贴、交接和 Codex 协作。代理和粘贴场景需要已安装 Google Chrome 及其桌面入口 |

测试使用独立会话，可与手动预览同时运行。同一工作区一次只运行一组测试。启动时会打印 JSON 报告的路径。报告中的 `current_check` 表示正在验证或中断的步骤，`checks` 只列已通过的步骤。报告还记录提交、源码和合成器的摘要值。强制结束进程可能留下标记为运行中的报告，只有 `status` 为 `passed` 才表示整组通过。

成功后保留报告并删除临时目录，加 `--keep` 可保留诊断。失败或正常中断会保留现场。日志和截图只供本机排查。

提交前检查 `git status` 和实际差异。按[审查与合并流程](review.md)提交 PR，等待最新提交的 [GitHub 检查](ci.md)通过。本机的 `all` 只覆盖上表中的项目。

## 6. 清理与保留

```sh
./luma dev stop
./luma dev clean
```

先取走会话的收件箱和发件箱中的文件，再重新启动或清理。退出协作客户端后重试被占用的操作。确认改动已提交、分支已推送并完成合并后，回到主工作区执行 `git worktree remove ../luma-focus`。

同一工作区重启后会保留桌面设置和应用数据。每个工作区的 Notes 会单独保存草稿。打开 Notes 时若出现恢复草稿提示，请先选择是否恢复，再继续输入。

- 工作区缓存默认在 `~/.cache/luma-desktop/dev/`，可通过绝对路径 `XDG_CACHE_HOME` 指定根目录。保持同一个工作区的环境变量一致。`status` 显示当前目录。普通清理只移除已停止的预览，`clean --tests` 还会删除本工作区保留的测试现场。报告会继续保留。
- 工作区的私有主目录与设置默认在 `~/.local/state/luma-desktop/dev/`，根目录由 `XDG_STATE_HOME` 决定。停止、清理和移除 worktree 都会保留这些数据。重建同路径的 linked worktree 会创建新的配置。
- `./luma dev clean --shared` 还会清空该克隆的共享构建和依赖缓存。其他预览、测试或构建运行时会拒绝执行。下次使用前需重新准备依赖。此操作不会清理外部 sccache。
- 旧流程的 `.local/` 和 `target/` 单独管理。可在原工作区执行 `python3 -B scripts/prune-verification.py --inventory` 查看已识别和未识别的测试目录占用。`partial` 表示有跳过或未读完的内容。查看符合现有回收条件的估计量用 `python3 -B scripts/prune-verification.py --summary`。两条命令都不删除结果。
