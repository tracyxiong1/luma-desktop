# Orca 43.1 兼容验证运行时

准备工具以私有解包的 Debian Orca `43.1-1` 运行时为输入。它校验原版入口和待修改模块的 SHA-256，并校验生成文件。兼容运行时跳过关闭的日志格式化，在 Qt 焦点变化需要打断时先清理旧语音，并在 GLib 主循环中处理结束信号。输出通过符号链接复用原版的语音依赖与其他模块。原树需保留在准备时的路径。[Debian 源包与许可](https://packages.debian.org/bookworm/orca)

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
