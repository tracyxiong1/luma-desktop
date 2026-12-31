# Luma 持续集成方案

## 1. 目标与边界

首要验收场景是没有物理显示器的 Devbox。用户在本机浏览器里连接 Luma，然后在远端应用里输入、选择、滚动、打开网页和恢复会话。测试需要分别观察外层浏览器、合成器与应用状态。外层 Chrome 能连接桌面，只说明查看器可用，无法证明远端 Chrome 收到了按键或使用了代理。

本方案参考 [GNOME Shell 的无头交互测试](https://github.com/GNOME/gnome-shell/blob/main/tests/meson.build)、[KWin 的分项交互用例](https://github.com/KDE/kwin/blob/master/autotests/integration/CMakeLists.txt)、[Weston 的测试和诊断产物](https://github.com/wayland-mirror/weston/blob/main/.gitlab-ci.yml)和 [noVNC 的浏览器矩阵](https://github.com/novnc/noVNC/blob/master/.github/workflows/test.yml)。上游调研基线对应 Luma 的 `d38bc4d27`，当时托管任务已覆盖协议、单元测试、启动、锁屏和网关重连。交互专项主要由开发者本地运行。

## 2. 任务与触发方式

所有自动任务都在 GitHub 托管的 Ubuntu 24.04 上执行。提交到功能分支时，由对应的 PR 触发检查。推送到 main 时单独检查，避免功能分支同时触发 push 和 PR 两套构建。

| 触发条件 | 检查范围（最后统一执行 `baseline`） | 浏览器覆盖 |
| --- | --- | --- |
| PR 或 main 仅改说明文档 | `docs`，只执行 `source` | 无需浏览器或编译 |
| 普通代码 PR | `pr`，源码检查通过后并行执行 `portable` 和 6 个基础桌面场景，再按改动追加专项 | Chrome 查看器、2× Notes、启动、重连、代理、焦点与粘贴 |
| 普通 main 代码推送 | `smoke`，源码检查通过后并行执行 `portable` 和 `desktop` | Chrome 查看器、2× Notes 交互与 Chrome 代理请求 |
| 每日定时、手动运行、`v*` 标签 | `full`，在快测基础上再做扩展回归 | 增加 1× Notes、桌面内 Chrome 2×、GTK 窗口、三款编辑器、Firefox 查看器和 Core 故障恢复 |
| PR 或 main 修改 `.github/`、`harness/`、交付脚本、共享测试入口，或比较范围不确定 | `full` | 同上 |
| PR 修改会话启动入口、协议、Smithay 或 Qt Wayland 依赖，或 main 修改原有全量回归路径、强制推送 | `full` | 同上 |

- `source` 检查整个变更、更新日志格式、文件来源和协议兼容性，并把选中的范围写入 Actions 摘要。只有根目录 README.md、README.zh-CN.md、CHANGELOG.md、CONTRIBUTING.md、SECURITY.md 和 docs 下的 Markdown 走文档快路径。按删除和新增两条路径检查重命名，避免漏掉从代码目录移走的文件。具体规则见[选择脚本](../.github/ci/select-suite.py)。
- `portable` 验证 Wayland 协议、Rust 编译、格式和静态检查，并运行 Rust、Python 与 Node 测试。托管环境会准备仓库锁定的 PDF 预览库和字体，用于验证备忘录打印和中文搜索。Python 测试有跳过项时，检查会失败。
- `desktop` 构建 Release 桌面，验证启动、锁屏、网关重连、选区、输入和代理。任何已执行的场景失败都会使任务失败。
- `devbox` 在安装器、VTE 终端及其运行库、发行工具或相关工作流发生变化时试打包，也在推送 `vX.Y.Z-beta.N`、`vX.Y.Z-rc.N` 或 `vX.Y.Z` 标签时运行。它在 Debian 12 构建容器里生成安装包，再在无编译器的独立容器里以普通用户断网安装。检查会读取桌面画面，从启动器打开终端，核对窗口和随包加载的库，运行中重装并重连，确认原终端进程仍在，最后关闭桌面。选中该任务时，失败、取消或跳过都会阻塞 `baseline`。
- 当上游仓库推送上述版本标签时，`devbox` 会核对版本顺序、提取更新日志，正式版还会与最近的同版本 RC 比较代码。完整检查通过后，独立的 `publish-devbox` 任务核对提交、前一版本和产物摘要，创建 [GitHub Release](delivery.md#发布-devbox-版本)。PR、分支、计划任务、手动检查和其他标签都不会发布。

分支规则要求 GitHub Actions 的 `baseline` 通过。它在前置任务失败或跳过后仍会检查结果。仅文档变更跳过 `portable`、`desktop` 和 `devbox`。代码变更必须完成对应的编译、测试和桌面场景。桌面报告的提交、组别、用例列表和每项结果必须匹配本次运行。PR 验证的是 GitHub 生成的合并提交。启用步骤和外部贡献流程见[交付与审核](delivery.md)。

### PR 如何追加桌面场景

在 Actions 的 `source` 摘要中查看本次选中的组。只改 `files/Files.qml` 时运行基础场景。一起修改 `remote/viewer.js` 和 `remote/text-input.js` 时选择 `pr+input+viewer`，两组都需要的 Chrome 2× 只运行一次。检查范围覆盖整个 PR，重命名同时考虑新旧路径。

| 专项 | 典型改动 | 追加验证 |
| --- | --- | --- |
| `apps` | Shell、应用启动 | GTK 窗口激活、Shell 慢帧恢复与启动器 |
| `display` | 合成器渲染、滚动、壁纸 | Notes 1×、Chrome 2×、Firefox 1×、Shell 慢帧恢复 |
| `input` | 剪贴板、输入法、文本输入 | Notes 1×、Chrome 2×、快速查找、跨应用复制、三款编辑器粘贴 |
| `viewer` | 查看器、工具栏 | 同浏览器和跨浏览器交接、查看器工具、Chrome 2×、Firefox 1× |
| `collaboration` | Agent、协作命令与授权 | 两种交接、查看器工具、Codex 协作和独立 Agent 桌面 |
| `recovery` | 网关、传输、会话 | Core 故障恢复 |

改动独立验证脚本时，PR 运行包含该脚本全部托管场景的专项。改动共享测试驱动或工作流时仍跑全量。执行和报告校验使用同一份[场景清单](../scripts/ci_desktop.py)，缺少任何选中的场景都会阻塞合入。主干推送、夜间回归、手动检查和发布沿用原有规则。

### Linux 应用兼容性

[Linux applications](../.github/workflows/linux-applications.yml) 独立于 `baseline`，不加入分支必过项。日常 PR 沿用上表。只有改动应用测试工作流、环境准备脚本、分组逻辑或清单的 PR 才额外预跑四组。失败不会拦住日常合入。

| 何时执行 | 范围 |
| --- | --- |
| 相关改动合入 `main` 后 | 单组快测。Chrome、Firefox、Geeqie、Writer 的窗口，VS Code 和 Mousepad 的 2× 输入，FeatherPad 和 Xfe 的实际操作 |
| 北京时间每天 03:37，或手动运行 Linux applications | 四组并行执行[完整清单](../scripts/ci_applications.py)。一组失败时其他组继续 |

全量共 144 项。按包分组，覆盖[清单](../tests/fixtures/linux-windows.csv)里的 107 个包、114 个窗口入口（90 个 Wayland、24 个 X11）。每项检查启动、初始焦点、窗口归属、Dock 和可见范围，并按清单验证最小化、恢复、填满、还原、关闭和窗口交接。另有 8 个编辑器各跑 1× 和 2× 输入法两种配置，逐项验证带选区和不带选区的空粘贴、文本粘贴及保存结果。11 组操作覆盖文件管理、中文输入、文档保存、播放和媒体编辑。X11 窗口替换检查四种时序。1×、2× 各采样三次 Notes 和 Mousepad 的输入、启动、保存耗时与内存，保留中位数供比较。

- 在 GitHub 托管运行器上用 Docker 构建 Debian 12 环境。将同一份文件系统导出到本组临时目录，再断网解包经校验的厂商软件。安装包来源见 [Debian 清单](../.github/ci/debian-archives.txt)和[厂商地址及 SHA-256](../.github/ci/apps-vendors.txt)。不运行厂商安装脚本，不上传应用、镜像或用户目录。
- QQ 优先使用[该版本的 Flathub 清单](https://github.com/flathub/com.qq.QQ/blob/847291b7b4627f46e0f59938f47aaf0b6ddd3784/com.qq.QQ.yaml)列出的腾讯直链。下载失败时改用[山东大学镜像](https://mirrors.sdu.edu.cn/spark-store-repository/store/chat/linuxqq/)。两处均与官网 Linux 下载页提供的 3.2.36-55723 安装包逐字节一致，共用同一份 SHA-256。摘要或包名不符直接报错。升级时重新核对官网包名、版本和摘要。
- 只有运行 Totem 的组安装 `tracker-miner-fs`，为视频库提供本地索引服务，避免缺少服务时的启动错误对话框。WebKit 子进程需要的五个设备信息目录以只读方式挂载到独立的 `/sys`，不映射宿主机的设备节点。
- 每次用 [Bubblewrap](https://github.com/containers/bubblewrap) 创建独立的用户、网络和进程命名空间。应用以普通用户运行，只读挂载系统和代码，清空外部环境变量。保留 Chromium 和 WebKit 自身的沙箱。每组先检查隔离、进程监控、XWayland、输入法和 Chromium 查看器。启动失败时整组标记为未完成，避免把公共环境故障重复记到每个应用上。
- 下载前先验证嵌套沙箱。如果 [Ubuntu 24.04 的用户命名空间限制](https://documentation.ubuntu.com/release-notes/24.04/#unprivileged-user-namespace-restrictions)阻止启动，仅在临时托管机上为专用的 Bubblewrap 可执行文件加载带 `userns` 权限的 AppArmor 配置，随后重新验证。保留系统的全局限制和原有 Bubblewrap 配置。
- 首启许可和账号登录只验证到提示窗口。托管运行器使用 [WPS Linux 国际版](https://www.wps.com/office/linux/) 12.1.2.29182，测试文字、表格、演示和 PDF 的首启窗口。国内个人版和国际版的许可界面可能不同。需要同意条款或使用账号的文档编辑、消息和云同步必须在有授权的隔离环境另行验证，CI 不代为同意，不接入真实账号。
- 失败项在全新的隔离环境复测一次。安装包缺失或校验失败记为 `unavailable`，Chromium 的密钥环抢焦点记为 `limited`，两者都不计通过。在 Actions 查看 `applications-*` 附件，包含首次与复测的 JSON 和 JUnit，保留 7 天。外部版本变更先核对来源和版本，再通过 PR 更新摘要。

## 3. 场景与证据

普通 PR 至少运行 6 个桌面场景，主干 `smoke` 运行 10 个，`full` 共运行 22 个，具体以[场景清单](../scripts/ci_desktop.py)为准。CI 不会遍历全部 `verify-*.py`。[Linux 应用回归](linux-applications.md)说明了本机的窗口矩阵、输入法、文档和性能检查。

- **应用启动与焦点**。快测启动真实 Wayland 客户端，验证一次性令牌、D-Bus 窗口绑定、首启窗口替换、点击后打开选择框，以及用户切走后旧请求失效。
- **剪贴板**。快测用独立的 Chrome 和 Wayland 复制源，检查 Ctrl+V、Ctrl+Shift+V 粘贴空内容时保留选区，延迟到达的有效文本能替换选区。原生右键菜单单独验证。
- **查找与复制**。扩展组在 2× 下做四轮快速查找。每轮先核对当前标签页收到点击、原文已全选和新输入已到达，再输入不同的查找词，最后一个字母后立即退出查找。检查命中选区、复制、跨标签页粘贴和撤销。失败时只报告轮次和操作步骤。另一个用例在 Chrome 和 Notes 之间复制中英文、换行和组合字符。按下 Ctrl+C 后立即用 Super+Tab 切窗并粘贴，检查两边收到的文本和按键次数。等待期间改换焦点、替换剪贴板或断开远程输入都会取消粘贴。
- **输入法**。Devbox 分别暂停测试会话的 Fcitx、Chrome 和 Notes，检查 Ctrl+C 仍发给原窗口、接收端不会粘贴旧内容。另一项测试确认按 Esc 取消切窗会保留待处理的拼音，确认切窗会丢弃旧输入。
- **GTK 窗口**。扩展组验证已运行的 GTK 3 服务接收启动请求、启动程序退出后由子进程显示窗口，以及首帧后出现的模态对话框。检查按键到达目标窗口、关闭后的焦点和进程回收。
- **编辑器粘贴**。扩展组在临时运行器上安装 Mousepad、FeatherPad 和固定版本的 VS Code。安装前校验 VS Code 包的 SHA-256，安装后检查版本和 Electron 沙箱助手的属主与权限。三款编辑器分别验证普通文本、空内容、带标记的延迟空内容和延迟文本。检查会读回保存的文件，确认空粘贴保留选区，后续有效文本只写入一次。缺少任意应用、子用例或完成标记都会导致检查失败。
- **慢帧恢复与启动器**。扩展组在 2× 下暂时停止私有合成器，等 Shell 提交新壁纸后恢复。核对浏览器里的实际颜色、Dock 键盘操作，以及新帧到达后静止壁纸是否被反复重画。在应用列表打开时更换壁纸，再输入搜索词缩短列表，检查上下圆角区域和中间区域的背景都随之更新。另用 96 个临时条目填充网格，滚动到末尾再返回。右键打开“文件”的操作菜单，返回后按回车，检查实际打开并获得焦点的应用。
- **查看器到应用**。从画布发出真实鼠标和键盘输入。读取 Notes 选区、滚动位置和文档摘要，检查反向滚动、拖选、松开停止、Unicode 复制以及输入法代报的句点。Chrome 在 2× 下打开本地 HTML 页面，逐步核对纵向、横向和反向滚动后的精确位置与选区，再检查键盘输入。滚动失败时，摘要只记录步骤、位置偏差类别及选区状态。单独改动查看器的滚轮处理或合成器的滚动倍率策略也会触发这项检查。
- **代理**。只在测试会话注入回环代理和直连例外。测试服务不转发请求，分别验证哪些请求真正到达代理和源站。外网搜索结果受网络和人机验证影响，留作单独的人工观察项。
- **恢复**。网关重启后保留原编辑器。Core 故障是独立路径，验证旧连接失效、首帧遮挡、锁定和解锁后的输入。
- **交接与 Codex 协作**。交接场景用两个 Chrome 窗口验证只读预览、1× 和 2× 交接、键盘导航、390 像素宽工具栏、未保存文档和文件上传。真实的 `luma collaborate --stdio` 客户端验证同意、收回控制、锁屏、重连和监督者离开。扩展组增加 Chrome 与 Firefox 交接。无需连接模型或使用账号。
- [查看器工具](../scripts/verify-viewer-tools.py)验证固定密码登录与轮换、私有链接、网络指标、窄屏键盘焦点及不同缩放比例下的标注。协作命令测试还会核对只读 Agent 的指示和绘制、撤回、清空、锁屏及人工协助后的目标失效。
- [Agent 桌面](agent-desktop.md)用私有目录安装随仓库提供的 Skill，启动两个临时桌面。两边同时编辑不同的笔记，一边交给人处理时另一边继续。两个浏览器任务必须同时到达回环测试服务器才能完成导航。检查同一上下文的写入冲突、过期授权、撤销、暂停和旧页面引用。托管检查要求最后一行包含完整的通过标记。完整 Devbox 检查还会核对中文文件名、预览和重命名后的磁盘内容。
- **输入环境**。托管验证使用 `--hosted`，在无 XWayland、Fcitx 和音频的 Wayland 会话中检查本机输入入口隐藏、协作命令返回输入不可用、普通按键仍可用。完整 Devbox 验证保留本机中文输入和未发送草稿保护。两组交接都记录从单次连接操作到可用画面的耗时中位数和最大值，作为诊断数据。
- **诊断**。按场景记录提交号、状态、耗时和失败位置。仅发布结构化报告及限定的合成测试画面，禁止上传整个会话、连接链接、浏览器目录、代理地址、原始输入或调试日志。

### 失败后如何跟进

PR、标签和分支规则沿用原来的 `baseline`。只要有首次失败，门禁就失败。准备工作完成后，桌面各组独立执行。例如 Chrome 查找失败时，跨浏览器交接仍会执行。

- 主干推送、每日定时和在 `main` 上手动触发的首次运行，会对已失败或超时的桌面场景单独复测一次。每次启动新会话。原组和 `recheck-组名` 分别输出 JSON、JUnit 和允许的截图。复测通过也保留首次失败。依赖、构建和报告异常直接记录，避免把无法运行当作用例失败。
- 主仓库的独立任务 `desktop-follow-up` 在门禁结束后核对状态。出错时它维护一个 [Desktop checks 跟进 Issue](https://github.com/tracyxiong1/luma-desktop/issues?q=is%3Aissue+author%3Aapp%2Fgithub-actions+in%3Atitle+Desktop)。每个场景保留首次和最近一次失败的链接。存在此前首轮通过的定时任务时，Issue 附上变更范围，供定位使用。用例复测通过时，先按偶发失败跟踪。
- 应用兼容性使用独立的 [Linux 应用跟进 Issue](https://github.com/tracyxiong1/luma-desktop/issues?q=is%3Aissue+author%3Aapp%2Fgithub-actions+in%3Atitle+Linux)。每项只采用覆盖该项的最新轮次，避免快测先结束后遗漏全量失败。两条工作流的 Issue 任务只在上游主干首次运行时有写权限，使用干净环境，不下载测试附件。
- 后续独立运行首次执行就通过该项，才会从待跟进表中移除。快测未覆盖的扩展用例继续保留。Devbox 安装检查单独跟踪，未执行该检查的轮次不能清除它的失败。取消、手动重跑同一次 Actions、缺失或不匹配的结果都不能证明恢复。全部恢复后关闭 Issue，复发时重新打开。排查结论请留在评论里，自动任务会更新正文。
- 核对两次结果后，先排除环境问题，再用相同版本复现。确认产品回归时，修复和最小回归用例一起提 PR。影响桌面启动、数据完整性或核心输入的故障需要先处理再发布。

写 Issue 的权限只授予上游 `main` 的独立任务。它在新运行器上读取固定分类及当前提交的脚本，不加载应用日志、测试附件或 PR 的代码。跟进任务失败不改变 `baseline` 的结果。检查 GitHub Issues 是否启用及工作流权限后，可在主干手动开始一次新的完整检查。

## 4. 性能与独立桌面

所有非文档计划都在 `desktop` 构建 Release、通过基础冒烟检查后串行运行一次 `./luma bench ci`，再执行选中的其他桌面场景。短测限时 10 分钟，检查键盘和鼠标输入到画布的 P95、同一连接切换三档带宽后的滚动首变与连续间隔，以及 Notes 的首次交互、编辑、复制和重连。

预算检查失败后，其余桌面组仍按原计划收集结果。`baseline` 要求预算步骤成功并收到与当前提交和计划匹配的场景回执。预算步骤跳过、取消、进程失败、摘要缺失或超限都会阻止准出。性能产物只上传本次新目录中固定字段的 `benchmarks/metrics.json`。完整样本、会话目录、日志和离线 HTML 留在执行机器。

桌面作业与 `scripts/build.sh --release` 都会预编译工作区的 Shell、设置和笔记应用的 QML。每次测试仍启动新会话，单独创建可写缓存。启动计时包含校验及复制缓存、加载桌面、连接查看器和确认首次操作，不含构建耗时。比较两个版本时，应使用相同的构建命令。如需检查未预编译的路径，在两侧保持相同的 Qt 缓存设置。

固定性能机建议从 4 个逻辑核起步，避免与编译任务并行。可用 `./luma bench ci --repeat 3` 复测波动。一次双核实测在 1.5 Mbps 下出现 164 ms 的画面间隔，三轮合并的 P95 为 90 ms，但最长间隔仍超出 150 ms 预算。排查时先看超限段内的动画回调和输入停顿，再对照原始轨迹中的解码和下行写入时刻。保留首次失败记录，复测使用相同核集合与轮数。

共享托管机使用[初始绝对预算](../harness/criteria.py)。固定机器可以将同机保存的完整 `report.json` 设为 `BASE`，使用 `./luma bench ci --baseline "$BASE"` 同时检查相对退化。托管流程先检查进程退出码，再核对 `metrics.json` 的顶层 `code`、预算清单和逐项结果。摘要中的 `checks` 只列固定预算，即使全部通过，相对退化或证据缺失仍会阻止准出。该摘要缺少复算所需的原始样本，不能用作基线。详见[对照条件和退出码](../harness/README.zh-CN.md)。独立桌面的真实 GPU、多屏热插拔、物理输入设备保留独立验证入口，软件渲染的结果只代表虚拟桌面。

准备了完整桌面依赖的固定机器可以运行 `./luma bench ci-full`，用同一命令的历史结果作基线。扩展到 46 项预算，覆盖空闲资源、画面恢复、断线重连、跨应用工作流和脚本协作。它仍只启动 Luma 和本地测试程序。托管工作流默认执行 15 项预算，VNC 对照产品单独测量。

## 5. 使用与排障

托管桌面使用发行包依赖的 Debian `libjpeg62-turbo`。它和 Ubuntu 的 `libjpeg62` 都提供 `libjpeg.so.62`，混用时可能在 Notes 2× 滚动或粘贴时断开连接。构建脚本会检查抓屏进程使用的库路径。排查此类故障时，先核对 `Build release compositor, native helpers and headless exporter` 步骤中的 `libjpeg.so.62` 是否来自 `.local/remote/`。

[Desktop checks](../.github/workflows/ci.yml) 每天 UTC 19:17（北京时间次日 03:17）计划运行一次。可在 Actions 中手动选择分支跑完整流程。排查漏跑时按 `schedule` 事件查找完整运行记录，不能用普通推送成功代替定时触发验证。

同一 PR 的新提交会取消旧运行。主干的耗时任务按事件、引用和测试范围分别去重，纯文档推送不会取消正在执行的代码检查，夜间回归也不会被日常推送中断。Debug 和 Release 分开缓存 Cargo 下载与编译依赖，缓存键包含工具链、依赖锁和本地依赖来源。应用代码仍交给 Cargo 构建。快测与扩展回归共用同一个 Release 构建，仅在选中 Firefox 或跨浏览器交接场景时下载 Firefox，仅在选中编辑器场景时安装三款编辑器。

准备好本地开发环境、系统安装的 Google Chrome 和 Chromium 后，在可信工作区运行以下命令。它会做离线构建、基础检查、快测、双窗口交接、Codex 协作命令和带窗口查看器、Files 与预览恢复测试。交接与命令测试分别使用临时的 Notes、文件和测试锁屏，需要本地 XWayland、Fcitx、音频支持及 Playwright。将基线设为待检查变更之前的提交。

```sh
LUMA_CI_BASE=origin/main scripts/check-ci.sh --devbox
```

Devbox 还会检查 XWayland 软件 GLX 渲染和 GTK 窗口的驱动加载、XIM 按键顺序、输入法与 XWayland 分别重启时的中文输入、X11 启动画面与放映焦点、GTK 应用归属，以及开启输入法后的 Chrome 粘贴和跨标签页查找复制。X11 首启替换窗口检查覆盖延迟确认、用户改选、确认过期和窗口迟到。更新已有开发环境时，用 `scripts/bootstrap-xwayland.sh` 和 `scripts/bootstrap-compat.sh` 准备这些组件。

手动复现见 [Linux 应用兼容性](linux-applications.md)。专有软件的实际文档编辑和保存需在有授权的隔离环境复测。

已有 Release 构建时，可以单跑与托管环境相同的场景。快测无需下载 Firefox。扩展组中的 Firefox 使用项目锁定的 Playwright 版本，浏览器缓存与其他项目隔离。

```sh
source scripts/env.sh
export LIBGL_ALWAYS_SOFTWARE=1
export LUMA_TEST_CHROMIUM="$(command -v google-chrome)"
python scripts/ci_desktop.py --suite smoke
python scripts/ci_desktop.py --suite collaboration
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.local/ci-browsers"
python -m playwright install firefox
python scripts/ci_desktop.py --suite extended
python scripts/ci_desktop.py --suite cross-browser
```

需要单独验证[桌面交接](collaboration.md)时，使用以下命令。第一条由 Chrome 发起，Firefox 接手。加 `--firefox` 可对调浏览器，去掉 `--cross-browser` 可用同一浏览器的两个隔离窗口。第二条从工作区启动协作命令，测试同意、锁屏、收回控制和网关重启。两条命令都接受 `--installed-bundle STORE NAME`，无需切换默认桌面。

```sh
python scripts/verify-desktop-handoff.py --cross-browser --cycles 4
python scripts/verify-viewer-tools.py
python scripts/verify-viewer-tools.py --firefox
python scripts/verify-codex-collaboration.py
```

在源码工作区运行 `python scripts/verify-agent-desktop.py` 可单独复测多桌面、应用和浏览器任务。无需使用个人账号。添加 `--hosted` 可使用精简的 Wayland 环境。

验证用户切到其他本机窗口时的按键释放和拖动撤销，使用独立的桌面版 Firefox，例如 Firefox ESR。把 `NATIVE_FIREFOX` 设为实际运行的可执行文件路径。脚本在专用 X 显示器上切换窗口，根据顶部工具栏或旧版底栏的实际位置校验画布变化。

```sh
python scripts/verify-direct-firefox.py --installed-bundle "$TEST_STORE" "$NAME" --firefox-executable "$NATIVE_FIREFOX"
```

部分自动化版 Firefox 在窗口切走后仍向网页报告有焦点。若已确认该浏览器漏发失焦事件，可用以下命令单独验证回到桌面后的首个输入。这个场景不能证明切走时立即释放了按键。

```sh
python scripts/verify-remote-firefox.py --profile release --native-firefox "$TEST_FIREFOX" --native-switcher-focus --expect-switcher-blur missed
```

- 在 Actions 摘要中查看失败场景及脚本位置。每组继续收集其余场景，每次执行单项上限 240 秒。PR 的门禁场景只执行一次。构建、依赖准备失败时直接查看相应步骤。
- 下载运行附带的 `desktop-checks-*` 获取 JSON 与 JUnit XML，保留 7 天。仅 Notes 场景失败且画布可用时附带画布截图。私有日志只能在本地复跑时读取，目录由脚本打印。排查问题先用同一提交、浏览器版本、倍率复现。
- 在隔离的测试发行仓库预先准备 `before`、`after` 两个不同版本后，执行 `python scripts/verify-release-bundle.py --store "$TEST_STORE" --before before --after after`。该命令会切换测试仓库的版本，禁止指向体验环境。
- 若新检查持续阻塞正常开发，先用相同提交手动复现，区分依赖故障和产品回归。需要撤回时回退对应 CI 提交，保留原有启动、重连和单元检查。
