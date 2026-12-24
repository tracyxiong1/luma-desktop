import QtQuick
import QtQuick.Controls

ComboBox {
    id: choice
    // indexOfValue can run before ComboBox has populated its delegate
    // model. Resolve the saved value directly on the first binding pass.
    function savedIndex(value) {
        return model.findIndex(item => item.value === value)
    }
    implicitWidth: Math.max(130, contentItem.implicitWidth + leftPadding + rightPadding)
    implicitHeight: Math.max(26, contentItem.implicitHeight + 8)
    leftPadding: 10
    rightPadding: 30
    delegate: ItemDelegate {
        id: option
        required property int index
        width: choice.popup.availableWidth
        text: choice.textAt(index)
        highlighted: choice.highlightedIndex === index
        hoverEnabled: true
        leftPadding: 23
        rightPadding: 8
        verticalPadding: 5
        contentItem: Label {
            text: option.text
            elide: Text.ElideRight
            color: option.highlighted ? theme.tokens.colors.onAccent : theme.tokens.colors.text
            Accessible.ignored: true
        }
        Label {
            x: 5
            anchors.verticalCenter: parent.verticalCenter
            text: "✓"
            visible: choice.currentIndex === option.index
            color: option.contentItem.color
            Accessible.ignored: true
        }
        background: Rectangle {
            radius: 5
            color: option.highlighted ? theme.tokens.colors.accent : "transparent"
        }
    }
    popup: Popup {
        y: choice.height + 2
        width: choice.width
        margins: 6
        padding: 4
        implicitHeight: Math.min(contentItem.implicitHeight + 2 * padding,
                                 choice.Window.height - 2 * margins)
        contentItem: ListView {
            clip: true
            implicitHeight: contentHeight
            model: choice.popup.visible ? choice.delegateModel : null
            currentIndex: choice.highlightedIndex
            highlightMoveDuration: 0
            ScrollIndicator.vertical: ScrollIndicator {}
        }
        background: Rectangle {
            radius: 9
            color: theme.tokens.colors.surface
            border.color: theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.2)
        }
    }
    contentItem: Label {
        text: choice.displayText
        color: choice.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        Accessible.ignored: true
    }
    background: Rectangle {
        radius: 7
        color: choice.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
        border.width: choice.visualFocus ? 2 : 1
        border.color: choice.visualFocus ? theme.tokens.colors.focus
            : theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.17)
    }
    indicator: Rectangle {
        x: choice.width - width - 4
        anchors.verticalCenter: parent.verticalCenter
        width: 18
        height: 18
        radius: 5
        color: !choice.enabled ? theme.tokens.colors.muted
            : choice.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent
        Repeater {
            model: 4
            Rectangle {
                required property int index
                x: index % 2 ? 8 : 5
                y: index < 2 ? 5 : 11
                width: 5
                height: 2
                radius: 1
                rotation: index === 0 || index === 3 ? -42 : 42
                color: choice.enabled ? theme.tokens.colors.onAccent : theme.tokens.colors.surface
            }
        }
    }
}
