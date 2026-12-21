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
        'Today, %1': '今天 %1', 'Yesterday, %1': '昨天 %1',
        '{count} of {total} selected': '已选择 {count} 项，共 {total} 项',
        '{count} selected · {total} items': '已选择 {count} 项，共 {total} 项',
        '1 item': '1 项', '{total} items': '{total} 项',
        'Not accessible': '无法访问', 'Read-only': '只读', 'Read-only folder': '只读文件夹',
        'Refresh to check for changes': '刷新以检查更改',
        'Files': '文件管理器', '%1 — Files': '个人 — 文件管理器',
        'Loading…': '正在载入…', 'This folder is empty': '此文件夹为空',
        'No matching names': '没有匹配的名称', 'Trash is empty': '废纸篓为空',
        'No matching locations': '没有匹配的位置', 'No matching tabs': '没有匹配的标签页',
        'Filter': '筛选', 'Filter folder names': '按名称筛选文件夹内容',
        'Clear name filter': '清除名称筛选', 'Search tabs': '搜索标签页',
        'Close %1': '关闭“%1”', 'Back · Hold for history': '后退 · 按住以显示历史记录',
        'Forward · Hold for history': '前进 · 按住以显示历史记录',
        'Sort by %1': '按%1排序', 'Sorted descending': '已按降序排列', 'Sorted ascending': '已按升序排列',
        'Sort ascending': '升序排列', 'Sort descending': '降序排列',
        'Hide hidden files (Ctrl+H)': '隐藏隐藏文件 (Ctrl+H)', 'Show hidden files (Ctrl+H)': '显示隐藏文件 (Ctrl+H)',
        'Name': '名称', 'Size': '大小', 'Modified': '修改日期', 'Kind': '种类',
        'Remove current folder from favorites': '从个人收藏中移除当前文件夹',
        'Add current folder to favorites': '将当前文件夹添加到个人收藏',
        'Remove favorite %1': '从个人收藏中移除“%1”',
        'Clear search text': '清除搜索文字',
        'Show Favorites': '展开个人收藏', 'Hide Favorites': '折叠个人收藏',
        'Favorites': '个人收藏', 'Locations': '位置', 'Volumes': '宗卷', 'Home': '个人', 'Desktop': '桌面',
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
        'Hide Hidden Files': '不显示隐藏文件', 'Actions ▾': '操作 ▾',
        'Refresh': '刷新', 'Back': '后退', 'Forward': '前进', 'Parent Folder': '上层文件夹',
        'Go to Folder…': '前往文件夹…', 'Open Trash…': '打开废纸篓…',
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        if context == 'FilesKind':
            return self.kinds.get(sourceText)
        return self.labels.get(sourceText) if context == 'Files' else None
