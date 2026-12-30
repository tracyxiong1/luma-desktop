import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

// A passive column only navigates. The active listing retains keyboard
// focus and owns all file actions, selection changes, and drag receipts.
ListView {
    id: pane
    required property bool ancestor
    required property color selectionColor
    required property int rowHeight
    signal navigated()
    clip: true
    pixelAligned: true
    reuseItems: true
    model: ancestor ? browseViews.parentColumn : browseViews.childColumn
    currentIndex: ancestor ? browseViews.parentIndex : -1
    keyNavigationEnabled: false
    Accessible.role: Accessible.List
    Accessible.name: ancestor ? qsTranslate("Files", "Parent folder") : qsTranslate("Files", "Selected folder")
    Luma.PixelScroll {
        view: pane
        enabled: pane.interactive && bottom > pane.originY
        reduceMotion: theme.reduceMotion
        stretchLimit: 10
    }
    ScrollBar.vertical: ScrollBar {}
    delegate: ItemDelegate {
        id: item
        required property int index
        required property var entryInfo
        property int pressRevision: -1
        property int pressIndex: -1
        width: pane.width
        height: pane.rowHeight
        horizontalPadding: 8
        verticalPadding: 1
        focusPolicy: Qt.NoFocus
        highlighted: index === pane.currentIndex
        Accessible.role: Accessible.ListItem
        Accessible.name: entryInfo.name
        Accessible.selected: highlighted
        Accessible.onPressAction: navigate(index, browseViews.revision)
        onPressed: {
            pressRevision = browseViews.revision
            pressIndex = index
        }
        onClicked: if (index === pressIndex) navigate(index, pressRevision)
        function navigate(index, revision) {
            if (browseViews.choose(pane.ancestor, index, revision)) pane.navigated()
        }
        background: Rectangle {
            radius: theme.highContrast ? 0 : 6
            color: item.highlighted ? pane.selectionColor : "transparent"
        }
        contentItem: RowLayout {
            spacing: 8
            Luma.PlatformIcon {
                Layout.preferredWidth: 18
                Layout.preferredHeight: 18
                source: item.entryInfo.directory ? "../ui/icons/folder.png"
                    : item.entryInfo.artwork ? "../ui/icons/document-" + item.entryInfo.artwork + ".svg"
                    : "../ui/icons/document.png"
                Accessible.ignored: true
            }
            Text {
                Layout.fillWidth: true
                text: item.entryInfo.name
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                font: item.font
                color: theme.tokens.colors.text
                Accessible.ignored: true
            }
            Text {
                visible: item.entryInfo.directory
                text: "›"
                font.pixelSize: 18
                color: theme.tokens.colors.muted
                Accessible.ignored: true
            }
        }
    }
    Label {
        parent: pane
        anchors.centerIn: parent
        width: Math.max(0, pane.width - 24)
        horizontalAlignment: Text.AlignHCenter
        wrapMode: Text.Wrap
        textFormat: Text.PlainText
        color: theme.tokens.colors.muted
        visible: pane.count === 0
        text: pane.model?.error || (pane.model?.busy ? qsTranslate("Files", "Loading…")
              : pane.model ? qsTranslate("Files", "This folder is empty") : "")
    }
}
