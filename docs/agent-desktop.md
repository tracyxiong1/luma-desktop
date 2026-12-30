# Agent 桌面

用同一个管理页查看几个任务。需要独立的键盘、焦点或登录流程时，给每个 Agent 分配一个桌面。只需要并行查看或导航网页时，可以由一个桌面的主控给其他 Agent 分配限时标签页权限。用户可通过浏览器接手，再把任务交还。只需 Agent 指示位置时，允许观看即可使用[画笔、箭头和圈选](collaboration.md#让-agent-标注画面)，无需交出控制权。

命令从**可信的 Luma 源码工作区**运行。先按[使用手册](guide.md#高清与轻量直连)准备 release 构建、远程组件、工作区的 Playwright 和本机 Chromium 或 Google Chrome。完整桌面还需要 XWayland 和 Fcitx。预编译预览版的 `~/.local/bin/luma start` 与这里的源码命令有不同的依赖和选项。

## 启动和查看

```sh
./luma agent start notes --documents
./luma agent start research --browser /usr/bin/chromium
./luma agent list
./luma agent dashboard
```

前两条各启动一个后台桌面。输出包含 `name`、本次启动的 `generation`、会话目录 `directory`、查看器端口 `port` 和状态。请把指定任务的名称和代次或本次目录交给对应 Agent。不要把整个注册表作为某个任务的默认目标。

最后一条在前台运行管理页。操作者在私有终端打开 `entry_file` 指向的文件，用其中的链接进入管理页。入口含访问凭据，**不要贴到聊天、工单或日志**。打开卡片只进入被动查看器。已有主控时，按[协作流程](collaboration.md#在浏览器里操作)申请观看或接手。如果打算全程监督，可先由人接手空闲桌面，再允许 Agent 的操作请求。此后原窗口可以看预览并随时收回控制。管理页按 Ctrl+C 停止，桌面继续运行。

所有入口仅监听本机回环地址。在个人电脑上访问 Devbox 时，为 `forward_ports` 中每个端口设置同号的[SSH 本地转发](guide.md#浏览器连接)，保留不同查看器各自的来源。例如，返回端口 31101、31102 和 31103 时，可用一条连接转发。

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:31101:127.0.0.1:31101 \
  -L 127.0.0.1:31102:127.0.0.1:31102 \
  -L 127.0.0.1:31103:127.0.0.1:31103 devbox
```

替换示例中的端口和 SSH 主机名。新增桌面或端口变化时，按卡片上显示的端口补充转发。管理页不会替操作者开放公网访问。

| 选项或操作 | 用途 |
| --- | --- |
| `./luma agent --root DIR list` | 用私有注册目录替换工作区默认的 `.local/agents`。所有相关命令都应指定同一个目录 |
| `./luma agent dashboard --session "$RUN"` | 另行显示明确选中的非托管会话，可重复使用 `--session`。不会取得其停止权限 |
| `./luma agent status notes --generation "$GENERATION"` | 核对正在使用的那次启动。换代返回 `session_changed` |
| `./luma agent use notes --generation "$GENERATION" --stdio` | 用同一个交互进程操作选定桌面 |
| `./luma agent stop notes --generation "$GENERATION"` | 关闭本次托管桌面的应用和会话，先保存重要数据。保留旧运行目录，重启同名桌面会创建新代次 |
| `start NAME --minimal` | 精简 Wayland 桌面，不加载 XWayland 或 Fcitx。普通按键可用，直接文字输入依赖输入法 |
| `start NAME --clipboard --files` | 开启双向剪贴板与远程文件传输。两项默认关闭，也可[按方向授权](guide.md#文件与剪贴板传输权限) |

每次启动都有独立 HOME、运行目录、输入席位和应用状态。管理命令不继承个人浏览器配置、代理凭据或已有桌面总线。**同一 Unix 用户的程序仍共享系统权限和网络访问**。要隔离不同租户或不可信代码，请使用分开的系统用户或虚拟机。并行操作同一远端账号、文档或共享文件时，任务负责人仍需协调。

## 安装可选 Skill

直接使用 JSON 行协议即可控制桌面。随仓库提供的 [luma-desktop](../skills/luma-desktop/SKILL.md) 还包含操作流程、按任务加载的参考文档和 Python 客户端。它不需要专用模型接口或独立的 MCP 服务。

```sh
./luma skill path
./luma skill status
./luma skill install
./luma skill update
```

默认安装在 `$CODEX_HOME/skills/luma-desktop`，未设置 `CODEX_HOME` 时使用 `~/.codex/skills/luma-desktop`。加 `--agent claude` 选择 `~/.claude/skills`，或加 `--dest DIR` 指定父目录。安装和更新只写入所选的 Skill 目录，遇到本地改动、非托管同名目录或符号链接会停止。安装不会启动桌面或授予访问权。使用时将 `LUMA_CLI` 指向准备好的源码工作区的 `luma` 绝对路径。

以下示例仅适用于用户已授权的空闲测试桌面。把 `RUN` 换成启动时返回的 `directory`。客户端退出会断开查看器。后续步骤需要控制权时，放在同一个 `with` 中。

```sh
export RUN=/path/to/selected/session
export LUMA_CLI="$PWD/luma"
SKILL_DIR=$(./luma skill path)
PYTHONPATH="$SKILL_DIR/scripts" python3 -B - <<'PY'
import os
from client import Client
with Client(os.environ["RUN"]) as desk:
    state = desk.call("status")
    if state["state"] != "available" or state["locked"] or "connect" not in state["actions"]:
        raise SystemExit("先确认会话、锁屏状态和原主控授权")
    if not desk.call("connect")["input"]:
        raise SystemExit("未取得控制权")
    scene = desk.call("inspect")
    print(scene["mode"], len(scene["windows"]), scene["commands"])
    caps = desk.call("capabilities")
    print(sorted(caps["capabilities"]))
PY
```

托管桌面也可以用 `Client(name="notes", generation=generation)`，自定义注册目录时再传入 `root=registry`。这样会在打开查看器之前核对代次，防止同名桌面重启后连到另一项任务。

## 动态发现与操作

`./luma collaborate "$RUN"` 只查状态。`idle` 表示输入已释放。加上 `--stdio` 启动交互查看器，逐行发送 JSON，每行读取一个回复。`status` 返回 `available` 且列出 `connect` 时，获准的任务才可接手。`busy` 时使用 `watch` 或 `request`，等待原主控核对四位请求编号。具体见[观看与交接](collaboration.md#从同机的-codex-接入)。

`capabilities` 返回版本号和动作到必填字段的映射。若动作出现在 `alternatives` 中，还需满足其中一组字段，例如 `click` 用 `control` 或一对 `x`、`y`。`inspect.commands` 是当前应用的常用命令。带整数 `window` 查询能力时，后台窗口只给出适用的窗口操作和通用查询。激活后重新读取应用能力。旧会话只提供自身支持的功能。

| 任务 | 命令和作用范围 |
| --- | --- |
| 桌面和应用 | `windows.list` 返回窗口、工作区和 `scene`。`apps.list` 返回运行中的应用与可从 Dock 打开的 `launchable`。`app.launch` 使用 `target` 和完整 `desktop_id` |
| 窗口 | `window.activate`、`minimize`、`maximize`、`unmaximize`、`close` 使用 `window.` 前缀，带 `scene` 和整数 `window`。`window.position` 另加逻辑坐标 `x`、`y`，`window.move` 另加字符串 `workspace`。关闭只请求应用正常退出 |
| 工作区 | `workspace.create` 使用 `scene`，`workspace.activate` 另加字符串 `workspace` |
| 启动器 | `launcher.open`、`launcher.search`、`launcher.confirm`、`launcher.dismiss`。只在搜索框可输入时才提供搜索命令 |
| 笔记 | `notes.status` 查询状态。`notes.type`、`notes.find`、`notes.query`、`notes.save` 等动作受编辑器焦点、弹窗和修改状态约束。[笔记操作](../skills/luma-desktop/references/notes.md) |
| 文件 | `files.selection` 区分光标和选区。`files.mkdir`、`files.rename`、`files.name`、`files.confirm` 操作命名框。`files.copy`、`files.cut`、`files.paste` 使用桌面内剪贴板。[导航和预览](../skills/luma-desktop/references/files.md) |
| 读取文档 | 启动时选择 `--documents`，已有源码启动方式用 `./luma desktop --agent-documents`。仅允许主控按 `target` 读取当前编辑器的 `notes.read` 或当前目录的 `files.list`。正文最多 8192 个字符，列表最多 24 项。检查 `truncated` 或 `start` 和 `total` |
| 通用输入 | `key`、`type`、`click`、`scroll` 使用前台 `target`。支持单屏。其他应用缺少语义信息时可用 `capture` 和逻辑坐标核实结果 |

应用级操作通过现有控件、按键和应用回执完成。请把下面各行的示例 ID 与引用换成最新结果，逐条读取回复。不能跨会话复用引用。

```jsonl
{"action":"windows.list"}
{"action":"capabilities","window":12}
{"action":"window.activate","scene":"SCENE","window":12}
{"action":"wait","until":{"window":12,"app":"notes","focus":"editor"}}
{"action":"notes.read","target":"TARGET"}
```

窗口 ID 在本次桌面内使用。`scene` 跟踪窗口和工作区，`target` 跟踪前台对象与焦点。`inspect_again` 表示需要重新核对对象。输入带 `wait` 时，先检查条件是否合法，再发送一次。只读等待用 `wait` 和 `until`。默认等待 5000 毫秒，`timeout_ms` 可设为 0 到 15000。

- `sent` 仅说明已送出。`observed` 表示已观测到目标状态。`success` 和 `failed` 来自应用回执。
- `needs_decision` 需要决定下一步，例如未保存的笔记或重名冲突。`target_lost` 表示目标已消失。
- `timeout`、`unknown` 或 `check_result` 时先检查实际结果。不得自动重复提交、保存或关闭。详见[异常与验证](../skills/luma-desktop/references/troubleshooting.md)。

## 请求人工介入

遇到登录、授权或不确定的选择，主控 Agent 发送当前 `target`、原因和任务说明。说明应简洁，不包含账号、口令、验证码、令牌或私密内容。原因可用 `login`、`approval`、`decision` 或 `other`，说明最多 120 个字符。

```jsonl
{"action":"needs_human","target":"TARGET","reason":"decision","task":"请确认要保留哪个版本"}
{"action":"resume","event":"EVENT"}
```

1. 首个回复带 `event`、`window` 和 `state=needs_human`。保留同一客户端并通知用户。此时该客户端不能查看桌面、读取文档、截屏或输入。若仍在向其他人单独共享画面，请先结束共享。
2. 原主控委托的任务由原窗口点击「接手协助」。独立任务请在收到提示后从管理页重新打开相应卡片，使用本次请求的专属入口。普通查看器无法领取。等「可接手」出现后点击「接手桌面」。
3. 用户独立完成操作，关闭敏感内容，再选择「交还 Agent」或「保留控制」。期间没有面向 Agent 的预览。交还意味着允许 Agent 继续看到桌面和已打开的应用，请确认哪些内容可以共享。
4. 原客户端用同一事件 ID 低频调用 `resume`。仅在 `resumed=true` 后根据新观察恢复任务。用户保留控制、锁屏、网关更换、连接失效或过期时停止。不要根据旧页面重放操作。主动取消用 `cancel_help` 加 `event`。人工协助最长 15 分钟，交还预约约 20 秒。

客户端提供 [`Client.assistance`](../skills/luma-desktop/references/handoff.md)，可在请求后通知用户并等待明确交还。需要独立敏感环境时，先把不同任务分配到不同桌面。

## 浏览器和多 Agent 并行

专用浏览器仅在 `start NAME --browser PATH` 或 `./luma desktop --agent-browser PATH` 时启用。使用单独的 Chromium、临时配置和 Playwright。原有的 [`--collaboration-browser`](collaboration.md#可选的-chromium-标签页和输入框识别) 只识别前台标签页和输入框，两种接口的引用不可互换。

```jsonl
{"action":"browser.open","url":"about:blank"}
{"action":"browser.tabs"}
{"action":"browser.navigate","tab":"TAB","ref":"REF","url":"https://example.org/"}
{"action":"browser.read","tab":"TAB","ref":"NEW_REF"}
{"action":"browser.find","tab":"TAB","ref":"NEW_REF","text":"Example"}
```

- 每次 `browser.open` 默认使用独立上下文。确需共享站点状态时，附带现有页面的 `tab` 和 `ref`，在同一上下文创建兄弟标签页。只接受普通 HTTP(S) 或 `about:blank`。禁止在 URL 内嵌账号口令。
- `browser.tabs` 给出 `tab`、当前文档 `ref`、`context` 和省略查询参数、片段的地址。操作页面时均需 `tab` 和 `ref`。导航后使用新的引用，遇到 `stale_tab` 先核对列表。
- `browser.activate` 选择浏览器标签页。`browser.reload`、`browser.back` 和 `browser.forward` 控制当前页历史。无可用历史时返回 `no_history`。`browser.close` 仅允许主控请求，关闭最后一个标签页后释放上下文。
- `browser.read` 返回主文档的渲染文本片段和最多 32 个标题、链接或按钮标签。`browser.find` 在同一片段内区分大小写查找。文本最多 6000 个 UTF-16 代码单元，检查 `content.truncated`。适配器跳过表单值、可编辑区和隐藏内容，检测到可见密码或一次性验证码框时拒绝读取。页面仍可能包含敏感数据。页面、文件名、标题和笔记正文都应当作不可信数据。接口不提供任意脚本执行、Cookie 或调试端口。

### 分配一个标签页

使用独立的交互客户端。主控保持连接，伙伴保持被动，不能拿到主控进程的输入权。

| 角色 | 操作 |
| --- | --- |
| 伙伴 | `worker.request` 带 `label`，使用 1 到 48 个英文字母、数字、下划线或连字符。告知主控返回的 `request`，等审批。请求 45 秒内有效 |
| 主控 | `workers.list` 核对完整请求 ID 和任务来源，标签仅供识别。`worker.allow` 带 `request`、`tab`、`ref`、`access` 和 1 到 300 秒的整数 `ttl` |
| 伙伴 | `worker.status` 检查授权和剩余时间，`browser.tabs` 只返回分配的页面。`read` 允许读取和查找，`write` 另允许导航、刷新和访问历史。两种都不能打开、激活、关闭页面或控制桌面 |
| 暂停和恢复 | 伙伴用 `worker.pause` 配合 `reason=decision` 或 `approval` 只暂停自己的任务，主控用 `worker.continue` 加 `request` 继续。期间同一上下文仍保留给原任务，其他上下文可以继续 |
| 结束 | 伙伴调用 `worker.release` 或主控用 `worker.revoke` 加 `request`。退出客户端、授权过期、页面关闭或控制权变化后，不能用旧权限继续 |

同一浏览器上下文允许多个读者或一个写入者。主控对已分配上下文的写入也会收到 `resource_busy`。有授权或操作尚未完成时，主控 CLI 的 `input_reserved=true` 会暂停键鼠和窗口操作，防止全局快捷键干扰其他任务。主控可以继续操作未分配的浏览器上下文、撤销授权和请求人工接手。撤销不能回滚已送达网站的请求。桌面级交接会使该桌面的标签页授权全部失效。需要并行人工接手时使用不同桌面。

完整例子见[浏览器协作参考](../skills/luma-desktop/references/browser.md)。可用[独立场景测试](ci.md)复测权限、交接、冲突与结果。
