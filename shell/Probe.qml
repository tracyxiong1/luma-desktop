import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: root
    visible: true
    width: 600
    height: 400
    minimumWidth: 360
    minimumHeight: 240
    title: "Luma Notes"
    color: "#f8f6f2"

    header: Rectangle {
        height: 48
        color: "#ece8e0"
        Text { anchors.centerIn: parent; text: "Notes"; color: "#272b33"; font.pixelSize: 16 }
        MouseArea { anchors.fill: parent; onPressed: root.startSystemMove() }
        ToolButton {
            anchors.right: parent.right
            width: 48
            height: parent.height
            text: "−"
            Accessible.name: "Minimize Notes"
            onClicked: root.showMinimized()
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 24
        spacing: 12
        Label { text: "A place to think."; font.pixelSize: 28; color: "#252b34" }
        Label { text: "Write something, and make it yours."; color: "#626977" }
        ScrollView {
            focus: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            TextArea {
                id: editor
                objectName: "editor"
                focus: true
                Accessible.name: "Note text"
                placeholderText: "Start writing…"
                font.pixelSize: 18
                wrapMode: TextEdit.Wrap
                onTextChanged: probe.record(text)
                onPreeditTextChanged: probe.preedit(preeditText)
                onActiveFocusChanged: probe.focus(activeFocus)
                onSelectionStartChanged: probe.selection(selectionStart, selectionEnd)
                onSelectionEndChanged: probe.selection(selectionStart, selectionEnd)
            }
        }
    }
    MouseArea {
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        width: 16
        height: 16
        cursorShape: Qt.SizeFDiagCursor
        onPressed: root.startSystemResize(Qt.RightEdge | Qt.BottomEdge)
    }
}
