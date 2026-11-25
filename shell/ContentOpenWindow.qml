import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

Window {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    required property var controller
    title: controller.desktopItem ? "Luma Desktop Open With"
        : controller.searchResult ? "Luma Search Open With" : "Luma Open With"
    visible: controller.opened
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint
    width: 600
    height: controller.revealingItem ? 252 : 500
    color: theme.tokens.colors.panel
    property bool initialRevealFocusPending: false
    function focusInitialReveal() {
        if (!visible || !active || !initialRevealFocusPending || !openButton.enabled) return
        initialRevealFocusPending = false
        if (itemPath.activeFocus) openButton.forceActiveFocus(Qt.OtherFocusReason)
    }
    Component.onCompleted: controller.bindWindow(root)
    onVisibleChanged: {
        initialRevealFocusPending = visible && controller.revealingItem
        if (initialRevealFocusPending)
            itemPath.forceActiveFocus(Qt.OtherFocusReason)
        else if (visible && controller.searchResult)
            applications.forceActiveFocus(Qt.OtherFocusReason)
        focusInitialReveal()
    }
    onActiveChanged: focusInitialReveal()
    onClosing: function(event) { event.accepted = false; controller.cancel(); }
    Shortcut { sequence: "Escape"; onActivated: controller.cancel() }
    Timer {
        interval: 100; repeat: true; running: root.visible
        onTriggered: {
            const p = openButton.mapToItem(root.contentItem, 0, 0)
            const c = cancelButton.mapToItem(root.contentItem, 0, 0)
            const d = defaultButton.mapToItem(root.contentItem, 0, 0)
            const handlers = []
            for (let item of applications.contentItem.children) {
                if (item.objectName && item.objectName.indexOf("content-handler-") === 0) {
                    const point = item.mapToItem(root.contentItem, 0, 0)
                    handlers.push({index:item.index,x:point.x,y:point.y,width:item.width,height:item.height})
                }
            }
            root.controller.recordUi({defaults:{x:d.x,y:d.y,width:defaultButton.width,height:defaultButton.height,enabled:defaultButton.enabled},handlers:handlers,request:root.controller.requestKey,open: {x:p.x,y:p.y,width:openButton.width,height:openButton.height,enabled:openButton.enabled,focused:openButton.activeFocus},cancel:{x:c.x,y:c.y,width:cancelButton.width,height:cancelButton.height},visible:root.visible,filesText:root.controller.files})
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 10
        Label { text: root.controller.revealingItem ? "Show in Files" : root.controller.dockAppName ? "Open in " + root.controller.dockAppName : root.controller.folder ? "Open Folder" : "Open With"; textFormat: Text.PlainText; font.pixelSize: 22; color: theme.tokens.colors.text }
        Label { visible: !root.controller.dockAppName; text: root.controller.revealingItem ? "Open the containing folder and select this item." : root.controller.folder ? "Open this folder in Files." : "Choose an application for these files."; color: theme.tokens.colors.text }
        ScrollView {
            Layout.fillWidth: true
            Layout.preferredHeight: 84
            clip: true
            TextArea {
                id: itemPath
                text: root.controller.files
                readOnly: true
                textFormat: TextEdit.PlainText
                wrapMode: TextEdit.WrapAnywhere
                selectByMouse: true
                Accessible.name: root.controller.revealingItem ? "Selected item" : root.controller.folder ? "Selected folder" : "Selected files"
            }
        }
        ListView {
            id: applications
            visible: !root.controller.revealingItem
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: root.controller.handlers
            currentIndex: root.controller.selected
            keyNavigationEnabled: true
            activeFocusOnTab: true
            Accessible.role: Accessible.List
            Accessible.name: "Applications that can open the selection"
            Accessible.description: "Press Enter to focus " + openButton.text + ", then press Enter again to confirm."
            property int confirmationKey: 0
            onActiveFocusChanged: if (!activeFocus) confirmationKey = 0
            Keys.onPressed: function(event) {
                if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                event.accepted = true
                if (!event.isAutoRepeat && openButton.enabled) confirmationKey = event.key
            }
            Keys.onReleased: function(event) {
                if (event.key !== Qt.Key_Return && event.key !== Qt.Key_Enter) return
                event.accepted = true
                if (event.isAutoRepeat) return
                const ready = confirmationKey === event.key && openButton.enabled
                confirmationKey = 0
                if (ready) openButton.forceActiveFocus()
            }
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                objectName: "content-handler-" + index
                width: ListView.view.width
                text: modelData.name + (modelData.default && !root.controller.folder ? " (Default)" : "")
                highlighted: root.controller.selected === index
                enabled: !root.controller.busy
                Accessible.role: Accessible.ListItem
                Accessible.name: text
                Accessible.focusable: true
                Accessible.selectable: true
                Accessible.selected: highlighted
                Accessible.onPressAction: if (enabled) root.controller.choose(index)
                onClicked: root.controller.choose(index)
                contentItem: Label {
                    text: parent.text
                    textFormat: Text.PlainText
                    color: parent.highlighted && !parent.down ? parent.palette.highlightedText : parent.palette.text
                    elide: Text.ElideRight
                    Accessible.ignored: true
                }
            }
            onCurrentIndexChanged: if (currentIndex !== root.controller.selected && activeFocus) root.controller.choose(currentIndex)
            ScrollBar.vertical: ScrollBar {}
        }
        Label { Layout.fillWidth: true; text: root.controller.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: theme.tokens.colors.text }
        Label {
            Layout.fillWidth: true
            visible: !root.controller.revealingItem
            text: root.controller.defaultApplications.fileTypes ? "Default for: " + root.controller.defaultApplications.fileTypes : ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            ToolTip.visible: typeHover.hovered
            ToolTip.text: text
            HoverHandler { id: typeHover }
            color: theme.tokens.colors.text
        }
        Label { Layout.fillWidth: true; visible: !root.controller.revealingItem && text.length > 0; text: root.controller.defaultApplications.message; textFormat: Text.PlainText; wrapMode: Text.WordWrap; color: theme.tokens.colors.text }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            Button { id: defaultButton; text: "Set as Default"; visible: !root.controller.revealingItem && !root.controller.dockAppName; enabled: visible && root.controller.ready && !root.controller.busy && !root.controller.target.default && root.controller.defaultApplications.canSave; onClicked: root.controller.defaultApplications.save() }
            Button { id: cancelButton; text: "Cancel"; onClicked: root.controller.cancel() }
            Button {
                id: openButton
                objectName: "content-open-confirm"
                text: root.controller.revealingItem ? "Show in Files" : "Open"
                enabled: root.controller.ready
                property string launchTarget: root.controller.target.desktop_id || ""
                property string launchFingerprint: root.controller.target.entry_fingerprint || ""
                property string launchOwnerKey: "content:" + root.controller.requestKey + ":" + launchTarget
                property string launchContentRequest: root.controller.requestKey
                property string activationHandle: ""
                property int activationKey: 0
                function cancel() { if (activationHandle.length) desktop.cancelLaunchAction(activationHandle); activationHandle = ""; activationKey = 0; }
                function begin() { if (root.controller.busy) return; cancel(); activationHandle = desktop.beginLaunchActivation(null, openButton, launchTarget, desktop.captureInput()); }
                function finish() {
                    const original = activationHandle
                    activationHandle = ""; activationKey = 0
                    if (original.length) root.controller.started(desktop.completeLaunchActivation(original, desktop.captureInput()))
                }
                onPressed: if (!activeFocus || !activationHandle.length) begin()
                onReleased: finish()
                onCanceled: cancel()
                onEnabledChanged: {
                    if (!enabled) cancel()
                    else root.focusInitialReveal()
                }
                onLaunchFingerprintChanged: cancel()
                onActiveFocusChanged: if (!activeFocus) cancel()
                Keys.onPressed: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat) { begin(); activationKey = event.key; }
                    }
                }
                Keys.onReleased: function(event) {
                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                        event.accepted = true
                        if (!event.isAutoRepeat && activationKey === event.key) finish()
                    }
                }
                Accessible.onPressAction: root.controller.started(desktop.launchAccessible(null, openButton, launchTarget))
            }
        }
    }
}
