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
            Button {
                id: launcherButton
                Layout.preferredWidth: 54
                Layout.preferredHeight: 54
                text: "L"
                Accessible.name: "Applications"
                Accessible.description: "Find and launch applications"
                font.pixelSize: 32
                background: Rectangle { radius: 16; color: launcherButton.down ? "#364dba" : "#5067da" }
                contentItem: Text { text: launcherButton.text; color: "white"; font: launcherButton.font; horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter }
                onClicked: applicationDirectory.open()
                Popup {
                    id: applicationDirectory
                    parent: launcherButton
                    popupType: Popup.Window
                    width: 480
                    height: Math.min(484, desktop.outputHeight - 128)
                    x: 0
                    y: -height - 8
                    padding: 16
                    focus: true
                    property string pendingDesktopId: ""
                    background: Rectangle { color: "#f4f6fa"; radius: 16; border.color: "#c6d1e0" }
                    onOpened: {
                        desktop.directory.popup(true)
                        desktop.directory.refresh()
                        applicationSearch.forceActiveFocus()
                    }
                    onClosed: desktop.directory.popup(false)
                    function launch(entry) {
                        pendingDesktopId = entry.desktop_id
                        desktop.launchApplication(entry.desktop_id)
                        if (entry.state === "running" && entry.application_ids.length > 0)
                            close()
                    }
                    Connections {
                        target: desktop.directory
                        function onLaunchMapped(desktopId) {
                            if (applicationDirectory.visible && applicationDirectory.pendingDesktopId === desktopId)
                                applicationDirectory.close()
                        }
                    }
                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 10
                        Label { text: "Applications"; font.pixelSize: 22; font.bold: true; color: "#1f2c42" }
                        TextField {
                            id: applicationSearch
                            Layout.fillWidth: true
                            placeholderText: "Search applications"
                            Accessible.name: "Search applications"
                            selectByMouse: true
                            onTextChanged: { desktop.directory.search(text); applicationList.currentIndex = 0 }
                            onAccepted: {
                                if (applicationList.currentItem)
                                    applicationDirectory.launch(applicationList.currentItem.catalogInfo)
                            }
                            Keys.onDownPressed: { applicationList.forceActiveFocus(); applicationList.currentIndex = 0 }
                        }
                        ListView {
                            id: applicationList
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            model: desktop.directory.model
                            clip: true
                            spacing: 4
                            currentIndex: 0
                            keyNavigationEnabled: true
                            ScrollBar.vertical: ScrollBar {}
                            Keys.onReturnPressed: {
                                if (currentItem) applicationDirectory.launch(currentItem.catalogInfo)
                            }
                            Keys.onEnterPressed: {
                                if (currentItem) applicationDirectory.launch(currentItem.catalogInfo)
                            }
                            delegate: ItemDelegate {
                                required property var catalogInfo
                                required property int index
                                width: ListView.view.width
                                height: 62
                                enabled: desktop.directory.ready
                                highlighted: ListView.isCurrentItem && applicationList.activeFocus
                                Accessible.name: catalogInfo.name
                                Accessible.description: catalogInfo.detail || catalogInfo.comment || "Launch application"
                                onClicked: applicationDirectory.launch(catalogInfo)
                                contentItem: RowLayout {
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 2
                                        Label { text: catalogInfo.name; Layout.fillWidth: true; elide: Text.ElideRight; color: "#1f2c42"; font.pixelSize: 16 }
                                        Label {
                                            text: catalogInfo.detail || catalogInfo.comment || catalogInfo.desktop_id
                                            Layout.fillWidth: true
                                            elide: Text.ElideRight
                                            color: catalogInfo.state === "failed" ? "#ac2941" : "#506078"
                                            font.pixelSize: 12
                                        }
                                    }
                                    Label {
                                        text: catalogInfo.state === "failed" ? "Retry" : catalogInfo.state === "running" ? "Show" : catalogInfo.state === "starting" ? "Starting…" : catalogInfo.state === "running_no_window" ? "Running" : "Open"
                                        color: "#364dba"
                                        font.pixelSize: 13
                                    }
                                }
                            }
                            Label { anchors.centerIn: parent; visible: desktop.directory.count === 0; text: "No applications found"; color: "#506078" }
                        }
                        Label {
                            Layout.fillWidth: true
                            visible: text.length > 0
                            text: desktop.directory.message
                            wrapMode: Text.Wrap
                            color: "#ac2941"
                            font.pixelSize: 12
                        }
                    }
                }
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
                                text: (applicationInfo.launch_state === "starting" ? "… " : applicationInfo.launch_state === "failed" ? "! " : applicationInfo.minimized ? "↙ " : "") + applicationInfo.name
                                Accessible.name: (applicationInfo.minimized ? "Restore " : "Activate ") + applicationInfo.name
                                Accessible.description: applicationInfo.window_count > 0 ? applicationInfo.window_count + " windows. Press Down to choose a window." : applicationInfo.detail
                                highlighted: applicationInfo.active
                                contentItem: Label {
                                    text: applicationButton.text
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    elide: Text.ElideRight
                                }
                                onClicked: {
                                    if (applicationInfo.application_id)
                                        desktop.activateApplication(applicationInfo.application_id)
                                    else {
                                        applicationSearch.text = applicationInfo.name
                                        applicationDirectory.open()
                                    }
                                }
                                onPressAndHold: if (applicationInfo.window_count > 0) windowsMenu.popup()
                                Keys.onDownPressed: if (applicationInfo.window_count > 0) windowsMenu.popup()
                                Keys.onMenuPressed: if (applicationInfo.window_count > 0) windowsMenu.popup()
                                TapHandler {
                                    acceptedButtons: Qt.RightButton
                                    onTapped: if (applicationInfo.window_count > 0) windowsMenu.popup()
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
