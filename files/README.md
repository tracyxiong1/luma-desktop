# Files

Files 是独立的 Qt Quick 应用。从本项目会话的 Launcher 搜索 **Files** 启动；使用普通应用 worker、Wayland 窗口归属和共享外观/字体，不在合成器进程里读取目录。默认打开当前用户的 Home。

当前浏览入口：

- 地址栏接受绝对路径、相对路径及 `~` 路径。Enter 提交路径，直接确认当前显示文字会刷新原目录。Escape 放弃草稿，地址栏随当前位置更新。[地址栏验证](../docs/verification/2026-11-16-m2-files-browser.md#地址栏草稿与原始路径)
- Files 的地址栏也接受文件路径和本地 `file://` URL。从 Chrome 复制的网址即使带有查询参数或锚点，也可以用 Ctrl+L 或 Ctrl+Shift+G [定位本地原文件](../docs/verification/2026-12-24-files-browser-address.md)。按 Enter 打开所在目录、选中并滚动到文件。定位隐藏文件时会显示隐藏项，名称筛选会清除。输入另一条地址或切换标签可以取消仍在解析的请求。 [文件定位实测](../docs/verification/2026-12-07-m2-files-address-reveal-f4540b1.md)
- 文件夹可双击或用方向键选择后按 Enter 进入。侧栏和面包屑提供位置导航。
- 图片、PDF 和常见压缩包有独立的类型图标。列表按文件名判断类型，网格会在缩略图就绪后显示实际预览。[图标验证](../docs/verification/2026-12-23-files-artwork.md)
- 在详细列表中，双击名称、种类或修改时间右侧的分隔线可让列宽适应当前文件夹的内容。也可以拖动分隔线手动调整。[列宽验证](../docs/verification/2026-12-21-files-column-labels.md)
- 选择 **显示 → 隐藏路径栏** 或按 `Ctrl+Alt+P` 可收起当前窗口的路径栏，再按一次恢复。隐藏时仍可用 `Ctrl+L` 输入地址。[路径栏验证](../docs/verification/2026-12-22-files-status-bar.md#路径栏)
- 在 **显示 → 隐藏状态栏** 或 **显示 → 显示状态栏** 之间切换，也可以按 `Ctrl+/`。设置只影响当前窗口。隐藏后仍会显示任务进度和打开文件时的提示。[菜单验证](../docs/verification/2026-12-22-files-status-bar.md)
- 按 Alt+↑ 或点工具栏向上按钮可返回父目录，选中并滚动到刚离开的文件夹。[父目录导航验证](../docs/verification/2026-11-16-m2-files-browser.md#返回上一级时选中原文件夹)
- 右键文件行或在列表中按 Shift+F10 可打开操作菜单。右键点已选中的一行会保留整组选区，右键点其他行会选中该行。菜单可打开目录、预览文件、选择应用、复制、剪切、重命名和移入回收站。右键列表空白处可新建文件夹、粘贴或刷新。[菜单验证](../docs/verification/2026-11-16-m2-files-browser.md#文件列表操作菜单)
- 文件行菜单的 **Copy Path** 和 **Copy File URL** 将所选项目按列表顺序复制为文本，每行一项。空白处菜单的 **Copy Folder Path** 和 **Copy Folder URL** 复制当前目录。路径含换行或非 UTF-8 字节时，请用 URL 操作保留原始文件名。
- 文件列表获得焦点时，Ctrl+Shift+C 复制路径，Ctrl+Alt+C 复制文件 URL。空选区时复制当前文件夹的位置。[键盘复制验证](../docs/verification/2026-11-16-m2-files-browser.md#用键盘复制路径和文件-url)
- 在侧栏点星形按钮，或在文件列表获得焦点时按 Ctrl+D，可添加或移除当前文件夹收藏。收藏区可用方向键、Home、End 和 Enter 打开，按 × 移除。暂时不可访问的目录也保留收藏，打开时会显示读取错误。
- 文件列表有焦点时，可直接输入名称开头并跳到匹配项，可见名称匹配忽略大小写。连续键入匹配完整前缀，重复首字母且完整前缀无命中时循环。一秒未输入后前缀过期。若加上空格后还有匹配，空格会继续文件名定位。单独按空格或加上空格后没有匹配时，打开快速预览。按 Enter 打开选中项，地址栏和预览保留各自的文字和快捷键操作。
- 文件列表有焦点时，Page Up／Page Down 按当前可见行数翻页，Home／End 跳到首末行。按住 Shift 连选，按住 Ctrl 移动焦点时保留选区。Ctrl+Space 增减焦点所在行，Ctrl+单击增减点击的项目，Ctrl+A 全选，Escape 清除选择。[分页与选区验证](../docs/verification/2026-11-16-m2-files-browser.md#文件列表翻页和选区)
- 每个标签保留自己的选择。目录刷新时保留名称和文件身份均匹配的项目，原文件就地修改后仍可保持选中，同名替换的项目需重新选择。
- 外部更换当前目录链接的目标，或删除并重建当前目录后，原标签会自动更新列表。转到不同目录时清除原选区。[路径更换验证](../docs/verification/2026-12-04-m2-files-path-replacement.md)
- 用 `Ctrl+[` 或 `Alt+Left` 后退，用 `Ctrl+]` 或 `Alt+Right` 前进。`Alt+Up` 打开父目录，`Ctrl+Shift+G` 或 `Ctrl+L` 选中地址以输入新路径，`Ctrl+R` 或 F5 刷新。[导航快捷键验证](../docs/verification/2026-12-23-files-navigation-keys.md)
- 在 **前往** 菜单中可直接打开个人、桌面、文稿和下载目录。按 `Ctrl+Shift+H` 回到个人目录，`Ctrl+Shift+O` 打开文稿，`Ctrl+Alt+L` 打开下载。使用系统配置的目录，侧栏中不可用的标准位置会在菜单中置灰。
- 后退和前进恢复该次访问的选区与键盘焦点。每个标签在内存中保留最近 16 个历史位置的选区和名称筛选。文件身份变化后需重新选择，焦点在视口外时列表会自动滚动。[导航选区验证](../docs/verification/2026-11-16-m2-files-browser.md#前进和后退恢复选区)
- **New Window** 或 Ctrl+N 从当前目录打开独立窗口。Ctrl+T 新建标签，Ctrl+Tab / Ctrl+Shift+Tab 顺序切换，[Alt+1 至 Alt+8 直接切换到对应位置，Alt+9 跳到最后一个标签](../docs/verification/2026-12-25-files-numbered-tabs.md)。Ctrl+W 关闭当前标签。最后一个标签关闭所属窗口。Ctrl+Q 关闭所有 Files 窗口，活动文件任务仍需确认。
- 文件夹行菜单中的 **Open in New Tab** 会在新标签打开该文件夹，原标签保留目录和该行选区。文件夹链接也支持此操作。标签达到上限时，可继续用 **Open Folder** 在当前标签打开。[新标签验证](../docs/verification/2026-11-24-m2-files-tabs.md#从文件夹菜单打开新标签)
- **Open in Background Tab** 将该文件夹或目录链接加入标签栏。当前标签继续显示原目录、名称筛选和选区，并监听目录变化。切换到新标签时开始读取其中的内容。
- 选中多个可读文件夹时，**Open in Background Tabs** 按当前列表顺序将整批文件夹加入后台标签。剩余标签位不足时，该操作停用。
- 按 Ctrl+Shift+T 或点击标签栏的 **Reopen Closed Tab** 按钮，按关闭顺序从最近一项开始恢复。恢复标签回到原来的排列位置，并带回导航历史、排序、隐藏项和仍能确认身份的选区。每个窗口保留最近 16 个关闭记录，窗口关闭时清除。
- 在标签菜单选择 **Close Tab**，或在标签栏中键点击，可关闭指定标签。关闭后台标签时，当前标签保留目录和选区。
- 右键标签，或聚焦标签后按 Shift+F10／Menu，可选择 **Close Other Tabs** 或 **Close Tabs to the Right**。操作会保留并切到打开菜单时指向的标签。短窗口可从 **Tabs** 列表的对应项打开同一菜单。用 Ctrl+Shift+T 可逐个恢复批量关闭的标签。
- 在标签菜单选择 **Duplicate Tab**，会在原标签右侧打开副本，带入当前目录、前进后退历史、筛选、排序和仍有效的选区。两个标签的后续修改各自保存。短窗口也可从 **Actions** 复制当前标签。
- 同一菜单的 **Move Tab to New Window** 将所选标签移到独立窗口，并保留选区、名称筛选和前进后退历史。使用受管会话恢复时，新窗口恢复到移入的目录，并载入已保存的历史、排序、隐藏项和选区。
- **Move Tab to Existing Window…** 将标签移到另一个已打开的 Files 窗口，也会保留上述浏览状态。源窗口须有至少两个标签，目标窗口会继续显示当前标签。
- 按 Tab 进入标签栏后，用左右方向键或 Home／End 移动焦点，按 Enter 或 Space 打开。焦点移到视口外时标签栏会自动滚动，也能用鼠标滚轮浏览。Orca 会读出同名标签所在的父目录，按 Space 后播报选中。完整路径可从标签说明读取。[标签栏验证](../docs/verification/2026-11-24-m2-files-tabs.md)
- 焦点在标签栏时，Ctrl+T 会聚焦新标签，Ctrl+W 会聚焦关闭后选中的相邻标签。
- 右键点击标签，选 **移到最前** 或 **移到最后**，可把它放到标签栏两端。焦点在标签上时也可按 Ctrl+Shift+Home 或 Ctrl+Shift+End。移动后台标签不会切换当前目录。[标签排序验证](../docs/verification/2026-12-25-files-tab-edges.md)
- 拖动标签可调整顺序。拖到标签栏边缘会继续滚动，标线显示放下的位置。标签有焦点时也可以按 Ctrl+Shift+Left 或 Ctrl+Shift+Right 移动。Escape 取消拖动。会话恢复时沿用保存的顺序。
- 打开多个标签时，可点 **Tabs** 查看全部标签。用滚轮或方向键浏览，Home／End 到首尾，Enter 打开，Escape 返回。
- 在 **Tabs** 中点击搜索框，或按 Ctrl+Shift+F 直接搜索当前窗口的标签。搜索匹配完整路径，能按父目录区分同名文件夹。按 ↓ 浏览结果，按 Enter 打开。退出后再次打开会显示全部标签。
- Ctrl+H 切换隐藏项；工具栏可按名称、大小、修改时间或类型排序，并反向排列。文件夹保持在前。名称中的连续数字按数值比较，文字按会话的区域排序规则比较。按大小、时间或类型排序时，主键相同的项目也沿用此名称顺序。
- 宽窗口的列表可以直接点击 **Name**、**Kind**、**Modified** 或 **Size** 排序。切换列时从升序开始，再点当前列可反向。箭头标出当前列和方向，同一标签切换视图时保留排序。 [列标题排序实测](../docs/verification/2026-12-07-m2-files-sort-columns-b79bc0b.md)

**Kind** 使用系统 MIME 数据库按条目名称归类。列表和 **Properties** 显示 PDF、PNG、纯文本等描述，未识别的普通文件显示 **File**。有效链接的标签带有链接标记，失效或无权限的链接继续显示相应状态。浏览目录时只读取文件元数据，打开方式和快速预览仍各自核对所选文件。[类型与排序验收](../docs/verification/2026-12-07-m2-files-kinds-665ec5f.md)

**Ctrl+F** 实时筛选当前文件夹的条目名称，**Enter** 把焦点移到结果，**Esc** 清除筛选。选区只保留可见项目。新访问从完整列表开始，切换标签、沿历史前进或后退、重新打开关闭的标签时恢复原查询。在短窗口，按 **Ctrl+L** 可从筛选回到地址编辑。[文件名筛选验收](../docs/verification/2026-12-07-m2-files-name-filter-0d5b33f.md) · [筛选历史验收](../docs/verification/2026-12-07-m2-files-filter-history-4751056.md)

每标签保留路径历史、排序、隐藏项和选中名称。当前上限为 16 个标签、每标签 512 条历史。常规文件支持多选、元数据浏览和下述批量文件任务；快速预览见下文；打开方式见下文；默认关联可在选择窗口中编辑。应用可通过会话的标准 OpenURI 打开外部链接。[OpenURI 验证](../docs/verification/2026-11-20-m1-open-uri.md)

每个会话配置可保存 32 个收藏。相同配置中的 Files 窗口共享收藏，关闭后重开仍可使用。使用 `--session-profile` 时，收藏随该配置保留到下次会话。收藏按原路径打开，目录改名或移动后可手动移除旧条目并重新添加。

右键收藏，或聚焦后按 **Shift+F10**，可选择 **Move Up** 或 **Move Down**。也可用 **Ctrl+Shift+↑ / ↓** 直接调整。顺序随配置保存，其他 Files 窗口会同步更新。

拖动收藏左侧的手柄可移动到任意位置。插入线显示放下的位置，在收藏列表边缘停留可滚动，按 **Escape** 可取消。

使用持久会话配置和 `--restore-apps` 自动重开时，Files 恢复尚未关闭的窗口以及各自的位置、大小、工作区、标签顺序和活动标签。每个实例最多打开 8 个 Files 窗口。每个标签恢复当前位置及其相邻的前进、后退记录，磁盘上每标签的导航路径最多占用 32 KiB。恢复后首次选中标签时读取目录。路径已失效时可以后退、前进、改路径或关闭标签。普通会话的首次启动从 Home 开始。[导航恢复验证](../docs/verification/2026-11-19-m3-files-navigation-recovery.md)

重开后每个标签恢复排序、隐藏项设置、已保存的选区和键盘焦点。首次读取目录时核对每个原选中项的文件身份，已删除、修改或被同名文件替换的项退出选区。每标签最多持久化 256 个选中项，选区记录编码上限为 64 KiB。超限时重开该标签会清空选区，仍可恢复原键盘焦点。[视图恢复验证](../docs/verification/2026-11-19-m3-files-view-recovery.md)

名称筛选随每个受管标签的当前位置保存，Files 重开后会重新筛选实际目录。筛选保存在与标签会话匹配的私有记录中，旧版 Files 可以继续使用原有的标签记录。旧版改动会话后，旧查询随对应的会话快照失效。

自动重开也会恢复已确认的平铺、填满和全屏。退出全屏会先回到进入前的布局，退出平铺或填满再回到原浮动矩形。当前输出放不下保存的平铺时，窗口使用浮动布局，原记录仍可在兼容的输出上使用。[窗口布局恢复验证](../docs/verification/2026-11-19-m3-window-layout-recovery.md)

此前最小化的窗口自动重开后留在 Dock。从 Dock 唤回可切到窗口所属工作区并显示原布局。[最小化恢复验证](../docs/verification/2026-11-19-m3-window-minimization-recovery.md)

## 打开方式

应用选择器打开后，键盘焦点进入应用列表。第一次按 Enter 将焦点移到 **Open**，第二次确认。没有可用应用时，焦点移到 **Cancel**，按空格可返回原文件列表和选区。

选中文件后按 Enter/Return、双击普通文件，或从行菜单选择 **Open**，可使用共同支持这些文件的默认应用打开。没有共同默认项时进入应用选择窗口。通过辅助技术调用菜单的 **Open** 会进入应用选择窗口确认。点击 **Open With…** 或按 Ctrl+O 可直接进入 Shell 的独立应用选择窗口。窗口显示固定的完整文件路径、共同支持这些文件的已安装应用和当前默认项；选择应用后点击 Open，或用 Tab 导航到 Open 后按 Space/Enter。Cancel 关闭且不启动应用。目录保持原浏览行为。

当前最多选择 64 个普通文件或指向普通文件的链接，实际请求还受路径和身份编码字节上限约束。选中的文件在交给应用前发生变化时，Files 会拒绝本次请求，可返回刷新后重新选择。使用 `Exec` 的处理器为每次请求启动独立实例。`DBusActivatable=true` 处理器通过私有会话总线的 `Open` 接收文件 URI，应用已运行时复用原服务。应用调用失败或缺少可用处理器时，发起操作的界面会显示原因。[D-Bus 文档打开验证](../docs/verification/2026-11-19-m2-dbus-open.md)

选择应用后可点击 Set as Default，保存窗口所示文件类型的默认应用；该动作不启动应用。若配置已被其他程序修改，会拒绝覆盖；关闭后重新打开查看当前值。配置保存在本会话私有 XDG 配置目录，Shell 重启后保留；高级桌面覆盖文件暂不支持在此编辑。具体范围见[默认项保存记录](../docs/verification/2026-11-17-m2-default-applications.md)。默认打开绑定原 Files 窗口、选择及原始按下/释放输入；选择或文件身份改变会拒绝本次请求。同一输入准备后不能改绑另一启动计划，重试需再次实际操作。默认打开的实现与验证范围见[记录](../docs/verification/2026-11-17-m2-direct-default-open.md)。第三方文档和沙箱授权的完整矩阵继续验收。选择窗口目前独立于 Files，完整父窗口和模态激活尚未验收。实际原生/远程与故障结果见[打开方式验证](../docs/verification/2026-11-16-m2-open-with.md)。

```bash
python3 scripts/verify-open-with.py
python3 scripts/verify-open-with.py --remote-input
python3 scripts/verify-open-with.py --direct-default --double-click-default --replay-default --default-applications
python3 scripts/verify-open-with.py --direct-default --replay-default --default-applications --remote-input
python3 scripts/verify-open-with.py --direct-default --replay-default --cancel-prepared-default
```

## 读取与更新

选中一个文件、目录或链接后，可从右键菜单或窄屏 **Actions** 打开 **Properties**，也可按 **Alt+Enter**。面板显示原项目的类型、大小、权限等属性，并随目录扫描更新。[属性面板实测](../docs/verification/2026-12-07-m2-files-properties-e9ad45a.md)

仅选中一个符号链接时，可从右键菜单、属性面板或 **Actions** 选择 **Show Original**，打开最终目标所在目录并选中目标。后退可回到原链接。目标已失效或在解析时被替换时，Files 保留当前位置并显示原因。[符号链接定位实测](../docs/verification/2026-12-07-m2-files-show-original-c7288d5.md)

`main.py` 管理模型、标签和界面状态；`scan.py` 在独立进程中执行目录枚举、stat/权限查询、挂载信息读取和 Linux inotify 监听。扫描在 worker 中排序，再按 256 项一批发送 JSON；当前模型完整提交，不静默截断目录。Qt ListView 按视口虚拟化行委托。 若 inotify 暂时无法建立，独立扫描进程会定时复查目录并尝试恢复监听。

导航、切换排序键和更改过滤条件会启动新的读取进程。回调仅接受当前 `QProcess` 的消息。已完成读取且仍在监听的目录可直接反转升降序，文件夹和文件各自反转，原选区与监听进程继续使用。读取中或没有可用监听时，切换升降序会重新读取目录。目录变化合并后按当前排序设置刷新。监听不可用时界面提示 Refresh。

目录和卷的只读状态分别来自当前用户可写性和 mountinfo。挂载、只读重挂载和卸载会实时更新 Locations。无关挂载保留当前目录的读取进程和选区。挂载点路径消失时清除旧列表，重新挂载后在原标签恢复目录。路径失去读取或进入权限时清除旧列表，权限恢复后原标签自动刷新。等待期间仍可后退或输入新位置。无法访问的链接与真正缺失的链接分别显示。非 UTF-8 名称和控制字符有可显示表示，内部导航保留原始 Linux 路径。所有文件名标签采用 PlainText，不将名字解释成 HTML。

正常关闭先异步终止并回收读取进程，再关闭窗口；QML 在 Python 上下文对象释放前销毁。worker 设置当前父进程死亡信号，父进程消失后退出。该机制已在本机实际验证，不表示任意内核阻塞或网络文件系统都已通过故障验收。

`scripts/output_observer.py` 只发送 hello/subscribe，读取当前会话单输出的 work_area。浮动 Files 在输出缩小时收缩到可用工作区，不把顶部栏或 Dock 占位硬编码进应用；该观察器不发送布局或激活命令。多显示器和完整平台 SDK 仍待交付，实物移动设备的热插拔仍待验收。

## 验证

```bash
python3 scripts/verify-files.py --large-directory --held-read --recovery
python3 scripts/verify-files.py --large-directory --held-read --recovery --remote-input
python3 scripts/verify-files.py --close-error
python3 scripts/verify-files.py --close-error --remote-input
python3 scripts/verify-files.py --filename-jump
python3 scripts/verify-files-reader.py
```

验证使用本项目独立会话和临时目录。`--held-read` 的私有 Python 启动模块只在实际 worker 的原 os.scandir 前暂停一次，不生成目录结果；记录原进程出生身份，检验 UI 编辑和取消。它不等同真实 NFS 或块设备故障。`--recovery` 通过实际 Settings 切换外观并替换本轮 Shell。

产品默认不写目录诊断，也不运行界面诊断计时器。仅显式设置 `LUMA_FILES_STATE_LOG` 时记录模型和只读 UI 快照；路径/代次/busy 标记用于避免把旧焦点或旧几何当作当前状态。详细结果与未决范围见[验证记录](../docs/verification/2026-11-16-m2-files-browser.md)。

## 文件任务、队列与撤销

选中多个项目后，按 **F2** 或选择 **Batch Rename…**。**Replace Text** 替换名称中的文本，**Add Numbers** 按当前顺序给原名加编号。确认前可查看原名、新名与冲突，完成后可从 **Queue** 撤销整批。 [文本替换实测](../docs/verification/2026-12-07-m2-files-batch-rename-23b5b8b.md) [批量编号实测](../docs/verification/2026-12-07-m2-files-batch-numbers-8effc60.md)

选中文件或目录后，右键选择 **Duplicate** 或按 **Ctrl+Shift+D**，可在同一目录创建副本。窄窗口也可从 **Actions** 执行。已有同名项时使用下一编号，可在任务完成后撤销。[原地创建副本的实测记录](../docs/verification/2026-12-07-m2-files-duplicate-5cc766c.md)

文件列表中的 **Copy Files** 或 Ctrl+C 将所选文件、文件夹和符号链接写入当前 Wayland 会话的剪贴板。**Cut Files** 或 Ctrl+X 将同一组项目标记为剪切。进入目标目录后使用 **Paste Files** 或 Ctrl+V。Files 接受 `text/uri-list` 和 GNOME 文件动作格式，每次最多 4,096 项，列表上限为 4 MiB。复制到同目录会建议以 `copy` 命名副本，剪切到原目录会保留此次剪切。已有同名项时使用普通冲突对话框。地址栏和文本预览保留各自的文本操作。

同目录粘贴、复制对话框和 **Keep both** 生成名称时会遵守目标目录的文件名字节上限。空间允许时保留扩展名，超出上限时按完整字符缩短文件名。已有同名副本时，可用 **Keep both** 继续选取空闲编号。[长文件名验证](../docs/verification/2026-12-04-m2-files-generated-names.md)

Files 复制或剪切时记录选中项身份，粘贴时核对目标目录身份。外部应用提供的路径在入队时核对源文件身份。移动入队后消费该次剪切，取消冲突时原文件保留，可重新剪切。实际写入、进度、冲突和撤销使用下述文件任务队列。浏览器与宿主剪贴板同步仍待交付。

拖动已选中的一行会一起提供当前选区。Files 可与支持 `text/uri-list` 的应用互相拖放文件，已验证原生 Wayland GTK 和 XWayland GTK。也可拖到同一 Luma 会话中 Chrome 网页的文件上传框。拖到高亮的可写子文件夹行或指向可写目录的链接行，会复制到对应目录。拖到列表空白或普通文件行，会复制到当前目录。只读目录、指向只读目录的链接和断开的链接拒绝投递。按 Escape 可取消拖动。[子文件夹及目录链接验证](../docs/verification/2026-11-23-m1-file-folder-row-drop.md) [Chrome 拖放验证](../docs/verification/2026-11-30-m3-chrome-file-drop.md)

按住 Shift 起拖可移动选区。也可以先按下鼠标，在指针达到起拖距离前按 Shift。拖动开始后可以松开 Shift。Files 内可移动的目标显示 **Move**，松手后使用文件任务队列。遇到同名文件可取消，完成后可逐项撤销。投递到外部应用时仍提供标准文件 URI 复制，源文件保留。[Shift 拖动验证](../docs/verification/2026-11-23-m1-file-folder-row-drop.md#shift-拖动移动)

拖到另一个可写目录标签可直接复制，按住 Shift 起拖可移动。从会话恢复的后台标签在悬停时检查目录。看到目标蓝框后即可松手，投递后仍留在当前标签。[标签页投递验证](../docs/verification/2026-11-23-m1-file-folder-row-drop.md#会话恢复后的后台标签)

也可以把文件拖到侧栏的收藏文件夹。悬停时检查目录，出现蓝框后松手即可复制。按住 Shift 从 Files 起拖会显示 **Move**，完成后可撤销。投递过程中仍留在当前目录。目标已移除、不可写或在拖动中发生变化时，本次投递会取消或在队列中报告失败。[收藏投递验证](../docs/verification/2026-11-23-m1-file-folder-row-drop.md#投递到收藏文件夹)

把一个文件夹拖到运行中的 Files 的 Dock 按钮并松手，会在对应窗口新建标签页。有多个 Files 窗口时沿用该 Dock 按钮的窗口选择顺序。拖到其他应用的 Dock 按钮后，在确认窗口检查文件和目标，再点 **Open**。目标需要声明支持选中文件的类型。

在可写目录中点 **New Folder…** 或按 Ctrl+Shift+N，输入一个文件夹名称。对话框显示创建位置，任务绑定打开时的父目录。同名项保留，父目录变化时会报告错误。未改动的空目录可用 Undo 移到回收站，已有内容的目录会保留。[新建文件夹验证](../docs/verification/2026-11-16-m2-file-tasks.md#新建文件夹)

选中项目后使用 Copy、Move 或 Trash。选中一个项目时，**Rename** 或 **F2** 可直接编辑文件名。单项复制和移动填写包含文件名的绝对路径，多选时填写目标文件夹。确认框固定打开时的原项目、顺序和身份，期间切换标签或外部修改不会悄悄改为操作其他项目。每批最多 4096 项，超出时明确拒绝。已在实际窗口提交并核对 4096 个小文件的完整复制，复制期间可继续浏览其他目录。

Rename 默认选中文件名中最后一段扩展名之前的部分。文件夹和无扩展名的文件会选中全名。可用 Ctrl+A 编辑完整名称。原文件名含无法直接输入的字节或控制字符时，原名显示在对话框上方，编辑框由用户填写新名称。撤销可恢复原始文件名。[重命名验证](../docs/verification/2026-11-16-m2-file-tasks.md#重命名选区与原始文件名)

文件任务在独立 `task_worker.py` 进程执行。确认后先持久入队，同一 Files 实例按确认顺序执行；原批次运行时可继续选择项目并提交其他批次。独立入队进程与当前文件操作隔离，同一 state 目录仍只有一个文件变更 worker 持有全局任务锁。界面显示进度与取消；冲突可选择 Keep both、Replace、Skip 或 Cancel。Replace 将原目标保存在回收站；Undo 可撤销最近可用项目，History 可查看最近 100 条项目记录并选择其他可撤销任务。Queue 在每页顶端保留待处理批次，其后每页列出至多 100 个已结算批次。Older 和 Newer 可查看旧批次的明细及可用的整批撤销操作。Details 按原顺序每页显示 64 项，支持跳到首页和末页，并提供逐项 Undo 或恢复入口。批内部分失败或 Skip 不会伪装成全部完成；已完成项目保持可独立撤销。Cancel batch 取消当前未提交操作及后续未开始项，已经提交的项目可能完成。撤销前核对输出及回收站备份的身份、已记录的递归摘要和回收站条目。输出或备份被修改、原位置被占用或所需备份缺失时，Files 保留现有文件并报告错误。[回收站核对验证](../docs/verification/2026-12-04-m2-files-trash-undo-integrity.md)

同名冲突弹窗中，勾选 **Apply to remaining conflicts of this kind** 后再选择 **Keep both**、**Replace** 或 **Skip**，即可将选择应用到本批次后续相同源项和目标项类型的冲突。例如文件对文件的选择会在后续文件对文件的冲突中生效，文件对文件夹的冲突会另行询问。中断后从 Queue 继续执行时，遇到冲突会重新询问。

目标目录包含当前任务的源项时，冲突窗口禁用 **Replace**。已为同类冲突选择沿用 **Replace** 时，这一项仍需重新选择。可用 **Keep both** 另存，或用 **Skip** 跳过。[替换保护验证](../docs/verification/2026-11-16-m2-file-tasks.md#目标目录包含源项时禁用替换) 同批另一源项仍在原位置时，目标为该源项或包含它的文件夹也会禁用替换。[同批源项验证](../docs/verification/2026-11-16-m2-file-batch.md#替换保护同批源项)

多文件任务的进度条向读屏软件提供已处理项数和总数。批次结束后，底部状态栏汇总完成、跳过、失败和取消等结果。聚焦结果文字即可听取汇总，也可从 **Queue → Details** 检查逐项结果。

在 **Queue → Details** 中，已完成的文件操作可用 **Show Result** 打开实际结果所在目录并选中该项。选择 **Keep both** 时会定位实际生成的副本。结果已删除或发生变化时，Files 会保留当前位置并提示。[结果定位验收](../docs/verification/2026-12-07-m2-files-task-results-1b7556f.md)

任务记录保存在 `$XDG_STATE_HOME/luma/file-tasks`，队列账本位于相邻 `file-queue/queue.sqlite3`，本项目会话中使用独立 state 目录。队列使用 SQLite 独立事务保存批次、顺序和每项固定 UUID，文件变更仍使用原 v2 收据；两种记录不构成跨文件系统原子事务。每次移动先持久化两端位置、身份和递归内容摘要，再执行不可覆盖的原子 rename。复制先写私有暂存目录；跨文件系统移动在发布副本后将原件移入原卷回收站。正常取消清理未发布暂存数据，提交阶段等待完成；关闭活动任务需要确认并等待 worker 安全退出。进程中断后不自动重放写操作，History 显示 needs_attention 和记录位置。新任务可点击 Review recovery，先只读核对实际位置并预览回退动作，再明确确认恢复。文件或记录在预览后改变会拒绝执行；已发布副本和中断暂存数据保留到回收站，恢复也记录每个移动步骤。撤销中断的恢复可还原 completed 状态，随后再次撤销。较早 v1 记录缺少恢复收据时只提示人工检查，不自动移动文件。批次中断后可从 Queue 选择 Resume unstarted，明确只执行从未开始的项目；已开始且未充分核对的项目保留独立 needs_attention，不自动重试。重新启动 Files 不自动执行磁盘上的旧队列，旧 queued 批次也需要显式继续。

修正失败原因后，可在 **Queue → Details** 对符合条件的失败项点击 **Retry**。重试使用独立批次，沿用原来的源文件和目标目录身份，保留原失败记录与原批次的源项替换保护。重试成功后可独立撤销。 [单项重试验证](../docs/verification/2026-11-16-m2-file-batch.md#单项失败重试)

若目标名在提交前被占用，且任务尚未移动任一文件，Queue 会显示失败，并在符合条件时提供 Retry。已经移动旧目标的替换任务保留恢复入口。Undo 遇到同样的占用且尚未移动文件时，原记录仍可撤销。[目标冲突验证](../docs/verification/2026-12-04-m2-files-destination-race.md)

已结算的批次可在 **Queue** 点击 **Undo completed**，按原顺序的逆序撤销仍可处理的已完成项。撤销逐项提交，遇到文件变化或停止请求时，队列会汇报此次已撤销数量，并保留剩余结果。如果某一项的撤销中断，先从 **Details** 恢复该项。 [批量撤销验证](../docs/verification/2026-11-16-m2-file-batch.md#批量撤销已完成项)

复制文件夹或跨文件系统移动文件夹时，目标保留同一目录树内普通文件的硬链接关系，并使用与源文件独立的新 inode。进度按各路径的逻辑字节数计算。新任务的撤销与中断恢复会核对目录树内的硬链接关系。[目录硬链接验证](../docs/verification/2026-11-16-m2-file-tasks.md#复制文件夹时保留硬链接)

源文件系统能报告空洞时，复制和跨文件系统移动会在目标跳过这些空洞并保留文件长度。无法查询空洞时，Files 按顺序读取数据。[稀疏文件验证](../docs/verification/2026-11-16-m2-file-tasks.md#复制稀疏文件)

复制或跨卷移动普通文件和目录时，Files 会核对目标是否保留源文件的 `user.*` 扩展属性和 POSIX ACL。目标无法保留这些属性时，任务在发布前失败，原件和已有目标均保留。新任务的撤销和中断恢复也会核对这些属性。[ACL 与扩展属性验证](../docs/verification/2026-11-16-m2-file-tasks.md#复制-posix-acl-与用户扩展属性)

Files 会在发布暂存副本前复核整个源目录。若跨卷移动在发布后发现源目录中的文件发生变化，原件会留在原处，任务会在 History 中提示检查。这时可用 **Review recovery** 处理已发布的副本。[复制期间的源目录变化](../docs/verification/2026-11-16-m2-file-tasks.md#复制期间的源目录变化)

复制或跨卷移动在发布前遇到空间不足时，Files 会先清理暂存副本，再记录失败。释放空间后，可从 **Queue → Details** 重试符合条件的项目。若写满发生在发布后，可释放空间并从 History 检查已记录的位置。[磁盘空间不足验证](../docs/verification/2026-11-16-m2-file-tasks.md#磁盘空间不足时保留文件和任务状态)

从 **Actions → Open Trash…** 可按删除时间浏览回收站。选择 **Restore** 会将项目恢复到原位置，也支持原位置位于另一文件系统的情况。同卷恢复保留原 inode，跨卷恢复会在目标卷核对副本后再移走源项目。原位置已有内容时，两边的文件均保留。恢复后可用工具栏的 **Undo** 或 **Queue → Undo completed** 将未改动的项目放回原回收站位置，并保留删除时间。回收站采用 freedesktop 的文件与元数据布局，可读取其他应用留下的条目。回收站每项均可通过 **Delete Permanently…** 单独确认并删除。确认默认聚焦 **Cancel**，永久删除不可撤销。[回收站验收](../docs/verification/2026-12-07-m2-files-trash-1d9135c.md) · [同卷撤销恢复验收](../docs/verification/2026-12-07-m2-files-trash-undo-fc7d208.md) · [跨卷恢复验收](../docs/verification/2026-12-07-m2-files-trash-cross-9d51d6a.md) · [永久删除验收](../docs/verification/2026-12-07-m2-files-trash-purge-1bc98cf.md) · [freedesktop 回收站规范](https://specifications.freedesktop.org/trash/latest/)

回收站的 **Restore To…** 可填写其他现有文件夹，也可通过 **Browse…** 浏览或新建文件夹。选择器会回填路径，点 **Restore** 才会提交恢复。目录已删除时，Files 沿用原文件名。未配对条目使用回收站中的名称。撤销会把内容放回原回收站位置。 [指定文件夹恢复验收](../docs/verification/2026-12-07-m2-files-trash-restore-to-efddca5.md) · [浏览恢复目标验收](../docs/verification/2026-12-07-m2-files-trash-browse-restore-a4fe24b.md)

勾选多个项目后可使用 **Restore Selected** 或 **Restore Selected To…**。选区跨页保留。目标冲突和原目录缺失会在 Queue 中逐项显示，撤销只处理已完成项目。 [批量恢复验收](../docs/verification/2026-12-07-m2-files-trash-batch-restore-bef5f51.md)

打开回收站后，用上、下方向键在条目之间移动，**Home / End** 跳到本页首末项，**Ctrl+Page Up / Ctrl+Page Down** 翻页。按 **Space** 勾选或取消当前项，按 **Tab** 访问当前项和批量恢复的操作。屏幕阅读器播报焦点所在的文件名和勾选总数。[键盘与读屏验收](../docs/verification/2026-12-07-m2-files-trash-keyboard-88b7f28.md)

回收站的 **Filter** 或 **Ctrl+F** 可按名称筛选全部页面。输入时无需区分大小写，按 **Enter** 聚焦首个匹配项。**Clear Filter** 或在筛选框按 **Esc** 可恢复全部条目。已有勾选跨筛选保留，清空回收站需要先清除筛选。[名称筛选验收](../docs/verification/2026-12-07-m2-files-trash-name-filter-b9f37eb.md)

勾选条目后，可用 **Delete Selected…** 永久删除已选条目，范围包含在其他页面或被当前筛选隐藏的勾选项。确认框显示总数并默认聚焦 **Cancel**。任务逐项检查条目是否变更，变更的条目保留并可在 **Queue → Details** 查看原因。永久删除无法撤销。[批量删除验收](../docs/verification/2026-12-07-m2-files-trash-delete-selection-5d16ce8.md)

回收站的 **Empty Trash…** 会显示跨页、跨卷的项目总数，并提交这份已确认清单。确认框打开后新增或替换的条目会保留，任务结果可从 **Queue → Details** 查看。[清空回收站验收](../docs/verification/2026-12-07-m2-files-trash-empty-9bdff6d.md)

当前为批量选择与队列基础。整批原子撤销、跨实例全局 FIFO、其他扩展属性命名空间及 ACL 模型、独立任务项之间的硬链接关系、网络及慢介质、磁盘空间与配额的完整故障矩阵、掉电、恶意并发路径替换、完整挂载、多批关闭、活动复制关闭和多次故障恢复交互、容量与历史回收策略仍待完善和验证。内容摘要会读取整个文件树及稀疏文件的逻辑字节，大规模或网络文件系统成本未验收。普通用户的并发内容变化可拒绝任务或撤销，不声明为针对同用户恶意进程的文件系统隔离边界。

```bash
python3 scripts/verify-file-tasks.py
python3 scripts/verify-file-queue.py
python3 scripts/verify-files-clipboard.py
python3 scripts/verify-files-clipboard.py --remote-input
python3 scripts/verify-files-cut.py
python3 scripts/verify-files-cut.py --remote-input
python3 scripts/verify-file-drag.py
python3 scripts/verify-file-drag.py --remote-input
python3 scripts/verify-dock-file-drop.py
python3 scripts/verify-dock-file-drop.py --remote-input
python3 scripts/verify-files.py --tasks --task-recovery --batch-tasks --large-directory --held-read --recovery
python3 scripts/verify-files.py --tasks --task-recovery --batch-tasks --tasks-narrow --large-directory --held-read --recovery --remote-input
```

## 快速预览

文本预览默认勾选 **Wrap text**。取消勾选后可保留日志、表格或代码原有的长行，并横向滚动。Ctrl+F 会把长行中的匹配带入可视范围，焦点留在搜索框。重新勾选会回到左边缘。

预览底部的 **Open With…** 打开当前预览文件的应用选择器。列表有多个选中项时，选择器仍只接收正在预览的文件。文件已被替换时，重新打开预览后再选择应用。

在较矮的窗口中，点 **Tools** 可打开文件切换、翻页和缩放控件。可用滚轮、Page Down 或 Tab 浏览工具，点 **Hide tools** 或按 Escape 返回正文。在最矮的布局中，查找栏暂时占用文件名的位置，给匹配内容留出一整行。

在文件列表选择普通文件后按 Space 打开预览。Space、Escape 或 Close 关闭。选中多个文件时，**Previous file** 和 **Next file** 按列表顺序只浏览选中的文件，关闭后保留多选。只有一个可预览文件时，按钮可以浏览同目录的相邻文件，跳过文件夹和目录链接。

图片或 PDF 整页放得下时，按 ← 或 → 切换文件。画面超出窗口时，方向键用于平移。多选文件后预览文本，未选中文字时也可用左右键切换文件。[快速预览导航验证](../docs/verification/2026-12-23-files-preview-selection.md)

PDF 可用 Page Down 和 Page Up 翻页，也可以在页码框输入页码，按 Enter 直接跳转。 如果符号链接的目标在翻页或缩放前被替换，可点 **Retry** 从新文档的第一页重新打开。图片和 PDF 提供缩放、滚动与 Fit。 图片目标被替换后，缩放和窗口调整会提示文件已变化，可用 **Retry** 读取新图。打开文本时，键盘焦点进入只读正文，可选择和复制，HTML 标记按文字显示。当前支持 UTF-8、带 BOM 的 UTF-16、Qt 支持的常见栅格图片、自包含 SVG 和 SVGZ，以及 PDF。矢量图以静态方式渲染。默认应用打开见上方“打开方式”。

GIF 和 WebP 动图打开时显示首帧。选择 **Play** 播放，选择 **Pause** 停在当前帧。按钮获得焦点后可用 Space 操作。播放遵循文件的循环设置，有限循环结束后保留末帧，下一次播放从首帧开始。窗口失去焦点时暂停，切换文件或重新渲染视口后回到首帧。播放最多解码 120 帧，每边最多 1024 像素，解码后的 PNG 合计最多 12 MiB，单帧延时限制在 50 毫秒至 60 秒。超限时仍可查看和复制首帧。

在图片预览中使用 **Copy Image** 或 Ctrl+C，可把 PNG 放入会话剪贴板。栅格图保留原分辨率，动图复制首帧，矢量图按文档默认像素尺寸生成，均保留透明度。PNG 上限为 4 MiB，超过上限时原剪贴板仍可使用。 图片文件或符号链接的目标更换后，复制会保留原剪贴板并提示重新打开预览。切换选中项、关闭预览、失去窗口焦点或有更新的剪贴板内容时，待完成的复制会取消。

图片复制成功或失败时，预览会提供读屏通知。使用 Tab 或 Shift+Tab 移到结果，可以再次读取。更换文件或 TIFF 页时清除上一幅的结果。[复制通知与键盘复读验证](../docs/verification/2026-11-16-m2-file-preview.md#图片复制结果的读屏通知)

已打开的文本预览会随符号链接的目标变化重新读取。目标暂时消失时清除旧文本，目标恢复后自动显示。已打开的图片或 PDF 在链接目标变化时清除原画面，暂停复制、翻页和缩放。选择 **Retry** 后读取当前目标，PDF 从第一页打开。[外部目标复验](../docs/verification/2026-12-04-m3-preview-link-target.md)

JPEG 按 EXIF 方向显示转正后的宽高，复制转正后的原尺寸像素。[JPEG 方向验证](../docs/verification/2026-11-16-m2-file-preview.md#jpeg-的-exif-方向与缩放)

PNG 和 WebP 也按 EXIF 方向预览和复制。WebP 动图的首帧、播放画面和复制使用相同方向。[PNG 和 WebP 方向验证](../docs/verification/2026-11-24-m3-animation-preview.md#png-和-webp-的-exif-方向)

多页 TIFF 可用 Page Down／Page Up、前后页按钮或页码框翻页。Copy Image 复制当前页的原尺寸像素。[TIFF 翻页验证](../docs/verification/2026-11-16-m2-file-preview.md#多页-tiff-翻页与复制)

PDF 和多页 TIFF 正在因缩放或窗口尺寸变化重绘时，可直接用 Page Down／Page Up 或前后页按钮翻页。预览会停止旧页面的重绘，并按当前缩放和视口绘制目标页。

图片和 PDF 预览中，Ctrl+= 放大，Ctrl+- 缩小，Ctrl+0 恢复 Fit。按住 Ctrl 滚动预览上的滚轮可围绕鼠标指针缩放，直接滚动仍可浏览放大后的内容。内容超出视口时，可按住鼠标左键拖动画面，松开即停。预览图形有焦点边框时，也可用方向键平移。

PDF 提供 **Fit Width** 和 **Fit Page**，可在当前页面切换宽度适配和整页适配。所选模式随当前文档翻页和缩放保留。点 **Fit** 或按 Ctrl+0 返回自动适配，短屏按宽度显示，常规窗口显示整页。可用上下方向键或滚轮浏览同一页，用 Page Down 和 Page Up 翻页。

PDF 工具栏的 **Rotate PDF clockwise** 每次将预览顺时针旋转 90°。旋转角度随当前文档翻页保留，切换文件或重新打开预览时恢复原方向。源 PDF 保持原样。

单击 PDF 正文中的文档内链接可跳到对应页或段落。也可以从预览画面按 Tab 选中链接，再按 Enter。跳转沿用当前缩放、适配方式和旋转。

从正文链接或 **Contents** 跳转后，可用 PDF 工具栏的左右箭头回到之前的阅读位置，再前进到跳转后的段落。短屏从 **Tools** 使用这两个按钮。键盘可按 Alt+左方向键或 Alt+右方向键。历史随当前预览保留，关闭或更换文档时清除。

带文档页标的 PDF 会在页码框显示页标，旁边括号标注实际页序和总页数。输入 `iv` 或 `A-3` 等页标并按 Enter 可跳转，输入 `#12` 可直接跳到实际第 12 页。页标本身以 `#` 开头时，输入两个 `#`。普通 PDF 和 TIFF 沿用原来的数字页码。

页标匹配区分大小写。遇到重复页标时，从当前页起按文件页序查找，到末页后从第一页继续。一次最多查找 4,096 页，仍可用实际页序直接跳转。

PDF 的 **Contents** 按需读取文档书签。可单击条目，或用方向键选择后按 Enter 跳转。含页内位置的书签会滚动到对应章节，同一页内的跳转会复用已绘制的内容。书签跳转沿用当前缩放、适配方式和旋转。短屏从 **Tools** 打开目录。目录按文档层级缩进，列出可跳转至当前 PDF 内的书签，最多遍历 256 个条目和 12 层。按 Escape 返回当前页。

在纯文本或 PDF 预览中按 Ctrl+F 或点击 **Find**，输入词句并按 Enter。预览会定位并高亮命中，F3 跳到下一处，Shift+F3 回到上一处，查找栏按钮也可循环定位。按 Escape 关闭查找并返回预览。纯文本查找按字面匹配，忽略大小写，范围为当前显示的正文。PDF 查找使用文字层，最多检查前 512 页。两种预览均最多返回 1,000 处命中。

PDF 的 **Page Text** 显示当前页裁剪范围内的文字层，支持读屏、选择和 Ctrl+C。**Copy Text** 复制选中文本，未选择时复制当前页文字。短屏从 **Tools** 打开，按 Escape 返回页面画面和原来的滚动位置。受复制限制的文档会显示相应提示。

扫描页没有可选文字时，可在 **Page Text** 选择 **Recognize Text**。短屏从 **Tools** 使用该按钮。识别在本机处理当前页裁剪范围内的图像，支持英文和简体中文。翻页或关闭文字视图会取消识别。开发环境可通过 [bootstrap-ocr.sh](../scripts/bootstrap-ocr.sh) 准备可选运行时。

打开需要密码的 PDF 时，在 **PDF password** 中输入文档密码，按 Enter 或点击 **Unlock**。解锁后可翻页、缩放和查找。密码只在当前预览期间保存在内存中，关闭预览或切换文件时清除。

在 Chromium 或 Firefox 中连接远程桌面时，先点击远程画布，再使用这些快捷键。焦点在网页工具栏时，Ctrl+F 留在本机浏览器。[浏览器实测](../docs/verification/2026-11-24-m1-browser-pdf-keys.md)

缩放和调整窗口时，预览尽量保持当前阅读区域。翻到另一页 PDF 或打开另一份文件时，从新页面或文件的初始位置显示。

Files 窗口移动到另一显示器时，尺寸会按该显示器的工作区收敛。快速预览按窗口的实际像素比重新渲染，显示器切换或移除时保留已打开的页码、缩放和仍可显示的阅读位置。

`preview_worker.py` 独立读取与解析，`preview.py` 管理取消、代次与单张有界图片提供器。文本只读前 256 KiB，显示最多 100,000 个字符。栅格图片及 PDF 文件上限为 64 MiB。SVG 源文件与 SVGZ 解压后各受 8 MiB 限制，支持引用同一文档的图形及嵌入 PNG、JPEG、WebP 或 GIF。外部文件引用、XML 文档类型或处理指令会使预览报错。栅格源图和矢量文档画布限 64×1024×1024 像素，预览输出每边最多 2048 像素。PDF 使用[独立锁定运行时](../dependencies/preview/README.md)。大文件、损坏内容或进程异常显示错误，Retry 重新核对目录身份后再读。

预览进程设置 5 秒 CPU、1536 MiB 地址空间、64 个文件描述符限制，界面设置 15 秒墙钟看门狗。关闭预览、切换文件或关闭应用时终止并回收旧进程，旧代次结果不能覆盖新选择；读取前后核对源和目标身份。父进程死亡触发 SIGKILL。上述限制用于资源与生命周期控制，未提供文件系统或网络沙箱，也未验收任意内核阻塞、网络文件系统或恶意并发路径替换。

```bash
python3 scripts/bootstrap-preview.py
python3 scripts/bootstrap-preview.py --check
python3 scripts/verify-preview-reader.py
python3 scripts/verify-image-clipboard.py
python3 scripts/verify-image-clipboard.py --remote-input
python3 scripts/verify-files.py --preview
python3 scripts/verify-files.py --preview --remote-input
python3 scripts/verify-files.py --preview-text-find
python3 scripts/verify-files.py --preview-password
python3 scripts/verify-files.py --preview-animation
```

完整格式和 PDF 加密方式矩阵、字体和色彩一致性、超长文档、读屏、混合 DPI、多屏及长期资源预算仍待验证。

## 文件选择门户

打开和保存窗口沿用 Files 的[浏览快捷键](../docs/verification/2026-12-25-chooser-shortcuts.md)。按 `Ctrl+Shift+H` 前往主目录，`Ctrl+Shift+O` 前往文稿，`Ctrl+Alt+L` 前往下载。仅可跳转到侧栏中可用的标准目录，切换时保留保存草稿。按 `Ctrl+Shift+G` 或 `Ctrl+L` 编辑地址，用 `Ctrl+[` 后退、`Ctrl+]` 前进。`Ctrl+Shift+.` 或 `Ctrl+H` 切换隐藏文件，`Ctrl+R` 或 `F5` 刷新当前目录。

独立会话可通过 `scripts/run-session.sh --with-portal` 启动标准门户前端及 Luma Qt Quick 文件选择器。使用门户的客户端可请求打开、多选、保存或目录选择。过滤器和附加选择随结果返回。保存已有文件需要覆盖确认，确认对象改变时重新选择。选择器返回文件位置，实际保存由调用应用负责。

在 320×240 输出上，选择器收紧标题栏和控件间距，保留请求应用、文件列表和底部按钮。用 Ctrl+F 筛选文件名，用 Ctrl+L 返回地址编辑。批量保存和覆盖确认里的长文件名与路径可滚动查看。

在保存窗口或目录选择器中，点击 **New Folder…** 或按 Ctrl+Shift+N。确认创建后会自动进入新目录，保存时保留已输入的文件名。按 Esc 可关闭新建弹窗并返回列表。已经创建的文件夹会在取消保存后保留。[新建文件夹验证](../docs/verification/2026-11-16-m2-file-chooser.md#在保存窗口或目录选择器中新建文件夹)

文件列表接受方向键、Home、End 和 Page Up／Page Down。翻页步长取决于当前可见行数。多选时按住 Shift 扩展选区，按住 Ctrl 只移动焦点，按 Ctrl+Space 增减焦点所在的一项。打开文件时，焦点在文件行，Enter 提交选区。如果选区为空，窗口会提示先选择一项。焦点在目录行时，Enter 进入目录。多选目录用 **Select folder** 提交所选目录。[键盘多选验证](../docs/verification/2026-11-16-m2-file-chooser.md#键盘增减不相邻的选中项)

Ctrl+Space 改变选中数量时，读屏会播报当前总数。尝试提交空选区时，读屏会读出选择提示，窗口保留焦点供继续选择。[Orca 播报验证](../docs/verification/2026-11-16-m2-file-chooser.md#读屏播报选区数量)

在保存对话框中，用键盘选中文件会把该文件名填入名称框。选中目录时保留草稿名称。[选择器翻页验证](../docs/verification/2026-11-16-m2-file-chooser.md#文件选择器翻页与提交选区)

在多文件打开对话框中，跨过文件夹的范围选区只保留文件。焦点可以移到文件夹，纯文件夹范围保留焦点所在目录，可用 **Open** 进入。[多文件选择验证](../docs/verification/2026-11-16-m2-file-chooser.md#多文件选区与文件夹导航)

列表有焦点时，直接输入名称开头可定位文件或文件夹。重复首字母会循环同组条目，停约一秒可开始输入新前缀。保存时，定位到文件会同步填写名称框。[前缀定位验证](../docs/verification/2026-11-16-m2-file-chooser.md#键入文件名定位)

按 **Ctrl+F** 或点 **Filter** 可按名称筛选当前目录。筛选忽略大小写，并保留仍可见的选中项。按 **Enter** 把焦点移到结果，按 **Esc** 恢复目录列表。进入新目录后可用 **Back** 返回上一个目录的筛选结果。窄屏的筛选框与地址栏共用位置，**Ctrl+L** 可回到地址编辑。

后端与普通 Files 共用异步目录模型。选择验证、覆盖身份核对及显式创建文件夹使用独立 worker。Cancel、标准 Request.Close、调用方消失和 UI 故障会回收原请求。启用 `--with-document-portal` 时，标准前端为受支持的沙箱调用方返回应用专属的文档 URI。[文档门户运行条件与验证](../docs/verification/2026-11-18-m2-document-portal.md)

```bash
python3 scripts/bootstrap-portal.py
python3 scripts/portal_frontend.py
scripts/run-session.sh --with-portal
python3 scripts/verify-file-chooser.py
python3 scripts/verify-file-chooser.py --remote-input
python3 scripts/verify-chooser-validation.py
```
