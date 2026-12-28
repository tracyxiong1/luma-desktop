# Luma 滚动诊断

[English](README.md) · **简体中文**

在仓库根目录使用 `./luma`。离线分析只需 Python 3 标准库。每次采集或分析都在 `.local/harness/` 下创建独立的私有目录，输出供人查看的 `index.html` 和机器可读的 `report.json`。报告包含原始结果路径、SHA-256、执行结果和性能发现。原始日志可能包含会话信息，应保留在本机。

## 查看现有数据

将 `RUN` 设为一次测量生成的目录，也可直接传入该次测量的 `result.json`。分析多个结果时，用空格分隔路径。首次使用、还没有运行数据时，可先运行[离线测试](#验证-harness)。

```sh
./luma report "$RUN"
```

## 采集新数据

按[快速启动](../README.zh-CN.md#快速启动)准备远程组件，并运行 `scripts/build.sh --release`。两项测试都需要 Playwright 和系统 Chromium，pair 还需要系统 Google Chrome 和 TigerVNC。前两条命令只预览，后两条会分别启动隔离测试。

```sh
./luma bench grid --dry-run
./luma bench pair --dry-run
./luma bench grid
./luma bench pair
```

- grid 调用 [恢复测试](../scripts/verify-preview-recovery.py)，在同一连接上切换 30、1.5、4 Mbps。首变来自 RGB 采样，连续间隔来自独立动画回调。缺少独立采样时不给出正常结论。
- pair 调用 [Chrome 滚动对照](../scripts/measure-preview-scroll.py)，固定高清、4 Mbps、行滚轮和图文往返，检查 Luma 与 TigerVNC 的首变、连续 P95 和最长连续间隔。两端输入数、缩放、位移和可见变化须满足比较条件。历史数据也支持单向图文滚动。
- 采集记录命令、脚本摘要、进程退出码、运行前后 Git 提交和工作区状态。工作区有改动或提交发生变化时标记证据不足。Git 信息不能证明实际二进制来源。脚本复用项目的隔离会话，锁只协调本入口发起的测量，不能排除宿主机其他负载。
- 复查 bench 时保留整个报告目录。单独读取旧的 pair 原始 JSON 会失去执行结果，因为脚本在最终断言前已经写入数据。

## 如何解读

退出码 0 表示此次观察未见异常。1 表示执行失败或发现问题。2 表示证据不足或参数错误。多份报告中，发现问题优先。每个结果的 execution 独立于 diagnosis，后者为 clear、flagged 或 inconclusive。

连续间隔超过 150 ms 时提示，取自恢复脚本已有的停顿计数口径。首变不参与该阈值。单次相对变慢仅提示排查，不能证明统计上的回归。画布采样也不能证明物理显示延迟、长期稳定性或整版发布达标。

## 验证 Harness

```sh
python3 -B -m unittest discover -s tests -p test_scroll_harness.py
```

离线测试覆盖抽样差异、阈值边界、相对变慢、不可比较的测量、损坏数据和最终断言失败。启动器测试使用临时子进程，不占用桌面。
