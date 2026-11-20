import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: Math.min(860, Screen.width - 48)
    height: Math.min(590, Screen.height - 72)
    minimumWidth: 410
    minimumHeight: 285
    title: windowCapture ? qsTr("Preview Window Text")
         : forTextRecognition ? qsTr("Select Screen Text Area") : qsTr("Select Screenshot Area")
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
            text: windowCapture ? qsTr("Read this window, or drag to select a smaller area within it.")
                : qsTr("Drag to select an area. Use arrow keys to move it or Shift + arrow keys to resize.")
            color: theme.tokens.colors.text
            wrapMode: Text.WordWrap
        }
        ComboBox {
            id: captureArea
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
                function onChanged() { captureArea.currentIndex = picker.scopeIndex }
            }
        }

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
                anchors.fill: parent
                anchors.margins: 3
                source: "image://snapshot/frame"
                fillMode: Image.PreserveAspectFit
                activeFocusOnTab: true
                Accessible.role: Accessible.Graphic
                Accessible.name: qsTr("Screenshot preview")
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

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            ConsentButton {
                visible: !captureArea.visible
                label: windowCapture ? qsTr("Entire Window") : qsTr("Select All")
                onActivated: picker.selectAll()
            }
            Label {
                Layout.fillWidth: true
                text: qsTr("%1, %2 · %3 × %4").arg(picker.bounds[0]).arg(picker.bounds[1])
                                               .arg(picker.bounds[2]).arg(picker.bounds[3])
                color: theme.tokens.colors.muted
            }
            ConsentButton { label: qsTr("Cancel"); onActivated: picker.finish(false) }
            ConsentButton {
                label: forTextRecognition ? qsTr("Read Text") : qsTr("Capture")
                primary: true
                onActivated: picker.finish(true)
            }
        }
    }
}
