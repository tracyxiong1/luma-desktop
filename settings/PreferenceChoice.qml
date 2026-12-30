import QtQuick
import QtQuick.Controls

ComboBox {
    id: choice
    property bool pointerNavigation: true
    readonly property bool showHover: enabled && hovered && !down && !Window.window?.pageInMotion
    hoverEnabled: true
    // indexOfValue can run before ComboBox has populated its delegate
    // model. Resolve the saved value directly on the first binding pass.
    function savedIndex(value) {
        return model.findIndex(item => item[valueRole] === value)
    }
    function highlightedOption(window) {
        const item = popup.visible && popup.contentItem.currentItem
        return item ? window.box(item) : null
    }
    function boundedPopupHeight(limit, available) {
        // Fit whole single-line rows even when opening at the end of the list.
        const padding = 2 * popup.padding
        const row = contentItem.implicitHeight + 2 * optionPadding
        const rows = Math.max(1, Math.floor((Math.min(limit, available) - padding) / row))
        return Math.min(popup.implicitHeight, rows * row + padding)
    }
    implicitWidth: Math.max(130, contentItem.implicitWidth + leftPadding + rightPadding)
    implicitHeight: Math.max(26, contentItem.implicitHeight + 8)
    leftPadding: 10
    rightPadding: 30
    readonly property int optionLeft: 23
    readonly property int optionRight: 8
    readonly property int optionPadding: 5
    FontMetrics {
        id: labelMetrics
        font: choice.font
    }
    delegate: ItemDelegate {
        id: option
        required property int index
        width: choice.popup.availableWidth
        text: choice.textAt(index)
        highlighted: choice.highlightedIndex === index
        hoverEnabled: choice.pointerNavigation
        leftPadding: choice.optionLeft
        rightPadding: choice.optionRight
        verticalPadding: choice.optionPadding
        contentItem: Label {
            text: option.text
            textFormat: Text.PlainText
            font: choice.font
            wrapMode: Text.Wrap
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
        // Measure only while open. A short saved value can hide much longer alternatives.
        width: {
            if (!visible) return choice.width
            let widest = 0
            for (let i = 0; i < choice.count; ++i)
                widest = Math.max(widest, labelMetrics.advanceWidth(choice.textAt(i)))
            const rowWidth = Math.ceil(widest) + choice.optionLeft + choice.optionRight + 2 * padding
            return Math.min(Math.max(choice.width, rowWidth), choice.Window.width - 2 * margins)
        }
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
        textFormat: Text.PlainText
        color: choice.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        Accessible.ignored: true
    }
    background: Rectangle {
        radius: 7
        color: choice.down ? theme.tokens.colors.selection
            : choice.showHover ? theme.tokens.colors.header : theme.tokens.colors.surface
        border.width: choice.visualFocus ? 2 : 1
        border.color: choice.visualFocus ? theme.tokens.colors.focus
            : theme.highContrast ? theme.tokens.colors.text
            : choice.showHover ? theme.tokens.colors.muted : Qt.alpha(theme.tokens.colors.text, 0.17)
    }
    indicator: Rectangle {
        x: choice.width - width - 4
        anchors.verticalCenter: parent.verticalCenter
        width: 18
        height: 18
        radius: 5
        color: {
            const colors = theme.tokens.colors
            if (!choice.enabled) return colors.muted
            if (choice.down) return colors.accentPressed
            return choice.showHover ? Qt.tint(colors.accent, Qt.alpha(colors.onAccent, 0.10)) : colors.accent
        }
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
