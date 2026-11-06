import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    visible: desktop.ready
    width: 520
    height: 88
    title: "Luma"
    color: "transparent"
    Rectangle {
        anchors.fill: parent
        radius: 22
        color: "#e8edf4"
        border.color: "#c6d1e0"
        RowLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 16
            Rectangle {
                Layout.preferredWidth: 54
                Layout.preferredHeight: 54
                radius: 16
                color: "#5067da"
                Text { anchors.centerIn: parent; text: "L"; font.pixelSize: 32; color: "white" }
            }
            Label {
                text: desktop.connected ? "Luma" : "Connecting…"
                color: "#1f2c42"
                font.pixelSize: 20
                font.bold: true
            }
            Flickable {
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentWidth: apps.width
                contentHeight: height
                clip: true
                Row {
                    id: apps
                    height: parent.height
                    spacing: 8
                    Repeater {
                        model: desktop.applications
                        Item {
                            id: applicationEntry
                            required property var applicationInfo
                            height: 54
                            width: 120
                            Button {
                                id: applicationButton
                                anchors.fill: parent
                                anchors.rightMargin: windowChooser.visible ? windowChooser.width : 0
                                text: (applicationInfo.minimized ? "↙ " : "") + applicationInfo.name
                                Accessible.name: (applicationInfo.minimized ? "Restore " : "Activate ") + applicationInfo.name
                                Accessible.description: applicationInfo.window_count + " windows. Press Down to choose a window."
                                highlighted: applicationInfo.active
                                contentItem: Label {
                                    text: applicationButton.text
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    elide: Text.ElideRight
                                }
                                onClicked: desktop.activateApplication(applicationInfo.application_id)
                                onPressAndHold: windowsMenu.popup()
                                Keys.onDownPressed: windowsMenu.popup()
                                Keys.onMenuPressed: windowsMenu.popup()
                                TapHandler {
                                    acceptedButtons: Qt.RightButton
                                    onTapped: windowsMenu.popup()
                                }
                            }
                            ToolButton {
                                id: windowChooser
                                anchors.right: parent.right
                                height: parent.height
                                width: 28
                                visible: applicationInfo.window_count > 1
                                padding: 0
                                text: applicationInfo.window_count + "▾"
                                contentItem: Label {
                                    text: windowChooser.text
                                    font.pixelSize: 12
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                }
                                Accessible.name: "Choose window for " + applicationInfo.name
                                onClicked: windowsMenu.popup()
                            }
                            Menu {
                                id: windowsMenu
                                parent: applicationEntry
                                popupType: Popup.Window
                                width: 260
                                x: 0
                                y: -height - 8
                                onOpened: currentIndex = -1
                                Instantiator {
                                    model: applicationInfo.windowsModel
                                    delegate: MenuItem {
                                        required property var windowInfo
                                        text: (windowInfo.minimized ? "↙ " : "") + (windowInfo.title || "Untitled window")
                                        Accessible.name: text
                                        onTriggered: desktop.activate(windowInfo.id)
                                    }
                                    onObjectAdded: (index, object) => windowsMenu.insertItem(index, object)
                                    onObjectRemoved: (index, object) => windowsMenu.removeItem(object)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
