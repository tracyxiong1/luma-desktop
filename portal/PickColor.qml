import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property bool shortWindow: height < 300
    readonly property bool compact: width < 410 || shortWindow
    readonly property bool sideBySide: height < 200
    width: Math.min(760, workArea.width || 760)
    height: Math.min(540, workArea.height || 540)
    minimumWidth: 240
    minimumHeight: 132
    title: qsTr("Pick a Color")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        caption: root.width < 410 ? qsTr("Pick Color") : root.title
        canMinimize: false
        canFullscreen: false
    }
    Shortcut { sequence: "Escape"; onActivated: picker.finish(false) }
    Connections {
        target: picker
        function onChanged() {
            preview.enterKey = 0
            confirmButton.cancelPending()
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 6 : 16
        spacing: root.compact ? 4 : 10

        Label {
            visible: !root.shortWindow
            Layout.fillWidth: true
            text: qsTr("Select a pixel in the snapshot. Arrow keys move one pixel at a time.")
            color: theme.tokens.colors.text
            wrapMode: Text.WordWrap
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: root.compact ? 8 : 12

            Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                color: theme.tokens.colors.panel
                border.color: preview.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                border.width: preview.activeFocus ? 2 : 1
                radius: 5

                Image {
                    id: preview
                    property int enterKey: 0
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
                    onActiveFocusChanged: { if (!activeFocus) enterKey = 0 }
                    Keys.onPressed: event => {
                        switch (event.key) {
                        case Qt.Key_Left: picker.select(picker.x - 1, picker.y); break;
                        case Qt.Key_Right: picker.select(picker.x + 1, picker.y); break;
                        case Qt.Key_Up: picker.select(picker.x, picker.y - 1); break;
                        case Qt.Key_Down: picker.select(picker.x, picker.y + 1); break;
                        case Qt.Key_Return:
                        case Qt.Key_Enter: if (!event.isAutoRepeat) enterKey = event.key; break;
                        default: return;
                        }
                        event.accepted = true
                    }
                    Keys.onReleased: event => {
                        if (enterKey === event.key && !event.isAutoRepeat) {
                            enterKey = 0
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

            GridLayout {
                Layout.alignment: Qt.AlignTop
                columns: root.sideBySide ? 2 : 1
                rowSpacing: root.compact ? 4 : 8
                columnSpacing: 6

                Item {
                    id: loupe
                    readonly property int cell: root.sideBySide ? 4 : root.compact ? 6 : 10
                    Layout.row: 0
                    Layout.column: 0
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

                ColumnLayout {
                    Layout.row: root.sideBySide ? 0 : 1
                    Layout.column: root.sideBySide ? 1 : 0
                    Layout.alignment: Qt.AlignTop | Qt.AlignLeft
                    spacing: root.compact ? 4 : 8
                    RowLayout {
                        Rectangle {
                            Layout.preferredWidth: root.compact ? 16 : 20
                            Layout.preferredHeight: Layout.preferredWidth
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
        }

        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton {
                Layout.preferredHeight: root.compact ? 30 : implicitHeight
                label: qsTr("Cancel")
                onActivated: picker.finish(false)
            }
            ConsentButton {
                id: confirmButton
                Layout.preferredHeight: root.compact ? 30 : implicitHeight
                label: qsTr("Use Color")
                primary: true
                onActivated: picker.finish(true)
            }
        }
    }
}
