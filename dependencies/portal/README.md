# 门户运行依赖

Luma 的 Qt Quick 门户后端使用独立 Python D-Bus 运行时，前端和 Document Portal 来自 Debian 的 xdg-desktop-portal。准备过程在仓库 `.local` 中下载、校验、解包和编译，宿主桌面服务继续使用自身配置。

## 准备和检查

```bash
python3 scripts/bootstrap-portal.py
python3 scripts/portal_frontend.py
python3 scripts/portal_sandbox.py
python3 scripts/bootstrap-portal.py --check
python3 scripts/portal_frontend.py --check
python3 scripts/portal_sandbox.py --check
scripts/run-session.sh --with-portal
scripts/run-session.sh --with-document-portal
```

默认 bootstrap 准备依赖，默认 build 校验并按需构建门户可执行文件。`--with-portal` 启用 FileChooser、Settings、Screenshot，以及 OpenURI 接口的外部链接、OpenFile 和 OpenDirectory。`--with-document-portal` 隐含 `--with-portal`，并启用 FUSE 文档导出。

OpenURI 和 OpenFile 的 D-Bus 处理器通过 `busctl` 在本会话的私有总线上启动并接收 `Open` 调用。系统仍按桌面条目选择默认处理器或显示选择器。[D-Bus 门户验证](../../docs/verification/2026-11-20-m1-portal-dbus-open.md)

应用打开请求的读取端由前端传给后端和执行服务。请求关闭或调用方退出时，前端关闭写入端，执行服务据此拒绝尚未交付的内容。[请求撤销验证](../../docs/verification/2026-11-20-m1-portal-open-cancellation.md)

`source.json` 锁定 dbus-next 0.2.3 的纯 Python wheel、下载地址、SHA-256 和 30 个文件。安装器先验证 wheel，再逐文件核对，发布只读 `.local/portal-runtimes/<wheel-sha256>`；保留 MIT 许可证和元数据。

`frontend.json` 锁定 Debian 12 amd64 的 xdg-desktop-portal 1.16.0-2，以及 libjson-glib、libpipewire、libfuse3 和 fuse3 共五个包的版本、归档摘要、74 个文件或链接。运行库及 fusermount3 来自该锁。发布目录为 `.local/portal-builds/<lock-sha256>`，去除 setuid 权限并保留包内版权和文档。

`frontend-source.json` 锁定同版本的 Debian 源码、编译 SDK、Luma 补丁和三个成品摘要。本地构建使用 Debian 12 amd64 工具链。前端、Document Portal 和 Permission Store 发布到 `.local/portal-builds/source-<lock-sha256>/`。启动时核对三个文件的摘要和权限。[授权持久化验证](../../docs/verification/2026-11-20-m1-screenshot-portal.md#文档授权的持久化)

`modern-source.json` 锁定原版 Portal 1.22.1、GLib 2.86.5、附加 Debian SDK 和 42 个运行文件。Debian 12 amd64 工作区可显式启用该版本。源码和软件包经摘要校验后编译，启动时复核运行文件摘要和权限。Portal 通过相对 ELF 搜索路径加载专用库。图标和声音校验由原版 Bubblewrap 运行，Luma 只添加只读运行库挂载。[常规入口复验](../../docs/verification/2026-12-10-stock-portal-1.22.1.md#工作区常规启动)

```bash
python3 scripts/portal_frontend.py --upstream-version 1.22.1
python3 scripts/portal_frontend.py --upstream-version 1.22.1 --check
scripts/run-session.sh --upstream-portal-version 1.22.1
```

启用原版 Document Portal 时在会话命令增加 `--with-document-portal`。原版 1.18.4 的对照命令为 `python3 scripts/portal_frontend.py --upstream` 和 `scripts/run-session.sh --with-upstream-portal`。

真实 Flatpak 会话可使用 `scripts/run-session.sh --upstream-portal-version 1.22.1 --with-flatpak-document-portal`。该入口在每次会话的私有挂载命名空间内建立标准运行路径，文档 URI 从该路径发出。会话控制仍通过 `session.json` 中的独立 `runtime` 目录访问，应用运行路径记录在 `xdg_runtime_dir`。Flatpak 应用从 Luma 会话内启动。[标准路径与实际应用复验](../../docs/verification/2026-12-10-stock-portal-1.22.1.md#常规会话中的-flatpak-文档授权)

`sandbox.json` 为真实沙箱验证另锁定 bubblewrap `0.8.0-2+deb12u1` 和 xdg-dbus-proxy `0.1.4-3+deb12u1` 两个包与 18 个文件，发布只读 `.local/portal-sandboxes/<lock-sha256>`。sysctl 文件只作为包内容保留，不安装或应用。验证不使用宿主 PATH 中同名工具，不安装 Flatpak。

精确归档仍需 APT 源提供；摘要校验不等于最新性或完整安全验收。程序还使用宿主 GLib/GIO、libc、libcap 等库，当前部署不构成完整密封运行时。

## 运行模式

普通模式在自身 D-Bus 上运行 permission store、FileChooser backend 和标准 frontend。backend 提供 OpenFile、SaveFile、SaveFiles，报告 version 2；包含过滤器、附加选择、多选和目录选择。变更方法只接受本会话标准 frontend 的实际 owner。

公开 FileChooser 接口报告 version 4。OpenFile、SaveFile 与 SaveFiles 可从应用提供的 `current_folder` 打开。SaveFile 的有效 `current_file` 同时指定目录和文件名。前端通过调用应用自己的文档视图解析沙箱路径。文件和目录提示只影响选择器的起始位置，最终位置仍由用户确认。[初始目录验证](../../docs/verification/2026-11-16-m2-file-chooser.md#按应用提示打开初始目录) · [保存位置验证](../../docs/verification/2026-11-16-m2-file-chooser.md#恢复保存窗口的文件和目录)

文档模式通过 `run-session.sh` 进入私有用户／挂载命名空间，再创建本会话 D-Bus；已处于兼容的私有命名空间时复用该映射。内部 UID 0 仅映射当前调用用户，挂载传播为 private。它不授予宿主 root 权限；该模式需要可用的 user namespace、`/dev/fuse` 和 FUSE 挂载能力。普通应用应由该独立会话启动，以使用兼容的 D-Bus UID 映射与文档视图。直接运行 Python 入口而缺少所需命名空间会拒绝启动。

启动器先核对 Document Portal PID 的总线所有权、GetMountPoint 和实际 `fuse.portal` 挂载，再启动 FileChooser frontend。文档服务退出时，监督器停止原后端并等待原挂载退役，再启动锁定版本的文档服务和后端。替代挂载就绪后，重开的沙箱应用可以使用已保存的授权。旧沙箱进程仍绑定已断开的挂载。故障空档内导出失败会返回失败码并清空返回的 URI。[崩溃恢复验证](../../docs/verification/2026-11-18-m2-document-portal.md#文档服务崩溃后的重新挂载)

显示编号锁使用映射前的同一用户协调键，并跨命名空间继承 `LUMA_DISPLAY_LEASE_UID`。目录和文件的实际所有权检查仍使用当前命名空间 UID；协调键不作为身份凭据。原生会话、文档会话和浏览器夹具在 X socket 出现前也共享保留锁。

会话退出时先等待自有进程退出，再检查原挂载已移除。若仍存在，只对匹配原身份的私有 FUSE 挂载执行卸载。Document Portal 在返回成功前原子写入持久授权，Permission Store 的 Documents 表提供只读查询。通过公共 Documents API 授权或撤销。重开同一会话配置时读回已保存的授权与撤销，临时授权随原挂载退出。

## 实际授权验证

```bash
python3 scripts/verify-file-chooser.py --document-portal
python3 scripts/verify-file-chooser.py --document-portal --remote-input
python3 scripts/verify-display-lease-namespace.py
```

验证器使用真实 bubblewrap 根目录、PID/网络等命名空间、零有效 capabilities、只读 `/.flatpak-info`，以及只允许公共 Desktop/Documents 的真实过滤代理。原宿主路径不挂入客户端；客户端的文档目录只绑定 `by-app/<app-id>` 视图。标准 frontend 从代理原进程的实际根目录识别应用，不由测试注入授权结果。客户端经公共 FileChooser 请求，用户输入由真实 Qt 窗口／RFB 产生，再实际读取或创建返回的 FUSE 文件；另核对系统 Documents 的 Info/List 和撤销结果。

FileChooser 接收真实 Wayland 父窗口句柄。模态选择器仅阻止发起窗口的输入，确认或取消后恢复焦点。非模态请求仍归属原窗口，父窗口可继续操作。[Wayland 父窗口验证](../../docs/verification/2026-11-16-m2-file-chooser.md#wayland-文件选择器父窗口)

FileChooser 也接收 `x11:<XID>`。当会话 D-Bus 调用进程和合成器核验的 XWayland 窗口所有者匹配时，Wayland 选择器使用该 XWayland 窗口作为父窗口。所有者无法核验时会打开独立选择器。[XWayland 父窗口验证](../../docs/verification/2026-11-16-m2-file-chooser.md#xwayland-文件选择器父窗口)

验证范围覆盖使用 Flatpak 兼容元数据的隔离客户端。完整 Flatpak／第三方应用、恶意同用户进程、所有沙箱和权限矩阵、完整模态矩阵、AT/Orca 与资源预算仍开放。Settings、Screenshot、外部链接 OpenURI、OpenFile 和 OpenDirectory 已有分项验证。[目录定位验证](../../docs/verification/2026-11-20-m1-portal-open-directory.md)

工作区可用 `--with-screen-cast` 启用标准单屏共享。授权后创建本次专用的 PipeWire 媒体图。原生和认证 RFB 已验证请求与会话关闭、应用断开、门户退出后恢复以及锁屏撤销。[ScreenCast 验证](../../docs/verification/2026-11-25-m1-screencast-portal.md)

## 来源

- [dbus-next 发行](https://pypi.org/project/dbus-next/0.2.3/)与[服务 API](https://python-dbus-next.readthedocs.io/en/latest/high-level-service/index.html)
- [FileChooser backend](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.impl.portal.FileChooser.html)与[Documents](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.Documents.html)
- [Debian xdg-desktop-portal 包](https://packages.debian.org/bookworm/xdg-desktop-portal)、[bubblewrap](https://packages.debian.org/bookworm/bubblewrap)和[xdg-dbus-proxy](https://packages.debian.org/bookworm/xdg-dbus-proxy)
