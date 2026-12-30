import QtQuick
import QtQuick.Controls

TextField {
    id: address
    required property var fileBrowser
    property bool revealEntries: false
    property bool edited: false
    signal submitted()

    Accessible.name: qsTr("Folder path")
    selectByMouse: true

    function resetDraft() {
        edited = false
        if (text !== fileBrowser.path)
            text = fileBrowser.path
    }

    Component.onCompleted: resetDraft()
    onTextEdited: {
        edited = true
        if (revealEntries) fileBrowser.cancelAddress()
    }
    onAccepted: {
        if (edited || text !== fileBrowser.path) {
            if (revealEntries) fileBrowser.openAddress(text)
            else fileBrowser.go(text)
        } else {
            if (revealEntries) fileBrowser.cancelAddress()
            fileBrowser.refresh()
        }
        // A pending lookup may still fail. Keep the draft editable until
        // a successful lookup hands focus back to the listing.
        if (revealEntries && (fileBrowser.addressError || fileBrowser.addressPending))
            return
        resetDraft()
        submitted()
    }

    Connections {
        target: address.fileBrowser
        function onPathChanged() { address.resetDraft() }
    }
}
