import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

// Keep native keyboard and accessibility behavior. Only the saved
// preference drives the switch, including after a rejected write.
CheckBox {
    id: toggle
    Layout.fillWidth: true
    implicitHeight: Math.max(42, label.implicitHeight + 16)
    leftPadding: 14
    rightPadding: 58
    nextCheckState: function() { return checkState }
    background: Rectangle {
        radius: 10
        color: toggle.down ? theme.tokens.colors.selection : "transparent"
        border.width: toggle.visualFocus ? 2 : 0
        border.color: theme.tokens.colors.focus
        Rectangle {
            visible: toggle !== toggle.parent.children[0]
            x: 14
            width: parent.width - 28
            height: 1
            color: theme.highContrast ? theme.tokens.colors.border : Qt.alpha(theme.tokens.colors.text, 0.10)
        }
    }
    contentItem: Label {
        id: label
        text: toggle.text
        wrapMode: Text.WordWrap
        verticalAlignment: Text.AlignVCenter
        color: theme.tokens.colors.text
        Accessible.ignored: true
    }
    indicator: Rectangle {
        width: 32
        height: 20
        radius: 10
        x: toggle.width - width - 14
        anchors.verticalCenter: parent.verticalCenter
        color: toggle.checked ? theme.tokens.colors.accent
            : Qt.alpha(theme.tokens.colors.text, toggle.hovered && !toggle.Window.window?.pageInMotion ? 0.32 : 0.23)
        border.width: theme.highContrast ? 2 : 0
        border.color: theme.tokens.colors.text
        Luma.MotionValue {
            id: slide
            targetValue: toggle.checked ? 12 : 0
            duration: theme.tokens.motion.control
            animated: !theme.reduceMotion && toggle.visible
        }
        Rectangle {
            x: 2 + slide.value
            y: 3
            width: 16
            height: 16
            radius: 8
            color: "#30000000"
            Rectangle {
                y: -1
                width: parent.width
                height: width
                radius: width / 2
                color: "white"
                border.width: theme.highContrast ? 1 : 0
                border.color: "black"
            }
        }
    }
}
