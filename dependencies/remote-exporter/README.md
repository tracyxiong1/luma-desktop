# 受控 exporter：固定构建与远程输入终止边界

2026-12-05，第九个锁定补丁为私有 Unix RFB 会话增加连续更新试验。以 `LUMA_RFB_CONTINUOUS_UPDATES=1` 启动隔离会话时，导出器协商连续更新并保留显式完整刷新。默认会话使用逐帧请求。构建核验同时纳入新增客户端状态所在的 `x11vnc.h`。[协议、浏览器及链路验证](../../docs/verification/2026-12-05-m4-rfb-continuous-updates.md)

2026-12-05，支持连续更新的浏览器会话可以从工具栏切换模式。浏览器收到停止确认后再恢复逐帧请求，页面内重连保留模式选择。[浏览器模式切换](../../docs/verification/2026-12-05-m4-continuous-viewer-control.md)

2026-12-03，第八个锁定补丁让固定 XKB 键表在连接退役时清除标准 Caps Lock 和 Num Lock。导出器先释放已按住的键鼠，再通过当前 X 连接清除标准锁定位，最后核对键表、完整 XKB 状态和终止顺序。其他持久锁定、锁存和分组状态仍阻止终止确认。[独立和浏览器验证](../../docs/verification/2026-12-03-m1-remote-lock-state-reconnect.md)

2026-11-30，第七个锁定补丁把鼠标按钮状态变化纳入导出器的近期输入调度。按钮状态变化后的 250 ms 内沿用交互轮询与发送策略，运行核验增加 `screen.c`。更新到此来源锁后，工作区需重新构建并选择导出器。[点击延迟对照](../../docs/verification/2026-11-06-m0-latency.md#鼠标点击后的画面发送)

2026-11-24，第六个锁定补丁修复带修饰键的功能键。现有 XKB 状态已对应请求的功能键时，导出器保留该状态。独立 X11 对照复现了旧版 Shift+F3 中的多余 Shift 释放和补按。新版验证包括左右 Shift、多个并行功能键、Ctrl+Shift+F5 和断开回收。[功能键修饰验证](../../docs/verification/2026-11-24-m1-rfb-function-key-modifiers.md)

2026-11-22，第五个锁定补丁把滚轮转发扩展到 RFB 按钮 6 和 7。新构建的运行核验也包含控制按钮上限的 `params.h`。同日将导出器编译级别从 `-O0` 调整为 `-O2`，保留调试信息和帧指针。[性能对照](../../docs/verification/2026-11-22-m0-rfb-delivery-timing.md)

在新目录构建后，用 `python3 scripts/remote_exporter.py --activate-build .local/remote-exporter-optimized` 选择它。默认启动先解析 `.local/remote-exporter-current`，未选择时检查 `.local/remote-exporter`。选择影响后续会话。使用 `--remote-exporter-build` 可显式指定同样满足当前来源锁的构建。旧 `-O0` 构建对应此前的来源锁，更新检出后需重新构建。

2026-11-16 的第四个补丁保留显式 Shift+Tab。该构建的独立 modifier 23 项、集成 13 项及真实 Shift+Tab 输入已验证。[窗口状态与逆向导航](../../docs/verification/2026-11-16-m1-window-menu-state.md)

以下三补丁 ELF、默认原目录与原型结果是 2026-11-06 历史记录。

此目录把 `.local/remote-fence-prototype/` 与 `.local/remote-modifier-prototype/` 的冻结实验整理为可重新下载、校验、构建和验证的入口。2026-11-06 的产品集成已将三个固定补丁接入 `--with-remote` 启动路径，默认构建目录为 `.local/remote-exporter`。当前默认 ELF SHA256 为 `fa8f34e680d3ccd0b32a9a1e410d59589472a67d35ba8cb613c18284fdecbb31`，`build.json` SHA256 为 `0391b4b833c1a7f237f516df71fb249c287104258337c33840f9ba7063f4afd4`；启动器核验锁定输入、实际 ELF、加载的 VNC 库和进程身份，不仅依赖目录名。可用 `--remote-exporter-build PATH` 明确选择另一份通过相同核验的构建。

当前产品由真实父进程持久监督核心输入源，gateway 持有独立的 owner 控制连接。正常退役先停止旧 pump、取得核心隔离 ACK，再关闭旧 RFB；exporter 清理队列和输入后，从同一 X Display 发终止标记。核心消费完整标记、返回精确匹配的终止计数和旧 lease 身份后，才允许授予新 lease。gateway 单独重启保留 exporter、source 和 RFB socket；exporter 故障或监督连接丢失使该核心生命周期内的远程输入永久关闭，保留核心与应用，不自动替换 source。实际集成范围和运行来源见[远程输入集成验证](../../docs/verification/2026-11-06-m1-remote-input-integration.md)。

以下命令用于新建和独立验证构建；它们自身不运行完整产品链路。

```sh
# 已有 remote bootstrap 的三个 Debian 包和解包 ELF 是只读前置条件。
scripts/bootstrap-remote-exporter.sh --output-dir .local/remote-exporter
python3 -B scripts/verify-remote-exporter.py --build-dir .local/remote-exporter
python3 -B dependencies/remote-exporter/verify_modifiers.py --build-dir .local/remote-exporter
```

输出目录必须位于本仓库 `.local` 下且不存在。脚本不覆盖旧构建，失败会保留下载、日志和 `build.json`；重试须选择新目录。第一个验证入口默认验证五项：正常断开、LibVNCServer 延迟指针、x11vnc 延迟指针、客户端伪造终止键、并发第二 client。可用 `--cases` 额外选择 `baseline`、`truncated-1` 至 `truncated-7`；这些额外场景是否已运行，以各次 `result.json` 为准。第二个入口验证 24 项受限 modifier 场景；可用 `--cases auto:function-keys` 单测功能键。两个入口都先核对构建 manifest、锁定输入、源码和 ELF，并在结束时检查源码未变。

## 来源与构建边界

`source.json` 锁定 Debian x11vnc `0.9.16-9` 与 LibVNCServer `0.9.14+dfsg-1+deb12u2` 的六个源码归档，以及十三个开发包的 HTTPS URL、字节数和 SHA256。每个归档先校验再解包。`dpkg-source` 应用发行包的补丁后，再按来源锁的顺序应用本目录的补丁。

构建前同时验证 `.local/remote-debs/` 的三个现有运行包、包内 ELF 和 `.local/remote/` 实际 ELF。LibVNCServer/Client **使用锁定的 Debian 动态库，不在此重编译**；下载其源码仅用于核对实际版本和实现。最终 `ldd` 必须解析到输出目录内的两份锁定 VNC 库，真实验证再核对 `/proc/<pid>/exe` 与 `/proc/<pid>/maps`。原发行版 x11vnc ELF 只作来源对照，新 exporter 位于新输出目录的 `bin/x11vnc`。

编译使用 `-O2 -g -fno-omit-frame-pointer`、`--without-avahi`。输出包含 configure 日志、`config.h` 摘要、工具版本及摘要、主机链接库与 pkg-config 文件摘要。开发包不安装到系统，也不借用旧原型或 Qt 构建的头文件。GCC、libc/OpenSSL 等开发环境及非 VNC 的运行库仍由主机提供；可选库缺失会记录，由 configure 选择功能，最终未解析的 ELF 依赖会使构建失败。独立头文件目录中的 `usr/share/pkgconfig` 不加入搜索路径，与原型保持相同的 XI2 探测范围；实际配置仍以该次 `config.h` 为准。

本入口是固定来源、保留构建证据的复现工具，**不是完整 hermetic 构建，不宣称 Debian 位复现，也未验证 `.dsc` 的 OpenPGP 签名**。当前 SHA256 锁不能替代签名验证。

## 三个本地补丁

- `0001-private-terminal-fence-prototype.patch`：原型终止钩子、两层延迟指针清理、保留键防伪与单 owner 守卫。其 SHA256 与冻结 `prototype.patch` 相同。
- `0002-initialize-unix-peer-address-length.patch`：初始化 Unix `accept` 的地址长度，修复冻结原型 O0 构建实际遇到的握手失败。它不等同于已发布的 x11vnc 自动测速阻塞问题。
- `0003-modifier-owner-reset.patch`：冻结 v5 候选的原字节副本，SHA256 `f75f1433c32d8b77f2d2bc7f1c571de5e959d83737fbd46aefc5fa830c56201a`，9,938 字节；复位普通 modifier、XKB key-up 与 duplicate/skip/repeat 输入历史，并为新路径增加显式启用和状态守卫。

补丁仅在 `LUMA_FENCE_PROTO=1` 时启用终止协议；产品远程启动器显式设置此变量及 `LUMA_FENCE_MODIFIERS=1`。共同前提是非线程、单 client、私有 X11 输入写者、F23 实际映射为 keycode 201；线程、multipointer、inetd、额外输入管线、SSL/stunnel、抓取输入等当前未覆盖组合被拒绝。产品与验证使用 `-noremote`、关闭选区/XRecord/wireframe/scroll-copyrect/XDamage，并通过 `-speeds 0,100000,1` 避免自动测速；该值只是提示参数。`LUMA_FENCE_LIB_DEFER` / `LUMA_FENCE_HOLD_POINTER` 延迟环境变量是显式故障注入，产品启动器会清除继承的这些变量。

独立 exporter 验证的范围是：旧 client 的结束钩子先丢弃两层延迟指针，使用同一个 `Display *` 释放输入，再发出独占 F23 终止键；原始 X11 观察者消费到相应顺序。观察者的 `seq` 是接收顺序，X event `serial` **不是 exporter 或租约身份**。350 ms 无后续事件只是该次有限观察。

原型阶段的计数只在 exporter 日志中，client 指针只代表进程内 owner；当时尚无核心 ACK、source 身份或 gateway 授予门禁。独立运行 exporter 时，第二个顺序 client 仍可在标记已发出、核心尚未消费时连接，额外 X11 写者也能伪造同一键。当前产品通过 supervised core、持久 gateway owner 和精确 terminal 检查补上授予门控；独立构建及其原始 X11 测试仍不能单独证明跨租约隔离。F24 继续承担健康连接取消，不承担终止计数。

## 2026-11-06 前两补丁的历史实测

干净构建 `.local/remote-exporter-build-20261106-optin3/` 成功，ELF SHA256 为 `e8a9aaf31f3f5b32b2f138122fe0a35c917c37c59adf5445e2413103e25e0c20`。实际配置保留 XKEYBOARD，未编译 Avahi/XI2。`build.json` 的输入摘要结束时一致；已有输出目录拒绝覆盖检查也通过。

原始结果位于 `.local/verification/remote-exporter-20261106-140059-4097669/` 和 `remote-exporter-20261106-140235-4104321/`，均为五项全过。第二轮仅增加“已按下的 button 1 必须在终止标记前释放”的验证断言，使用同一个构建；没有产品或补丁变更。最终轮使用独立 `:350`，实际 ELF 与两份 VNC 动态库符合锁定摘要；LibVNCServer 延迟指针清理 1 项，x11vnc 队列清理 3 项。第二 client 收到 RFB banner 后 EOF，未产生终止标记；原 owner 关闭才产生标记。每个场景均核实自己启动的三个 PID、Unix socket、X display socket/lock 已清理，源码摘要前后一致。

前序 `.local/remote-exporter-build-20261106-optin1/` 和 `optin2/` 失败记录仍保留：分别是新构建入口过度要求可选 libXss 动态库，以及 pkg-config 搜索路径误屏蔽主机 OpenSSL。它们都发生在实际 exporter 构建前，已修正准备逻辑，并以新的独立输出目录重建。原 `.local/remote-fence-prototype/` 的失败/通过记录保持不变，不把旧原型的额外八项归到本轮新 ELF。

前两补丁的历史证据索引为本目录 `verification.json`；其中分别记录所有构建尝试、两轮原始验证、来源摘要、实际加载库与 cleanup。

## 原始受限 modifier 路径与拒绝边界

原有 `-nomodtweak` 路径保持可用。使用 modifier tweak 时必须另外设置 `LUMA_FENCE_MODIFIERS=1`，关闭动态 `add_keysyms`、remap、sloppy keys 和额外输入管线，并保持固定键盘配置。新增路径按下表区分：

| 路径 | 额外条件 | 验证范围 |
| --- | --- | --- |
| 自动 XKB | `-noadd_keysyms`，实际日志确认 `xkb=1` | 私有 Xvfb、`us(altgr-intl)`；不是任意系统映射 |
| 普通 `-noxkb` | 另设上游已有的 `MODTWEAK_LOWEST=1` | 同一固定映射；不等同于默认 `-noxkb` |
| `-nomodtweak` | 保留原配置约束 | 原五项回归 |

owner 结束时，补丁在任何既有 disconnect 清理之前，用同一个 X Display 同步并记录持久的 modifier/group latch 或 lock。随后丢弃延迟指针、清空普通 `mod_state`、XKB `Kc_last_down`/`Ks_last_down`/`score_hint` 和 duplicate/skip/repeat 历史，再释放实际输入。映射缓存保留。

前三个补丁的终止标记要求入口没有不支持的 latch/lock，且释放后物理按键、按钮、全部 XKB modifier/group 字段均归零。按住 Mode_switch 形成的暂态 `base_group` 可以在释放时消除。曾经所有持久 latch/lock 都使后续 client 被拒绝。第八个补丁为标准 Caps Lock 和 Num Lock 增加清理，仍要求释放后完整状态归零。

固定映射检查只比较 keysyms 与 modifier mapping，不覆盖完整 XKB action/type 描述。产品私有 Xvfb 固定为 `us(altgr-intl)`，启动前确认 F23/keycode 201 与 F24/keycode 202；禁止额外 X11 输入写者及配置变更仍是运行前提，未实现多写者身份隔离。此处的原始 X11 验证未运行 Luma 核心、Qt、IME 或浏览器；产品集成的证据单独记录。

不支持的 lock/latch、持久 group 或映射变化触发拒绝继续使用。产品不会自动重建这类 source。终止 ACK 仅覆盖受控宿主输入边界。Shell 迟到 IPC 的跨 lease 归属、IME 完成 fresh grab 后仍可能到达的异步事件尚未完整解决。

## 冻结 modifier 原型的历史证据

`.local/remote-modifier-prototype/result.json` 保留九轮运行和四轮失败。最终 `runs/20261106-144027-56761/result.json` 为 29/29，其中 23 项使用候选 fixed ELF；另两项 repeat/skip 使用额外 `-DMAX_KEYREPEAT` 编译变体，四项预期坏行为使用省略复位调用的 negative ELF。后六项不能归到新的独立构建。

历史失败与处理依据全部保留：普通 `-noxkb` 未设置 LOWEST 时实际输出 `aa112`，因此保留 `MODTWEAK_LOWEST=1` 前置条件；x11vnc 首个指针事件直接发送，队列夹具先等待这个事件，再验证三项延迟；清理会消耗 latch，因此将不支持状态快照前移到 `client_gone` 入口；过度限制所有 `base_group` 会误拒绝 Mode_switch 暂态，v5 改为入口拒绝持久 latch/lock、出口仍严格要求全部归零。

负对照实际复现旧 Shift/Mode_switch 在新 client 输入后重新按下，以及相同首末键丢失首个 `a`。这些是修复必要性的历史对照，不是随后新 ELF 的结果。该轮三补丁构建与实测另见 `modifier-verification.json`，原 `verification.json` 和全部 `.local` 原型证据不改写。

## 三补丁独立构建的实测

2026-11-06 的 `.local/remote-exporter-build-20261106-modifiers1/` 从新目录重新下载、校验并构建成功，ELF SHA256 为 `c512a37e3899c2fecbe0f61eb42b7d7854ed43d069fce819ee30df571d4968f7`，构建 manifest 为 `75a943efb4deb6c2dc7df630175c365c72fcb64c0f29eee6c55579822c2a4c02`。三个受 v5 修改的实际源码与冻结原型摘要逐项相同；新 ELF 单独记录，未声称与旧构建字节相同。

同一新 ELF 的原 `nomodtweak` 五项全过（`.local/verification/remote-exporter-20261106-145216-93965/`）。modifier 23 项全过（`.local/verification/remote-exporter-modifiers-20261106-145236-95285/`）：16 项覆盖两条路径的 Shift/Mode_switch/ISO_Level3_Shift、相同首末键、XKB key-up history、F23 防伪及两层指针队列；7 项验证 lock/latch/group/映射变化、缺 opt-in、动态键位添加或缺 LOWEST 时拒绝继续使用。两条路径在新 client 中均实际观察到 `aA1!@`，且物理键与完整 XKB 状态中性。

全部 28 项均在独立 `:350` 上运行，实际 `/proc/exe` 和 VNC 动态库符合本轮锁定摘要，源文件结束时一致，自己启动的进程、私有 Unix socket、X display socket/lock 全部清理。350 ms 无后续事件只作为有限观察；该轮没有新增故障或失败，也没有运行额外编译分支或截断 KeyEvent 场景。后者的旧原型证据继续归属旧 ELF。该历史构建验证发生于核心 ACK、source 身份和 gateway 授予门禁集成之前。

## 默认产品构建的独立复核

随后新建的 `.local/remote-exporter/` 使用同一锁定输入，生成本文开头的 `fa8f34e6…` ELF。该产物自身的原五项与 modifier 23 项分别通过，原始记录为 `.local/verification/remote-exporter-20261106-153528-205674/` 和 `.local/verification/remote-exporter-modifiers-20261106-153528-205673/`。两轮使用独立 Xvfb，实际 ELF、加载库、源码前后一致及清理均通过，参考会话未变；没有把 `modifiers1` 或其他旧 ELF 的结果移记到默认构建。产品链路的进一步验证与剩余边界见[集成验证记录](../../docs/verification/2026-11-06-m1-remote-input-integration.md)。
