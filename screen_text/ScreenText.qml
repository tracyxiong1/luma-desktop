import QtQuick
import QtQuick.Controls
import QtQuick.Shapes as Shapes
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: root
    title: qsTr("Screen Text")
    width: 570
    height: 355
    minimumWidth: 280
    minimumHeight: 132
    readonly property bool compact: width < 380 || height < 250
    visible: true
    color: "transparent"
    font: theme.uiFont
    palette: Luma.ControlPalette { appearance: theme }
    background: Luma.WindowBackdrop { targetWindow: root; appearance: theme }
    header: Luma.WindowTitleBar {
        id: chrome
        targetWindow: root
        appearance: theme
        canFullscreen: false
        implicitHeight: root.compact ? 44 : 52
        displayCaption: ""
        dragEnd: commands.x - 6
        readonly property bool labels: width >= dragStart + heading.implicitWidth + screenTool.labelWidth
            + windowTool.labelWidth + 126
        Label {
            id: heading
            x: chrome.dragStart + 3
            width: Math.max(0, chrome.dragEnd - x)
            anchors.verticalCenter: parent.verticalCenter
            text: root.title
            elide: Text.ElideRight
            font.pixelSize: theme.tokens.font.body
            font.weight: Font.DemiBold
            color: chrome.captionInk
        }
        component Command: ToolButton {
            id: command
            required property string path
            property bool showLabel: false
            readonly property int labelWidth: Math.ceil(label.implicitWidth)
            width: showLabel ? labelWidth + 46 : 32
            height: 32
            padding: 0
            hoverEnabled: true
            Accessible.name: text
            Luma.WindowHint {
                appearance: theme
                text: command.text
                visible: !command.showLabel && command.hovered && !command.down
            }
            background: Rectangle {
                radius: height / 2
                color: command.down ? theme.tokens.colors.selection
                    : command.hovered ? theme.tokens.colors.sidebar : "transparent"
                border.width: command.visualFocus ? 2 : 0
                border.color: theme.tokens.colors.focus
            }
            contentItem: Item {
                Shapes.Shape {
                    x: command.showLabel ? 11 : 7
                    y: 7
                    width: 18
                    height: 18
                    Shapes.ShapePath {
                        strokeWidth: 1.5
                        strokeColor: label.color
                        fillColor: "transparent"
                        capStyle: Shapes.ShapePath.RoundCap
                        joinStyle: Shapes.ShapePath.RoundJoin
                        PathSvg { path: command.path }
                    }
                }
                Label {
                    id: label
                    x: 34
                    visible: command.showLabel
                    anchors.verticalCenter: parent.verticalCenter
                    text: command.text
                    color: !command.enabled ? theme.tokens.colors.disabled : chrome.captionInk
                    Accessible.ignored: true
                }
            }
        }
        Luma.ToolbarSurface {
            appearance: theme
            windowActive: chrome.decoratedActive
            anchors.left: commands.left
            anchors.verticalCenter: commands.verticalCenter
            width: screenTool.width + windowTool.width
        }
        Luma.ToolbarSurface {
            appearance: theme
            windowActive: chrome.decoratedActive
            anchors.right: commands.right
            anchors.verticalCenter: commands.verticalCenter
            width: height
        }
        Row {
            id: commands
            anchors.right: parent.right
            anchors.rightMargin: root.compact ? 8 : 12
            anchors.verticalCenter: parent.verticalCenter
            Command {
                id: screenTool
                showLabel: chrome.labels
                path: "M6 2 H2 V6 M12 2 H16 V6 M2 12 V16 H6 M16 12 V16 H12 M5 9 H13"
                text: qsTr("Read Screen…")
                enabled: !reader.waiting
                onClicked: reader.readScreen()
            }
            Command {
                id: windowTool
                showLabel: chrome.labels
                path: "M4 3 H14 Q16 3 16 5 V13 Q16 15 14 15 H4 Q2 15 2 13 V5 Q2 3 4 3 Z M2 7 H16"
                text: qsTr("Read Window…")
                enabled: !reader.waiting
                onClicked: reader.readWindow()
            }
            Item { width: 8; height: 1 }
            Command {
                path: "M2 5 H16 M7 2 H11 M4 5 L5 16 H13 L14 5 M7.5 8 V13 M10.5 8 V13"
                text: qsTr("Clear")
                enabled: reader.text.length > 0
                onClicked: reader.clear()
            }
        }
    }
    onClosing: reader.clear()

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 6 : theme.tokens.space.page
        anchors.topMargin: root.compact ? 4 : 8
        spacing: root.compact ? 4 : theme.tokens.space.section

        Label {
            Layout.fillWidth: true
            visible: reader.message.length > 0
            text: reader.message
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            color: theme.tokens.colors.muted
            Accessible.role: Accessible.StaticText
        }
        ScrollView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            padding: root.compact ? 5 : 12
            background: Rectangle {
                color: theme.tokens.colors.surface
                radius: theme.tokens.radius.large
                border.color: result.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                border.width: result.activeFocus ? 2 : theme.highContrast ? 1 : 0
            }
            clip: true
            TextArea {
                id: result
                background: null
                text: reader.text
                textFormat: TextEdit.PlainText
                readOnly: true
                selectByMouse: true
                wrapMode: TextEdit.Wrap
                Accessible.name: qsTr("Recognized text")
            }
        }
    }
}
