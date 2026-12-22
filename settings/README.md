# System Settings

从 Launcher 搜索 **System Settings**。Displays 调整当前独立会话的输出，Appearance 选择 Luma 的明暗外观，Default Apps 管理文件、网页和邮件链接的默认应用。

标题栏的 **后退** 和 **前进** 按钮可切换最近访问的分类。长按按钮，移到目标分类后松开，或右键打开列表。窄窗可用 `Ctrl+[` 和 `Ctrl+]`。返回后选择新分类会替换原来的前进路径。历史只保存在当前窗口，最多 32 项。

窗口窄于 580 像素时，点 **Sections** 打开分类，按 Esc 返回。显示页使用整窗宽度，可查看主副屏尺寸与缩放。在支持调整副屏的本机会话中，搜索 **Secondary display scale** 可直接聚焦缩放控件，按 Tab 可到 **Reset** 和 **Apply**。

焦点在分类栏时，按 ↑ 或 ↓ 浏览，按 Home 或 End 跳到首项或末项。分类会滚入视野，按空格打开对应页面。窄窗的 **Sections** 分类抽屉也支持这些按键。[键盘与读屏验证](../docs/verification/2026-12-02-m1-settings-category-keys.md)

## 查找设置

点击 **Find a setting** 或按 **Ctrl+F**。可输入 `dark mode`、`深色`、`desktop background` 或 `mime handler`。按方向键选择，按 Enter 打开，或直接点击结果。Esc 清除搜索并返回原页面。搜索结果只打开对应页面或聚焦控件，设置仍由原控件应用。

搜索「默认浏览器」或「默认邮件」可直接打开 **Default Apps**，筛选并选中网页或邮件链接类型。页面显示当前默认应用，确认 **Set as Default** 后才保存新的选择。

使用 Orca 时，短暂停止输入后会听到匹配数量和当前结果，或听到无匹配提示。按上下键时会听到当前结果的名称、所属页面和位置。[读屏验证](../docs/verification/2026-11-21-m2-settings-finder-orca.md)

## Battery

查看当前电量、供电状态和 UPower 提供的充电或剩余时间估算。估时可用时才显示，服务中断时页面会提示状态不可用。电源模式继续在控制中心管理。

## Accessibility

通过启动参数 `--orca-runtime` 或 `--with-orca-runtime` 登记 Orca 后，可从侧栏打开 **Accessibility**，也可以搜索 **Screen Reader** 直接聚焦复选框。按空格切换当前会话的读屏。语音服务故障时可在原控件重新开启。关闭读屏会回收 Orca 和语音服务，其他应用继续运行。

启用 `--recover-core` 时，合成器故障后的新一代会话沿用最近一次读屏开关选择。手动结束会话后，下一次独立启动按所用启动参数决定读屏初始状态。

## Sound

选择默认输出设备，拖动滑块调整音量，或使用方向键按 5% 调整。Home 和 End 将音量设为 0% 和 100%。静音可单独开启，解除静音后保留原音量。页面使用会话设置的 PulseAudio 服务，`--audio-socket` 和远程音频模式都能提供该服务。[Sound 验证](../docs/verification/2026-11-22-m2-settings-sound.md)

## Mouse and Trackpad

从侧栏 **Mouse** 打开页面，或搜索 `reverse scrolling`、「滚动」。勾选 **Reverse scrolling** 即可反转当前桌面收到的横向和纵向滚动。使用同一个 `--session-profile` 重开会话时会恢复已保存的选择。临时会话结束后会清理临时配置。

写入失败时，当前会话继续使用刚选的方向。Orca 会播报错误。按 Tab 到 **Retry**，再按 Space 重试保存当前选择。提交后焦点回到复选框。

## Keyboard

从侧栏打开 **Keyboard**，或搜索 `keyboard layout`、「键盘布局」。页面显示本次会话使用的布局。本机会话选好后点 **Apply Now**，原应用继续运行。请先松开按键并完成当前输入法组合。

认证 RFB 会话可点 **Apply and Reconnect**，再在原浏览器页面点 **Reconnect**。会话保留原窗口和地址。用 `--session-profile <目录>` 启动时，也可通过 **Save for Next Session** 单独保存布局。用同一路径重开后，合成器和启动器创建的私有显示一起采用保存值。[远程即时切换验证](../docs/verification/2026-12-02-m1-rfb-keyboard-layout.md)

选择 **Session default** 可恢复会话默认键位。显式传入 `--keyboard-layout` 时，启动阶段优先使用参数。保存失败时页面保留选项，可以重试。[即时切换验证](../docs/verification/2026-12-02-m1-live-keyboard-layout.md)

### Keyboard Shortcuts

在 Keyboard 下可更改显示桌面、锁屏和停止共享的组合。选择不同的键后点 **Apply Shortcuts**。**Restore Defaults** 将默认组合放入草稿，再点应用即可生效。使用持久会话配置时，布局与快捷键分别保存。[快捷键验证](../docs/verification/2026-12-02-m1-shortcut-settings.md)

快捷键页也列出固定的紧急退出组合。桌面解锁时按住 **Ctrl + 左 Alt + Shift** 再按 **End**，会结束当前 Luma 会话。[紧急退出验证](../docs/verification/2026-12-02-m1-emergency-session-exit.md)

## Recovery

查看当前会话尝试重开的应用和文档。页面在打开时持续更新，显示恢复中、已恢复、已关闭或跳过，并区分文件缺失、文件已修改和应用命令变化。没有启用自动恢复或读不到保存记录时，页面也会说明状态。[恢复结果页面](../docs/verification/2026-11-19-m3-recovery-results.md)

## Widgets

用 `--with-widget-manager` 启动会话后，可在 **Widgets** 导入单扩展清单并确认该扩展可以读取的字段。使用 **Manage** 更新权限、停用卡片或移除扩展。使用同一 `--session-profile` 重开时恢复已保存的授权和开关。[用法与验证](../docs/verification/2026-11-20-m5-widget-manager.md)

## Default Apps

搜索文件类型名称（如 PDF）或 MIME 名称（如 `text/plain`），选择类型后，在应用下拉框中选择处理器，再点击 **Set as Default**。方向键/Home/End 可选择文件类型，Tab 在控件间移动；窄屏会将焦点控件和保存／错误反馈滚入可视区。名称按 PlainText 显示。

选择 **Web links (HTTP and HTTPS)** 可同时修改两种链接的默认应用。页面会提示两个协议已有不同默认项，并只提供能处理两种链接的候选。启用门户的会话随后把 OpenURI 请求交给保存的应用，当前门户进程可直接使用新配置。[网页链接验证](../docs/verification/2026-11-17-m2-default-applications-settings.md#网页链接默认应用)

选择 **Email links (mailto)** 可设置打开邮件链接时使用的应用。页面只列出能够接收邮件 URI 的处理器，保存后由 OpenURI 使用新选择。[邮件链接验证](../docs/verification/2026-11-17-m2-default-applications-settings.md#邮件链接默认应用)

选择类型后点 **Clear Override**，可清除用户配置里的默认应用覆盖，并查看按已有配置解析出的默认项。网页类型一次处理 HTTP 和 HTTPS。现有应用关联及其他类型保持原值。[清除覆盖验证](../docs/verification/2026-11-17-m2-default-applications-settings.md#清除默认应用覆盖)

查看、搜索和选择应用不执行应用命令。保存成功后，Files 中实际按回车或双击文件会读取该默认项。没有可用处理器时显示原因；仅支持 D-Bus 激活或终端启动的程序暂不列为可选处理器。

保存复用用户通用 `mimeapps.list` 的原子发布器，保留无关内容。配置被外部修改、应用命令改变或更高优先级的桌面覆盖阻止选择时，拒绝原保存并提示 Reload。不会通过更改另一个类型或重新读取后自动重试来替代原请求。保存中关闭窗口会等待已请求的写入完成或失败；读取可以取消。持久化细节与外部写入竞态边界见[默认项保存记录](../docs/verification/2026-11-17-m2-default-applications.md)。

MIME 数据库、应用与配置读取和写入均在新 worker 中执行，不在 Qt 界面线程做文件 I/O。每个 worker 设置 CPU、地址空间、文件描述符和父进程死亡约束，界面有 15 秒看门狗；回复绑定原进程与请求代次。上述机制不代表任意内核阻塞、网络文件系统、最大容量或完整资源矩阵均已验收。

```bash
python3 scripts/verify-default-applications-preferences.py
python3 scripts/verify-open-with.py --settings-defaults --direct-default --double-click-default
python3 scripts/verify-open-with.py --settings-defaults --direct-default --remote-input
```

此页面尚未提供按应用批量分配类型、手动新增关联、高级覆盖文件编辑、沙箱文档授权或完整 AT/Orca 支持；A05 与阶段出口保持开放。
