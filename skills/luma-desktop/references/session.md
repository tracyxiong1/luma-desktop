# 会话与协作

## 已有桌面

从可信源码根目录运行 `./luma collaborate "$RUN" --stdio`。同一个进程内每行发送一个 JSON 对象，每次读取一行 JSON 回复。也可用随附的 `scripts/client.py` 调用。无需在对话中展示会话文件、控制令牌或带凭据的 URL。

单次查询、`agent list` 和 `agent status` 返回的 `idle` 只表示桌面已释放输入。交互客户端还要检查当前预约、锁屏和查看器状态，等 `status` 返回 `available` 且列出 `connect` 才能接手。

| 状态 | 下一步 |
| --- | --- |
| `available` | 用户已授权操作时可 `connect`。空闲本身不授予任务权限 |
| `busy` | 需要观看就 `watch`，需要操作就 `request`。告诉用户请求编号和原因，保持客户端存活 |
| `watching` | 仅在 `frame` 可用时 `capture`。`stop` 停止观看 |
| `connected` | 仅在 `input=true` 时操作。结束时优先用 `return` 交还发起人 |
| `locked` 为真、`blocked` 或 `disconnected` | 停止输入，等待用户处理或重新授权 |

普通交接中，主控窗口按编号确认。请求约 45 秒失效。每秒查一次 `status`，等 `connect` 明确出现再接手，保留期约 20 秒。仅在用户明确授权且编号与模式一致时使用 `allow` 并带原始字符串 `number`，要拒绝则 `decline`。撤回请求用 `withdraw`。原主控可 `reclaim`。只发送 `status.actions` 当前列出的控制动作。不要代用户批准自己的请求。

## 在共享画面上指示位置

用户需要指引时，请求观看并由用户同意即可。保持同一客户端，等 `status.actions` 中出现 `annotate`。用 `image = desk.call("capture")` 读取私有 PNG 的 `path` 和 `size`。按图片像素从左上角量取位置，用 `desk.act(image, "annotate", tool="point", x=x, y=y)` 指示，或用 `tool="ellipse", points=[[x1,y1],[x2,y2]]` 圈出目标。也可使用 `box`、`arrow` 和连续 2 至 512 点的 `pen`。用 `undo` 撤回自己的上一笔，用 `clear` 清除自己的笔迹。用后删除截图。

截图目标仅可用于标注。取得控制权后也可用最新的 `inspect` 结果指定控件，如 `desk.act(seen, "annotate", tool="point", control="launcher")`。共享失效或人工接管时停止标注。收到 `capture_again` 时重新截图，收到 `inspect_again` 时重新确认目标。先核对不确定的结果，再决定是否重新绘制。

## 托管桌面

只在任务允许时创建。默认在工作树的私有 `.local/agents` 注册，每次启动使用新 HOME、桌面会话和运行目录。同一 Unix 用户的进程仍共享系统文件权限，隔离敏感租户需要独立用户或虚拟机。

```sh
./luma agent start review --browser /usr/bin/chromium --documents
./luma agent list
./luma agent status review
./luma agent use review --generation "$GENERATION" --stdio
./luma agent stop review --generation "$GENERATION"
```

按需启用。默认关闭的 `--documents` 允许当前控制者读前台笔记正文和 Files 条目。`--browser PATH` 启用单独的 Chromium。`--clipboard` 和 `--files` 控制远程转移。`--minimal` 适合无 XWayland 和输入法的环境，不能依赖直接输入文本。停止会关闭这个桌面的所有应用，先保存任务结果。旧运行目录保留，原代次不能操作新桌面。

也可以用 `Client(name="review", generation=generation)` 直接选定托管桌面，使用自定义注册目录时再传 `root=registry`。不要把名字当作运行目录。名字相同但代次变化时停止。

管理页用 `./luma agent dashboard` 前台提供服务。另行加入一个已获授权的外部会话可附加 `--session "$RUN"`。将命令给出的入口文件位置交给操作者，由其在私有环境打开。远程访问时将 `forward_ports` 中各端口通过 SSH 同号转发到本机回环地址。不要将文件内容发到聊天中。
