import QtQuick
import QtQuick.Controls

TextField {
    id: address
    required property var fileBrowser
    property bool edited: false
    signal submitted()

    Accessible.name: "Folder path"
    selectByMouse: true

    function resetDraft() {
        edited = false
        text = fileBrowser.path
    }

    Component.onCompleted: resetDraft()
    onTextEdited: edited = true
    onAccepted: {
        const path = text
        const hasDraft = edited || path !== fileBrowser.path
        resetDraft()
        if (hasDraft)
            fileBrowser.go(path)
        else
            fileBrowser.refresh()
        submitted()
    }

    Connections {
        target: address.fileBrowser
        function onPathChanged() { address.resetDraft() }
    }
}
