import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs as Dialogs
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Luma Transfer")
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
        const filters = suffix === "asc" ? [qsTr("OpenPGP public keys (*.asc)")]
            : suffix === "luma-transfer" ? [qsTr("Luma transfers (*.luma-transfer)")] : [qsTr("All files (*)")]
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
        title: qsTr("Forget device?")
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
                text: qsTr("You’ll need to pair this device again to send or receive transfers.")
                wrapMode: Text.WordWrap
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                Button { id: cancelForget; text: qsTr("Cancel"); onClicked: unpair.reject() }
                Button {
                    text: qsTr("Forget Device")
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
            TabButton { text: qsTr("Devices") }
            TabButton { text: qsTr("Send") }
            TabButton { text: qsTr("Receive") }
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
                        text: qsTr("Create device identity")
                        visible: !root.state.identity
                        enabled: !root.state.busy
                        onClicked: transfer.run("create", {})
                    }
                    FieldLabel {
                        text: qsTr("This device’s fingerprint")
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
                            Accessible.name: qsTr("Device fingerprint")
                        }
                        Button {
                            text: qsTr("Export public key…")
                            enabled: !root.state.busy
                            onClicked: root.saveFile("export", qsTr("Save public device key"), "asc", {})
                        }
                    }
                    FieldLabel { text: qsTr("Pair a device"); visible: !!root.state.identity }
                    Label {
                        visible: !!root.state.identity
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: qsTr("Compare the fingerprint with the other device before choosing its public key.")
                        color: theme.tokens.colors.muted
                    }
                    TextField {
                        id: peerName
                        Layout.fillWidth: true
                        visible: !!root.state.identity
                        placeholderText: qsTr("Device name")
                        Accessible.name: qsTr("Device name")
                        maximumLength: 64
                    }
                    TextField {
                        id: peerFingerprint
                        Layout.fillWidth: true
                        visible: !!root.state.identity
                        placeholderText: qsTr("Verified fingerprint")
                        Accessible.name: qsTr("Verified fingerprint")
                        maximumLength: 80
                    }
                    Button {
                        text: qsTr("Choose public key…")
                        visible: !!root.state.identity
                        enabled: !root.state.busy && !!peerName.text.trim() && !!peerFingerprint.text.trim()
                        onClicked: root.openFile("pair", qsTr("Choose public device key"), [qsTr("OpenPGP public keys (*.asc)")])
                    }
                    FieldLabel { text: qsTr("Paired devices"); visible: root.state.peers.length > 0 }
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
                                text: qsTr("Forget")
                                Accessible.name: qsTr("Forget %1").arg(modelData.name)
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
                    FieldLabel { text: qsTr("Receiving device") }
                    ComboBox {
                        id: peer
                        Layout.fillWidth: true
                        Accessible.name: qsTr("Receiving device")
                        // Never retarget a draft by list position or device name.
                        // Only the first single-device setup selects automatically.
                        property string recipient: ""
                        property bool initialized: false
                        readonly property bool ready: !!recipient && currentValue === recipient
                        displayText: ready ? currentText : qsTr("Choose a device…")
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
                        Accessible.name: qsTr("Receiving device fingerprint")
                        color: theme.tokens.colors.muted
                    }
                    Label {
                        visible: !peer.count
                        text: qsTr("Pair a device before sending.")
                        color: theme.tokens.colors.muted
                    }
                    ScrollView {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 142
                        clip: true
                        TextArea {
                            id: outgoing
                            Accessible.name: qsTr("Text to transfer")
                            placeholderText: qsTr("Paste or type text to send")
                            textFormat: TextEdit.PlainText
                            wrapMode: TextEdit.Wrap
                            readOnly: root.state.busy
                        }
                    }
                    Button {
                        text: qsTr("Save text transfer…")
                        enabled: peer.ready && !!outgoing.text && !root.state.busy
                        onClicked: root.saveFile("send_text", qsTr("Save encrypted text transfer"), "luma-transfer",
                                                 {peer: peer.recipient, text: outgoing.text})
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        Button {
                            text: qsTr("Choose a file…")
                            enabled: peer.ready && !root.state.busy
                            onClicked: root.openFile("attach", qsTr("Choose a file to send"), [qsTr("All files (*)")])
                        }
                        Label {
                            Layout.fillWidth: true
                            text: root.attachment.toString().split("/").pop()
                            textFormat: Text.PlainText
                            elide: Text.ElideMiddle
                        }
                        Button {
                            text: qsTr("Save file transfer…")
                            enabled: peer.ready && !!root.attachment.toString() && !root.state.busy
                            onClicked: root.saveFile("send_file", qsTr("Save encrypted file transfer"), "luma-transfer",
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
                        text: qsTr("Open transfer…")
                        enabled: !!root.state.identity && !root.state.busy
                        onClicked: root.openFile("review", qsTr("Open encrypted transfer"), [qsTr("Luma transfers (*.luma-transfer)")])
                    }
                    FieldLabel {
                        visible: !!root.state.offer.kind
                        text: root.state.offer.kind ? qsTr("From %1").arg(root.state.offer.sender) : ""
                    }
                    Label {
                        visible: !!root.state.offer.kind
                        Layout.fillWidth: true
                        text: root.state.offer.fingerprint || ""
                        elide: Text.ElideMiddle
                        Accessible.name: qsTr("Verified sender fingerprint")
                        color: theme.tokens.colors.muted
                    }
                    Label {
                        visible: !!root.state.offer.kind
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: !root.state.offer.kind ? "" : (root.state.offer.kind === "text"
                            ? qsTr("Text") : root.state.offer.name) + "  ·  " + qsTr("%1 bytes").arg(root.state.offer.size)
                        textFormat: Text.PlainText
                        color: theme.tokens.colors.muted
                    }
                    Button {
                        text: qsTr("Show verified text")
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
                            Accessible.name: qsTr("Verified transfer text")
                        }
                    }
                    Button {
                        text: qsTr("Copy to clipboard")
                        visible: !!root.state.received
                        enabled: !root.state.busy
                        onClicked: transfer.copyReceived()
                    }
                    Button {
                        text: qsTr("Save verified file…")
                        visible: root.state.offer.kind === "file"
                        enabled: !root.state.busy
                        onClicked: root.saveFile("save_file", qsTr("Save received file"), "", {}, transfer.suggestedDestination())
                    }
                }
            }
        }

        Label {
            Layout.fillWidth: true
            text: qsTr(root.state.status)
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            Accessible.role: Accessible.StatusBar
            id: transferStatus
            onTextChanged: if (visible && transferStatus.text) Accessible.announce(transferStatus.text, Accessible.Polite)
        }
    }
}
