# Linux 应用回归

## 提交前的检查

先按[开发流程](development.md)准备工作区。安装 GTK 3、Mousepad、FeatherPad 和对应的 Qt Wayland 插件，准备 Chrome 或 Chromium 和微软版 VS Code。默认使用 `/usr/bin/chromium` 和 `/usr/share/code/code`。可用 `LUMA_TEST_CHROMIUM` 与 `LUMA_TEST_CODE` 指向实际二进制文件。VS Code 需要 Electron 主程序，不能传命令行包装脚本。

```sh
./luma dev test --suite applications
```

这组发布版检查与 [CI 扩展组](ci.md)共用 5 个场景。GTK 3 检查启动、服务激活、启动进程退出后的窗口归属和模态框焦点。三个编辑器分别粘贴 Unicode 文本和普通空内容，再粘贴带标记的延迟空内容与另一段 Unicode 文本。脚本检查传输是否完成、保存后的文件内容和选区。慢帧检查在 2× 下推迟一次合成器回调，验证新壁纸能显示、静止后不会反复重画，Dock 仍能接收和释放键盘焦点。再滚动长列表、打开并退出右键菜单，验证回车启动的是原来选中的“文件”。

以下专项检查需要[完整构建](guide.md#构建和运行)的发布版合成器和测试依赖。请在一次性、无个人凭据的 Linux 环境中运行，使用独立的用户目录和会话总线，限制外网访问。临时用户目录只隔离应用配置，不能代替系统沙箱。使用普通用户，保留浏览器沙箱，不要禁用 Python 断言。每次运行保留独立记录，首次失败也要计入结果。

## 窗口与应用归属

按[窗口清单](../tests/fixtures/linux-windows.csv)的 `package` 列准备软件和桌面入口。清单基于 Debian 环境，含 107 个包的 114 个入口，其中 90 个走 Wayland，24 个走 XWayland。需要 XWayland、Fcitx 5、中文拼音和 X11 输入法支持。Firefox ESR 的路径可以通过 `LUMA_TEST_FIREFOX_ESR` 指定。

```sh
source scripts/env.sh
python -B scripts/verify-linux-windows.py --list
python -B scripts/verify-linux-windows.py google-chrome geeqie org.xfce.mousepad
python -B scripts/verify-linux-windows.py --all
```

每个入口使用独立桌面，按预先声明的后端和操作验收。检查启动、初始焦点、激活、Dock 与窗口边界。另有 99 个入口检查最小化和恢复，81 个检查填满和还原，103 个检查关闭或关闭确认。Geeqie 还核对启动程序退出后原窗口是否继续运行。首次启动提示、登录页和关闭确认只能证明窗口可用。

结果逐项写入新目录中的 `results.json`。可用 `--out` 指定尚不存在的目录。等待首帧超时时，`startup` 记录本次启动的固定分类，如进程已退出、没有窗口或无法确认启动实例。报告不复制应用日志。

只有 Chromium 遇到系统密钥环提示，取消后其余检查全通过且仅缺初始焦点，才会记为 `limited`。默认返回非零。显式加 `--allow-keyring-prompt` 可允许这一项受限，报告仍保留原状态。缺包或其他检查失败都返回非零。`--verbose` 只用于本机排查。

## 实际编辑、输入法与媒体

```sh
python -B scripts/verify-editor-paste.py --editor mousepad
python -B scripts/verify-editor-paste.py --editor code --scale 2 --with-ime
python -B scripts/verify-x11-replacement.py
python -B scripts/verify-linux-workflows.py xfe featherpad kate libreoffice --scale 2
python -B scripts/verify-linux-workflows.py smplayer kdenlive blender
```

粘贴检查也支持 `featherpad`、`gedit`、`gnome-text-editor`、`geany`、`kate` 和 `xfwrite`。默认 1× 且不启用输入法。工作流检查启用 XWayland 和 Fcitx 5，每个场景使用新会话。

VS Code 的安装包和独立解压目录可能分别上报 `com.microsoft.VSCode` 和 `code`。CI 使用安装包。检查两种发行方式时，分别把 `LUMA_TEST_CODE` 指向对应的可执行文件，用同一条粘贴命令核对非空输入、空粘贴后的选区和保存内容。两种标识都只将 `Ctrl+V` 视为文本粘贴，`Ctrl+Shift+V` 继续交给编辑器处理。

`verify-x11-replacement.py` 用真实 X11 窗口模拟关闭首启提示后打开编辑器。测试让应用服务推迟确认新窗口，核对同一进程的编辑器能收到按键。用户中途切换到 Dock、确认超时，或新窗口出现过晚时，编辑器均不能获取焦点。

| 应用 | 核对内容 |
| --- | --- |
| Xfe | 用两种按键时长连续创建六个目录，逐次核对目录名与焦点 |
| FeatherPad、Kate | 连续全选、替换并保存三次，第二次输入时暂停本会话的 Fcitx。切换拼音后，确认候选窗属于当前编辑器并在选字后消失。每次保存后逐字节核对原文件，确认焦点仍在原窗口 |
| LibreOffice | 从文件管理器打开 ODT、ODS、ODP，等待 Writer 全选生效，替换原文并逐字核对保存后的正文，检查默认应用配置 |
| SMPlayer、Kdenlive | 用 FFmpeg 生成无声色块视频，验证播放、暂停、恢复、全屏或导入与工程保存 |
| Blender | 打开图形界面生成并保存场景，另起进程读回网格对象 |

### WPS 文档

仅在已取得相应授权的隔离环境中测试。需要 WPS 本地安装和 LibreOffice 格式转换工具。首次运行遇到许可或隐私提示时，普通运行会停止。需要人工操作时，用有图形显示的测试机打开 Playwright 调试器，自行处理提示后再继续。脚本不替用户接受条款。

```sh
PWDEBUG=1 python -B scripts/verify-linux-workflows.py wps-docx wps-xlsx wps-pptx --scale 2
```

默认先点击文档编辑区，再切换输入法和保存。读回 DOCX、XLSX、PPTX 内部 XML，核对文字、单元格、公式与计算结果。演示还要切换两张幻灯片，退出放映后回到原窗口。加 `--wps-keyboard-only` 可单独验证首次打开后直接操作键盘的路径。两种结果分开记录。

## 低核数下的耗时与内存

```sh
python -B scripts/measure-linux-apps.py --desktop-cpus 2 --scale 2 --samples 5 --out .local/before.json
python -B scripts/measure-linux-apps.py --desktop-cpus 2 --scale 2 --samples 5 \
  --baseline .local/before.json --out .local/after.json
```

在同一台机器上用相同的测量脚本、查看器、Mousepad、CPU 集合和缩放，分别测试基线与候选版本。两次使用不同输出路径。限制只作用于桌面进程及其子进程，浏览器和测量脚本保留原 CPU 集合。不要同时在这些核上构建或运行另一个桌面。

启动时间从选中入口按回车算起，搜索输入错误会使样本失败。Notes 用内容摘要确认收到按键，Mousepad 用保存结果确认替换和保存。两项都包含自动化驱动和观察开销。PSS 取编辑结束时会话、Shell、合成器三个进程之和及两个编辑器主进程之和，未计入所有辅助进程。报告保存原始值和中位数，比较时要求样本数与环境配置一致。遇到超时先检查失败阶段和成功率，不能只比较成功样本。
