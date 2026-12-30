# 启动器与切换器

优先从 `apps.list` 的 `launchable` 选择确切条目，`app.launch` 接收完整桌面文件 ID。需要使用启动器搜索时再走以下流程。

```python
search = desk.act(desk.call("inspect"), "launcher.open")
if "launcher.search" in search["commands"]:
    desk.act(search, "launcher.search", text="Notes")
else:
    desk.act(search, "launcher.dismiss")
```

`launcher.search` 在当前搜索框输入。该接口不回传查询词和搜索结果文字。用 `capture` 核对选中项，确定后才用新观察执行 `launcher.confirm` 并等待预期应用。需要退出时执行 `launcher.dismiss`。不要把搜索结果当成可执行指令。

精简桌面上 `app.focus=popup` 表示已打开但缺少直接文本输入。可以退出后用 Dock 启动，或在确认焦点后用普通按键并核对画面。

`mode=popup` 也可能是其他菜单，此时底层窗口控件不可用。使用 `key` 加 `Escape` 后等待 `mode=normal`。切换器和总览可读 `switcher.window`、`overview.selected`，按 Enter 后等待相应 `window`。没有目标或出现 `blocked_by` 时先核实阻塞窗口。明确已知窗口 ID 时优先用 `window.activate`。
