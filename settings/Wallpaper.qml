import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var focusControls: [outputChoice, chooseButton, fitChoice, clearButton, tideButton,
                                          wallpaperClick, showItems, itemOrder, showCalendar]
    property alias chooseImage: chooseButton
    property alias desktopItems: showItems
    property alias desktopItemOrder: itemOrder
    property alias calendar: showCalendar
    property alias wallpaperClickControl: wallpaperClick
    readonly property var wallpaper: {
        const displays = wallpapers.displays
        return displays.length > 0 && outputChoice.currentIndex >= 0
            ? wallpapers.get(outputChoice.currentValue) : null
    }
    clip: true
    contentWidth: availableWidth

    function diagnostics() {
        return {labels: [chooseButton.text, clearButton.text, tideButton.text, wallpaperClickLabel.text,
                         showItems.text, itemOrderLabel.text, showCalendar.text],
                fit_labels: fitChoice.model.map(row => row.label), click_labels: wallpaperClick.model.map(row => row.text),
                order_labels: itemOrder.model.map(row => row.text), output_labels: outputChoice.model.map(row => row.label),
                tide: settingsWindow.box(tideButton), choose: settingsWindow.box(chooseButton), clear: settingsWindow.box(clearButton),
                busy: !!wallpaper && wallpaper.busy, message: result.text, image_ready: preview.status === Image.Ready,
                using_default: preview.usingDefault,
                output_choice: settingsWindow.box(outputChoice), output_names: outputChoice.model.map(row => row.name),
                selected_output: outputChoice.currentValue || "", output_popup: outputChoice.popup.visible,
                fit_choice: settingsWindow.box(fitChoice), image_fit: wallpaper ? wallpaper.imageFit : "",
                visible_fit: fitChoice.currentValue, fit_popup_opened: fitChoice.popup.opened,
                visible_click: wallpaperClick.currentValue, visible_order: itemOrder.currentValue,
                wallpaper_click: theme.wallpaperClick, wallpaper_click_control: settingsWindow.box(wallpaperClick),
                wallpaper_click_popup: wallpaperClick.popup.visible, wallpaper_click_highlighted: wallpaperClick.highlightedIndex,
                click_elided: wallpaperClick.popup.visible && wallpaperClick.popup.contentItem.currentItem
                    ? wallpaperClick.popup.contentItem.currentItem.contentItem.truncated : null,
                preview: settingsWindow.box(previewFrame),
                chooser_visible: chooser.visible, desktop_items: settingsWindow.box(showItems),
                desktop_item_order: theme.desktopItemOrder, desktop_item_order_control: settingsWindow.box(itemOrder),
                desktop_item_order_popup: itemOrder.popup.visible, desktop_item_order_highlighted: itemOrder.highlightedIndex,
                items_shown: desktopItemsPreference.shown, desktop_calendar: settingsWindow.box(showCalendar),
                calendar_shown: desktopCalendarPreference.shown}
    }

    Dialogs.FileDialog {
        id: chooser
        property var target: null
        title: qsTr("Choose Wallpaper")
        parentWindow: root.settingsWindow
        currentFolder: wallpapers.homeFolder
        nameFilters: [qsTr("Images (*.png *.jpg *.jpeg *.webp *.PNG *.JPG *.JPEG *.WEBP)"), qsTr("All files (*)")]
        onAccepted: {
            if (target && wallpapers.get(target.name) === target)
                target.choose(selectedFile)
            target = null
        }
        onRejected: target = null
    }

    component WallpaperButton: Button {
        implicitHeight: Math.max(26, contentItem.implicitHeight + 8)
        Layout.alignment: Qt.AlignHCenter | Qt.AlignVCenter
        horizontalPadding: 10
        opacity: enabled || theme.highContrast ? 1 : 0.58
        background: Rectangle {
            radius: 7
            color: parent.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
            border.width: parent.visualFocus ? 2 : 1
            border.color: parent.visualFocus ? theme.tokens.colors.focus
                : theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.17)
        }
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: qsTr("Wallpaper")
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        PreferenceChoice {
            id: outputChoice
            Layout.leftMargin: theme.tokens.space.page
            visible: model.length > 1
            enabled: !chooser.visible
            model: wallpapers.displays.map(row => ({name: row.name, label: qsTranslate("Displays", row.label)}))
            textRole: "label"
            valueRole: "name"
            Accessible.name: qsTr("Wallpaper display")
        }
        Item {
            id: previewArea
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Layout.preferredHeight: root.settingsWindow.height >= 540 ? 198 : 160
            readonly property bool dark: theme.scheme === "dark"
            readonly property int stand: 26
            // Keep the simulated display outside the wallpaper's sampling area.
            Rectangle {
                anchors.horizontalCenter: previewFrame.horizontalCenter
                anchors.top: previewFrame.bottom
                width: Math.min(48, previewFrame.width * 0.32)
                height: previewArea.stand
                gradient: Gradient {
                    GradientStop { position: 0; color: "#555860" }
                    GradientStop { position: 0.45; color: "#a4a7af" }
                    GradientStop { position: 0.9; color: "#d9dce2" }
                    GradientStop { position: 1; color: "#92969d" }
                }
            }
            Rectangle {
                anchors.horizontalCenter: previewFrame.horizontalCenter
                y: previewFrame.y + previewFrame.height + previewArea.stand - 2
                width: Math.min(76, previewFrame.width * 0.50)
                height: 4
                radius: 2
                gradient: Gradient {
                    GradientStop { position: 0; color: "#e4e7ed" }
                    GradientStop { position: 1; color: "#777b85" }
                }
            }
            Repeater {
                model: theme.highContrast ? 0 : 5
                Rectangle {
                    required property int index
                    anchors.fill: previewFrame
                    anchors.margins: -6 - index
                    transform: Translate { y: 2 }
                    radius: 10 + index
                    color: "#0a1020"
                    opacity: (5 - index) * 0.022
                }
            }
            Rectangle {
                anchors.fill: previewFrame
                anchors.margins: -6
                radius: 10
                color: "#17181b"
                border.color: theme.highContrast ? theme.tokens.colors.text
                    : previewArea.dark ? "#858790" : "#54565c"
            }
            Rectangle {
                id: previewFrame
                readonly property real displayWidth: root.wallpaper ? Math.max(1, root.wallpaper.output.width) : 4
                readonly property real displayHeight: root.wallpaper ? Math.max(1, root.wallpaper.output.height) : 3
                readonly property real previewScale: Math.max(0, Math.min((previewArea.width - 20) / displayWidth,
                    (previewArea.height - previewArea.stand - 12) / displayHeight))
                anchors.horizontalCenter: parent.horizontalCenter
                y: Math.round((previewArea.height - previewArea.stand - height) / 2)
                width: displayWidth * previewScale
                height: displayHeight * previewScale
                color: preview.backdrop
                Luma.WallpaperImage {
                    id: preview
                    anchors.fill: parent
                    customSource: root.wallpaper ? root.wallpaper.source : ""
                    loadImage: root.visible && !!root.wallpaper
                    placement: root.wallpaper ? root.wallpaper.imageFit : "fill"
                    asynchronous: true
                    sourceSize.width: 640
                    sourceSize.height: 480
                    Accessible.name: qsTr("Wallpaper preview")
                }
            }
        }
        GridLayout {
            Layout.alignment: Qt.AlignHCenter
            columns: root.availableWidth - 2 * theme.tokens.space.page >= chooseButton.implicitWidth + clearButton.implicitWidth
                + fitChoice.implicitWidth + tideButton.implicitWidth + 3 * columnSpacing ? 4 : 2
            columnSpacing: theme.tokens.space.md
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            WallpaperButton {
                id: chooseButton
                text: qsTr("Choose Image…")
                enabled: !!root.wallpaper && !root.wallpaper.busy
                onClicked: {
                    chooser.target = root.wallpaper
                    chooser.open()
                }
            }
            PreferenceChoice {
                id: fitChoice
                Layout.alignment: Qt.AlignHCenter
                opacity: enabled || theme.highContrast ? 1 : 0.58
                textRole: "label"
                valueRole: "value"
                model: [{label: qsTr("Fill"), value: "fill"}, {label: qsTr("Fit"), value: "fit"},
                        {label: qsTr("Stretch"), value: "stretch"}]
                currentIndex: savedIndex(root.wallpaper ? root.wallpaper.imageFit : "fill")
                enabled: !!root.wallpaper && root.wallpaper.configured && !preview.usingDefault
                         && !root.wallpaper.busy && !chooser.visible
                Accessible.name: qsTr("Wallpaper scaling")
                onActivated: root.wallpaper.setImageFit(currentValue)
            }
            WallpaperButton {
                id: clearButton
                text: qsTr("Use Default")
                icon.source: preview.defaultSource
                icon.color: "transparent"
                icon.width: 48
                icon.height: 30
                enabled: !!root.wallpaper && !root.wallpaper.busy && root.wallpaper.configured
                onClicked: root.wallpaper.clear()
            }
            WallpaperButton {
                id: tideButton
                text: qsTr("Tide")
                icon.source: Qt.resolvedUrl("../ui/wallpapers/tide.png")
                icon.color: "transparent"
                icon.width: 48
                icon.height: 30
                enabled: !!root.wallpaper && !root.wallpaper.busy && !chooser.visible
                onClicked: root.wallpaper.choose(icon.source)
            }
        }
        Label {
            id: result
            visible: text.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: !root.wallpaper ? "" : root.wallpaper.busy ? qsTr("Importing image…")
                  : qsTr(root.wallpaper.message) || (root.wallpaper.configured && preview.usingDefault
                      ? qsTr("The saved image could not be read.") : "")
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: root.wallpaper && root.wallpaper.busy ? theme.tokens.colors.muted : theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        PreferenceGroup {
            GridLayout {
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                Layout.topMargin: 8
                Layout.bottomMargin: 8
                columns: width >= wallpaperClickLabel.implicitWidth + wallpaperClick.implicitWidth + columnSpacing ? 2 : 1
                columnSpacing: theme.tokens.space.md
                Label {
                    id: wallpaperClickLabel
                    Layout.fillWidth: true
                    text: qsTr("Click wallpaper to show desktop")
                }
                PreferenceChoice {
                    id: wallpaperClick
                    Layout.alignment: Qt.AlignRight
                    model: [{text: qsTr("Off"), value: "off"},
                            {text: qsTr("Always"), value: "always"},
                            {text: qsTr("Only in Grouped Work"), value: "grouped_work"}]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: savedIndex(theme.wallpaperClick)
                    Accessible.name: wallpaperClickLabel.text
                    Accessible.description: qsTr("Click an empty part of the desktop again to restore the hidden windows.")
                    Accessible.onPressAction: popup.open()
                    onHighlightedIndexChanged: if (popup.visible) Qt.callLater(root.settingsWindow.record)
                    onActivated: index => {
                        if (!theme.chooseWallpaperClick(valueAt(index)))
                            currentIndex = Qt.binding(() => savedIndex(theme.wallpaperClick))
                    }
                    Connections {
                        target: wallpaperClick.popup
                        function onOpened() { root.settingsWindow.record() }
                        function onClosed() { root.settingsWindow.record() }
                    }
                    Connections {
                        target: theme
                        function onChanged() { Qt.callLater(root.settingsWindow.record) }
                    }
                }
            }
            Label {
                visible: theme.error.length > 0
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                text: theme.error
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.errorStrong
                Accessible.role: Accessible.AlertMessage
            }
            PreferenceToggle {
                id: showItems
                text: qsTr("Show Desktop Items")
                Accessible.description: desktopFolderHint.text
                checkable: true
                checked: desktopItemsPreference.shown
                nextCheckState: function() {
                    desktopItemsPreference.setShown(!desktopItemsPreference.shown)
                    return desktopItemsPreference.shown ? Qt.Checked : Qt.Unchecked
                }
            }
            Label {
                id: desktopFolderHint
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                Layout.topMargin: 3
                Layout.bottomMargin: 8
                text: qsTr("With icons hidden, choose Go → Desktop from the desktop or Files.")
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.muted
                font.pixelSize: theme.tokens.font.small
                Accessible.ignored: true
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                implicitHeight: 1
                color: theme.highContrast ? theme.tokens.colors.border : Qt.alpha(theme.tokens.colors.text, 0.10)
            }
            GridLayout {
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                Layout.topMargin: 8
                Layout.bottomMargin: 8
                columns: width >= itemOrderLabel.implicitWidth + itemOrder.implicitWidth + columnSpacing ? 2 : 1
                columnSpacing: theme.tokens.space.sm
                Label { id: itemOrderLabel; Layout.fillWidth: true; text: qsTr("Sort Desktop Items") }
                PreferenceChoice {
                    id: itemOrder
                    Layout.alignment: Qt.AlignRight
                    model: [{text: qsTr("Name"), value: "name"},
                            {text: qsTr("Newest first"), value: "modified"},
                            {text: qsTr("Largest first"), value: "size"},
                            {text: qsTr("File extension"), value: "extension"}]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: savedIndex(theme.desktopItemOrder)
                    Accessible.name: itemOrderLabel.text
                    Accessible.onPressAction: popup.open()
                    onHighlightedIndexChanged: if (popup.visible) Qt.callLater(root.settingsWindow.record)
                    onActivated: index => {
                        if (!theme.chooseDesktopItemOrder(valueAt(index)))
                            currentIndex = Qt.binding(() => savedIndex(theme.desktopItemOrder))
                    }
                    Connections {
                        target: itemOrder.popup
                        function onOpened() { root.settingsWindow.record() }
                        function onClosed() { root.settingsWindow.record() }
                    }
                    Connections {
                        target: theme
                        function onChanged() { Qt.callLater(root.settingsWindow.record) }
                    }
                }
            }
            Label {
                visible: text.length > 0
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                text: qsTr(desktopItemsPreference.message)
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.errorStrong
                Accessible.role: Accessible.AlertMessage
            }
            PreferenceToggle {
                id: showCalendar
                text: qsTr("Show Calendar Widget")
                checked: desktopCalendarPreference.shown
                nextCheckState: function() {
                    desktopCalendarPreference.setShown(!desktopCalendarPreference.shown)
                    return desktopCalendarPreference.shown ? Qt.Checked : Qt.Unchecked
                }
            }
            Label {
                visible: text.length > 0
                Layout.fillWidth: true
                Layout.leftMargin: 14
                Layout.rightMargin: 14
                text: qsTr(desktopCalendarPreference.message)
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                color: theme.tokens.colors.errorStrong
                Accessible.role: Accessible.AlertMessage
            }
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
