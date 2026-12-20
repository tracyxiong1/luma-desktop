import QtQuick

Rectangle {
    id: badge
    required property string sourceLabel
    required property var controller
    required property int size
    property bool critical: false
    property bool dockFiles: false
    readonly property var mark: controller.applicationBadge(sourceLabel)
    readonly property bool dark: theme.scheme === "dark"
    readonly property color base: {
        if (dockFiles) return "transparent"
        if (critical) return theme.tokens.colors.errorStrong
        if (theme.highContrast || !mark.initials) return theme.tokens.colors.accent
        const palette = dark ? ["#9abaff", "#85d5c5", "#d0afff", "#ffba91", "#8dceec", "#ffabcd"]
                             : ["#315ac2", "#00695e", "#7541b2", "#9c481c", "#11648a", "#a6326b"]
        return palette[mark.colorIndex]
    }
    implicitWidth: size
    implicitHeight: size
    radius: Math.round(size * 0.29)
    Accessible.ignored: true
    gradient: Gradient {
        GradientStop { position: 0; color: theme.highContrast ? badge.base : Qt.lighter(badge.base, 1.12) }
        GradientStop { position: 1; color: badge.base }
    }
    Loader {
        anchors.fill: parent
        active: badge.dockFiles
        sourceComponent: DockArtwork { glyph: "Files" }
    }
    Text {
        visible: !badge.dockFiles
        anchors.fill: parent
        anchors.margins: 2
        text: badge.mark.initials
        textFormat: Text.PlainText
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        font.pixelSize: Math.round(badge.size * (text.length > 1 ? 0.44 : 0.55))
        fontSizeMode: Text.Fit
        minimumPixelSize: 7
        font.bold: true
        color: theme.tokens.colors.onAccent
        Accessible.ignored: true
    }
    PanelSymbol {
        visible: !badge.dockFiles && !badge.mark.initials
        anchors.centerIn: parent
        glyph: "notifications"
        scale: badge.size * 0.6 / width
        ink: theme.tokens.colors.onAccent
    }
}
