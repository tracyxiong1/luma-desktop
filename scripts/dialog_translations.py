"""Simplified Chinese labels for portal dialogs, screen text tools and Luma Transfer."""
from PySide6.QtCore import QTranslator


class DialogTranslator(QTranslator):
    labels = {
        'ChooseTextWindow': {
            'Available windows': '可用窗口', 'Cancel': '取消', 'Choose a Window': '选择窗口',
            'No windows are available in this workspace.': '此工作区没有可用的窗口。', 'Pick Window': '选取窗口',
            'Preview Window': '预览窗口',
            'Select a window to preview before reading its text.': '选择一个窗口进行预览，然后读取其中的文本。',
        },
        'OpenLink': {
            'Applications': '应用', 'Cancel': '取消', 'File location': '文件位置', 'Link address': '链接地址',
            'No applications available': '没有可用的应用', 'Open': '打开', 'Open File With': '文件打开方式',
            'Open Link With': '链接打开方式', 'Requested by %1': '请求方：%1',
            'Type an application name to select it. Move to Open to confirm.': '键入应用名称进行选择。移到“打开”按钮并确认。',
        },
        'PickColor': {
            '%1, %2': '%1，%2', 'Cancel': '取消',
            'Desktop snapshot. Use the arrow keys to move the selection.': '桌面快照。使用方向键移动选区。',
            'Magnified pixels': '放大的像素', 'Pick Color': '取色', 'Pick a Color': '选取颜色',
            'Select a pixel in the snapshot. Arrow keys move one pixel at a time.': '在快照中选择一个像素。按方向键每次移动一个像素。',
            'Use Color': '使用此颜色',
        },
        'ScreenshotConsent': {
            'Allow Once': '仅允许一次', 'Cancel': '取消', 'Capture': '截取', 'Choose Color': '选择颜色',
            'Choose a color from the desktop?': '要从桌面选取颜色吗？', 'Choose a desktop color?': '要选取桌面颜色吗？',
            'Choose one pixel from a snapshot of the current desktop.': '从当前桌面快照中选择一个像素。',
            'Choose what to share?': '要选择共享内容吗？', 'Color Request': '取色请求', 'Display · %1 × %2': '显示器 · %1 × %2',
            'Left display · %1 × %2': '左侧显示器 · %1 × %2', 'No windows are available to share.': '没有可共享的窗口。',
            'One image of all displays will be sent to the requesting application.': '将向请求方应用发送一张包含所有显示器的图像。',
            'Only recognized text from your selection will go to the requesting app. No image is saved.':
                '仅向请求方应用发送从选区识别的文本，不保存图像。',
            'Only the area you select will be sent to the requesting application.': '仅向请求方应用发送所选区域。',
            'Pick Color': '取色', 'Read Text': '读取文本', 'Read text from the desktop?': '要读取桌面上的文本吗？',
            'Requested by %1': '请求方：%1', 'Right display · %1 × %2': '右侧显示器 · %1 × %2',
            'Screen Sharing Request': '屏幕共享请求', 'Screen Text Request': '屏幕文本请求', 'Screenshot Request': '截屏请求',
            'Select Region': '选择区域', 'Select a source': '选择来源', 'Share': '共享', 'Share Display': '共享显示器',
            'Share Window': '共享窗口', 'Share a screenshot of the desktop?': '要共享桌面截屏吗？',
            'Share a screenshot?': '要共享截屏吗？', 'Share this display?': '要共享此显示器吗？', 'Sharing': '正在共享',
            'Source to share': '共享来源',
            'The requesting application can see the selected source until the share ends.': '请求方应用可以查看所选内容，直到共享结束。',
            'What would you like to share?': '要共享什么内容？', 'Window · %1 · %2': '窗口 · %1 · %2',
        },
        'SelectRegion': {
            '%1, %2 · %3 × %4': '%1，%2 · %3 × %4', 'All displays': '所有显示器', 'Cancel': '取消', 'Capture': '截取',
            'Capture area': '截取区域', 'Custom area': '自定义区域', 'Display %1': '显示器 %1',
            'Drag to select an area. Use arrow keys to move it or Shift + arrow keys to resize.':
                '拖动以选择区域。按方向键移动选区，按 Shift + 方向键调整大小。', 'Entire Window': '整个窗口', 'Preview Window Text': '预览窗口文本',
            'Read Text': '读取文本',
            'Read this window, or drag to select a smaller area within it.': '读取整个窗口，或在窗口内拖动以选择较小的区域。',
            'Screen Text': '屏幕文本', 'Screenshot': '截屏', 'Screenshot preview': '截屏预览', 'Select All': '全选',
            'Select Screen Text Area': '选择屏幕文本区域', 'Select Screenshot Area': '选择截屏区域', 'Window Text': '窗口文本',
        },
        'ContextAssistant': {
            'Add File…': '添加文件…', 'Add Pasted Text': '添加粘贴的文本', 'Add Screen…': '添加屏幕…', 'Add Source': '添加来源',
            'Add Source…': '添加来源…', 'Add Window…': '添加窗口…',
            'Add a source to find matching passages offline.': '添加来源后即可离线查找匹配的段落。',
            'Ask a question or enter keywords': '提问或输入关键词', 'Assistant': '助手', 'Cancel': '取消',
            'Choose a Context File': '选择上下文文件', 'Context Assistant': '上下文助手', 'Find': '查找', 'Find Passages': '查找段落',
            'Find in your sources': '在来源中查找', 'Include': '包含', 'Include %1': '包含“%1”',
            'Passage from %1': '来自“%1”的段落', 'Paste Text…': '粘贴文本…', 'Paste or type the source text': '粘贴或输入来源文本',
            'Plan': '计划', 'Question': '问题', 'Remove': '移除', 'Remove %1': '移除“%1”', 'Search': '搜索',
            'Send Plan': '发送计划', 'Send plan to Launcher': '将计划发送到启动器', 'Source text': '来源文本', 'Sources': '来源',
            'Text files (*.txt *.md)': '文本文件 (*.txt *.md)',
            'Choose a .txt or .md file.': '请选择 .txt 或 .md 文件。',
            'Could not read the selected UTF-8 file of up to 64 KiB.': '无法读取所选文件。请选择不超过 64 KiB 的 UTF-8 文件。',
            'Could not send the plan draft to Launcher.': '无法将计划草稿发送到启动器。',
            'Draft sent. Open Launcher and choose Review assistant draft.': '已发送草稿。请打开启动器并选择“检查助手草稿”。',
            'Enter a question of up to 240 characters.': '请输入不超过 240 个字符的问题。',
            'Include a source before asking a question.': '提问前请先添加来源。', 'Live capture': '实时截取',
            'Local file': '本地文件', 'No matching passages in the included sources.': '所选来源中没有匹配的段落。',
            'Pasted text': '粘贴的文本', 'Reading selected file…': '正在读取所选文件…',
            'Reading the selected file timed out.': '读取所选文件超时。',
            'Remove a source before adding another.': '请先移除一个来源再添加新的来源。', 'Screen selection': '选中的屏幕区域',
            'Window selection': '选中的窗口',
        },
        'ScreenText': {
            'Clear': '清除', 'Read Screen…': '读取屏幕…', 'Read Window…': '读取窗口…', 'Recognized text': '识别出的文本',
            'Screen Text': '屏幕文本',
            'Another screen capture is in progress.': '另一项截屏操作正在进行。',
            'Choose a screen area to read its text on this device.': '选择屏幕区域，在本机识别其中的文字。',
            'No text was recognized in the selected area.': '所选区域中未识别出文字。',
            'Screen selection canceled.': '已取消选取屏幕区域。', 'Screen text recognition is unavailable.': '屏幕文字识别不可用。',
            'The result expired.': '结果已过期。', 'The screen capture permission ended.': '截屏权限已失效。',
            'Waiting for a screen selection…': '正在等待选取屏幕区域…',
        },
        'Continuity': {
            '%1 bytes': '%1 字节', 'All files (*)': '所有文件 (*)', 'Cancel': '取消', 'Choose a device…': '选择设备…',
            'Choose a file to send': '选择要发送的文件', 'Choose a file…': '选择文件…',
            'Choose a local file or folder.': '请选择本地文件或文件夹。', 'Choose public device key': '选择设备公钥',
            'Choose public key…': '选择公钥…',
            'Compare the fingerprint with the other device before choosing its public key.':
                '选择另一台设备的公钥前，请先与该设备核对指纹。', 'Copy to clipboard': '拷贝到剪贴板', 'Create device identity': '创建设备身份',
            'Device fingerprint': '设备指纹', 'Device identity created.': '已创建设备身份。', 'Device name': '设备名称',
            'Device paired.': '设备已配对。', 'Device unpaired.': '设备已取消配对。', 'Devices': '设备',
            'Encrypted file transfer saved.': '已保存加密文件传输包。', 'Encrypted text transfer saved.': '已保存加密文本传输包。',
            'Export public key…': '导出公钥…', 'Forget': '忘记', 'Forget %1': '忘记“%1”', 'Forget Device': '忘记设备',
            'Forget device?': '忘记设备？', 'From %1': '来自 %1', 'Luma Transfer': 'Luma 传输',
            'Luma transfers (*.luma-transfer)': 'Luma 传输包 (*.luma-transfer)', 'Open encrypted transfer': '打开加密传输包',
            'Open transfer…': '打开传输包…', 'OpenPGP public keys (*.asc)': 'OpenPGP 公钥 (*.asc)',
            'Pair a device': '配对设备', 'Pair a device before sending.': '请先配对设备再发送。', 'Paired devices': '已配对的设备',
            'Paste or type text to send': '粘贴或输入要发送的文本', 'Public key saved.': '已保存公钥。', 'Receive': '接收',
            'Received file saved.': '已保存收到的文件。', 'Receiving device': '接收设备',
            'Receiving device fingerprint': '接收设备指纹', 'Save encrypted file transfer': '保存加密文件传输包',
            'Save encrypted text transfer': '保存加密文本传输包', 'Save file transfer…': '保存文件传输包…',
            'Save public device key': '保存设备公钥', 'Save received file': '保存收到的文件', 'Save text transfer…': '保存文本传输包…',
            'Save verified file…': '保存已验证的文件…', 'Send': '发送', 'Show verified text': '显示已验证的文本', 'Text': '文本',
            'Text copied to the clipboard.': '已将文本拷贝到剪贴板。', 'Text to transfer': '要传输的文本',
            'The selected text is too large.': '所选文本过大。', 'The transfer process did not finish.': '传输进程未完成。',
            'The transfer process timed out.': '传输进程超时。', 'This device’s fingerprint': '此设备的指纹',
            'Verified fingerprint': '已验证的指纹', 'Verified sender fingerprint': '已验证的发送设备指纹',
            'Verified transfer text': '已验证的传输文本', 'Working…': '正在处理…',
            'You’ll need to pair this device again to send or receive transfers.': '你需要重新配对此设备才能发送或接收传输包。',
        },
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        return self.labels.get(context, {}).get(sourceText)
