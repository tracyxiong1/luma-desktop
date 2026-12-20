import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import "../ui/Luma" as Luma

ScrollView {
    id: root
    required property var settingsWindow
    readonly property var focusControls: [outputChoice, chooseButton, clearButton, fitChoice,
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
        return {choose: settingsWindow.box(chooseButton), clear: settingsWindow.box(clearButton),
                busy: !!wallpaper && wallpaper.busy, message: result.text, image_ready: preview.status === Image.Ready,
                using_default: preview.usingDefault,
                output_choice: settingsWindow.box(outputChoice), output_names: outputChoice.model.map(row => row.name),
                selected_output: outputChoice.currentValue || "", output_popup: outputChoice.popup.visible,
                fit_choice: settingsWindow.box(fitChoice), image_fit: wallpaper ? wallpaper.imageFit : "",
                visible_fit: fitChoice.currentValue, fit_popup_opened: fitChoice.popup.opened,
                wallpaper_click: theme.wallpaperClick, wallpaper_click_control: settingsWindow.box(wallpaperClick),
                wallpaper_click_popup: wallpaperClick.popup.visible, wallpaper_click_highlighted: wallpaperClick.highlightedIndex,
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
        title: "Choose Wallpaper"
        parentWindow: root.settingsWindow
        currentFolder: wallpapers.homeFolder
        nameFilters: ["Images (*.png *.jpg *.jpeg *.webp *.PNG *.JPG *.JPEG *.WEBP)", "All files (*)"]
        onAccepted: {
            if (target && wallpapers.get(target.name) === target)
                target.choose(selectedFile)
            target = null
        }
        onRejected: target = null
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: theme.tokens.space.section
        Item { Layout.preferredHeight: theme.tokens.space.xs }
        Label {
            Layout.leftMargin: theme.tokens.space.page
            text: "Wallpaper"
            visible: settingsWindow.compactNavigation
            Accessible.role: Accessible.Heading
            font.pixelSize: theme.tokens.font.page
            font.bold: true
        }
        ComboBox {
            id: outputChoice
            Layout.leftMargin: theme.tokens.space.page
            visible: model.length > 1
            enabled: !chooser.visible
            model: wallpapers.displays
            textRole: "label"
            valueRole: "name"
            Accessible.name: "Wallpaper display"
        }
        Rectangle {
            id: previewArea
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Layout.preferredHeight: 160
            radius: theme.tokens.radius.medium
            color: theme.tokens.colors.surface
            clip: true
            Rectangle {
                id: previewFrame
                readonly property real displayWidth: root.wallpaper ? Math.max(1, root.wallpaper.output.width) : 4
                readonly property real displayHeight: root.wallpaper ? Math.max(1, root.wallpaper.output.height) : 3
                readonly property real previewScale: Math.min(previewArea.width / displayWidth, previewArea.height / displayHeight)
                anchors.centerIn: parent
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
                    Accessible.name: "Wallpaper preview"
                }
            }
        }
        RowLayout {
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            Button {
                id: chooseButton
                text: "Choose Image…"
                enabled: !!root.wallpaper && !root.wallpaper.busy
                onClicked: {
                    chooser.target = root.wallpaper
                    chooser.open()
                }
            }
            Button {
                id: clearButton
                text: "Use Default"
                enabled: !!root.wallpaper && !root.wallpaper.busy && root.wallpaper.configured
                onClicked: root.wallpaper.clear()
            }
            ComboBox {
                id: fitChoice
                textRole: "label"
                valueRole: "value"
                model: [{label: "Fill", value: "fill"}, {label: "Fit", value: "fit"},
                        {label: "Stretch", value: "stretch"}]
                currentIndex: indexOfValue(root.wallpaper ? root.wallpaper.imageFit : "fill")
                enabled: !!root.wallpaper && root.wallpaper.configured && !preview.usingDefault
                         && !root.wallpaper.busy && !chooser.visible
                Accessible.name: "Wallpaper scaling"
                onActivated: root.wallpaper.setImageFit(currentValue)
            }
        }
        Label {
            id: result
            visible: text.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: !root.wallpaper ? "" : root.wallpaper.busy ? "Importing image…"
                  : root.wallpaper.message || (root.wallpaper.configured && preview.usingDefault
                      ? "The saved image could not be read." : "")
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: root.wallpaper && root.wallpaper.busy ? theme.tokens.colors.muted : theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        GridLayout {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            columns: width >= wallpaperClickLabel.implicitWidth + wallpaperClick.implicitWidth + columnSpacing ? 2 : 1
            columnSpacing: theme.tokens.space.md
            Label {
                id: wallpaperClickLabel
                text: qsTr("Click wallpaper to show desktop")
            }
            ComboBox {
                id: wallpaperClick
                model: [{text: qsTr("Off"), value: "off"},
                        {text: qsTr("Always"), value: "always"},
                        {text: qsTr("Only in Grouped Work"), value: "grouped_work"}]
                textRole: "text"
                valueRole: "value"
                currentIndex: indexOfValue(theme.wallpaperClick)
                Accessible.name: wallpaperClickLabel.text
                Accessible.description: qsTr("Click an empty part of the desktop again to restore the hidden windows.")
                Accessible.onPressAction: popup.open()
                onHighlightedIndexChanged: if (popup.visible) Qt.callLater(root.settingsWindow.record)
                onActivated: index => {
                    if (!theme.chooseWallpaperClick(valueAt(index)))
                        currentIndex = Qt.binding(() => indexOfValue(theme.wallpaperClick))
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
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: theme.error
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        CheckBox {
            id: showItems
            Layout.leftMargin: theme.tokens.space.page
            text: "Show Desktop Items"
            checkable: true
            checked: desktopItemsPreference.shown
            nextCheckState: function() {
                desktopItemsPreference.setShown(!desktopItemsPreference.shown)
                return desktopItemsPreference.shown ? Qt.Checked : Qt.Unchecked
            }
        }
        GridLayout {
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            columns: width >= itemOrderLabel.implicitWidth + itemOrder.implicitWidth + columnSpacing ? 2 : 1
            columnSpacing: theme.tokens.space.sm
            Label { id: itemOrderLabel; text: qsTr("Sort Desktop Items") }
            ComboBox {
                id: itemOrder
                model: [{text: qsTr("Name"), value: "name"},
                        {text: qsTr("Newest first"), value: "modified"},
                        {text: qsTr("Largest first"), value: "size"},
                        {text: qsTr("File extension"), value: "extension"}]
                textRole: "text"
                valueRole: "value"
                currentIndex: indexOfValue(theme.desktopItemOrder)
                Accessible.name: itemOrderLabel.text
                Accessible.onPressAction: popup.open()
                onHighlightedIndexChanged: if (popup.visible) Qt.callLater(root.settingsWindow.record)
                onActivated: index => {
                    if (!theme.chooseDesktopItemOrder(valueAt(index)))
                        currentIndex = Qt.binding(() => indexOfValue(theme.desktopItemOrder))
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
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: desktopItemsPreference.message
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        CheckBox {
            id: showCalendar
            Layout.leftMargin: theme.tokens.space.page
            text: "Show Calendar Widget"
            checked: desktopCalendarPreference.shown
            nextCheckState: function() {
                desktopCalendarPreference.setShown(!desktopCalendarPreference.shown)
                return desktopCalendarPreference.shown ? Qt.Checked : Qt.Unchecked
            }
        }
        Label {
            visible: text.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: theme.tokens.space.page
            Layout.rightMargin: theme.tokens.space.page
            text: desktopCalendarPreference.message
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.errorStrong
            Accessible.role: Accessible.AlertMessage
        }
        Item { Layout.preferredHeight: theme.tokens.space.section }
    }
}
