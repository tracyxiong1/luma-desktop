# Luma 应用字体

字体只注册到 Luma 自有 Qt 进程，不安装到宿主字体目录，不改 fontconfig，不改变第三方应用。

| 字体 | 来源与用途 |
| --- | --- |
| Inter Variable 4.1，正体及斜体 | [官方发行](https://github.com/rsms/inter/releases/tag/v4.1)，UI 与普通编辑文本 |
| Noto Sans CJK / Mono CJK，Regular 与 Bold TTC | Debian `fonts-noto-cjk` `1:20220127+repack1-1`；中文与中英等宽混排 |
| DejaVu Sans / Sans Mono，Regular 与 Bold | Debian `fonts-dejavu-core` `2.37-6`；阿拉伯文、希伯来文及其他回退 |
| Noto Color Emoji 2D CBDT | [官方固定提交](https://github.com/googlefonts/noto-emoji/tree/e20cbc2bbec1926686be9f9bee7d1d2cfa1fea0e/2D/fonts)，彩色 emoji |

`source.json` 固定下载地址、版本或提交、完整归档及白名单成员的字节数和 SHA-256。字体保持原文件；Inter 的 LICENSE、两个 Debian 包的 copyright，以及 Noto Emoji 字体目录的 LICENSE 随 profile 保存。Emoji 根目录的代码许可证不替代字体许可证。未使用 Apple 字体。

```bash
python3 scripts/bootstrap-fonts.py
```

默认构建也执行此步骤。下载缓存位于 `.local/downloads/fonts`，完整验证后才发布到 `.local/font-builds/<lock-sha256>` 并原子选择 `.local/fonts-current`。已有 profile 会重新校验；损坏缓存或成员被拒绝，普通选择文件不会被覆盖。旧 profile 保留。首次构建需要网络和 `dpkg-deb`；字体二进制不提交 Git。

会话启动时解析选择的真实目录，并通过 `LUMA_FONT_PROFILE` 固定后续自有应用及 Shell 重启的字体来源。`Appearance` 在 QML 初始化前加载共享 UI/editor/code 三个字体角色。Qt 从再次核对哈希的字节注册字体，避免绝对文件路径注册后同名宿主 emoji 仍被选中的实际问题。Qt 的 [emoji 字体 API](https://doc.qt.io/qt-6/qfontdatabase.html#setApplicationEmojiFontFamilies)配置进程内 emoji 优先族；其他文字由角色的有序 family 列表和 Qt shaping 处理。

字体缺失或损坏时不加载未匹配字节，应用保持可读回退，诊断记录 `degraded`；此状态不计字体验证通过。每进程只初始化一次，外观切换不重新加载字体。当前仅有指定 Qt 6.11.3 样例的功能验证；新字体的 Unicode 数据版本不代表 Qt 已支持该版本全部组合、全部文字或第三方应用。内存字体注册的资源成本、多字重、完整 RTL 编辑和读屏仍需补验。
