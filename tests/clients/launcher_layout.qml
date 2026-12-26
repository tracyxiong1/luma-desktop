import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

// Isolate the real Shell confirmation handlers from the compositor. There are
// no input receipts or launches here. Only a live delegate can own the press.
Window {
    visible: true
    width: 800
    height: 700
    property int cancellations: 0
    property int finishes: 0
    property bool hideResult: false
    function ready() { return applicationDirectory.opened && applicationSearch.activeFocus && appGrid.currentItem !== null }
    function press(hidden) {
        hideResult = hidden
        applicationSearch.text = "S"
        applicationSearch.text = "Sy"
        applicationDirectory.beginCurrent(Qt.Key_Return)
        return applicationDirectory.confirmationStage
    }
    function release(change) {
        if (change === "query") applicationSearch.text = "Syz"
        if (change === "geometry") applicationDirectory.dockX += 1
        applicationDirectory.finishCurrent(Qt.Key_Return)
        applicationDirectory.finishCurrent(Qt.Key_Return)
        return applicationDirectory.confirmationStage
    }
    ListModel {
        id: catalog
        ListElement { name: "System Settings" }
        ListElement { name: "Services" }
        ListElement { name: "Shell" }
        function applicationSearchRow(text, index) {
            return text === "Sy" && index === 0 && count === 1
                ? {id: 4, desktop_id: "Settings.desktop", entry_fingerprint: "a".repeat(64)} : {}
        }
    }
    QtObject {
        id: desktop
        readonly property var directory: catalog
        function launchMenuOpening(popup) { return "original" }
        function captureInput() { return "" }
        function beginCatalogActivation(popup, item, target) {
            return item === resultList.itemAtIndex(0) && resultList.width > 0 && resultList.height > 0
                    && owners.captureItem(popup, item, target) ? "observed" : ""
        }
        function cancelLaunchAction(handle) { cancellations++ }
    }
    Popup {
        id: applicationDirectory
        popupType: Popup.Window
        padding: 16
        width: 480
        height: applicationSearch.length ? 124 + 60 * catalog.count : 620
        focus: true
        Component.onCompleted: open()
        onOpened: applicationSearch.forceActiveFocus()
        readonly property bool fromPanel: false
        readonly property bool showingActions: false
        readonly property bool workspacePage: false
        readonly property bool switchingCatalogPage: false
        readonly property string openingKey: "original"
        readonly property string searchMode: "app"
        property int dockX: 0
        readonly property rect catalogGeometry: Qt.rect(dockX, y, width, height)
        property string confirmationStage: "idle"
        property string pendingAction: ""
        property string actionError: ""
        property string keyboardHandle: ""
        property int keyboardKey: 0
        property bool gridMode: true
        readonly property bool wantsGrid: !applicationSearch.length
        onWantsGridChanged: gridMode = wantsGrid
        readonly property var applicationList: gridMode ? appGrid : resultList
        function failureMessage() { return "missing owner" }
        function finishInputActivation(handle) { if (handle) finishes++ }
        QtObject { id: catalogPinButton; function cancelPin() {} }
        // SHELL_HANDLERS
        GridLayout {
            anchors.fill: parent
            columns: 2
            TextField {
                id: applicationSearch
                Layout.columnSpan: 2
                onTextChanged: {
                    applicationDirectory.cancelAttempt()
                    if (text === "Sy") catalog.remove(1, 2)
                    if (text === "Syz") catalog.clear()
                    const list = applicationDirectory.applicationList
                    list.currentIndex = list.count ? 0 : -1
                }
            }
            GridView {
                id: appGrid
                Layout.row: 1
                Layout.columnSpan: 2
                Layout.fillHeight: true
                Layout.fillWidth: true
                visible: applicationDirectory.gridMode
                model: visible ? catalog : null
                delegate: resultList.delegate
            }
            ListView {
                id: resultList
                Layout.row: 1
                Layout.columnSpan: 2
                Layout.fillHeight: true
                Layout.fillWidth: true
                visible: !applicationDirectory.gridMode
                model: applicationDirectory.gridMode ? null : catalog
                currentIndex: -1
                onCountChanged: {
                    if (count === 0) currentIndex = -1
                    else if (currentIndex < 0) currentIndex = 0
                }
                delegate: ItemDelegate {
                    required property int index
                    required property string name
                    readonly property var catalogInfo: ({id: index + 4})
                    readonly property string launchTarget: name === "System Settings" ? "Settings.desktop" : "other"
                    readonly property string launchFingerprint: "a".repeat(64)
                    readonly property string launchOwnerKey: "catalog:" + catalogInfo.id + ":" + launchTarget
                    readonly property string activationHandle: ""
                    readonly property string launchError: ""
                    visible: !hideResult
                    function cancelActivation() {}
                    text: name
                    width: 140
                    height: 60
                }
            }
        }
    }
}
