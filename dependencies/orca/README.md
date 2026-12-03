# Orca 43.1 兼容验证运行时

准备工具以私有解包的 Debian Orca `43.1-1` 运行时为输入。它校验原版入口、`event_manager.py` 和 `input_event.py` 的 SHA-256，生成跳过未启用的事件及按键日志格式化的版本，并校验生成的模块。输出通过符号链接复用原版的语音依赖与其他模块。原树需保留在准备时的路径。[Debian 源包与许可](https://packages.debian.org/bookworm/orca)

```bash
source scripts/env.sh
base="$PWD/.local/verification-tools/orca-43.1/runtime"
compat="$PWD/.local/verification-tools/orca-43.1-compat-v3/runtime"
python -B scripts/prepare-orca-runtime.py --base "$base" --output "$compat"

GSETTINGS_SCHEMA_DIR="$compat/usr/share/glib-2.0/schemas" \
  python -B scripts/verify-files-initial-layout.py --compact-primary \
  --places-orca-runtime "$compat" --orca-from-start \
  --installed-bundle .local/releases candidate-28b8d89
```

认证 RFB 验证加 `--remote-input`。比较原版时把 `--places-orca-runtime` 改为 `"$base"`，并使用原版的 GSettings 路径。工具会复用校验通过的目录。升级时使用新的输出目录，旧版或已编辑的模块会被拒绝。桌面会话可通过 `--orca-runtime "$compat"` 登记生成的运行时。[按键日志验证](../../docs/verification/2026-12-03-m1-orca-disabled-key-logs.md) · [对象事件验证](../../docs/verification/2026-12-03-m1-orca-object-dispatch.md)
