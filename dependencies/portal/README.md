# FileChooser 门户运行依赖

Luma 的 FileChooser 后端采用独立纯 Python D-Bus 运行时，前端采用用户目录中的标准 xdg-desktop-portal。所有安装操作限制在本仓库 `.local` 下，不修改系统包、宿主总线或既有桌面服务。

## 准备和检查

```bash
python3 scripts/bootstrap-portal.py
python3 scripts/portal_frontend.py
python3 scripts/bootstrap-portal.py --check
python3 scripts/portal_frontend.py --check
scripts/run-session.sh --with-portal
```

默认 bootstrap 准备这两部分，默认 build 校验已准备的文件。当前运行入口为显式 `--with-portal`；普通会话尚未默认启用。

`source.json` 锁定 dbus-next 0.2.3 的纯 Python wheel、下载地址、SHA-256 和 30 个文件。安装器先验证 wheel，再逐文件核对，发布只读的 `.local/portal-runtimes/<wheel-sha256>`。包内 MIT 许可证和元数据完整保留。该运行时独立于项目 venv 和封存 Qt。

`frontend.json` 锁定 Debian 12 amd64 的 xdg-desktop-portal 1.16.0-2，以及 libjson-glib、libpipewire、libfuse3 和 fuse3 共五个包的版本、归档摘要、74 个文件或符号链接。安装器通过当前 APT 源下载指定版本，只执行校验和用户目录解包；发布到 `.local/portal-builds/<lock-sha256>`。保留包内版权声明、文档和程序，去除 setuid 权限。现有文件被修改时校验失败，不自动覆盖。

版本获取依赖 APT 源仍提供这些精确归档。安装器校验内容摘要，不将版本选择等同于最新性或完整安全验收。前端还使用宿主已有的 GLib/GIO、libc 等库；本轮实际版本与输入记录见验证文档。

## 当前接线

会话在自身 D-Bus 上启动 permission store、Luma backend 和标准 frontend，并将门户实现目录固定为仓库的 `portal`。backend 支持 OpenFile 与 SaveFile，报告 FileChooser backend version 2；OpenFile 可选择文件、多文件、目录和多目录。过滤器及附加选择由 Qt Quick 窗口呈现，结果经标准前端返回。SaveFiles、多文件保存、OpenURI 和其他门户接口尚未实现。

Document Portal 尚未接入；预检曾因 FUSE 挂载初始化失败而退出。系统存在 `/dev/fuse`，后续准备了用户目录的 fusermount3，但本轮没有验证沙箱文档导出。当前真实验证使用非沙箱客户端；不能据此承诺 Flatpak 文件授权。父窗口绑定、完整模态/激活语义、标准 Settings 门户、故障自动恢复和完整权限矩阵仍开放。

## 来源

- [dbus-next PyPI 发行](https://pypi.org/project/dbus-next/0.2.3/)与[服务 API](https://python-dbus-next.readthedocs.io/en/latest/high-level-service/index.html)
- [标准 FileChooser backend](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.impl.portal.FileChooser.html)与[Request](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.impl.portal.Request.html)
- [Debian xdg-desktop-portal 包](https://packages.debian.org/bookworm/xdg-desktop-portal)
