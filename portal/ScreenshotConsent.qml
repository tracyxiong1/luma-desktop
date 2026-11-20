import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    visible: true
    width: 442
    height: 205
    minimumWidth: width
    minimumHeight: height
    maximumWidth: width
    maximumHeight: height
    title: qsTr("Screenshot Request")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: cancelButton.forceActiveFocus()
    Shortcut { sequence: "Escape"; onActivated: review.finish(false) }

    component ConsentButton: Item {
        id: control
        required property string label
        property bool primary: false
        property int pressedKey: 0
        signal activated()
        implicitWidth: caption.implicitWidth + 26
        implicitHeight: 36
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Accessible.name: label

        // A completed keyboard or pointer gesture makes this one-shot decision.
        onActiveFocusChanged: { if (!activeFocus) pressedKey = 0 }
        Keys.onPressed: event => {
            if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                if (!event.isAutoRepeat) pressedKey = event.key
                event.accepted = true
            }
        }
        Keys.onReleased: event => {
            if (pressedKey && pressedKey === event.key && !event.isAutoRepeat) {
                pressedKey = 0
                event.accepted = true
                activated()
            }
        }
        TapHandler {
            id: tap
            acceptedButtons: Qt.LeftButton
            gesturePolicy: TapHandler.WithinBounds
            onTapped: control.activated()
        }
        Rectangle {
            anchors.fill: parent
            radius: 7
            color: control.primary
                ? ((tap.pressed || control.pressedKey) ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
                : ((tap.pressed || control.pressedKey) ? theme.tokens.colors.selection : theme.tokens.colors.surface)
            border.width: control.activeFocus ? 2 : 1
            border.color: control.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
        }
        Label {
            id: caption
            anchors.centerIn: parent
            text: control.label
            font.weight: control.primary ? Font.DemiBold : Font.Normal
            color: control.primary ? theme.tokens.colors.onAccent : theme.tokens.colors.text
            Accessible.ignored: true
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 20
        spacing: 8

        Label {
            Layout.fillWidth: true
            text: qsTr("Share a screenshot of the desktop?")
            font.pixelSize: 17
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        Label {
            Layout.fillWidth: true
            text: qsTr("One image of all displays will be sent to the requesting application.")
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
        }
        Label {
            Layout.fillWidth: true
            visible: requestingApplication !== ""
            text: qsTr("Requested by %1").arg(requestingApplication)
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: theme.tokens.colors.muted
        }
        Item { Layout.fillHeight: true }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton { id: cancelButton; label: qsTr("Cancel"); onActivated: review.finish(false) }
            ConsentButton { label: qsTr("Allow Once"); primary: true; onActivated: review.finish(true) }
        }
    }
}
