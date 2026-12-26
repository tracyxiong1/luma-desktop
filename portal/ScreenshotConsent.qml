import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    readonly property bool casting: captureMode === "screen-share"
    readonly property int displayCount: sourceChoices.filter(source => source.kind === "display").length
    readonly property bool choosingSource: casting && sourceChoices.length > 0
                                          && (sourceChoices.length > 1 || displayCount === 0)
    property int selectedSource: sourceChoices.length === 1 ? 0 : -1
    readonly property bool sharingWindow: casting && selectedSource >= 0
                                         && sourceChoices[selectedSource].kind === "window"
    readonly property int dialogWidth: Screen.width > 0 ? Math.max(240, Math.min(442, Screen.width - 32)) : 442
    readonly property var workArea: (screen && outputs.workAreas[screen.name]) || outputs.workArea
    readonly property int nominalHeight: choosingSource ? 253 : 205
    readonly property bool shortPrompt: workArea.height > 0 && workArea.height < nominalHeight
    readonly property int preferredHeight: Math.max(nominalHeight, titleBar.implicitHeight
        + reviewDetails.implicitHeight + actions.implicitHeight + 2 * body.anchors.margins + body.spacing)
    readonly property int dialogHeight: Math.min(preferredHeight, workArea.height || preferredHeight)
    width: dialogWidth
    height: dialogHeight
    minimumWidth: dialogWidth
    minimumHeight: dialogHeight
    maximumWidth: dialogWidth
    maximumHeight: dialogHeight
    title: forTextRecognition ? qsTr("Screen Text Request")
         : captureMode === "screen-share" ? qsTr("Screen Sharing Request")
         : captureMode === "color" ? qsTr("Color Request") : qsTr("Screenshot Request")
    color: "transparent"
    font: theme.uiFont
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        id: titleBar
        targetWindow: root
        appearance: theme
        caption: root.dialogWidth >= 330 ? root.title
            : forTextRecognition ? qsTr("Read Text") : root.casting ? qsTr("Sharing")
            : captureMode === "color" ? qsTr("Pick Color") : qsTr("Capture")
        canMinimize: false
        canFullscreen: false
    }

    Component.onCompleted: cancelButton.forceActiveFocus()
    Shortcut { sequence: "Escape"; onActivated: review.finish(false, 0) }
    Shortcut {
        sequence: "PgUp"
        enabled: details.scrollable && !sourceChoice.popup.visible
        onActivated: details.scrollTo(details.contentItem.contentY - details.availableHeight)
    }
    Shortcut {
        sequence: "PgDown"
        enabled: details.scrollable && !sourceChoice.popup.visible
        onActivated: details.scrollTo(details.contentItem.contentY + details.availableHeight)
    }

    ColumnLayout {
        id: body
        anchors.fill: parent
        anchors.margins: root.shortPrompt ? 6 : 20
        spacing: root.shortPrompt ? 4 : 8

        ScrollView {
            id: details
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 0
            activeFocusOnTab: false
            contentWidth: availableWidth
            contentHeight: reviewDetails.implicitHeight
            rightPadding: root.shortPrompt ? 8 : 0
            clip: true
            readonly property bool scrollable: contentHeight > availableHeight

            function scrollTo(y) {
                contentItem.contentY = Math.max(0, Math.min(y, contentHeight - availableHeight))
            }

            function revealSource() {
                if (!sourceChoice.activeFocus || !scrollable) return
                if (sourceChoice.y < contentItem.contentY) scrollTo(sourceChoice.y)
                else if (sourceChoice.y + sourceChoice.height > contentItem.contentY + availableHeight)
                    scrollTo(sourceChoice.y + sourceChoice.height - availableHeight)
            }

            onAvailableHeightChanged: Qt.callLater(revealSource)
            ScrollBar.vertical: ScrollBar {
                policy: details.scrollable ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
            }

            ColumnLayout {
                id: reviewDetails
                width: details.availableWidth
                spacing: root.shortPrompt ? 4 : 8
                Label {
                    Layout.fillWidth: true
                    text: forTextRecognition ? qsTr("Read text from the desktop?")
                         : root.casting && sourceChoices.length === 0 ? qsTr("No windows are available to share.")
                         : root.choosingSource ? qsTr("What would you like to share?")
                         : captureMode === "screen-share" ? qsTr("Share this display?")
                         : captureMode === "color" ? (root.shortPrompt ? qsTr("Choose a desktop color?")
                                                                      : qsTr("Choose a color from the desktop?"))
                         : captureMode === "region" ? qsTr("Choose what to share?")
                         : root.shortPrompt ? qsTr("Share a screenshot?") : qsTr("Share a screenshot of the desktop?")
                    font.pixelSize: 17
                    font.weight: Font.DemiBold
                    wrapMode: Text.Wrap
                    color: theme.tokens.colors.text
                }
                Label {
                    Layout.fillWidth: true
                    text: forTextRecognition ? qsTr("Only recognized text from your selection will go to the requesting app. No image is saved.")
                         : root.casting ? qsTr("The requesting application can see the selected source until the share ends.")
                         : captureMode === "color" ? qsTr("Choose one pixel from a snapshot of the current desktop.")
                         : captureMode === "region" ? qsTr("Only the area you select will be sent to the requesting application.")
                         : qsTr("One image of all displays will be sent to the requesting application.")
                    wrapMode: Text.Wrap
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
                ComboBox {
                    id: sourceChoice
                    Layout.fillWidth: true
                    visible: root.choosingSource
                    enabled: visible
                    Accessible.name: qsTr("Source to share")
                    onActiveFocusChanged: if (activeFocus) Qt.callLater(details.revealSource)
                    Component.onCompleted: currentIndex = root.selectedSource
                    onActivated: index => root.selectedSource = index
                    model: sourceChoices.map(function(source, index) {
                        if (source.kind === "window")
                            return qsTr("Window · %1 · %2").arg(source.title).arg(source.application)
                        const title = root.displayCount === 1 ? qsTr("Display · %1 × %2")
                            : index === 0 ? qsTr("Left display · %1 × %2") : qsTr("Right display · %1 × %2")
                        return title.arg(source.width).arg(source.height)
                    })
                    contentItem: Label {
                        text: root.selectedSource < 0 ? qsTr("Select a source") : sourceChoice.textAt(root.selectedSource)
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        verticalAlignment: Text.AlignVCenter
                        leftPadding: 6
                        rightPadding: 18
                    }
                    delegate: ItemDelegate {
                        id: sourceRow
                        required property int index
                        required property string modelData
                        width: sourceChoice.width
                        text: modelData
                        highlighted: sourceChoice.highlightedIndex === index
                        contentItem: Label {
                            text: sourceRow.text
                            textFormat: Text.PlainText
                            wrapMode: Text.Wrap
                            verticalAlignment: Text.AlignVCenter
                        }
                    }
                }
            }
        }
        RowLayout {
            id: actions
            Layout.alignment: Qt.AlignRight
            spacing: 8
            ConsentButton {
                id: cancelButton
                Layout.preferredHeight: root.shortPrompt ? 30 : implicitHeight
                label: qsTr("Cancel")
                onActivated: review.finish(false, 0)
            }
            ConsentButton {
                Layout.preferredHeight: root.shortPrompt ? 30 : implicitHeight
                label: root.casting ? (root.selectedSource < 0 ? qsTr("Share")
                    : root.sharingWindow ? qsTr("Share Window") : qsTr("Share Display"))
                     : captureMode === "color" ? qsTr("Choose Color")
                     : captureMode === "region" ? qsTr("Select Region") : qsTr("Allow Once")
                primary: true
                pointerChoice: root.selectedSource
                enabled: !root.casting || root.selectedSource >= 0
                opacity: enabled ? 1 : 0.5
                onActivated: review.finish(true, root.casting ? root.selectedSource : 0)
            }
        }
    }
}
