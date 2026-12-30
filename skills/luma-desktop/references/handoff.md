# 人工交接

遇到登录、验证码、授权、覆盖冲突或任务决策不明确时停止输入。不要索取或代填凭据。说明希望人完成的具体步骤，避免在说明中写入账号、密码、令牌或敏感文档。只有取得当前桌面控制权才能发起。

```python
seen = desk.call("inspect")
resumed = desk.assistance(seen, reason="decision", task="请选择要保留的测试文档",
                          timeout=300, notify=lambda event: print("请在 Luma 接手，完成后交还。", flush=True))
```

必须在保持客户端存活的同时通知用户。需要分步处理时用 `desk.act(seen,"needs_human",reason=...,task=...)`。原因可选 `login`、`approval`、`decision`、`other`。任务说明最多 120 个字符。保留返回的 `event`，低频调用 `desk.call("resume",event=event)`，直到 `resumed=true`。不能在等待期间截屏、输入或另开客户端抢回控制。

- 若原主控已将桌面交给 Agent，提示原主控在原窗口点击「接手协助」，等「可接手」后接手桌面。
- 独立桌面需要操作者从 `luma agent dashboard` 的私有入口在请求发出后打开对应卡片。外部桌面用 `--session "$RUN"`。普通查看器无权领取。正在给其他人直播时先停止共享。
- 用户完成后，先关闭敏感页面，再点「交还 Agent」。也可点「保留控制」结束请求。请求最多保留 15 分钟，交还邀请保留约 20 秒。
- 恢复后核对新窗口、选区、弹窗、登录结果和任务完成度。除非新状态确实需要，不要重复提交、保存或发送。若用户保留控制、请求失效、会话锁定或网关换代，停下并说明待办。需要主动退出时用 `cancel_help` 带原事件 ID。
