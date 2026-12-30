# 异常与验证

| 回应 | 接下来 |
| --- | --- |
| `unknown_desktop` | 在同一个工作区和注册目录执行 `agent list`，核对名字和运行代次。找不到原桌面时不要自行启动同名替代品 |
| `invalid_browser`、`start_failed` | 核对所选 Chromium 可执行文件、release 构建及当前环境的 XWayland 和输入法。启动失败时可在本机查看 `private_log`，不要把原始日志或入口链接发到聊天中 |
| `session_unavailable` | 用同一个运行目录做单次只读查询。检查私有目录权限、源码环境的 Playwright、Chromium 和短临时目录是否可用。不打印私有日志，不换会话重试 |
| `sensitive_page`、`unsupported_page` | 停止读取页面。需要登录或确认时由人接手，不能改用截屏读取敏感字段 |
| `inspect_again`、`focus_changed`、`unknown_window` | 重读当前桌面并比对原任务对象。焦点改变时不要直接复用上次的输入 |
| `stale_tab`、`resource_busy`、`scope_denied`、`grant_unavailable` | 确认页面身份、任务归属和剩余授权。等待主控协调，不要自行扩大权限 |
| `locked`、`no_control`、`human_in_control`、`assistance_ended` | 停止观察和输入。仅等待原人类交接流程或新授权 |
| `entry_changed`、`recovering`、`session_changed`、`ended` | 查询原运行目录与代次。入口变化只重查状态，不接管替代桌面 |
| `not_ready`、`resizing`、`obscured` | 等待对应模式、应用和焦点稳定，确认弹窗与遮挡 |
| `multiple_outputs` | 结构化桌面输入当前仅支持单屏，不自动调整用户显示配置 |
| `text_unavailable`、`action_unavailable` | 查询当前能力、前台、模态框及会话启动选项，不重启真实桌面 |
| `sent`、`timeout`、`check_result`、`unknown` | 可能已送达。先观察窗口、文件或页面的实际变化，严禁盲目重试 |
| `needs_decision`、`failed` | 读取应用回执和冲突状态。需要人判断时请求交接 |

等待条件可组合 `mode`、`workspace`、`window`、`desktop_id`、`app_id`、`app`、`control`、`focus`、`modal`、`path`、`preview`、`busy`、`document`、`dirty`、`selected_row`、`selection_count`、`selected_name`。只读等待用 `wait` 加 `until`，输入命令可加 `wait`。常规超时 5000 毫秒，可传 0 到 15000 之间的整数 `timeout_ms`。需要保存或文件操作回执时保留默认等待。不要仅凭进程退出码或按键发送成功判定任务完成。
