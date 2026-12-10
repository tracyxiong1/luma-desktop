# Orca 运行时与历史验证

`scripts/bootstrap-orca.sh` 用锁定的 Debian 软件包准备 Orca 50.0、Speech Dispatcher 0.12.0 和相关依赖，并编译 Orca 的 GSettings schema。工作区准备后，或装配时传入 `releasectl.py stage --with-orca`，普通的私有 X11 会话会在 **System Settings → Accessibility** 提供 **Screen Reader**。读屏初始关闭，启动参数 `--with-orca` 可直接启用。

将 Debian 原版解包目录交给 `--orca-runtime` 或 `--with-orca-runtime`，Luma 直接从该目录启动 Orca 和 Speech Dispatcher。原版 Orca 遵循同一 Linux 用户单实例限制。

Orca 50 使用 GSettings。运行时目录须提供 Orca schema 和编译后的 `gschemas.compiled`。Luma 为 Orca 指定该运行时的 schema，并使用当前桌面 profile 内的独立 keyfile 和数据目录。Orca 50 与 Speech Dispatcher 0.12.0 的工作区验收覆盖设置开关、播报和普通退出。[Orca 50 验收](../../docs/verification/2026-12-10-stock-orca-84a78dc.md#orca-50-的原版退出)

## 复查历史验证

准备工具接受私有解包的 Debian Orca，通过原版入口的 SHA-256 识别版本，并核对待修改模块和生成文件的摘要。输出通过符号链接复用语音依赖与其他模块。原树需保留在准备时的路径。

曾启用自动兼容目录的历史封存版本会在会话临时目录生成兼容运行时，退出时回收。下列准备命令用于复查历史版本的验证记录。

| Debian 版本 | 兼容改动 |
| --- | --- |
| [`43.1-1`](https://packages.debian.org/bookworm/orca) | 跳过关闭的日志格式化和积压事件筛选中的额外名称查询，切到其他 Qt 窗口时清理旧语音，延迟到达的旧按键跳过回显，在 GLib 主循环处理 SIGTERM 与启动焦点扫描，退出时由 AT-SPI 注册表回收此进程的旧式按键监听 |
| `48.1-1+deb13u2~bpo12+1` | 在 GLib 主循环处理 SIGTERM。焦点进入其他 Qt 顶层窗口时，先取消先前排队的语音，再提交新窗口描述 |

两种版本的兼容入口都允许同一 Linux 用户在不同 Luma 桌面各启用一个读屏实例。每个读屏进程持有本桌面运行目录内的锁。普通启动仍使用 Orca 的用户级单实例行为。

```bash
source scripts/env.sh
base="$PWD/.local/verification-tools/orca-43.1/runtime"
compat="$PWD/.local/verification-tools/orca-43.1-compat-v7/runtime"
python -B scripts/prepare-orca-runtime.py --base "$base" --output "$compat"

GSETTINGS_SCHEMA_DIR="$compat/usr/share/glib-2.0/schemas" \
  python -B scripts/verify-files-initial-layout.py --compact-primary \
  --places-orca-runtime "$compat" --orca-from-start --orca-pulse \
  --installed-bundle .local/releases candidate-8462c5a
```

认证 RFB 验证加 `--remote-input`。比较原版时把 `--places-orca-runtime` 改为 `"$base"`，并使用原版的 GSettings 路径。工具会复用校验通过的目录。升级时使用新的输出目录，旧版或已编辑的模块会被拒绝。桌面会话可通过 `--orca-runtime "$compat"` 登记生成的运行时。[焦点播报验证](../../docs/verification/2026-12-03-m1-orca-focus-speech.md) · [会话退出顺序验证](../../docs/verification/2026-12-03-m1-orca-shutdown-order.md)

复验 48.1 的普通会话退出时，从系统设置启用读屏。验证会分别通过原生和认证 RFB 操作 Files，并在语音服务仍运行时结束会话。

```bash
source scripts/env.sh
base="$PWD/.local/verification-tools/orca-48.1/runtime"
compat="$PWD/.local/verification-tools/orca-48.1-compat-v2/runtime"
python -B scripts/prepare-orca-runtime.py --base "$base" --output "$compat"
python -B scripts/verify-orca-session.py "$compat" .local/verification/orca-48.1-stop \
  --settings --require-clean-stop --installed-bundle .local/releases candidate-8462c5a
```
