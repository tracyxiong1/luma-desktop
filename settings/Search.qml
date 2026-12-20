import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var focusControls: [desktopLocation, documentsLocation, downloadsLocation, keepIndex]
    contentWidth: availableWidth
    clip: true

    function diagnostics() {
        return {
            desktop: settingsWindow.box(desktopLocation),
            documents: settingsWindow.box(documentsLocation),
            downloads: settingsWindow.box(downloadsLocation),
            keep_index: settingsWindow.box(keepIndex),
            keeps_index: searchLocations.keepIndex,
            locations: searchLocations.enabledLocations,
            message: searchLocations.message
        }
    }

    component LocationToggle: CheckBox {
        required property string location
        checked: searchLocations.enabledLocations.includes(location)
        Accessible.description: "Include this folder when searching for filenames and document text."
        nextCheckState: function() {
            searchLocations.setIncluded(location, !checked)
            return searchLocations.enabledLocations.includes(location) ? Qt.Checked : Qt.Unchecked
        }
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: "Search"
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: "Choose the folders Launcher searches for filenames and document text."
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Pane {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            padding: theme.tokens.space.section
            background: Rectangle {
                radius: theme.tokens.radius.large
                color: theme.tokens.colors.surface
                border.color: theme.tokens.colors.border
            }
            ColumnLayout {
                anchors.fill: parent
                spacing: theme.tokens.space.md
                LocationToggle { id: desktopLocation; location: "desktop"; text: "Desktop" }
                LocationToggle { id: documentsLocation; location: "documents"; text: "Documents" }
                LocationToggle { id: downloadsLocation; location: "downloads"; text: "Downloads" }
            }
        }
        CheckBox {
            id: keepIndex
            Layout.leftMargin: theme.tokens.space.page
            text: "Keep a document index between searches"
            checked: searchLocations.keepIndex
            Accessible.description: "Save document text in this session profile to speed up future searches."
            nextCheckState: function() {
                searchLocations.setKeepIndex(!checked)
                return searchLocations.keepIndex ? Qt.Checked : Qt.Unchecked
            }
        }
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: "Stores searchable document text in this session profile. Turn this off to remove the saved index."
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Label {
            visible: text.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: searchLocations.message
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
