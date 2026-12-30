import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

// A separate read-only list. A result is never an index in the live Files tab.
Rectangle {
    id: panel
    required property color listBase
    required property color alternateRow
    property alias view: results
    property alias showButton: show
    signal backToFilter()
    signal editRequested()
    color: listBase
    clip: true
    readonly property bool retry: folderSearch.state === "changed" || folderSearch.state === "unavailable"
    readonly property string status: {
        switch (folderSearch.state) {
        case "empty": return qsTranslate("Files", "Type a name to search.")
        case "searching": return qsTranslate("Files", "Searching subfolders…")
        case "changed": return qsTranslate("Files", "This item changed. Search again.")
        case "unavailable": return qsTranslate("Files", "Search is unavailable in this folder.")
        case "limited": return qsTranslate("Files", "Search limit reached. Refine your search.")
        }
        if (!results.count) return qsTranslate("Files", "No matching names")
        return results.count === 1 ? qsTranslate("Files", "1 result") : qsTranslate("Files", "%1 results").arg(results.count)
    }
    function focusResults() {
        results.forceActiveFocus(Qt.OtherFocusReason)
        if (results.count && results.currentIndex < 0) results.currentIndex = 0
    }
    function revealCurrent() {
        if (retry) {
            folderSearch.start()
            focusResults()
        } else if (results.currentIndex >= 0 && results.currentIndex < results.count)
            folderSearch.reveal(results.model[results.currentIndex].key)
    }

    Keys.onEscapePressed: backToFilter()
    ColumnLayout {
        anchors.fill: parent
        spacing: 0
        RowLayout {
            Layout.fillWidth: true
            Layout.margins: 6
            Label {
                Layout.fillWidth: true
                Layout.leftMargin: 5
                text: folderSearch.state === "limited" ? panel.status : qsTranslate("Files", "Name matches in this folder and subfolders")
                color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
                elide: Text.ElideRight
            }
            Luma.ActionButton {
                id: show
                appearance: theme
                primary: true
                horizontalPadding: 12
                verticalPadding: 5
                enabled: results.currentIndex >= 0 || panel.retry
                text: panel.retry ? qsTranslate("Files", "Search Again") : qsTranslate("Files", "Show in Folder")
                Keys.onReturnPressed: panel.revealCurrent()
                Keys.onEnterPressed: panel.revealCurrent()
                onClicked: panel.revealCurrent()
            }
        }
        Rectangle {
            Layout.fillWidth: true
            height: 1
            color: theme.tokens.colors.border
        }
        ListView {
            id: results
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: folderSearch.rows
            Accessible.name: qsTranslate("Files", "Search results")
            ScrollBar.vertical: ScrollBar {}
            Keys.onReturnPressed: panel.revealCurrent()
            Keys.onEnterPressed: panel.revealCurrent()
            Keys.onUpPressed: event => {
                if (currentIndex <= 0) panel.editRequested()
                else decrementCurrentIndex()
            }
            delegate: ItemDelegate {
                id: hit
                required property int index
                required property var modelData
                width: results.width
                height: 34
                highlighted: ListView.isCurrentItem
                readonly property bool accented: highlighted && results.activeFocus
                readonly property string location: modelData.detail || qsTranslate("Files", "This Folder")
                Accessible.name: modelData.name + ", " + location
                focusPolicy: Qt.NoFocus
                onClicked: {
                    results.currentIndex = index
                    panel.focusResults()
                }
                onDoubleClicked: folderSearch.reveal(modelData.key)
                background: Rectangle {
                    color: hit.accented ? theme.tokens.colors.accent
                        : hit.highlighted || hit.hovered ? theme.tokens.colors.selection
                        : hit.index % 2 ? panel.alternateRow : panel.listBase
                }
                contentItem: RowLayout {
                    spacing: 8
                    Image {
                        Layout.preferredWidth: 22
                        Layout.preferredHeight: 22
                        source: hit.modelData.folder ? "../ui/icons/folder.png" : "../ui/icons/document.png"
                        mipmap: true
                        Accessible.ignored: true
                    }
                    Label {
                        id: nameLabel
                        Layout.fillWidth: true
                        text: hit.modelData.name
                        textFormat: Text.PlainText
                        color: hit.accented ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                        elide: Text.ElideMiddle
                    }
                    Label {
                        id: locationLabel
                        Layout.preferredWidth: Math.max(0, hit.width * 0.43)
                        Layout.rightMargin: 8
                        text: hit.location
                        textFormat: Text.PlainText
                        color: hit.accented ? theme.tokens.colors.onAccent
                            : theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
                        elide: Text.ElideMiddle
                    }
                }
                ToolTip {
                    id: pathHint
                    visible: hit.hovered && (nameLabel.truncated || locationLabel.truncated)
                    delay: 600
                    text: hit.modelData.name + "\n" + hit.location
                    contentItem: Label { text: pathHint.text; textFormat: Text.PlainText }
                }
            }
            Label {
                visible: results.count === 0
                anchors.centerIn: parent
                width: Math.max(0, parent.width - 16)
                text: panel.status
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.muted
            }
        }
    }
}
