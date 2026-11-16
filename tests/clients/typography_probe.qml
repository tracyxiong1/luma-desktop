import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: root
    visible: true
    width: 900
    height: 650
    title: "Typography Probe"
    color: theme.tokens.colors.window
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 24
        spacing: 16
        Label { text: "Luma — 中文、数字与文字布局"; font: theme.editorFont; color: theme.tokens.colors.text }
        Label { text: "Inter Variable · 0123456789 · € ¥ →"; font: theme.uiFont; color: theme.tokens.colors.text }
        Label { text: "a\u0301 cafe\u0301 · العربية · שלום"; font: theme.editorFont; color: theme.tokens.colors.text }
        Label { id: emoji; text: "👩🏽‍💻  👨‍👩‍👧‍👦  🏳️‍🌈  🫨  🫩  🫪"; font.family: theme.editorFont.family; font.pixelSize: 28 }
        Label { text: "const 中文 = 123;\nMMMM 00 中文\n0000 MM 文中"; font: theme.codeFont; color: theme.tokens.colors.text }
        TextArea {
            id: editor
            Layout.fillWidth: true
            Layout.fillHeight: true
            font: theme.editorFont
            text: "a\u0301👩🏽‍💻中"
            selectByMouse: true
            Accessible.name: "Grapheme sample"
            wrapMode: TextEdit.Wrap
        }
    }
    Timer {
        interval: 60; running: true; repeat: true
        onTriggered: {
            let point = editor.mapToItem(root.contentItem, 0, 0);
            let glyphs = emoji.mapToItem(root.contentItem, 0, 0);
            observer.record({text: editor.text, selected: editor.selectedText,
                cursor: editor.cursorPosition, start: editor.selectionStart, end: editor.selectionEnd,
                focused: editor.activeFocus, editor: {x: point.x, y: point.y, width: editor.width, height: editor.height},
                emoji: {x: glyphs.x, y: glyphs.y, width: emoji.width, height: emoji.height},
                uiFamily: root.font.family, editorFamily: editor.font.family, codeFamily: theme.codeFont.family,
                screenScale: Screen.devicePixelRatio});
        }
    }
}
