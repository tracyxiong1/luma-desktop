"""Simplified Chinese Files interface and exported menu labels."""
from PySide6.QtCore import QTranslator


class FilesTranslator(QTranslator):
    kinds = {
        'Incomplete download': '未完成的下载',
        'Folder': '文件夹', 'File': '文件', 'Folder link': '文件夹链接', 'File link': '文件链接',
        'Unavailable': '不可用', 'Broken link': '失效的链接', 'Inaccessible link': '无法访问的链接',
        'Unavailable link': '不可用的链接', 'Socket': '套接字', 'Character device': '字符设备',
        'Block device': '块设备', 'FIFO': '命名管道',
    }
    address_errors = {
        'Enter a valid local file URL.': '请输入有效的本地文件网址。',
        'The path is not valid.': '路径无效。',
        'The current folder changed. Try again.': '当前文件夹已更改，请重试。',
        'You do not have permission to open this folder.': '你没有权限打开此文件夹。',
        'This path is not a folder.': '此路径指向的不是文件夹。',
        'File or folder not found. Check the path and try again.': '找不到文件或文件夹。请检查路径后重试。',
        'Folder not found. Check the path and try again.': '找不到文件夹。请检查路径后重试。',
        'This location could not be opened.': '无法打开此位置。',
    }
    labels = {
        'Go to Folder': '前往文件夹', 'Finding path…': '正在查找路径…',
        'Filter history by path': '按路径筛选历史记录',
        'Back history': '后退历史记录', 'Forward history': '前进历史记录',
        'Back History…': '后退历史记录…', 'Forward History…': '前进历史记录…',
        'Today': '今天', 'Yesterday': '昨天',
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
        'Files in this folder': '此文件夹中的文件', 'Go to %1': '前往“%1”', 'Clear Filter': '清除筛选',
        'File task progress': '文件任务进度', 'Cancel file task': '取消文件任务',
        'Parent folder': '上层文件夹', 'Refresh folder': '刷新文件夹', 'Folder tabs': '文件夹标签页',
        'Edit folder address (Ctrl+L)': '编辑文件夹地址 (Ctrl+L)', 'Close folder address': '关闭文件夹地址栏',
        'Reopen closed tab': '重新打开关闭的标签页', 'Reopen Closed Tab (Ctrl+Shift+T)': '重新打开关闭的标签页 (Ctrl+Shift+T)',
        'New tab': '新建标签页', 'Close tab': '关闭标签页', 'Show folder tabs': '显示文件夹标签页',
        'Favorite folders and locations': '个人收藏和位置', 'Favorite folders': '个人收藏',
        'Open favorite %1': '打开个人收藏中的“%1”', 'File actions': '文件操作',
        'Sort files': '排序方式', 'Descending order': '降序排列', 'Hidden files': '隐藏文件',
        'Icon size': '图标大小', 'Small Icons': '小图标', 'Medium Icons': '中等图标', 'Large Icons': '大图标',
        'List': '列表', 'Icons': '图标', 'Show as List': '以列表显示', 'Show as Icons': '以图标显示',
        'Undo': '撤销', 'History': '任务历史记录', 'Queue': '任务队列',
        'Modified %1': '修改日期为%1', 'Move here. ': '移到此处。', ', not accessible': '，不可访问', ', read-only': '，只读',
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
        'Pictures': '图片', 'Music': '音乐', 'Movies': '影片',
        'Inbox': '收件箱', 'Outbox': '发件箱',
        'Uploads from the browser': '从浏览器上传', 'Downloads to the browser': '下载到浏览器',
        'Documents': '文稿', 'Downloads': '下载', 'Filesystem': '文件系统', 'Trash': '废纸篓',
        ', unavailable location': '，位置不可用', ', read-only location': '，只读位置',
        'File': '文件', 'Edit': '编辑', 'View': '显示', 'Go': '前往',
        'New Window': '新建窗口', 'New Tab': '新建标签页', 'New Folder…': '新建文件夹…',
        'Open With…': '打开方式…', 'Properties': '显示简介', 'Reopen Closed Tab': '重新打开关闭的标签页',
        'Move Tab to Start': '移到最前', 'Move Tab to End': '移到最后',
        'Close Other Tabs': '关闭其他标签页', 'Close Tabs to the Right': '关闭右侧标签页',
        'Duplicate Tab': '复制标签页', 'Move Tab to New Window': '移到新窗口',
        'Move Tab to Existing Window…': '移到已有窗口…',
        'Close Tab': '关闭标签页', 'Close Window': '关闭窗口',
        'Cut Files': '剪切文件', 'Copy Files': '拷贝文件', 'Paste Files': '粘贴文件',
        'Duplicate': '复制', 'Rename…': '重新命名…', 'Batch Rename…': '批量重新命名…',
        'Find by Name': '按名称查找', 'As Icons': '为图标', 'As List': '为列表',
        'Show Hidden Files': '显示隐藏文件', 'Show Sidebar': '显示边栏', 'Hide Sidebar': '隐藏边栏',
        'Hide Path Bar': '隐藏路径栏', 'Show Path Bar': '显示路径栏',
        'Hide Status Bar': '隐藏状态栏', 'Show Status Bar': '显示状态栏',
        'Hide Hidden Files': '不显示隐藏文件', 'Actions ▾': '操作 ▾',
        'Refresh': '刷新', 'Back': '后退', 'Forward': '前进', 'Parent Folder': '上层文件夹',
        'Go to Folder…': '前往文件夹…', 'Open Trash…': '打开废纸篓…',
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        if context == 'Browser':
            return self.address_errors.get(sourceText)
        if context == 'FilesKind':
            # GIO localizes the MIME description before the scanner appends
            # its link suffix. Keep specific labels such as Broken link first.
            if sourceText.endswith(' link') and sourceText not in self.kinds:
                kind = sourceText.removesuffix(' link')
                return self.kinds.get(kind, kind) + '链接'
            return self.kinds.get(sourceText)
        return self.labels.get(sourceText) if context == 'Files' else None
