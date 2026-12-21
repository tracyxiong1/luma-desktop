import QtQuick
import QtQuick.Window

Item {
    id: frame
    required property var targetWindow
    required property var appearance
    required property real emphasis
    property bool modalBlocked: false
    property bool canResize: true
    // Instantiate in the header stacking group, above its drag handler.
    x: -parent.x
    y: -parent.y
    width: targetWindow.width
    height: targetWindow.height
    z: 10
    visible: targetWindow.visibility === Window.Windowed
    readonly property int edge: 5
    readonly property int corner: 12
    property var lastRequest: ({})
    readonly property var handles: [
        {name:"topLeft",x:0,y:0,w:corner,h:corner,edges:Qt.TopEdge|Qt.LeftEdge,cursor:Qt.SizeFDiagCursor},
        {name:"top",x:corner,y:0,w:width-2*corner,h:edge,edges:Qt.TopEdge,cursor:Qt.SizeVerCursor},
        {name:"topRight",x:width-corner,y:0,w:corner,h:corner,edges:Qt.TopEdge|Qt.RightEdge,cursor:Qt.SizeBDiagCursor},
        {name:"left",x:0,y:corner,w:edge,h:height-2*corner,edges:Qt.LeftEdge,cursor:Qt.SizeHorCursor},
        {name:"right",x:width-edge,y:corner,w:edge,h:height-2*corner,edges:Qt.RightEdge,cursor:Qt.SizeHorCursor},
        {name:"bottomLeft",x:0,y:height-corner,w:corner,h:corner,edges:Qt.BottomEdge|Qt.LeftEdge,cursor:Qt.SizeBDiagCursor},
        {name:"bottom",x:corner,y:height-edge,w:width-2*corner,h:edge,edges:Qt.BottomEdge,cursor:Qt.SizeVerCursor},
        {name:"bottomRight",x:width-corner,y:height-corner,w:corner,h:corner,edges:Qt.BottomEdge|Qt.RightEdge,cursor:Qt.SizeFDiagCursor}
    ]
    function diagnostics() {
        const point = frame.mapToItem(targetWindow.contentItem, 0, 0)
        return {visible:visible,blocked:modalBlocked,width:width,height:height,handles:handles,canResize:canResize,
            lastRequest:lastRequest,origin:{x:point.x+targetWindow.contentItem.x,y:point.y+targetWindow.contentItem.y}}
    }
    Rectangle {
        anchors.fill: parent; color: "transparent"
        radius: frame.appearance.tokens.radius.window
        border.width: 1
        border.color: frame.appearance.highContrast ? frame.appearance.tokens.colors.border
            : frame.appearance.scheme === "dark"
                ? Qt.rgba(1, 1, 1, (50 + 52 * frame.emphasis) / 255)
                : Qt.rgba(7/255, 17/255, 32/255, (40 + 36 * frame.emphasis) / 255)
        // The inner reflection follows the same arc without changing hit targets.
        Rectangle {
            anchors.fill: parent
            anchors.margins: parent.border.width
            radius: parent.radius - parent.border.width
            visible: !frame.appearance.highContrast
            opacity: frame.emphasis
            color: "transparent"
            border.width: 1
            border.color: frame.appearance.scheme === "dark" ? "#14ffffff" : "#70ffffff"
        }
    }
    Repeater {
        model: frame.handles
        MouseArea {
            required property var modelData
            x: modelData.x; y: modelData.y; width: Math.max(0,modelData.w); height: Math.max(0,modelData.h)
            enabled: frame.canResize && !frame.modalBlocked
                && (!(modelData.edges & (Qt.LeftEdge|Qt.RightEdge)) || frame.targetWindow.minimumWidth < frame.targetWindow.maximumWidth)
                && (!(modelData.edges & (Qt.TopEdge|Qt.BottomEdge)) || frame.targetWindow.minimumHeight < frame.targetWindow.maximumHeight)
            acceptedButtons: Qt.LeftButton
            cursorShape: modelData.cursor
            onPressed: frame.lastRequest = {edges:modelData.edges,sent:frame.targetWindow.startSystemResize(modelData.edges)}
            Accessible.ignored: true
        }
    }
}
