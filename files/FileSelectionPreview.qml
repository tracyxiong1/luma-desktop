import QtQuick
import QtQuick.Controls
import "../ui/Luma" as Luma

Item {
    id: pane
    required property bool sidebar
    readonly property bool showDetails: sidebar && height > 300 && width >= 162 && hasEntry
    readonly property var entry: browseViews.selection
    readonly property bool hasEntry: !!entry.name
    readonly property bool hasText: selectionPreview.kind === "text" && selectionPreview.status === "ready"
    readonly property bool imageReady: picture.status === Image.Ready
    readonly property string kind: entry.readable
        ? qsTranslate("FilesKind", entry.type_label || entry.kind || "")
        : qsTranslate("Files", "Not accessible")
    readonly property int renderWidth: Math.round(viewport.width * browser.renderScale)
    readonly property int renderHeight: Math.round(viewport.height * browser.renderScale)
    clip: true

    function updateSize() {
        if (visible && renderWidth > 0 && renderHeight > 0)
            selectionPreview.viewport(renderWidth, renderHeight, false, false)
    }
    onRenderWidthChanged: updateSize()
    onRenderHeightChanged: updateSize()
    onVisibleChanged: updateSize()
    Component.onCompleted: updateSize()

    Item {
        id: viewport
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        height: pane.showDetails ? Math.min(Math.round(pane.height * 0.53), Math.max(156, width))
                                 : Math.max(0, pane.height - caption.height - 34)
        anchors.margins: 12
        visible: height > 24 && width > 24

        Image {
            id: picture
            anchors.fill: parent
            source: selectionPreview.imageUrl
            fillMode: Image.PreserveAspectFit
            cache: false
            Accessible.ignored: true
        }
        Rectangle {
            anchors.fill: parent
            anchors.leftMargin: Math.max(0, Math.round((parent.width - 540) / 2))
            anchors.rightMargin: anchors.leftMargin
            visible: pane.hasText
            radius: 5
            border.color: theme.tokens.colors.border
            color: theme.tokens.colors.surface
            clip: true
            Text {
                anchors.fill: parent
                anchors.margins: 14
                text: pane.hasText ? selectionPreview.text.slice(0, 4096) : ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                elide: Text.ElideRight
                color: theme.tokens.colors.text
            }
        }
        Luma.PlatformIcon {
            anchors.centerIn: parent
            visible: pane.hasEntry && !pane.hasText && !pane.imageReady && !selectionPreview.busy
            width: Math.min(112, parent.width, parent.height)
            height: width
            source: pane.entry.directory ? "../ui/icons/folder.png"
                : pane.entry.artwork ? "../ui/icons/document-" + pane.entry.artwork + ".svg"
                : "../ui/icons/document.png"
            Accessible.ignored: true
        }
        Label {
            anchors.centerIn: parent
            width: parent.width
            horizontalAlignment: Text.AlignHCenter
            visible: !pane.hasEntry || selectionPreview.busy
            text: selectionPreview.busy ? qsTranslate("Files", "Loading…")
                : browser.selectedCount > 1 ? qsTranslate("Files", "%1 items selected").arg(browser.selectedCount)
                : qsTranslate("Files", "Select an item to preview")
            wrapMode: Text.Wrap
            color: theme.tokens.colors.muted
        }
    }
    Column {
        id: caption
        anchors.left: parent.left
        anchors.right: parent.right
        y: pane.showDetails ? viewport.y + viewport.height + 10 : pane.height - height - 10
        anchors.margins: 10
        spacing: 3
        visible: pane.hasEntry
        Label {
            width: parent.width
            text: pane.entry.name || ""
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            horizontalAlignment: Text.AlignHCenter
            font.weight: Font.DemiBold
            color: theme.tokens.colors.text
        }
        Label {
            width: parent.width
            visible: pane.height > 110
            text: [pane.kind, pane.entry.directory ? "" : pane.entry.size_label,
                   width > 360 ? pane.entry.modified_label : ""].filter(Boolean).join(" · ")
            textFormat: Text.PlainText
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            font.pixelSize: theme.tokens.font.caption
            color: theme.tokens.colors.muted
        }
        Label {
            visible: pane.showDetails && selectionPreview.status === "ready" && selectionPreview.kind === "image"
            width: parent.width
            text: visible ? selectionPreview.details : ""
            textFormat: Text.PlainText
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            font.pixelSize: theme.tokens.font.caption
            color: theme.tokens.colors.muted
        }
        Label {
            visible: pane.showDetails && width <= 360
            width: parent.width
            text: qsTranslate("Files", "Modified %1").arg(pane.entry.modified_label || "")
            textFormat: Text.PlainText
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            font.pixelSize: theme.tokens.font.caption
            color: theme.tokens.colors.muted
        }
    }
}
