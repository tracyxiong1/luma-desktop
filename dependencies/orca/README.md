# Orca 43.1 兼容验证运行时

准备工具以私有解包的 Debian Orca `43.1-1` 运行时为输入。它校验原版入口和 `event_manager.py` 的 SHA-256，应用关闭日志时跳过对象格式化的补丁，并校验结果。输出沿用原版的语音依赖与其他模块，通过符号链接引用原树。原树需保留在准备时的路径。[Debian 源包与许可](https://packages.debian.org/bookworm/orca)

```bash
source scripts/env.sh
base="$PWD/.local/verification-tools/orca-43.1/runtime"
compat="$PWD/.local/verification-tools/orca-43.1-compat/runtime"
python -B scripts/prepare-orca-runtime.py --base "$base" --output "$compat"

GSETTINGS_SCHEMA_DIR="$compat/usr/share/glib-2.0/schemas" \
  python -B scripts/verify-files-initial-layout.py --compact-primary \
  --places-orca-runtime "$compat" --orca-from-start \
  --installed-bundle .local/releases candidate-2ed7172
```

认证 RFB 验证加 `--remote-input`。比较原版时把 `--places-orca-runtime` 改为 `"$base"`，并使用原版的 GSettings 路径。已有的同内容输出会复用。目标中的现存文件或不匹配的模块会使准备中止。此入口由隔离验证显式选择。[补丁范围与验证结果](../../docs/verification/2026-12-03-m1-orca-compat-runtime.md)
