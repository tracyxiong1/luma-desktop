import QtQuick
import QtQuick.Controls

Popup {
    id: menu
    required property var bridge
    required property point parentPosition
    readonly property bool explicitPosition: true
    readonly property var source: bridge.gtkMenu
    property string originalWindow: ""
    popupType: Popup.Window
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    focus: true
    width: Math.min(350, bridge.outputWidth - 24)
    height: Math.min(list.contentHeight + padding * 2, 330)
    padding: theme.tokens.space.sm
    Component.onCompleted: bridge.registerPopup(menu)

    function openPair(press, release) {
        if (bridge.beginPopupInput(menu, 0, press, release)) open()
    }
    function openKey() {
        if (bridge.beginPopupInput(menu, 1, bridge.capturePopupInput(), "")) open()
    }
    function openAccessible() {
        if (bridge.beginPopupAccessible(menu)) open()
    }
    onAboutToShow: originalWindow = source.window
    onOpened: list.forceActiveFocus()
    Connections {
        target: menu.source
        function onChanged() {
            if (menu.visible && (menu.originalWindow !== menu.source.window || !menu.source.entries.length))
                menu.close()
        }
    }
    background: Rectangle {
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
    }
    contentItem: ListView {
        id: list
        clip: true
        model: menu.source.entries
        keyNavigationEnabled: true
        Accessible.name: qsTr("Application actions")
        Accessible.role: Accessible.List
        delegate: ItemDelegate {
            id: row
            required property var modelData
            required property int index
            width: ListView.view.width
            text: modelData.label
            enabled: modelData.enabled
            highlighted: ListView.isCurrentItem
            property string opening: ""
            property string revision: ""
            function submit() {
                if (enabled && menu.bridge.windowMenuFocused(menu)
                        && menu.source.activate(menu.originalWindow, menu.source.generation, index))
                    menu.close()
            }
            contentItem: Label {
                text: row.text
                textFormat: Text.PlainText
                elide: Text.ElideRight
                Accessible.ignored: true
            }
            onPressed: {
                opening = menu.bridge.captureInput() ? menu.bridge.windowMenuOpening(menu) : ""
                revision = menu.source.generation
            }
            onCanceled: opening = ""
            onClicked: {
                const original = opening
                opening = ""
                if (original.length && original === menu.bridge.windowMenuOpening(menu)
                        && revision === menu.source.generation)
                    submit()
            }
            Keys.onReturnPressed: event => { if (!event.isAutoRepeat && menu.bridge.captureInput()) submit() }
            Accessible.onPressAction: submit()
        }
        ScrollBar.vertical: ScrollBar {}
    }
}
