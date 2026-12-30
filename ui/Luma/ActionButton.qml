import QtQuick
import QtQuick.Controls

Button {
    id: control
    required property var appearance
    property bool primary: false
    property bool pill: false
    property bool suppressHover: false
    readonly property var colors: appearance.tokens.colors
    readonly property bool accented: primary && enabled
    readonly property bool standardText: !flat && !highlighted && (!checked || (autoExclusive && !primary))
    readonly property bool selected: standardText && checked && enabled
    readonly property bool showHover: enabled && hovered && !suppressHover
    // Resolve content padding before the background width. Imagine reads
    // padding from the deferred background and can otherwise re-enter sizing.
    implicitWidth: Math.max(implicitContentWidth + leftPadding + rightPadding,
                            implicitBackgroundWidth + leftInset + rightInset)
    hoverEnabled: true
    horizontalPadding: appearance.tokens.space.sm
    verticalPadding: appearance.tokens.space.xxs
    // A binding on palette.buttonText also writes the disabled color group.
    palette.buttonText: !enabled && standardText ? colors.disabled : accented ? colors.onAccent : colors.text

    background: Rectangle {
        implicitWidth: 64
        implicitHeight: 24
        radius: control.pill ? height / 2 : control.appearance.tokens.radius.small
        color: {
            const palette = control.colors
            if (!control.enabled) return palette.panel
            if (control.selected) {
                const tint = control.down ? 0.15 : control.showHover ? 0.08 : 0
                return Qt.tint(palette.selection, Qt.alpha(palette.accent, tint))
            }
            if (control.down) return control.accented ? palette.accentPressed : palette.selection
            if (!control.accented) return control.showHover ? palette.header : palette.surface
            return control.showHover ? Qt.tint(palette.accent, Qt.alpha(palette.onAccent, 0.10)) : palette.accent
        }
        border.width: control.appearance.highContrast || control.visualFocus || control.selected ? 2 : 1
        border.color: control.visualFocus
            ? (control.accented ? control.colors.focusContrast : control.colors.focus)
            : control.selected ? control.colors.accent
            : control.accented ? control.colors.accentPressed
            : control.showHover ? control.colors.muted : control.colors.border
        // Retain the inner focus edge when a narrow viewport clips the outer ring.
        Rectangle {
            visible: control.visualFocus
            anchors.fill: parent
            anchors.margins: -3
            radius: parent.radius + 3
            color: "transparent"
            border.width: 2
            border.color: control.colors.focus
        }

        // Some styles ignore the disabled palette or switch to brightText while pressed.
        // Leave style-specific states and custom content items untouched.
        Binding {
            target: control.contentItem
            when: control.standardText
                && control.contentItem && "defaultIconColor" in control.contentItem
            property: "color"
            value: control.palette.buttonText
        }
    }
}
