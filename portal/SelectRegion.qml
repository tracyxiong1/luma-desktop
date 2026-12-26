import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property bool showInstructions: height >= 300
    readonly property bool compact: width < 410 || !showInstructions
    readonly property string instructions: windowCapture ? qsTr("Read this window, or drag to select a smaller area within it.")
        : qsTr("Drag to select an area. Use arrow keys to move it or Shift + arrow keys to resize.")
    width: Math.min(860, workArea.width || 860)
    height: Math.min(590, workArea.height || 590)
    minimumWidth: 240
    minimumHeight: 144
    title: windowCapture ? qsTr("Preview Window Text")
         : forTextRecognition ? qsTr("Select Screen Text Area") : qsTr("Select Screenshot Area")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        caption: root.width >= 410 ? root.title
            : windowCapture ? qsTr("Window Text") : forTextRecognition ? qsTr("Screen Text") : qsTr("Screenshot")
        canMinimize: false
        canFullscreen: false
    }
    Shortcut { sequence: "Escape"; onActivated: picker.finish(false) }

    GridLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 6 : 16
        columns: 4
        columnSpacing: 8
        rowSpacing: root.compact ? 4 : 10

        Label {
            visible: root.showInstructions
            Layout.row: 0
            Layout.column: 0
            Layout.columnSpan: 4
            Layout.fillWidth: true
            text: root.instructions
            color: theme.tokens.colors.text
            wrapMode: Text.WordWrap
        }
        ComboBox {
            id: captureArea
            Layout.row: 1
            Layout.column: 0
            Layout.columnSpan: root.compact ? 2 : 4
            Layout.alignment: Qt.AlignLeft
            visible: forTextRecognition && captureDisplayCount > 0
            Accessible.name: qsTr("Capture area")
            model: {
                const options = [qsTr("Custom area")]
                for (let i = 1; i <= captureDisplayCount; ++i)
                    options.push(qsTr("Display %1").arg(i))
                options.push(qsTr("All displays"))
                return options
            }
            onActivated: index => picker.selectScope(index)
            Connections {
                target: picker
                function onChanged() {
                    preview.enterKey = 0
                    confirmButton.cancelPending()
                    captureArea.currentIndex = picker.scopeIndex
                }
            }
        }

        Rectangle {
            Layout.row: 2
            Layout.column: 0
            Layout.columnSpan: 4
            Layout.fillWidth: true
            Layout.fillHeight: true
            color: theme.tokens.colors.panel
            border.color: preview.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
            border.width: preview.activeFocus ? 2 : 1
            radius: 5

            Image {
                id: preview
                property int enterKey: 0
                anchors.fill: parent
                anchors.margins: 3
                source: "image://snapshot/frame"
                fillMode: Image.PreserveAspectFit
                activeFocusOnTab: true
                Accessible.role: Accessible.Graphic
                Accessible.name: qsTr("Screenshot preview")
                Accessible.description: root.instructions
                Component.onCompleted: forceActiveFocus()
                onActiveFocusChanged: { if (!activeFocus) enterKey = 0 }

                Keys.onPressed: event => {
                    const resize = (event.modifiers & Qt.ShiftModifier) !== 0
                    switch (event.key) {
                    case Qt.Key_Left: picker.nudge(-1, 0, resize); break;
                    case Qt.Key_Right: picker.nudge(1, 0, resize); break;
                    case Qt.Key_Up: picker.nudge(0, -1, resize); break;
                    case Qt.Key_Down: picker.nudge(0, 1, resize); break;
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

                Item {
                    id: imageArea
                    anchors.centerIn: parent
                    width: preview.paintedWidth
                    height: preview.paintedHeight
                    clip: true
                    readonly property real leftEdge: picker.bounds[0] * width / frameWidth
                    readonly property real topEdge: picker.bounds[1] * height / frameHeight
                    readonly property real selectedWidth: picker.bounds[2] * width / frameWidth
                    readonly property real selectedHeight: picker.bounds[3] * height / frameHeight
                    readonly property real rightEdge: leftEdge + selectedWidth
                    readonly property real bottomEdge: topEdge + selectedHeight

                    Rectangle { width: imageArea.width; height: imageArea.topEdge; color: "#90000000" }
                    Rectangle { y: imageArea.bottomEdge; width: imageArea.width; height: imageArea.height - y; color: "#90000000" }
                    Rectangle { y: imageArea.topEdge; width: imageArea.leftEdge; height: imageArea.selectedHeight; color: "#90000000" }
                    Rectangle {
                        x: imageArea.rightEdge; y: imageArea.topEdge
                        width: imageArea.width - x; height: imageArea.selectedHeight; color: "#90000000"
                    }
                    Rectangle {
                        x: imageArea.leftEdge; y: imageArea.topEdge
                        width: imageArea.selectedWidth; height: imageArea.selectedHeight
                        color: "transparent"; border.color: "white"
                    }

                    MouseArea {
                        id: dragArea
                        anchors.fill: parent
                        acceptedButtons: Qt.LeftButton
                        cursorShape: Qt.CrossCursor
                        function pixelX(value) { return Math.max(0, Math.min(frameWidth - 1, Math.floor(value * frameWidth / width))) }
                        function pixelY(value) { return Math.max(0, Math.min(frameHeight - 1, Math.floor(value * frameHeight / height))) }
                        onPressed: event => {
                            preview.forceActiveFocus()
                            picker.beginDrag(pixelX(event.x), pixelY(event.y))
                        }
                        onPositionChanged: event => {
                            if (pressed) picker.updateDrag(pixelX(event.x), pixelY(event.y))
                        }
                        onReleased: event => picker.endDrag(pixelX(event.x), pixelY(event.y))
                        onCanceled: picker.cancelDrag()
                    }
                }
            }
        }

        ConsentButton {
            visible: !captureArea.visible
            Layout.row: root.compact ? 1 : 3
            Layout.column: 0
            Layout.columnSpan: root.compact ? 2 : 1
            Layout.alignment: Qt.AlignLeft
            Layout.preferredHeight: root.compact ? 30 : implicitHeight
            label: windowCapture ? qsTr("Entire Window") : qsTr("Select All")
            onActivated: picker.selectAll()
        }
        Label {
            Layout.row: root.compact ? 1 : 3
            Layout.column: root.compact ? 2 : 1
            Layout.columnSpan: root.compact ? 2 : 1
            Layout.fillWidth: true
            horizontalAlignment: root.compact ? Text.AlignRight : Text.AlignLeft
            text: qsTr("%1, %2 · %3 × %4").arg(picker.bounds[0]).arg(picker.bounds[1])
                                           .arg(picker.bounds[2]).arg(picker.bounds[3])
            color: theme.tokens.colors.muted
        }
        Item {
            visible: root.compact
            Layout.row: 3
            Layout.column: 0
            Layout.columnSpan: 2
            Layout.fillWidth: true
        }
        ConsentButton {
            Layout.row: 3
            Layout.column: 2
            Layout.preferredHeight: root.compact ? 30 : implicitHeight
            label: qsTr("Cancel")
            onActivated: picker.finish(false)
        }
        ConsentButton {
            id: confirmButton
            Layout.row: 3
            Layout.column: 3
            Layout.preferredHeight: root.compact ? 30 : implicitHeight
            label: forTextRecognition ? qsTr("Read Text") : qsTr("Capture")
            primary: true
            onActivated: picker.finish(true)
        }
    }
}
