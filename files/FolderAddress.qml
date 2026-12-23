import QtQuick
import QtQuick.Controls

TextField {
    id: address
    required property var fileBrowser
    property bool revealEntries: false
    property bool edited: false
    signal submitted()

    Accessible.name: "Folder path"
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
        // A rejected URL never started a lookup. Keep the draft, caret
        // and focus so the user can correct it or dismiss it with Escape.
        if (revealEntries && fileBrowser.addressError)
            return
        if (revealEntries && fileBrowser.addressPending)
            edited = false
        else
            resetDraft()
        submitted()
    }

    Connections {
        target: address.fileBrowser
        function onPathChanged() { address.resetDraft() }
    }
}
