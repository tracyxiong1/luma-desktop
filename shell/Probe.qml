import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: 600
    height: 400
    minimumWidth: 360
    minimumHeight: 240
    title: "Luma Notes"
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }

    header: Luma.WindowTitleBar { id: chrome; targetWindow: root; appearance: theme }
    onFrameSwapped: {
        if (probe.diagnostics)
            probe.recordChrome({chrome: chrome.diagnostics(), resizeFrame: chrome.resizeFrame.diagnostics()})
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.page
        spacing: theme.tokens.space.xl
        Label { text: "A place to think."; font.pixelSize: theme.tokens.font.hero; color: theme.tokens.colors.text }
        Label { text: "Write something, and make it yours."; color: theme.tokens.colors.muted }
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
                font: theme.editorFont
                wrapMode: TextEdit.Wrap
                onTextChanged: probe.record(text)
                onPreeditTextChanged: probe.preedit(preeditText)
                onActiveFocusChanged: probe.focus(activeFocus)
                onSelectionStartChanged: probe.selection(selectionStart, selectionEnd)
                onSelectionEndChanged: probe.selection(selectionStart, selectionEnd)
            }
        }
    }
}
