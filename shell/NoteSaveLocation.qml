import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma
import "../files" as Files

ComboBox {
    id: control
    required property var favorites
    required property string folder
    required property string otherLabel
    required property bool compact
    readonly property var colors: theme.tokens.colors
    readonly property bool showHover: enabled && hovered && !down
    hoverEnabled: true
    signal picked(string path)
    signal browse()

    // A custom location stays selectable even when collapsed. The path is
    // authoritative since a nested directory can have the same name as a favorite.
    model: {
        const choices = compact ? favorites.filter(p =>
            ["Home", "Desktop", "Documents", "Downloads"].includes(p.icon)) : favorites.slice()
        if (folder && !choices.some(p => p.path === folder))
            choices.unshift({ path: folder, label: folder.split("/").pop() || "/", icon: "Folder" })
        choices.push({ path: "", label: otherLabel, icon: "Folder" })
        return choices
    }
    textRole: "label"
    valueRole: "path"
    currentIndex: model.findIndex(p => p.path === folder)
    onActivated: index => {
        const path = model[index].path
        if (path) picked(path)
        else browse()
    }
    leftPadding: 9
    rightPadding: 32
    background: Rectangle {
        radius: theme.tokens.radius.medium
        color: control.down ? control.colors.selection
            : control.showHover ? control.colors.header : control.colors.surface
        border.color: control.visualFocus ? control.colors.focus
            : control.showHover ? control.colors.muted : control.colors.border
        border.width: control.visualFocus || theme.highContrast ? 2 : 1
    }
    contentItem: RowLayout {
        Image { source: "../ui/icons/folder.png"; sourceSize: Qt.size(18, 18) }
        Label {
            Layout.fillWidth: true
            text: control.displayText
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
        }
    }
    indicator: Rectangle {
        anchors.right: parent.right
        anchors.rightMargin: 4
        anchors.verticalCenter: parent.verticalCenter
        width: 20
        height: 20
        radius: 6
        color: control.down ? control.colors.accentPressed
            : control.showHover ? Qt.tint(control.colors.accent, Qt.alpha(control.colors.onAccent, 0.10))
            : control.colors.accent
        Repeater {
            model: [-1, 1]
            Luma.SubmenuChevron {
                required property int modelData
                anchors.centerIn: parent
                anchors.verticalCenterOffset: modelData * 4
                rotation: modelData * 90
                scale: 0.78
                ink: control.colors.onAccent
            }
        }
    }
    delegate: ItemDelegate {
        id: choice
        required property int index
        required property var modelData
        objectName: "noteSaveChoice" + modelData.icon
        width: ListView.view.width
        height: control.compact ? 26 : 29
        highlighted: control.highlightedIndex === index
        Accessible.name: modelData.label
        background: Rectangle {
            color: choice.highlighted ? control.colors.accent : "transparent"
            radius: 6
        }
        contentItem: RowLayout {
            Files.PlaceSymbol {
                location: choice.modelData.icon
                ink: choice.highlighted ? control.colors.onAccent : control.colors.accent
            }
            Label {
                Layout.fillWidth: true
                text: choice.modelData.label
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                color: choice.highlighted ? control.colors.onAccent : control.colors.text
            }
            Label {
                text: "✓"
                visible: choice.modelData.path === control.folder
                color: choice.highlighted ? control.colors.onAccent : control.colors.accent
            }
        }
    }
    popup: Popup {
        // A window-modal dialog owns the input grab. Keep this menu on its surface.
        popupType: Popup.Item
        y: control.compact ? (control.height - height) / 2 : control.height + 3
        margins: 6
        width: control.width
        padding: 5
        implicitHeight: Math.min(control.Window.height - 12, contentItem.contentHeight + padding * 2)
        background: Rectangle {
            radius: theme.tokens.radius.control
            color: control.colors.surface
            border.color: control.colors.border
        }
        contentItem: ListView {
            clip: true
            model: control.delegateModel
            currentIndex: control.highlightedIndex
            ScrollBar.vertical: ScrollBar {}
        }
    }
}
