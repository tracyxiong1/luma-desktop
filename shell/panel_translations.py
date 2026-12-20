"""Simplified Chinese labels scoped to the menu bar and its built-in commands."""
from PySide6.QtCore import QTranslator


class PanelTranslator(QTranslator):
    labels = {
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
