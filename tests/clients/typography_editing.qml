import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: root
    visible: true
    width: 900
    height: 650
    title: "Typography Editing"
    color: theme.tokens.colors.window
    function describe(item) {
        let point = item.mapToItem(root.contentItem, 0, 0);
        let positions = [];
        if (item.length < 64) {
            for (let i = 0; i <= item.length; ++i) {
                let rect = item.positionToRectangle(i);
                positions.push({x: rect.x, y: rect.y, height: rect.height});
            }
        }
        return {text: item.text, selected: item.selectedText, cursor: item.cursorPosition,
            start: item.selectionStart, end: item.selectionEnd, focused: item.activeFocus,
            x: point.x, y: point.y, width: item.width, height: item.height,
            lineCount: item.lineCount, contentWidth: item.contentWidth, contentHeight: item.contentHeight,
            rtl: item.isRightToLeft(0, item.length), alignment: item.effectiveHorizontalAlignment,
            positions: positions, cursorRectangle: {x: item.cursorRectangle.x, y: item.cursorRectangle.y,
                width: item.cursorRectangle.width, height: item.cursorRectangle.height}};
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 20
        spacing: 10
        RowLayout {
            Label { text: "Bold 中文"; font: sampleFonts.bold; color: theme.tokens.colors.text }
            Label { text: "Italic café"; font: sampleFonts.italic; color: theme.tokens.colors.text }
            Label { text: "Bold italic"; font: sampleFonts.boldItalic; color: theme.tokens.colors.text }
        }
        Label { id: emoji; text: "👩🏽‍💻 🫩 🫪"; font.family: theme.editorFont.family; font.pixelSize: 28 }
        TextArea {
            id: editor
            Layout.fillWidth: true
            Layout.preferredHeight: 50
            font: theme.editorFont
            text: "a\u0301👩🏽‍💻中"
            Accessible.name: "Grapheme sample"
            selectByMouse: true
        }
        TextArea {
            id: rtl
            Layout.fillWidth: true
            Layout.preferredHeight: 60
            font: theme.editorFont
            text: "العربية שלום 123"
            Accessible.name: "RTL paragraph"
            selectByMouse: true
        }
        TextArea {
            id: mixed
            Layout.fillWidth: true
            Layout.preferredHeight: 60
            font: theme.editorFont
            text: "ABC العربية 123 שלום XYZ"
            Accessible.name: "Mixed direction paragraph"
            selectByMouse: true
        }
        ScrollView {
            id: scroll
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            TextArea {
                id: wrapped
                font: theme.editorFont
                text: ("Paragraph 中文 العربية שלום 123. ").repeat(30) + "\n" + ("unbroken").repeat(40)
                Accessible.name: "Wrapped document"
                wrapMode: TextEdit.Wrap
                selectByMouse: true
            }
        }
    }
    Timer {
        interval: 60; running: true; repeat: true
        onTriggered: {
            let basic = root.describe(editor);
            let glyphs = emoji.mapToItem(root.contentItem, 0, 0);
            let view = scroll.mapToItem(root.contentItem, 0, 0);
            observer.record({text: editor.text, selected: editor.selectedText,
                cursor: editor.cursorPosition, start: editor.selectionStart, end: editor.selectionEnd,
                focused: editor.activeFocus, editor: basic,
                emoji: {x: glyphs.x, y: glyphs.y, width: emoji.width, height: emoji.height},
                editors: {rtl: root.describe(rtl), mixed: root.describe(mixed), wrapped: root.describe(wrapped)},
                viewport: {x: view.x, y: view.y, width: scroll.width, height: scroll.height,
                    contentY: scroll.contentItem.contentY, contentHeight: scroll.contentItem.contentHeight},
                screenScale: Screen.devicePixelRatio});
        }
    }
}
