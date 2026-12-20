"""Simplified Chinese Files actions, translated before exporting to the panel."""
from PySide6.QtCore import QTranslator


class FilesTranslator(QTranslator):
    labels = {
        'Name': '名称', 'Size': '大小', 'Modified': '修改日期', 'Kind': '种类',
        'Favorites': '个人收藏', 'Locations': '位置', 'Home': '个人', 'Desktop': '桌面',
        'Documents': '文稿', 'Downloads': '下载', 'Filesystem': '文件系统', 'Trash': '废纸篓',
        ', unavailable location': '，位置不可用', ', read-only location': '，只读位置',
        'File': '文件', 'Edit': '编辑', 'View': '显示', 'Go': '前往',
        'New Window': '新建窗口', 'New Tab': '新建标签页', 'New Folder…': '新建文件夹…',
        'Open With…': '打开方式…', 'Properties': '显示简介', 'Reopen Closed Tab': '重新打开关闭的标签页',
        'Close Tab': '关闭标签页', 'Close Window': '关闭窗口',
        'Cut Files': '剪切文件', 'Copy Files': '拷贝文件', 'Paste Files': '粘贴文件',
        'Duplicate': '复制', 'Rename…': '重新命名…', 'Batch Rename…': '批量重新命名…',
        'Find by Name': '按名称查找', 'As Icons': '为图标', 'As List': '为列表',
        'Show Hidden Files': '显示隐藏文件', 'Show Sidebar': '显示边栏', 'Hide Sidebar': '隐藏边栏',
        'Refresh': '刷新', 'Back': '后退', 'Forward': '前进', 'Parent Folder': '上层文件夹',
        'Go to Folder…': '前往文件夹…', 'Open Trash…': '打开废纸篓…',
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        return self.labels.get(sourceText) if context == 'Files' else None
