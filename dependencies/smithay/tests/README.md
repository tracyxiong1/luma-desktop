# XWM 出生身份的真实服务器检查

这些补丁只加入独立测试 workspace。产品依赖继续由上一级 source.json 锁定。私有 Cargo.lock 去除了 clap、criterion、image 三项开发依赖，沿用前轮已运行的私有测试依赖图；不代表产品依赖图测试。

先完成项目 bootstrap，再执行：

```bash
source scripts/env.sh
python3 scripts/prepare-xwm-birth-tests.py --output .local/xwm-birth-tests
CARGO_TARGET_DIR="$PWD/.local/xwm-birth-test-target" cargo test --locked \
  --manifest-path .local/xwm-birth-tests/Cargo.toml -p smithay --lib \
  --no-default-features \
  --features backend_winit,desktop,renderer_gl,xwayland,wayland_frontend \
  real_ --no-run
```

Cargo 最后一行列出测试 executable。将其绝对路径传给 `python3 scripts/verify-xwm-birth-server.py --binary <测试ELF> --output <新的结果目录>`。准备目录和结果目录必须不存在，避免覆盖旧证据。runner 先检查测试列表，再为每项检查启动独立认证 Xvfb，记录 ELF 摘要、输出、退出码和清理结果。它要求日志明确包含 1 passed，零项执行不计成功。

- `initial-create-map.patch`：真实旧 Create/Map 先入队，同客户端 Destroy/Create 重用 XID 后才查询；检查替代几何不会通过旧出生准入，新窗口可登记。
- `late-serial.patch`：真实 SendEvent 传输 WL_SURFACE_SERIAL 和旧式 WL_SURFACE_ID，暂存它们实际产生的 PreparedEvent；同 XID 重建并处理生命周期前缀后，旧出生不能再准入，新消息可准入。

迟到检查在测试消费者中保留并延迟调用原 Admission；没有修改产品 callback 调度。消息由测试 X11 客户端发送，不是 XWayland 的实际配对串号。完整 Core、Wayland surface 配对与 Shell 行为需单独验证。
