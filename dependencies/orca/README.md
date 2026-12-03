# Orca 兼容验证运行时

准备工具接受私有解包的 Debian Orca，通过原版入口的 SHA-256 识别版本，并核对待修改模块和生成文件的摘要。输出通过符号链接复用语音依赖与其他模块。原树需保留在准备时的路径。

| Debian 版本 | 兼容改动 |
| --- | --- |
| [`43.1-1`](https://packages.debian.org/bookworm/orca) | 跳过关闭的日志格式化，Qt 焦点变化需要打断时先清理旧语音，在 GLib 主循环处理 SIGTERM |
| `48.1-1+deb13u2~bpo12+1` | 在 GLib 主循环处理 SIGTERM |

```bash
source scripts/env.sh
base="$PWD/.local/verification-tools/orca-43.1/runtime"
compat="$PWD/.local/verification-tools/orca-43.1-compat-v4/runtime"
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
compat="$PWD/.local/verification-tools/orca-48.1-compat/runtime"
python -B scripts/prepare-orca-runtime.py --base "$base" --output "$compat"
python -B scripts/verify-orca-session.py "$compat" .local/verification/orca-48.1-stop \
  --settings --require-clean-stop --installed-bundle .local/releases candidate-8462c5a
```
