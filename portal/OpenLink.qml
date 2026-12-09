import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    palette: Luma.ControlPalette { appearance: theme }
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property bool shortWindow: height < 260
    width: Math.min(460, workArea.width || 460)
    height: Math.min(350, workArea.height || 350)
    minimumWidth: 240
    minimumHeight: 120
    title: localFile ? qsTr("Open File With") : qsTr("Open Link With")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        targetWindow: root
        appearance: theme
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: {
        choices.model = review.rows()
        choices.currentIndex = initialChoice
        cancelButton.forceActiveFocus()
    }
    Connections {
        target: review
        function onOfferChanged() {
            const row = choices.model[choices.currentIndex]
            const selected = row ? row.choice : ""
            const updated = review.rows()
            choices.model = updated
            choices.currentIndex = updated.findIndex(item => item.choice === selected)
            if (choices.currentIndex < 0)
                cancelButton.forceActiveFocus()
        }
    }
    Shortcut { sequence: "Escape"; onActivated: review.finish(-1) }

    function buttonBounds(button) {
        return Qt.rect(x + contentItem.x + body.x + footer.x + button.x,
                       y + contentItem.y + body.y + footer.y + button.y,
                       button.width, button.height)
    }

    GridLayout {
        id: body
        anchors.fill: parent
        anchors.margins: root.shortWindow ? 6 : 20
        columns: root.shortWindow ? 2 : 1
        columnSpacing: 8
        rowSpacing: root.shortWindow ? 4 : 8
        ColumnLayout {
            Layout.row: 0
            Layout.column: 0
            Layout.fillWidth: true
            Layout.fillHeight: root.shortWindow
            Layout.preferredWidth: root.shortWindow ? body.width / 2 : -1
            spacing: root.shortWindow ? 2 : 8
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: root.shortWindow
                Layout.preferredHeight: 58
                contentWidth: availableWidth
                clip: true
                TextArea {
                    text: targetUri
                    readOnly: true
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.WrapAnywhere
                    Accessible.name: localFile ? qsTr("File location") : qsTr("Link address")
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                text: qsTr("Requested by %1").arg(requestingApplication)
                visible: requestingApplication !== ""
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: theme.tokens.colors.muted
            }
        }
        ListView {
            id: choices
            Layout.row: root.shortWindow ? 0 : 1
            Layout.column: root.shortWindow ? 1 : 0
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.preferredWidth: root.shortWindow ? body.width / 2 : -1
            clip: true
            model: []
            focus: true
            activeFocusOnTab: true
            keyNavigationEnabled: true
            Accessible.role: Accessible.List
            Accessible.name: qsTr("Applications")
            Accessible.description: qsTr("Type an application name to select it. Move to Open to confirm.")
            Label {
                anchors.centerIn: parent
                visible: choices.count === 0
                text: qsTr("No applications available")
                color: theme.tokens.colors.muted
            }
            Luma.NameJump {
                id: choiceJump
                available: root.active && choices.activeFocus && choices.count > 0
                modelGeneration: choices.model
                pick: function(prefix, includeCurrent) {
                    const index = review.findChoice(prefix, choices.currentIndex, includeCurrent)
                    if (index < 0) return false
                    choices.currentIndex = index
                    return true
                }
            }
            function handleKey(event) {
                if ([Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown].includes(event.key))
                    choiceJump.clear()
                else if (choiceJump.handleKey(event))
                    event.accepted = true
            }
            Keys.onPressed: event => choices.handleKey(event)
            onHeightChanged: Qt.callLater(keepSelectionVisible)
            onCurrentIndexChanged: Qt.callLater(keepSelectionVisible)
            function keepSelectionVisible() {
                if (currentIndex >= 0 && height > 0) {
                    forceLayout()
                    positionViewAtIndex(currentIndex, ListView.Contain)
                }
            }
            delegate: ItemDelegate {
                required property var modelData
                required property int index
                width: ListView.view.width
                verticalPadding: root.shortWindow ? 4 : padding
                text: modelData.name
                highlighted: choices.currentIndex === index
                focus: ListView.isCurrentItem
                activeFocusOnTab: false
                Accessible.role: Accessible.ListItem
                Accessible.name: text
                Accessible.focusable: true
                Accessible.selectable: true
                Accessible.selected: highlighted
                function selectChoice() {
                    choiceJump.clear()
                    choices.currentIndex = index
                    choices.forceActiveFocus(Qt.OtherFocusReason)
                }
                onClicked: selectChoice()
                Accessible.onPressAction: selectChoice()
                Keys.onPressed: event => choices.handleKey(event)
                contentItem: Label {
                    text: parent.text
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: parent.highlighted && !parent.down ? parent.palette.highlightedText : parent.palette.text
                    Accessible.ignored: true
                }
            }
            ScrollBar.vertical: ScrollBar {}
        }
        RowLayout {
            id: footer
            Layout.row: root.shortWindow ? 1 : 2
            Layout.column: 0
            Layout.columnSpan: root.shortWindow ? 2 : 1
            Layout.alignment: Qt.AlignRight
            ConsentButton {
                id: cancelButton
                Layout.preferredHeight: root.shortWindow ? 30 : implicitHeight
                label: qsTr("Cancel")
                pointerBounds: root.buttonBounds(cancelButton)
                onActivated: review.finish(-1)
            }
            ConsentButton {
                id: openButton
                Layout.preferredHeight: root.shortWindow ? 30 : implicitHeight
                label: qsTr("Open")
                primary: true
                enabled: choices.currentIndex >= 0
                pointerBounds: root.buttonBounds(openButton)
                pointerChoice: choices.currentIndex
                decisionRevision: review ? review.generation : 0
                onActivated: review.finish(choices.currentIndex)
            }
        }
    }
}
