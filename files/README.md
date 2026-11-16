# Files

Files 是独立的 Qt Quick 应用。从本项目会话的 Launcher 搜索 **Files** 启动；使用普通应用 worker、Wayland 窗口归属和共享外观/字体，不在合成器进程里读取目录。默认打开当前用户的 Home。

当前浏览入口：

- 地址栏可输入绝对路径、相对路径及 `~` 路径；Enter 进入，Escape 放弃草稿。
- 文件夹可双击或用方向键选择后按 Enter 进入。侧栏和面包屑提供位置导航。
- Alt+Left/Right/Up 为后退、前进和父目录；Ctrl+L 聚焦地址，Ctrl+R 或 F5 刷新。
- Ctrl+T 新建标签，Ctrl+Tab / Ctrl+Shift+Tab 切换，Ctrl+W 关闭当前标签；最后一个标签关闭应用。
- Ctrl+H 切换隐藏项；工具栏可按名称、大小、修改时间或类型排序，并反向排列。文件夹保持在前。

每标签保留路径历史、排序、隐藏项和选中名称。当前上限为 16 个标签、每标签 512 条历史；名称排序使用 casefold，不是完整的本地化自然排序。常规文件当前提供选择和元数据浏览；复制/移动/重命名/回收站、预览、默认应用与 URI 打开分别属于 A02/A03/A05，尚未交付。

## 读取与更新

`main.py` 管理模型、标签和界面状态；`scan.py` 在独立进程中执行目录枚举、stat/权限查询、挂载信息读取和 Linux inotify 监听。扫描在 worker 中排序，再按 256 项一批发送 JSON；当前模型完整提交，不静默截断目录。Qt ListView 按视口虚拟化行委托。

新位置、排序或过滤请求会取消旧 worker。回调同时匹配原 QProcess 和当前代次，旧退出或旧输出不替换新位置。导航先发布 loading 状态，避免新路径短暂被声明为空目录。目录变化会合并后重新读取；不能监听时界面保留 Refresh 提示。

目录和卷的只读状态分别来自当前用户可写性和 mountinfo。读取拒绝清空旧内容并保留错误路径，用户可后退或输入新位置；无法访问的链接与真正缺失的链接分别显示。非 UTF-8 名称和控制字符有可显示表示，内部导航保留原始 Linux 路径。所有文件名标签采用 PlainText，不将名字解释成 HTML。

正常关闭先异步终止并回收读取进程，再关闭窗口；QML 在 Python 上下文对象释放前销毁。worker 设置当前父进程死亡信号，父进程消失后退出。该机制已在本机实际验证，不表示任意内核阻塞或网络文件系统都已通过故障验收。

`scripts/output_observer.py` 只发送 hello/subscribe，读取当前会话单输出的 work_area。浮动 Files 在输出缩小时收缩到可用工作区，不把顶部栏或 Dock 占位硬编码进应用；该观察器不发送布局或激活命令。多显示器、可移动卷热插拔和完整平台 SDK 仍待交付。

## 验证

```bash
python3 scripts/verify-files.py --large-directory --held-read --recovery
python3 scripts/verify-files.py --large-directory --held-read --recovery --remote-input
python3 scripts/verify-files.py --close-error
python3 scripts/verify-files.py --close-error --remote-input
python3 scripts/verify-files-reader.py
```

验证使用本项目独立会话和临时目录。`--held-read` 的私有 Python 启动模块只在实际 worker 的原 os.scandir 前暂停一次，不生成目录结果；记录原进程出生身份，检验 UI 编辑和取消。它不等同真实 NFS 或块设备故障。`--recovery` 通过实际 Settings 切换外观并替换本轮 Shell。

产品默认不写目录诊断，也不运行界面诊断计时器。仅显式设置 `LUMA_FILES_STATE_LOG` 时记录模型和只读 UI 快照；路径/代次/busy 标记用于避免把旧焦点或旧几何当作当前状态。详细结果与未决范围见[验证记录](../docs/verification/2026-11-16-m2-files-browser.md)。
