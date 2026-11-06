# Luma Qt Wayland Client

固定 Qt/PySide 6.11.3，仅重建本项目使用的 QtWaylandClient。宿主 Qt、PySide wheel、QtGui/Quick 与 wheel 的平台插件保持原安装；本组件依赖它们的固定私有 ABI。

`source.json` 锁定 Qtbase 源码、SDK、四个补丁的顺序及 SHA256/字节数，并锁定第四补丁后的八个源文件。第四补丁使用已验证候选的原字节；其中私有 XML 必须与 `protocols/luma-shell-input-v1.xml` 完全一致。候选运行范围和历史失败见 [QtWayland 凭据验证](../../docs/verification/2026-11-06-m1-qt-wayland-receipts.md)。

## 构建与运行校验

执行 `scripts/bootstrap-qt-wayland.sh`。脚本在 `.local/qt-wayland-builds/build-*` 新建干净源码、构建与运行目录，依次应用固定补丁，以 `--fuzz=0` 拒绝模糊应用。构建日志、退出码、补丁清单和构建前来源记录留在该目录；失败目录保留。

构建前后核对完整源码树摘要、补丁结果、协议、构建脚本、编译工具、QtGui 私有头、wheel Qt/Quick/PySide/Shiboken 库。通过后生成 `runtime/build.json`，再将 `.local/qt-wayland` 指向新运行目录。启用前拒绝可读进程映射中仍加载的项目库；同用户受保护服务的不可读 maps 单独记录，不能把此检查解释为全系统进程可见性。更新前仍需结束自有验证会话。首次替换旧实体目录时将其保留为该构建下的 `previous-runtime`；后续旧构建目录同样保留，不原地覆盖正在加载的 ELF。没有进行字节级可复现构建或 Qt ABI 跨版本兼容承诺。

`qt_runtime.prepare()` 在启动前固定一次解析后的运行目录，再校验该目录的构建清单、产品源锁、协议和实际库摘要；过期构建需要重新构建。返回的搜索路径保持这个固定目录，因此后续入口切换不会改变本会话或 Shell 重启加载的版本。运行 metadata 记录实际库、来源树、构建清单、各补丁和协议的摘要。构建封装用于识别项目内的版本混用，不替代对本地工作区或操作系统的信任。共享 SDK 和工具解包目录仍要求串行构建。

## 输入凭据接口边界

第四补丁按实际设备、surface、serial、code/state 一次匹配私有输入元数据，并把不变的 64 位 receipt 放入实际 WSI 对象。仅 `LUMA_SHELL_INPUT_RECEIPTS=1` 启用 feed；必须在 Qt 初始化前明确设置。`qt_runtime.prepare()` 返回的环境清除该变量；启动器也清除公共环境，仅为 Shell 设置。Notes 的 `--demo` 入口再次清除继承值。`--qt-wayland upstream` 仅改变诊断用应用的库；Shell 始终使用固定产品库，清单通过 `shell_qt_build` 单独记录。

产品 `shell/input_receipts.py` 在完整 App 构造后安装桥，通过 `RTLD_NOLOAD` 连接已加载的库，并用 `finally` 配对 notify 作用域。作用域故障停止捕获并退出；启动时发生的故障也不会进入主循环。Shell 首次 hello 的 core epoch 固定到进程生命周期，变化时退出交给监督器重启。当前按钮动作尚未消费这些凭据，旧跨 lease 请求故障仍未关闭。实际验证及失败记录见 [Shell 输入桥验证](../../docs/verification/2026-11-06-m1-shell-input-bridge.md)。

C ABI 包括 `luma_input_install`、`luma_input_begin_notify`、`luma_input_end_notify`、`luma_input_current_receipt`、`luma_input_disabled`、`luma_input_diagnostics` 和 `luma_input_remove`。调用方必须遵守：

- App 构造及安装前 notify 全部返回后，在 GUI 线程安装；每个 App 生命周期只安装一次。该约束由集成方遵守，C API 没有重装 generation 协议。
- Python notify 用 `finally` 配对 begin/end；非 GUI 线程捕获为零，scope 错位永久关闭捕获。64 位值以十进制字符串进入 QML。
- 产品 handler 与 App/进程同寿命，不做热移除。若独立探针需要移除，只能在终止阶段、停止输入并清空 frame、Tagged WSI 和活 notify 后操作。`remove()` 即使返回 false 也可能已经移除，不能用返回值推导仍在安装。
- feed 或注册失效不会改写已排队的旧 receipt。非零 capture 只说明原始来源；动作授权仍须由核心 ledger 验证来源、时效及手势。

当前只验证单 seat。定时重复键为零；Shortcut/Override、Popup.Window 的凭据、IME 虚拟输入和 AT-SPI 来源尚未验收。trace 上限为 8192 条，notify 栈与 Qt WSI 队列没有新增硬上限。普通应用兼容回归不代表凭据动作消费或跨 lease 的完整修复，GPU 和物理呈现仍需独立验证。
