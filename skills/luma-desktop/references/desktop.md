# 桌面对象

`windows.list` 给出当前工作区、工作区列表、窗口和 `scene`。`apps.list` 给出运行中的应用和目前可由 Dock 启动的 `launchable`。窗口 ID 是整数，工作区 ID 是字符串。窗口标题可能重复。

```python
seen = desk.call("inspect")
caps = desk.call("capabilities", window=window_id)["capabilities"]
if "window.activate" in caps:
    changed = desk.act(seen, "window.activate", window=window_id)
    assert changed["window"]["id"] == window_id
```

`capabilities` 给出动作到必填参数名的映射。传 `window` 可查指定对象。后台窗口只提供当前可用的窗口操作。激活后重新查询应用命令。应用控件只属于前台。切换工作区、菜单、焦点、控制权或窗口布局后先重新观察。

| 动作 | 除引用外的参数和结果 |
| --- | --- |
| `app.launch` | 从 `launchable` 选 `desktop_id`。已在前台时保持窗口。可用 `wait={"app":"notes","focus":"editor"}` |
| `window.activate`、`window.minimize`、`window.maximize`、`window.unmaximize` | `window`。检查该 ID 对应的状态 |
| `window.position` | `window`、`x`、`y`，单屏逻辑坐标，选择工作区内合法位置 |
| `window.move` | `window`、`workspace`。同组窗口一起移动 |
| `window.close` | `window`。核实用户意图。遇到未保存确认，保留内容并交给用户决定 |
| `workspace.create`、`workspace.activate` | 新建无其他参数，切换用 `workspace` |

没有应用命令时，使用 `desk.act(seen,"click",control=name)`、`key` 加浏览器键名、`type` 加 `text` 与 `focus`。单次输入至多 2048 个 UTF-8 字节。视觉回退时 `capture` 返回私有图片路径。将图片像素按 `inspect.size` 等比换算为逻辑坐标，确认画面仍属于目标后使用 `click` 或 `scroll`，滚动还需整数 `delta`。避免把敏感截图发给其他人。
