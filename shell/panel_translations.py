"""Simplified Chinese labels scoped to the menu bar and its built-in commands."""
from PySide6.QtCore import QTranslator


class PanelTranslator(QTranslator):
    labels = {
        'GtkApplicationMenu': {'Open Trash…': '打开废纸篓…'},
        'TopPanel': {
            'Desktop': '桌面', 'File': '文件', 'Go': '前往', 'Spaces': '空间', 'Window': '窗口',
            'Desktop menu': '桌面菜单', 'Window menu': '窗口菜单', 'Desktops menu': '空间菜单',
            'App': '应用', 'App Menu': '应用菜单', 'Application Menu': '应用菜单',
            'Current application: %1': '当前应用：%1', 'Luma desktop actions': 'Luma 桌面操作',
            'Starting %1 apps…': '正在启动 %1 个应用…', 'Starting %1…': '正在启动 %1…',
            'Starting an app…': '正在启动应用…', 'Battery %1%': '电池 %1%',
            'Charging': '正在充电', 'Low power': '电量低', 'Open Control Center': '打开控制中心',
            'Wi-Fi connected': '无线局域网已连接', 'Ethernet connected': '以太网已连接',
            'Search': '搜索', 'Controls': '控制', 'Control Center': '控制中心',
            'Alerts': '提醒', 'Notifications': '通知', 'Do Not Disturb is on': '勿扰模式已开启',
            'Notifications available': '有新通知', 'No notifications': '没有通知',
            'Open Notification Center': '打开通知中心', '%1, %2': '%1，%2',
        },
        'WorkspaceMenu': {
            'New Desktop': '新建桌面', 'Rename Current Desktop…': '重命名当前桌面…',
            'Desktop %1': '桌面 %1', 'Desktop name': '桌面名称', 'Save Name': '保存名称',
            'Clear the name to use the default': '清空名称以使用默认名称', 'Cancel': '取消',
            'Show Desktop': '显示桌面', 'Restore Windows': '恢复窗口',
            'Window Overview': '调度中心', 'Application Overview': '应用窗口',
            'Switch desktops': '切换桌面', 'Move window': '移动窗口',
            'Switch to %1': '切换到%1', 'Press F2 to rename this desktop': '按 F2 重命名此桌面',
            'Send window here': '将窗口移到此处', 'Send current window to %1': '将当前窗口移到%1',
            'Close current Desktop': '关闭当前桌面',
        },
        'WindowMenuContent': {
            'Activate Window': '激活窗口',
            'Apply to the window selected when this menu opened': '应用到打开菜单时选中的窗口',
            'No selected window': '未选中窗口', 'Untitled window': '未命名窗口',
            'Arrange with %1': '与“%1”排列', 'Minimize': '最小化', 'Fill': '填充',
            'Restore from Fill': '退出填充', 'Full Screen': '进入全屏幕', 'Exit Full Screen': '退出全屏幕',
            'Center Window': '居中', 'Close Window': '关闭窗口', 'Move to Other Display': '移到另一台显示器',
            'Tile Left': '靠左平铺', 'Tile Right': '靠右平铺', 'Tile Top': '靠上平铺', 'Tile Bottom': '靠下平铺',
            'Tile Top Left': '左上角平铺', 'Tile Top Right': '右上角平铺',
            'Tile Bottom Left': '左下角平铺', 'Tile Bottom Right': '右下角平铺',
            'Restore from Tile': '退出平铺', 'Arrange Left & Right': '当前窗口靠左，另一窗口靠右',
            'Arrange Right & Left': '当前窗口靠右，另一窗口靠左', 'Arrange Top & Bottom': '当前窗口靠上，另一窗口靠下',
            'Arrange Bottom & Top': '当前窗口靠下，另一窗口靠上',
        },
        'DesktopCommand': {
            'Show Desktop': '显示桌面', 'Restore Windows': '恢复窗口',
            'Show Desktop Items': '显示桌面项目', 'Hide Desktop Items': '隐藏桌面项目',
            'Show Calendar Widget': '显示日历小组件', 'Hide Calendar Widget': '隐藏日历小组件',
            'Turn On Do Not Disturb': '开启勿扰模式', 'Turn Off Do Not Disturb': '关闭勿扰模式',
            'Lock Screen': '锁定屏幕', 'System Settings': '系统设置',
            'Home': '个人', 'Trash': '废纸篓', 'New Window': '新建窗口', 'Desktop': '桌面',
            'Documents': '文稿', 'Downloads': '下载', 'Filesystem': '文件系统',
            'Open Trash': '打开废纸篓', 'Empty Trash…': '清倒废纸篓…',
        },
    }

    def isEmpty(self):
        return False

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        return self.labels.get(context, {}).get(sourceText)
