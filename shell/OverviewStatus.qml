import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "../ui/Luma" as Luma

Window {
    id: status
    palette: Luma.ControlPalette { appearance: theme }
    required property var bridge
    required property var model
    title: "Luma Overview"
    transientParent: null
    flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    visible: !!model.scope
    width: 560
    height: 62
    color: theme.tokens.colors.transparent

    readonly property var selection: model.selection || null
    readonly property string scopeName: model.scope === "application" ? qsTr("Application overview")
        : qsTr("Window overview")
    readonly property string windowName: selection ? selection.name || qsTr("Untitled window")
        : qsTr("No windows in this workspace")
    readonly property string positionText: selection ? qsTr("%1 of %2").arg(selection.position).arg(model.windows) : ""
    readonly property string displayText: selection && model.displays > 1
        ? qsTr("Display %1").arg(selection.display) : ""
    readonly property string workspaceText: selection && selection.workspace
        ? nameForWorkspace(selection.workspace, qsTr("Desktop %1").arg(selection.workspace)) : ""
    readonly property string keyboardWorkspace: model.keyboard_workspace || ""
    readonly property bool keyboardWorkspaceAvailable: workspaceIds.includes(keyboardWorkspace)
    readonly property string keyboardWorkspaceName: !keyboardWorkspace ? "" : keyboardWorkspaceAvailable
        ? nameForWorkspace(keyboardWorkspace, qsTr("Desktop %1").arg(keyboardWorkspace))
        : qsTr("Desktop %1 unavailable").arg(keyboardWorkspace)
    readonly property string details: selection ? [positionText, workspaceText, displayText,
                     selection.minimized ? qsTr("Minimized") : ""].filter(part => part.length).join(" · ") : ""
    readonly property string announcement: keyboardWorkspace ? [scopeName, keyboardWorkspaceName].join(". ")
        : [scopeName, windowName, positionText, workspaceText, displayText,
                    selection && selection.minimized ? qsTr("Minimized") : ""].filter(part => part.length).join(". ")
    property bool presented: false
    property bool captionVisible: false
    property bool standardAnnouncement: false
    property string publishedName: ""
    property string publishedAnnouncement: ""
    property string publishedRevision: ""
    property var workspaceIds: []
    property int workspacePage: 0
    property bool choosingWorkspaceToClose: false
    readonly property bool compactWorkspaceControls: model.scope === "workspace" && width <= 300
    readonly property bool separateCaption: !!model.caption_row
    readonly property int workspacePageSize: model.workspace_page_size || 0
    readonly property int workspacePages: workspacePageSize ? Math.ceil(workspaceIds.length / workspacePageSize) : 1
    readonly property var displayedWorkspaces: workspacePageSize
        ? workspaceIds.slice(workspacePage * workspacePageSize, (workspacePage + 1) * workspacePageSize)
        : workspaceIds

    function nameForWorkspace(id, fallback) {
        const desktop = (bridge.workspaces.entries || []).find(entry => entry.id === id)
        return desktop?.custom_name || fallback
    }

    function resetWorkspacePage() {
        const index = workspaceIds.indexOf(keyboardWorkspaceAvailable ? keyboardWorkspace : model.active_workspace)
        workspacePage = workspacePageSize && index >= 0 ? Math.floor(index / workspacePageSize) : 0
    }
    onWorkspacePageSizeChanged: resetWorkspacePage()
    onKeyboardWorkspaceChanged: resetWorkspacePage()

    function publishNotification() {
        if (!visible || !presented) return
        publishedRevision = model.revision || ""
        if (captionVisible && publishedAnnouncement === announcement) return
        const direct = bridge.hasAnnouncementListener()
        if (!direct && captionVisible) {
            // Older readers need a fresh showing event after the name is set.
            captionVisible = false
            Qt.callLater(publishNotification)
            return
        }
        standardAnnouncement = direct
        publishedName = keyboardWorkspaceName || windowName
        publishedAnnouncement = announcement
        captionVisible = true
        if (direct) caption.Accessible.announce(publishedAnnouncement, Accessible.Polite)
    }
    function refreshNotification() {
        if (presented) Qt.callLater(publishNotification)
    }
    onAnnouncementChanged: refreshNotification()
    function refreshWorkspaceIds() {
        const ids = model.workspaces || []
        if (workspaceIds.length !== ids.length || workspaceIds.some((id, index) => id !== ids[index])) {
            choosingWorkspaceToClose = false
            workspaceIds = ids
            resetWorkspacePage()
        }
    }
    onModelChanged: {
        refreshWorkspaceIds()
        Qt.callLater(refreshNotification)
    }
    Component.onCompleted: refreshWorkspaceIds()
    onVisibleChanged: {
        if (visible) {
            resetWorkspacePage()
        } else {
            choosingWorkspaceToClose = false
            presented = false
            captionVisible = false
            publishedAnnouncement = ""
            publishedRevision = ""
        }
    }
    onFrameSwapped: {
        if (visible && !presented) {
            presented = true
            refreshNotification()
        }
    }

    component OverviewButton: Button {
        required property string operation
        property string targetId: ""
        property string handle: ""
        focusPolicy: Qt.NoFocus
        Layout.preferredWidth: operation === "activate" ? (status.compactWorkspaceControls ? 44 : 54)
            : status.compactWorkspaceControls ? 26 : 34
        Layout.preferredHeight: status.separateCaption ? 30 : 34
        function cancelPress() {
            if (handle.length) status.bridge.cancelSwitcherPreview(handle)
            handle = ""
        }
        onPressed: {
            cancelPress()
            handle = status.bridge.beginOverviewAction(operation, status.publishedRevision, targetId,
                                                       status.bridge.captureInput())
        }
        onClicked: {
            const original = handle
            handle = ""
            if (original.length) status.bridge.completeOverviewAction(original, status.bridge.captureInput())
        }
        onCanceled: cancelPress()
        onOperationChanged: cancelPress()
        onEnabledChanged: if (!enabled) cancelPress()
        onVisibleChanged: if (!visible) cancelPress()
        Component.onDestruction: cancelPress()
        Accessible.onPressAction: status.bridge.overviewAccessible(operation, status.publishedRevision, targetId)
    }

    component WorkspacePageButton: Button {
        required property int direction
        readonly property int destination: status.workspacePage + direction
        focusPolicy: Qt.NoFocus
        visible: status.workspacePageSize > 0
        enabled: visible && destination >= 0 && destination < status.workspacePages
        Layout.minimumWidth: 28
        Layout.preferredWidth: 28
        Layout.maximumWidth: 28
        Layout.preferredHeight: 28
        function turnPage() {
            if (enabled) status.workspacePage = destination
        }
        onClicked: turnPage()
        Accessible.onPressAction: {
            if (status.bridge.canUseOverviewControlsAccessible(status.publishedRevision)) turnPage()
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: theme.tokens.radius.panel
        color: theme.tokens.colors.panel
        border.color: theme.tokens.colors.border
        ColumnLayout {
            parent: status.separateCaption ? captionRow : captionInline
            anchors.fill: parent
            spacing: 0
            Label {
                id: summary
                Layout.fillWidth: true
                visible: !status.separateCaption
                text: status.workspaceText && summaryMetrics.advanceWidth > width
                    ? status.workspaceText : summaryMetrics.text
                textFormat: Text.PlainText
                color: theme.tokens.colors.muted
                font.pixelSize: theme.tokens.font.caption
                elide: Text.ElideRight
                Accessible.ignored: true
            }
            TextMetrics {
                id: summaryMetrics
                font: summary.font
                text: status.choosingWorkspaceToClose ? qsTr("Choose a workspace to close")
                    : status.details ? status.scopeName + " · " + status.details : status.scopeName
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: theme.tokens.space.xs
                Label {
                    id: caption
                    Layout.fillWidth: true
                    visible: status.captionVisible
                    text: status.separateCaption && status.choosingWorkspaceToClose
                        ? qsTr("Choose a workspace to close") : status.publishedName
                    textFormat: Text.PlainText
                    color: theme.tokens.colors.text
                    font.pixelSize: theme.tokens.font.subtitle
                    elide: Text.ElideRight
                    Accessible.name: status.publishedAnnouncement
                    Accessible.role: status.standardAnnouncement ? Accessible.StaticText : Accessible.Notification
                    Accessible.description: status.keyboardWorkspaceAvailable
                        ? [status.selection && status.keyboardWorkspace !== status.model.active_workspace
                            ? qsTr("Press Enter to switch desktops, or Shift+Enter to move the selected window there.")
                            : qsTr("Press Enter to switch to this desktop."),
                           status.model.can_close_workspace ? qsTr("Press Delete to close this workspace and move its windows to an adjacent workspace.") : ""]
                            .filter(part => part.length).join(" ")
                        : !status.keyboardWorkspace && status.selection && status.selection.can_close
                        ? qsTr("Press Super+W to close the selected window.") : ""
                    Accessible.focusable: false
                }
                Label {
                    visible: status.separateCaption && !!status.workspaceText
                    text: status.workspaceText
                    textFormat: Text.PlainText
                    color: theme.tokens.colors.muted
                    font.pixelSize: theme.tokens.font.caption
                    Accessible.ignored: true
                }
            }
        }
        ColumnLayout {
            anchors.fill: parent
            anchors.leftMargin: theme.tokens.space.lg
            anchors.rightMargin: theme.tokens.space.lg
            anchors.topMargin: theme.tokens.space.xs
            anchors.bottomMargin: theme.tokens.space.xs
            spacing: theme.tokens.space.xs
            Item {
                id: captionRow
                visible: status.separateCaption
                Layout.fillWidth: true
                Layout.preferredHeight: theme.tokens.space.panel
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: status.compactWorkspaceControls ? theme.tokens.space.xxs : theme.tokens.space.xs
                Item {
                    id: captionInline
                    visible: !status.separateCaption
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumWidth: 0
                }
                OverviewButton {
                    text: "‹"
                    operation: "previous"
                    enabled: status.publishedRevision.length > 0 && status.model.windows > 1
                    Accessible.name: qsTr("Previous overview window")
                }
                OverviewButton {
                    text: "›"
                    operation: "next"
                    enabled: status.publishedRevision.length > 0 && status.model.windows > 1
                    Accessible.name: qsTr("Next overview window")
                }
                OverviewButton {
                    text: qsTr("Open")
                    operation: "activate"
                    enabled: status.publishedRevision.length > 0 && !!status.selection
                    Accessible.name: qsTr("Activate selected overview window")
                }
                OverviewButton {
                    text: status.width <= 300 ? "×" : qsTr("Close")
                    operation: "close_window"
                    targetId: status.selection ? status.selection.window || "" : ""
                    Layout.preferredWidth: status.compactWorkspaceControls ? 26 : status.width <= 300 ? 34 : 50
                    enabled: status.publishedRevision.length > 0 && !!status.selection && !!status.selection.can_close
                    Accessible.name: qsTr("Close selected window")
                    ToolTip.visible: hovered && enabled
                    ToolTip.delay: 500
                    ToolTip.text: Accessible.name
                }
                OverviewButton {
                    text: status.separateCaption ? "↗" : qsTr("Move")
                    operation: "move_to_other_display"
                    targetId: status.selection ? status.selection.window || "" : ""
                    Layout.preferredWidth: status.compactWorkspaceControls ? 26 : status.separateCaption ? 34 : 54
                    visible: status.model.displays > 1
                    enabled: status.publishedRevision.length > 0 && !status.keyboardWorkspace
                        && !!status.selection && !!status.selection.can_move_to_other_display
                    Accessible.name: qsTr("Move selected window to another display")
                    Accessible.description: qsTr("Super+Shift+Up")
                    ToolTip.visible: hovered && enabled
                    ToolTip.delay: 500
                    ToolTip.text: Accessible.name
                }
                OverviewButton {
                    text: "+"
                    operation: "create_workspace"
                    visible: status.model.scope === "workspace"
                    enabled: status.publishedRevision.length > 0 && !!status.model.can_create_workspace
                    Accessible.name: qsTr("Create workspace")
                    Accessible.description: status.model.can_create_workspace
                        ? qsTr("Insert creates a workspace. Shift+Insert moves the selected window to a new workspace.")
                        : qsTr("Workspace limit reached")
                }
                OverviewButton {
                    text: "−"
                    operation: "close_workspace"
                    targetId: status.model.active_workspace || ""
                    visible: status.model.scope === "workspace"
                    enabled: status.publishedRevision.length > 0 && !!status.model.can_close_workspace
                    Accessible.name: qsTr("Close current workspace")
                    Accessible.description: enabled ? qsTr("Moves its windows to the adjacent workspace.")
                        : qsTr("At least one workspace must remain.")
                    ToolTip.visible: hovered && enabled
                    ToolTip.delay: 500
                    ToolTip.text: qsTr("Close current workspace")
                }
                Button {
                    text: status.choosingWorkspaceToClose ? "✓" : "…"
                    focusPolicy: Qt.NoFocus
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: status.separateCaption ? 30 : 34
                    visible: status.model.scope === "workspace" && !!status.model.can_close_workspace
                    enabled: status.publishedRevision.length > 0
                    Accessible.name: status.choosingWorkspaceToClose ? qsTr("Cancel choosing a workspace")
                        : qsTr("Choose a workspace to close")
                    ToolTip.visible: hovered && enabled
                    ToolTip.delay: 500
                    ToolTip.text: Accessible.name
                    function toggleMode() {
                        if (visible && enabled) status.choosingWorkspaceToClose = !status.choosingWorkspaceToClose
                    }
                    onClicked: toggleMode()
                    Accessible.onPressAction: {
                        if (status.bridge.canUseOverviewControlsAccessible(status.publishedRevision)) toggleMode()
                    }
                }
                OverviewButton {
                    text: qsTr("Esc")
                    operation: "cancel"
                    leftPadding: theme.tokens.space.xxs
                    rightPadding: theme.tokens.space.xxs
                    font.pixelSize: theme.tokens.font.caption
                    enabled: status.publishedRevision.length > 0
                    Accessible.name: qsTr("Close overview")
                }
            }
            RowLayout {
                visible: status.workspaceIds.length > 0
                Layout.alignment: Qt.AlignHCenter
                spacing: 4
                WorkspacePageButton {
                    direction: -1
                    text: "‹"
                    Accessible.name: qsTr("Previous workspace page")
                }
                GridLayout {
                    columns: status.workspacePageSize || status.model.workspace_columns || 1
                    Layout.preferredWidth: status.workspacePageSize ? status.workspacePageSize * 32 - 4 : -1
                    columnSpacing: 4
                    rowSpacing: 4
                    Repeater {
                        model: status.displayedWorkspaces
                        delegate: OverviewButton {
                            required property string modelData
                            targetId: modelData
                            operation: status.choosingWorkspaceToClose ? "close_workspace" : "switch_workspace"
                            text: status.choosingWorkspaceToClose ? "×" + modelData : modelData
                            clip: true
                            leftPadding: theme.tokens.space.xxs
                            rightPadding: theme.tokens.space.xxs
                            font.pixelSize: theme.tokens.font.caption
                            Layout.preferredWidth: 28
                            Layout.preferredHeight: 28
                            Layout.minimumWidth: 28
                            Layout.maximumWidth: 28
                            readonly property bool current: status.model.active_workspace === targetId
                            enabled: status.publishedRevision.length > 0 && (status.choosingWorkspaceToClose || !current)
                            readonly property string workspaceName: status.nameForWorkspace(targetId, targetId)
                            Accessible.name: status.choosingWorkspaceToClose ? qsTr("Close workspace %1").arg(workspaceName)
                                : current ? qsTr("Current workspace %1").arg(workspaceName)
                                    : qsTr("Switch to workspace %1").arg(workspaceName)
                        }
                    }
                }
                WorkspacePageButton {
                    direction: 1
                    text: "›"
                    Accessible.name: qsTr("Next workspace page")
                }
            }
        }
    }
}
