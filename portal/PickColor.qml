import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: Math.min(760, Screen.width - 48)
    height: Math.min(540, Screen.height - 72)
    minimumWidth: 410
    minimumHeight: 285
    title: qsTr("Pick a Color")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canMinimize: false
        canFullscreen: false
    }
    Shortcut { sequence: "Escape"; onActivated: picker.finish(false) }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 10

        Label {
            Layout.fillWidth: true
            text: qsTr("Select a pixel in the snapshot. Arrow keys move one pixel at a time.")
            color: theme.tokens.colors.text
            wrapMode: Text.WordWrap
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 12

            Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                color: theme.tokens.colors.panel
                border.color: preview.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                border.width: preview.activeFocus ? 2 : 1
                radius: 5

                Image {
                    id: preview
                    property bool enterHeld: false
                    readonly property real insetX: (width - paintedWidth) / 2
                    readonly property real insetY: (height - paintedHeight) / 2
                    anchors.fill: parent
                    anchors.margins: 3
                    source: "image://snapshot/frame"
                    fillMode: Image.PreserveAspectFit
                    activeFocusOnTab: true
                    Accessible.role: Accessible.Graphic
                    Accessible.name: qsTr("Desktop snapshot. Use the arrow keys to move the selection.")
                    Component.onCompleted: forceActiveFocus()
                    onActiveFocusChanged: { if (!activeFocus) enterHeld = false }
                    Keys.onPressed: event => {
                        switch (event.key) {
                        case Qt.Key_Left: picker.select(picker.x - 1, picker.y); break;
                        case Qt.Key_Right: picker.select(picker.x + 1, picker.y); break;
                        case Qt.Key_Up: picker.select(picker.x, picker.y - 1); break;
                        case Qt.Key_Down: picker.select(picker.x, picker.y + 1); break;
                        case Qt.Key_Return:
                        case Qt.Key_Enter: if (!event.isAutoRepeat) enterHeld = true; break;
                        default: return;
                        }
                        event.accepted = true
                    }
                    Keys.onReleased: event => {
                        if (enterHeld && !event.isAutoRepeat && (event.key === Qt.Key_Return || event.key === Qt.Key_Enter)) {
                            enterHeld = false
                            event.accepted = true
                            picker.finish(true)
                        }
                    }
                    TapHandler {
                        gesturePolicy: TapHandler.WithinBounds
                        onTapped: point => {
                            const x = (point.position.x - preview.insetX) / preview.paintedWidth
                            const y = (point.position.y - preview.insetY) / preview.paintedHeight
                            if (x >= 0 && x < 1 && y >= 0 && y < 1) {
                                preview.forceActiveFocus()
                                picker.select(Math.floor(x * frameWidth), Math.floor(y * frameHeight))
                            }
                        }
                    }
                    Rectangle {
                        x: preview.insetX + (picker.x + 0.5) * preview.paintedWidth / frameWidth - width / 2
                        y: preview.insetY + (picker.y + 0.5) * preview.paintedHeight / frameHeight - height / 2
                        width: 9; height: 9; color: "transparent"; border.color: "white"
                        Rectangle { anchors.fill: parent; anchors.margins: 1; color: "transparent"; border.color: "black" }
                    }
                }
            }

            ColumnLayout {
                Layout.alignment: Qt.AlignTop
                spacing: 8

                Item {
                    id: loupe
                    readonly property int cell: 10
                    Layout.preferredWidth: 11 * cell
                    Layout.preferredHeight: 11 * cell
                    clip: true
                    Accessible.role: Accessible.Graphic
                    Accessible.name: qsTr("Magnified pixels")
                    Rectangle { anchors.fill: parent; color: theme.tokens.colors.panel }
                    Image {
                        x: (5 - picker.x) * loupe.cell
                        y: (5 - picker.y) * loupe.cell
                        width: frameWidth * loupe.cell
                        height: frameHeight * loupe.cell
                        source: "image://snapshot/frame"
                        smooth: false
                        Accessible.ignored: true
                    }
                    Rectangle {
                        anchors.centerIn: parent
                        width: loupe.cell + 2; height: width
                        color: "transparent"; border.color: "white"
                        Rectangle { anchors.fill: parent; anchors.margins: 1; color: "transparent"; border.color: "black" }
                    }
                    TapHandler {
                        gesturePolicy: TapHandler.WithinBounds
                        onTapped: point => {
                            picker.select(picker.x + Math.floor(point.position.x / loupe.cell) - 5,
                                          picker.y + Math.floor(point.position.y / loupe.cell) - 5)
                            preview.forceActiveFocus()
                        }
                    }
                }

                RowLayout {
                    Rectangle {
                        Layout.preferredWidth: 20; Layout.preferredHeight: 20
                        color: picker.hexColor
                        border.color: theme.tokens.colors.border
                        radius: 4
                    }
                    Label { text: picker.hexColor; color: theme.tokens.colors.text; font.bold: true }
                }
                Label {
                    text: qsTr("%1, %2").arg(picker.x).arg(picker.y)
                    color: theme.tokens.colors.muted
                }
            }
        }

        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton { label: qsTr("Cancel"); onActivated: picker.finish(false) }
            ConsentButton { label: qsTr("Use Color"); primary: true; onActivated: picker.finish(true) }
        }
    }
}
