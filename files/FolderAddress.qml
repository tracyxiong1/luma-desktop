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
        if (text !== fileBrowser.path)
            text = fileBrowser.path
    }

    Component.onCompleted: resetDraft()
    onTextEdited: edited = true
    onAccepted: {
        if (edited || text !== fileBrowser.path)
            fileBrowser.go(text)
        else
            fileBrowser.refresh()
        resetDraft()
        submitted()
    }

    Connections {
        target: address.fileBrowser
        function onPathChanged() { address.resetDraft() }
    }
}
