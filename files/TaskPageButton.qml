import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Button {
    required property var hostWindow
    required property string label
    required property string symbol
    text: hostWindow.compactWidth ? symbol : label
    Layout.preferredWidth: hostWindow.height < 180 ? 30 : hostWindow.compactWidth ? 40 : implicitWidth
    Accessible.name: qsTr("%1 page").arg(label)
    ToolTip.text: Accessible.name
    ToolTip.visible: hostWindow.compactWidth && hovered && enabled
}
