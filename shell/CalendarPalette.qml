import QtQuick

QtObject {
    readonly property bool dark: theme.scheme === "dark"
    readonly property color marker: theme.highContrast ? theme.tokens.colors.accent : "#d82938"
    readonly property color markerText: theme.highContrast ? theme.tokens.colors.onAccent : "white"
    readonly property color secondary: theme.highContrast ? theme.tokens.colors.text
        : dark ? "#cad0db" : "#515864"
}
