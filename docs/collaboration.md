# 把正在使用的 Luma 桌面交给 Codex

你可以看着 Codex 操作自己的桌面，随时收回控制。整个会话同时允许一个窗口操作、另一个窗口观看。两个窗口都需要先通过当前网关的认证。**连接链接包含会话凭据，请留在本机。** 四位编号只用来核对这次请求。

## 在浏览器里操作

1. 打开[已启动的桌面](guide.md#高清与轻量直连)。如果需要 Codex 帮忙，把这次启动打印的**会话目录**告诉同机的 Codex。无需发送 `remote-url` 文件的内容。
2. 第二个窗口会显示「已占用」。点「请求观看」或「请求接手」，在原窗口核对四位编号。请求 45 秒后失效。拒绝后，对方可以重新发起请求。
3. 选择「允许观看」后，对方可以观看预览和标注画面，不能输入、使用剪贴板、传文件或收听声音。点「停止共享」即可结束。画面经过压缩，约每 0.7 秒检查一次变化。操作页切到后台或长时间没有新画面时，预览会暂时清空。
4. 选择「同意交接」后，第二个窗口有 20 秒可以点「接手桌面」。这期间可以取消交接。接手完成后，原窗口会显示预览。接手方可以使用这个桌面已开启的工具，包括文件和剪贴板。请只把控制权交给可信的窗口。
5. 点「收回控制」，或让对方点「交还控制」。原窗口出现「可接手」后，点「接手桌面」继续。交接会释放之前按住的按键和鼠标按钮。请先完成正在输入的文字并保存重要文件。

锁屏会终止共享。观看方关闭页面或失去联系约 15 秒后，原窗口交出去的控制权也会撤销。网关不会把之前的授权自动带到新连接上。重连时使用会话目录中最新的链接，或用[固定访问密码](guide.md#固定访问密码)登录。

## 远程指示和画笔

获准观看且画面就绪后，观看方可以在工具栏选择「指示」或「画笔」。窄屏下工具栏在画面下方。选择「指示」后点击或按住拖动，双方会看到短暂的圆环。选择「画笔」后拖动即可画线。点「撤销」移除自己的上一笔。观看方用垃圾桶按钮清空双方标注，操作方收到标注后也可以点「清除标注」。画面上的标注不会拦截操作方的点击，也不会向桌面应用发送键鼠输入。

观看方的标注是红色，操作方的标注是蓝色。指示点约 2 秒后消失，每一方停止标注 30 秒后清除各自的笔迹。每方最多保留最近 16 笔，长笔迹会简化，超出总点数限制会移除较早的笔迹。标注按画面位置对齐，内容滚动时不会跟随文字移动。切换前台窗口、改变桌面布局、锁屏、停止共享或交接控制权时，原标注失效。

## 从同机的 Codex 接入

为每个 Agent 分配独立桌面、从同一入口处理人工协助、按窗口 ID 操作、使用专用浏览器或安装配套 Skill，见[Agent 桌面](agent-desktop.md)。同一桌面只有一个键鼠操作者，额外浏览器任务只获得指定标签页的限时权限。

先按[使用手册](guide.md#高清与轻量直连)准备开发环境。交互命令使用工作区的 Python、Playwright 和独立的 Chromium 浏览器。操作仅限明确选定的会话。下面用新建的测试目录演示。

```sh
./luma desktop --output-dir .local/pair-test --files
```

在另一个终端查询状态。单次查询不会启动浏览器或占用桌面。`busy` 表示已有窗口在操作，`idle` 表示输入已释放，能否接手以查看器为准。

```sh
./luma collaborate .local/pair-test
./luma collaborate .local/pair-test --stdio
```

保持第二条命令运行，每行输入一个 JSON 对象，每次读取一行回复。使用 `status` 查看当前状态和可用动作。启动查看器时即使桌面空闲也不会接手。

| 目的 | 输入与结果 |
| --- | --- |
| 查看状态 | `{"action":"status"}` 返回状态、可用动作和锁屏信息 |
| 只看画面 | `{"action":"watch"}` 返回请求编号。对方同意后，等到 `watching` 且 `frame` 为真 |
| 请求操作 | `{"action":"request"}` 返回请求编号。此时原窗口仍能操作 |
| 取消请求或停止观看 | `{"action":"withdraw"}` 或 `{"action":"stop"}` |
| 处理对方的请求 | 如果 Codex 正在操作，`status` 会在 `request` 中显示 `mode` 和 `number`。核对用途和编号后用 `{"action":"allow","number":"1234"}` 或 `{"action":"decline","number":"1234"}`。用实际编号替换示例，保留开头的零 |
| 停止共享或收回控制 | `{"action":"stop-sharing"}` 停止共享画面。`{"action":"reclaim"}` 取消交接或收回控制，等到 `available` 后再接手 |
| 接手 | 在 `available` 状态下发送 `{"action":"connect"}`，等到 `connected` |
| 确认操作对象 | `{"action":"inspect"}` 返回当前窗口、桌面逻辑尺寸、可定位的控件和本次操作目标 `target` |
| 保存当前画面 | `{"action":"capture"}` 将一张 PNG 保存到私有会话目录，返回路径和图片尺寸。仅在已获准观看或控制时可用。图片可能含私密内容，用后请删除 |
| 标注画面 | 共享画面就绪后，`status` 的 `actions` 中出现 `annotate`。见[标注示例](#让-agent-标注画面) |
| 交还或断开 | 接手后用 `{"action":"return"}` 交还。直接连入空闲桌面时用 `{"action":"disconnect"}` 断开 |
| 退出 | `{"action":"exit"}` 关闭独立浏览器和命令进程 |

只有取得控制权后才能输入。以下示例假设已经打开 Notes。把每条命令中的 `TARGET` 替换为最近一次 `inspect` 返回的值，逐条检查结果。

```jsonl
{"action":"click","control":"notes:noteEditor","target":"TARGET"}
{"action":"key","key":"Control+End","target":"TARGET"}
{"action":"type","text":"协作记录","target":"TARGET"}
{"action":"scroll","x":620,"y":400,"delta":240,"target":"TARGET"}
```

- `click` 可以使用 `controls` 中的名称，或传入桌面逻辑坐标 `x`、`y`。内置名称覆盖 Dock、启动器按钮和部分 Notes 控件。其他应用可结合截图和坐标操作。当前命令的控件定位和输入支持单屏。
- `type` 使用「本机输入」，要求启用输入法并聚焦支持该功能的普通文本框。单次最多 2048 个 UTF-8 字节。`key` 使用浏览器键名。输入后用应用、截图或磁盘文件核对结果。
- 切换窗口、改变尺寸或重新连接后请重新 `inspect`。遇到 `inspect_again` 时，先核对目标。遇到 `check_result` 时，先查看上一次操作是否生效，避免重复执行。
- 每次操作前都会重新读取这次会话的入口。网关更换后返回 `entry_changed`，原命令不会重放。用 `status` 重新确认，再决定是否请求接手。`recovering` 表示服务正在恢复，`network` 表示暂时连不上，`ended` 表示会话已结束。

## 让 Agent 标注画面

如果你想自己操作，让 Agent 通过 `./luma collaborate 会话目录 --stdio` 发送 `{"action":"watch"}`。核对编号并点「允许观看」。Agent 可以圈选和指示，键鼠控制权留在你手里。已经把控制权交给 Agent 时，你也能在原窗口看到它的标注。

1. 发送 `{"action":"status"}`，等到 `actions` 包含 `annotate`。支持的工具列在 `annotation_tools` 中。
2. 发送 `{"action":"capture"}`，读取 `path` 指向的 PNG。`size` 是图片的宽和高，原点在左上角，向右和向下为正。观看模式下图片不含工具栏和黑边，不需要换算浏览器缩放或像素倍率。
3. 把下面的 `TARGET` 换成该次截图返回的 `target`，按图片实际位置调整坐标。一次截图可连续标注多笔。截图目标只适用于标注，不能用来点击或输入。

```jsonl
{"action":"annotate","target":"TARGET","tool":"ellipse","points":[[180,120],[300,180]]}
{"action":"annotate","target":"TARGET","tool":"arrow","points":[[420,240],[296,166]]}
{"action":"annotate","target":"TARGET","tool":"pen","points":[[180,200],[212,208],[295,198]]}
{"action":"annotate","target":"TARGET","tool":"box","points":[[160,100],[320,220]]}
{"action":"annotate","target":"TARGET","tool":"point","x":240,"y":150}
{"action":"annotate","target":"TARGET","tool":"undo"}
{"action":"annotate","target":"TARGET","tool":"clear"}
```

`box` 和 `ellipse` 使用外接矩形的两个对角点，`arrow` 从第一点指向第二点，`pen` 按顺序连接 2 到 512 个点。坐标越界会返回 `invalid_request`。Agent 的 `undo` 和 `clear` 只影响它自己的标注。

取得控制权后，还可以使用 `inspect` 返回的 `target` 和桌面逻辑坐标，或按控件名指示，例如 `{"action":"annotate","target":"TARGET","tool":"point","control":"launcher"}`。仅观看时请使用截图坐标。

`annotated: true` 表示网关已接受标注。用户清空双方标注、画面布局变化或使用较早的截图时，若收到 `capture_again`，请重新截图。收到 `inspect_again` 时重新确认操作目标。`no_frame` 表示当前没有可用的共享画面，请先核对共享状态。`check_result` 表示结果未确认，先看画面再决定是否重画。

人工协助期间 Agent 不能观看和标注。用户交还控制后，等到 `annotate` 再次可用，重新获取目标。只有浏览器标签页权限的工作进程无法标注桌面。

## 获取桌面上下文

取得控制权后，`inspect` 和 `wait` 返回同一组字段。只要会话被锁定、控制权被收回或网关换代，客户端就会停止等待。仅观看的客户端不能读取这些信息。应用标题、文件名和选区可能包含私人信息，请勿公开回复日志。

| 字段 | 含义 |
| --- | --- |
| `applications`、`windows`、`window` | 运行中的应用、已映射或最小化的应用窗口、当前活动窗口。没有活动窗口时 `window` 为空 |
| `workspace`、`workspaces` | 当前工作区 ID 字符串、工作区列表 |
| `mode` | `normal`、`overview`、`switcher`、`popup`、`modal` 或 `show_desktop`。总览的 `overview.selected` 和切换器的 `switcher.window` 是确认后预计获得焦点的窗口数字 ID 或 null。切换器的 `selected` 是本轮条目 ID |
| `app` | 当前应用提供的结构化信息。空对象表示暂时无法确认，请观察画面或等待 |
| `controls` | 当前可用的命名控件及其逻辑坐标。总览、切换器和弹出菜单会隐藏背后的命名控件 |
| `target` | 当前连接的临时操作引用。每次输入前使用最新值，不拼接、不跨会话共享 |
| `scene` | 支持按 ID 操作窗口的网关提供的当前桌面引用。窗口、布局、工作区或控制权改变后重新获取 |
| `commands`、`text_input` | 当前应用可用的动作和会话是否支持直接文字输入。完整参数见 `capabilities` 回复 |

切换窗口时，把非空的 `switcher.window` 或 `overview.selected` 用于 `wait.window`。如果选中窗口被模态框阻塞，这个 ID 指向实际接收输入的模态框，原窗口 ID 保留在同一对象的 `source_window` 中。原窗口或焦点目标变化后，请重新 `inspect`。总览中键盘选中工作区时，`overview.selected` 为空，按 Enter 后可用 `overview.keyboard_workspace` 等待 `workspace`。

从 Dock 打开启动器或从顶栏打开搜索后，等到 `app.kind` 为 `launcher`、`app.focus` 为 `search`，就能用 `type` 直接输入中英文。每次打开搜索框都需要新的 `target`。以下示例中的 `SEARCH_TARGET` 取自点击后返回的结果。

```jsonl
{"action":"click","control":"launcher","target":"TARGET","wait":{"app":"launcher","focus":"search"}}
{"action":"type","target":"SEARCH_TARGET","text":"System Settings"}
```

输入后用 `capture` 确认选中项，再用 `inspect` 取得当前 `target`，按 `Enter` 启动或按 `Escape` 关闭。精简桌面的启动器可能只提供 `focus=popup`，此时可用普通按键。普通系统菜单不接受 `type`。

Notes 在 `app` 中提供 `slot`、`document`、`dirty`、`focus`、`modal` 和最近一次保存回执。默认的正文输入要求焦点在编辑器。如果确实要输入查找词，先等到 `focus` 为 `find`，然后在 `type` 中明确指定 `"focus":"find"`。另存和打开文件时请按当前弹窗操作。尚未确认是哪个 Notes 或 Files 窗口时，文本输入可能返回 `not_ready`。

Files 提供当前窗口和标签页、`path`、焦点、弹窗、预览类型、`busy` 以及进行中和最近完成的操作。列表中有两类位置需要区分。

- 复制和剪切使用选区。`selection_count` 是总数，`selection` 只列出前 16 个名称。选区或键盘焦点行改变后，`selection_revision` 可用于识别变化，操作前请重新检查 `target`。
- 当前版本的 `files.open` 用 Ctrl+O 打开键盘焦点行。列表中按 Enter 会进入重命名。`selected_row` 从 0 开始，-1 表示没有焦点行。列表聚焦时，`selected_name` 是该行的显示名。筛选后按 Enter 可能只把焦点移回列表。打开文件收到 `input_unavailable` 时，重新选择文件并用 Ctrl+Alt+O 选择应用。旧版快捷键可能不同，先核对可用命令。

键盘输入到达列表可能有延迟。可在 `wait` 中指定 `selected_row`、`selected_name` 或 `selection_count`。例如用 `"wait":{"app":"files","selected_name":"资料","selection_count":1}` 同时检查焦点行和选中项数量。若操作依赖具体选区，仍须核对 `selection`。

在新建文件夹或重命名的输入框中，`app.name_error` 为 `invalid_name` 表示名称无效，`unchanged` 表示没有修改原名。此时 Enter 请求直接返回相应的 `error`，不会发送按键。修改名称后重新 `inspect`，确认 `name_error` 为空再提交。

## 等待和确认结果

`wait` 只观察，不发送输入。也可在单次输入中带 `wait`，先校验条件，再发送一次输入并等待。条件中的各项须同时满足。默认超时 5000 毫秒，可设置 `timeout_ms` 为 0 到 15000 的整数。0 表示只检查一次。非零状态等待会再次采样，确认目标已稳定。以下各行中的 `TARGET` 要换成前一步新返回的值。

```jsonl
{"action":"wait","until":{"control":"dock:org.luma.Files.desktop"}}
{"action":"click","control":"dock:org.luma.Files.desktop","target":"TARGET","wait":{"app":"files","focus":"listing","busy":false}}
{"action":"key","key":"Control+Shift+n","target":"TARGET","wait":{"modal":"mkdir","focus":"destination"}}
{"action":"type","focus":"destination","text":"资料","target":"TARGET"}
{"action":"inspect"}
{"action":"key","key":"Enter","target":"TARGET","wait":{"result":"new"}}
```

可等待 `mode`、`workspace`、`window`（数字 ID 或 null）、`app_id`、`desktop_id`、`control`、`app`（应用种类）、`focus`、`modal`、`path`、`preview`、`busy`、`document` 或 `dirty`。仅在 Notes 或 Files 输入时可以等待 `"result":"new"`，要求当前操作对象出现新的应用回执。若没有指定等待条件，Files 命名框按 Enter、列表中复制剪切粘贴、Notes 保存已修改的文档也会自动等待。首次保存可能先出现选择路径的对话框。

| `outcome` | 如何继续 |
| --- | --- |
| `sent` | 输入已发送。通过应用、截图或磁盘检查效果 |
| `observed` | 已看到指定状态，例如保存对话框出现 |
| `success`、`failed` | 有新的应用回执。查看 `app.result.id`、`status` 和 `code`，如同名冲突 `already_exists`、磁盘版本冲突 `save_conflict` |
| `needs_decision` | 例如粘贴时出现冲突，需要选择处理方式 |
| `timeout`、`unknown` | 尚未确认结果。先检查当前状态，避免重复提交 |

`sent: true` 只确认发送。输入发生后即使超时或失去控制也不会自动重发。旧引用会收到 `inspect_again`，焦点不匹配会收到 `focus_changed`。命名操作会在移动鼠标后复查命中窗口，但应用可能在检查后异步变化。坐标操作尤其需要核对最终画面。对缺少语义信息的应用，发送一次输入后必须重新观察。

Files 粘贴遇到重名时，记录 `app.operation.id` 和当前 `app.conflict_item`。确认选项的输入可带 `"wait":{"result":"new"}`。同一批次出现下一项冲突会再次返回 `needs_decision`，此时核对新的冲突项再处理。批次结束后，`app.result.id` 沿用原批次 ID，取消操作会返回 `failed` 和 `code: "cancelled"`。

如果批次 A 遇到冲突，批次 B 已经排队，处理 A 时带上 `"wait":{"result":"new"}`，该请求返回的 `app.result` 对应 A。B 完成后重新 `inspect`，`app.result` 对应 B，`app.conflict_result` 保留 A 的回执。请按批次 ID 核对，切换目录或标签页后不再使用原回执。

复制或剪切到剪贴板的回执可在后台文件任务运行期间返回。如需同时确认窗口空闲，请使用 `"wait":{"result":"new","busy":false}`。无论复制或剪切成功还是失败，都会等到窗口空闲才返回相应结果。到期仍忙时返回 `timeout`，已发送的输入不会重发。

## 可选的 Chromium 标签页和输入框识别

在新会话中启用后，从启动器选择 Luma 提供的 Chromium。该选项只为这个浏览器启用无障碍支持，可能增加浏览器开销。

```sh
./luma desktop --collaboration-browser /usr/bin/chromium --output-dir .local/agent-browser
```

仅在私有会话无障碍总线上能唯一确定浏览器窗口和选中标签页时，`app` 才会返回 `kind: "browser"`、`tab`、`document`、`field`、`focus` 和 `modal`。浏览器适配器只读对象标识、角色和状态。多窗口、部分内置页面或无障碍信息不足时，使用截图确认。可在请求中同时带上之前确认的 `tab` 和 `field`，防止在新目标里误用旧字段。任何一个不匹配都会拒绝输入。

采样期间若焦点、文档、弹窗或所选标签发生变化，适配器会放弃本次结果。等待页面稳定后重新检查，再决定是否输入。

```jsonl
{"action":"type","target":"TARGET","tab":"TAB_ID","field":"FIELD_ID","text":"确认内容"}
```
