# 文件预览运行时

GIF 和 WebP 按需播放使用 `python-requirements.txt` 锁定的 Pillow。基础引导脚本安装该依赖，远程测试复用同一版本。

Files 使用 pypdfium2 5.15.2 和其 wheel 内的 PDFium 159.0.8149.0@sourcebuild-toolchained，在独立只读预览进程渲染 PDF。当前项目锁定的 Qt Essentials 不包含 QtPdf；该运行时独立于 Qt 和主 Python 环境。

启动器正文搜索也使用该锁定运行时。独立解析进程从标准输入接收有限大小的 PDF，读取文本层并返回 UTF-8。解析路径使用 `PdfTextPage.get_text_bounded()` 提取 Unicode 字符。[pypdfium2 文本 API](https://pypdfium2.readthedocs.io/en/stable/python_api.html)

## 准备与校验

```bash
python3 scripts/bootstrap-preview.py
python3 scripts/bootstrap-preview.py --check
```

默认 bootstrap 准备运行时，默认 build 校验已准备的文件。`source.json` 锁定 Linux x86_64 wheel URL、SHA-256 与 90 个解包文件的摘要。下载包先校验，再解包到临时目录并逐文件检查，最后发布到 `.local/preview-runtimes/<wheel-sha256>/`。文件只读保留；后续内容改变会被拒绝，不自动覆盖。每次 PDF 预览在加载前核对这些文件，动态库按包内相对路径加载。安装不使用 pip，不替换主 venv 或系统 PDF 库。

## 来源与许可

- [PyPI 发行信息](https://pypi.org/project/pypdfium2/5.15.2/)
- [pypdfium2 API 文档](https://pypdfium2.readthedocs.io/en/stable/python_api.html)
- [pypdfium2 项目与许可证](https://github.com/pypdfium2-team/pypdfium2)

wheel 原有许可证和第三方声明完整保留在锁定运行时内，包括 pypdfium2 包许可与 PDFium 许可。分发打包时须保留这些文件。具体名称和摘要见 `source.json`；仓库不提交二进制 wheel。

当前核验的 PDFium 功能 flags 为空；渲染不启用表单绘制。每次仅打开当前文档、渲染选定页，关闭 bitmap/page/document 后退出进程。限制与生命周期说明见 [Files](../../files/README.md)。进程隔离不构成针对恶意文档的系统沙箱，安全更新、完整格式和长期成本仍需持续维护。
