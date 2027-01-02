# Luma Desktop 更新日志

有关安装、连接和回滚步骤，请参阅 [Devbox 使用指南](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/devbox.md)。

<!-- 维护约定
影响用户的改动随 PR 写入 Unreleased，说明用户能做什么、行为有何变化或升级时需要做什么。
验证公开安装包后，用 ./luma release sync 归档版本并更新安装链接。
-->

## [Unreleased](https://github.com/tracyxiong1/luma-desktop/compare/v0.1.0-beta.4...main)

### 新增

- 可在本地运行 `./luma bench ci` 检查桌面性能预算，用 `./luma compare` 对比两次测量，或[运行同类产品对照](https://github.com/tracyxiong1/luma-desktop/blob/main/harness/README.zh-CN.md)。
- 固定行程对照报告会逐段比较客体网页收到的滚轮增量和页面采样位移。已有配对可用 `./luma report` 离线复核。
- 同类产品对照会在滚动前等待卡片区连续稳定 250 ms，固定行程报告会列出两端的画面变化和额外等待时间。
- 可运行 `./luma bench wayvnc --peer-resources`，在两个原生 Wayland 桌面上对比空闲 CPU、PSS 和下行流量。
- 可用 `./luma rank` 离线汇总同一构建的多份对照报告，查看每项指标领先、持平、落后和达标的次数。
- 可用 `./luma peer-matrix` 依次运行 11 组同机对比，保留 128 对实测和各组报告，中断后可继续。

### 优化

- 独立启动笔记时跳过桌面专用模块，减少启动开销和常驻内存。
- 从源码构建 Release 版时预编译桌面、设置和笔记的 QML，缩短新会话启动等待。源码或缓存不匹配时仍可直接加载。
- 改进高清远程桌面的输入响应与窄带滚动，减少空闲唤醒和重复画面传输。
- 远程桌面空闲时，新版浏览器查看器和网关可以压缩单独发送的单像素画面更新，每次节省 15 字节。
- 新版查看器与网关可在同一连接中复用内容完全相同的单像素更新，每次再少传 5 字节。
- 新版查看器与网关协商使用二进制健康回显后，每次回复少传 7 字节。旧版连接仍可使用原来的文本回复。
- 新版查看器和网关之间的浏览器健康检查每次往返少传 20 字节，检查频率和超时保持不变。

## [v0.1.0-beta.4](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-beta.4) - 2026-12-31

### 修复

- 在 Luma 终端按 **⌘N** 或 **Ctrl+Shift+N** 新建窗口后，输入会进入新窗口。修复了启用输入法或快速松开组合键时，命令仍发到原窗口的问题。
- 修复了 Beta.3 中 Luma 终端启动时退出的问题。未设置 `SHELL` 时会读取账号的默认 Shell。切换桌面语言后，终端标签页和确认框会同步更新，保留命令设置的窗口标题。

## [v0.1.0-beta.3](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-beta.3) - 2026-12-31

### 新增

- 远程双屏桌面可把副屏放到独立的浏览器窗口，两个窗口共用连接和控制权。关闭副屏窗口即可恢复此前的预览。
- 在[系统设置的外观页](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#界面语言)切换简体中文、英语或跟随系统。已打开的内置窗口会立即更新。远程登录页和工具栏可按浏览器单独选择语言。
- 从源码启动独立远程桌面时，配置锁屏器后可选择[控制者离开后自动锁屏](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#控制者离开后自动锁屏)。默认关闭，启用后保留应用和未保存的内容，并为重连和交接留出时间。
- 按 **Super+F2** 进入菜单栏，或按 **Super+F6** 进入 Dock 后，输入名称开头的字符即可定位菜单或应用。连续按相同的首字母可在匹配项之间切换。选中 Dock 应用或最小化窗口后，按 **Enter** 或 **空格** 即可打开或还原。
- 远程桌面支持单独上传或下载最大 128 MiB 的文件。连接中断后可在原页面继续传输。批量传输和文件夹内每个文件仍限 32 MiB。
- 远程桌面新增可选的触控板模式。单指滑动移动光标，轻点左击，按住再滑动可拖拽。双指轻点右击，上下滑动可滚动。默认仍可直接触摸目标。
- 启动远程桌面时，可以[分别允许上传、下载、发送或读取剪贴板](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#文件与剪贴板传输权限)。默认仍关闭传输，`--files` 和 `--clipboard` 继续开启双向传输。
- 远程剪贴板单次可双向传输最多 256 KiB 的 UTF-8 纯文本，方便复制长代码和中文。面板会提示超限，富文本和 PNG 的限额不变。
- 远程桌面的「发送快捷键」可切换应用、打开窗口总览和启动器。手机上也能点按 Esc、Tab、方向键和 F1 至 F12，或先选修饰键再发送一次组合键。
- 开启[远程剪贴板](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#远程剪贴板)后，可以用工具栏按钮或快捷键把本机纯文本粘贴到远端，也可以一键取回远端已复制的文本。支持直接插入的文本框会保留远端原有的剪贴板内容。
- 从源码启动远程桌面时，可设置[空闲自动断开](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#空闲自动断开)。倒计时期间可点「继续使用」。超时会结束控制与共享，手动重连后可继续使用原来的应用。默认关闭。

### 修复

- 应用响应较慢时，在另一个窗口复制新内容再切回原窗口，迟到的旧复制请求不会覆盖新内容。
- 修复 Firefox 和 Chromium 浏览器中一次输入、粘贴或编辑大量多行文本时远程桌面偶尔断开、剪贴板草稿丢失的问题。Chrome 等 Chromium 浏览器会对换行密集的长文本[分页显示](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#远程剪贴板)，发送和复制仍使用全文。
- 新启动的 [Agent 桌面](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/agent-desktop.md)中，托管的 Chrome 和 Chromium 窗口左上角恢复了红、黄、绿三个按钮，可关闭、最小化和最大化窗口。
- 缩小窗口后，绿色按钮和标题栏菜单仍能显示平铺、填满和全屏等可用操作。长按 F11 只切换一次全屏。按住布局选项时若菜单因窗口大小变化而关闭，松手不会再执行旧操作。
- 用键盘从菜单栏展开应用的「文件」等菜单时，第一条可用命令会保持选中，直到按键切换或鼠标移入菜单。
- 滚动 Dock 时，字母图标不再盖住固定按钮。桌面菜单能完整显示长编号，屏幕从窄变宽后会恢复原来的菜单高度。控制中心在窄屏上也能切换浅色、深色和自动外观，读屏能识别当前选项。

## [v0.1.0-beta.2](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-beta.2) - 2026-12-30

### 新增

- 远程桌面可以[退出此浏览器的登录](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#断开连接和退出登录)。同一浏览器中打开该桌面的标签页会一起退出，其他浏览器的登录和桌面应用不受影响。只想暂时离开时，点「断开连接」即可保留登录。
- Devbox 在线安装器会列出缺少的系统依赖，经确认后用 APT 补装，复查通过再继续安装。依赖齐全时无需 sudo。离线安装不会修改系统软件。
- 从源码启动远程桌面时，可选择[固定访问密码](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/guide.md#固定访问密码)。连接后可查看延迟和流量。获准观看的人和 [Agent](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/collaboration.md#让-agent-标注画面) 可以在画面上指示或绘图，键鼠仍由你控制。
- 从源码运行时，可为不同 Agent 启动独立桌面，从一个管理页查看、接手和交还。随仓库提供的 Skill 支持按窗口操作、笔记和文件处理，以及为独立浏览器任务授权。详见 [Agent 桌面](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/agent-desktop.md)。
- 笔记可在紧凑的保存面板里选位置，展开后浏览文件夹。打印前可预览内容，将当前页或全部页面保存为 PDF。
- 文件管理器增加分栏、画廊和子文件夹名称搜索。遇到同名文件时可以比较内容，符合条件的文件夹可以合并。一次拷贝多项后，可以整批撤销和重做。
- 窗口总览显示各桌面的应用和窗口数。全局搜索会说明文件查找范围，还可以计算简单算式。用 Mac 键盘连接时，可用 ⌘ 空格搜索、左 ⌥⌘D 切换 Dock 自动隐藏。宿主可能先接收部分快捷键。

### 修复

- 慢速网络下，安装器下载单个文件的时限从 20 分钟延长到 2 小时。连接中断或连续 120 秒低于 1 KiB/s 时，最多重试 3 次。
- 在小屏幕上用启动器搜索应用时，列表会标出按回车将打开的项目。点搜索框内的 × 可以清空关键词并继续输入。通知中心移除最后一条匹配结果后，也可以接着输入。
- 在系统设置里从搜索跳到选项或用 Tab 切换时，窗口会滚到当前控件。缩窄文件列表或画廊时，正在浏览的选中项会留在视野内。手动滚开后，调整窗口不会把页面拉回。
- 文件管理器、笔记和系统设置的工具栏统一了悬停、按下和键盘焦点反馈。高对比度下能看清开关的两种状态。打开「减少动态效果」后，窄窗口的侧栏直接展开，加载指示器保持静止。
- 在桌面和文件管理器中按住 ⌘ 点按，可以逐项增选或取消选择。文件管理器点按空白处可清空选区，打开和重命名也会跟随实际选中项。
- 启动器、通知、剪贴板历史、默认应用和文件管理器的搜索框支持 ⌘A 全选及常用编辑快捷键，组合键不会把字母写进搜索词。缩小窗口后可继续输入通知搜索词。设置窗口缩小或可用选项变化时，仍能看到原来选中的搜索结果。
- 笔记的查找与替换展开按钮更容易点中，键盘关闭工具栏菜单后仍能看到焦点。打印面板会分别标明当前选项和键盘焦点，禁用按钮的文字也更容易辨认。
- 同一批拷贝或移动替换了互为硬链接的文件时，撤销可以恢复原件及其链接关系。若原件被外部程序改动，仍会停止恢复。
- 修复了笔记导出的 PDF 在其他阅读器中可能搜不到「中文」「方案」等词的问题，保留原有字体和版式。
- 在文件列表中按回车就地改名，保留扩展名。打开文件请用双击、⌘O 或 Ctrl+O。选中文件拷贝后，可在目标目录用左 ⌥⌘V 移动。
- 笔记保存前会重新检查文稿是否被外部修改。切换应用和关闭窗口后，快捷键不会再把多余字母写进文稿。

## [v0.1.0-beta.1](https://github.com/tracyxiong1/luma-desktop/releases/tag/v0.1.0-beta.1) - 2026-12-30

### 安装与升级

- 在兼容 Debian 12 的 x86-64 Devbox 上，用一条命令安装 Luma 桌面、浏览器网关和启动器。个人电脑通过 SSH 和浏览器连接，无需安装客户端。[安装指南](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/devbox.md)
- 已安装早期预览包的用户可以直接升级。运行中的桌面继续使用原版本，下次启动时切换到 Beta。保留旧版安装的用户可用 `~/.local/bin/luma rollback` 回滚。
- 此包使用无头 Wayland 桌面，需要系统 Python 3.11 和[桌面运行库](https://github.com/tracyxiong1/luma-desktop/blob/main/.github/ci/devbox-runtime.txt)，暂不附带 XWayland、Fcitx、音频转发或内置浏览器。

### 新增

- 维护者可用 `./luma release` 预览 Beta、RC 和正式版的版本号与发布说明。查看[发布步骤](https://github.com/tracyxiong1/luma-desktop/blob/main/docs/delivery.md#发布-devbox-版本)。
- Codex 在笔记和文件管理器中执行操作后，可以等待应用返回结果。粘贴文件遇到重名时，可以识别需要用户决定的冲突项。[#14](https://github.com/tracyxiong1/luma-desktop/pull/14)

### 修复

- 修复了更换桌面壁纸时偶尔短暂显示默认壁纸的问题。
- 从源码部署并使用 Backports Fcitx 时，Qt 5 Wayland 编辑器按原顺序接收按键，输入后立即保存也能保留刚输入的文字。[#16](https://github.com/tracyxiong1/luma-desktop/pull/16)
- 在桌面协作中切换窗口、输入框或弹窗后，Luma 会拒绝发给旧目标的输入，避免文字误入新窗口。[#14](https://github.com/tracyxiong1/luma-desktop/pull/14)
