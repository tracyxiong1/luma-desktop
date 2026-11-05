# 0001：M0 隔离工具链与原生 Qt 进程

日期：2026-11-06。状态：M0 功能验证采用，发布硬件与安装方案尚待验证。

主机缺少 Rust、Qt 和开发头文件，已有 XFCE/Xtigervnc 会话必须保留。
因此工具链、解包的开发库和 Qt wheel 全部放在项目 `.local/`，不安装系统包。

- Rust 固定 1.99.1；Smithay 固定 crate 0.7.0，完整解析由 Cargo.lock 锁定。
- 合成器起点是 Smallvil v0.7.0，保留 MIT 许可。其示例行为不等于项目验收。
- Qt Quick Shell 和输入样例用 PySide6 Essentials 6.11.3 启动。QML 由 Qt 原生渲染，
  窗口通过 Wayland SHM 缓冲交给 Smithay；Python 只承担 M0 启动/控制桥。
- 原生包采用主机配置仓库的固定版本与哈希；运行时使用主机 Mesa 22.3.6 / llvmpipe。
- Xvfb 只提供独立嵌套输出，Luma 承担 Wayland 窗口、焦点、移动、resize 和合成。

这里没有将 Python 桥的性能或 Qt wheel 支持范围当作已验收结论。后续根据 CPU、
内存与平台接口测量决定是否将桥接迁移到 C++。无 GPU 的结果仅证明软件渲染功能路径。

参考：

- https://github.com/Smithay/smithay/tree/v0.7.0/smallvil
- https://doc.qt.io/qtforpython-6/gettingstarted.html

