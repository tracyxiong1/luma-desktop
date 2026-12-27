# Luma Qt 输入桥

固定 Qt/PySide 6.11.3，重建本项目使用的 QtGui、QtWaylandClient 与 xdg-shell integration plugin。Core、DBus、Quick、PySide 绑定及其它平台插件继续使用匹配的 wheel；原 wheel 和宿主 Qt 文件保持原安装。QtGui 的 AT-SPI 按键复制需要受控携带原始凭据，因此构建范围从 WaylandClient 扩展到 Gui；第六补丁继续扩展到第三产物 xdg-shell 插件。

`source.json` 锁定 Qtbase 源码、SDK、Vulkan-Headers、补丁的顺序及 SHA-256 和字节数，也记录每个修改后源文件的摘要。私有 XML 必须与 `protocols/luma-shell-input-v1.xml` 完全一致。第五补丁连接 QtGui 的受控复制与 Wayland 输入桥。运行结果和构建失败分别保留在[复制链路验证](../../docs/verification/2026-11-06-m1-atspi-key-copy.md)。早期范围见 [QtWayland 凭据验证](../../docs/verification/2026-11-06-m1-qt-wayland-receipts.md)。

## 构建与运行校验

执行 `scripts/bootstrap-qt-wayland.sh`，或加 `--no-activate` 先生成候选。脚本在 `.local/qt-wayland-builds/build-*` 新建干净源码、SDK、依赖、工具、构建与运行目录，依次应用固定补丁，以 `--fuzz=0` 拒绝模糊应用。构建日志、退出码、补丁清单和构建前来源记录留在该目录；失败目录保留。

构建前后核对完整源码、私有 SDK/依赖树、补丁、协议、构建脚本、编译工具及 wheel Qt/Quick/PySide/Shiboken 库。封存前还检查 Gui feature、三产物既有动态导出及对象符号尺寸、SONAME 和必需桥接入口。早期候选曾因 Vulkan 头过旧缺少19个原有导出；该反例已加入封存拒绝检查。符号和 feature 检查之后仍须运行实际应用回归。

构建清单 `runtime/build.json` v5 绑定三份 Qt 产物和一份 Luma 辅助库。默认构建会将本项目的 `.local/qt-wayland` 指向新目录。使用 `--no-activate` 可以独立构建，再用 `LUMA_QT_RUNTIME_PREFIX` 对候选运行验证。启用前检查本用户可读的进程映射，旧项目 Gui、WaylandClient 或 xdg-shell 插件仍在使用时拒绝切换，无法读取的映射单独记录。旧版本保留在原目录。首次替换实体目录时保留 `previous-runtime`。每个封存包使用自己的脚本和库。

`qt_runtime.prepare()` 在启动前固定一次解析后的运行目录，校验构建清单、源锁、协议和四份产物。更换开发入口不影响已经启动的会话及其 Shell 重启。会话元数据记录来源、构建清单、库和协议摘要。新构建需要运行实际应用回归，符号校验无法证明跨版本兼容。

PySide 扩展自带的 `DT_RPATH` 会优先选择 wheel Gui，仅设置 `LD_LIBRARY_PATH` 不足以替换它。`prepare()` 为自有 Qt 环境提供精确 `LUMA_QT_GUI_LIBRARY`、`LUMA_QT_GUI_LIBRARY_SHA256`、`LUMA_QT_XDG_SHELL_PLUGIN` 和 `LUMA_QT_XDG_SHELL_PLUGIN_SHA256`；Shell、Files、Notes 与 Qt 测试入口在导入 PySide Gui 前调用 `preload_python_gui()`。它校验绝对路径、实际摘要和已映射库，再通过 `RTLD_GLOBAL | RTLD_NOW` 加载；已加载不同 Gui 或 xdg-shell 插件时拒绝继续；插件搜索路径仅加入同一已校验 prefix。此机制不使用 `LD_PRELOAD`，普通非 Qt 子进程不会因继承这些变量而加载 Qt。应用服务使用公共应用环境，内置 Notes 与 Files 的 desktop 命令显式携带会话固定的 Qt 选择，外部 PySide 应用使用自己的库。调用者原有的 loader 环境仍按既有行为透传。`upstream` 模式移除选择，让诊断用应用使用 wheel；产品 Shell 仍明确选择项目库。

## 输入凭据接口边界

第四补丁按实际设备、surface、serial、code/state 一次匹配私有输入元数据，并把不变的 64 位 receipt 放入实际 WSI 对象。仅 `LUMA_SHELL_INPUT_RECEIPTS=1` 启用 feed；必须在 Qt 初始化前明确设置。`qt_runtime.prepare()` 返回的环境清除该变量；启动器清除公共环境的该变量，再为 Shell 和内置 Files 单独设置。Notes 的 `--demo` 入口再次清除继承值。`--qt-wayland upstream` 仅改变诊断用应用的库；Shell 始终使用固定产品库，清单通过 `shell_qt_build` 单独记录。

产品 `src/luma/shell/input_receipts.py` 在完整 App 构造后安装桥，通过 `RTLD_NOLOAD` 连接已加载的库，并用 `finally` 配对 notify 作用域。作用域故障停止捕获并退出；启动故障不进入主循环。Shell 首次 hello 的 core epoch 固定到进程生命周期，变化时退出交给监督器重启。产品 Dock 现有应用左键已消费完整手势；其余旧动作入口继续迁移，范围见[动作消费验证](../../docs/verification/2026-11-06-m1-shell-actions.md)。

第五补丁只在 QtGui 实际 AT-SPI 复制点调用已安装的 factory，按源 QKeyEvent 对象的有效 notify 作用域取得 receipt。复制对象拥有不变 receipt、原接收者 QPointer、30秒附加寿命与单次根派发认领；同步转发只沿同一活事件对象传递。最多256个活载体，核心仍按最初宿主按下时间和来源复核。QtGui 的异步队列在 Shell factory 安装时限128项，回复与具体请求关联并按原顺序派发；消费、目标销毁、适配器销毁均释放事件，完成后断开对应销毁连接。容量不足不借用新凭据，也不转为原生辅助技术动作。

C ABI 包括 `luma_input_install`、`luma_input_begin_notify`、`luma_input_end_notify`、`luma_input_current_receipt`、`luma_input_disabled`、`luma_input_diagnostics` 和 `luma_input_remove`。调用方必须遵守：

- App 构造及安装前 notify 全部返回后，在 GUI 线程安装；每个 App 生命周期只安装一次。该约束由集成方遵守，C API 没有重装 generation 协议。
- Python notify 用 `finally` 配对 begin/end；非 GUI 线程捕获为零，scope 错位永久关闭捕获。64 位值以十进制字符串进入 QML。
- 产品 handler 与 App/进程同寿命，不做热移除。若独立探针需要移除，只能在终止阶段、停止输入并清空 frame、Tagged WSI 和活 notify 后操作。`remove()` 即使返回 false 也可能已经移除，不能用返回值推导仍在安装。
- feed 或注册失效不会改写已排队的旧 receipt。非零 capture 只说明原始来源；动作授权仍须由核心 ledger 验证来源、时效及手势。

第六补丁在准确popup对象的一次opening中保存原descriptor，由contentItem.windowChanged绑定准确QWindow，插件发送v2绑定后才发grab。七个popup C ABI包括capture、trigger查询、begin_input、begin_accessible（原generation及invocation）、bind_window、cancel、release_capture；capture handle与核心receipt ID不同。运行范围与未归因AT超时见[popup授权验证](../../docs/verification/2026-11-14-m1-popup-authority.md)。

第七补丁接收 manager v3 的 `popup_context` 事件。`luma_popup_context_v1(popup, opening)` 只查询原 popup QObject 和原 native opening 对应的准确角色，事件到达前返回0；关闭、隐藏、角色/对象销毁或 manager 退役后不再返回旧 context。pending opening 与 live bound role 共用64个槽；只有 capture/pending 沿原输入30秒到期，已经成功打开的活菜单不受该 press TTL 限制。bound 侧车不保留 receipt/press serial，context只表示原UI身份，NativeAT动作仍须核心检查新invocation、原generation、角色/来源及focus顺序；查询结果不是新的物理权限。该接口与菜单动作的运行验收单独记录，不能用前轮popup打开证据替代。

第八补丁将 manager/keyboard feed 升至 v4，匹配原 feed、真实 root surface 和 `wl_keyboard.enter` serial 上的新 Dock entry。`luma_dock_entry_observe_v1(root, receiver)` 绑定准确 QWindow/QObject；真实 enter 完成 focus flush 后，直接通知 `nativeDockEntry(qulonglong notice)`。`luma_dock_entry_consume_v1(root, notice, &shell_generation, &entry_generation)` 只消费这个原 handle 一次，不能查“当前入口”；`unobserve_v1(receiver)` 取消观察。后续真实输入、leave、服务端 revoke 和对象/feed 生命周期使未消费通知失效。通知本身不提供 key receipt 或应用激活许可。

原生通知与外层 QInputEvent 的 receipt 隔离：DirectConnection 前保存并清零当前 descriptor，返回时仅在原 notify scope、对象、weak feed、时效及 bridge 均有效时恢复。Shell 登记 ACK 前仅有界保留原 handle，不能为晚到通知重签新入口。重复有效快捷键和普通 popup 返回没有新 entry，不重置局部选择。具体构建、实际 Native/Remote、嵌套与浏览器范围见[Dock 原生入口验证](../../docs/verification/2026-11-14-m1-dock-entry.md)。

当前只验证单 seat。定时重复键为零；Popup.Window对应物理/显式NativeAT入口已有分项证据，Shortcut/Override完整矩阵、IME虚拟输入及任意辅助技术来源仍待验收。AT-SPI 按键复制和显式 Native AT Press 是不同路径，运行范围分别记录。输入trace上限为8192条，popup trace上限为1024条，notify 栈与 Qt WSI 队列没有新增硬上限。普通应用回归、异步队列夹具和实际凭据动作检查各自保留范围；GPU和物理呈现需独立验证。

第九补丁增加项目内属性 `_q_waylandPopupPosition`，值为原生父窗口内容坐标系中的 `QPoint`。存在有效值时，保留实际控件的合法 anchor_rect，采用左上锚点和右下 gravity，并用 xdg_positioner.offset 表达目标左上角与锚点的距离。没有该属性时沿用上游布局。输出边界约束仍由合成器处理。

Shell 在准确 contentItem.windowChanged 所给出的隐藏 Popup QWindow 上、原生 opening 绑定前设置该属性；复用窗口时重新设置或移除。位置属性不提供 Shell 身份、输入 receipt、popup context 或焦点权限，原 transient parent 和输入窗口匹配检查保持。顶部栏指针菜单和 Dock 键盘菜单分别保留各自父窗口。实际候选构建与运行结论由后续菜单验证记录给出。

第十补丁将原生入口观察器扩展为最多8组准确QWindow/receiver登记，供Dock与菜单栏分别使用。沿用v4的原root surface、enter serial、feed和generation字段及既有C ABI名称，协议描述明确root可为Dock或菜单栏。通知保存观察器的单调登记代次；消费仍检查原root/receiver、实际focusWindow、surface、平台对象和feed。

同一root/receiver重复登记保持幂等，同root更换receiver或同receiver更换root均拒绝。销毁或注销一组只撤销其通知并断开其销毁钩子；未匹配的pending metadata清空，防止旧enter附着到新观察器。bridge故障/退出仍清除全部。该实现只验收单seat，不能将8组根登记容量解释成多seat支持。

菜单栏由独立receiver消费原生通知，再发panelRootEntered选择首控件。Super+F2由Core的完整fresh Super前缀直接选择可信菜单栏，Super+F6继续选择Dock；快照仅记录typed panel，不触发入口焦点。实际键盘、全屏、Shell替换与独立offscreen生命周期的验证范围分别记录。


## Python 通知与 QML 加载线程

v4 的补丁 0012 曾由 Qt WaylandClient 导出 `luma_input_deliver_notify_v1`。它仅供历史构建复验。v5 从[现役清单](source.json)移除 0012，改用 [Luma 的独立辅助库](../../shell/gui_notify.cpp)。`libluma-gui-notify.so.1` 只链接 QtCore 和 QtGui，唯一导出 `luma_gui_notify_v1`。它校验当前应用对象，调用公开的 `QGuiApplication::notify` 基类方法。

Shell 和 Files 从已校验的 QtGui 同级目录加载辅助库，核对 `LUMA_GUI_NOTIFY_SHA256`、文件身份和实际映射。Python 通过 `ctypes.CDLL` 调用时释放 GIL，允许 QML 加载线程继续分发事件。GUI 线程在调用前后配对凭据作用域，工作线程只转发通知。构建前缀验证和[加载线程复验](../../scripts/verify-gui-notify.py)都通过后，再检查原生与远程交互。

## 已销毁表面的迟到凭据

补丁 0013 处理输入凭据排队期间，客户端先销毁原 `wl_surface` 的情况。libwayland 随后可能把事件的对象参数解码为空；Qt 私有 `fromWlSurface` 不接受空参数。桥接回调先检查目标，仅在原 Qt surface 仍存在时保留非零凭据。缺少目标时保留一次无授权的 pending 项，后续原生事件不能继承旧凭据，重复元数据仍按碰撞处理。

使用 `python3 scripts/verify-receipt-surface-retirement.py` 验证真实 Core 输入先于原客户端表面销毁、原 libwayland 队列迟到分发与进程退出。添加 `--recreate-surface` 验证同进程新 Core 窗口和新输入；`--remote-input` 使用真实 RFB 输入。夹具暂停、销毁和重建的均为它自己启动的 Files，不调用伪造输入凭据或 Core 接受接口。

## 重新进入 Wayland 窗口后的首个移动

补丁 0014 记录被 Qt 接受的 Wayland 进入事件所对应的窗口和坐标。重新进入后，若原始移动恰好回到离开前最后一次移动的坐标，Qt 会结合进入坐标判断这次移动是否真实改变了位置。窗口退出、销毁或处理移动时释放该记录。按下、释放和双击沿用既有位置缓存及分发流程。

运行 `python3 scripts/verify-pointer-enter.py` 检查实际 Wayland 消息、QWindow 移动事件与标准按钮的渲染颜色。加 `--remote-input` 可检查 RFB 输入。[旧、新构建对照](../../docs/verification/2026-11-19-m1-qt-pointer-enter.md)

## 首次通过辅助技术打开弹窗

补丁 0015 让 xdg-shell 插件在 Shell 尚未收到键盘或鼠标输入时，识别当前 QWindow 上待消费的显式辅助技术 opening。Qt 仍要求有效的 transient parent。私有桥随后消费准确 opening 并发送 `bind_accessible_popup` 和零序号 `xdg_popup.grab`，由合成器校验注册代次、调用编号、seat 和原角色。普通 Qt 客户端沿用上游的输入设备要求。

## 指针拖动起点

补丁 0016 记录当前指针抓取的首次按下序列号。指针仍在起始窗口、按钮仍按住且没有活动触摸焦点时，拖放请求使用该序列号。其他输入沿用 Qt 的现有路径。焦点失效或拖动结束时清除记录。[真实 Wayland 对照](../../docs/verification/2026-11-23-m1-file-folder-row-drop.md#指针按下后再按-shift)

## 列表选中状态

补丁 0017 允许 Files 列表自行发布列表级的选区通知。Linux AT-SPI 桥通过列表属性识别此行为，继续公布每条变化行的选中状态。Files 随后对整个选区发布一次 `SelectionWithin`。

迁移核对使用锁定的 Qt 6.11.3 源码。原版 Linux AT-SPI 桥的 `StateChanged` 分支不发送 `selected` 变化。原版 `Selection` 事件会同时为每行发出选中状态和列表通知，`SelectionWithin` 事件只发布列表通知。迁移后仍须以真实 AT-SPI 验证每条变化行的状态事件和全部行变化后的一次列表通知。

## 文本光标事件

补丁 0018 在 Linux AT-SPI 桥合并 Qt Quick 对同一对象、同一光标位置的重复通知。第一条事件立即发送。队列回调和焦点切换都会清除本轮的匹配记录，移开后返回原位置会再次报告。

## 标准公告的监听状态

历史补丁 0019 曾在 Qt 的 AT-SPI 桥记录公告订阅。当前由 [Luma 应用侧](../../scripts/atspi_announcements.py)通过 AT-SPI 注册表跟踪 `Object:Announcement`，Files 根据订阅状态选择反馈方式。普通对象事件订阅仍可读取文件列表和可聚焦的结算文字。

## 已显示窗口的父窗变更

补丁 0020 让当前 xdg-toplevel 响应 `QWindow::transientParentChanged`，可给仍显示的对话框清除或更换父窗。QtGui 同时重新核对受活动模态影响的顶层窗口，并拒绝循环父窗关系。xdg-popup 仍使用创建时的父窗。[Qt QWindow API](https://doc.qt.io/qt-6/qwindow.html#transientParent-prop) · [模态验证](../../docs/verification/2026-11-06-m0-modal.md#qt-已显示对话框的父窗变更)

## 独立弹窗的无障碍树

补丁 0021 让可见的独立弹窗进入应用的无障碍树。弹窗需要有瞬态父窗，其无障碍对象也需要将应用报告为直接父节点。已经隶属于其他窗口的菜单保留原有层级。弹窗关闭后会从应用子节点中移除。[弹窗树与读屏验证](../../docs/verification/2026-11-20-m3-gtk-menu-state.md#独立弹窗进入无障碍树)
