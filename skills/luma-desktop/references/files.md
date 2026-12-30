# Files

先确认所在窗口、`app.tab`、`app.path` 和 `focus=listing`。可用 `files.selection` 查看选区和焦点，`selected_name` 只是键盘光标。选择超过 16 项时 `selection` 只列部分名称，核对 `selection_count`。启用文档权限后，`desk.act(seen,"files.list")` 返回当前行附近最多 24 项、起始编号 `start` 和总数 `total`。

```python
seen = desk.act(desk.call("inspect"), "app.launch",
                desktop_id="org.luma.Files.desktop", wait={"app":"files", "focus":"listing"})
# 先核对 seen["app"]["path"] 为用户指定目录。
dialog = desk.act(seen, "files.mkdir")
draft = desk.act(dialog, "files.name", text="交付")
done = desk.act(draft, "files.confirm")
assert done["outcome"] == "success"
```

- 定位文件夹用 `files.location`，再用 `files.address` 输入完整路径。`files.visit` 配合 `wait={"path":path,"busy":False}`。返回上级用 `files.parent`。
- `files.first`、`files.next`、`files.previous` 发送列表导航键。用 `wait={"selected_name":name}` 或重新检查焦点和选区。`files.preview` 打开预览，等 `busy=false` 并核对 `preview`。`files.dismiss` 关预览。`files.open` 用 Ctrl+O 打开键盘焦点行，之后核实窗口和路径。列表中按 Enter 会进入重命名。旧版本缺少该命令时先核对界面。
- 仅在确认唯一选中项后才用 `files.rename`。用 `files.name` 传完整文件名和扩展名。它会选中整个字段并核对替换结果。输入无效或未改变时没有 `files.confirm`，可 `files.cancel`。确认后核对新回执和目标条目。
- 复制用 `files.copy`，明确获准移动才用 `files.cut`。核对回执，定位目标目录，重新检查路径后 `files.paste`。这是桌面内操作。冲突、失败或超时都要先查 `app.result` 和实际文件，再决定是否交接。禁止默认覆盖或盲目重试。
