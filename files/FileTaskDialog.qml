import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    required property var hostWindow
    id: taskPanel
    property real shortPanelLimit: 180
    readonly property bool shortPanel: hostWindow.height < shortPanelLimit
    property real regularWidth: Math.min(650, hostWindow.width - 24)
    property real regularHeight: Math.min(430, hostWindow.contentItem.height - 24)
    property string shortHeading: title
    property bool showShortHeading: true
    readonly property alias shortPager: shortPagerSlot

    parent: shortPanel ? Overlay.overlay : hostWindow.contentItem
    x: parent ? (parent.width - width) / 2 : 0
    y: parent ? (parent.height - height) / 2 : 0
    width: shortPanel ? parent.width - 4 : regularWidth
    height: shortPanel ? parent.height - 4 : regularHeight
    modal: true

    Binding { target: taskPanel; property: "padding"; value: 3; when: taskPanel.shortPanel }
    Binding { target: taskPanel.footer; property: "padding"; value: 2; when: taskPanel.shortPanel && !!taskPanel.footer }
    Binding { target: taskPanel; property: "header"; value: taskPanel.showShortHeading ? shortTitle : null; when: taskPanel.shortPanel }
    RowLayout {
        id: shortTitle
        parent: null
        spacing: 4
        Label {
            Layout.fillWidth: true
            Layout.leftMargin: 5
            topPadding: 2
            bottomPadding: 2
            text: taskPanel.shortHeading
            textFormat: Text.PlainText
            font.bold: true
            elide: Text.ElideRight
        }
        RowLayout {
            id: shortPagerSlot
            Layout.rightMargin: 4
        }
    }
}
