import QtQuick

Rectangle {
    id: backdrop
    readonly property color rimColor: appearance.scheme === "dark" ? "#38ffffff" : "#99ffffff"

    component HintTip: Rectangle {
        required property PopupBackdrop faceSurface
        width: 10
        height: 10
        rotation: 45
        radius: 2
        color: faceSurface.color
        border.color: faceSurface.border.color
        Rectangle {
            visible: parent.faceSurface.glass
            anchors.fill: parent
            anchors.margins: 1
            radius: parent.radius - 1
            color: "transparent"
            border.color: parent.faceSurface.rimColor
        }
    }
    required property var appearance
    property bool desktopMenu: false
    property bool solidCenter: false
    property bool uniformCenter: solidCenter
    property bool hintSurface: false
    // Glass menu bar hints already receive a compositor shadow.
    property bool compositorShadow: false
    readonly property int shadowInset: hintSurface && !compositorShadow && !appearance.highContrast ? 5 : 0
    Repeater {
        model: backdrop.shadowInset
        delegate: Rectangle {
            required property int index
            z: -1
            anchors.fill: backdrop
            anchors.margins: -index
            transform: Translate { y: 1 }
            radius: backdrop.radius + index
            color: "#071225"
            opacity: (backdrop.shadowInset - index) * 0.018
        }
    }
    property bool reflectedEdge: desktopMenu || hintSurface
    readonly property bool glass: appearance.translucentPopups && !appearance.highContrast
    readonly property color tint: appearance.tokens.colors.panel
    radius: hintSurface ? 10 : appearance.tokens.radius.panel
    readonly property real tintAlpha: desktopMenu && appearance.scheme === "light"
        ? appearance.tokens.material.desktopMenuTintAlpha : appearance.tokens.material.popupTintAlpha
    color: Qt.rgba(tint.r, tint.g, tint.b, glass && !solidCenter ? tintAlpha : 1)
    border.color: !glass ? appearance.tokens.colors.border
        : hintSurface && appearance.scheme === "dark" ? "#55ffffff" : "#38131a26"
    // Concentrate reflected light at the lip, keeping the middle transparent
    // so the compositor's blurred scene still supplies the menu colour.
    Gradient {
        id: menuReflection
        readonly property real span: Math.min(1, 88 / Math.max(1, backdrop.height - 2))
        GradientStop { position: 0; color: appearance.scheme === "dark" ? "#32ffffff" : "#55ffffff" }
        GradientStop { position: 0.08 * menuReflection.span; color: "#16ffffff" }
        GradientStop {
            position: backdrop.uniformCenter ? 0.48 * menuReflection.span : 0.48
            color: backdrop.uniformCenter ? "#00ffffff" : "#08ffffff"
        }
        GradientStop { position: 1 - 0.16 * menuReflection.span; color: "#00ffffff" }
        GradientStop { position: 1 - 0.05 * menuReflection.span; color: "#120e1c32" }
        GradientStop { position: 1; color: "#30ffffff" }
    }
    Rectangle {
        visible: parent.glass
        anchors.fill: parent
        anchors.margins: 1
        radius: parent.radius - 1
        color: "transparent"
        gradient: parent.reflectedEdge && parent.glass ? menuReflection : null
        border.color: backdrop.rimColor
    }
}
