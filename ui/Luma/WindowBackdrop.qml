import QtQuick
import QtQuick.Window

Rectangle {
    required property var targetWindow
    required property var appearance
    radius: targetWindow.visibility === Window.Windowed ? appearance.tokens.radius.large : 0
    color: appearance.tokens.colors.window
}
