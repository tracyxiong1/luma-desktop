"""Simplified Chinese Files interface and exported menu labels."""
from PySide6.QtCore import QTranslator


class FilesTranslator(QTranslator):
    kinds = {
        'Folder': '文件夹', 'File': '文件', 'Folder link': '文件夹链接', 'File link': '文件链接',
        'Unavailable': '不可用', 'Broken link': '失效的链接', 'Inaccessible link': '无法访问的链接',
        'Unavailable link': '不可用的链接', 'Socket': '套接字', 'Character device': '字符设备',
        'Block device': '块设备', 'FIFO': '命名管道',
    }
    labels = {
        '{count} of {total} selected': '已选择 {count} 项，共 {total} 项',
        '{count} selected · {total} items': '已选择 {count} 项，共 {total} 项',
        '1 item': '1 项', '{total} items': '{total} 项',
        'Not accessible': '无法访问', 'Read-only': '只读', 'Read-only folder': '只读文件夹',
        'Refresh to check for changes': '刷新以检查更改',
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
        if context == 'FilesKind':
            return self.kinds.get(sourceText)
        return self.labels.get(sourceText) if context == 'Files' else None
