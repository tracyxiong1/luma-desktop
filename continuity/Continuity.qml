import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs as Dialogs
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: "Luma Transfer"
    width: 720
    height: 530
    minimumWidth: 525
    minimumHeight: 330
    visible: true
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar { targetWindow: root; appearance: theme; canFullscreen: false; modalBlocked: unpair.visible }

    readonly property var state: transfer.state
    property url attachment
    onClosing: close => { if (state.busy) close.accepted = false }

    function openFile(action, title, filters) {
        openPicker.createObject(root, {action: action, title: title, nameFilters: filters}).open()
    }
    function saveFile(action, title, suffix, options, suggested) {
        const filters = suffix === "asc" ? ["OpenPGP public keys (*.asc)"]
            : suffix === "luma-transfer" ? ["Luma transfers (*.luma-transfer)"] : ["All files (*)"]
        savePicker.createObject(root, {action: action, transferOptions: options, title: title,
                                       selectedFile: suggested || "", defaultSuffix: suffix, nameFilters: filters}).open()
    }

    Component {
        id: openPicker
        Dialogs.FileDialog {
            id: chooser
            required property string action
            parentWindow: root
            currentFolder: transfer.home
            onAccepted: {
                if (action === "pair") {
                    transfer.run(action, {path: selectedFile, name: peerName.text, fingerprint: peerFingerprint.text})
                } else if (action === "attach") {
                    root.attachment = selectedFile
                } else {
                    transfer.run("review", {path: selectedFile})
                }
                chooser.destroy()
            }
            onRejected: chooser.destroy()
        }
    }
    Component {
        id: savePicker
        Dialogs.FileDialog {
            id: chooser
            required property string action
            required property var transferOptions
            parentWindow: root
            currentFolder: transfer.home
            fileMode: Dialogs.FileDialog.SaveFile
            onAccepted: {
                transfer.run(action, Object.assign({}, transferOptions, {output: selectedFile}))
                chooser.destroy()
            }
            onRejected: chooser.destroy()
        }
    }
    Dialog {
        id: unpair
        property string deviceName
        property string fingerprint
        anchors.centerIn: parent
        width: Math.min(450, root.width - 32)
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape
        title: "Forget device?"
        onOpened: cancelForget.forceActiveFocus(Qt.PopupFocusReason)
        onAccepted: {
            if (!root.state.busy && root.state.peers.some(item =>
                    item.fingerprint === fingerprint && item.name === deviceName))
                transfer.run("forget", {peer: fingerprint})
        }
        contentItem: ColumnLayout {
            spacing: theme.tokens.space.md
            FieldLabel {
                Layout.fillWidth: true
                text: unpair.deviceName
                wrapMode: Text.WrapAnywhere
            }
            Label {
                Layout.fillWidth: true
                textFormat: Text.PlainText
                text: unpair.fingerprint
                wrapMode: Text.WrapAnywhere
            }
            Label {
                Layout.fillWidth: true
                text: "You’ll need to pair this device again to send or receive transfers."
                wrapMode: Text.WordWrap
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                Button { id: cancelForget; text: "Cancel"; onClicked: unpair.reject() }
                Button {
                    text: "Forget Device"
                    enabled: !root.state.busy
                    onClicked: unpair.accept()
                }
            }
        }
    }

    component FieldLabel: Label {
        font.bold: true
        color: theme.tokens.colors.text
        textFormat: Text.PlainText
    }
    component Page: ScrollView {
        contentWidth: availableWidth
        clip: true
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.page
        spacing: theme.tokens.space.section

        TabBar {
            id: tabs
            Layout.fillWidth: true
            TabButton { text: "Devices" }
            TabButton { text: "Send" }
            TabButton { text: "Receive" }
        }

        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: tabs.currentIndex

            Page {
                id: devicesPage
                ColumnLayout {
                    width: devicesPage.availableWidth
                    spacing: theme.tokens.space.md
                    Button {
                        text: "Create device identity"
                        visible: !root.state.identity
                        enabled: !root.state.busy
                        onClicked: transfer.run("create", {})
                    }
                    FieldLabel {
                        text: "This device’s fingerprint"
                        visible: !!root.state.identity
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        visible: !!root.state.identity
                        TextField {
                            Layout.fillWidth: true
                            text: root.state.identity
                            readOnly: true
                            selectByMouse: true
                            Accessible.name: "Device fingerprint"
                        }
                        Button {
                            text: "Export public key…"
                            enabled: !root.state.busy
                            onClicked: root.saveFile("export", "Save public device key", "asc", {})
                        }
                    }
                    FieldLabel { text: "Pair a device"; visible: !!root.state.identity }
                    Label {
                        visible: !!root.state.identity
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: "Compare the fingerprint with the other device before choosing its public key."
                        color: theme.tokens.colors.muted
                    }
                    TextField {
                        id: peerName
                        Layout.fillWidth: true
                        visible: !!root.state.identity
                        placeholderText: "Device name"
                        Accessible.name: "Device name"
                        maximumLength: 64
                    }
                    TextField {
                        id: peerFingerprint
                        Layout.fillWidth: true
                        visible: !!root.state.identity
                        placeholderText: "Verified fingerprint"
                        Accessible.name: "Verified fingerprint"
                        maximumLength: 80
                    }
                    Button {
                        text: "Choose public key…"
                        visible: !!root.state.identity
                        enabled: !root.state.busy && !!peerName.text.trim() && !!peerFingerprint.text.trim()
                        onClicked: root.openFile("pair", "Choose public device key", ["OpenPGP public keys (*.asc)"])
                    }
                    FieldLabel { text: "Paired devices"; visible: root.state.peers.length > 0 }
                    Repeater {
                        model: root.state.peers
                        RowLayout {
                            required property var modelData
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: modelData.name + "  ·  " + modelData.fingerprint
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                            }
                            Button {
                                text: "Forget"
                                Accessible.name: "Forget " + modelData.name
                                enabled: !root.state.busy
                                onClicked: {
                                    unpair.deviceName = modelData.name
                                    unpair.fingerprint = modelData.fingerprint
                                    unpair.open()
                                }
                            }
                        }
                    }
                }
            }

            Page {
                id: sendPage
                ColumnLayout {
                    width: sendPage.availableWidth
                    spacing: theme.tokens.space.md
                    FieldLabel { text: "Receiving device" }
                    ComboBox {
                        id: peer
                        Layout.fillWidth: true
                        Accessible.name: "Receiving device"
                        // Never retarget a draft by list position or device name.
                        // Only the first single-device setup selects automatically.
                        property string recipient: ""
                        property bool initialized: false
                        readonly property bool ready: !!recipient && currentValue === recipient
                        displayText: ready ? currentText : "Choose a device…"
                        model: root.state.peers.map(item => ({
                            fingerprint: item.fingerprint,
                            label: item.fingerprint.slice(-8) + "  ·  " + item.name
                        }))
                        onModelChanged: {
                            if (!initialized && model.length) {
                                initialized = true
                                if (model.length === 1) recipient = model[0].fingerprint
                            }
                            currentIndex = model.findIndex(item => item.fingerprint === recipient)
                            if (currentIndex < 0) recipient = ""
                        }
                        onActivated: recipient = currentValue || ""
                        textRole: "label"
                        valueRole: "fingerprint"
                        enabled: count > 0 && !root.state.busy
                    }
                    Label {
                        visible: peer.ready
                        Layout.fillWidth: true
                        text: peer.ready ? peer.recipient : ""
                        elide: Text.ElideMiddle
                        Accessible.name: "Receiving device fingerprint"
                        color: theme.tokens.colors.muted
                    }
                    Label {
                        visible: !peer.count
                        text: "Pair a device before sending."
                        color: theme.tokens.colors.muted
                    }
                    ScrollView {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 142
                        clip: true
                        TextArea {
                            id: outgoing
                            Accessible.name: "Text to transfer"
                            placeholderText: "Paste or type text to send"
                            textFormat: TextEdit.PlainText
                            wrapMode: TextEdit.Wrap
                            readOnly: root.state.busy
                        }
                    }
                    Button {
                        text: "Save text transfer…"
                        enabled: peer.ready && !!outgoing.text && !root.state.busy
                        onClicked: root.saveFile("send_text", "Save encrypted text transfer", "luma-transfer",
                                                 {peer: peer.recipient, text: outgoing.text})
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        Button {
                            text: "Choose a file…"
                            enabled: peer.ready && !root.state.busy
                            onClicked: root.openFile("attach", "Choose a file to send", ["All files (*)"])
                        }
                        Label {
                            Layout.fillWidth: true
                            text: root.attachment.toString().split("/").pop()
                            textFormat: Text.PlainText
                            elide: Text.ElideMiddle
                        }
                        Button {
                            text: "Save file transfer…"
                            enabled: peer.ready && !!root.attachment.toString() && !root.state.busy
                            onClicked: root.saveFile("send_file", "Save encrypted file transfer", "luma-transfer",
                                                     {peer: peer.recipient, path: root.attachment})
                        }
                    }
                }
            }

            Page {
                id: receivePage
                ColumnLayout {
                    width: receivePage.availableWidth
                    spacing: theme.tokens.space.md
                    Button {
                        text: "Open transfer…"
                        enabled: !!root.state.identity && !root.state.busy
                        onClicked: root.openFile("review", "Open encrypted transfer", ["Luma transfers (*.luma-transfer)"])
                    }
                    FieldLabel {
                        visible: !!root.state.offer.kind
                        text: root.state.offer.kind ? "From " + root.state.offer.sender : ""
                    }
                    Label {
                        visible: !!root.state.offer.kind
                        Layout.fillWidth: true
                        text: root.state.offer.fingerprint || ""
                        elide: Text.ElideMiddle
                        Accessible.name: "Verified sender fingerprint"
                        color: theme.tokens.colors.muted
                    }
                    Label {
                        visible: !!root.state.offer.kind
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: !root.state.offer.kind ? "" : (root.state.offer.kind === "text"
                            ? "Text" : root.state.offer.name) + "  ·  " + root.state.offer.size + " bytes"
                        textFormat: Text.PlainText
                        color: theme.tokens.colors.muted
                    }
                    Button {
                        text: "Show verified text"
                        visible: root.state.offer.kind === "text" && !root.state.received
                        enabled: !root.state.busy
                        onClicked: transfer.run("read_text", {})
                    }
                    ScrollView {
                        visible: !!root.state.received
                        Layout.fillWidth: true
                        Layout.preferredHeight: 150
                        clip: true
                        TextArea {
                            text: root.state.received
                            textFormat: TextEdit.PlainText
                            readOnly: true
                            wrapMode: TextEdit.Wrap
                            Accessible.name: "Verified transfer text"
                        }
                    }
                    Button {
                        text: "Copy to clipboard"
                        visible: !!root.state.received
                        enabled: !root.state.busy
                        onClicked: transfer.copyReceived()
                    }
                    Button {
                        text: "Save verified file…"
                        visible: root.state.offer.kind === "file"
                        enabled: !root.state.busy
                        onClicked: root.saveFile("save_file", "Save received file", "", {}, transfer.suggestedDestination())
                    }
                }
            }
        }

        Label {
            Layout.fillWidth: true
            text: root.state.status
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            Accessible.role: Accessible.StatusBar
            id: transferStatus
            onTextChanged: if (visible && transferStatus.text) Accessible.announce(transferStatus.text, Accessible.Polite)
        }
    }
}
