# Notes

先确认是用户要处理的笔记。核对 `window.id`、`app.slot`、`app.document`、`app.dirty`、`app.modal` 和 `app.focus`。避免对已有文档试写。新建独立笔记使用可用的 `notes.new` 后重新观察，核对窗口 ID 发生变化。

```python
seen = desk.act(desk.call("inspect"), "app.launch",
                desktop_id="org.luma.Notes.desktop", wait={"app":"notes", "focus":"editor"})
# 仅在确认是本任务的新空白编辑器后执行。
desk.act(seen, "notes.type", text="核对列表", wait={"dirty":True})
seen = desk.call("inspect")
if "notes.read" in desk.call("capabilities")["capabilities"]:
    body = desk.act(seen, "notes.read")
    assert not body["truncated"] and body["text"] == "核对列表"
```

- `notes.status` 只读元数据。`notes.read` 需要显式的文档权限、前台编辑器和新目标。最多返回 8192 个字符。截断时不要声称验证了全文。缺少此权限时只核对可见结果或获准访问的已保存文件。
- `notes.type` 向当前光标或选区插入文本。编辑器必须持有焦点。`notes.edit` 点击编辑区域，可能移动光标。查找用 `notes.find`，等待 `focus=find`，再用 `notes.query` 输入查询。`notes.dismiss` 退出查找。
- `notes.save` 等待应用回执或首次保存对话框。`notes.save_as` 打开另存为。`notes.open` 打开文件对话框。若 `modal=save`，先确认路径和真实文件名输入框。提交时用 `wait={"result":"new","dirty":False,"document":name}` 核对保存回执和文件名。弹窗关闭后核对原笔记窗口和编辑器焦点再继续。禁止擅自授权覆盖。
- `modal=discard` 是未保存确认。确认需要保留当前编辑时用可用的 `notes.cancel` 取消关闭，或获准后用 `notes.save_before_close`。遇到冲突或不确定的保存位置则请求人工介入。
