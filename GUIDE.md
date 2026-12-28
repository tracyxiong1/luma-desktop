# Luma Desktop 使用与验证手册

[返回项目首页](README.md) · [构建与运行](#构建和运行当前-devbox) · [浏览器连接](#浏览器连接) · [应用与窗口](#应用与窗口) · [显示与配置恢复](#显示与配置恢复)

Luma 是一个独立的 Linux 桌面环境项目，目标是在统一的视觉、交互、清晰度和稳定性上对齐现代 macOS 的桌面体验。

## 当前阶段

M1 至 M5 均有软件回归记录。最新的 [M5 检查](docs/tasks/m5-software.md)覆盖分组、小组件、屏幕取字、自动化和双会话传输等功能。正式验收还需要实体触控板、参考 GPU 等硬件实测。当前技术主线是 Wayland、Rust/Smithay 合成器、独立 Qt Quick Shell，以及配套 UI SDK 和系统应用。具体交付与未决范围见[持续进度](docs/progress/status.md)。

Luma 自有 Qt 应用使用项目锁定的开放字体和共享 UI/editor/code 字体角色。默认构建准备独立字体 profile，不修改宿主或第三方应用字体；安装、来源和降级行为见[字体依赖](dependencies/fonts/README.md)。字体与文本的实际混排、彩色 emoji、组合字符选区及缩放验证见[字体记录](docs/verification/2026-11-16-m1-typography.md)。[加载成本与编辑记录](docs/verification/2026-11-16-m1-text-editing.md)补充可变字重、RTL/双向选区、换行滚动及局部资源对照。

System Settings、Notes、文件选择器和链接选择器从已保存的深色配置启动时，输入框和导航控件直接使用对应配色。选中处理器的文字色与高亮背景成对取自调色板。[深色窗口验证](docs/verification/2026-11-20-m1-window-control-palette.md)

在 System Settings 中按 **Ctrl+F**，可在 **Find a setting** 按页面名、控件名或常用中英文关键词查找设置。打开结果会定位到原页面或控件，修改仍通过原控件完成。[设置搜索验证](docs/verification/2026-11-21-m2-settings-finder.md)

System Settings 的 **Battery** 页面显示 UPower 提供的电量、供电状态和可用的充放电估时。也可搜索「电量」或 `charging` 进入。[Battery 验证](docs/verification/2026-11-21-m2-settings-battery.md)

System Settings 的 **Sound** 页面可选择会话的默认音频输出、调整音量和静音。也可搜索「音量」或 `volume` 进入。[Sound 验证](docs/verification/2026-11-22-m2-settings-sound.md)

在 **Mouse and Trackpad** 勾选 **Reverse scrolling**，可立即反转当前会话收到的横向和纵向滚动。使用同一个 `--session-profile` 重开会话时会恢复已保存的选择。

Notes、Files、System Settings 和文件选择器使用共享标题栏。在这些窗口中按 **Alt+Space** 可打开窗口菜单并聚焦首个可用动作。用方向键切换动作，Home 和 End 跳到首末可用项，按 Enter 执行。拖动标题可移动窗口，拖动四边或角落可调整尺寸。支持全屏的应用可用 F11 切换。文件选择器标题栏提供关闭，审阅期间暂停标题栏动作。[共享窗口装饰](docs/verification/2026-11-19-m1-window-chrome.md)

在 **System Settings → Appearance → Double-click title bar** 可选择填满工作区、最小化或无操作。默认在填满与原尺寸之间切换。设置作用于支持相应动作的 Luma 标题栏，以及合成器绘制标题栏的 XWayland 窗口。[标题栏双击验收](docs/verification/2026-12-07-m1-titlebar-double-click-5f45292.md)

在 **System Settings → Appearance** 开启 **Tiled window margins** 后，平铺窗口四周预留 8 个逻辑像素，相邻窗口之间通常留 16 个逻辑像素。开关会更新已平铺窗口和后续拖拽预览。应用的尺寸限制需要更多空间时，窗口会使用可容纳它的无边距平铺位置。默认沿用无边距布局。[平铺边距验收](docs/verification/2026-12-07-m2-tile-margins-710f448.md)

同一页的 **Drag to side edges to tile** 和 **Drag to top edge to fill** 可独立开关。侧边平铺默认开启，顶部填满默认关闭。顶部填满预览当前显示器的工作区，松手提交，按 Esc 可取消。侧边平铺开启时，上角优先使用四分之一平铺。[拖拽布局验收](docs/verification/2026-12-07-m2-drag-layout-b740206.md)

拖动标题栏时按住左 Alt，靠近边缘或角落即可预览半屏或四分之一平铺。拖动中松开 Alt 会恢复普通拖拽预览。**System Settings → Appearance → Hold Alt while dragging to tile** 默认开启，可单独关闭。[Alt 拖拽平铺验收](docs/verification/2026-12-07-m2-alt-drag-tiling-e59737f.md)

拖动已填满窗口的标题栏可恢复到原来的浮动尺寸，窗口会跟随抓住的位置。拖动中按 Esc 可恢复填满，也可直接拖到侧边平铺。Luma 共享标题栏和 XWayland 服务端标题栏均支持此操作。[拖拽还原验收](docs/verification/2026-12-07-m1-filled-window-drag-b933f30.md)

拖动标题栏时，窗口靠近同一显示器、同一工作区的相邻窗口边缘会自动对齐。继续拖远即可脱离，按 Esc 可恢复原位置。拖到显示器边缘触发平铺时，平铺预览优先。[窗口贴边验收](docs/verification/2026-12-07-m2-window-alignment-482dc79.md)

拖动窗口边缘或角落缩放时，正在调整的边也可以与相邻窗口对齐。拖动角落可分别对齐横向和纵向边缘，对角保持固定。应用的最小尺寸和尺寸步进仍然生效。[缩放贴边验收](docs/verification/2026-12-07-m2-resize-alignment-6a3fa06.md)

窗口拖动和缩放会显示对应指针。Wayland 应用还可设置忙碌指针、自定义位图或隐藏指针。原生隔离会话和认证 RFB 已通过实际指针验证。[指针验证](docs/verification/2026-11-20-m2-pointer.md)

在 Files 列表中选中文件后按 Space，可快速预览文本、栅格图片、自包含的 SVG 或 SVGZ，以及 PDF。图片预览可缩放和复制为 PNG，PDF 可翻页。运行时准备与格式限制见 [Files](files/README.md#快速预览) 和 [PDF 依赖](dependencies/preview/README.md)。

PDF 快速预览支持 Ctrl+F 文内查找。输入词句后按 Enter，预览会跳到命中页、滚动到匹配文字并高亮。读屏可播报当前命中序号、总数和无匹配结果，输入焦点留在搜索框。[PDF 文内查找验证](docs/verification/2026-11-24-m3-preview-find.md)

需要密码的 PDF 可在快速预览中解锁，再使用翻页、缩放和文内查找。关闭预览或切换文件时清除本次密码。[Files 操作说明](files/README.md#快速预览)

独立会话可用 `--with-portal` 启动标准 FileChooser 前端和 Luma Qt Quick 打开／保存／目录选择窗口；已验证普通 Qt Widgets 消费端及原生/RFB 输入。SaveFiles 可批量选择保存目录、审阅冲突后的名称并按原顺序返回位置，见[批量保存记录](docs/verification/2026-11-18-m2-save-files.md)。`--with-document-portal` 可启用真实 FUSE 文档授权，配置、实际隔离客户端与剩余范围见[文档授权记录](docs/verification/2026-11-18-m2-document-portal.md)及[门户依赖](dependencies/portal/README.md)。

启用门户时，应用也可通过标准 Settings 门户读取生效的明暗、强调色、高对比度与减少动态效果，并订阅变更。使用标准平台主题的 Qt 客户端已验证收到计划的明暗切换。[Settings 门户验证](docs/verification/2026-11-19-m1-settings-portal.md)

应用可通过标准 Screenshot 门户请求一张当前桌面 PNG。每次截图需要在系统窗口选择 **Allow Once**。锁定会话会撤销待处理的截图确认。[截图门户验证](docs/verification/2026-11-20-m1-screenshot-portal.md)

应用传入 `interactive=true` 时，用户可在快照里拖拽框选，也可用键盘移动和调整选区。门户返回所选区域的 PNG。[区域截图验证](docs/verification/2026-11-20-m1-portal-screenshot-region.md)

工作区会话可先运行 `python3 scripts/screencast_runtime.py`，再用 `--with-screen-cast` 启用标准 ScreenCast。授权窗口可选择一个应用窗口或一块显示器。有多项来源时，先在列表里选定一项，再确认共享。共享期间，可在当前应用、窗口总览或切换器中按 `Super+F7` 停止，也可从桌面顶部的提示或顶栏 **Controls** 选择 **Stop sharing**。锁屏、显示布局变化或应用断开会关闭媒体连接。共享窗口关闭、改变尺寸或随工作区切换而隐藏时也会结束。已实测 Google Chrome 151 的窗口及显示器共享。[ScreenCast 用法与验证](docs/verification/2026-11-25-m1-screencast-portal.md)

用 `--with-screen-text` 启动后，可从启动器打开 **Screen Text**，授权并选择单个显示器、全部显示器或自定义区域，在本机识别文字。结果可随时清除，锁屏或 60 秒到期也会清除。此流程只向请求方返回文字，截图留在临时内存。[屏幕文字用法](docs/verification/2026-11-20-m5-screen-text.md) · [显示器选择验证](docs/verification/2026-11-20-m5-screen-text-displays.md)

在同一应用选择 **Read Window…** 可以预览并识别一个窗口。即使窗口被其他应用盖住，预览也只绘制所选窗口。源窗口关闭时撤回预览和已显示结果。[窗口捕获与撤销验证](docs/verification/2026-11-20-m5-screen-text-windows.md)

用 `--with-context-assistant` 启动后，可在 **Context Assistant** 中添加文本文件或粘贴文字，并按问题或关键词检索带来源的原文。配合 `--with-screen-text`，还可用经过授权的屏幕区域或窗口文字作为来源。排除、移除或撤回来源后会清除旧摘录。在问题框输入桌面指令后，可通过 **Send Plan** 送出草稿，再从 Launcher 的 **Review assistant draft** 载入并逐步确认。[上下文助手用法与验证](docs/verification/2026-11-20-m5-context-assistant.md) · [计划交接验收](docs/verification/2026-12-06-m5-assistant-plan-handoff.md)

在 Launcher 输入 `>> show desktop then restore windows` 可预览并修改桌面操作。计划也支持新建和切换工作区、设置勿扰和锁屏。选择 **Review plan** 后逐步确认，也可取消尚未提交的步骤。解锁后可重开 Launcher，继续确认剩余步骤。只输入 `>>` 可查看当前配置最近审阅的 20 份计划。通过 **Older plan** 和 **Newer plan** 翻阅。Shell 重启后仍可查看确认过的步骤和中断位置。在 320×240 下，输入框内按 Page Up 或 Page Down 可滚动步骤。[可审阅自动化](docs/verification/2026-11-20-m5-review-automation.md) · [新建桌面验收](docs/verification/2026-12-06-m5-automation-create-desktop.md) · [锁屏验收](docs/verification/2026-12-06-m5-automation-lock-steps.md) · [勿扰操作验收](docs/verification/2026-12-06-m5-automation-notification-steps.md) · [历史记录验收](docs/verification/2026-12-06-m5-automation-history.md)

切换步骤可使用桌面名称，比如 `>> switch to desktop "Review" then show desktop`。名称用双引号括起，审阅页会显示对应桌面编号。多个桌面同名时，可按编号指定目标。[命名桌面计划验收](docs/verification/2026-12-10-automation-desktop-names-605f42a9.md)

用 `--with-usage-time` 启动后，可在 **System Settings → Usage Time** 开启本地前台用时统计、查看最近七天和清除历史。记录归属当前会话配置。连续五分钟无输入时暂停，到下一次有效输入后恢复。按 Tab 进入应用用时列表，按方向键逐项查看，或用 Home 和 End 跳到首尾。选中应用后可设置每日用时提醒和启动限额。用时达到限额后，Luma 暂停该应用的受管启动，可在设置中选择允许启动 15 分钟或允许到当天结束。15 分钟从点击时开始，最迟在本地午夜失效，两种例外都能提前撤销。限额只影响后续受管启动，不关闭已有窗口。实时排名变化时保留当前选中的应用，AT-SPI 接口提供应用名、用时和选中状态。[使用时间](docs/verification/2026-11-20-m5-usage-time.md) · [每日提醒验收](docs/verification/2026-12-06-m5-usage-time-reminders.md) · [启动限额验收](docs/verification/2026-12-06-m5-usage-time-launch-limits.md) · [离席验证](docs/verification/2026-12-06-m5-usage-time-idle.md) · [键盘验收](docs/verification/2026-12-06-m5-usage-time-keyboard-list.md) · [AT-SPI 验收](docs/verification/2026-12-06-m5-usage-time-atspi.md)

用 `--with-continuity --session-profile …` 启动后，从 Launcher 打开 **Luma Transfer**。双方核对公钥指纹后，可交换经签名和加密的文本或文件包。接收端先显示发送设备，再由用户复制文本或保存文件。已有多台设备时，在 Send 页选择收件设备。列表中的指纹后八位可帮助区分同名设备，请在发送前核对完整指纹。移除当前收件设备后，草稿和附件保留，必须重新选择收件设备才能保存传输包。

在 Devices 页点击 Forget 后，核对设备名和完整指纹，再选 Forget Device 解除配对。按 Escape 取消会保留配对和已验证的文件。[跨设备传输](docs/verification/2026-11-20-m5-device-transfer.md)

**System Settings → Displays** 显示嵌套输出的 SDR sRGB 编码和虚拟模式刷新率。Wayland 客户端可读取并提交相同的 sRGB 描述。[SDR 色彩验证](docs/verification/2026-11-20-m5-sdr-color.md)

在 `--with-document-portal` 会话中，沙箱应用可通过自己的 FUSE 视图读取经确认的整屏或区域截图。跨应用访问、撤销和取消已经实测。[沙箱截图验证](docs/verification/2026-11-20-m1-sandbox-screenshot.md)

确认截图后，文档导出失败会返回标准失败状态。已用真实隔离应用在本地和认证 RFB 验证整屏和区域请求。[导出失败验证](docs/verification/2026-11-20-m1-screenshot-export-failure.md)

外部链接可通过标准 OpenURI 交给默认应用。调用方要求选择时，**Open Link With** 会显示关联应用。本地和认证 RFB 已验证普通及隔离客户端，并实测在同一会话中切换 Chromium 和 Firefox 的 HTTP 与 HTTPS 默认项。[OpenURI 验证](docs/verification/2026-11-20-m1-open-uri.md)

普通和隔离应用可通过 **OpenFile** 传入文件描述符，向关联应用打开本地文件。确认期间替换文件、撤销沙箱读取授权或锁屏，会撤销本次打开。[OpenFile 验证](docs/verification/2026-11-20-m1-portal-open-file.md)

侧边 Dock 会随应用数增加而变长，屏幕放不下时可滚动。运行中的应用在靠屏幕边缘的一侧显示圆点，分组最小化后显示短竖线。[侧边 Dock 实测](docs/verification/2026-12-22-side-dock-icons.md)

底部 Dock 会随应用数量居中扩展。在常规 1280 像素宽的桌面上，已固定 Files、终端、设置时，打开 Chrome 就能直接点击第四个图标。右侧和左侧 Dock 保持原布局，底栏宽度不足时可用滚轮或滑块。[Dock 尺寸与窗口切换](docs/verification/2026-12-19-dock-11291128.md)

在使用原版 Portal 1.22.1 的新配置中，系统会跟踪网页和邮件链接的启动结果。默认应用失效时调用方能收到失败，显式要求每次选择时仍显示选择器。[链接处理及 M2 回归](docs/verification/2026-12-19-m2-portal-7fc6c98c.md)

**OpenURI** 和 **OpenFile** 都支持 `DBusActivatable=true` 的处理器。门户使用私有会话总线发送 URI，可冷启动只提供 D-Bus 服务的应用，也可复用原进程和窗口。[D-Bus 门户验证](docs/verification/2026-11-20-m1-portal-dbus-open.md)

处理器冷启动期间，原调用方可用 **Request.Close** 撤销尚未交付的内容。调用方断开连接也会撤销待交付请求。[请求撤销验证](docs/verification/2026-11-20-m1-portal-open-cancellation.md)

应用可通过 **OpenDirectory** 传入文件描述符，在 Files 中打开文件所在目录并选中该文件。经文档门户导出的文件会定位到原始目录。普通和隔离应用均已通过本地和认证 RFB 会话验证。[OpenDirectory 验证](docs/verification/2026-11-20-m1-portal-open-directory.md)

应用也可通过 **PickColor** 请求单个像素的 RGB。选择 **Choose Color** 后，可在同一帧快照中通过放大镜或方向键定位，再选择 **Use Color** 交付颜色。[取色验证](docs/verification/2026-11-20-m1-portal-pick-color.md)

在 **System Settings → Default Apps** 搜索并选中文件或链接类型，查看 **Current default**。要更改默认应用，从下拉列表中选择应用，再点 **Set as Default**。Files 会按保存的设置打开文件。**Web links (HTTP and HTTPS)** 只列出同时支持两种协议的应用，保存时会一起设置两项。[设置说明](settings/README.md#default-apps) · [实际验证](docs/verification/2026-11-17-m2-default-applications-settings.md#网页链接默认应用)

**Open Link With** 没有列出新应用时，点 **Cancel**，确认安装完成后到 **Default Apps** 点 **Reload**。例如，要核对 HTTPS 链接，请搜索并选中 `x-scheme-handler/https`，再查看应用列表。**Reload** 只刷新设置页。若从原应用重新打开链接仍找不到新应用，可在下次使用同一持久配置启动 Luma 后再试。[已知限制](docs/verification/2026-12-27-portal-withdrawn-choice.md)

按 `Super+F6` 后按 `Space` 可打开应用启动器。搜索支持本地化名称和关键词，中文应用名称及译名可以用全拼或首字母查询。安装、修改或删除 `.desktop` 条目后，当前查询会自动更新。[搜索与失败恢复](docs/verification/2026-11-19-m1-launcher-search.md) · [拼音验证](docs/verification/2026-11-19-m1-launcher-pinyin.md) · [实时更新验证](docs/verification/2026-11-19-m1-launcher-catalog-live.md)

启动器和 Dock 使用应用声明的 `Icon`，支持主题图标和本地绝对路径。缺失图标时显示通用应用图标。Files 与桌面使用同一套文件夹和文档图标。[应用图标验证](docs/verification/2026-11-20-m2-application-icons.md)

在启动器输入 `>` 可搜索桌面动作，支持显示桌面、恢复窗口和切换到现有工作区。输入 `> 勿扰` 可选择开启或关闭，执行结果会显示在列表底部。支持撤销的结果可通过 `> undo` 或 `> 撤销` 找到。工作区状态变化后，原撤销会失效。[桌面动作验证](docs/verification/2026-11-20-m3-system-actions.md)

单屏桌面缩小时，启动器保留已聚焦的桌面动作。矮屏布局会给动作行和底部执行结果留出空间。 在 320×240 下，执行反馈换行时，聚焦的桌面动作仍可完整展示。[小屏验证](docs/verification/2026-11-20-m3-system-actions.md#桌面动作在-320240-下)

在启动器输入 `? 报告` 可查找同名或部分匹配的文件和文件夹。结果显示所在目录。选中结果后，在 **Open With** 确认打开。[文件名搜索验证](docs/verification/2026-11-20-m3-file-search.md)

矮屏上，文件名和正文搜索使用紧凑的结果区，**Open With** 也会给应用列表和确认按钮留出空间。在 320×240 下，聚焦结果可展示两行文件名及所在目录。进入 **Open With** 后可用 Home 和 End 选择应用，再确认打开。[矮屏打开文件验证](docs/verification/2026-11-20-m3-file-search.md#文件搜索与打开方式在-320240-下)

文件名索引分批扫描目录。单次查询最多显示 64 条，结果有截断时会显示 **Search limits reached**，可继续缩小关键词。在原生与认证 RFB 会话中已用 32,000 个文件的目录验证。[大目录验证](docs/verification/2026-11-20-m3-large-file-search.md)

输入 `?? 会议纪要` 可搜索 UTF-8 正文、带 BOM 的 UTF-16 正文及 PDF 中可选中的文字。纯文本单份上限为 64 KiB。PDF 单份上限为 2 MiB、24 页和 64 KiB 提取文本。默认只在搜索期间使用内存索引。[正文搜索验证](docs/verification/2026-11-20-m3-content-search.md) · [PDF 搜索验证](docs/verification/2026-11-20-m3-pdf-search.md)

正文搜索会在索引期间逐步显示已找到的结果。每次索引最多纳入 4,096 份纯文本和 48 份结构化文档，也受输入量和内存上限约束。[大批量正文索引验证](docs/verification/2026-11-20-m3-large-body-search.md)

在 Debian 12 兼容的 x86-64 环境运行 `scripts/bootstrap-ocr.sh` 后，同一入口可搜索 PDF 图像中的英文和简体中文。可选文字先进入索引，同一页的图片内文字也可命中。每份最多识别 3 个含图像的页面，每个正文搜索进程最多处理 8 份 PDF，累计 OCR 时间预算为 18 秒。超限时，已有文本层仍可搜索。启用持久索引后，重开启动器可复用已完成的结果并重试跳过的扫描件。[同页图文验证](docs/verification/2026-11-20-m3-same-page-ocr-search.md)

重新运行 `scripts/bootstrap-ocr.sh` 可安装方向检测模型。OCR 会尝试校正直角旋转，包括没有页面旋转标签的扫描图像。原 PDF 的页面方向和文件字节保持原样。[旋转识别验证](docs/verification/2026-11-20-m3-rotated-pdf-ocr.md)

同一入口也支持 DOCX 正文、XLSX 单元格内容和 PPTX 幻灯片文字。办公文档和 PDF 共用结构化文件的扫描预算。[办公文档搜索验证](docs/verification/2026-11-20-m3-office-search.md)

OpenDocument 文件也可搜索正文，覆盖 ODT 标题和段落、ODS 单元格及 ODP 幻灯片文字。[OpenDocument 搜索验证](docs/verification/2026-11-20-m3-opendocument-search.md)

文件搜索结果可用方向键选择。Orca 可读出搜索模式、结果数和所选文件所在目录。进入确认窗口后，松开第一次 Enter 会把焦点移到 **Open**，Orca 随即读出按钮名称和角色。再按一次 Enter 才会打开文件。[确认按钮读屏验证](docs/verification/2026-11-20-m3-open-confirmation-orca.md)

在 **System Settings → Search** 可以分别开关桌面、文档和下载目录。默认开启三处，设置即时保存并应用到文件名和正文搜索。[搜索范围验证](docs/verification/2026-11-20-m3-search-locations.md)

可在同一页面开启 **Keep a document index between searches**，将可检索的正文缓存到私有会话配置。重用同一会话配置时，后续查询可复用未变化的条目。关闭开关会移除已保存的缓存。[正文索引验证](docs/verification/2026-11-20-m3-search-index.md)

默认按 `Super+F9` 查看当前工作区的窗口，按 `Super+F10` 查看前台应用在各个工作区的窗口。应用总览会标出目标桌面，打开窗口时切过去并恢复该窗口。两项快捷键都可以在 **System Settings → Keyboard → Keyboard Shortcuts** 更改。Dock 或顶栏获得键盘焦点时也可使用这些快捷键。最小化工作区最后一个窗口后，可通过工作区总览找回它。点击实时缩略图，或用 Tab 和方向键选窗。Home 和 End 跳到 Tab 顺序中首个或末个可用窗口，按 Enter 打开，按 Esc 退出。[窗口总览验证](docs/verification/2026-11-19-m2-window-overview.md)

总览会保留并压暗各屏幕的桌面壁纸。两屏可以沿用各自的壁纸与缩放方式，从全屏应用打开总览时也一样。[总览壁纸验证](docs/verification/2026-12-09-overview-wallpaper-842f186.md)

保持工作区总览或应用总览打开时，新窗口会加入当前视图。可拖动缩略图把窗口移到另一块屏幕，原工作区保持不变。窗口提交到另一块显示器后，原卡片会随之迁移。正在按住或拖动卡片时，新卡片和跨屏迁移会在松手后显示。[窗口实时更新验收](docs/verification/2026-12-09-overview-live-windows-0d0f021.md) · [跨显示器迁移验收](docs/verification/2026-12-09-overview-display-transfer-d362122.md) · [总览跨屏拖窗验收](docs/verification/2026-12-09-overview-drag-display-49dc1bf.md)

在 `Super+F9` 工作区总览中，点击底部「＋」或按 `Insert` 可创建空工作区。选中窗口后按 `Shift+Insert`，可新建工作区并移入所选窗口。这两项操作均留在原工作区。拖动缩略图时也可在顶部「＋」目标上松手，或按 Esc 撤销拖放。[新建空工作区](docs/verification/2026-12-09-overview-create-workspace-8fc2e14.md) · [拖放移入窗口](docs/verification/2026-12-09-overview-drop-create-workspace-3195b8f.md) · [键盘移入窗口](docs/verification/2026-12-09-overview-keyboard-create-workspace-47ac975.md)

总览的「−」关闭当前工作区，把其中的窗口移到相邻工作区，再退出总览并恢复原窗口焦点。只剩一个工作区时，「−」停用。[关闭当前工作区](docs/verification/2026-12-09-overview-close-workspace-5977b52.md)

在总览点击「…」，编号会切换成关闭按钮。选中其他工作区可以关闭该工作区并留在当前总览，再点一次该控件可取消选择。[关闭后台工作区](docs/verification/2026-12-09-overview-close-background-e348505.md)

在工作区或应用总览中选中窗口，再单独按 `Super+W`，可退出总览并向该窗口请求关闭。最小化窗口会恢复到前台，以便处理应用自己的关闭确认。[键盘关闭窗口](docs/verification/2026-12-09-overview-keyboard-close-40f5fb8.md)

也可通过总览状态栏的关闭按钮请求关闭所选窗口。窄屏上该按钮显示为「×」，「Esc」则退出总览。原生辅助技术可操作「关闭所选窗口」。[鼠标与辅助技术关闭窗口](docs/verification/2026-12-09-overview-close-control-b029adc.md)

窄屏上的工作区总览与应用总览会把当前窗口标题放在操作按钮上方。跨工作区的 Dock 应用总览在标题右侧显示目标桌面，工作区总览的编号在空间不足时分页。[工作区总览验收](docs/verification/2026-12-09-overview-compact-caption-0c7aefc.md) · [Dock 应用总览验收](docs/verification/2026-12-09-overview-application-caption-97ff4a5.md)

有多个工作区时，在任一总览中按 `Super+←/→` 可退出总览并切到相邻工作区。在 `Super+F9` 工作区总览中，也可点击顶部编号，或用原生辅助技术操作底部的编号按钮，直接切换到指定工作区。把窗口拖到顶部编号上或按 `Super+Shift+←/→` 会移动所选窗口，并留在当前工作区。[总览中的工作区操作](docs/verification/2026-11-19-m2-overview-workspace-drag.md)

在工作区总览按 `Page Up` 或 `Page Down` 可选中一个桌面，接着用左右键或 `Home`、`End` 定位。窄屏上的编号页跟随所选桌面。按 `Enter` 切换，按 `Shift+Enter` 把先前选中的窗口移到目标并留在原桌面。选中桌面后按 `Delete` 会关闭它，并把其中的窗口迁到相邻桌面。关闭后台桌面时保留当前总览和窗口焦点，最后一个桌面受保护。按 `Esc` 或 `Tab` 返回选窗。[键盘选择工作区验收](docs/verification/2026-12-09-overview-keyboard-workspaces-93064af.md) · [键盘移窗验收](docs/verification/2026-12-09-overview-keyboard-move-c46230c.md)

按 `Super+F12` 可进入应用分组模式。当前组的窗口留在桌面上，主屏右侧以实时缩略图显示同一工作区的其他组。点击缩略图切组，再按一次快捷键恢复普通窗口布局。[应用分组验证](docs/verification/2026-11-20-m5-grouped-work.md)

在分组模式中，按住 Shift 点击右侧缩略图，可把该组加入前台组。按 `Super+F11` 可将当前聚焦的应用拆出，其余应用继续留在原组。手动分组保留在本次会话的各自工作区内。[手动分组验证](docs/verification/2026-11-20-m5-manual-work-groups.md)

右侧缩略图放不下时，把指针移到侧栏上滚动，即可看到其余组。每格滚轮移动一张卡片，左侧细条显示当前位置。[侧栏滚动验证](docs/verification/2026-11-20-m5-work-rail-overflow.md)

在分组模式中按 `Super+F8` 可用键盘浏览侧栏。按 ↑ 或 ↓ 移动，Home 或 End 跳到首尾，Enter 切组，Space 合组。按 Esc 退出浏览并继续在原窗口输入。[侧栏键盘验证](docs/verification/2026-11-20-m5-work-rail-keyboard.md)

使用 Orca 时，浏览侧栏会播报所选组的应用名和位置。所选组已退出时会播报“组不可用”。[侧栏读屏验证](docs/verification/2026-11-20-m5-work-rail-orca.md)

在虚拟双屏会话中，两屏各自显示所属窗口。方向键可跨屏选窗，工作区编号可在任一屏点击或作为拖拽目标。[双屏总览验证](docs/verification/2026-11-19-m2-dual-output-overview.md)

拖动缩略图时，可接收窗口的目标屏幕会亮起边框。拖到其他工作区的编号时，高亮会从屏幕边缘切换到该编号。放下窗口或因显示变化取消拖动后，提示随即消失。[跨屏拖放提示验收](docs/verification/2026-12-09-overview-drop-outline-707665a.md)

双屏时，也可在总览中按 **Super+Shift+↑**，或点按 **Move** 把所选窗口移到另一屏。按钮支持原生读屏操作，窄屏上显示为「↗」。移动后继续留在当前总览，工作区和焦点保持原位。[总览跨屏操作验收](docs/verification/2026-12-09-overview-display-controls-218ce7a.md)

应用总览里其他工作区的窗口也能移屏。最小化窗口会保留原工作区和最小化状态，主动还原时才在目标屏幕显示。Dock 的逐窗菜单也可为最小化窗口选择 **Move to Other Display**。[后台窗口跨屏验收](docs/verification/2026-12-09-overview-hidden-display-2baf1b9.md)

总览底部显示选中的窗口标题。Orca 可以读出标题、位置和最小化状态。按 Esc 返回原应用。[Orca 总览验证](docs/verification/2026-11-19-m2-overview-orca.md)

总览底部的上一窗口、下一窗口、打开和关闭按钮支持鼠标点击及原生 AT-SPI Press。[AT-SPI 操作验证](docs/verification/2026-11-19-m2-overview-atspi-actions.md)

可在菜单栏 **Desktops** 中选择 **Window Overview** 或 **Application Overview**。认证 RFB 可以直接点击菜单入口。[菜单入口验证](docs/verification/2026-11-19-m2-overview-menu.md) · [应用总览跨工作区验收](docs/verification/2026-12-09-application-overview-all-workspaces-24d3351.md)

应用有多扇窗口时，可在它的 Dock 菜单里选择 **Show Application Windows**，查看该应用在各个工作区的窗口。状态栏显示所选窗口所在的桌面。点按窗口或按 Enter 会切到它的工作区并打开或还原窗口，按 Esc 回到打开总览前的工作区和窗口。

按 **Super+F2** 进入顶部菜单栏，用左右方向键选择菜单，再按 **Enter** 或数字小键盘的 **Enter** 打开。用 **Esc** 退出菜单，回到菜单栏后再按 **Esc** 返回原应用。

选中电池或 Wi-Fi 图标时，菜单栏会显示电量或信号强度。按 **Enter** 打开电池详情，或在 Wi-Fi 图标上按 **↓** 打开网络列表。按 **Esc** 返回原图标。

安装 GTK 兼容运行时后，导出原生菜单的 GTK 3 和 GTK 4 Wayland 应用可从顶部栏的 **App Menu** 使用菜单动作。点击按钮打开，也可按 **Super+F2** 进入顶部栏，用方向键选择 **App Menu**，再按 **↓** 打开。选择子菜单后按 **→** 或 **Enter** 进入，按 **←** 返回上一级。菜单显示应用当前的勾选和单选状态。用 `scripts/run-session.sh --with-gtk4` 启动 GTK 4 菜单样例。[GTK 菜单状态验证](docs/verification/2026-11-20-m3-gtk-menu-state.md)

应用菜单里，Home 和 End 跳到当前菜单的第一项或最后一项可用命令。上下箭头跳过分组标题和禁用项，焦点所在行会滚入视野。[长菜单键盘验证](docs/verification/2026-11-20-m3-gtk-menu-state.md#长应用菜单的键盘导航)

Page Up 和 Page Down 按菜单的可见行数移动焦点，并跳过禁用项。[应用菜单翻页验证](docs/verification/2026-11-20-m3-gtk-menu-state.md#应用菜单的键盘翻页)

在应用菜单中输入命令名称的开头可定位可用项，重复按同一字母可循环，按 Enter 确认。[菜单名称定位验证](docs/verification/2026-11-20-m3-gtk-menu-state.md#输入名称定位应用菜单命令)

GTK 和 Qt 应用导出的菜单快捷键会显示在命令右侧，并提供读屏描述。[快捷键验证](docs/verification/2026-11-20-m3-gtk-menu-state.md#应用菜单显示导出的快捷键)

应用在菜单打开时禁用当前命令，列表焦点会移到邻近的可用命令。确认新命令需要重新按 Enter。[菜单焦点验证](docs/verification/2026-11-20-m3-gtk-menu-state.md#命令禁用后的焦点恢复)

调整单屏尺寸时，打开的 **App Menu** 会跟随顶栏入口，保留当前子菜单，并把聚焦的命令完整显示在列表内。[应用菜单缩放验证](docs/verification/2026-11-16-m1-menu-entry.md#应用菜单打开时调整屏幕尺寸)

通过 XWayland 运行的 GTK 3 和 GTK 4 应用导出菜单后，也可从 **App Menu** 使用。Shell 通过 XRes 核对菜单所属进程。用 `scripts/run-session.sh --with-gtk4-x11` 启动 XWayland 上的 GTK 4 样例。[动作命名空间和条件隐藏验证](docs/verification/2026-11-20-m3-gtk-menu-visibility.md)

新建的持久配置默认启用 Qt 全局菜单。打开备忘录后，宽屏顶部栏显示 **File** 和 **Edit**，窄屏可从应用菜单进入。旧配置和无持久配置的会话保留原行为。用 `scripts/run-session.sh --with-qt-appmenu` 或 `--without-qt-appmenu` 可在单次会话中开启或关闭导出，偏好文件为配置目录下的 `config/luma/qt-appmenu.json`。通过 XWayland 运行 Qt 应用时同时添加 `--with-x11`。[备忘录菜单验证](docs/verification/2026-12-20-notes-menu-e30186d9.md) 禁用的子菜单仍显示在原位置，键盘导航会跳过。[Qt 应用菜单验证](docs/verification/2026-11-20-m3-qt-application-menu.md) · [禁用子菜单验证](docs/verification/2026-11-20-m3-qt-lazy-submenus.md#禁用子菜单的显示与焦点)

这两个选项也启用旧式 X11 应用的 Registrar 菜单。应用只登记 D-Bus 菜单、没有设置窗口菜单属性时，仍可以在顶部栏使用 **App Menu**。XWayland 重建后，重新打开的 X11 应用可重新登记菜单，原 Shell 保持运行。[Registrar 菜单验证](docs/verification/2026-11-20-m3-registrar-application-menu.md)

Qt 应用可以在首次进入子菜单时生成条目。等待较久时，Orca 会读出 **Loading menu…**，可按 **Esc** 关闭弹窗。通过 **Super+F2** 进入顶部栏后，再按一次 **Esc** 可回到原应用。[Qt 动态子菜单验证](docs/verification/2026-11-20-m3-qt-lazy-submenus.md) · [Qt 菜单读屏验证](docs/verification/2026-11-20-m3-qt-menu-orca.md)

## 项目资料

- [运行时架构与代码入口](docs/architecture.md)
- [持续开发与交付 Handoff](HANDOFF.md)
- [调研总览](docs/research/README.md)
- [各桌面的架构比较](docs/research/01-desktop-architectures.md)
- [macOS 体验基线](docs/research/02-macos-27-baseline.md)
- [72 项 feature](docs/research/03-feature-catalog.md) / [CSV](docs/research/features.csv)
- [早期技术选型与架构设计](docs/research/04-architecture.md)
- [验证计划与阶段门槛](docs/research/05-validation-and-roadmap.md)
- [M0 启动任务与上下文](docs/tasks/m0-bootstrap.md)

调研资料保留原始检索日期。涉及操作系统版本、依赖版本和功能状态的结论，应在实现前用当前官方资料或实际依赖复核。

## 第一阶段目标

在独立测试会话中，逐步验证窗口管理、Qt/GTK/Chrome/XWayland 兼容、中文输入、2× 输出、Shell 重启和浏览器访问链路。现有 devbox 桌面作为对照环境保留。

## 构建和运行（当前 devbox）

已验证主机为 veLinux 2 / Debian 12 兼容 x86_64。需要主机已有 C/C++ 编译器、patch、
pkg-config、Python 3.11 与 pip、Xvfb、xauth、xdotool、xwd、dbus-daemon、dbus-send、setpriv、
Mesa 软件渲染库，以及 Cairo、PangoCairo、PangoFT2、Fontconfig 和 GLib 运行库。
截图验证使用系统 Python Pillow。脚本不替换现有桌面或安装系统包。

```bash
scripts/bootstrap.sh
scripts/build.sh
scripts/run-session.sh --desktop-preview
```

`--desktop-preview` 在本次运行目录创建初始外观和 Dock 固定项，不自动打开示例窗口。它与 `--session-profile` 互斥。要检查示例窗口与键盘输入，请换成 `--with-demo`。

默认使用 debug 构建；优化构建使用 `scripts/build.sh --release`，随后运行
`scripts/run-session.sh --profile release --with-demo`。会话清单记录所选 profile 和
实际运行二进制的 SHA-256；启动器不会自动重建。

`scripts/build.sh` 复用同一工作区的 Cargo 产物。Files 窗口定位库和内置锁屏各自记录编译依赖，输入未变且成品通过摘要核对时会显示 `using cached build`。改动只影响一个组件时，另一个组件仍可复用。日常验证可以直接使用已有 release 合成器。[本地增量构建验证](docs/verification/2026-11-06-m0-build-profiles.md#本地增量构建)

`releasectl.py stage` 从指定提交装配版本，并在 `.local/release-cargo` 复用合成器、Files 定位库和锁屏程序的构建产物。制作端只保留一套缓存。每个封存版本都可以独立启动，同一版本库内内容相同的只读产物可共用磁盘空间。[版本包增量构建](docs/verification/2026-11-20-m3-desktop-release-bundles.md#版本包增量构建)

重复执行同一个 `stage` 命令时，版本名、提交和打包选项一致即可校验并复用已有版本。改变提交、构建类型或打包选项时，请用新版本名。已封存的版本可继续用于启动和回退，需要传输时再执行 `export`。[装配复用验证](docs/verification/2026-11-20-m3-desktop-release-bundles.md#重复装配复用已封存版本)

新版本包使用系统安装的浏览器，通过桌面应用入口和标准协议接入。切换默认包后，可用 `.local/venv/bin/python -B scripts/verify-default-browser-entry.py` 验证默认 Chrome 入口。用 `--expected-bundle` 核对预期包名，使用 `--report` 指定新报告目录。[入口验收](docs/verification/2026-12-09-system-browser-delivery-1d834c5.md)

装配期间按 Ctrl+C 或发送 SIGTERM 可以取消。正在执行的构建子命令先结束，随后工具回收尚未发布的暂存目录。同一个版本名可再次装配。[中断与重试验证](docs/verification/2026-11-20-m3-desktop-release-bundles.md#中断版本装配)

若装配器被 SIGKILL 终止，下次 `stage` 会回收带有效标记且已没有进程持锁的暂存目录。仍在运行的构建和来源不明的目录会保留。[强制终止后的回收验证](docs/verification/2026-11-20-m3-desktop-release-bundles.md#强制终止后的暂存回收)

每个 Luma 会话在自己的运行目录启动 D-Bus。服务发现使用会话的 XDG 数据目录，激活进程继承会话的 Wayland 显示。启用 XWayland 时，激活进程也可以连接本会话的 XWayland。[会话总线验证](docs/verification/2026-11-19-m0-session-dbus.md)

工作区会话使用发行版安装的 GTK3，覆盖会话样例、Launcher 和私有 D-Bus 激活的应用。`--gtk3 system` 可用于已有启动脚本。[历史 GTK3 运行时验证](docs/verification/2026-11-21-m0-gtk3-transient-runtime.md) · [历史符号图标缓存验证](docs/verification/2026-11-30-m3-gtk3-symbolic-cache.md)

依赖放在项目 `.local/`；Rust 1.99.1、Smithay 0.7.0、Qt/PySide6 6.11.3 已固定。
原生开发包版本和 SHA-256 位于 `dependencies/`。首次准备需要访问依赖仓库。

已有本地虚拟环境可单独安装启动器词库，再运行构建。

```bash
/usr/bin/python3 -m pip --python .local/venv/bin/python install --require-hashes \
  --only-binary=:all: --no-deps --requirement shell/search-requirements.txt
```

Smithay 0.7.0 带窗口状态、焦点、XWM 元数据/选择传输隔离及虚拟键交付补丁，来源与摘要在 `dependencies/smithay/source.json`。
`build.sh` 自动准备并校验 `.local/smithay-patched`；独立运行 Cargo 前先执行
`/usr/bin/python3 scripts/bootstrap-smithay.py`。准备脚本拒绝覆盖这份依赖源码中的本地修改。

Luma 的 Qt Wayland Client 6.11.3 带输入与焦点顺序补丁，修复应用繁忙时鼠标释放撤销后续全选、
输入法提交越过已排队删除、重新聚焦时重复启用输入法，以及关闭后快速重开的菜单被迟到激活通知关闭的问题。
`bootstrap.sh` 从锁定的官方源码构建项目私有运行库，供 Shell、Notes、Files 等进程使用。已有环境升级时运行 `scripts/bootstrap-qt-wayland.sh`。如果旧会话仍在使用当前 Qt，先保留它的库和插件路径，再构建独立版本。

```bash
scripts/bootstrap-qt-wayland.sh --no-activate
LUMA_QT_RUNTIME_PREFIX=/absolute/path/to/runtime scripts/run-session.sh --with-demo
```

需要让后续 `./luma desktop` 和开发测试复用新版本时，选择本工作区 `.local/qt-wayland-builds/build-*/runtime` 下已封存的前缀。在新终端使用，或在尚未加载开发环境的终端执行 `source scripts/env.sh`。

```bash
python3 -B scripts/select-workspace-qt.py --select /absolute/path/to/runtime
```

显式传入的 `LUMA_QT_RUNTIME_PREFIX` 优先。启动器会校验源码锁和运行库摘要。工作区选择只影响新加载开发环境的进程，原会话继续使用原路径，已安装版本使用各自的封存库。正常激活其他 Qt 后旧选择自动失效。可用 `python3 -B scripts/select-workspace-qt.py --clear` 清除本地选择。

[Shell popup授权](docs/verification/2026-11-14-m1-popup-authority.md)同时锁定Gui、WaylandClient和xdg-shell插件，核对实际加载三产物。窗口菜单与Launcher打开使用原始输入，远程旧副本拒绝已有实测；长会话AT查询超时仍开放。

启动前会核对补丁、构建配置、Qt wheel 和组件的摘要；不匹配时要求重建，避免混用私有 ABI。

启动后输出独立会话目录，包含 `session.json`、`compositor.log`、`shell.log`、
`demo.log`。测试使用自动选择的 `:100`—`:199` Xvfb 显示，不占用现有 `:1`。
显示号通过同用户共享的独占锁预留；XWayland 使用 200–299，浏览器验证使用 300–399。
并发启动与清理证据见 [显示号预留](docs/verification/2026-11-06-m0-display-leases.md)。
每次创建私有运行目录和 D-Bus 会话。按 Ctrl-C 停止并清理本次会话进程；再次执行启动脚本可重建。

从 Launcher 打开系统安装的 Google Chrome、Chromium 或 Firefox。启用门户后，可在 **System Settings → Default Applications** 选择接收网页链接的浏览器。新桌面包使用系统浏览器，旧 Chromium 兼容实验记录可供复查。[历史兼容验证](docs/verification/2026-12-04-m1-chromium-bundled-runtime.md)

在 Chrome 下载文本文件后，可在 Files 中打开下载目录，选中文件并按空格预览。回到 Chrome，按 **Ctrl+O** 可重新选取文件。工作区会话添加 `--with-portal` 可使用 Luma 文件选择器。[下载与重新打开验证](docs/verification/2026-12-23-chrome-download.md)

没有宿主显示器时，用 `scripts/run-session.sh --headless --with-demo` 启动离屏桌面。单独使用 `--headless` 无需浏览器，也不开放远程入口。用 `python -B scripts/verify-headless.py` 验证图像、交互和分辨率切换。[无头模式验证](docs/verification/2026-12-19-headless-26df588c.md)

要远程操作离屏桌面，首次在工作区执行 `scripts/bootstrap-remote.sh` 准备依赖和采集程序，再运行 `scripts/run-session.sh --headless --with-remote --with-demo`。此时合成器直接输出给 Luma 采集程序，无需 Xvfb 和 x11vnc。浏览器只在查看端使用。[远程访问、锁屏与恢复验证](docs/verification/2026-12-19-headless-remote-681ee919.md)

在已有 Wayland 会话中，可用 `scripts/run-session.sh --host-wayland /path/to/wayland-0 --with-demo` 将 Luma 嵌套在指定宿主套接字上。宿主提供触控板手势时，应用可以接收滑动和捏合。在多工作区的桌面空白区域，三指横滑后抬手可切换到相邻工作区。[输入和验证范围](docs/verification/2026-11-20-m1-pointer-gestures.md)

`scripts/verify-live-touchpad.py` 在独立会话内引导实体触控板操作，记录应用收到的手势与工作区变化。[验收入口与操作说明](docs/verification/2026-12-04-m1-live-touchpad-verifier.md)

宿主提供高分辨率滚轮数据或触控板逐轴停止信号时，嵌套会话会把这些信息传给应用。反向滚动同时处理逻辑增量与物理方向标记。[嵌套滚动验证](docs/verification/2026-11-22-m0-nested-wayland-scroll.md)

Wayland 宿主提供直接触摸时，Luma 会把接触、移动和释放送给应用。切换工作区、宿主失焦或锁屏会取消当前触摸序列。[直接触摸验证](docs/verification/2026-11-20-m5-native-touch.md)

在同一块屏幕的桌面空白区域同时放下三指，向左或向右滑动后全部抬起，即可切换到相邻工作区。滑过屏幕边界会取消这次手势，到达首尾工作区后停止。手势从应用内开始时，触摸仍由该应用接收。[触屏工作区验证](docs/verification/2026-11-20-m5-workspace-touch.md)

可以点按 Dock 的 **Apps** 和菜单栏的 **Controls**，也可以点按菜单外部关闭弹窗。按住期间如果界面重绘或切换了工作区，这次点按会取消。[Shell 触摸验证](docs/verification/2026-11-20-m5-shell-touch.md)

启动时加入 `--with-screen-keyboard`，点击或触摸桌面右下方的 **Keyboard** 即可展开屏幕键盘。按键送往当前应用。另加 `--with-ime` 后，可用 **中 / 英** 切换实际 Fcitx 输入模式。[屏幕键盘验证](docs/verification/2026-11-20-m5-screen-keyboard.md)

屏幕键盘按会话布局显示字符。点 **Shift** 可输入下一枚大写字母或符号。布局支持右 Alt 三级选择时，可点 **AltGr** 输入额外符号。[多布局验证](docs/verification/2026-12-02-m1-screen-keyboard-layout.md)

在隔离会话里可用 `scripts/run-session.sh --with-lock-screen` 启用内置 **Super+L** 锁屏。
也可从菜单栏的 **Controls → Lock Screen** 锁定会话，或在启动器搜索 `> lock screen` 或 `> 锁屏`。
键入当前系统账号的密码并按 Enter。按 Esc 可清空输入或取消正在进行的认证。单次认证到 15 秒仍未完成时，会提示超时，可以重新输入密码。认证使用管理员配置的
`/etc/pam.d/luma-lock`。构建和启动脚本保留宿主机的 PAM 配置。
[内置锁屏配置与验证](docs/verification/2026-11-20-m1-pam-lock-screen.md)

会话启用 Orca 时，内置锁屏可读出密码框、检查中、认证拒绝、认证不可用与认证超时。密码仍通过键盘提交给
PAM。[锁屏读屏验证](docs/verification/2026-11-20-m1-lock-screen-orca.md)

如需接收系统会话的锁定请求，可同时传入 `--with-logind-lock`。Luma 按 Core 进程的
PID 解析所属的 logind 会话，只接收该会话的 Lock 信号。绑定状态记录在会话输出目录的
`logind-lock.json`。监听进程退出或持续不回应事件循环探针时，启动器会在同一桌面会话内自动更换进程。`session.json` 报告 `restart_limited` 后，可用 `sessionctl.py <会话目录> restart-logind` 在原会话发起新一轮重试。[logind 接入验证](docs/verification/2026-11-20-m1-logind-lock.md)

由 Luma 管理整个登录会话时，可加 `--with-logind-locked-hint`。合成器提交锁屏或解锁后的
桌面帧，再向 logind 回报对应的 `LockedHint`。[锁定状态回报验证](docs/verification/2026-11-20-m1-logind-locked-hint.md)

在受控的登录会话中可再启用 `--with-logind-sleep-lock`。Luma 向 logind 申请挂起延迟锁，
收到挂起通知后提交受保护的黑屏帧，再释放延迟锁。唤醒后可在新的锁屏界面验证凭证。
[挂起保护验证](docs/verification/2026-11-20-m1-logind-sleep.md)

在隔离会话中，虚拟副屏断开、重新连接和宿主窗口尺寸变化时，锁屏会持续遮蔽桌面。锁屏界面重绘后可继续验证凭证，解锁后可回到原应用窗口。[显示变更与唤醒验证](docs/verification/2026-11-20-m3-logind-resume-output.md)

也可用 `--session-locker /path/to/locker` 指定可信的前台程序，让它通过继承的
`WAYLAND_SOCKET` 使用 `ext-session-lock-v1` 并验证解锁凭证。锁定后键盘只交给锁屏界面，
鼠标输入暂停。锁屏程序退出、断线或启动超时后，合成器先提交黑帧，再启动新的认证进程。内置锁屏在事件循环持续无响应时同样会被替换。连续故障达到重试上限后，桌面保持黑屏，可用 `sessionctl.py <会话目录> restart-locker` 重新启动认证。
[锁屏协议验证](docs/verification/2026-11-20-m1-session-lock.md)

原生验证需要较大画布时，可添加 `--max-output-size 3200x2400`；默认仍为1280×800。
该选项与 `--with-remote` 互斥，远程会话自行预留3200×2400并要求建立真实远程输入租约。

原生隔离会话可用 `--with-virtual-dual-output` 在一个宿主窗口中运行左右两个 Wayland 输出。两个输出共享工作区，窗口可横跨输出拖动，并在所在输出填满、全屏或平铺。**System Settings → Displays** 显示两个输出的尺寸。改变宿主窗口大小会重新划分输出。[双输出验证](docs/verification/2026-11-19-m1-virtual-dual-output.md)

原生虚拟双屏还可用 `--virtual-secondary-scale 1.25`、`1.5` 或 `2` 指定右屏的启动缩放。新会话从 100% 主屏缩放开始，已有会话配置时恢复上次保留的主屏缩放。跨屏拖动会更新窗口的首选缩放，壁纸和指针按各自输出的坐标呈现和命中。[混合 DPI 验证](docs/verification/2026-11-19-m1-virtual-mixed-dpi.md)

拖动主屏上的浮动窗口时，虚拟副屏拔插后仍可继续同一次拖动，松手时按当前工作区调整位置。正在拖动的窗口所在副屏断开时，窗口迁到主屏并结束这次拖动。[窗口拖动与拔插验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#拖动标题栏时拔插副屏)

从主屏窗口边缘调整大小时，拔插虚拟副屏后可以继续拖动。松手后，窗口按主屏当前工作区调整位置。若正在调整的窗口位于断开的副屏，窗口迁回主屏并结束这次缩放。[窗口缩放与拔插验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#按住窗口边缘缩放时拔插副屏)

Wayland 窗口松手后仍在等待最终画面时，副屏拔插会保留已显示的尺寸和缩放锚点。窗口所在屏幕消失时，旧画面和锚点一起迁回主屏。最终画面到达后按当前工作区调整。[晚到的缩放画面验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#松手后等待缩放画面时拔插副屏)

调整虚拟双屏的画布宽度时，正在拖动边缘的主屏窗口保持当前位置，副屏窗口随接缝平移。继续移动鼠标仍按实际距离改变窗口大小，松手后窗口再适配当前工作区。[双屏画布缩放验证](docs/verification/2026-11-06-m1-window-layout.md#调整双屏画布宽度时缩放窗口)

缩放期间按 Esc 会在开始缩放的输出上恢复窗口。工作区变窄时先显示能放下的矩形，放宽后同一窗口回到拖动前的位置和尺寸。[取消缩放验证](docs/verification/2026-11-06-m1-window-layout.md#双屏画布缩窄后取消缩放)

窗口因工作区变窄而临时缩小时，按 Esc 取消新的缩放，或拖回手势起点再松手，会保留适配前的位置和尺寸。完成一次新的缩放后，窗口采用用户选定的尺寸。[临时适配验证](docs/verification/2026-11-06-m1-window-layout.md#撤销临时适配窗口的缩放)

拖动窗框时，若窗口所在屏幕改变倍率或旋转，系统会取消这次缩放。窗口先按新工作区恢复原矩形，松手后即可开始新的缩放手势。[模式切换验证](docs/verification/2026-11-06-m1-window-layout.md#旋转或改变倍率时取消窗口缩放)

会话运行时可在 **System Settings → Displays** 用 **Primary display scale** 和 **Secondary display scale** 分别选取 100%、125%、150% 或 200%，再点击一次 **Apply** 试用。副屏断开时仍可调整主屏缩放。新画面呈现后有 15 秒选择 **Keep**，也可以按 Esc 恢复。两侧物理像素尺寸由宿主窗口决定。[实时缩放验证](docs/verification/2026-11-19-m1-live-virtual-output-scale.md)

双屏连接时，**Displays** 按实际逻辑尺寸和相对位置绘制布局图。原生会话可点选屏幕并跳到对应的缩放控件。远程会话可查看当前布局。

**Secondary display rotation** 可选顺时针 0°、90°、180° 和 270°。旋转和两屏缩放可以一起试用，副屏重连后恢复上次保留的角度和缩放。[副屏旋转验证](docs/verification/2026-11-19-m1-virtual-output-rotation.md)

旋转后，命名缩放指针按实际屏幕方向显示。按住窗口边缘跨屏拖动时，指针会随鼠标当前所在的屏幕更新。[旋转指针验证](docs/verification/2026-11-20-m2-rotated-cursor.md)

在原生虚拟双屏的 **Displays** 页面，可以断开或重新连接副屏。断开后主屏占用整个宿主窗口，原副屏窗口移到主屏，副屏全屏窗口回到全屏前的布局。重新连接后恢复副屏的缩放与壁纸，现有窗口留在主屏。[虚拟热插拔验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md)

拖动主屏窗口边缘时，如果指针已跨到画布右半边，拔插副屏时窗口会保持当前尺寸。此后继续移动指针，窗口按新布局跟随同一次拖动。[跨屏指针验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#指针跨到副屏后继续缩放主屏窗口)

拖动主屏浮动窗口的标题栏时，拔插指针所在的副屏会保持窗口当前位置。继续移动鼠标时，同一次拖动按新布局跟手。[跨屏标题栏验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#指针跨到副屏后继续拖动主屏标题栏)

如果拔插副屏导致主屏退出倍率试用，正在拖动边缘的主屏窗口会恢复到拖动前的位置和尺寸。松手后可以开始新的缩放。[倍率试用回退验证](docs/verification/2026-11-19-m1-virtual-output-hotplug.md#显示试用回退时恢复主屏窗口)

GTK 3、Chromium 和 X11 兼容样例可按以下方式启动。GTK 和 Chromium 使用原生
Wayland；X11 样例连接项目内构建的 XWayland 24.1.14，使用单独的 `:200`—`:299`
显示与认证 cookie。Chromium 使用新的测试配置目录，保留沙箱。

```bash
scripts/bootstrap-compat.sh
scripts/bootstrap-xwayland.sh
scripts/run-session.sh --with-demo --with-gtk --with-chromium --with-x11
/usr/bin/python3 scripts/verify-compat.py
/usr/bin/python3 scripts/verify-xwayland-lifecycle.py
```

以上样例要求宿主已有 GTK 3.24.38、Chromium、xdpyinfo；Python GI 和 XWayland
构建依赖由脚本解包到项目目录。当前 XWayland 构建禁用 glamor/GLX/DRI3，
只用于软件渲染功能检查。源归档、开发包和构建工具版本均在 `dependencies/` 中固定。

在支持主选区的应用中，选中文字后可用鼠标中键粘贴到另一个应用。主选区（PRIMARY）和 Ctrl+C、Ctrl+V 使用的剪贴板各自保留内容。GTK、Qt Notes 和 XWayland 的会话内路径已经实测。[主选区验证](docs/verification/2026-11-19-m1-primary-selection.md)

**在系统 Chromium 151 或 Google Chrome 151 的网页输入框中替换选中文字时，建议按 Ctrl+V 或 Ctrl+Shift+V。** 浏览器原生菜单的“粘贴”如果读到空文本，可能删除选中的文字。本地和 RFB 实测中，带敏感标记的来源提供的两种文本格式都为空时，这两种快捷键都保留了原选区。[菜单复现](docs/verification/2026-12-26-system-browser-selection.md) · [快捷键验证](docs/verification/2026-12-27-browser-empty-shortcuts.md)

本地会话可从 **Controls → Clipboard History** 开启 **Keep copied text**。随后可单独打开 **Also keep HTML and Markdown**，以保留原生应用随纯文本提供的格式内容。PNG 图片由 **Also keep PNG images** 单独控制。搜索后可用方向键逐条聚焦，按 Enter 将选中条目写回普通剪贴板，再用 Ctrl+V 粘贴。历史仅保存在当前会话，锁屏会清空。[剪贴板历史与验证](docs/verification/2026-11-20-m3-clipboard-history.md)

按 Delete 或点击 **Remove Selected** 可以删除选中的历史条目。若当前剪贴板是从该条目恢复的，删除时会一并撤回其粘贴来源。[单条删除验证](docs/verification/2026-12-06-m3-clipboard-remove.md)

在桌面上看到 **File** 菜单时，可点击它左侧加粗的 **Desktop**，选择显示桌面、恢复窗口或打开系统设置。用 **Show Desktop Items** 和 **Show Calendar Widget** 分别显示桌面文件和日历。打开后，对应命令变为 **Hide**。隐藏文件不会删除它们，排序仍在系统设置的 Wallpaper 页调整。[桌面内容验证](docs/verification/2026-12-21-desktop-content.md) 按 **Super+F2** 进入菜单栏后，也可以用左右方向键移到 **Desktop**，按下方向键展开。[桌面标题菜单验证](docs/verification/2026-12-21-desktop-title.md)

启用 Qt 全局菜单后，在 **System Settings** 中打开 **View** 可查看当前页的勾选标记、直接跳转到其他设置页，或选择 **Find a Setting** 开始搜索。**File → Close Window** 走窗口原有的保存检查。未启用全局菜单时仍可使用侧栏和 Ctrl+F。[系统设置菜单验证](docs/verification/2026-12-21-settings-menu.md)

顶部状态栏显示当前应用、桌面和服务器本地时钟。窄屏会截断长应用名并收起桌面文字；应用填满时预留顶部 28 逻辑像素。默认在全屏时隐藏菜单栏，把指针移到主屏顶部边缘可唤出。顶部栏的 Desktops 按钮可打开桌面菜单；键盘用 Super+F2 直接进入菜单栏，再按 Space 打开。支持创建、切换与关闭桌面，Tab 选择动作、Space 执行；第一下 Escape 关闭菜单，第二下返回原应用。Super+F6 仍进入 Dock，可选择 Menus 使用原入口。栏上有 Desktops 和 Window 两个功能菜单，左右键可选标题；菜单打开后左右键切换内容页，Tab 选择动作。Window 支持激活、最小化、填满/还原及全屏/退出全屏，目标固定为打开时选定的窗口。支持悬停切页、按住标题拖到动作后松开、在原弹窗上重新按下接续操作及移出取消；原生/RFB与640×480、1.5×路径见[真实指针手势验证](docs/verification/2026-11-16-m1-bar-pointer.md)。原调用/绑定排队释放和live重复预留的实际负例见[排队释放验证](docs/verification/2026-11-16-m1-menu-queued-release.md)。Window动作按原窗口状态禁用；[窗口状态与逆向导航](docs/verification/2026-11-16-m1-window-menu-state.md)记录应用自行变更取消、延迟回复以及真实RFB Shift+Tab修复。更多第三方菜单协议、系统状态服务和完整输入矩阵仍待验收。菜单位置需要最新项目 Qt 补丁，已有环境先运行 `scripts/bootstrap-qt-wayland.sh`；[实际菜单验证](docs/verification/2026-11-16-m1-top-menu.md)记录两种原生窗口归属及窄屏结果；[专用原生键盘入口](docs/verification/2026-11-16-m1-menu-entry.md)记录新窗口观察器、全屏和真实Shell替换；[双菜单导航与窗口动作](docs/verification/2026-11-16-m1-bar-navigation.md)记录同一原生弹窗切页、目标撤回和显式Native AT。

在 **System Settings → Appearance → Hide menu bar** 可以选择始终隐藏、仅桌面隐藏、仅全屏隐藏或从不隐藏。桌面自动隐藏时，填满窗口可延伸到主屏顶部。全屏窗口保持输出尺寸。[设置与布局验收](docs/verification/2026-12-07-m1-menu-bar-preference-57bb19e.md)

调整单屏尺寸时，打开的 **Desktops** 和 **Window** 菜单会随顶栏移动，并保留当前聚焦的操作。[菜单缩放验证](docs/verification/2026-11-16-m1-top-menu.md#菜单打开时调整屏幕尺寸)

缩放前已按住 Enter 或 Space 时，松手不会执行菜单动作。调整后可用一次新按键操作当前选项。[缩放期间的菜单确认验证](docs/verification/2026-12-02-m1-workspace-menu-resize-press.md)

在 **Desktops** 和 **Window** 菜单中，Page Up、Page Down 按当前可视高度翻页，Home、End 跳到首末可用操作。导航会撤销已按住的确认键，重新按 Enter 或 Space 才执行当前操作。[菜单键盘翻页验证](docs/verification/2026-12-02-m1-workspace-menu-pages.md)

在 Dock 窗口菜单或顶栏 **Window** 菜单中选择 **Close Window**，可以请求关闭选中的窗口。对另一个工作区的窗口执行关闭时，桌面切到该窗口所在的工作区。处于「显示桌面」时，关闭会重新显示所选窗口。未保存内容由应用自己提示。Dock 会自动还原所选的最小化窗口。XWayland 窗口需要支持关闭协议。[窗口关闭验证](docs/verification/2026-11-16-m1-window-menu-state.md#从-dock-关闭最小化窗口)

主屏宽度低于 480 逻辑像素时，顶栏收紧间距，优先显示菜单和时钟。通知中心和应用菜单分别显示为 **Alerts** 和 **App**。[紧凑顶栏验证](docs/verification/2026-11-16-m1-top-menu.md#320-像素主屏的紧凑顶栏)

顶栏和 Dock 打开的桌面与窗口菜单会随主屏调整宽度和高度。菜单与 Dock 横向重叠时，底边停在 Dock 上方。按 Tab 可将底部操作滚入视野。[窄屏桌面与窗口菜单验证](docs/verification/2026-11-16-m1-top-menu.md#窄屏桌面与窗口菜单)

需要减少动画时，打开菜单栏的控制中心，点击 **减少动态效果**（Reduce motion），或用 Tab 聚焦后按空格。它和系统设置共用同一项偏好，切换时保留主题、定时时间和对比度。[控制中心验证](docs/verification/2026-12-25-control-motion.md)

点击菜单栏 **Controls** 可查看实际显示尺寸、缩放、UPower 电池状态、NetworkManager 网络状态和 BlueZ 蓝牙连接，用滑块调整音量或切换静音。展开 **Show output devices** 可选择默认音频输出。启动会话时用 `--audio-socket PATH` 选择本地 PulseAudio 兼容服务。[控制中心验证](docs/verification/2026-11-20-m3-control-center.md) · [音频控制验证](docs/verification/2026-11-20-m3-audio-controls.md) · [电源状态验证](docs/verification/2026-11-20-m3-power-status.md) · [网络状态验证](docs/verification/2026-11-20-m3-network-status.md) · [蓝牙状态验证](docs/verification/2026-11-20-m3-bluetooth-status.md)

控制中心内容超出可用高度时，可以用滚轮浏览。按 Tab 会把当前控件滚入视野。调整单屏尺寸时，已打开的控制中心跟随顶栏按钮，聚焦的音频输出仍可用。当弹窗和 Dock 横向重叠时，弹窗底边停在 Dock 上方。[缩放与位置验证](docs/verification/2026-11-20-m3-control-center.md#缩放时跟随顶栏入口) · [窄屏控制中心验证](docs/verification/2026-11-20-m3-control-center.md#窄屏滚动与-dock-避让)

在 **Controls → Bluetooth** 可查看并逐个切换支持的蓝牙适配器。认证 RFB 默认显示状态，启动时可用 `--bluetooth-socket PATH` 指定该会话使用的蓝牙服务。[蓝牙开关验证](docs/verification/2026-11-24-m3-bluetooth-power.md)

**Controls → Network** 在 NetworkManager 检测到 WLAN 时显示 Wi-Fi 开关。原生会话使用系统服务，认证 RFB 默认显示状态。启动时可用 `--network-manager-socket PATH` 指定可操作的会话总线。[Wi-Fi 开关验证](docs/verification/2026-11-24-m3-wifi-radio.md)

在 **Controls → Wi-Fi Networks** 可查看各网卡最近发现的网络、连接状态和信号强度，也可以扫描所选网卡。认证 RFB 在指定会话总线后可发起扫描。[Wi-Fi 网络验证](docs/verification/2026-11-24-m3-wifi-networks.md)

已保存的 Wi-Fi 可在该网络旁展开 **Saved Profiles**，选择配置后连接。页面根据 NetworkManager 返回的连接状态更新。[已保存网络验证](docs/verification/2026-11-24-m3-wifi-saved.md)

首次加入可见的开放、增强型开放或 WPA2/WPA3 个人网络时，在网络旁选择 **Join…**。密码以遮罩显示。默认使用断开即移除的临时配置。勾选 **Remember Network** 可保存配置并启用自动连接。[首次入网验证](docs/verification/2026-11-24-m3-wifi-join.md)

首次加入隐藏网络时，在所选网卡的网络列表中打开 **Join Hidden Network…**，输入完整 SSID 并选择安全方式。支持开放、增强型开放和 WPA2/WPA3 个人网络。[隐藏 Wi-Fi 验证](docs/verification/2026-11-24-m3-wifi-hidden.md)

可见或隐藏的企业网络可使用 **WPA Enterprise (PEAP)** 登录。填写账号、密码，以及网络管理员给出的认证服务器完整域名。NetworkManager 使用系统 CA 校验证书。启用 **Remember Network** 后保存配置。[企业 Wi-Fi 验证](docs/verification/2026-11-24-m3-wifi-enterprise.md)

在已连接的网络旁选择 **Disconnect**，可结束所选网卡上的当前连接并保留已保存的配置。若另一个配置随后自动连接，列表会显示新连接。[断开 Wi-Fi 验证](docs/verification/2026-11-24-m3-wifi-disconnect.md)

从 **Controls → Saved Wi-Fi Networks** 可查看和忘记已保存的 Wi-Fi 配置。关闭 Wi-Fi、拔下网卡或离开某个网络的覆盖范围时，仍可管理这些配置。确认页会显示配置名和 SSID。[忘记 Wi-Fi 验证](docs/verification/2026-11-24-m3-wifi-forget.md)

在 **Saved Wi-Fi Networks** 选择可用网卡后，可用 **Connect** 重连已保存的隐藏网络。NetworkManager 使用原配置和已保存的凭据发起连接。[隐藏网络重连验证](docs/verification/2026-11-24-m3-wifi-reconnect.md)

已开启的适配器可点 **Scan** 扫描附近设备。扫描支持主动停止、超时结束和退出弹窗时回收。[蓝牙扫描验证](docs/verification/2026-11-24-m3-bluetooth-scan.md)

附近设备可通过 **Pair** 发起配对。控制中心显示设备要求的确认步骤或代码输入。按 **Cancel Pairing** 或 Esc 可取消当前请求。[蓝牙配对验证](docs/verification/2026-11-24-m3-bluetooth-pair.md)

从 **Controls → Bluetooth → Paired Devices** 可重连或断开已配对设备。选择 **Forget Device…** 后需确认解除绑定。[蓝牙设备管理验证](docs/verification/2026-11-24-m3-bluetooth-manage.md)

控制中心可切换 power-profiles-daemon 提供的电源模式。认证 RFB 默认只显示当前模式，启动时配置 `--power-profiles-socket PATH` 可为该会话启用切换。[电源模式验证](docs/verification/2026-11-20-m3-power-profiles.md)

点击菜单栏 **Notifications** 打开通知中心。键盘可按 **Super+F2**，用左右方向键选中 **Notifications** 后按 **↓**，用 **Tab** 选择控件、**Space** 执行。通知按应用名称分组，仍有效的通知可在中心执行动作。**Do Not Disturb** 会收起横幅并保留可回看的通知。**Clear history** 清除所有已关闭的记录。应用组标题旁的 **Clear** 只清理该应用的已关闭记录。Shell 重启会恢复当前会话的通知与历史。复用同一会话 profile 时可恢复勿扰偏好。Orca 会读出横幅和勿扰状态。在中心按 **Tab** 可逐条听取通知摘要并选择动作。[通知中心验证](docs/verification/2026-11-19-m3-notification-center.md) · [通知恢复验证](docs/verification/2026-11-19-m3-notification-recovery.md) · [通知 Orca 验证](docs/verification/2026-11-19-m3-notification-orca.md)

点击菜单栏时钟可在通知中心查看本周。通知与历史均为空、没有搜索或定时勿扰且高度足够时，点击年月展开日历。用左右箭头翻月，点 **今天** 或按 **Home** 返回当月。键盘操作时，从勿扰开关按 **Tab** 移到年月，再按 **Space** 展开或收起。[翻月与短屏验证](docs/verification/2026-12-21-clock-month-navigation.md)

选择 **Quiet for 1 hour** 可开启一小时勿扰，通知中心会显示结束时间。到期后恢复新通知横幅。用 **Do Not Disturb** 开关可提前结束，复用同一会话配置时会沿用原到期时间。

同一应用有多条通知时，点击组标题旁的数量按钮可折叠或展开，键盘可用 **Tab** 和 **Space** 操作。折叠的组继续接收新通知。

同一应用有至少两条活跃通知时，组标题旁的 **Dismiss** 可一次移除这一组的活跃通知，已关闭的历史和其他应用的通知仍可查看。按住按钮时有新通知到达或原通知更新，需重新确认。折叠时仍可操作。[批量移除验收](docs/verification/2026-12-09-notification-group-dismiss-fa66294.md)

通知摘要旁显示接收时间，过往日期的通知显示接收日期。读屏可读取完整日期和时间。应用更新同一条通知时保留最初的接收时间。

在通知中心点击 **Search** 或按 **Ctrl+F**，可按应用名、标题和正文筛选。搜索包含折叠组。按 **Enter** 或 **↓** 聚焦第一条结果。按 **Esc** 退出搜索并恢复原来的分组、滚动位置和通知焦点。原通知已移除时，焦点移到附近仍可用的通知。再次按 **Esc** 关闭通知中心。

通知中心内用 **↑** 和 **↓** 在可见通知之间移动，折叠的应用组占一项。用 **Home** 和 **End** 跳到首尾，用 **Page Up** 和 **Page Down** 翻页。按 **Tab** 进入通知的移除按钮和应用操作。

应用可请求在执行动作后保留通知。执行后横幅收起，通知中心仍可继续操作该通知，直到用户移除它或应用关闭它。

应用标为 **Critical** 的通知会在横幅和通知中心标记重要级别，并保留到用户处理或应用关闭。勿扰期间可在通知中心查看和处理。应用采用系统默认时限时，**Low** 通知停留 3 秒，普通通知停留 6 秒。

长通知先显示三行正文。点 **Show full message** 展开，点 **Show less** 收起。展开按钮获得焦点时，可用 **Page Up** 和 **Page Down** 在正文中翻页。搜索会匹配完整正文。

调整单屏尺寸时，打开的通知中心跟随顶栏铃铛，已聚焦的通知操作仍可点按或用空格执行。[通知中心缩放验证](docs/verification/2026-11-19-m3-notification-center.md#缩放时跟随通知入口)

窄屏通知中心在 Dock 上方显示，较长的操作标题可换行。按 Tab 会将当前操作滚入视野。[窄屏通知验证](docs/verification/2026-11-24-m3-notification-focus.md#窄屏长通知的操作)

启动后也可搜索 **Files** 打开原生文件浏览器。支持路径、侧栏、面包屑、多标签、排序和隐藏项，目录读取及变化监听在独立进程中；快捷键和实现边界见[Files 说明](files/README.md)，[实际验证](docs/verification/2026-11-16-m2-files-browser.md)记录原生/RFB、2500 文件、权限、故障和恢复。现已提供[文件任务、撤销](docs/verification/2026-11-16-m2-file-tasks.md)、[中断恢复](docs/verification/2026-11-16-m2-file-recovery.md)和[多选批量队列](docs/verification/2026-11-16-m2-file-batch.md)基础；预览与[打开方式](docs/verification/2026-11-16-m2-open-with.md)已有分项实现；选中文件后使用 Open With… 或 Ctrl+O，经 Shell 选择应用后打开。选择窗口可用 Set as Default 保存当前文件类型的默认应用，配置冲突和持久化范围见[记录](docs/verification/2026-11-17-m2-default-applications.md)。选中文件后按回车或双击，可直接使用共同默认应用；没有共同默认项时显示选择窗口。原输入绑定、重放拒绝与当前验证范围见[默认打开记录](docs/verification/2026-11-17-m2-direct-default-open.md)。

Files 窗口窄于 540 像素时，**Places** 收纳侧栏，**Actions** 收纳文件操作，**Queue** 保留在工具栏。窗口宽度支持缩至 320 像素。[窄屏实测](docs/verification/2026-11-16-m2-files-browser.md#窄屏文件浏览与文件任务)

启动后可从 Launcher 搜索 **System Settings** 打开原生显示设置，调整当前会话的桌面尺寸与缩放。
原生单屏在 **Apply** 后会先试用新尺寸和缩放。画面和应用布局就绪后有 15 秒选择 **Keep** 或 **Revert**。按 Esc、倒计时结束、设置窗口退出或锁屏都会恢复上一档。确认框出现后，调整宿主窗口也会结束试用，采用新的物理尺寸和试用前的倍率。
编辑后点击 Apply；Reset 放弃尚未应用的草稿。可选范围由当前输出上限决定；需要更大画布时，
启动时使用 `--max-output-size 3200x2400`。远程会话的设置页只读，尺寸仍通过浏览器显示选项调整。
使用会话配置时，只有确认保留的单屏尺寸和缩放才会写入。这里设置的是 Luma 会话输出。[显示设置与真实验证](docs/verification/2026-11-16-m1-display-settings.md)

System Settings 的 **Appearance** 页可选择 Light、Dark 或 Auto，并独立设置 **Accent color** 和 **Increase contrast**。Auto 默认 07:00 开始浅色、19:00 开始深色。可编辑两项本地时间后选择 **Save schedule**。Dock、菜单、Notes、Files、设置和标准文件选择器共用配色。偏好保存在本次会话的配置目录，Shell 重启后继续使用。可用 Tab 和 Space 操作选项，左右方向键切换外观模式。[强调色验证](docs/verification/2026-11-19-m1-accent-colors.md) · [自动明暗验证](docs/verification/2026-11-19-m1-automatic-appearance.md) · [高对比度验证](docs/verification/2026-11-19-m1-high-contrast.md)

在 **System Settings → Appearance** 勾选 **Translucent menu bar** 或 **Translucent Dock**，可分别启用主屏菜单栏和 Dock 的背景模糊。合成器会随壁纸和窗口移动更新材质。启用 **Increase contrast** 时两处临时使用实色，关闭高对比度后恢复各自的偏好。[菜单栏材质验证](docs/verification/2026-11-20-m2-menu-bar-material.md) · [Dock 材质验证](docs/verification/2026-11-20-m2-dock-material.md)

同一页面的 **Translucent desktop menus** 可单独为启动器、桌面与窗口菜单、控制中心、通知中心以及顶部栏的应用菜单启用背景模糊。高对比度模式使用实色。[弹窗材质验证](docs/verification/2026-11-20-m2-popup-material.md)

**Application background blur** 允许实现了 `ext-background-effect-v1` 的 Wayland 应用请求模糊透出窗口下方的场景。开关默认关闭。开启高对比度时，合成器会实时通知已连接的应用暂停该效果。[应用背景模糊验证](docs/verification/2026-11-20-m2-application-material.md)

开启后，Notes、Files 和 System Settings 的浮动窗口标题栏也会使用该效果。窗口填满、全屏或进入高对比度时，标题栏恢复实色。[Qt 标题栏材质验证](docs/verification/2026-11-20-m2-titlebar-material.md)

原生中文输入可使用本会话独立的 Fcitx：

```bash
scripts/bootstrap-fcitx-backports.sh
scripts/run-session.sh --with-demo --with-gtk --with-chromium --with-ime
/usr/bin/python3 scripts/verify-ime.py
/usr/bin/python3 scripts/verify-input-order.py --cycles 25
/usr/bin/python3 scripts/verify-compat.py --with-ime
/usr/bin/python3 scripts/verify-supervision.py --component ime
```

在文本框中按 Ctrl+Space 切换中英文，键入拼音后按空格或候选序号提交。
`--with-ime` 默认启动原版 Debian Backports Fcitx。准备脚本校验 Debian 软件包摘要，
在 `.local/fcitx-backports` 私有解包。会话继续使用受校验的宿主拼音词库和 GTK 前端，
并拥有独立的 Fcitx 配置和 D-Bus。

当前版本的 `releasectl.py stage` 会自动装配 Backports 运行时，启动时传入 `--with-ime` 即可。历史版本使用其封存清单中的运行时。有明确的系统 Fcitx 兼容性验证需求时，工作区使用 `--with-ime --stock-ime`，装配使用 `stage --with-stock-ime`。

运行 `scripts/bootstrap-compat.sh` 准备原版 GTK3、GTK4 前端和 Backports Fcitx。启动时加入 `--with-x11 --with-ime --with-x11-ime`，XWayland 上的 GTK 应用优先通过 Fcitx 模块连接本会话的私有 D-Bus。GTK3 使用会话内模块注册表。GTK3 找不到 Fcitx 模块时可回退到 XIM，内置的 X11 验证样例也使用 XIM。原生 Wayland GTK3 和 GTK4 使用 text-input-v3。[Electron 与 GTK3 验证](docs/verification/2026-11-22-m0-electron-ime.md) · [GTK4 启动与输入验证](docs/verification/2026-11-22-m0-gtk4-ime-launchers.md)

远程会话使用原版 Fcitx 的 GTK 前端时，XWayland 应用的未确认拼音显示在候选窗内。断开远程连接会取消这段拼音，已确认的文字保留。

在文本框按 **Ctrl+Space**，键入拼音，用空格或候选序号提交。XIM 候选也支持点击提交。
输入法意外退出会自动恢复，连续失败后停止重试，可用 `sessionctl.py <会话目录> restart-ime` 恢复。
手动重启时，输入法两秒内没有退出，监督器会结束原输入法进程并启动替代进程。[输入法手动恢复验证](docs/verification/2026-12-02-m1-ime-restart.md)
启用 `--with-x11-ime` 的会话在 XWayland 重建后会重新登记 XIM。重新打开 X11 应用即可继续输入，原生 Wayland 应用当前的拼音组合会保留。[XIM 自动恢复验证](docs/verification/2026-11-23-m1-xwayland-restart.md#xim-自动登记与原生预编辑)

## 浏览器连接

默认浏览器会话使用 Debian 原版 x11vnc、LibVNC 和 noVNC。加上 `--headless` 后，Luma 直接将离屏画面交给原版 LibVNCServer。两条路径的输入均由 Luma 处理。

```bash
scripts/bootstrap-remote.sh
scripts/run-session.sh --with-demo --with-ime --with-remote
```

复验历史导出器时，在启动命令中显式传入 `--remote-exporter-build <历史构建目录>`。

会话目录中的 `remote.json` 记录本次 loopback 端口，`remote-url` 保存权限为 0600 的
带认证链接。网关仅监听 `127.0.0.1`，一次允许一个控制浏览器；原有 noVNC 服务保持不变。
在 devbox 本机浏览器打开该链接即可连接。在个人电脑上，通过已有 SSH 登录方式转发：

```bash
ssh -N -L 127.0.0.1:18080:127.0.0.1:<remote.json 中的 port> <devbox 的 SSH 地址>
```

在个人电脑浏览器使用 `remote-url` 中的链接，将端口替换为 `18080`，保留 `#token=…`。
认证后页面会移除地址栏中的 token。不要把该链接写入公开日志或提交到仓库。
devbox 上的独立 Chromium 和 Firefox 已实测认证、无损画面、分数缩放、远端 Fcitx 输入和浏览器间交接。个人电脑上的 SSH 转发、客户端输入法或跨显示器切换仍待验证。[Firefox 与 Chromium 验证](docs/verification/2026-11-20-m0-remote-firefox.md)

### 高清与轻量直连

已准备 release 构建、远程组件、XWayland 和 Fcitx 时，运行 `./luma desktop`。这个入口开启高清直连、X11 应用和中文输入。终端会打印会话目录，从其中的 `remote-url` 打开私有链接。按 Ctrl+C 结束会话。

```bash
# 保留设置，允许浏览器手动传送剪贴板和文件
./luma desktop --session-profile .local/desktop-profile --clipboard --files

# 用指定安装包启动临时桌面，允许浏览器播放声音
./luma desktop --installed-bundle STORE NAME --audio
```

要在重登后继续工作，首次和后续登录都运行 `./luma desktop --session-profile .local/desktop-profile --restore-apps --restore-documents`。两项均默认关闭。只想重开支持恢复的应用时保留 `--restore-apps`，只想重开通过 Files 打开的受支持本地文档时保留 `--restore-documents`。文档恢复会在配置目录中记录文件位置。请使用自己的私有目录。

直连桌面可按需添加以下选项，均默认关闭。

|选项|用途|
|---|---|
|`--screen-keyboard`|在 Dock 旁显示屏幕键盘按钮，展开后可向当前应用输入。|
|`--widgets`|在桌面显示本地时间和系统运行时长。|
|`--usage-time`|在系统设置中提供本地使用时间管理。新配置默认不记录，已保存的配置沿用原选择。|

带宽有限或高分屏滚动不流畅时，用 `./luma desktop --low-bandwidth` 启动。首次连接按最低可用缩放显示，文字可能稍模糊。随时勾选「高清」可恢复高清显示，无需重启。已有安装包需支持该参数，旧版本可在连接后手动取消勾选。

将 `STORE` 和 `NAME` 替换为版本库目录和版本名。启动指定版本不会切换默认版本。加 `--dry-run` 只打印启动命令。以下为可单独选择各组件的底层命令。

在工作区运行 `scripts/run-session.sh --direct-desktop --profile release`。先用 `cargo build --locked --release -p luma-compositor` 构建，并执行 `scripts/bootstrap-remote.sh` 准备远程组件。

要在直连桌面使用 X11 应用和中文输入法，先按上文准备兼容组件，然后运行以下命令。它会启动独立的 XWayland 和 Fcitx，进入桌面时不会自动打开测试窗口。

```bash
scripts/run-session.sh --direct-desktop --profile release \
  --with-xwayland --with-ime --with-x11-ime
```

也可以从已打包的版本启动。将 `STORE` 和 `NAME` 换成版本库目录和版本名。指定版本只影响本次启动，默认版本保持不变。版本需包含远程组件和无头 RFB 导出程序。

```bash
python3 scripts/releasectl.py --store STORE launch --bundle NAME -- --direct-desktop
```

想保留 Dock 固定项和外观设置时，在上述任一命令后追加 `--session-profile "$PWD/.local/desktop-profile"`。首次使用请指定一个新目录。退出后重新使用同一个目录，打开新会话生成的链接。已有配置不会被预览初始值覆盖。省略配置目录时，`--direct-desktop` 等同于 `--headless --desktop-preview --with-remote`。直连桌面保留应用启动状态提示，省去 Dock 反复弹跳、窗口切换进度过渡和显示桌面时的边框淡入淡出。本地会话仍按原设置播放动画。

两种命令生成的 `remote-url` 已包含 `?lite=1&hd=1`，直接打开完整链接即可。使用端口转发时只替换主机和端口，保留查询参数与 `#token=…`。旧版链接如果没有查询参数，可在 `#token=…` 前加 `?lite=1&hd=1`。

直连工具栏只显示本次会话已启用的输入法、声音、剪贴板和文件工具。要在浏览器与桌面之间手动传送剪贴板和文件，可以这样启动。

```bash
scripts/run-session.sh --direct-desktop --profile release \
  --with-remote-clipboard --with-remote-files
```

连接后点「剪贴板」发送或读取内容，点「文件」上传或下载。需要播放远端声音时可追加 `--with-remote-audio`，然后点「播放声音」。这些选项独立开启，无需再加 `--with-remote`。断线后工具栏会显示重试入口。

高清模式按显示器像素密度请求画面。弱网下滚动和动画可能暂时压缩，静止后恢复无损。自动重连时，若断线前传输较慢且桌面尺寸未变，可能先显示一帧完整的压缩画面供操作，再恢复清晰度。取消勾选 **高清** 或把查询参数改为 `?lite=1` 可使用 1 倍渲染，允许图片有损压缩以减少网络负载。输出仍受会话尺寸上限限制，工具栏显示实际倍率。

两种直连模式都由本机绘制指针。远端应用提供受支持的光标名称时，指针会随文字、链接和窗口边缘改变形状，其他情况使用默认箭头。

已连接的页面短暂中断后，首次重试通常等待半秒。网关确认旧连接正在退出时，最快约 0.2 秒后就会重新检查会话。后续失败会延长等待时间，页面显示倒计时。点 **取消连接** 可停止重试。恢复过程会重新确认输入权限，不接管其他窗口占用的桌面。普通链接仍保留原有光标和手动重连方式。

若使用已有的 HTTPS 反向代理，启动 Luma 时显式指定浏览器访问的来源。

```bash
scripts/run-session.sh --with-demo --with-remote --remote-port 18442 --remote-https-origin https://127.0.0.1:18443
```

代理使用浏览器信任的证书，将站点根路径和 WebSocket 转发到 `remote.json` 中的回环地址与端口。上例的上游是 `127.0.0.1:18442`。保留浏览器发送的 `Host`、`Origin` 和 WebSocket 升级信息，以及网关的 `Set-Cookie`。打开连接时，将 `remote-url` 的协议和主机替换为配置的 HTTPS 来源，保留认证片段。HTTPS 入口使用独立的安全 Cookie，Luma 网关仍只监听回环地址。

指定 `--remote-port` 后，网关重启会复用该端口，浏览器用新连接链接接回。省略该参数时，网关自动选择可用端口，代理需根据更新后的 `remote.json` 切换上游。[HTTPS 代理验证](docs/verification/2026-11-06-m0-remote.md#https-反向代理)

直连桌面的工具栏显示当前尺寸和渲染倍率，点尺寸可设置固定宽高。窗口宽度不超过 760 像素时，支持弹出面板的浏览器将缩放、跟随窗口和尺寸设置收进「显示」。在高清模式下，如果多用几行空间就会降低整屏倍率，查看器会优先保持清晰度，底部可能留白。点「铺满视区」可改用全部高度，再点一次恢复。该选择仅在当前页面有效。

单屏会话首次连接时默认开启「桌面随窗口调整」和「缩放预览」。桌面宽高跟随浏览器预览区域，根据浏览器 DPR 选择 1/1.25/1.5/2× 渲染倍率。可加 `--remote-fixed-size` 将新标签页的初始逻辑尺寸固定为 1280×800。显式启动的虚拟双屏默认使用固定布局，可加 `--remote-follow-window` 让整个双屏画布跟随浏览器。
「缩放预览」在可用空间不足时等比缩小画面，空间足够时使用原显示比例。关闭它可按原比例滚动查看。
打开「桌面尺寸」可手动设置固定宽高，也可点「使用当前尺寸」填入已经呈现的桌面宽高。窗口很矮时，滚动表单仍可随时点「取消」或「应用」。等待跟随窗口的新画面时也可以选择固定尺寸。点击「应用」后关闭随窗口调整，保留「缩放预览」的选择。同一标签页切换模式、刷新或重连后仍保留固定尺寸。
工具栏超出可见宽度时，把鼠标放在工具栏上滚动即可查看其余操作。
本机浏览器占用快捷键时，点工具栏的「发送快捷键」，将组合键发给当前远端应用。可新建、关闭、切换和恢复浏览器标签页，也可聚焦地址栏、查找或刷新。按钮显示对应按键，实际行为由远端应用决定。发送后焦点回到画布，按 Esc 可取消。[双浏览器验证](docs/verification/2026-12-25-browser-shortcuts.md)
远端画布获得焦点后，按 Ctrl+Alt+Shift+P 回到预览工具栏的「缩放预览」。在原比例下，可用 Tab 选中「移动视野」，按 Enter 或空格打开。方向键只滚动预览。按 Enter 或 Esc 回到远端桌面后，方向键继续交给当前应用。
预览底部显示当前画面对应的桌面逻辑宽高和渲染倍率。双屏连接时显示整个画布的尺寸。
首选倍率超出物理上限时，会改用能容纳所选宽高的最高倍率。尺寸允许时会自动恢复首选倍率。
面板小于桌面最小尺寸时，「缩放预览」仍可完整呈现画面。同一标签页刷新或重连会保留两个选项的手动选择。放大后缩回、切回原比例、刷新或重连时，会在当前可滚动范围内恢复该标签页的原比例滚动位置。
按住远端键盘按键、鼠标按钮或触摸时，预览会等操作结束再应用最新的桌面尺寸。画布失去焦点时会释放远端按键，随后继续尺寸调整。
支持网页全屏的浏览器会显示「全屏预览」。在支持鼠标悬停的直连页面，进入全屏后工具栏和状态栏自动收起。把鼠标停在屏幕顶部中央约四分之一秒，或在桌面按 Ctrl+Alt+Shift+P，可重新显示工具栏。工具栏有键盘焦点时，点击桌面可收起。麦克风开启或连接中断时工具栏保持可见。点击「退出全屏」或按 Esc 返回。开启「桌面随窗口调整」时，远端输出随全屏区域改变。固定尺寸模式继续使用原分辨率。
物理尺寸变化时，浏览器等画布完整绘制后恢复输入。物理尺寸保持不变的逻辑切换会先等待合成器提交新配置，再通过 RFB 标记等到新画面完整绘制。[尺寸切换验证](docs/verification/2026-11-06-m0-remote-display.md#同物理尺寸的逻辑切换)
当前最小逻辑尺寸为 640×480，最大物理尺寸为 3200×2400。实际支持范围与证据见
[DPR 和动态输出验证](docs/verification/2026-11-06-m0-remote-display.md)。

启动时合用 `--with-remote --with-virtual-dual-output` 可在同一个浏览器画布中使用并排的两个 Wayland 输出。浏览器 DPR 默认应用到两屏，`--virtual-secondary-scale 2` 可把副屏固定在 2×。双屏的最小画布为 1280×480 逻辑像素。窄窗口可勾选「缩放预览」查看整个画布。[远程虚拟双屏验证](docs/verification/2026-11-19-m1-remote-virtual-dual-output.md)

用「预览显示器」可切换两块屏幕、主屏或副屏。选择单屏时，浏览器按该屏的逻辑方向等比显示画面，竖置副屏可在浏览器里直接正向阅读。关闭「缩放预览」后，可独立滚动每个视图。同一标签页刷新或重连后恢复所选视图。

认证后，浏览器工具栏可以点击“断开副屏”或“连接副屏”。断开后主屏铺满画布，副屏窗口移到主屏。浏览器重连保留当前副屏状态，可再用工具栏接回。[远程热插拔验证](docs/verification/2026-11-19-m1-remote-virtual-output-hotplug.md)

副屏连接时可用工具栏的“副屏旋转”选择顺时针 0°、90°、180° 或 270°。旋转保留当前画布尺寸，浏览器重连和副屏重新接入都会保留角度。[远程副屏旋转验证](docs/verification/2026-11-19-m1-remote-output-rotation.md)

启用 `--with-ime` 后，在远端文本框内点击“中 / 英”，键入拼音并用空格提交。
快速重新聚焦后立即切换已通过 40 轮及 9 项故障检查；实现与范围见
[输入法焦点修复](docs/verification/2026-11-06-m0-ime-focus.md)。
尚未就绪的切换按键最多等待 1 秒、暂存 128 个事件；达到限额后回退普通按键，中文切换不作保证。

也可以先聚焦远端 Wayland 文本框，再点击浏览器工具栏的「本机输入」。用本机输入法选词，点击「插入」后直接送入原输入框。短窗口中可滚动编辑区，字节计数和「插入」留在面板底部。同一连接调整桌面尺寸时会保留输入内容。远端输入框失效时，可点击「重选并保留草稿」，选好新输入框后重新打开并确认插入。插入回执丢失时，浏览器会查询原请求。无法确认时会保留草稿并提示核对远端文本。断开连接会清除草稿。该入口适用于支持 text-input-v3 的普通文本框，已实测 Qt、GTK3 和远端 Chromium。[浏览器本机输入验证](docs/verification/2026-11-22-m4-browser-local-ime.md)

远程声音默认关闭。启动时合用 `--with-remote --with-remote-audio`，连接后点工具栏的“播放声音”。应用会使用独立的会话音频设备。点“停止声音”、锁屏或断开会结束播放。该选项独占会话音频服务，须省略 `--audio-socket`。[远程声音验证](docs/verification/2026-11-20-m4-remote-audio.md)

页面下载测速低于 3 Mbit/s 时，浏览器会预选“语音省流”，以 24 kHz 单声道播放读屏和语音。测速较快或缺少测速结果时默认使用 48 kHz 立体声。自动模式下，播放时连续测得立体声吞吐不足会切到语音省流，同一页面记住这次选择。手动勾选或取消优先，切换前先停止声音。每次重连后仍需点击“播放声音”。[语音省流验证](docs/verification/2026-11-20-m4-remote-audio.md#语音省流模式)

当前修订的 `releasectl.py stage` 默认纳入原版 Debian Orca。启动后可在 **System Settings → Accessibility → Screen Reader** 启用读屏，初始状态为关闭。可按 Ctrl+F 搜索 **Screen Reader**，在复选框上按空格开关。启动时加 `--with-orca` 会直接启用。工作区可用 `scripts/bootstrap-orca.sh` 准备同一运行时。需要精简的测试包可用 `stage --without-orca`。[准备与验证](dependencies/orca/README.md)

私有 X11 显示会话可用 `--orca-runtime /path/to/runtime` 登记获选的外部运行时，或用 `--with-orca-runtime /path/to/runtime` 在启动时启用。Orca 遵循同用户单实例限制，偏好随 `--session-profile` 保存。本地可用 `--audio-socket` 指定 PulseAudio 兼容服务，未检测到 PulseAudio 时使用 ALSA。远程会话合用 `--with-remote --with-remote-audio`，连接后通过「播放声音」听取播报。[远程读屏声音验证](docs/verification/2026-11-21-m4-remote-orca.md)

麦克风回传默认关闭。启动时合用 `--with-remote --with-remote-microphone`，连接后点击「开启麦克风」并允许浏览器访问。远端应用默认从 `Luma_Remote_Microphone` 录音。关闭麦克风、切到其他标签页、锁屏或断开都会结束共享。切回原标签页时，工具栏会提示麦克风已关闭。需要继续共享时可再次点击「开启麦克风」。可以同时启用桌面声音播放，两个方向各自开关。[麦克风回传验证](docs/verification/2026-11-20-m4-remote-audio.md#浏览器麦克风回传)

远程文本剪贴板默认关闭。启动时合用 `--with-remote --with-remote-clipboard`，即可从浏览器工具栏打开“剪贴板”。输入或粘贴文本后点“发送到远端”，再在远端应用内粘贴。要取回文本，先在远端 Wayland 或 XWayland 应用中复制，再点“读取远端”和“复制到本机”。同一连接调整桌面尺寸时保留窗口内的文本，调整完成后可以继续发送或读取。 短窗口中可以滚动查看文本、图片和传输状态，发送、读取和复制按钮留在面板底部。单次上限为 3 KiB UTF-8。锁屏和断开会撤回浏览器发来的剪贴板内容。[远程文本剪贴板验证](docs/verification/2026-11-20-m4-remote-clipboard.md)

在空白剪贴板输入框粘贴带格式的文本，再点「发送到远端」，远端应用可选择 HTML 格式或纯文本。远端应用同时提供两种格式时，也可点「读取远端」再点「复制到本机」保留格式。两种内容合计最多 3 KiB。修改输入框中的文字后使用新纯文本。[富文本剪贴板验证](docs/verification/2026-11-20-m4-remote-clipboard.md#读取带格式的文本)

在剪贴板输入框粘贴图片后，可预览并点击「发送到远端」。要取回远端应用中复制的图片，点「读取图片」再点「复制到本机」。支持静态 PNG，单张最多 4 MiB、每边 4096 像素、合计 1200 万像素。[图片剪贴板验证](docs/verification/2026-11-20-m4-remote-clipboard.md#传输-png-图片)

用键盘读取文本或图片后，可以从原读取按钮按 Tab 走到「复制到本机」。等待读取时移动焦点，读取完成后会保留新焦点。[键盘读取验证](docs/verification/2026-12-06-m4-clipboard-read-focus.md)

远程文件传输默认关闭。启动时合用 `--with-remote --with-remote-files`，连接后点工具栏的“文件”。上传进入 Files 的 **Remote Inbox**。要取回文件，先将文件放进 Files 的 **Remote Outbox**，再在浏览器刷新并点击文件名。单个文件上限 32 MiB，上传保留已有同名文件。[远程文件验证](docs/verification/2026-11-20-m4-remote-files.md) 可同时上传多个文件，或在发件箱勾选文件后下载一个 ZIP。每批最多 16 个文件、128 MiB。[批量传输验证](docs/verification/2026-11-20-m4-remote-file-batches.md)

使用 `./luma desktop --files` 或在底层命令中加入 `--with-remote-files` 后，可以从本机将一个或多个普通文件拖到浏览器的桌面画面上。松开后核对文件名，点「上传」才会发送，按 Esc 可取消。文件会进入 **Remote Inbox**，不会直接写入指针所在的文件夹。文件和文件夹请分开传输。浏览器不支持识别拖入的文件时，仍可从「文件」面板选择。若有未完成的上传或后台传输，请先从面板处理。

传输时限随数据量增加，便于在窄带上完成大文件上传或下载。连接中断时，原页面仍可按文件和版本续传。[窄带传输验收](docs/verification/2026-12-06-m4-file-transfer-budget-671c510.md)

文件面板底部显示当前文件的传输进度，批量上传逐个显示。上传按远端收到的字节计数，收到远端保存确认后显示成功。下载按浏览器收到并保留的字节计数。[进度与续传验收](docs/verification/2026-12-06-m4-file-progress-a6c21ea.md)

传输期间点「后台传输」即可回到远端桌面。再次点工具栏「文件」可以看进度，完成后点「查看结果」。[后台传输验收](docs/verification/2026-12-06-m4-background-files-846f436.md)

调整远端桌面尺寸时，下载会显示「等待画面」，画面恢复后自动继续。[窄带扩屏与续传](docs/verification/2026-12-06-m4-resize-download-3ada93d.md)

传输期间可在文件面板点「暂停」。继续上传时点原上传按钮。浏览器留有下载进度时，面板底部会显示「继续下载」，可继续单文件、文件夹或批量 ZIP。重新连接后也可以在同一页面用这个入口续传。[暂停实测](docs/verification/2026-12-06-m4-file-pause-bc94cef.md)

点击“选择文件夹”，再点“上传文件夹”，可把本机目录连同层级送入 **Remote Inbox**。要保留空目录，把整个文件夹拖入文件面板的拖放区。目录收齐后才出现在收件箱。断线后在原页面重连，点“继续上传文件夹”可补传。网关更换或桌面经过锁屏后从头上传。[目录上传验证](docs/verification/2026-11-20-m4-remote-file-batches.md#目录上传)

目录下载也从 **Remote Outbox** 发起。点击带“文件夹 · ZIP”标记的目录名，浏览器会保存保留层级的 ZIP。目录内可包含空文件夹，最多 256 个条目、8 层和 128 MiB 文件内容。[目录下载验证](docs/verification/2026-11-20-m4-remote-file-batches.md#目录下载)

远程单文件下载中断后，浏览器会保留最近一次未完成下载的进度。发件箱中的原版本发生变化时，旧进度会清除，可从文件列表重新下载新版本。[单文件续传验证](docs/verification/2026-11-20-m4-remote-file-batches.md#单文件下载续传)

刷新 **Remote Outbox** 时，版本一致的文件会保留勾选。已变更或消失的文件会被取消勾选，面板会提示数量。[刷新勾选验证](docs/verification/2026-12-06-m4-outbox-selection-refresh.md)

在 **Remote Outbox** 的搜索框输入部分名称并按 Enter，可查找文件和文件夹。勾选可跨搜索保留，清除搜索可返回未筛选的列表。展开「已选 N 项」可核对本批 ZIP 的文件并取消任意一项。[名称搜索验证](docs/verification/2026-12-09-outbox-search-e22c0f0.md) · [已选清单验证](docs/verification/2026-12-09-outbox-selection-review-dfc5d6d.md)

ZIP 下载中断后，在原页面重新连接并打开“文件”。成员版本保持一致时，原勾选项会恢复，再点“下载 ZIP”继续。成员发生变化时，旧进度清零，未变更的成员保留勾选。可重新勾选变更的文件并从头下载。[ZIP 续传验证](docs/verification/2026-11-20-m4-remote-file-batches.md#zip-下载续传)

上传中断后，在原页面重新连接并打开“文件”，点“重试剩余文件”即可补传。网关更换或桌面经过锁屏后，未完成文件会从头上传。[上传续传验证](docs/verification/2026-11-20-m4-remote-file-batches.md#文件上传续传)

浏览器关闭后应用继续运行；使用原链接重新连接。新连接须等待核心确认旧输入已经结束，
等待期间页面暂停操作。网关退出时仅重启网关，保留同一导出器；端口和认证链接更新，需重新读取 `remote-url`。
浏览器通过后退缓存恢复远程页面时，页面显示已断开。如果页面拥有键盘焦点，但当前没有可用的焦点目标，焦点会移到「重新连接」。按 Enter 或点击该按钮可继续操作原来的应用。
另一标签页已连接时，在原页重连或刷新会直接显示被占用。另一标签页断开后，可在原页按 Enter 重试。刷新当前控制页时，会等待自身的旧连接结束，再恢复操作同一个桌面。 [多标签页重连验证](docs/verification/2026-12-02-m1-remote-peer-retry.md) · [刷新后重连验证](docs/verification/2026-12-02-m1-remote-reload-reconnect.md)
如果旧连接在等待期限内仍未结束，页面会提示稍后重连并保持输入暂停。页面在前台且没有其他控件占用焦点时，可按 Enter 重试。[重连等待超时验证](docs/verification/2026-12-02-m1-remote-retirement-timeout.md)
网关与合成器的私有控制连接超时也会触发网关替换。原窗口继续运行，通过更新后的链接和新的租约恢复操作。[控制连接超时验证](docs/verification/2026-11-23-m1-gateway-control-timeout.md)
10 秒内 5 次重启后停止重试，`restart-remote` 可显式恢复网关并生成新链接。
默认情况下，导出器退出后，本会话关闭远程输入，保留正在运行的应用。
在受监督的 Headless 会话中，可以用 `./luma desktop --recover-exporter` 启动，也可以给
`scripts/run-session.sh --direct-desktop` 加上 `--recover-exporter`。同一个核心最多替换两次已确认退出的导出器。
每次替换后需要重新读取 `remote-url` 并打开新链接。锁屏中的桌面仍须解锁。
如果超过替换次数、来源校验失败、监督连接丢失或无法确认旧输入已经结束，远程输入将保持关闭。
`restart-remote` 不能解除该状态，需要另启会话继续远程操作。停止整个会话会删除链接并关闭其端口。
[导出器恢复验证](docs/verification/2026-12-26-capture-recovery.md)
更新 SSH 转发的远端端口并保持本地地址后，重新打开新认证链接也会重新认证，无需依赖地址变化触发网页刷新。

网关每秒探测连接，3 秒收不到对应 pong 就停止转发并申请核心退役；输入/输出应用队列分别限制为
64 KiB / 2 MiB，过期或超限时断开。应用继续运行；核心确认终止边界后才开放下一连接。当前交接顺序与预算回归见
[远程输入交接验证](docs/verification/2026-11-06-m1-remote-input-integration.md)，早期网络结果保留于[原始记录](docs/verification/2026-11-06-m0-network.md)。
浏览器另外检查同一连接的往返与画面解码进度；失联后暂停操作并显示重新连接入口。
新候选使用 Debian 原版 noVNC，首帧和显示尺寸的协调由 Luma 的传输层处理。[原版 noVNC 验收](docs/verification/2026-12-10-stock-novnc-0b8145a.md)
静态桌面、单向/双向黑洞、导出器冻结和同页恢复已通过真实浏览器检查。
x11vnc 自动速率探测导致的重连等待已修复；证据及未覆盖范围见
[浏览器失联与恢复](docs/verification/2026-11-06-m1-remote-health.md)。

```bash
.local/venv/bin/python scripts/verify-remote.py
.local/venv/bin/python scripts/verify-remote.py --network
.local/venv/bin/python scripts/verify-remote.py --display
python3 scripts/verify-output-churn.py --cycles 500
python3 scripts/verify-output-churn.py --profile release --expect-shm --cycles 500
.local/venv/bin/python scripts/verify-remote-input-integration.py
.local/venv/bin/python scripts/verify-transport.py
python3 scripts/verify-remote-owner.py
/usr/bin/python3 scripts/verify-supervision.py --component remote
/usr/bin/python3 scripts/sessionctl.py <会话目录> restart-remote
```

该入口使用 noVNC 无损 RFB 导出独立 Xvfb 上的 Luma Wayland 输出，作为 M0 静态清晰度参考。

浏览器根据页面资源下载速度和 RFB 往返耗时选择 Hextile 或无损 Tight。工具栏的 **无损省流量** 显示当前模式，也可手动勾选用 Tight、取消用 Hextile。当前标签页刷新或重连会保留手动选择，点 **恢复自动** 可重新按链路状况选择。已协商支持的 **连续更新** 开关也会保留选择。标签页隐藏后，已就绪的桌面暂停常规画面请求，保留连接探测。回到前台时，浏览器先刷新画面再恢复输入，并沿用原来的更新偏好。[编码与流量验证](docs/verification/2026-11-06-m1-remote-health.md#慢链路自动使用无损-tight) · [刷新与恢复自动验证](docs/verification/2026-12-05-m4-encoding-preferences-reload.md)
自动模式在启动测速未判定窄带时，可以在链路持续恢复后切回 Hextile。连续五次 RFB 往返都不超过 80 ms 才切回，避免短时波动反复换编码。[链路恢复实测](docs/verification/2026-12-06-m4-automatic-encoding-recovery.md)
每条浏览器连接的待确认画面数据限制在 256 KiB 内，减少窄带下的探测与画面排队。Chromium 和 Firefox 已在每向 2 Mbit/s 的隔离链路实测 2560×1600 无损画面与键入回显。[高像素密度窄带验证](docs/verification/2026-11-06-m1-remote-health.md#高像素密度窄带传输)
双向和单向网络黑洞及 80 ms 注入往返延迟已有功能证据。完整网络故障矩阵、端到端延迟和 GPU 仍待验收。

WebRTC 会话的控制通道中断时，网关先让合成器释放旧租约的键鼠，再等待媒体进程退出。Chromium 已实测控制断流期间视频仍能解码，随后同页重连到原窗口，旧连接中的迟到输入不会释放新租约的键鼠。[视频会话断线验证](docs/verification/2026-11-23-m1-video-control-retirement.md)

实时视频原型在私有网络命名空间中捕获独立 Luma 会话的合成器输出。Chromium 已通过 WebRTC 解码
1280×800 VP8 画面。同源对照中，Hextile 保留了细文字和红蓝单像素条纹，VP8 采到更多运动更新。
私有丢包链路实测收到 RTP 重传，运动更新得到改善。显式配置本机私有 IPv4 地址后，认证页面提供实时画面按钮，信令和视频进程均绑定当前 RFB 租约。[同机直连验证](docs/verification/2026-11-22-m0-webrtc-live.md#网关信令与租约)

浏览器和桌面位于可双向传输 UDP 的私网时，可额外指定浏览器机器的私有 IPv4。页面可通过 SSH 本地转发访问，WebRTC 媒体在两个指定地址之间直连。UDP 不可达时使用无损 RFB。已在同一主机的两个独立网络命名空间验证。[双端私网直连验证](docs/verification/2026-11-23-m0-webrtc-lan.md)

```bash
read -r luma_desktop_ipv4 luma_browser_ipv4
scripts/run-session.sh --profile release --with-remote \
  --remote-video-address "$luma_desktop_ipv4" --remote-video-client-address "$luma_browser_ipv4"
```

当桌面和浏览器都能访问私网 TURN 服务时，可用 `--remote-video-turn-config` 启用中继。配置可选 UDP、TCP 或 TLS，默认使用 UDP。认证页面在开启实时画面时取得短期凭据。中继中断后保留无损 RFB 画面和输入。配置字段和隔离网络的实测结果见[私网 TURN 验证](docs/verification/2026-11-23-m0-webrtc-turn.md)及[TCP 与 TLS 验证](docs/verification/2026-11-23-m0-webrtc-turn-transports.md)。

实时画面暂时停更且 RTP 仍在到达时，页面先显示无损画布，待新帧到达后可恢复同一条视频连接。断流继续自动回退。[视频停滞复测](docs/verification/2026-11-23-m0-webrtc-presentation-recovery.md)

实时画面已连接后，预览发起桌面尺寸调整时会临时显示无损画面，并在新输出绘制完成后自动恢复实时画面。调整期间可点击「停止实时画面」取消恢复。锁屏或断线结束播放，解锁或重连后可手动开启。

Firefox 157.0 已实测 VP8 直连及 TURN UDP、TCP 和 TLS。Firefox 使用 TURN TLS 时，在 `browser` 填写由私网解析且证书覆盖的完整域名与端口，例如 `turn.home.arpa:5349`。Chromium 也可继续使用 IPv4 端点。[Firefox 验证](docs/verification/2026-11-23-m0-webrtc-firefox.md)

离线编码实验使用同一原生 Qt 场景比较 H.264 4:2:0、VP9 4:2:0 与 VP9 4:4:4，
通过 Chromium WebCodecs 解码并检查帧序和像素。它不改变上述远程入口，也不提供实时视频连接。
固定依赖安装在项目目录，复现方式如下；指标定义与实际结果见
[编码对照](docs/verification/2026-11-06-m0-encoding.md)。

```bash
scripts/bootstrap-video.sh
.local/venv/bin/python scripts/measure-encoding.py
```

现有无损链路的交互测量使用浏览器 `keydown` 到解码画布像素的同一时钟差值，
包含经过校准的带宽/传播延迟代理。运行 `.local/venv/bin/python scripts/measure-latency.py`，
结果与端点限制见 [输入到画布测量](docs/verification/2026-11-06-m0-latency.md)。
这项测量不覆盖物理显示，不能替代完整 input-to-photon 验收。

可用 `--tcp-loss-percent 0` 和 `--tcp-loss-percent 1` 在独立网络命名空间内对照 TCP 丢包。报告记录浏览器链路的实际内核丢包计数。[丢包与点击延迟实测](docs/verification/2026-12-06-m4-rfb-tcp-packet-loss.md)

混合缩放双屏可用 `--background-load --mixed-dpi-dual-output`，加 `--input-output secondary` 测量副屏上的 Qt 窗口。两种模式都核对两个输出在采样期间的动画像素。加 `--host-timing` 可记录 Qt 帧入队、Xvfb 画面、RFB 解码和浏览器画布采样。[主副屏实测](docs/verification/2026-11-26-m0-secondary-browser-latency.md)

原生 Wayland 与受管 X11 窗口可最小化后从 Dock 还原；Notes 标题栏右侧的减号可直接操作。
[验证记录](docs/verification/2026-11-06-m1-minimize.md)覆盖内容/矩形保留、父子窗口、Shell 重启和 2× 输出变化；
X11 恢复等待实际 buffer，支持 GTK 自身 deiconify；隐藏期间退出/崩溃会清理条目。
跨工作区和动画尚未实现；[X11 历史验证](docs/verification/2026-11-06-m1-minimize-x11.md)记录了当时的故障检查。

原生 Wayland 与受管 X11 窗口支持填满和全屏。Notes 的 **Fill** 填满 Dock 上方工作区，**Back** 恢复原矩形；
**Full / F11** 进入全屏，**Exit / F11** 返回进入前的状态。Qt Widgets/GTK 的对应请求也已验证。
全屏只呈现该窗口及其子窗口，透明区域以黑色填充；退出、最小化和输出缩小时保留可恢复的矩形。
原生 Wayland 应用的最小尺寸超过可用区域时，填满或全屏会按比例缩小画面，并换算鼠标与触摸坐标。填满时保留菜单栏和 Dock。[窄屏填满实测](docs/verification/2026-11-06-m0-remote-display.md#填满窗口适配窄工作区)
X11 还支持独立方向的最大化和初始布局提示，详见 [原生验证](docs/verification/2026-11-06-m1-window-layout.md)
与 [X11 验证](docs/verification/2026-11-06-m1-window-layout-x11.md)。真实多屏和完整状态矩阵尚未验收。

## 应用与窗口

在文件管理器中按 `Ctrl+Shift+.` 或 `Ctrl+H` 可切换当前标签页的隐藏文件显示。系统设置支持鼠标侧键、`Alt+←` / `Alt+→` 和 `Ctrl+[` / `Ctrl+]` 在访问过的页面之间切换。搜索期间不会切换历史页面。

私有快照新增 `applications`，每个窗口的 `application` 指向其归属。会话启动记录按 desktop-file ID 和实例登记，
未登记顶层窗口保留独立分组；从 Dock 主按钮激活该实例最近使用的窗口，数量按钮或右键菜单选择具体窗口。
[应用身份验证](docs/verification/2026-11-06-m1-applications.md)覆盖真实 Chrome、两个 Chromium 配置和多窗恢复。
当前应用元数据 bind/unbind 仅由已注册 worker 的原连接维护；普通 control peer 不再具有写入权限。验证客户端应通过真实 Launcher/应用服务启动，详见[调用主体验证](docs/verification/2026-11-16-m1-metadata-subject.md)。部分历史准备脚本尚待迁移。
Dock 现按应用实例显示，主按钮激活最近使用的窗口；数量按钮或右键打开逐窗菜单，菜单可还原最小化窗口。
同一个应用实例打开多扇窗口时，可在 Dock 的窗口菜单选择 **Minimize All Windows**。有窗口最小化时，可逐个还原，或选择 **Restore All Windows** 一次还原。窗口回到各自的桌面和原位置，当前桌面保持不变。[批量最小化验收](docs/verification/2026-12-10-dock-minimize-application-435c5286.md) · [批量还原验收](docs/verification/2026-12-10-dock-restore-application-c57d4eea.md)
从 Dock 选中另一桌面的窗口，可用 **Move Window Here** 将它移到当前桌面。同一应用实例有多扇窗口时，可用 **Move All Windows Here** 一起移来。窗口保留位置和最小化状态，原前台应用继续接收键盘输入。[逐窗移动验收](docs/verification/2026-12-10-dock-move-window-3caa7f2a.md) · [批量移动验收](docs/verification/2026-12-10-dock-move-application-18f101f0.md)
也可从同一菜单选择 **Move to Desktop 2** 等目标，直接将选中的窗口送到指定桌面。当前视图留在原桌面。[指定桌面验收](docs/verification/2026-12-10-dock-send-window-8b1fffef.md)
在 **System Settings → Appearance** 打开 **Show minimized windows separately**，可在 Dock 应用条末端看到每扇最小化窗口的独立入口。点击或用方向键选中后按空格即可还原原窗口。右键点击缩略图，或选中后按 Shift+F10 或 Menu，可打开对应窗口的菜单。同一应用的窗口分布在多个桌面时，可用名称提示或读屏名称区分桌面，还原会切到该窗口所在桌面。设置默认关闭，并随会话配置保存。[独立最小化窗口验收](docs/verification/2026-12-07-m2-dock-card-workspaces-099b89c.md)

独立入口在最小化窗口的缩略图旁显示应用图标。画面暂时不可用时，应用图标显示在缩略图框内。滚动停稳后预览随入口位置更新。刚最小化的窗口追加到缩略图区末端，可用 **End** 选中。Shell 重启后仍保留同一顺序。[Dock 缩略图顺序验收](docs/verification/2026-12-07-m2-dock-minimization-order-351ae4d.md)

右键点按 Dock 应用，选择 **Options → Pin to Dock** 可保留启动入口。单个窗口的最小化、填满、全屏和布局操作位于 **Window actions**。在子页按 **Esc** 可返回上一级。键盘用 **Super+F6** 进入 Dock。在侧边 Dock 用 ↑、↓ 逐行移动，Tab 可进入同一行的菜单按钮。选中应用后可按 **Shift+F10** 或 **Menu** 打开菜单。底部 Dock 也可按 ↓ 打开。固定入口按固定顺序排在运行中应用之前，应用退出后可从原入口重新打开。选择 **Options → Remove from Dock** 可移除固定状态，已打开的窗口继续运行。使用同一个 `--session-profile` 启动时会恢复固定顺序。

对于在 Luma 启动器外打开的系统 Chrome 或 Chromium，若能确认对应的系统入口，可通过 **Options → Keep … in Dock** 保留启动器。它不会保存当前网址、命令参数或临时配置。原窗口保持独立，在固定图标上取消固定也不会关窗。旧配置中不能确定浏览器的临时入口只允许移除。

固定应用处于停止状态时，也可以从它的 Dock 菜单选择 **Open**。该入口支持键盘和鼠标操作。
用键盘打开应用菜单后，按 **Esc** 可回到原按钮。如果只剩一个窗口，窗口数量按钮随之隐藏，焦点会回到同一应用的主按钮。此时按空格可激活剩下的窗口。[Dock 菜单焦点验证](docs/verification/2026-12-02-m1-dock-menu-return.md)
也可以用六点手柄把运行中的应用拖入固定区，看到插入线和 **Pin to Dock** 后松手。固定区为空时，拖到应用条的起点即可添加第一个固定项。
用六点手柄把固定项拖向桌面，看到 **Remove from Dock** 后松手即可取消固定。拖回 Dock 附近可取消这次操作，正在运行的应用仍显示在运行区。
拖动固定、移除或排序时，可在松手前按 **Esc** 撤回操作。
拖动固定项左侧的六点手柄可以调整顺序。拖到应用条边缘时，固定项会自动滚动。也可以从菜单选择 **Move Left**、**Move Right**，或在侧边 Dock 选择 **Move Up**、**Move Down** 与相邻项交换。更新后的顺序保存在会话配置中。
跨过多个位置时，可在同一菜单选择 **Move to Start** 或 **Move to End**，直接移到固定区的两端。

在 **System Settings → Appearance** 关闭 **Show indicators for open applications**（为打开的应用显示指示点），可以隐藏 Dock 中运行应用的圆点。默认开启。关闭后应用继续运行，最小化窗口的短线和启动错误提示仍会显示。

在 **System Settings → Appearance** 开启 **Show recently closed apps in the Dock** 后，应用条末端会显示当前会话最近正常退出的三个应用。这些应用曾打开窗口、未固定到 Dock，且当前未运行。点击带时钟标记的图标或在菜单选择 **Open** 即可重新打开，也可以选择 **Options → Pin to Dock**。关闭此选项会隐藏这些条目。最近记录保留在当前会话中，Shell 重启后仍可使用。

最近关闭项和前面的应用之间有一条分隔线。启用图标悬停放大时，相邻的最近关闭项会一起响应，放大效果只在各自的组内传递。

使用会话配置时，从最近关闭的应用重新打开 Files 会进入它保存的工作区，并恢复浮动窗口的位置与尺寸。窗口超出可用工作区时会调整到可见范围，配置仍保留原来的位置与尺寸。

在 **System Settings → Appearance** 的 **Dock position** 选 **Left、Bottom、Right**，可即时切换主屏 Dock 的位置。常驻 Dock 会为最大化窗口划定工作区。打开 **Automatically hide the Dock** 后，工作区会延伸到所选边缘。把指针移到该边缘中段或按 **Super+F6** 可唤出 Dock。全屏时，指针在该边缘中段停留约 0.4 秒可唤出 Dock。设置随会话配置保存。[全屏 Dock 验收](docs/verification/2026-12-06-m1-fullscreen-dock-fae11c0.md)
从已唤出的 Dock 拖动固定项时，Dock 会保持可见，松手后恢复自动隐藏。

从全屏应用拖出文件时，在 Dock 所在边缘中段停留约 0.4 秒可唤出 Dock。继续拖到目标应用并松手，可以在确认窗打开文件。按 Escape 可取消拖放。[全屏拖放验收](docs/verification/2026-12-06-m2-fullscreen-dock-drop-3bb18d4.md)

同一页面的 **Dock size** 可选 **Small、Medium、Large**，会调整 Dock 面板、图标和按钮。底部 Dock 的宽度与侧边 Dock 的高度会随可用空间收缩。矮屏上的底部 Dock 也会收紧高度与间距，为窗口留出空间。输出恢复高度后，Dock 恢复已保存的大小。更改立即生效，并随会话配置保存。

新建直连桌面默认不放大图标，已有配置沿用原选择。打开 **Magnify Dock icons** 后，指针所在的应用图标放大，两侧紧邻的图标也会轻微放大。指针靠近其中一侧时，该侧图标的放大幅度更大。点击区域和工作区尺寸保持原样。直连桌面和启用 **Reduce motion** 的会话直接切换图标大小。放大偏好随会话配置保存。

点击 Dock 的九宫格可打开应用列表。把指针停在应用图标上，或按 **Super+F6** 后用 Tab 选中应用，可查看名称。未声明图标的应用在底部空间足够时直接显示短名称。

Dock 的运行状态标记通常在图标下方，紧凑布局会将标记移到图标旁。省略号表示启动中，实心点表示有窗口，空心圈表示进程仍在运行但无窗口。箭头表示窗口已最小化，感叹号表示启动失败并可重试，叉号表示固定的应用当前不可用。未启动的固定项没有状态标记。
启动失败时，应用菜单会显示退出原因并聚焦 **Retry**。按 Enter、空格或点击即可重试。
在 Launcher 中选中搜索结果后，可打开 **Actions**，直接固定或移除应用。键盘按 → 进入 **Actions**，按 ← 返回原搜索结果。
常规底部 Dock 放不下所有应用时，可左右拖动图标下的滚动条。拖动不会切换前台窗口，点一下新露出的图标即可切换。[系统 Chrome 实测](docs/verification/2026-12-19-dock-719bcb75.md)

把指针移到应用条上，往下滚动鼠标滚轮可查看后续应用，往上滚动可返回开头。[Dock 滚轮验证](docs/verification/2026-11-21-m1-dock-scroll-settle.md#用普通鼠标滚轮浏览溢出的应用)
拖着文件时，把指针停在应用条的起点或末端，可向对应方向滚动。向前拖动最多滚到最后一个应用按钮，普通滚动可以继续到独立的窗口缩略图。目标应用出现后，将文件移到它的按钮上再松手。在带箭头的滚动区松手会取消拖放。拖到最小化缩略图时，Dock 会提示把文件移到应用图标上。在缩略图上松手会撤销拖放。[Dock 拖放提示验收](docs/verification/2026-12-07-m2-dock-card-file-feedback-83511ec.md)

拖到缺少文件接口的应用图标时，Dock 会提示另选能打开文件的应用。可以保持按住并移到另一个图标。在原图标上松手会取消投递。
窗口菜单支持方向键、Enter 和 Escape；Dock 的完整键盘导航与无障碍仍未验收。
Dock 与顶栏的窗口菜单按当前窗口状态启用操作。应用自行改变状态时，已经失效的按键会取消，Dock 将焦点交回同一个窗口行。
在 Dock 的逐窗菜单选中最小化的窗口，可直接选择 **Close Window**。Luma 会恢复原窗口，让应用显示保存确认等提示。
在顶栏 **Window** 菜单中，可用 Enter、数字键盘 Enter 或空格确认当前操作。
逐窗菜单从 Dock 向主屏内侧展开。窗口列表可以滚动，按方向键会把当前窗口滚入视野。空间足够时显示所选窗口的预览。[窄屏逐窗菜单验证](docs/verification/2026-11-06-m1-dock-applications.md#窄屏逐窗菜单)

单屏桌面调整宽高时，已打开的 Dock 窗口菜单会随之调整并保留聚焦项。如果调整时仍按住鼠标或确认键，菜单会关闭并撤销这次操作。

虚拟副屏断开或重新连接时，仍在原主屏上的 Dock 窗口菜单会保留当前项目和所选窗口。切换时正在按住的确认会撤销。[副屏拔插验证](docs/verification/2026-11-16-m1-window-menu-state.md#副屏拔插时保留-dock-窗口菜单)

应用有窗口位于其他工作区时，Dock 逐窗菜单会在标题旁显示桌面名。读屏会一起读取标题和桌面名，可以区分位于不同桌面的同名窗口。[工作区标签验证](docs/verification/2026-11-06-m1-dock-applications.md#逐窗菜单中的工作区名称)

Dock 逐窗菜单和应用动作页跟随明暗外观与高对比度设置。外观切换时，已打开的菜单继续保留所选窗口和键盘焦点。[配色验证](docs/verification/2026-11-20-m1-control-palette.md#dock-逐窗菜单与应用动作)

启动器、工作区菜单和顶栏 Window 菜单也使用桌面的主题配色。切换外观时，启动器和工作区菜单保留原来的检索结果或键盘焦点。[菜单配色验证](docs/verification/2026-11-20-m1-control-palette.md#启动器和工作区菜单)
对声明桌面动作的应用，右键 Dock 按钮或用键盘打开应用菜单，再选择 **Actions**。有窗口时可从最后一个窗口项按 ↓ 到达 **Actions**，进入后按 ← 或选 **Back** 返回原窗口列表。仍在运行但没有窗口的应用会直接显示动作。[Dock 桌面动作验证](docs/verification/2026-11-19-m1-dock-desktop-actions.md)
逐窗菜单选择原父窗口，再由合成器把焦点交给其模态窗口。新对话框晚于首帧取得 Wayland 窗口归属时，也会重新检查焦点。原生与认证 RFB 的 Qt 模态专项各通过 14 项，包括后台对话框和 Dock 期间的归属变化。`python3 scripts/verify-modal.py` 与附加 `--remote-input` 分别运行相同矩阵。[模态焦点验证](docs/verification/2026-11-19-m1-native-modal-admission.md)
[Dock 验证](docs/verification/2026-11-06-m1-dock-applications.md)包含登记期间点击、成员销毁、Shell 重启和原生菜单缩放。
点击 Dock 的 **L** 打开应用目录，按名称、ID 或说明搜索，再按 Enter 或点击启动。
主屏较窄时，启动器保持在主屏内，底边位于 Dock 上方。结果名称可显示两行，按 End 可滚动到末项。[窄屏启动器验证](docs/verification/2026-11-19-m1-launcher-catalog-live.md#窄屏启动器)

单屏桌面缩小时，启动器保留当前搜索和选中项。空间较矮时，应用搜索框与关闭按钮同排，聚焦的结果会滚入视野。 在 320×240 下，可进入 **Actions** 并返回当前应用结果，继续点按启动。[320×240 验证](docs/verification/2026-11-19-m1-launcher-catalog-live.md#320240-上的应用搜索与返回)
失败时保留列表并提供原因与 Retry；直接进程的启动中、无窗口、失败和退出状态可见，Shell 重启后恢复。
[启动器验证](docs/verification/2026-11-06-m1-application-launcher.md)记录 9 项目录、6 项服务和 10 项真实界面检查。
应用目录打开后可用 Tab、Shift+Tab、方向键、Home/End 和 Enter 搜索、选择、重试与关闭。
列表提供真实 AT-SPI 角色、名称、选中状态和 Press 动作；Escape 或关闭按钮会把焦点交还仍有效的原应用。
[启动器辅助技术入口](docs/verification/2026-11-19-m1-launcher-accessible-entry.md)记录原生 AT-SPI 从原应用焦点直接打开启动器、搜索和启动，以及关闭后的焦点恢复。
Orca 可读出启动器入口、选中结果、空结果和具体启动失败原因。条目修复后可以从当前查询直接重试。[Orca 播报与失败恢复](docs/verification/2026-11-19-m1-launcher-orca.md)
[键盘与无障碍验证](docs/verification/2026-11-06-m1-shell-accessibility.md)包含实际 AT-SPI 操作、
1.5×/2×、关闭后中文输入、原生嵌套弹窗、40 轮快速关闭重开及相关回归。
按 **Super+F6** 可从应用进入 Dock，用 Tab/Shift+Tab 或左右键导航，Space 操作当前项。窗口缩窄时，Dock 会滚动到当前聚焦的应用，并在空间不足时缩小应用按钮。[窄屏 Dock 验证](docs/verification/2026-11-21-m1-dock-scroll-settle.md#缩窄时保留-dock-键盘焦点)
根窗口 Escape 返回原应用；从 Dock 打开的弹窗先 Escape 回 Dock，再 Escape 返回应用。
Dock 的 **D1/D2…** 按钮打开工作区菜单，可创建、切换桌面，将当前应用窗口及其模态子窗口移到指定桌面，或关闭当前桌面。关闭后窗口迁移到左邻桌面；关闭第一个桌面时迁移到右邻，最后一个桌面不能关闭。当前上限为 16 个桌面，编号在会话内单调增加。
**Super+←/→** 循环切换桌面，**Super+Shift+←/→** 移动活动窗口的完整模态树并留在原桌面。Dock 和应用切换器激活其他桌面的窗口时会进入目标桌面；全屏时可先按 Super+F6 进入 Dock。
Qt/X11新窗口可用 `python3 scripts/verify-workspaces.py --x11-launch` 验证；附加 `--owner-binding-race` 检查绑定期间切换桌面，附加 `--owner-binding-transition close` 检查关闭源桌面。实际竞争与初始呈现边界见[X11绑定验证](docs/verification/2026-11-16-m1-workspace-x11-binding.md)。
X11后台晚出窗的画面与输入可附加 `--first-map-admission` 验证；再附加 `--owner-proof-admission` 可暂扣原owner证明提交。两者与 `--x11-launch --owner-binding-race` 一起使用，范围及实际菜单/未托管应用回归见[呈现准入验证](docs/verification/2026-11-16-m1-workspace-admission.md)。
原生子进程准入可用 `python3 scripts/verify-workspaces.py --wayland-child-admission` 验证；附加 `--native-owner-admission` 暂扣原owner登记，附加 `--remote-input` 检查真实RFB。两级暂停、实际父子进程和独立原生应用范围见[原生连接准入](docs/verification/2026-11-16-m1-workspace-native-child.md)。
当前策略为单输出上的全局工作区。使用 `--session-profile` 时可跨启动恢复已保存的桌面列表、当前桌面和编号。真实 Qt/GTK/Chromium/XWayland 指定操作已验证，同一应用的多窗口归属、多屏、总览和完整故障与输入矩阵仍待实现或验收。[工作区持久化验证](docs/verification/2026-11-19-m1-workspace-profile.md)

移入新工作区的窗口可立即使用，其归属会等目标工作区保存后再写盘。保存暂时失败时，会话自动重试。[新工作区保存与崩溃恢复验证](docs/verification/2026-12-02-m1-workspace-creation-crash.md)
在 **Desktops → Rename Current Desktop…** 可以为当前桌面命名。也可以用方向键选中任意桌面，再按 **F2** 编辑名称，当前桌面继续保持活动。清空名称并保存会恢复默认编号名称。自定义名称用于桌面菜单和 Dock 窗口移动目标，使用 `--session-profile` 时会随会话保存。[桌面命名验收](docs/verification/2026-12-10-desktop-names-772ee716.md) · [F2 重命名验收](docs/verification/2026-12-10-background-desktop-name-accfe786.md)

按 **Super+D** 或从 **Desktops → Show Desktop** 暂时隐藏当前工作区的应用窗口。再次按 **Super+D** 或选择 **Restore Windows** 返回。通过 Dock、切换器或 Launcher 激活应用也会退出显示桌面。[显示桌面验证](docs/verification/2026-11-19-m2-show-desktop.md)

在 **System Settings → Appearance → Hot Corners** 可以为四个角分别选择显示桌面、窗口总览或应用总览。默认全部关闭。启用后，把指针停在屏幕外角约 0.4 秒即可触发。也可以为某个角指定 Super、Ctrl、Shift 或 Alt，进入角落前按住该键。多屏之间的接缝不会触发。[热角验收](docs/verification/2026-12-07-m2-hot-corners-90fb4fc.md)

在 **System Settings → Wallpaper → Click wallpaper to show desktop** 可选择始终启用、仅在应用分组模式启用或关闭。默认关闭。启用后，在桌面空白处单击可暂时隐藏窗口，再点一次恢复原窗口和焦点。[壁纸点击验收](docs/verification/2026-12-07-m2-wallpaper-click-4914026.md)

新会话默认显示内置的 Blue Hour 壁纸。在 **System Settings → Wallpaper** 选择本地 PNG、JPEG 或 WebP，可即时更换桌面背景。设置会保存独立的图片副本，使用同一会话配置重启后仍可显示。选 **Use Default** 恢复内置壁纸。无法解码已保存的图片时，桌面和设置预览也会使用内置壁纸。[默认壁纸验证](docs/verification/2026-11-21-m2-bundled-wallpaper.md)

虚拟双屏会话可先在 **Wallpaper display** 选择主显示器或副显示器，再选图或恢复默认。两张壁纸独立保存，切回单屏期间仍保留副屏壁纸。[逐屏壁纸验证](docs/verification/2026-11-19-m2-dual-wallpaper.md)

导入壁纸后，可为每块显示器分别选择 **Fill**、**Fit** 或 **Stretch**。预览按所选显示器的比例绘制。恢复默认背景后，再次选图会沿用该屏的缩放方式。[壁纸缩放验证](docs/verification/2026-11-20-m2-wallpaper-fit.md)

在同一页面打开 **Show Desktop Items**，桌面会显示当前配置的 Desktop 目录中的文件和文件夹。双击项目并确认 **Open** 可用应用打开文件，或在 Files 打开文件夹。该开关随会话配置保存。[桌面项目验证](docs/verification/2026-11-19-m2-desktop-items.md)

在同一页面的 **Sort Desktop Items** 可按名称、修改时间、大小或扩展名排列图标。原选中项保持选中，设置随会话配置保存。[桌面排序验证](docs/verification/2026-12-07-m2-desktop-item-order-8b9b52b.md)

启用桌面项目后，按 **Super+F3** 可显示并聚焦图标。方向键或 Tab 切换项目，Page Up 和 Page Down 按可见行数翻页，Enter 或 Space 打开确认窗。按 Escape 从确认窗回到原图标，再按一次回到原窗口。进入前已显示桌面时，退出图标导航后保持显示桌面。[键盘与读屏验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md)

图标获得键盘焦点后，可直接输入名称开头来定位文件或文件夹。命中的图标会滚动到可见区域，无需区分大小写。停约一秒后，可以输入新的前缀。[按名称定位验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#用文字定位桌面图标)

**Ctrl+点击** 增减桌面选项，**Shift+点击** 选择范围。点击时 Files 可以继续保有键盘焦点。使用键盘时，按 **Super+F3** 进入桌面图标，再用 **Ctrl+Space** 增减单项，或按 **Ctrl+A** 全选。复制、剪切和拖入 Files 按整个选区执行。[跨窗口点击验证](docs/verification/2026-12-07-m2-desktop-pointer-modifiers-bb47991.md) · [桌面多选验证](docs/verification/2026-12-07-m2-desktop-multiple-items-45dce8d.md)

在桌面图标导航中选中项目并按 **Ctrl+C**，或从右键菜单选择 **Copy Item**。在 Files 的目标目录按 **Ctrl+V**，即可复制文件、文件夹或符号链接。按 **Ctrl+Shift+C** 复制路径文本，或按 **Ctrl+Alt+C** 复制文件 URL。文件名含换行或非 UTF-8 字节时，用 URL 保留原始文件名。[桌面复制验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#复制桌面项目到-files)

用 **Ctrl+X** 或图标右键菜单的 **Cut Item** 剪切桌面项目，再到 Files 的目标目录按 **Ctrl+V** 移动。移动完成后可在 Files 中撤销。粘贴回桌面原目录时保留剪切，可继续选择其他目录。[桌面剪切验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#剪切桌面项目并移动到-files)

也可以把桌面图标拖到 Files 列表的空白处或其中的文件夹行进行复制。把目录拖到正在运行的 Files Dock 图标会在原窗口打开一个标签。按 Escape 可取消仍按住的拖放。[桌面拖放验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#从桌面拖放到-files)

在 Files 的 **Locations → Desktop** 可以打开系统配置的桌面目录。把项目拖到该入口即可复制，按住 Shift 从 Files 拖入可以移动，移动后可用 **Undo** 撤销。

复制或剪切后，可在 Files 中右键单个可写文件夹并选择 **Paste Into Folder**，直接粘贴到该目录。操作后仍停在原来的列表，移动可用 **Undo** 撤销。

在 Files 的只读目录中仍可复制文件。剪切和粘贴不可用，原剪贴板内容保留，返回可写目录后可以继续粘贴。[只读目录剪贴板验证](docs/verification/2026-12-02-m1-readonly-clipboard.md)

当同一 Files 应用打开多个窗口时，已完成的文件任务和撤销结果会同步到其他窗口的 **History** 和 **Queue**。任一窗口的 **Undo** 都可撤销当前最新的可撤销任务。若确认时已有更新的结果，Files 会先刷新记录。

文件任务正在运行或等待同名冲突时，可以从另一个 Files 窗口打开 **Queue**，找到该批次并点 **Cancel batch**。已完成的项目保留，尚未开始的项目取消。

多个 Files 窗口或进程共用同一队列时，新提交的批次按入队顺序执行。原 Files 进程退出后，留下的未开始项目可在 **Queue → Resume unstarted** 重新排队。

**Queue** 会优先显示仍需继续或检查的批次，下方最多显示 100 条已处理记录。重新登录后可以从原批次继续未开始的项目，或在 **Details** 中检查中断项。

右键点击可见的桌面图标，可以选择 **Open…**、**Copy Path** 或 **Copy File URL**。选择 **Show in Files…** 并确认后，Files 会打开桌面目录并选中原文件或文件夹。只要能读取桌面目录并识别条目，也可以定位不可读的项目。键盘导航时按 **Shift+F10** 或菜单键打开所选图标的菜单，用方向键选择并按 Enter 确认。[图标菜单验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#桌面图标的操作菜单)

**Show in Files…** 的确认窗就绪后会聚焦确认按钮。再按一次 Enter 即可定位项目，按 Escape 返回原图标。

目录实时刷新时，焦点可跟随改名后的图标。选中项移走后，焦点停在附近的图标。输出尺寸变化时，当前键盘项保持可见。[桌面图标验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#刷新时保留图标焦点)

双屏会话中，Super+F3 在主屏打开图标导航，副屏保留窗口画面并接受点击。[双屏图标焦点验证](docs/verification/2026-11-19-m2-desktop-items-keyboard.md#双屏保留副屏窗口)

在 **System Settings → Wallpaper** 勾选 **Show Calendar Widget** 可显示当月月历。月历按会话本地时间高亮今天，开关独立于壁纸和桌面图标，随会话配置保存。[月历验证](docs/verification/2026-11-19-m2-desktop-calendar.md)

用 `scripts/run-session.sh --with-widgets` 启动会话，可在主屏桌面显示本地时钟和系统运行时长。也可以用 `--widget-manifest <JSON>` 声明最多四张卡片及各自的读取权限。两种入口均需显式启用。[清单格式与运行验证](docs/verification/2026-11-20-m5-widget-host.md)

清单可声明 Python 小组件。启动时加上 `--allow-widget-extensions`，每个扩展会在独立沙箱内运行，按清单接收数据并返回一段卡片文字。可执行扩展需要锁定版本的 Bubblewrap 和系统 libseccomp。[扩展清单、示例与验证](docs/verification/2026-11-20-m5-widget-extensions.md)

用 `--with-widget-manager --session-profile <目录>` 启动，可在 **System Settings → Widgets** 导入单扩展清单、确认权限、停用或移除。设置即时生效，同一会话配置重开后继续使用已审阅的源码副本和授权。[图形化扩展管理](docs/verification/2026-11-20-m5-widget-manager.md)

运行 `python3 scripts/verify-workspaces.py`，附加 `--remote-input`、`--pointer`、`--atspi-actions`、`--capacity`、`--hidden-output` 或 `--toolkits` 可分别检查对应路径，范围和原失败见[工作区验证](docs/verification/2026-11-16-m1-workspaces.md)。
[首次键盘入口验证](docs/verification/2026-11-06-m1-dock-keyboard.md)记录正常、弹窗、全屏、重启及远程场景。
运行脚本新建的私有 Xvfb 会话已验证窗口外松键后首次恢复。[原生输入验证](docs/verification/2026-11-06-m1-native-host-keys.md)
Orca 已在原生会话中播报四角平铺、还原及两个窗口菜单的窄屏尺寸限制。I06 仍有历史失败，完整读屏、共享宿主与物理多键盘待验收。[Orca 验证](docs/verification/2026-11-19-m2-orca-window-tiling.md)
复现专项可运行 `python3 scripts/verify-shell-accessibility.py --with-ime`、
`python3 scripts/verify-shell-accessibility.py --with-ime --rapid-reopen-only 40` 和
`python3 scripts/verify-popup-focus.py`。
Files 通过 MIME 处理器打开所选文件，支持直接使用默认应用和打开方式确认。完整 A05 继续开放。[默认打开验证](docs/verification/2026-11-17-m2-direct-default-open.md) · [打开方式验证](docs/verification/2026-11-16-m2-open-with.md)

在启动器中搜索 **Luma Terminal** 或“终端”，即可用 Debian 原版 VTE 从用户主目录打开交互式 shell。工作区的 `scripts/bootstrap.sh` 和当前修订的 `releasectl.py stage` 自动准备该运行时。已有工作区也可以单独运行 `scripts/bootstrap-terminal.sh`。[VTE 终端验收](docs/verification/2026-12-10-stock-foot-d007ad6.md#vte-终端集成)

Launcher 与 Dock 的 **New Window**、Files 的 **Open in Terminal** 均使用会话所选终端。VTE 读取现有配置里的字体、配色、内边距和初始行列数。以 `--with-ime` 启动后，用 `Ctrl+Space` 切换中文输入。

```bash
scripts/bootstrap-vte-terminal.sh
scripts/run-session.sh --profile release --with-ime
```

在 Terminal 的启动器结果或 Dock 窗口菜单中选择 **Actions → New Window**，可从主目录新开一个独立终端。每个窗口使用自己的 shell 与 PTY。[新窗口验证](docs/verification/2026-11-20-m3-terminal.md#新建独立终端窗口)

在 Files 中右键单个文件夹并选择 **Open in Terminal**，可在所选文件夹中打开独立终端。右键列表空白处，或在 **Actions** 中选择 **Open Current Folder in Terminal**，可在当前标签的目录中打开终端。

「打开方式」窗口随主屏调整宽高。按方向键、Home、End 或翻页键选择应用时，当前项会滚入视野。[窄屏打开方式验证](docs/verification/2026-11-16-m2-open-with.md#窄屏打开方式)

`Terminal=true` 条目也使用会话所选终端。从启动器或 Files 的“打开方式”启动时，传入桌面条目指定的命令、参数和工作目录。[终端应用验证](docs/verification/2026-11-19-m1-terminal-launcher.md)

启动器和 Files 通过私有总线启动 `DBusActivatable=true` 的应用，运行需要 `busctl`。启动器普通启动使用 `Activate`。Files 的默认打开和 Open With 使用 `Open` 交付所选文件，已验证冷启动、复用同一阅读器及失败反馈。固定项和完整目录兼容仍待验收。[D-Bus 应用激活验证](docs/verification/2026-11-19-m1-dbus-launcher.md) · [D-Bus 文档打开验证](docs/verification/2026-11-19-m2-dbus-open.md)

有前台启动授权时，Luma 通过 `XDG_ACTIVATION_TOKEN` 向 `Exec` 子进程交付启动令牌，通过 `activation-token` 参数向 D-Bus 应用交付。原生 Wayland 应用可以指定本次启动要激活的窗口，包括尚未映射的窗口。令牌只能使用一次，用户重新选择前台窗口后，旧令牌随即失去前台权限。[Wayland 启动令牌验证](docs/verification/2026-11-19-m1-launch-activation-token.md)

原生 Wayland 前台应用也可以凭刚收到的键盘或鼠标事件申请一次性令牌，并将焦点交给另一个应用的指定窗口。目标在其他工作区时，Luma 等窗口就绪后切换到它所在的工作区。令牌从按下时起有效五秒，前台改选或远程输入租约结束会撤销授权。[客户端激活验证](docs/verification/2026-11-19-m1-client-activation.md) · [跨工作区激活验证](docs/verification/2026-11-19-m1-client-workspace-activation.md)

启用 XWayland 时，声明 `StartupNotify=true` 的普通应用会获得 X11 启动通知。`Exec` 子进程通过 `DESKTOP_STARTUP_ID` 接收 ID，D-Bus 应用通过 `desktop-startup-id` 接收。窗口通过归属确认后，Luma 优先激活启动 ID 匹配的窗口。窗口自身没有 `_NET_STARTUP_ID` 时，可以继承同一 X11 连接上仍有效的窗口组首领的 ID。[XWayland 启动通知验证](docs/verification/2026-11-19-m1-x11-startup.md) · [窗口组验证](docs/verification/2026-11-19-m1-x11-startup-groups.md)

其他 X11 启动器发出的启动通知显示在菜单栏。收到完成通知、匹配的窗口出现或等待超时后，菜单栏恢复原状态。应用与窗口归属及前台切换继续按 Luma 的输入和窗口校验处理。[外部启动通知验证](docs/verification/2026-11-19-m1-external-x11-startup.md)

在启动器选中应用后，点击 **Actions** 或按右方向键可查看应用声明的桌面动作。按左方向键或点 **Back** 返回原搜索。D-Bus 应用的动作使用 `ActivateAction`。其他应用执行动作自己的 `Exec` 命令。[桌面动作验证](docs/verification/2026-11-19-m1-desktop-actions.md)

应用操作页在矮屏上保留聚焦命令及 **Pin to Dock**。调整单屏宽高时保留所选命令，返回应用列表后可继续原搜索。

**Super+Tab** 预览应用，**Super+Tab 上方的实体键**预览同一应用的窗口，包括可以独立操作的工具窗。该键在 US 键盘上标为反引号。选中有模态对话框的窗口时，对话框会接收焦点。按住 Shift 可反向切换，Shift 和 Super 的按下顺序均可。释放最后一个 Super 确认，Escape 取消。[工具窗切换验证](docs/verification/2026-11-06-m1-window-switcher.md#同应用切换中的工具窗)

启动时用 `scripts/run-session.sh --profile release --keyboard-layout de` 选择德语键盘，或用 `--keyboard-layout us --keyboard-variant dvorak` 选择 US Dvorak。快捷键 **Super+D** 和 **Super+L** 随布局的字母键位，分别显示桌面和锁定会话。[键盘布局验证](docs/verification/2026-12-02-m1-keyboard-layout.md)

在 **System Settings → Keyboard** 选择布局和变体。本机会话可点击 **Apply Now** 即时使用。使用 `--session-profile` 时，**Save for Next Session** 将选择保存到下次启动。选择 **Session default** 恢复会话默认键位，显式启动参数可覆盖保存值。[键盘设置说明](settings/README.md#keyboard)

认证 RFB 会话可点击 **Apply and Reconnect**，然后在原浏览器页面点 **Reconnect**。设置会应用到当前会话，原应用窗口继续运行。[远程即时切换验证](docs/verification/2026-12-02-m1-rfb-keyboard-layout.md)

离屏远程会话也支持上述操作，原采集程序保持运行。底部 Dock 根据可用宽度安排完整的应用按钮，矮屏侧栏并排显示工具按钮。[键盘和 Dock 实测](docs/verification/2026-12-19-dock-5a2865b5.md)

**Keyboard Shortcuts** 可更改显示桌面、锁屏、停止共享、工作区总览和应用总览的组合。设置会检查重复绑定，其他固定系统组合仍保留。使用持久会话配置时，下次启动可恢复已保存的选择。[系统快捷键配置](docs/verification/2026-12-02-m1-shortcut-settings.md) · [总览快捷键验收](docs/verification/2026-12-09-overview-shortcuts-584ec53.md)

应用切换预览和窗口总览打开时，当前锁屏快捷键仍可锁定会话。解锁会回到原编辑器。锁屏前未提交的拼音会清除，已提交文字保留。[预览中锁屏验证](docs/verification/2026-12-02-m1-preview-lock-priority.md)

窗口在预览期间改名时，切换器会显示新标题，并保留当前选中窗口和候选顺序。[实时标题验证](docs/verification/2026-11-06-m1-window-switcher.md#预览期间更新窗口标题)

预览其他桌面的窗口时，焦点留在当前桌面。确认后会进入目标桌面并直接聚焦选中的窗口。最小化的目标也会恢复。[跨桌面验证](docs/verification/2026-11-06-m1-window-switcher.md#跨桌面确认时直接聚焦选中的窗口)
Dock 的 Apps/Windows 提供鼠标入口，预览保持原编辑焦点。US 布局下两种修饰键顺序均已验证。[切换器验证](docs/verification/2026-11-06-m1-window-switcher.md#两种修饰键顺序)
[切换器首版验证](docs/verification/2026-11-06-m1-window-switcher.md)记录同一 debug 构建的 40 项专项，
包括 IME 等待队列、健康远程取消、全屏、缩放与长标题消息预算。
[Fcitx 在途键修复](docs/verification/2026-11-06-m1-ime-inflight.md)阻止新焦点握手前的旧虚拟键回送，
普通键/Shift 专项、预算拒绝、Shell 重启及相关回归共 78 项和浏览器中文重新聚焦 40 轮通过。
更多键盘布局和完整异步输入法矩阵仍待验证。
[核心远程租约专项](docs/verification/2026-11-06-m1-remote-input-core.md)新增显式 source、连接 owner、
输入退役与终止标记门禁；65 项运行检查及 24 项状态测试通过，包含冻结 Fcitx 的真实旧英文/中文回送阻断。
默认远程 launcher 现要求固定四补丁 exporter、持久 gateway owner 与父进程监督连接；优先使用已校验的 `.local/remote-exporter-current` 选择，旧构建目录保留。第四补丁修复真实 RFB Shift+Tab，来源、宿主事件、持有断线及集成回归见[窗口状态与逆向导航](docs/verification/2026-11-16-m1-window-menu-state.md)。
完整接线已用真实下游旧输入队列、网关崩溃、导出器死亡与旧 HTTP 请求验证；
范围、失败历史及剩余边界见[远程输入交接验证](docs/verification/2026-11-06-m1-remote-input-integration.md)。
固定 `us(altgr-intl)` 映射下的受限 modifier 路径可用；持久 lock/latch 或映射变化会拒绝交接，尚无原会话恢复策略。
接口见[核心协议](docs/tasks/m1-remote-input-core.md)。[Shell 跨租约迟到命令](docs/verification/2026-11-06-m1-shell-input-lease.md)已确认仍会改变新连接焦点，正在按[原始输入归属任务](docs/tasks/m1-shell-input-authority.md)修复；source 替换仍未验收。
[唯一 Shell 控制连接与恢复](docs/verification/2026-11-06-m1-shell-registration.md)已实现并通过真实登记/原生辅助技术及恢复回归。
[Qt 输入来源原型](docs/verification/2026-11-06-m1-qt-input-receipt-prototype.md)验证主要Quick携带路径，Shortcut仍有两项失败；两项前置工作均不代表跨租约故障已修复。
[产品 Qt 与 Shell 输入桥](docs/verification/2026-11-06-m1-shell-input-bridge.md)已接入固定构建和实际Shell；普通应用不启用私有feed。[Dock原始手势消费](docs/verification/2026-11-06-m1-shell-actions.md)已接现有应用左键，真实跨租约迟到新API请求被拒绝，新输入保持可用。[AT-SPI按键复制](docs/verification/2026-11-06-m1-atspi-key-copy.md)已修复，保留监听的Space/长按、实际消费与跨租约旧副本拒绝已有证据；固定QtGui与Wayland双库并由自有Python入口选择，外部应用保持自身库。[显式最小化顺序](docs/verification/2026-11-06-m1-minimize-intent.md)已修复并有原生/X11对照；[首次纯键盘入口](docs/verification/2026-11-06-m1-dock-keyboard.md)已接 Super+F6；[后续松键修复](docs/verification/2026-11-06-m1-native-host-keys.md)仅覆盖自有 Xvfb/单 XTEST 配置。popup打开已接原输入与准确角色授权；菜单选项/切换器/启动入口及完整隔离仍未验收，一次GTK→Chromium剪贴板超时继续待定位。
[XWM 元数据隔离](docs/verification/2026-11-06-m1-xwm-isolation.md)已验证私有 XWayland 暂停时的原生输入与控制响应。
[选择数据隔离与 INCR](docs/verification/2026-11-06-m1-xwm-selection.md)修复了 TARGETS 阻塞，
25 项协议检查与双向传输中 XWayland 退出的 8 项检查通过，含原始字节一致性、背压和原生应用继续输入。
[XWM 主动关闭](docs/verification/2026-11-06-m1-xwm-shutdown.md)修复了服务器停住时读取线程无法退出的问题。
同一构建的 70 项检查通过，包含真实 RandR 回复等待、三种读取线程阻塞状态和双向 INCR 中主动关闭。
全局并发、写入背压和完整故障矩阵仍未验收，不能据这些切片宣称完整隔离。

Shell 意外退出会自动恢复并重新订阅窗口；10 秒内 5 次重启后停止自动重试，应用保持运行。
可用启动时输出的会话目录检查或恢复，工具会校验进程身份，避免对已退出会话的旧 PID 发信号：

```bash
/usr/bin/python3 scripts/lumactl.py <会话目录> snapshot
/usr/bin/python3 scripts/lumactl.py <会话目录> set-scale 1.5
/usr/bin/python3 scripts/lumactl.py <会话目录> metrics
/usr/bin/python3 scripts/sessionctl.py <会话目录> restart-shell
/usr/bin/python3 scripts/sessionctl.py <会话目录> stop
```

`sessionctl.py <会话目录> status` 会区分 Shell 正在启动、正在恢复和已就绪。`running` 表示本代 Shell 已注册、应用目录已同步，Dock 和菜单栏已提交缓冲。最近一次 Shell 退出和就绪时间记录在会话状态中。[Shell 恢复验证](docs/verification/2026-11-19-m0-shell-readiness.md)

桌面已解锁且拥有键盘焦点时，可按住 **Ctrl + 左 Alt + Shift** 再按 **End**，紧急结束当前 Luma 会话。Shell 无响应时仍可触发。宿主截获组合、会话已锁定或合成器无响应时，可在宿主终端运行上面的 `sessionctl.py … stop`。[紧急退出验证](docs/verification/2026-12-02-m1-emergency-session-exit.md)

按住 Dock 的 **Close Window** 时若 Shell 意外退出，替换后的菜单会丢弃原动作。对另一工作区的窗口执行此操作时，原生和认证远程会话均实测保留当前工作区及两份 Notes 草稿。[按住关闭时的恢复验证](docs/verification/2026-11-16-m1-workspace-shell-recovery.md#按住跨工作区关闭时替换-shell)

Dock 或窗口菜单借用键盘焦点时，如果 Shell 意外退出，合成器会释放这次借用中的按键，并把输入交回原应用。用键盘和右键打开菜单后按住 Shift 的恢复路径，均已通过原生与认证 RFB 验证。[键盘入口验证](docs/verification/2026-12-02-m1-shell-borrowed-key-recovery.md) · [右键菜单验证](docs/verification/2026-12-02-m1-shell-pointer-menu-recovery.md)

如果右键菜单从没有活动窗口的桌面获得焦点，Shell 退出后会清理菜单按键，桌面保持无焦点。随后可在新的 Dock 里选择要继续使用的应用。[空白桌面恢复验证](docs/verification/2026-12-03-m1-shell-popup-unfocused.md)

Shell 启动超过 10 秒仍未就绪时，会话监管器会替换它。连续五次自动替换均未就绪后，状态停在 `restart_limited`，可用 `sessionctl.py <会话目录> restart-shell` 显式恢复。[Shell 启动超时验证](docs/verification/2026-11-19-m0-shell-startup-timeout.md)

Shell 就绪后，Qt 主事件循环持续应答监管探测。探测等待超过 5 秒时，监管器记录 `health_timeout` 并替换 Shell。反复超时也会触发 `restart_limited`。[Shell 就绪后卡死验证](docs/verification/2026-11-19-m0-shell-health-timeout.md)

XWayland 退出后，合成器会在原显示号启动新的 X11 服务。原有 Wayland 窗口可继续操作，已断开的 X11 应用可以重新打开。若 20 秒内三次自动重试后服务再次退出，`sessionctl status` 将 XWayland 标记为 `restart_limited`。可用 `sessionctl.py <会话目录> restart-xwayland` 手动恢复。[XWayland 恢复验证](docs/verification/2026-11-23-m1-xwayland-restart.md)

默认启动配置下，合成器或私有显示后端退出时，监管器关闭远程入口并回收会话。收尾后仍可用 `sessionctl.py <会话目录> status` 查看 `session_failure` 或正常停止状态。需要重新使用桌面时，运行原启动命令创建新会话。[会话退出验证](docs/verification/2026-11-19-m0-core-session-exit.md)

合成器主事件循环超过 5 秒未应答监管探测时，会话也会按故障流程收尾，并在终态记录 `health_timeout`。[合成器卡死验证](docs/verification/2026-11-19-m0-core-health-timeout.md)

如需跨启动保留外观、默认应用等配置以及 Files 任务记录，可使用持久配置目录。每次会话继续使用新的运行目录和远程凭据，同一配置目录同时只允许一个会话使用。

```bash
scripts/run-session.sh --session-profile "$PWD/.local/profiles/desktop"
```

首次使用空目录。以后用同一路径重开即可。新建个人配置或使用 `--desktop-preview` 时，Dock 会固定 Files、可用的 Luma Terminal、Luma Notes 和 System Settings。点击图标可启动应用，右键选择 **Remove from Dock** 可取消固定。全部移除后，重开仍会保留空布局。已有配置和未启用预览的普通临时会话不会自动添加这些图标。

实测包含合成器意外退出后恢复 Dark、读取原 Files 任务及撤销。[持久会话配置](docs/verification/2026-11-19-m3-session-profile.md)

在持久会话中添加 `--recover-core` 后，合成器、私有 Xvfb 或私有 D-Bus 退出时，监督进程会沿用原配置、启动选项和会话目录，重建显示服务、合成器和应用环境。已启用锁屏时，新会话从保护状态开始。远程用户用根目录更新后的 `remote-url` 重新连接。[会话自动恢复](docs/verification/2026-11-23-m1-core-recovery.md)

同时启用 `--with-logind-sleep-lock` 时，新会话先呈现黑色保护帧，等 logind 确认系统已唤醒后才显示锁屏认证。如果 logind 暂时无法识别新会话，黑屏持续到绑定恢复。仍可通过 `sessionctl.py <会话目录> stop` 停止会话。[Core 恢复期间的挂起保护](docs/verification/2026-11-23-m3-logind-core-recovery.md)

## 显示与配置恢复

原生会话会恢复同一 profile 中已应用的单屏尺寸和缩放，以及虚拟副屏的连接状态、缩放和旋转。两种拓扑分别保存。远程桌面继续从浏览器协商尺寸。[显示设置恢复](docs/verification/2026-11-23-m3-display-profile.md)

停止使用原 profile 的会话后，可以把设置保存为一个独立的检查点。回退时，将检查点路径传给 `--session-profile`。检查点包含外观、显示、默认应用和已导入的壁纸等配置，应用数据与会话状态从空目录开始。[配置检查点验证](docs/verification/2026-11-20-m3-profile-checkpoint.md)

```bash
/usr/bin/python3 scripts/profilectl.py checkpoint "$PWD/.local/profiles/desktop" "$PWD/.local/profiles/before-update"
scripts/run-session.sh --session-profile "$PWD/.local/profiles/before-update"
```

在已完成本机构建准备的工作区中，`releasectl.py` 可以从指定 Git 提交制作独立版本包。激活后，下次启动使用该版本的合成器、Shell、应用和项目 Qt 运行时。预览可用 `launch --bundle <名称> -- <会话选项>`，回到上次激活的版本可用 `rollback`。[版本包与回退验证](docs/verification/2026-11-20-m3-desktop-release-bundles.md)

```bash
/usr/bin/python3 scripts/releasectl.py stage desktop-1 --revision HEAD
/usr/bin/python3 scripts/releasectl.py activate desktop-1
/usr/bin/python3 scripts/releasectl.py launch -- --session-profile "$PWD/.local/profiles/desktop"
```

`releasectl.py list` 列出本机版本和保护状态。用 `remove <版本名>` 回收指定的空闲版本。当前版本、回退版本和正在使用的版本受保护。[版本清单与回收](docs/verification/2026-11-20-m3-desktop-release-bundles.md#版本清单与回收)

新版本包使用系统安装的浏览器。带历史 Chromium 的封存包可用 `launch --bundle <名称>` 显式复验，默认启动、激活和回退只接受使用系统浏览器的包。`stage` 和 `install` 发布版本前查找同一版本库中最近可校验的版本，复用文件内容、权限和属主属组一致的运行时文件。回收被复用的旧版本后，新版仍可独立启动和导出。

`releasectl.py prune-candidates` 预览超过 72 小时的空闲 Git 候选包，加 `--apply` 执行。仍要复验的旧候选可用 `--keep <版本名>` 保留。当前版、回退版、在用版和其他命名的版本包受到保护。[批量回收候选](docs/verification/2026-11-20-m3-desktop-release-bundles.md#批量回收候选)

版本包带有验证说明和参考图片。原始验证日志和证据归档可按 `bundle.json` 中的 Git 提交从源码仓库查阅。

确认升级后，可用 `forget-rollback <版本名>` 解除这一个回退选择。版本目录仍可用名称启动，正在使用的版本继续受删除保护。

打包时可用 `LUMA_QT_RUNTIME_PREFIX` 选择一份已构建的 Qt 前缀。打包工具用目标提交的源码锁校验包内副本。激活、预览和回退后的会话均加载所选版本包里的 Qt。

新版本包直接使用系统 GTK3 和 GDK。复建含 GTK3 构建入口的历史提交时，封存工具使用该提交记录的运行库，传入 `stage --without-gtk3` 可生成历史对照包。[历史 GTK3 安装版验证](docs/verification/2026-11-21-m0-gtk3-transient-runtime.md#默认会话与独立安装版)

完成远程依赖准备后，用 `stage <名称> --with-remote` 封存 Debian x11vnc、LibVNC、noVNC 和 Luma 网关，再用 `launch -- --with-remote` 启动浏览器会话。x11vnc 负责采集画面，Luma 合成器交付当前租约内的键鼠输入。工作区可在 `scripts/bootstrap-remote.sh` 完成后使用 `scripts/run-session.sh --with-remote --remote-stock-capture`。[原版 x11vnc 安装版验证](docs/verification/2026-12-10-stock-vnc-candidate-2161671.md)

已封存的版本可以按名称启动。以同名、同一提交重试打包时，保留既有采集配置。复建需要旧导出器的历史版本时，用 `--remote-exporter-build <目录>` 指定历史构建。网关重启会继续使用该会话选定的版本。[远程版本包验证](docs/verification/2026-11-20-m3-remote-release-bundles.md)

需要在版本包中使用实时画面时，先运行 `scripts/bootstrap-webrtc.sh` 准备锁定的 Debian 12 amd64 媒体依赖，再同时指定 `--with-remote --with-remote-video` 打包。启动时将 `--remote-video-address` 设为运行桌面的主机所拥有的私有 IPv4 地址。媒体进程从选中的版本包加载 GStreamer，插件缓存存入本次会话目录。普通浏览器会话继续使用 `--with-remote` 启动。[实时画面版本包验证](docs/verification/2026-11-23-m0-webrtc-release.md)

```bash
scripts/bootstrap-webrtc.sh
/usr/bin/python3 scripts/releasectl.py stage desktop-video --with-remote --with-remote-video
read -r luma_video_address
/usr/bin/python3 scripts/releasectl.py launch --bundle desktop-video -- --with-remote --remote-video-address "$luma_video_address"
```

需要在独立安装版启用标准屏幕共享时，先准备目标提交的 ScreenCast 运行时，再用
`stage --with-screen-cast` 将它封存到版本包。启动时同样传入 `--with-screen-cast`。
通过浏览器操作该桌面时，打包和启动各加 `--with-remote`。[安装版屏幕共享验证](docs/verification/2026-11-25-m1-screencast-portal.md#独立安装版)

```bash
/usr/bin/python3 scripts/screencast_runtime.py
/usr/bin/python3 scripts/releasectl.py stage desktop-share --with-screen-cast
/usr/bin/python3 scripts/releasectl.py launch --bundle desktop-share -- --with-screen-cast
```

普通构建和新安装包使用锁定的原版 Portal 1.22.1。工作区传入 `--with-portal` 启用，安装版从封存清单选择前端。历史封存包保留当时的前端供复验。真实 Flatpak 文档会话可使用 `--with-flatpak-document-portal` 启用对应的私有运行路径。[原版 Portal 封存验证](docs/verification/2026-12-10-stock-portal-1.22.1.md#封存包与独立安装)

```bash
/usr/bin/python3 scripts/portal_frontend.py
/usr/bin/python3 scripts/releasectl.py stage desktop-portal
/usr/bin/python3 scripts/releasectl.py launch --bundle desktop-portal -- --with-portal
```

本机版本包可用 `export` 导出为归档。接收方使用生产方提供的 SHA-256 执行 `install`，然后用已有的 `launch --bundle` 预览或用 `activate` 切换默认版本。[版本包导出与安装验证](docs/verification/2026-11-20-m3-release-archives.md)

导出完成校验后才发布归档文件名。支持匿名临时文件的目录在导出进程被强制终止时会自动回收半成品。[中断导出验证](docs/verification/2026-11-20-m3-release-archives.md#中断归档导出)

重复安装同一份归档时，工具会重新校验归档和本地封存文件，再复用原目录。没有安装记录的旧版本会完整核对一次。内容不同的同名归档需要用新版本名重新装配。[归档重试验证](docs/verification/2026-11-20-m3-release-archives.md#重复安装复用封存版本)

版本发布前按 Ctrl+C 或发送 SIGTERM 会取消安装并清理暂存文件。安装器被强制终止后，下次安装会回收确认属于本工具的暂存目录。[中断安装验证](docs/verification/2026-11-20-m3-release-archives.md#中断归档安装)

```bash
/usr/bin/python3 scripts/releasectl.py export desktop-1 desktop-1.tar.gz
read -r bundle_sha256
/usr/bin/python3 scripts/releasectl.py --store "$PWD/.local/received-releases" install desktop-1.tar.gz --sha256 "$bundle_sha256"
```

Debian 主机也可安装共享启动器与独立版本包。用 `deb-launcher` 生成共享包，用 `deb <名称> <文件.deb>` 生成各版本包，安装后用 `luma-desktop activate` 选择输出中的 `system:` 标识，再运行 `luma-desktop launch`。不同版本可以并存并回退。[Debian 安装与回退验证](docs/verification/2026-11-20-m3-debian-release-packages.md)

将这些 Debian 包交给 `scripts/apt_repository.py --output <仓库目录> --signing-key <完整指纹>`，可生成带签名的 APT 仓库。客户端用 `Signed-By` 限定发布密钥，随后按标准 APT 流程安装。[签名仓库验证](docs/verification/2026-11-20-m3-signed-apt-repository.md)

使用持久配置时，从启动器手动重开受支持的 Luma 应用，可恢复主窗口已保存的浮动位置、大小和所属桌面。恢复时会按当前输出约束尺寸和位置。[窗口位置恢复](docs/verification/2026-11-19-m3-window-placement.md)

如需自动重开已保存的 Notes、Files 或 System Settings，在同一配置路径上添加 `--restore-apps`。

```bash
scripts/run-session.sh --session-profile "$PWD/.local/profiles/desktop" --restore-apps
```

新开的实例使用已保存的主窗口位置和桌面。已运行的应用保持原实例。会话记录可查看重开结果。[应用重开验证](docs/verification/2026-11-19-m3-application-recovery.md)

Files 可用 **New Window** 或 `Ctrl+N` 为当前目录打开独立窗口。右键单个文件夹并选择 **Open in New Window**，可让新窗口直接显示所选目录。自动重开时会恢复尚未关闭的 Files 窗口、各标签的当前位置与前进和后退历史，以及窗口的位置、大小和所属工作区。显式会话恢复也会重建平铺、填满、全屏和最小化状态。最小化窗口可从 Dock 唤回。[Files 导航恢复](docs/verification/2026-11-19-m3-files-navigation-recovery.md) · [最小化恢复](docs/verification/2026-11-19-m3-window-minimization-recovery.md)

Files 运行时，Dock 菜单底部始终显示 **New Window** 和 **Open Trash**。新窗口在当前工作区打开主目录，加入原有 Dock 分组。固定但尚未运行的 Files 会在菜单中并排提供这两个动作。[紧凑菜单验收](docs/verification/2026-12-09-dock-fixed-quick-actions-0b92ec0.md)

右键点击或长按 Files 的前进、后退按钮可打开当前标签的目录历史，并直接跳到任一位置。也可用 **Alt+Shift+左/右方向键**，在窄屏可通过 **Actions** 打开相应历史菜单。按 **Tab** 或 **Ctrl+F** 可按完整路径筛选，便于区分同名目录。输入后按 **Enter** 跳到首个匹配项，或用方向键选择其他结果。[目录历史菜单验证](docs/verification/2026-12-07-m2-files-navigation-history-1599f5f.md)

右键单个文件夹可用 **Add to Favorites** 或 **Remove from Favorites** 管理侧栏收藏，Files 会留在当前目录。也可用侧栏星形按钮或 **Ctrl+D** 收藏当前文件夹。

Files 的 **Icons** 按钮或 **Ctrl+1** 切换到图标网格，**List** 按钮或 **Ctrl+2** 切回列表。窄屏在 **Actions** 中切换。两个视图共享当前选区和排序，网格支持方向键和拖放文件夹。视图偏好在同一配置的 Files 窗口间同步，并在应用重开后恢复。[图标网格验证](docs/verification/2026-12-07-m2-files-icon-view-18a857d.md)

在 Files 中按 **Ctrl+F** 或点击 **Filter**，可以按名称筛选当前文件夹。列表和图标视图共用结果，每个标签保留各自的筛选。按 **Enter** 返回结果，按 **Esc** 恢复完整目录。[文件名筛选验收](docs/verification/2026-12-07-m2-files-name-filter-0d5b33f.md)

Files 将文件操作集中在同一排。宽窗口可直接使用 **New Folder…**、**Undo**、**Queue** 和 **History**。复制、移动、重命名、废纸篓和打开方式可从 **Actions** 进入。菜单支持方向键、**Home**、**End** 和 **Enter**，短窗口可从地址栏旁打开。[工具栏验收](docs/verification/2026-12-07-m2-files-toolbar-5b9c3f2.md)

点击 Dock 末端的 **Trash** 图标可打开废纸篓。键盘可按 **Super+F6** 进入 Dock，用 **Tab** 到达 **Trash** 后按 **Space**。如果已有 Files 窗口正在显示废纸篓，就切回该窗口所在的工作区并保留搜索。首次打开时，窗口出现在当前工作区。Files 应用的 Dock 菜单也提供 **Open Trash**。[独立废纸篓入口验收](docs/verification/2026-12-09-dock-trash-tile-33617b2.md)

图标内有两条短线时，表示废纸篓里还有项目。移除最后一项后，图标恢复为空。Files 关闭时也会更新。[废纸篓状态验收](docs/verification/2026-12-09-dock-trash-presence-9f00dc4.md)

右键点击 Dock 的 **Trash**，或把 Dock 键盘焦点移到 **Trash** 后按 **Shift+F10**，可打开废纸篓菜单。有项目时可选择 **Empty Trash…**，在 Files 查看这一批的项目数量并单独确认。确认窗口默认聚焦 **Cancel**。[废纸篓菜单验收](docs/verification/2026-12-09-dock-trash-menu-b6949dd.md)

把本地文件、文件夹或符号链接拖到 **Trash**，松手后即移入废纸篓。按 **Escape** 可取消尚未松手的拖放。操作完成后，点通知里的 **Undo** 可恢复该批次。通知消失后，可在 Files 的 **Queue** 中对该批次选择 **Undo completed**。[Dock 废纸篓通知验收](docs/verification/2026-12-09-dock-trash-notice-bfc7808.md)

文件列表的右键菜单支持方向键、**Home** 和 **End**。窗口高度不足时可以滚动菜单，缩小窗口也会让当前键盘焦点项保持可见。

图标网格为可见的常见位图显示缩略图，例如 PNG、JPEG 和 WebP。图片保留原比例和方向，滚动时按需加载。无法读取、损坏或超过 16 MiB 的图片显示普通图标。缩略图缓存在 Files 进程内。[图片缩略图验收](docs/verification/2026-12-07-m2-files-image-thumbnails-5d16365.md)

图标视图可从工具栏选择 **Small Icons**、**Medium Icons** 或 **Large Icons**。窗口宽度小于 620 像素时，可在 **Actions** 中放大或缩小图标。调整大小时保留选区和当前浏览位置，同一配置的窗口共享大小设置。[图标大小验收](docs/verification/2026-12-07-m2-files-icon-size-a9f01f8.md)

在图标网格的空白或间隙按住并拖动，可以框选多个项目。按住 **Shift** 追加，按住 **Ctrl** 切换框内项目的选中状态。拖到视口边缘会自动滚动，**Esc** 取消当前框选。[框选验证](docs/verification/2026-12-07-m2-files-grid-marquee-7004462.md)

Files 也会恢复各标签的排序、隐藏项设置和仍匹配原文件身份的选中项。标签间的设置与选区各自保存。[Files 视图恢复](docs/verification/2026-11-19-m3-files-view-recovery.md)

使用持久配置时，从启动器打开 Luma Notes，可编辑本地 UTF-8 和带 BOM 的 UTF-16 文本文档。保存和另存会保留原编码、BOM 和字节序。会话恢复会重开原文档，并在有草稿时恢复最后一次成功保留的未保存修改。普通启动时也可以点 **Recover Draft**。原文件在此期间被修改、重新编码或删除时，用 **Save As…** 另存恢复的内容。[Notes 草稿恢复](docs/verification/2026-11-19-m3-notes-draft-recovery.md)

在 Notes 按 **Ctrl+F** 或点击 **Find** 可查找当前文档正文。按 **Enter** 查找下一处，按 **Shift+Enter** 查找上一处。到达首尾时会从另一端继续。按 **Esc** 关闭查找并返回编辑器。

Notes 的 **New Window** 可新开独立文档窗口。使用 `--restore-apps` 可逐窗重开文档和草稿，并恢复窗口位置、工作区、插入点、选区和滚动位置。普通启动后可点 **Recover Other Windows** 找回其他窗口。[Notes 编辑视图恢复](docs/verification/2026-11-19-m3-notes-view-recovery.md)

如需恢复由 Files 打开的本地文档，在原会话和重开会话都添加 `--restore-documents`。它会记录受支持应用中仍打开的文件，重开时需通过原文件和桌面条目校验。受支持的 Wayland 和 XWayland 主窗可恢复各自的布局和工作区。需要 XWayland 的处理程序还需在两次启动中启用 `--with-x11`。已实测独立 Qt、GTK 阅读器和使用独立临时配置的系统 Chromium。它可与 `--restore-apps` 同用。[Wayland 文档恢复](docs/verification/2026-11-19-m3-document-window-layout.md) · [XWayland 文档恢复](docs/verification/2026-11-23-m3-xwayland-document-recovery.md)

新版首次使用包含 v5 窗口布局的 profile 时会自动迁移，将独立文档的布局写入 `state/window-document-placements.json`，并把普通窗口布局写成旧版可读的格式。回退到支持 v4 的旧版后仍可恢复普通窗口。再次升级时，新版会读回旧版最后保存的普通窗口布局以及迁移保留的独立文档布局。[布局迁移和回退验证](docs/verification/2026-11-20-m3-window-placement-migration.md)

打开 **System Settings → Recovery** 查看本次会话的重开结果、跳过原因和恢复记录状态。[恢复结果页面](docs/verification/2026-11-19-m3-recovery-results.md)

窗口菜单现可操作Minimize、Fill、Restore from Fill、Full Screen、Exit Full Screen。选定窗口后点击按钮，或从窗口条目按Right进入操作区，再用方向键和Return/Space操作。
[原输入窗口状态动作验证](docs/verification/2026-11-16-m1-window-state-actions.md)记录原生/RFB各7项布局、实际旧JSON退役和接受后commit、独立AT等79项GUI检查。使用 `/usr/bin/python3 scripts/verify-window-layout.py` 或加 `--remote-input` 分别复现原生与实际RFB布局。

在新版 Luma 应用里，把指针停在左上角绿色按钮上，选择 **居中（Center）**。也可以右键点击标题栏或按 **Alt+Space**，选择 **居中**。平铺时，标题栏菜单首项为 **恢复原大小**，可回到平铺前的位置和尺寸。[标题栏菜单实测](docs/verification/2026-12-22-title-menu-layout.md)窗口较矮时，布局菜单会省略这一项，可按 **Ctrl+Super+C**。全屏时请先退出全屏。[绿色按钮菜单实测](docs/verification/2026-12-22-green-center.md)

从菜单栏 **Window → Center Window** 或 Dock 的窗口操作区选择 **Center Window**，可在窗口所在屏幕的可用工作区居中。平铺或填满的窗口会先恢复该屏能容纳的浮动尺寸。工作区会为显示中的菜单栏和固定 Dock 留出空间。[窗口居中验收](docs/verification/2026-12-07-m2-window-centering-2ef14c9.md)

在同两处菜单选择 **Tile Top** 或 **Tile Bottom**，可把窗口排在工作区的上半部或下半部。**Restore from Tile** 返回原浮动矩形。上下平铺支持边距设置，并随会话恢复。[上下半屏验收](docs/verification/2026-12-07-m2-top-bottom-tiling-da3afaf.md)

同一工作区和屏幕有两扇可平铺的窗口时，可从 **Window** 菜单或 Dock 选择 **Arrange Left & Right**、**Arrange Top & Bottom** 或反向布局。选中的窗口占第一格，菜单会标明参与排列的另一扇窗口。[双窗口排列验收](docs/verification/2026-12-07-m2-window-arrangements-555e473.md)

按 **Ctrl+Super+方向键** 平铺活动窗口，加按 **Shift** 可排列同屏两窗。**Ctrl+Super+C** 居中，**Ctrl+Super+F** 填满工作区，**Ctrl+Super+R** 恢复浮动位置。列表也可在 **System Settings → Keyboard** 查看。[窗口快捷键验收](docs/verification/2026-12-07-m2-window-layout-shortcuts-e450584.md)

窗口动作使用 Dock、窗口菜单和应用标题栏控件；诊断 CLI 只保留 snapshot、metrics 和输出比例操作。普通 control 的激活、最小化、填满/全屏及旧切换器命令现返回 shell_action_required，不能从无原输入的旧请求改变窗口。原生客户端自己的标准 Wayland/X11 请求继续受各自窗口策略处理。

当前原生切换器和恢复检查已改用真实 Dock/F11、客户端最小化请求，入口为 scripts/verify-switcher-shell.py、scripts/verify-switcher-recovery.py。其他历史验证器中仍有旧 control 准备步骤，迁移前不计为当前构建通过；历史原结果保持。范围见[旧窗口命令退役验证](docs/verification/2026-11-16-m1-legacy-window-control.md)。

```bash
/usr/bin/python3 scripts/verify-smoke.py
/usr/bin/python3 scripts/verify-recovery.py --cycles 100
/usr/bin/python3 scripts/verify-supervision.py
/usr/bin/python3 scripts/verify-scaling.py
python3 scripts/measure-idle-resources.py --seconds 35
.local/venv/bin/python scripts/measure-idle-resources.py --profile release --remote --seconds 25
.local/venv/bin/python scripts/verify-ime-focus.py --cycles 40
.local/venv/bin/python scripts/verify-ime-gate.py
source scripts/env.sh
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
```

自动验证会启动真实合成器和 Qt Quick 客户端，检查显示、点击聚焦、键入、窗口移动与
最小尺寸约束，并保存原始像素截图和 JSON 结果到 `.local/verification/`。

当前证据见 [M0 首次运行记录](docs/verification/2026-11-06-m0-smoke.md) 和
[100 次 Shell 恢复](docs/verification/2026-11-06-m0-recovery.md)，
以及 [Qt 原生缓冲缩放](docs/verification/2026-11-06-m0-scaling.md)，
新增 [GTK/Chromium/XWayland 兼容记录](docs/verification/2026-11-06-m0-compat.md)，
以及 [原生模态与兼容缺口](docs/verification/2026-11-06-m0-modal.md)：Qt/xdg-dialog 的父窗口阻塞、
嵌套与恢复已有实际检查；[GTK3 模态与 resize](docs/verification/2026-11-06-m0-modal-gtk.md)7 项通过，
[X11 模态](docs/verification/2026-11-06-m0-modal-x11.md)8 项通过。
[GTK3 运行库](docs/verification/2026-11-21-m0-gtk3-transient-runtime.md)记录系统库对照、主动撤销父窗和三层模态窗口继承。
[GTK 输入过渡期修复](docs/verification/2026-11-06-m0-ime-transition.md)
已消除已复现的旧 IME grab 前缀丢失路径，完整输入矩阵仍未验收。
[原始窗口生命周期](docs/verification/2026-11-06-m0-window-lifecycle.md)14 项通过：保留角色的空 buffer 隐藏与重显、
父关系转接，以及拖动时隐藏/销毁的取消；运行 `python3 scripts/verify-modal-protocol.py` 可复现。
以及 [原生中文输入与恢复](docs/verification/2026-11-06-m0-ime.md)，
新增 [浏览器无损传输与恢复](docs/verification/2026-11-06-m0-remote.md)，
以及 [Qt 输入顺序回归与修复](docs/verification/2026-11-06-m0-input-order.md)，
新增 [远程网络失联与缓冲限额](docs/verification/2026-11-06-m0-network.md)，
以及 [浏览器失联反馈与重连修复](docs/verification/2026-11-06-m1-remote-health.md)，
以及 [浏览器 DPR 和动态输出](docs/verification/2026-11-06-m0-remote-display.md)，
持续状态见 [进度](docs/progress/status.md) 与 [逐项清单](docs/progress/features.csv)。
这些检查只覆盖 M0 的部分能力；没有 GPU 性能、完整输入法/兼容矩阵或日常使用验收结论。

可选的 compositor 帧观测默认关闭，通过私有控制口 `trace_frames` 启停；
运行 `.local/venv/bin/python scripts/measure-frames.py` 可复现原生动画和容量检查。
[帧观测结果](docs/verification/2026-11-06-m0-frames.md)只报告 CPU 墙钟时间，不替代 GPU/物理呈现验收。
测量支持 `--profile release --seconds 8`；[debug/release 对照](docs/verification/2026-11-06-m0-build-profiles.md)
包含四轮 1×/2× 动画数据和两个构建的实际 smoke 检查，尚未证明达到性能预算。

[旧控制入口退役后的兼容回归](docs/verification/2026-11-16-m1-compat-dock-migration.md)：当前 `verify-compat.py`、`verify-ime.py`、`verify-xwayland-lifecycle.py` 已改为实际 Dock 输入；兼容9项、启用输入法兼容9项、原生输入法14项、故障隔离2项通过。溢出项的键盘路线已验，指针拖动失败仍待定位，其他历史验证器仍需迁移。

[Dock溢出指针访问](docs/verification/2026-11-16-m1-dock-overflow-pointer.md)：运行 `/usr/bin/python3 scripts/verify-dock-overflow.py` 检查1×/1.5×/2×下实际两端应用拖动、单击和键入。公共准备helper默认使用连续原生拖动，前轮两次离散移动不足的对照单独记录；不宣称完整设备或远程手势验收。
