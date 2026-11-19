import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var focusControls: [chooseButton, clearButton]
    clip: true
    contentWidth: availableWidth

    function diagnostics() {
        return {choose: settingsWindow.box(chooseButton), clear: settingsWindow.box(clearButton),
                busy: wallpaper.busy, message: result.text, image_ready: preview.status === Image.Ready,
                chooser_visible: chooser.visible}
    }

    Dialogs.FileDialog {
        id: chooser
        title: "Choose Wallpaper"
        parentWindow: root.settingsWindow
        currentFolder: wallpaper.homeFolder
        nameFilters: ["Images (*.png *.jpg *.jpeg *.webp *.PNG *.JPG *.JPEG *.WEBP)", "All files (*)"]
        onAccepted: wallpaper.choose(selectedFile)
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: "Wallpaper"
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        Rectangle {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Layout.preferredHeight: 160
            radius: theme.tokens.radius.medium
            color: "#1a1a1a"
            clip: true
            Image {
                id: preview
                anchors.fill: parent
                source: root.visible ? wallpaper.source : ""
                asynchronous: true
                cache: false
                fillMode: Image.PreserveAspectCrop
                sourceSize.width: 640
                sourceSize.height: 480
                Accessible.name: "Wallpaper preview"
            }
        }
        RowLayout {
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Button {
                id: chooseButton
                text: "Choose Image…"
                enabled: !wallpaper.busy
                onClicked: chooser.open()
            }
            Button {
                id: clearButton
                text: "Use Default"
                enabled: !wallpaper.busy && wallpaper.configured
                onClicked: wallpaper.clear()
            }
        }
        Label {
            id: result
            visible: text.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: wallpaper.busy ? "Importing image…" : wallpaper.message
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: wallpaper.busy ? theme.tokens.colors.muted : theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
