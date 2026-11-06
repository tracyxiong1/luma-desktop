# 受控 exporter：显式启用的原型构建

此目录把 `.local/remote-fence-prototype/` 的冻结实验整理为可重新下载、校验、构建和验证的入口。它**没有接入产品 launcher**，也没有完成跨租约输入隔离或 W09 断链验收。

```sh
# 已有 remote bootstrap 的三个 Debian 包和解包 ELF 是只读前置条件。
scripts/bootstrap-remote-exporter.sh --output-dir .local/remote-exporter
python3 -B scripts/verify-remote-exporter.py --build-dir .local/remote-exporter
```

输出目录必须位于本仓库 `.local` 下且不存在。脚本不覆盖旧构建，失败会保留下载、日志和 `build.json`；重试须选择新目录。默认验证五项：正常断开、LibVNCServer 延迟指针、x11vnc 延迟指针、客户端伪造终止键、并发第二 client。可用 `--cases` 额外选择 `baseline`、`truncated-1` 至 `truncated-7`；这些额外场景是否已运行，以各次 `result.json` 为准。

## 来源与构建边界

`source.json` 锁定 Debian x11vnc `0.9.16-9` 与 LibVNCServer `0.9.14+dfsg-1+deb12u2` 的六个源码归档，以及十三个开发包的 HTTPS URL、字节数和 SHA256。每个归档先校验再解包；`dpkg-source` 应用发行包的补丁之后，才应用本目录两个已锁定补丁。

构建前同时验证 `.local/remote-debs/` 的三个现有运行包、包内 ELF 和 `.local/remote/` 实际 ELF。LibVNCServer/Client **使用锁定的 Debian 动态库，不在此重编译**；下载其源码仅用于核对实际版本和实现。最终 `ldd` 必须解析到输出目录内的两份锁定 VNC 库，真实验证再核对 `/proc/<pid>/exe` 与 `/proc/<pid>/maps`。原发行版 x11vnc ELF 只作来源对照，新 exporter 位于新输出目录的 `bin/x11vnc`。

编译使用 `-O0 -g -fno-omit-frame-pointer`、`--without-avahi`。输出包含 configure 日志、`config.h` 摘要、工具版本及摘要、主机链接库与 pkg-config 文件摘要。开发包不安装到系统，也不借用旧原型或 Qt 构建的头文件。GCC、libc/OpenSSL 等开发环境及非 VNC 的运行库仍由主机提供；可选库缺失会记录，由 configure 选择功能，最终未解析的 ELF 依赖会使构建失败。独立头文件目录中的 `usr/share/pkgconfig` 不加入搜索路径，与原型保持相同的 XI2 探测范围；实际配置仍以该次 `config.h` 为准。

本入口是固定来源、保留构建证据的复现工具，**不是完整 hermetic 构建，不宣称 Debian 位复现，也未验证 `.dsc` 的 OpenPGP 签名**。当前 SHA256 锁不能替代签名验证。

## 两个本地补丁

- `0001-private-terminal-fence-prototype.patch`：原型终止钩子、两层延迟指针清理、保留键防伪与单 owner 守卫。其 SHA256 与冻结 `prototype.patch` 相同。
- `0002-initialize-unix-peer-address-length.patch`：初始化 Unix `accept` 的地址长度，修复冻结原型 O0 构建实际遇到的握手失败。它不等同于已发布的 x11vnc 自动测速阻塞问题。

补丁仅在 `LUMA_FENCE_PROTO=1` 时启用原型协议。运行要求 `-nomodtweak`、非线程、单 client、私有 X11 输入写者、F23 实际映射为 keycode 201；线程、multipointer、inetd、额外输入管线、SSL/stunnel、抓取输入等当前未覆盖组合被拒绝。验证另使用 `-noremote`、关闭选区/XRecord/wireframe/scroll-copyrect/XDamage，并通过 `-speeds 0,100000,1` 避免自动测速；该值只是提示参数。两项 `LUMA_FENCE_*` 延迟环境变量是显式故障注入，不是产品默认行为。

当前能验证的范围是：旧 client 的结束钩子先丢弃两层延迟指针，使用同一个 `Display *` 释放输入，再发出独占 F23 终止键；原始 X11 观察者消费到相应顺序。观察者的 `seq` 是接收顺序，X event `serial` **不是 exporter 或租约身份**。350 ms 无后续事件只是该次有限观察。

原型计数只在 exporter 日志中，client 指针只代表进程内 owner；还没有核心 ACK、exporter epoch 或 gateway 授予门禁。第二个顺序 client 可以在标记已发出、核心尚未消费时连接。额外 X11 写者也能伪造同一键。因此此构建不能单独证明旧输入不会进入新租约，更不能替代产品中已有的 F24 健康连接取消范围。

## 2026-11-06 构建与实测

干净构建 `.local/remote-exporter-build-20261106-optin3/` 成功，ELF SHA256 为 `e8a9aaf31f3f5b32b2f138122fe0a35c917c37c59adf5445e2413103e25e0c20`。实际配置保留 XKEYBOARD，未编译 Avahi/XI2。`build.json` 的输入摘要结束时一致；已有输出目录拒绝覆盖检查也通过。

原始结果位于 `.local/verification/remote-exporter-20261106-140059-4097669/` 和 `remote-exporter-20261106-140235-4104321/`，均为五项全过。第二轮仅增加“已按下的 button 1 必须在终止标记前释放”的验证断言，使用同一个构建；没有产品或补丁变更。最终轮使用独立 `:350`，实际 ELF 与两份 VNC 动态库符合锁定摘要；LibVNCServer 延迟指针清理 1 项，x11vnc 队列清理 3 项。第二 client 收到 RFB banner 后 EOF，未产生终止标记；原 owner 关闭才产生标记。每个场景均核实自己启动的三个 PID、Unix socket、X display socket/lock 已清理，源码摘要前后一致。

前序 `.local/remote-exporter-build-20261106-optin1/` 和 `optin2/` 失败记录仍保留：分别是新构建入口过度要求可选 libXss 动态库，以及 pkg-config 搜索路径误屏蔽主机 OpenSSL。它们都发生在实际 exporter 构建前，已修正准备逻辑，并以新的独立输出目录重建。原 `.local/remote-fence-prototype/` 的失败/通过记录保持不变，不把旧原型的额外八项归到本轮新 ELF。

可提交的紧凑证据索引为本目录 `verification.json`；其中分别记录所有构建尝试、两轮原始验证、来源摘要、实际加载库与 cleanup。

## 默认 modifier tweak 的下一切片

只读结论：可以拆为一个受限的后续原型切片，但当前不能放开 `use_modifier_tweak` 守卫。源码 `options.c` 默认启用 modifier tweak；`keyboard.c::switch_to_xkb_if_better()` 还会按映射自动选择 XKB 路径，不能把默认路径假定为普通 Latin-1 分支。

普通分支 `keyboard.c:2371` 的 `mod_state` 跟踪 Shift/Mode_switch；`track_mod_state()` 的十三修饰键数组与它相互独立。现有终止钩子只重置后者和 `keycode_state`。因此只释放 X server 上的键仍可能留下普通分支的旧 `mod_state`，新 client 输入字符时可能依据旧状态重新合成修饰键。XKB 分支 `xkb_tweak_keyboard()` 另有 `Kc_last_down`、`Ks_last_down`、`klast` 的 key-up 匹配历史；`keyboard()` 还有 duplicate/skip/repeat 历史。这些都需明确复位，不能假定 `clear_keys()` 已处理。

一个可直接转为负例的源码推断是：普通分支先收到 Shift-down，再由终止钩子直接释放；下个 client 的小写 `a` 会进入 `tweak_mod(..., False)` 的恢复分支，若旧 `mod_state` 未清零，它会重新按下 Shift。这是只读推断，本轮没有解除守卫或把它称为已复现结果。

两条 modifier 路径中的合成修饰键、实际键和恢复请求都同步调用同一个 `dpy` 包装器。保留当前单线程与无额外写者前提，后续可把会话状态复位放在 client 结束钩子、释放之前；先审计所有持续状态，再开放固定 Xvfb 映射下的普通与自动 XKB 两条路径。映射缓存和输入历史需要区分：前者只有映射改变才重建，后者必须随 owner 结束清空。锁定键状态、键位动态添加及映射变化仍需单独定义，不应以 `XQueryKeymap` 全零冒充 XKB latch/lock/group 已归零。

最小真实验证应包含：Shift/AltGr 按住断开、新 client 输入大小写/符号且不复活旧修饰键；XKB 多候选 keycode 的 key-up 匹配；相同按键作为两个 client 的首末事件；截断输入、两层延迟指针与 F23 伪造；自动 XKB 与明确 `-noxkb` 的对照。失败保持当前守卫。此后仍需另做核心计数 ACK 和新租约门禁，本切片不越过这些前置条件。
