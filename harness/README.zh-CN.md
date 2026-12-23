# Luma 滚动诊断

[English](README.md) · **简体中文**

在仓库根目录使用 `./luma`。离线分析只需 Python 3 标准库。每次采集或分析都在 `.local/harness/` 下创建独立的私有目录，输出供人查看的 `index.html` 和机器可读的 `report.json`。报告包含原始结果路径、SHA-256、执行结果和性能发现。原始日志可能包含会话信息，应保留在本机。

## 查看现有数据

```sh
./luma report .local/verification/preview-recovery-3lotzqrc \
  .local/verification/scroll-pair-b6r1zo2f \
  .local/verification/scroll-pair-wet9hx87 \
  .local/verification/scroll-pair-fbid_vkj
```

参数可以是运行目录或 result.json。示例引用本机历史记录，预期退出 1。没有这些记录时可用单元测试中的精简样本验证判断逻辑。

| 历史样本 | 应观察到的结果 |
| --- | --- |
| [3lotzqrc](../docs/verification/2026-12-23-preview-link.md#独立于滚轮定时器的画布采样) | 连接恢复检查通过，1.5 Mbps 下独立采样捕获 278 ms 停顿 |
| [b6r1zo2f](../docs/verification/2026-12-23-lossless-strips.md) | Luma 连续间隔 P95 242 ms，优于 TigerVNC 的 771 ms，仍有 334 ms 停顿 |
| wet9hx87 | 旧文件缺少进程退出码，无法仅凭该文件确认最后的断言 |
| fbid_vkj | TigerVNC 仅 5 次可见变化，无法比较 |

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

## 首轮隔离验证

在独立检出中复制 release 合成器和原版 VTE 运行库，按检出的 C 源码运行 `python3 -B scripts/build-headless-capture.py`。首次通过符号链接引用 VTE 被路径检查拒绝，改用副本后正常。使用上方两条 bench 命令，两个子进程均以 0 退出。报告的 checkout 字段记录本地验证提交，以下为其对应的产品基线。原始结果已随报告复制到下列本机目录的 result.json，摘要与 report.json 一致，source 保留采集时的临时路径。

- 基于 d982668a 的 grid，见 `.local/harness/bench-psl63b29/`。30、1.5、4 Mbps 的最长连续间隔分别为 90、130、126 ms，诊断退出 0。
- 基于 9b4a909e 的 pair，见 `.local/harness/bench-pvp09pjk/`。从原始 gaps 排除首变后重算，Luma 和 TigerVNC 连续 P95 分别为 137、483 ms，最长间隔为 176、483 ms。Luma 返回后 RGB 差异为零。诊断因 176 ms 超过提示线退出 1，符合预期，长停顿仍待处理。
