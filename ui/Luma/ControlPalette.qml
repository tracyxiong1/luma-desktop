import QtQuick

Palette {
    required property var appearance
    readonly property var colors: appearance.tokens.colors

    window: colors.window
    windowText: colors.text
    base: colors.surface
    alternateBase: colors.panel
    text: colors.text
    button: colors.panel
    buttonText: colors.text
    toolTipBase: colors.surface
    toolTipText: colors.text
    accent: colors.accent
    highlight: colors.accent
    highlightedText: colors.onAccent
    placeholderText: colors.muted
    link: colors.accent
    light: colors.border
    mid: colors.border
    dark: colors.sidebar
    disabled.windowText: colors.disabled
    disabled.text: colors.disabled
    disabled.buttonText: colors.disabled
    disabled.placeholderText: colors.disabled
}
