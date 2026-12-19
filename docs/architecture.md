# Luma Desktop 运行时架构

Luma 在 Linux 用户空间启动一套独立的 Wayland 桌面会话。Rust 合成器管理窗口、焦点、输入和输出，Qt Quick Shell 绘制 Dock、顶栏和启动器，Python 会话管理器负责启动、监督和恢复。应用运行在 Linux 主机上。远程访问时，用户设备上的浏览器显示这套会话的画面，并把输入送回主机。

本文依据 2026-12-13 核对的主线提交 `ab38985b`，以 devbox 的嵌套运行方式为主。2026-12-19 补充了工作区的无头输出路径。第七节列出默认体验包和开发候选包的差异。长期设计目标见[早期架构设计](research/04-architecture.md)，各阶段的验收条件见[路线图](research/05-validation-and-roadmap.md)。

## 一、进程和状态归属

图中实线表示运行时通信和画面流向，虚线表示启动与监督。应用服务和通知服务运行在会话管理器的工作线程中。Shell、合成器、应用和远程网关各自运行在独立进程中。

```mermaid
flowchart TB
    subgraph Session["Python 会话管理器 · run-session.py"]
        Manager["启动与故障恢复"]
        Apps["应用服务"]
        Notices["通知服务"]
    end
    Manager -.-> Shell["Qt Quick Shell"]
    Manager -.-> Core["Wayland 合成器 · Rust / Smithay"]
    Manager -.-> Portal["Portal 前端与 Luma 后端"]
    Shell <-->|applications.sock| Apps
    Notices -->|通知快照| Shell
    Shell <-->|控制请求与状态快照| Core
    Shell -->|Wayland 表面| Core
    Apps <-->|启动确认与窗口归属| Core
    Apps -->|启动或激活| Client["Files、设置、Chrome 等应用"]
    Client -->|Wayland 表面| Core
    Client <-->|会话 D-Bus| Portal
    Legacy["旧 X11 应用"] --> XW["XWayland"] --> Core
    Core -->|合成画面| Host["嵌套宿主窗口"]
    Host -->|远程模式下采集| Remote["x11vnc 与 Luma 网关"]
    Remote -->|远程输入| Core
```

| 状态 | 负责组件 | 其他组件如何使用 |
| --- | --- | --- |
| 窗口位置、层叠、焦点、工作区、输出比例 | [合成器](../crates/luma-compositor/src/state.rs) | Shell 提交操作请求，按合成器发布的实际状态刷新界面。 |
| 应用目录、启动计划、进程与实例 | [应用服务](../scripts/application_service.py) | 服务核对启动记录和窗口声明，合成器保存窗口归属，Dock 根据映射分组。 |
| Dock、顶栏、菜单、搜索、弹窗交互 | [Shell](../shell/main.py) 和 [QML](../shell/Shell.qml) | Python 连接服务并向 QML 暴露模型，QML 负责布局、样式和交互反馈。 |
| 通知内容、替换和关闭 | [通知服务](../scripts/notification_service.py) | 服务通过会话 D-Bus 接受通知，Shell 重启后重新接收通知列表。 |
| 配置目录、组件生命期、故障恢复 | [会话管理器](../scripts/run-session.py) | 管理器分配私有资源，记录实际启动的组件、进程和恢复代次。 |
| 远程控制权 | [网关输入管理](../remote/input_owner.py)与[合成器](../crates/luma-compositor/src/remote_input.rs) | 网关维护一个有效控制连接，合成器核对连接代次并释放旧连接按住的键和按钮。 |

## 二、启动、显示与合成

工作区从 [run-session.sh](../scripts/run-session.sh) 进入 [run-session.py](../scripts/run-session.py)。启用文档门户时，入口先经 [portal_documents.py](../scripts/portal_documents.py) 准备文档挂载环境。会话管理器创建私有运行目录和显示环境，启动合成器与会话 D-Bus，再按选项装配 Shell、应用服务、输入法、门户和远程访问。

### 2.1 应用如何接入

- **Wayland 应用**连接 Luma 的 Wayland 套接字，提交窗口表面和缓冲区。合成器按窗口布局和工作区状态合成画面。
- **X11 应用**在开启 `--with-x11` 时连接会话专用的 XWayland。Luma 的 X11 窗口管理代码协调窗口状态、焦点、装饰和剪贴板。[XWayland 接入](../crates/luma-compositor/src/xwayland.rs)

### 2.2 桌面画面输出到哪里

合成器用 calloop 驱动事件循环，用同一套 GLES 渲染逻辑绘制窗口、Shell 和光标。输出目标可选宿主窗口或离屏缓冲区。[输出后端](../crates/luma-compositor/src/winit/backend.rs)默认启动器选择 Mesa 软件渲染和 Qt Quick 软件后端。渲染接口、实际渲染设备和最终显示路径需要分别核对。[主循环](../crates/luma-compositor/src/main.rs) · [输出与渲染](../crates/luma-compositor/src/winit.rs)

| 启动方式 | 输出目标 | 使用场景 |
| --- | --- | --- |
| 默认 | 会话独占的 Xvfb 虚拟 X 显示器 | 隔离运行、原生输入测试和画面采样。 |
| `--with-remote` | 同样位于私有 Xvfb，采集器只读取合成器窗口 | 从浏览器操作 Luma 桌面。 |
| `--headless` | 无窗口 EGL 上下文中的离屏缓冲区 | 在无显示器的主机验证 Wayland 桌面、输出缩放和 Shell 恢复。[实测记录](verification/2026-12-19-headless-26df588c.md) |
| `--headless --with-remote` | 合成器把离屏帧交给 Luma 采集程序 | 通过认证 RFB 操作桌面，服务端无需 Xvfb 和 x11vnc。[访问与恢复](verification/2026-12-19-headless-remote-681ee919.md) |
| `--host-wayland <socket>` | 已有 Wayland 桌面中的嵌套窗口 | 直接查看桌面并接收宿主传入的触控板手势。与远程模式互斥。 |

XWayland 位于应用接入侧，Xvfb 位于整个桌面的输出侧。两者可以同时存在。测试报告中的「原生输入」描述输入来源，物理显示器直出、GPU 帧时延、硬件编码和实体多屏仍需参考设备验收。

## 三、从 Dock 启动一个应用

以用户在 Dock 点击尚未运行的系统 Chrome 为例。Shell 负责表达用户意图，应用服务解析桌面条目，合成器确认这次交互，应用服务再执行对应计划。已经有可激活窗口时，Dock 可以直接请求合成器切换焦点。

```mermaid
sequenceDiagram
    participant S as Dock / Shell
    participant A as 应用服务
    participant C as 合成器
    participant B as 系统 Chrome
    S->>A: prepare_launch，指定桌面条目
    A-->>S: 返回计划标识和启动方式
    S->>C: shell_action，提交计划和本次输入凭据
    C-->>S: 接受请求并返回 launch_id
    S->>A: commit_launch，提交已接受的计划
    A->>C: 核对该计划的执行权
    C-->>A: 确认
    A->>B: 执行启动命令
    B->>C: 通过 Wayland 创建窗口
    A->>C: 核对并登记应用实例与窗口的归属
    C-->>S: 发布包含窗口归属的状态快照
```

应用身份使用桌面条目 ID 和实例标识。进程号、进程启动时间、窗口协议声明等用于核对归属。窗口标题相同的两个进程仍可分属不同实例。启动请求由 SQLite 日志去重，执行结果未知时保留记录，避免重试重复打开应用。[Shell 启动动作](../shell/launch_actions.py) · [合成器启动确认](../crates/luma-compositor/src/launch_intents.rs) · [启动日志](../scripts/application_journal.py)

### 3.1 进程间通信

| 接口 | 用途 |
| --- | --- |
| Wayland、xdg-shell 和 [Luma 扩展](../protocols/) | 传递窗口表面、输入事件和尺寸协商。专用扩展将 Shell 操作关联到一次真实输入，并支持窗口定位和文件夹投递。 |
| [control.sock](../crates/luma-compositor/src/control.rs) | 私有 Unix 套接字。客户端握手后取得合成器代次 `epoch`，按 `revision` 接收状态快照。普通消息使用 JSON 行，大快照经协商后按长度读取。 |
| [applications.sock](../scripts/application_service.py) | Shell 查询应用目录、准备启动计划、提交执行并接收结果。 |
| 会话 D-Bus | 处理应用激活、通知、菜单、输入法和 Portal 请求。网络、电源和蓝牙等宿主服务另由系统总线适配。[系统服务接入](../shell/system_bus.py) |

操作请求被接受后，窗口仍需完成映射或布局提交。诊断「点击后没有窗口」时，可依次检查启动计划、进程执行、窗口映射和应用归属。

## 四、桌面界面、文件和系统门户

**自有界面**使用 Python、PySide6、Qt Quick 和 QML。[共享设计参数](../ui/tokens.json)及[公共组件](../ui/Luma/)提供颜色、动效、标题栏和缩放边框。改 Dock 外观从 [Shell.qml](../shell/Shell.qml) 入手，改吸附、焦点或窗口平铺则进入[窗口布局](../crates/luma-compositor/src/window_layout.rs)和[平铺策略](../crates/luma-compositor/src/tiling.rs)。第三方应用的内部控件由应用自身绘制。

**Files 和设置**是独立应用。Files 把复制、移动、撤销等交给文件任务进程，把预览解码交给预览进程。设置通过偏好文件和服务接口调整桌面。输入法使用 Fcitx，终端使用 VTE，读屏使用 Orca 和 Speech Dispatcher，具体组合随版本及启动选项确定。[Files](../files/README.md) · [文件任务](../files/task_worker.py) · [预览](../files/preview_worker.py) · [系统设置](../settings/main.py)

**Portal** 为应用提供桌面服务。启用 `--with-portal` 后，应用向会话总线上的 `org.freedesktop.portal.Desktop` 发送请求。前端按接口转交 [Luma 后端](../scripts/portal_backend.py)，Luma 提供选择器、授权界面及合成器接入。

- **选择和打开文件**。文件选择器返回用户选定的位置。沙箱应用通过文档门户的 FUSE 视图取得获准文件。原版前端在需要选择处理程序时调用 Luma 的 AppChooser，拿到选择结果后负责实际启动。这条路径与第三节的 Dock 启动路径各有独立的回执和归属检查。[文件选择](../files/chooser.py) · [打开方式](../scripts/portal_open_uri.py)
- **屏幕共享**。启用 `--with-screen-cast` 后，用户选择窗口或输出，合成器提供授权范围内的帧，经文件描述符传给发布进程，再由私有 PipeWire 服务交给申请共享的应用。[ScreenCast](../scripts/portal_screencast.py) · [帧传递](../scripts/screencast_capture.py)

## 五、浏览器远程访问

桌面内的 Chrome 是运行在 Linux 主机上的应用。用户设备上的浏览器则加载 Luma 查看器。即使桌面内只打开 Files，查看器也能显示并操作整个桌面。

```mermaid
flowchart TB
    Core["Luma 合成器"] --> Host["Xvfb 宿主窗口"]
    Host --> Capture["原版 x11vnc 只读采集"]
    Capture -->|RFB 经 Unix 套接字| Gateway["Luma 网关"]
    Core -->|离屏输出，密封内存帧| Direct["Luma 采集程序与原版 LibVNCServer"]
    Direct -->|RFB 经 Unix 套接字| Gateway
    Gateway -->|WebSocket 画面| Viewer["浏览器查看器与 noVNC"]
    Viewer -->|键鼠、文本、尺寸请求| Gateway
    Gateway -->|校验控制租约后提交输入| Core
    Host -.-> Video["可选视频进程"]
    Video -.->|WebRTC / VP8| Viewer
```

1. **画面**。默认链路通过 x11vnc 读取宿主窗口。离屏模式由合成器按需交出最终画面，包含锁屏保护。Luma 采集程序比较相邻两帧的分块，把变化区域交给 LibVNCServer。两种方式共用本机回环网关，浏览器通过认证后才能接通采集端。[帧传递](../crates/luma-compositor/src/winit/frame_export.rs) · [采集程序](../remote/headless_capture.c) · [网关](../remote/gateway.py) · [查看器](../remote/viewer.js)
2. **输入与重连**。网关从 RFB 消息中分离键鼠事件，将输入交给合成器。断线后先释放旧连接持有的输入，再允许新连接接管。浏览器重连可以继续使用原来打开的窗口。[RFB 消息处理](../remote/rfb_capture.py) · [远程输入](../crates/luma-compositor/src/remote_seat.rs)
3. **尺寸适配**。查看器依据视口和设备像素比请求尺寸与缩放，合成器更新逻辑输出，应用按新配置提交缓冲。查看器还要等到对应尺寸的画面到达，才能按新坐标映射指针。[查看器尺寸协调](../remote/viewer.js) · [输出配置](../crates/luma-compositor/src/winit.rs)
4. **可选通道**。WebRTC 视频目前依赖 X11 宿主窗口，启用后可传送 VP8，保留 RFB 回退和控制连接。声音和麦克风通过会话私有 PulseAudio 设备接入。文件交换、剪贴板和音频分别启用。[视频](../remote/remote_video.py) · [音频](../scripts/remote_audio.py) · [文件交换](../scripts/remote_files.py)

## 六、持久化与故障恢复

每次启动都有独立运行目录，保存 `session.json`、组件日志和诊断记录。指定 `--session-profile` 后，用户配置、数据和状态分别映射到该配置目录的 `config`、`data`、`state`。同一配置目录由一个会话独占。缓存和运行时套接字随本次会话管理。[配置目录](../scripts/session_profile.py)

| 故障范围 | 恢复行为 |
| --- | --- |
| Shell 退出 | 会话管理器重启 Shell。合成器和应用继续运行，新 Shell 重新注册并订阅现有窗口和通知。 |
| 远程连接断开 | 回收控制租约，保留主机会话。网关或采集进程故障由会话管理器单独监督。[远程监督](../scripts/remote_exporter.py) |
| 合成器、私有显示或会话总线退出 | 持久会话可用 `--recover-core` 重建一代会话，60 秒内最多重启两次。恢复的是配置和可重开的内容，旧 Wayland 连接随上一代结束。[核心恢复](../scripts/core_recovery.py) |
| 重开应用和文档 | `--restore-apps` 和 `--restore-documents` 分别控制支持的应用和文件重开，恢复范围取决于已保存的记录。[应用恢复](../scripts/application_recovery.py) · [文档恢复](../scripts/document_recovery.py) |

## 七、版本与第三方组件边界

[releasectl.py](../scripts/releasectl.py) 从指定 Git 提交装配独立版本包。构建复用 [Cargo 缓存](../scripts/build_release_cargo.py)，装配后用 `bundle.json` 记录提交、内容摘要和可选组件。启动时选定一个版本，激活或回退对后续启动生效。

| 版本 | 实际配置 |
| --- | --- |
| 默认体验包 `candidate-bc8400f` | 使用系统浏览器、Debian 原版 VNC 和 noVNC，Portal 沿用该包封存的历史实现。[默认版验收](verification/2026-12-10-default-stock-vnc-bc8400f.md) |
| 开发候选包 `candidate-3e8a0d20` | 使用系统浏览器、原版 VNC 和 Portal 1.22.1，清单包含 VTE、Backports Fcitx、Orca、远程视频和屏幕共享运行时。各项能力按会话选项启用。[候选版验收](verification/2026-12-10-portal-path-hints-3e8a0d20.md) |
| 开发候选包 `candidate-681ee919` | 新增可选离屏输出和直接采集，保留原来的 Xvfb 路径。[离屏与远程回归](verification/2026-12-19-headless-remote-681ee919.md) |
| 开发候选包 `candidate-5a2865b5` | 离屏模式切换键盘布局时保留采集进程，重新建立远程输入连接。支持系统 Chrome 的窗口归属和窄屏 Dock。[合包复验](verification/2026-12-19-dock-5a2865b5.md) |

新增兼容逻辑放在 Luma 自有代码中，浏览器通过标准桌面入口、Wayland 和 Portal 接入。存量依赖仍在迁移。该提交的构建锁记录 Smithay 66 个补丁、winit 4 个、smithay-client-toolkit 1 个、Qt 22 个。系统设置等应用已使用原版 Qt，Shell 仍依赖固定的 Qt 输入接口。补丁数量按构建锁统计，单个进程实际加载的组件取决于启动配置。[依赖迁移记录](research/06-upstream-dependency-migration.md) · [Rust 依赖](../Cargo.toml) · [Qt 运行时](../scripts/qt_runtime.py)

核对某次体验时，先用 `python3 scripts/releasectl.py status` 查看默认和回退版本，再从该次运行的 `session.json` 确认实际组件与输出环境。各阶段软件回归按封存包记录，单项进度和未通过条件见[功能台账](progress/features.csv)。
