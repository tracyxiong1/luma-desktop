import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Shapes as Shapes
import QtQuick.Window
import QtQml.Models
import "../ui/Luma" as Luma

ApplicationWindow {
    id: shellWindow
    readonly property color menuDivider: theme.highContrast ? theme.tokens.colors.border
        : Qt.alpha(theme.tokens.colors.text, 0.18)
    palette: Luma.ControlPalette { appearance: theme }
    Instantiator {
        model: wallpapers.displays
        delegate: WallpaperWindow {
            required property var modelData
            bridge: desktop
            background: wallpapers.get(modelData.name)
        }
    }
    DeferredWindow {
        requested: desktop.ready && desktopItems.hasContent
        sourceComponent: DesktopItemsWindow { bridge: desktop }
    }
    TopPanel {
        id: topPanel
        bridge: desktop
        searchComponent: launcherButton.launcherComponent
    }
    DeferredWindow {
        requested: desktop.screenSharingGeneration.length > 0
        sourceComponent: ScreenSharingIndicator { bridge: desktop }
    }
    DeferredWindow {
        id: keyboardPreview
        readonly property var display: desktop.switcherOutput
        requested: shellWindow.switcherState.active && shellWindow.switcherState.keyboard
            && shellWindow.switcherState.mode === "applications" && keyboardPreview.display.height >= 360
        sourceComponent: Window {
            id: overlay
            title: "Luma Switcher Preview"
            transientParent: null
            flags: Qt.Window | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
            visible: keyboardPreview.requested
            color: "transparent"
            width: Math.min(760, (keyboardPreview.display.width ?? 784) - 24)
            height: 192
            readonly property int total: shellWindow.switcherIcons.length
            // Fit more apps before scrolling, keeping a legible minimum tile.
            readonly property int slots: Math.min(total, Math.max(1, Math.floor((width - 60) / 72)))
            readonly property int pitch: Math.min(100, Math.floor((width - 60) / Math.max(1, slots)))
            readonly property int first: Math.max(0, Math.min(total - slots,
                shellWindow.selectedIndex - Math.floor(slots / 2)))
            // The first mapped frame can precede Canvas textures on a new output.
            // Present the plate and its artwork together.
            readonly property bool painted: slots > 0 && iconRow.children.length >= slots
                && Array.from(iconRow.children).every(item => item.artworkReady !== false)
            // Keep the shadow inside the transparent input-free surface.
            Repeater {
                model: theme.highContrast ? 0 : 8
                Rectangle {
                    required property int index
                    anchors.centerIn: parent
                    anchors.verticalCenterOffset: 6
                    width: previewPlate.width + 4 * index
                    height: previewPlate.height + 4 * index
                    radius: previewPlate.radius + 2 * index
                    color: "#091327"
                    opacity: overlay.painted ? 0.055 - index * 0.006 : 0
                }
            }
            Rectangle {
                id: previewPlate
                opacity: overlay.painted ? 1 : 0
                anchors.centerIn: parent
                width: overlay.slots * overlay.pitch + 32
                height: 144
                radius: 30
                color: theme.tokens.colors.panel
                border.color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
                border.width: theme.highContrast ? 2 : 1
                Repeater {
                    model: 2
                    Label {
                        required property int index
                        visible: index ? overlay.first + overlay.slots < overlay.total : overlay.first > 0
                        text: index ? "›" : "‹"
                        x: index ? parent.width - 17 : 1
                        y: 10
                        width: 16
                        height: 100
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        font.pixelSize: 22
                        color: theme.tokens.colors.muted
                        Accessible.ignored: true
                    }
                }
                Row {
                    id: iconRow
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: 10 + (100 - overlay.pitch) / 2
                    Repeater {
                        model: overlay.slots
                        delegate: Item {
                            required property int index
                            readonly property int position: overlay.first + index
                            readonly property bool artworkReady: previewIcon.artworkReady
                            width: overlay.pitch
                            height: width
                            Rectangle {
                                anchors.fill: parent
                                anchors.margins: 2
                                radius: 22
                                visible: parent.position === shellWindow.selectedIndex
                                color: theme.tokens.colors.selection
                                border.color: theme.tokens.colors.focus
                                border.width: theme.highContrast ? 3 : 1
                            }
                            ApplicationIcon {
                                id: previewIcon
                                anchors.centerIn: parent
                                width: parent.width - 16
                                height: width
                                info: shellWindow.switcherIcons[parent.position] ?? ({ name: "" })
                                useArtwork: true
                                Accessible.ignored: true
                            }
                        }
                    }
                }
                Label {
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: parent.width - 36
                    horizontalAlignment: Text.AlignHCenter
                    y: 113
                    text: shellWindow.selectedEntry.name ?? ""
                    textFormat: Text.PlainText
                    font.pixelSize: theme.tokens.font.body
                    font.weight: Font.DemiBold
                    color: theme.tokens.colors.text
                    elide: Text.ElideRight
                    // The Dock already announces each selection.
                    Accessible.ignored: true
                }
            }
        }
    }
    DeferredWindow {
        requested: !!desktop.overview.scope
        sourceComponent: OverviewStatus { bridge: desktop; model: desktop.overview }
    }
    DeferredWindow {
        requested: desktop.workRailStatus.active === true
        sourceComponent: WorkRailStatus { bridge: desktop; model: desktop.workRailStatus }
    }
    DeferredWindow {
        requested: desktop.ready && desktop.screenKeyboard.visible === true && !!desktop.screenKeyboard.size
        sourceComponent: ScreenKeyboard { bridge: desktop }
    }
    DeferredWindow {
        requested: desktop.ready && !!notifications.banner.ticket && !topPanel.notificationCenterOpen
        sourceComponent: NotificationBanner {
            bridge: desktop
            controller: notifications
            centerOpen: topPanel.notificationCenterOpen
        }
    }
    DeferredWindow {
        requested: desktop.contentOpen.opened
        sourceComponent: ContentOpenWindow { bridge: desktop; controller: desktop.contentOpen }
    }
    visible: desktop.dockReady
    width: 520
    height: 76
    title: "Luma"
    color: theme.tokens.colors.transparent
    readonly property bool verticalDock: desktop.dockPosition !== "bottom"
    // Bottom glass is shallower than a sidebar, with the same icon scale.
    // Constrained outputs still scale down with their actual surface.
    readonly property int bottomHeight: theme.dockSize === "small" ? 66 : theme.dockSize === "large" ? 90 : 76
    readonly property int bottomTrim: theme.dockSize === "small" ? 5 : theme.dockSize === "large" ? 7 : 6
    // Horizontal pitch follows the preferred size even when the compositor
    // trims excess glass on a narrow output. Keep vertical margins physical.
    readonly property bool widthTrimmed: !verticalDock && bottomHeight <= 76 && height < bottomHeight
        && height >= 48 && width < 488 && !theme.highContrast && !switcherState.active && !minimizedRepeater.count
    readonly property int insetReduction: !verticalDock && (height === bottomHeight || widthTrimmed) ? bottomTrim : 0
    function dockMetric(value) {
        const thickness = verticalDock ? width : (widthTrimmed ? bottomHeight : height) + 2 * insetReduction
        return Math.round(value * Math.min(thickness, 104) / 88)
    }
    // At rest use a flat center for fractional-scale rounding.
    function stripWeight(distance) {
        // Use one curve through motion and rest. Changing its radius when a
        // name appears makes the adjacent icons shrink and grow in place.
        if (distance >= 1.5) return 0
        const t = Math.max(0, distance - 0.04) / 1.46
        // Keep the outer neighbor moving by more than one raster pixel at 1x.
        // Preserve the shared peak and ease back to zero at the same boundary.
        const shoulder = Math.max(0, Math.min(1, (distance - 0.7) / 0.5))
        return (1 - t*t) * (1 - t*t) * (1 + 0.6 * shoulder*shoulder * (3 - 2*shoulder))
    }
    // Follow the current pointer directly when remote magnification is enabled.
    // Easing trails the local cursor and queues obsolete frames on slower links.
    readonly property int stripMotionDuration: iconStrip && desktop.headlessPreview
        ? 0 : theme.tokens.motion.control
    // Spread only the artwork. Fitted cells need their full width for zoom.
    component StripSpread: DockHoverMotion {
        required property real distance
        required property real weight
        duration: shellWindow.stripMotionDuration
        animated: shellWindow.iconStrip && theme.dockMagnification && !theme.reduceMotion
        // Keep a fully magnified icon on its center pixel at pointer rest.
        targetValue: animated && weight < 1 && !shellWindow.fittedCell && !dockLayout.scrollingStrip
            ? shellWindow.dockMetric(5) * distance * weight : 0
    }
    function dockAxis(point) { return verticalDock ? point.y : point.x }
    function dockExtent(item) { return verticalDock ? item.height : item.width }
    function offersDockFiles(drag) {
        return drag.formats.indexOf("text/uri-list") >= 0 && (drag.supportedActions & Qt.CopyAction)
    }
    // Fit ten 24px targets, nine 2px gaps, two 3px separators and the
    // outer padding. Keep the stacked layout for Large and separate previews.
    readonly property bool denseStrip: !verticalDock && (height === bottomHeight || widthTrimmed) && bottomHeight <= 76
        && width < dockMetric(400) && width >= 10 * 24 + 9 * 2 + 6 + 2 * dockMetric(8)
        && !theme.highContrast && !switcherState.active && !minimizedRepeater.count
    readonly property bool narrowDock: (width < dockMetric(400) && !denseStrip)
        || (!verticalDock && !widthTrimmed && height + 2 * insetReduction < 76)
    readonly property bool compactBottom: narrowDock && !verticalDock
    readonly property bool regularBottom: !narrowDock && !verticalDock
    readonly property bool iconStrip: regularBottom && !theme.highContrast && !switcherState.active
    // Give the labelled controls the empty app viewport on a wide contrast Dock.
    readonly property bool wideLabels: theme.highContrast && regularBottom && width >= dockMetric(400)
        && !switcherState.active && !dockRepeater.count && !minimizedRepeater.count
    readonly property bool dockArtwork: iconStrip || (verticalDock
        && !theme.highContrast && !switcherState.active)
    // Use the short surface’s vertical inset to enlarge both stacked rows.
    readonly property bool stackedArtwork: !verticalDock && !iconStrip && !theme.highContrast && !switcherState.active
    readonly property bool shortTools: stackedArtwork && height < 66
    readonly property bool toolArtworkEnabled: dockArtwork || stackedArtwork
    // Keep the application group ahead of utilities on either edge.
    // Without pins the first running app must not take the launcher hit target.
    readonly property bool applicationsBeforeTools: iconStrip || verticalDock
    readonly property bool launcherFirst: applicationsBeforeTools && !desktop.applications.hasPins
    // Fit the first four pins beside the six fixed controls before
    // scrolling. Keep their pitch stable when additional applications open.
    // Retire closed apps immediately but keep the original launcher pitch.
    readonly property int stripEntries: Math.max(dockRepeater.count, launcherButton.heldEntries)
    readonly property bool utilitiesOnly: iconStrip && !stripEntries && !minimizedRepeater.count
    // Six controls share five gaps. Only Trash needs a separator on an empty desktop.
    readonly property int utilitySpace: width - 2 * dockMetric(8) - stripDividerGap - 5 * stripGap
    readonly property int fittedCell: {
        if (!iconStrip) return 0
        // A separate preview needs roughly two pitches. Leave room for
        // one whole card beside an app, then scroll additional entries.
        const previews = minimizedRepeater.count
        const slots = 6 + Math.min(previews ? 3 : 4, stripEntries + 2 * previews)
        const usable = width - 2 * dockMetric(8) - (utilitiesOnly ? 1 : 2) * stripDividerGap
        let cell = Math.floor((usable + stripGap) / slots) - stripGap
        if (previews) {
            const reserved = previewWidth + 2 * stripGap + theme.tokens.space.hairline
            cell = Math.min(cell, Math.floor((usable + stripGap - reserved) / 7) - stripGap)
        }
        return cell < dockMetric(theme.dockMagnification ? 56 : 48) ? cell : 0
    }
    readonly property int stripIconSize: {
        if (!fittedCell) return dockMetric(48)
        const pitch = fittedCell + stripGap
        // Keep the dense artwork size until the full magnification allowance
        // fits. A hard change from 87% to 80% would shrink icons on resize.
        const compact = Math.min(dockMetric(33), Math.floor(pitch * 0.87))
        const size = theme.dockMagnification ? Math.max(compact, Math.floor(pitch * 0.8))
                                             : Math.floor(pitch * 0.9)
        return Math.min(dockMetric(denseStrip ? 33 : 48), fittedCell, size)
    }
    readonly property int stripEdgeTarget: fittedCell ? Math.min(dockMetric(11),
        Math.max(6, Math.floor((fittedCell - 24) / 2))) : dockMetric(11)
    readonly property int stripGap: denseStrip ? 2 : dockMetric(theme.dockMagnification ? 4 : 6)
    readonly property real stripBleed: iconStrip && theme.dockMagnification ? (stripGap - dockMetric(2)) / 2 : 0
    readonly property int stripDividerGap: denseStrip ? 3 : iconStrip ? dockMetric(theme.dockMagnification ? 5 : 8) : 0
    // Five utilities and Trash share the app pitch. Preserve full-size
    // icons at capacity, then let the app viewport handle overflow.
    readonly property int previewWidth: dockMetric(76)
    readonly property int stripCell: stripMetrics.cell
    readonly property var stripMetrics: {
        if (!iconStrip) return {cell: 0}
        if (utilitiesOnly) return {cell: Math.floor(utilitySpace / 6)}
        if (fittedCell) return {cell: fittedCell}
        // A row can retire one frame before the panel shrinks. Keep the
        // existing pitch until the compositor actually removes the space,
        // otherwise the first recent app expands across the old divider.
        const previews = minimizedRepeater.count
        const pitch = dockMetric(60) + dockMetric(2)
        const trim = 2 * (dockMetric(8) + dockMetric(5)) - dockMetric(4)
        // The panel grants one pitch per thumbnail. Its actual, wider
        // rectangle is accounted for separately in reserved below.
        const capacity = Math.floor((width - trim) / pitch) - 6 - previews
        const entries = Math.max(stripEntries, capacity)
        const slots = 6 + entries
        // Separate window previews have a fixed aspect ratio and their own divider.
        const reserved = previews ? previews * (previewWidth + stripGap) + stripGap + theme.tokens.space.hairline : 0
        // Conversely, a thumbnail can arrive before the wider panel.
        // Keep its final pitch if the compositor can fit every slot with
        // both 16px Dock margins. Overflow must use the actual viewport.
        const ideal = trim + pitch * (slots + previews)
        const allocation = previews && ideal > width && ideal <= desktop.outputWidth - 2 * 16 ? ideal : width
        const available = allocation - 2 * (dockMetric(8) + stripDividerGap) - reserved
        const uniform = Math.floor((available + (entries ? stripGap : 0)) / slots) - stripGap
        // Reserve enough space for 25% growth inside each app hit target.
        const appPitch = dockMetric(60) + stripGap - 2 * stripBleed
        const utilities = Math.floor((available + stripGap - entries * appPitch) / 6) - stripGap
        const cell = Math.max(stripIconSize, theme.dockMagnification ? Math.min(uniform, utilities) : uniform)
        // The app grid uses narrower gaps than the utility groups. Give
        // apps their reserved magnification space before leaving a blank
        // slot after the last preview. Keep the same pitch during retirement.
        if (previews && entries && theme.dockMagnification) {
            const gap = dockMetric(2)
            const room = available + stripGap - 6 * (cell + stripGap)
                + (previews + 1) * (stripGap - gap)
            return {cell: cell, appWidth: Math.min(dockMetric(60), Math.floor(room / entries) - gap)}
        }
        return {cell: cell}
    }
    readonly property bool shortSidebar: verticalDock && height < 280
    // Stack the two buttons in each group only if two app rows also fit:
    // 32 margin + 24 gaps + 3×54 controls + 42 Trash + 2×54 apps + 8 gap.
    readonly property bool pairedUtilities: verticalDock && !spaciousSidebar && height < dockMetric(376)
    // Keep the upper edge of magnified artwork inside the stationary hit target.
    readonly property int dockUtilityHeight: iconStrip && theme.dockMagnification ? dockLayout.height
        : shortTools ? height - 6 : shortSidebar ? 38
        // The hovered scroll thumb uses all six pixels below the icon row.
        : widthTrimmed ? Math.min(height - (dockLayout.scrollingStrip ? 6 : 4), dockMetric(54)) : dockMetric(54)
    // Preserve full-size tools when the compositor removes unused app rows.
    // Constrained outputs still fall back to the compact layout.
    readonly property int sidebarEntries: dockRepeater.count + minimizedRepeater.count
    readonly property bool spaciousSidebar: verticalDock && dockArtwork && height >= dockMetric(
        sidebarEntries === 0 ? 342 : sidebarEntries === 1 ? 396 : sidebarEntries === 2 ? 458 : 518)
    readonly property int sideIconSize: dockMetric(spaciousSidebar ? 40 : 36)
    // On a one-row sidebar give the leftover height to the paired tools so
    // the neighbouring app borders stay outside the viewport.
    readonly property int pairedToolHeight: {
        if (!shortSidebar) return 24
        const room = dockLayout.height - 4 * dockLayout.rowSpacing - dockUtilityHeight - dockMetric(32)
        const row = dockMetric(54)
        if (room >= 48 + 2 * row + dockMetric(theme.tokens.space.md)) return 24
        return Math.max(24, Math.min(38, Math.floor((room - row) / 2)))
    }
    // Expand the four side tools only after reserving two full app rows.
    readonly property int dockUtilityRowHeight: shortTools ? Math.floor((dockUtilityHeight - dockMetric(theme.tokens.space.xs)) / 2)
        : iconStrip || wideLabels ? dockUtilityHeight : pairedUtilities ? pairedToolHeight
        : spaciousSidebar ? dockMetric(44)
        : dockArtwork ? Math.min(dockMetric(30), dockMetric(25) + Math.floor((height - dockMetric(376)) / 4))
        : dockMetric(25)
    readonly property int dockGroupHeight: pairedUtilities ? dockUtilityRowHeight
        : verticalDock && dockArtwork ? 2 * dockUtilityRowHeight + dockMetric(theme.tokens.space.xs) : dockUtilityHeight
    // At 320 px a Large Dock has 288 px for its entire grid. Reserve at
    // least 24 px each for activation and the menu, plus a separate grip.
    readonly property int dockUtilityWidth: wideLabels
        ? Math.floor((width - 2 * dockSpacing - dockMetric(54) - dockMetric(42) - 4 * dockLayout.columnSpacing) / 2)
        : iconStrip ? 2 * stripCell + stripGap : pairedUtilities ? width - 2 * dockSpacing
        : compactBottom ? Math.min(48, dockMetric(58)) : dockMetric(58)
    readonly property int dockUtilityCaption: wideLabels && width >= dockMetric(496) ? dockMetric(theme.tokens.font.body) : compactBottom || pairedUtilities
        ? Math.min(theme.tokens.font.micro, dockMetric(theme.tokens.font.caption))
        : dockMetric(theme.tokens.font.caption)
    readonly property int dockSpacing: verticalDock ? (pairedUtilities ? theme.tokens.space.xs : dockMetric(6))
        : compactBottom ? theme.tokens.space.xs : dockMetric(theme.tokens.space.section)
    readonly property bool compactSwitcher: narrowDock && switcherState.active
    readonly property int availableDockPopupHeight: Math.max(1,
        (verticalDock ? desktop.outputHeight : desktop.dockGeometry.y) - topPanel.height - theme.tokens.space.md)
    readonly property int dockWorkspaceMenuHeight: Math.min(480, availableDockPopupHeight)
    readonly property int launcherPopupHeight: Math.min(484, availableDockPopupHeight)
    readonly property int dockWorkspaceMenuWidth: dockPopupWidth(360)
    readonly property int launcherPopupWidth: dockPopupWidth(480)
    readonly property int dockWindowMenuWidth: dockPopupWidth(280)
    function dockPopupWidth(preferred) {
        const dock = desktop.dockGeometry
        const free = !verticalDock ? desktop.outputWidth - theme.tokens.space.xl
            : desktop.dockPosition === "left" ? desktop.outputWidth - dock.x - dock.width - theme.tokens.space.md
            : dock.x - theme.tokens.space.md
        return Math.min(preferred, Math.max(1, free - theme.tokens.space.xl))
    }
    function dockPopupPosition(left, top, popupWidth) {
        const dock = desktop.dockGeometry
        const margin = theme.tokens.space.xl
        if (verticalDock) {
            const gap = theme.tokens.space.md
            return Qt.point(desktop.dockPosition === "left" ? dock.width + gap : -popupWidth - gap, top - dock.y)
        }
        const x = Math.max(margin, Math.min(left, desktop.outputWidth - popupWidth - margin))
        return Qt.point(x - dock.x, top - dock.y)
    }
    function popupAlongDockButton(button, popupWidth, popupHeight) {
        const dock = desktop.dockGeometry
        // Observe layout moves even when the Dock surface keeps its size.
        const point = button.parent === dockLayout
            ? Qt.point(dockLayout.x + button.x, dockLayout.y + button.y)
            : button.parent.mapToItem(shellWindow.contentItem, button.x, button.y)
        const sideOffset = Math.round((button.height - popupHeight) / 2)
        const top = verticalDock ? Math.max(topPanel.height, Math.min(dock.y + point.y + sideOffset,
            desktop.outputHeight - popupHeight - theme.tokens.space.md))
            : dock.y - popupHeight - theme.tokens.space.md
        const offset = verticalDock ? 0 : Math.round((button.width - popupWidth) / 2)
        return dockPopupPosition(dock.x + point.x + offset, top, popupWidth)
    }
    function hintTargetCenter(button) {
        // Keep the native window stationary while the artwork moves inside its cell.
        // The chooser occupies part of the app button, but not its artwork.
        if (iconStrip && button.parent?.activationButton === button && button.parent.icon)
            return button.parent.mapToItem(contentItem, button.parent.width / 2, button.parent.height / 2)
        if (button instanceof ToolArtwork && iconStrip)
            return button.parent.mapToItem(contentItem, button.x + button.width / 2, button.y + button.height / 2)
        return button.mapToItem(contentItem, button.width / 2, button.height / 2)
    }
    function dockNameHintPosition(button, hintWidth, hintHeight) {
        const dock = desktop.dockGeometry
        if (button instanceof ToolArtwork) {
            const center = shellWindow.hintTargetCenter(button)
            if (verticalDock)
                return dockPopupPosition(0, dock.y + center.y - hintHeight / 2, hintWidth)
            return dockPopupPosition(dock.x + center.x - hintWidth / 2,
                                     dock.y - hintHeight - theme.tokens.space.md, hintWidth)
        }
        const entry = button.parent
        const x = dockLayout.x + dockApplications.x + apps.x + entry.x + button.x - dockApplications.contentX
        const y = dockLayout.y + dockApplications.y + apps.y + entry.y + button.y - dockApplications.contentY
        const left = iconStrip && entry.activationButton === button && entry.icon
            ? dock.x + hintTargetCenter(button).x - hintWidth / 2
            : dock.x + x + (button.width - hintWidth) / 2
        const top = verticalDock ? Math.max(topPanel.height + theme.tokens.space.md,
            Math.min(dock.y + y + (button.height - hintHeight) / 2,
                     desktop.outputHeight - hintHeight - theme.tokens.space.md))
            : dock.y - hintHeight - theme.tokens.space.md
        return dockPopupPosition(left, top, hintWidth)
    }
    QtObject {
        id: dockHint
        // A native application menu can still deliver hover events to
        // neighboring icons. Keep the shared hint surface out of its way.
        property Popup applicationMenu: null
        property Item anchorItem: null
        property Item gripAnchor: null
        property point fileOfferPosition: Qt.point(-1, -1)
        readonly property Item fileDropAnchor: {
            if (!desktop.dockGeometry.visible || !dockApplications.visible || dockApplications.moving
                    || dockFileScrollStart.containsDrag || dockFileScrollEnd.containsDrag) return null
            const strip = shellWindow.buttonGeometry(dockApplications, true)
            const x = fileOfferPosition.x - strip.x
            const y = fileOfferPosition.y - strip.y
            if (!dockApplications.insideStrip(Qt.point(x, y))) return null
            const entry = apps.childAt(x + dockApplications.contentX - apps.x, y + dockApplications.contentY - apps.y)
            const button = entry?.activationButton
            if (!button?.enabled) return null
            return entry.previewArea || button.rejectsFileDrop ? button : null
        }
        // Qt can replay an old local Enter when the Dock is resized.
        readonly property bool overDock: desktop.pointerOverDock
        readonly property Item pointerAnchor: overDock && anchorItem?.showNameHint ? anchorItem : null
        // Preserve dwell across gaps inside the strip only. A real exit can
        // arrive after Qt clears the hovered item, while crossingDelay runs.
        onOverDockChanged: if (!overDock) resetPointerDwell()
        readonly property Item dragAnchor: dockApplications.pinRemove || dockApplications.pinInsert
            ? dockApplications.pinDragGrip : null
        readonly property Item keyboardAnchor: {
            const control = shellWindow.activeFocusItem
            if (!desktop.rootFocused || !desktop.dockKeyboard.active || !control?.dockEntry)
                return null
            const entry = control.parent
            const button = entry.activationButton
            const start = shellWindow.verticalDock ? apps.y + entry.y : apps.x + entry.x
            const end = start + shellWindow.dockExtent(entry)
            return button.nameHintNeeded && button.allowFeedback
                && start >= dockApplications.scrollPosition
                && end <= dockApplications.scrollPosition + dockApplications.viewportExtent ? button : null
        }
        property bool pointerReady: false
        property bool resettingForOutput: false
        readonly property string outputLayout: desktop.panelDisplays
            .map(output => [output.name, output.width, output.height, output.scale].join(":")).join(";")
        function finishOutputReset() { resettingForOutput = false }
        onOutputLayoutChanged: {
            if (!hintAnchor) return
            // The compositor retires the old popup role when it relays out the Dock.
            // Present the passive hint again from its current hover or keyboard anchor.
            resettingForOutput = true
            Qt.callLater(finishOutputReset)
        }
        // Use the same outside edge as name hints. An attached ToolTip
        // would be clipped to the Dock and cover the result of the drop.
        // Hiding dismisses only this visual result. Keep the description
        // available to accessibility clients until the normal timeout.
        readonly property bool dockPresented: desktop.dockGeometry.visible
        readonly property string resultMessage: desktop.dockTrash.busy ? "" : desktop.dockTrash.message
        property bool resultDismissed: false
        onResultMessageChanged: resultDismissed = false
        onDockPresentedChanged: if (!dockPresented && resultMessage) resultDismissed = true
        // Skip transient tooltip windows while sweeping across magnified icons.
        // Keep the initial delay shared across entries, but only present a
        // name after the pointer has rested on its current target.
        // Timer.restart() briefly clears running. Keep the dwell state
        // stable across restarts instead of expanding between pointer events.
        property bool settling: false
        readonly property Timer settleDelay: Timer {
            interval: 160
            onTriggered: dockHint.settling = false
        }
        property int sweepSteps: 0
        onSettlingChanged: if (!settling) sweepSteps = 0
        function waitForRest() {
            // A single step from a settled name needs only a short pause.
            // Continued movement restarts the full sweep window.
            // A short pause at a reversal can exceed 160 ms. Keep the
            // remote sweep active through it without delaying single steps.
            settleDelay.interval = pointerSettled ? 72 : sweeping && sweepSteps >= 3 ? 210 : 160
            settling = true
            settleDelay.restart()
        }
        property int sweepCount: 0
        onSweepingChanged: if (sweeping) ++sweepCount
        // This delay controls name hints independently of magnification.
        readonly property bool sweeping: desktop.headlessPreview
            && shellWindow.iconStrip && theme.dockMagnification && !theme.reduceMotion && settling
        readonly property bool pointerSettled: pointerReady && !settling
        readonly property bool trashResult: trashButton.visible && trashButton.enabled
            && dockPresented && !trashDrop.containsDrag && !trashMenuLoader.item?.visible
            && !resultDismissed && resultMessage.length > 0
            && !(pointerSettled && pointerAnchor && pointerAnchor !== trashButtonArtwork)
        readonly property Item hintAnchor: dragAnchor || fileDropAnchor || keyboardAnchor || gripAnchor
            || (trashResult ? trashButtonArtwork : pointerAnchor)
        readonly property string source: dragAnchor ? "drag" : fileDropAnchor
            ? (fileDropAnchor.rejectsFileDrop ? "file-rejected" : "file-drop")
            : keyboardAnchor ? "keyboard" : gripAnchor ? "grip" : trashResult ? "trash-result" : "pointer"
        readonly property bool menuOpen: !!applicationMenu || !!trashMenuLoader.item?.visible
            || !!launcherLoader.item?.visible || !!workspaceButton.menu?.visible || !!topMenusButton.menu?.visible
        readonly property bool requested: !resettingForOutput && !menuOpen
            && (dragAnchor !== null || fileDropAnchor !== null || keyboardAnchor !== null
                || gripAnchor !== null || trashResult || (pointerAnchor !== null && pointerSettled))
        readonly property string text: dragAnchor ? (dockApplications.pinRemove ? qsTranslate("Dock", "Remove from Dock") : qsTranslate("Dock", "Pin to Dock"))
            : fileDropAnchor ? (fileDropAnchor.rejectsFileDrop ? qsTranslate("Dock", "Choose an app that opens files")
                : qsTranslate("Dock", "Drop files on an application icon"))
            : source === "trash-result" ? resultMessage : hintAnchor ? hintAnchor.text : ""
        readonly property Timer pointerDelay: Timer {
            interval: 300
            onTriggered: dockHint.pointerReady = true
        }
        // Count the first dwell across neighbouring icons, even before a
        // hint is shown. Gaps have no anchor, so never show a stale name.
        readonly property Timer crossingDelay: Timer {
            interval: 180
            onTriggered: dockHint.resetPointerDwell()
        }
        function resetPointerDwell() {
            crossingDelay.stop()
            pointerDelay.stop()
            pointerReady = false
        }
        onPointerAnchorChanged: {
            if (pointerAnchor) {
                crossingDelay.stop()
                // Track each target even before the shared initial dwell
                // elapses. Otherwise its timer can reveal an intermediate
                // name while the pointer is still crossing the strip.
                if (shellWindow.iconStrip || shellWindow.verticalDock) waitForRest()
                else {
                    settleDelay.stop()
                    settling = false
                }
                if (!pointerReady && !pointerDelay.running) pointerDelay.start()
            } else if (overDock) {
                crossingDelay.restart()
            }
        }
    }
    DeferredWindow {
        id: dockHintLoader
        requested: dockHint.requested
        sourceComponent: Window {
            id: hintWindow
            transientParent: shellWindow
            flags: Qt.ToolTip | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
            color: theme.tokens.colors.transparent
            readonly property int horizontalPadding: theme.tokens.space.lg + 2
            readonly property int verticalPadding: theme.tokens.space.sm + 1
            readonly property int shadowInset: hintFace.shadowInset
            readonly property int tipSize: 6
            // Leave room for the tip between rounded corners even for a one-letter name.
            readonly property int minimumTipWidth: 40
            readonly property int tipHeight: shellWindow.verticalDock || width - 2 * shadowInset < minimumTipWidth ? 0 : tipSize
            readonly property int leftTip: desktop.dockPosition === "left" ? tipSize : 0
            readonly property int rightTip: desktop.dockPosition === "right" ? tipSize : 0
            readonly property real tipCenter: {
                const button = dockHint.hintAnchor
                const length = (shellWindow.verticalDock ? height : width) - 2 * shadowInset
                if (!button) return length / 2
                const center = shellWindow.hintTargetCenter(button)
                const spread = !shellWindow.iconStrip || dockHint.source !== "pointer" ? 0
                    : button instanceof ToolArtwork ? button.spread : (button.parent?.icon?.spread ?? 0)
                const offset = shellWindow.verticalDock ? center.y - anchorPosition.y : center.x + spread - anchorPosition.x
                const inset = Math.min(18, length / 2)
                return Math.round(Math.max(inset, Math.min(length - inset, offset - shadowInset)))
            }
            onTipCenterChanged: if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
            readonly property point anchorPosition: {
                if (!dockHint.hintAnchor) return Qt.point(0, 0)
                const pos = shellWindow.dockNameHintPosition(dockHint.hintAnchor, width, height)
                // Keep the visible tip at the same distance from the Dock.
                return Qt.point(pos.x + (rightTip ? shadowInset : leftTip ? -shadowInset : 0),
                                pos.y + (shellWindow.verticalDock ? 0 : shadowInset))
            }
            visible: dockHint.requested
            readonly property int faceWidth: Math.max(shellWindow.verticalDock ? 0 : minimumTipWidth,
                Math.min(280, Math.ceil(nameMetrics.advanceWidth) + 2 * horizontalPadding + 1))
            // Lay out the label from the measured name, not the previous
            // native window size while Wayland processes the resize.
            readonly property int layoutWidth: shellWindow.dockPopupWidth(faceWidth + leftTip + rightTip + 2 * shadowInset)
            width: layoutWidth
            height: hintText.implicitHeight + 2 * verticalPadding + tipHeight + 2 * shadowInset
            property int clippedFrames: 0
            property bool namePresented: false
            property int presentedNames: 0
            onFrameSwapped: {
                if (visible && (hintText.truncated || width < layoutWidth || height < hintText.height + hintText.y)) {
                    clippedFrames++
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                if (visible && !namePresented) {
                    namePresented = true
                    ++presentedNames
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
            }
            function snapshot() {
                return visible ? {text: dockHint.text, source: dockHint.source,
                    settle_ms: dockHint.settleDelay.interval,
                    clipped_frames: clippedFrames, name_presented: namePresented, presented_names: presentedNames,
                    x: anchorPosition.x, y: anchorPosition.y, width: width, height: height,
                    tip_x: tipHeight ? anchorPosition.x + shadowInset + tipCenter : null,
                    lines: hintText.lineCount, truncated: hintText.truncated} : {}
            }
            TextMetrics {
                id: nameMetrics
                font: hintText.font
                text: dockHint.text
            }
            PopupBackdrop {
                id: hintFace
                appearance: theme
                hintSurface: true
                anchors.fill: parent
                anchors.topMargin: hintWindow.shadowInset
                anchors.leftMargin: hintWindow.shadowInset + hintWindow.leftTip
                anchors.rightMargin: hintWindow.shadowInset + hintWindow.rightTip
                anchors.bottomMargin: hintWindow.shadowInset + hintWindow.tipHeight
                // Cover both the outline and the inner glass reflection without
                // moving the tip relative to the icon.
                Item {
                    readonly property int overlap: hintFace.glass ? 2 : 1
                    visible: shellWindow.verticalDock || hintWindow.tipHeight > 0
                    clip: true
                    width: shellWindow.verticalDock ? hintWindow.tipSize + overlap : 14
                    height: shellWindow.verticalDock ? 14 : hintWindow.tipSize + overlap
                    x: hintWindow.leftTip ? -hintWindow.tipSize : hintWindow.rightTip ? parent.width - overlap
                        : hintWindow.tipCenter - width / 2
                    y: shellWindow.verticalDock ? hintWindow.tipCenter - height / 2 : parent.height - overlap
                    PopupBackdrop.HintTip {
                        faceSurface: hintFace
                        x: (hintWindow.leftTip ? hintWindow.tipSize + 1 : hintWindow.rightTip ? parent.overlap - 1
                            : parent.width / 2) - width / 2
                        y: (shellWindow.verticalDock ? parent.height / 2 : parent.overlap - 1) - height / 2
                    }
                    // The translucent diamond doubles the inner rim at the join.
                    Rectangle {
                        visible: hintFace.glass
                        width: shellWindow.verticalDock ? 1 : 10
                        height: shellWindow.verticalDock ? 10 : 1
                        x: hintWindow.leftTip ? parent.width - 1 : hintWindow.rightTip ? 0 : (parent.width - width) / 2
                        y: shellWindow.verticalDock ? (parent.height - height) / 2 : 0
                        color: theme.scheme === "dark" ? "#33000000" : "#1b000000"
                    }
                }
            }
            Text {
                id: hintText
                x: hintWindow.horizontalPadding + hintWindow.shadowInset + hintWindow.leftTip
                y: hintWindow.verticalPadding + hintWindow.shadowInset
                width: Math.max(1, hintWindow.layoutWidth - 2 * (hintWindow.horizontalPadding + hintWindow.shadowInset)
                    - hintWindow.leftTip - hintWindow.rightTip)
                text: dockHint.text
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                // A narrow side Dock leaves less than a full line of
                // usable width. Keep room for the final distinguishing word.
                maximumLineCount: shellWindow.verticalDock && hintWindow.layoutWidth < hintWindow.faceWidth ? 4 : 3
                elide: Text.ElideRight
                font.pixelSize: theme.tokens.font.body
                font.weight: Font.Medium
                horizontalAlignment: Text.AlignHCenter
                color: theme.tokens.colors.text
                onTextChanged: hintWindow.namePresented = false
                onTruncatedChanged: if (hintWindow.visible) Qt.callLater(shellWindow.recordSwitcherUi)
                Accessible.ignored: true
            }
            // Closing a native Dock menu can dismiss its transient tooltip
            // after keyboard focus has already moved to another entry. The
            // request can remain true throughout, so no binding edge reopens it.
            property Item recoveredAnchor: null
            function ensureKeyboardHint() {
                const anchor = dockHint.keyboardAnchor
                if (visible || !dockHint.requested || !anchor || anchor !== dockHint.hintAnchor
                        || recoveredAnchor === anchor || !shellWindow.visible) return
                recoveredAnchor = anchor
                show()
            }
            onVisibleChanged: {
                if (visible) desktop.positionPanelToolTip(hintWindow, anchorPosition)
                else if (dockHint.keyboardAnchor) Qt.callLater(ensureKeyboardHint)
                Qt.callLater(shellWindow.recordSwitcherUi)
            }
            onAnchorPositionChanged: {
                if (dockHint.hintAnchor) desktop.positionPanelToolTip(hintWindow, anchorPosition)
                if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
            }
            Connections {
                target: dockHint
                function onKeyboardAnchorChanged() {
                    hintWindow.recoveredAnchor = null
                    if (dockHint.keyboardAnchor) Qt.callLater(hintWindow.ensureKeyboardHint)
                }
                function onTextChanged() { if (hintWindow.visible) Qt.callLater(shellWindow.recordSwitcherUi) }
                function onSourceChanged() { if (hintWindow.visible) Qt.callLater(shellWindow.recordSwitcherUi) }
            }
        }
    }
    onVerticalDockChanged: if (dockApplications) {
        dockApplications.cancelFlick()
        dockApplications.cancelPinDrag()
        dockApplications.followPreviewEnd = false
        dockApplications.contentX = 0
        dockApplications.contentY = 0
    }
    readonly property var switcherState: desktop.switcher
    readonly property var switcherIcons: desktop.switcherIcons
    readonly property int selectedIndex: {
        for (let i = 0; i < switcherState.entries.length; ++i) {
            if (switcherState.entries[i].id === switcherState.selected) return i
        }
        return -1
    }
    readonly property var selectedEntry: selectedIndex >= 0 ? switcherState.entries[selectedIndex] : ({})
    readonly property string switcherHint: selectedEntry.minimized ? "Minimized · restore on switch"
        : switcherState.keyboard ? "Release Super · Esc cancels" : "Enter to switch · Esc cancels"
    Luma.MotionValue {
        id: switcherProgress
        duration: theme.tokens.motion.switcher
        animated: shellWindow.switcherState.active && !theme.reduceMotion && !desktop.headlessPreview
        targetValue: shellWindow.selectedIndex >= 0
            ? (shellWindow.selectedIndex + 1) / shellWindow.switcherState.entries.length : 0
    }
    function dockEntries() {
        const entries = []
        for (const repeater of [dockRepeater, minimizedRepeater]) {
            for (let i = 0; i < repeater.count; ++i) {
                const entry = repeater.itemAt(i)
                if (entry) entries.push(entry)
            }
        }
        return entries
    }
    function dockControls() {
        const controls = !applicationsBeforeTools ? [...toolStrip] : launcherFirst ? [launcherButton] : []
        for (const entry of dockEntries()) controls.push(entry.activationButton, entry.chooserButton)
        if (applicationsBeforeTools) controls.push(...toolStrip.slice(launcherFirst ? 1 : 0))
        controls.push(trashButton)
        return controls.filter(control => control && control.visible && control.enabled)
    }
    function cancelDockPresses() {
        launcherButton.cancelPopupPress()
        trashButton.cancelAction()
        for (const entry of dockEntries()) {
            entry.activationButton.cancelActivation()
            entry.chooserButton?.cancelPopupPress()
        }
    }
    function revealDockEntry(control) {
        if (!control || !control.dockEntry || dockApplications.viewportExtent <= 0) return
        dockApplications.followPreviewEnd = false
        const entry = control.parent
        const start = dockAxis(entry.mapToItem(dockApplications.contentItem, 0, 0))
        const current = dockApplications.scrollPosition
        const position = start < current ? start
            : Math.max(current, start + dockExtent(entry) - dockApplications.viewportExtent)
        if (position === current) return
        dockApplications.cancelFlick()
        dockApplications.scrollTo(position)
    }
    function revealFocusedDockEntry() {
        if (!desktop.rootFocused || switcherState.active) return
        // A pointer menu can briefly return Qt focus to its Dock button.
        // Only keyboard focus should move the application strip.
        // A deliberate pointer scroll can leave keyboard focus offscreen.
        // Wait for the next navigation action before revealing it again.
        if (dockApplications.followPreviewEnd) return
        const control = dockControls().find(item => item.activeFocus)
        if (control && (desktop.dockKeyboard.active || control.visualFocus))
            revealDockEntry(control)
    }
    property string pendingUnpinRow: ""
    property int removedDockIndex: -1
    property bool removedFromPinMenu: false
    function clearRemovedDockFocus() {
        removedDockIndex = -1
        removedFromPinMenu = false
    }
    function restoreRemovedDockFocus() {
        if (removedDockIndex < 0 || !desktop.rootFocused) return
        const index = removedDockIndex
        clearRemovedDockFocus()
        if (switcherState.active || dockControls().some(control => control.activeFocus)) return
        const entries = dockEntries()
        const entry = entries[Math.min(index, entries.length - 1)]
        const button = entry?.activationButton
        const next = button?.enabled && button.visible ? button : launcherButton
        next.forceActiveFocus(Qt.TabFocusReason)
        revealDockEntry(next)
        recordDockKeyboardFocus()
    }
    function moveDockFocus(current, direction, betweenRows = false) {
        if (!desktop.rootFocused || switcherState.active) return false
        // Tab and the horizontal keys also reach each app's inline menu
        // button. Vertical arrows visit the primary control in each row.
        const controls = dockControls().filter(control =>
            (!betweenRows || !control.dockEntry || control === control.parent.activationButton)
            && (current !== null || !betweenRows || control !== trashButton))
        if (!controls.length) return false
        // Preserve Home (Applications) and End (last app) across layouts.
        // Arrow and Tab traversal follow the visual order.
        if (current === null && direction < 0 && betweenRows && applicationsBeforeTools) {
            const last = controls.filter(control => control.dockEntry).pop()
            if (last) return focusDockControl(last, direction)
        }
        const row = betweenRows && current?.dockEntry ? current.parent.activationButton : current
        const index = controls.indexOf(row)
        const next = index < 0 ? (direction < 0 ? controls.length - 1 : 0)
            : (index + direction + controls.length) % controls.length
        if (current === null && direction > 0) {
            dockApplications.cancelFlick()
            dockApplications.scrollTo(0)
            if (betweenRows && applicationsBeforeTools) return focusDockControl(launcherButton, direction)
        }
        return focusDockControl(controls[next], direction)
    }
    function focusDockControl(control, direction) {
        pendingUnpinRow = ""
        clearRemovedDockFocus()
        revealDockEntry(control)
        control.forceActiveFocus(direction < 0 ? Qt.BacktabFocusReason : Qt.TabFocusReason)
        desktop.recordDockKeyboardFocus(control.activeFocus ? control.dockKey : "", true)
        return true
    }
    function dockRowButtons() {
        return dockControls().filter(control => control.dockEntry && control === control.parent.activationButton)
    }
    MenuNameJump {
        id: dockJump
        available: desktop.rootFocused && !shellWindow.switcherState.active && !dockApplications.pinDragActive
        modelGeneration: dockRepeater.count + minimizedRepeater.count
        choices: () => shellWindow.dockRowButtons()
        current: shellWindow.activeFocusItem
        label: button => button.text
        // "Notes" and "Terminal" are displayed with a shared "Luma" prefix.
        matchWords: true
        onMatched: button => shellWindow.focusDockControl(button, 1)
    }
    function pageDockFocus(current, direction) {
        if (!desktop.rootFocused || switcherState.active) return false
        const controls = dockRowButtons()
        if (!controls.length || dockApplications.viewportExtent <= 0) return false
        const row = current.dockEntry ? current.parent.activationButton : null
        const index = controls.indexOf(row)
        if (index < 0) return direction < 0 || focusDockControl(controls[0], direction)
        // Match the visible extent of the strip, including space between app rows.
        const stride = dockExtent(row.parent) + apps.spacing
        const step = Math.max(1, Math.floor((dockApplications.viewportExtent + apps.spacing) / stride))
        const next = Math.max(0, Math.min(controls.length - 1, index + direction * step))
        return focusDockControl(controls[next], direction)
    }
    function handleDockKey(control, event, openMenu = null) {
        const wasPressed = control.pressed
        if (dockJump.handleTyping(event)) {
            event.accepted = true
            if (wasPressed) control.cancelDockPress?.()
            return
        }
        // Qt's repeat release is not the end of a physical Space gesture.
        if (event.key === Qt.Key_Space && event.isAutoRepeat) {
            event.accepted = true
            return
        }
        if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) {
            event.accepted = false
            return
        }
        const key = event.key
        const shifted = event.modifiers & Qt.ShiftModifier
        if (key === Qt.Key_Space && desktop.rootFocused)
            revealDockEntry(control)
        if (!shifted && (key === Qt.Key_Home || key === Qt.Key_End)) {
            // With no current row, the direction selects the first or last row.
            event.accepted = moveDockFocus(null, key === Qt.Key_Home ? 1 : -1, true)
        } else if (!shifted && (key === Qt.Key_PageUp || key === Qt.Key_PageDown)) {
            event.accepted = pageDockFocus(control, key === Qt.Key_PageUp ? -1 : 1)
        } else if (openMenu && (key === Qt.Key_Menu || (shifted && key === Qt.Key_F10)
                || (!verticalDock && key === Qt.Key_Down))) {
            event.accepted = true
            if (!event.isAutoRepeat) openMenu()
            return
        } else {
            const betweenRows = verticalDock && (key === Qt.Key_Up || key === Qt.Key_Down)
            let direction = 0
            if (key === Qt.Key_Tab) direction = shifted ? -1 : 1
            else if (key === Qt.Key_Backtab || key === Qt.Key_Left || (betweenRows && key === Qt.Key_Up)) direction = -1
            else if (key === Qt.Key_Right || betweenRows) direction = 1
            event.accepted = direction !== 0 && moveDockFocus(control, direction, betweenRows)
        }
        if (event.accepted && wasPressed) control.cancelDockPress?.()
    }
    function recordDockKeyboardFocus() {
        const control = desktop.rootFocused && dockControls().find(item => item.activeFocus)
        desktop.recordDockKeyboardFocus(control ? control.dockKey : "", false)
    }
    function clearInactiveDockFocus() {
        if (active) return
        const control = dockControls().find(item => item.focus)
        if (control && control !== launcherButton) control.focus = false
    }
    property Popup returningDockMenu: null
    function restoreDockMenuOpener() {
        const menu = returningDockMenu
        if (!menu || menu.visible || !desktop.rootFocused) return
        returningDockMenu = null
        if (!switcherState.active && !dockControls().some(control => control.activeFocus))
            menu.restoreOpener()
    }
    // Retire the remembered item on deactivation. A deferred scan can find
    // and clear focus already assigned by the next physical pointer press.
    onActiveChanged: clearInactiveDockFocus()
    onActiveFocusItemChanged: Qt.callLater(shellWindow.recordDockKeyboardFocus)
    function dockRowsAboutToBeRemoved(repeater, offset, first, last) {
        // Earlier removals in the same model update shift the gap left.
        const start = offset + first
        if (removedDockIndex > start)
            removedDockIndex -= Math.min(removedDockIndex - start, last - first + 1)
        for (let i = first; i <= last; ++i) {
            const entry = repeater.itemAt(i)
            if (!entry) continue
            const fromPinMenu = entry.applicationInfo
                && pendingUnpinRow === String(entry.applicationInfo.id)
            if (fromPinMenu) pendingUnpinRow = ""
            const focused = desktop.rootFocused
                && (entry.activationButton.activeFocus || entry.chooserButton?.activeFocus)
            if (fromPinMenu || focused) {
                removedDockIndex = start
                removedFromPinMenu = !!fromPinMenu
                Qt.callLater(shellWindow.restoreRemovedDockFocus)
            }
        }
    }
    Connections {
        target: desktop.applications
        function onRowsAboutToBeRemoved(parent, first, last) {
            shellWindow.dockRowsAboutToBeRemoved(dockRepeater, 0, first, last)
        }
    }
    Connections {
        target: desktop.minimizedDockWindows
        function onRowsAboutToBeRemoved(parent, first, last) {
            for (let i = first; i <= last; ++i) {
                const entry = minimizedRepeater.itemAt(i)
                const menu = entry?.owner()?.windowMenu
                if (menu?.minimizedAnchor === entry) menu.close()
            }
            shellWindow.dockRowsAboutToBeRemoved(minimizedRepeater, dockRepeater.count, first, last)
        }
    }
    Connections {
        target: desktop
        function onDockDropTrackingChanged(enabled) { stripPointer.motionReady = enabled }
        function onDockFileOfferChanged(position) { dockHint.fileOfferPosition = position }
        function onDockRootEntered() {
            // Only the real window-focus edge enters the Dock. A late control
            // snapshot never moves local focus, even while the root is active.
            if (desktop.rootFocused) {
                dockJump.clear()
                shellWindow.returningDockMenu = null
                shellWindow.pendingUnpinRow = ""
                shellWindow.clearRemovedDockFocus()
                launcherButton.forceActiveFocus(Qt.TabFocusReason)
                shellWindow.recordDockKeyboardFocus()
            }
        }
        function onNativeFocusChanged() {
            // QML focus can precede the native grab. Register this opening
            // before the first edit, even if a retiring app resizes the Dock.
            if (launcherLoader.item?.visible) Qt.callLater(launcherLoader.item.identifyLauncher)
            if (topPanel.searchPopup?.visible) Qt.callLater(topPanel.searchPopup.identifyLauncher)
            // A panel popup can take native focus without repainting the Dock.
            if (shellWindow.launcherPopup?.visible) Qt.callLater(shellWindow.recordSwitcherUi)
            // An Escape return belongs to the next native focus change.
            if (!desktop.rootFocused) shellWindow.returningDockMenu = null
            else Qt.callLater(shellWindow.restoreDockMenuOpener)
        }
        function onRootFocusChanged() {
            if (!desktop.rootFocused) {
                shellWindow.cancelDockPresses()
                if (!shellWindow.removedFromPinMenu) shellWindow.clearRemovedDockFocus()
            } else {
                Qt.callLater(shellWindow.restoreRemovedDockFocus)
                Qt.callLater(shellWindow.revealFocusedDockEntry)
            }
            Qt.callLater(shellWindow.recordDockKeyboardFocus)
        }
    }
    function buttonGeometry(button, shown, reference = shellWindow.contentItem) {
        if (!button) return {x: 0, y: 0, width: 0, height: 0, visible: false, enabled: false}
        const point = button.mapToItem(reference, 0, 0)
        return {x: point.x, y: point.y, width: button.width, height: button.height,
                visible: shown && button.visible, enabled: button.enabled}
    }
    function previewBounds(item) {
        const geometry = buttonGeometry(item, true)
        const x = Math.round(geometry.x)
        const y = Math.round(geometry.y)
        return [x, y, Math.round(geometry.x + geometry.width) - x,
            Math.round(geometry.y + geometry.height) - y]
    }
    // A resize can finish painting before the compositor publishes the new
    // bounds. Republish once the matching layout arrives, even on an idle Dock.
    readonly property string previewLayout: {
        if (!theme.dockSeparateMinimized || !minimizedRepeater.count || !desktop.dockItemsSynced) return ""
        const dock = desktop.dockGeometry
        return [dock.x, dock.y, dock.width, dock.height, dock.visible].join(":")
    }
    onPreviewLayoutChanged: Qt.callLater(shellWindow.publishMinimizedDockPreviews)
    function publishMinimizedDockPreviews() {
        const tiles = []
        const strip = previewBounds(dockApplications)
        if (theme.dockSeparateMinimized && dockApplications.visible && desktop.dockGeometry.visible
                && !dockApplications.moving && strip[2] > 0 && strip[3] > 0) {
            for (let i = 0; i < minimizedRepeater.count && tiles.length < 32; ++i) {
                const entry = minimizedRepeater.itemAt(i)
                if (!entry?.previewArea.visible) continue
                const viewport = previewBounds(entry.previewArea)
                if (viewport[2] > 0 && viewport[3] > 0
                        && viewport[0] + viewport[2] > strip[0] && viewport[0] < strip[0] + strip[2]
                        && viewport[1] + viewport[3] > strip[1] && viewport[1] < strip[1] + strip[3]) {
                    tiles.push({window: entry.windowTarget, viewport: viewport})
                }
            }
        }
        desktop.syncMinimizedDockPreviews(width, height, strip, tiles)
    }
    function recordSwitcherUi() {
        publishMinimizedDockPreviews()
        const preview = switcherLoader.item
        const dockButtons = []
        const windowMenus = []
        for (let i = 0; i < dockRepeater.count; ++i) {
            const item = dockRepeater.itemAt(i)
            if (item) {
                dockButtons.push({application: item.applicationInfo.application_id,
                    key: item.activationButton.dockKey,
                    pin_id: item.applicationInfo.pin_id,
                    pin_grip: buttonGeometry(item.reorderGrip, !switcherState.active),
                    desktop_id: item.applicationInfo.desktop_id || "", drop_active: item.dropActive,
                    window_count: item.applicationInfo.window_count,
                    recent_separator: buttonGeometry(item.recentSeparator, !switcherState.active),
                    hovered: item.activationButton.hovered, down: item.activationButton.down, icon_opacity: item.icon.opacity,
                    icon_scale: item.icon.scale, icon_spread: item.icon.spread, icon_size: item.icon.width,
                    icon_bottom: theme.dockMagnification
                        ? item.icon.mapToItem(shellWindow.contentItem, 0, item.icon.height).y : null,
                    inline_label: item.inlineLabel.visible && !item.inlineLabel.truncated ? item.inlineLabel.text : "",
                    status_mark: {kind: item.statusMark.kind, transitions: item.statusMark.transitions, color: item.statusMark.ink.toString(),
                                  geometry: buttonGeometry(item.statusMark, !switcherState.active)},
                    geometry: buttonGeometry(item, !switcherState.active)})
                windowMenus.push(item.menuSnapshot())
            }
        }
        const controls = dockControls().map(control => {
            const geometry = buttonGeometry(control, true)
            const area = buttonGeometry(dockApplications, !switcherState.active)
            // Flickable can settle a floating-point step short of an edge.
            const tolerance = 0.000001
            return {key: control.dockKey, name: control.Accessible.name,
                focused: desktop.rootFocused && control.activeFocus,
                in_view: !control.dockEntry || (dockAxis(geometry) >= dockAxis(area) - tolerance
                    && dockAxis(geometry) + dockExtent(geometry) <= dockAxis(area) + dockExtent(area) + tolerance),
                caption: control.utilityCaption ?? "",
                caption_fits: control.captionFits ?? true,
                tool_scale: control.toolScale ?? 1, tool_spread: control.artworkSpread ?? 0, geometry: geometry}
        })
        desktop.recordSwitcherUi({catalog_popup_native_focused: launcherPopup ? desktop.windowMenuFocused(launcherPopup) : false,
            active: switcherState.active, instantiated: preview !== null,
            dock_width: shellWindow.width, dock_height: shellWindow.height,
            launcher_hovered: launcherButton.hovered,
            mode: switcherState.mode, catalog_actions: launcherPopup?.actionSnapshot() ?? {},
            generation: switcherState.generation, selected: switcherState.selected,
            dock_sweeps: dockHint.sweepCount, dock_sweeping: dockHint.sweeping,
            dock_name_hint_instantiated: dockHintLoader.item !== null,
            dock_name_hint: dockHintLoader.item?.snapshot() ?? {},
            name: selectedEntry.name || "", position: selectedIndex + 1,
            count: switcherState.entries.length, truncated: switcherState.truncated,
            motion: {reduced: theme.reduceMotion, progress: switcherProgress.value,
                target: switcherProgress.targetValue, running: switcherProgress.running,
                start: switcherProgress.startValue,
                track: buttonGeometry(preview?.track, switcherState.active)},
            scopeText: preview?.scopeText ?? "", scopeTruncated: preview?.scopeTruncated ?? false,
            scopePosition: preview?.position.visible ? preview.position.text : "",
            scopePositionFits: preview?.positionFits ?? false,
            scopePositionGeometry: buttonGeometry(preview?.position, switcherState.active),
            workspaceLabel: preview?.workspaceLabel ?? "",
            confirmLabelFits: preview?.confirmLabelFits ?? false,
            dock_buttons: dockButtons, window_menus: windowMenus,
            root_focused: desktop.rootFocused, dock_keyboard: desktop.dockKeyboard,
            top_menu: topMenusButton.menuSnapshot(),
            workspace_menu: workspaceButton.menuSnapshot(),
            desktop_indicator: {text: workspaceButton.text,
                number: workspaceButton.spaceNumber.visible ? workspaceButton.spaceNumber.text : "",
                number_box: buttonGeometry(workspaceButton.spaceNumber, !switcherState.active),
                fits: workspaceButton.visible && workspaceButtonMetrics.advanceWidth <= workspaceButton.availableWidth},
            dock_focus: (controls.find(control => control.focused) || {}).key || "",
            dock_magnification: theme.dockMagnification,
            dock_separate_minimized: theme.dockSeparateMinimized,
            dock_controls: controls, trash_drop_active: trashDrop.containsDrag,
            trash_menu: trashMenuLoader.item?.snapshot() ?? {},
            dock_area: buttonGeometry(dockApplications, !switcherState.active),
            dock_scroll: {position: dockApplications.scrollPosition, vertical: verticalDock,
                track: buttonGeometry(dockScrollBar, dockScrollBar.visible),
                thumb: buttonGeometry(dockScrollBar.contentItem, dockScrollBar.visible),
                thumb_pressed: dockScrollBar.pressed,
                content_width: dockApplications.contentWidth, viewport_width: dockApplications.width,
                content_height: dockApplications.contentHeight, viewport_height: dockApplications.height,
                dragging: dockApplications.dragging, moving: dockApplications.moving,
                file_direction: dockFileScrollStart.containsDrag ? -1 : dockFileScrollEnd.containsDrag ? 1 : 0},
            dock_pin_drag: {active: dockApplications.pinDragActive, source: dockApplications.pinDragSource,
                anchor: dockApplications.pinDrop ? dockApplications.pinDrop.anchor : "",
                after: dockApplications.pinDrop ? dockApplications.pinDrop.after : false,
                remove: dockApplications.pinRemove, insert: dockApplications.pinInsert},
            buttons: {desktops: buttonGeometry(workspaceButton, true), launcher: buttonGeometry(launcherButton, true),
                apps: buttonGeometry(switchApps, !switcherState.active),
                windows: buttonGeometry(switchWindows, !switcherState.active),
                previous: buttonGeometry(preview?.previousButton, switcherState.active),
                next: buttonGeometry(preview?.nextButton, switcherState.active),
                confirm: buttonGeometry(preview?.confirmButton, switcherState.active),
                cancel: buttonGeometry(preview?.cancelButton, switcherState.active)}})
    }
    onSwitcherStateChanged: {
        if (switcherState.active) launcherPopup?.close()
    }
    readonly property Popup launcherPopup: topPanel.activeCatalogPopup ? topPanel.activeCatalogPopup
        : topPanel.searchPopup?.visible ? topPanel.searchPopup : launcherLoader.item
    // Publish hit targets only after Qt has polished and presented this layout.
    onFrameSwapped: recordSwitcherUi()

    component DeferredWindow: Loader {
        required property bool requested
        property bool loadedOnce: false
        // Keep each window's presentation and accessibility state across hides.
        active: requested || loadedOnce
        onLoaded: loadedOnce = true
    }

    component DockFocusRing: Rectangle {
        anchors.fill: parent
        anchors.margins: theme.tokens.space.hairline
        z: theme.tokens.layer.overlay
        radius: theme.tokens.radius.medium
        color: theme.tokens.colors.transparent
        border.width: 2
        border.color: theme.tokens.colors.focus
        // A pointer menu can return Qt focus to an otherwise empty Dock.
        visible: desktop.rootFocused && parent.activeFocus
            && (desktop.dockKeyboard.active || parent.visualFocus)
        Rectangle {
            anchors.fill: parent
            anchors.margins: theme.tokens.space.xxs
            radius: theme.tokens.radius.small
            color: theme.tokens.colors.transparent
            border.width: 1
            border.color: theme.tokens.colors.focusContrast
        }
    }
    component DockFileScrollArea: DropArea {
        id: edge
        required property int direction
        readonly property bool vertical: shellWindow.verticalDock
        readonly property real extent: Math.min(shellWindow.dockMetric(20), dockApplications.viewportExtent / 4)
        readonly property real end: dockApplications.fileDropScrollEnd
        readonly property bool canScroll: direction < 0
            ? dockApplications.contentExtent > dockApplications.viewportExtent && dockApplications.scrollPosition > 0
            : dockApplications.scrollPosition < end
        property bool repeated: false
        parent: dockApplications
        z: theme.tokens.layer.overlay
        x: !vertical && direction > 0 ? dockApplications.width - width : 0
        y: vertical && direction > 0 ? dockApplications.height - height : 0
        width: vertical ? dockApplications.width : extent
        height: vertical ? extent : dockApplications.height
        enabled: dockApplications.visible && (canScroll || containsDrag)
        onEntered: drag => {
            if (!shellWindow.offersDockFiles(drag)) {
                drag.accepted = false
                return
            }
            dockApplications.cancelFlick()
            drag.accept(Qt.CopyAction)
        }
        onContainsDragChanged: {
            if (!containsDrag) repeated = false
            Qt.callLater(shellWindow.recordSwitcherUi)
        }
        onDropped: drop => { drop.accepted = false }
        Timer {
            interval: edge.repeated ? 25 : 240
            repeat: true
            running: edge.enabled && edge.containsDrag && edge.canScroll
            onTriggered: {
                edge.repeated = true
                const next = dockApplications.scrollPosition + edge.direction * 12
                dockApplications.scrollTo(edge.direction > 0 ? Math.min(edge.end, next) : next)
            }
        }
        Rectangle {
            anchors.fill: parent
            visible: edge.containsDrag
            clip: true
            color: theme.tokens.colors.surface
            border.color: theme.tokens.colors.focus
            border.width: 1
            radius: theme.tokens.radius.small
            Accessible.ignored: true
            Label {
                anchors.centerIn: parent
                text: edge.vertical ? (edge.direction < 0 ? "↑" : "↓") : (edge.direction < 0 ? "←" : "→")
                color: theme.tokens.colors.text
                font.pixelSize: Math.max(1, Math.min(theme.tokens.font.caption, edge.extent - 2))
                opacity: edge.canScroll ? 1 : 0.6
                Accessible.ignored: true
            }
        }
    }
    component DockControlClick: MouseArea {
        anchors.fill: parent
        acceptedButtons: Qt.LeftButton
        signal beginMenu()
        signal cancelMenu()
        signal openMenu()
        onPressed: mouse => {
            mouse.accepted = mouse.modifiers === Qt.ControlModifier
            if (mouse.accepted) beginMenu()
        }
        onCanceled: cancelMenu()
        onReleased: mouse => {
            if (containsMouse && mouse.modifiers === Qt.ControlModifier) openMenu()
            else cancelMenu()
        }
    }

    component PopupPress: QtObject {
        property string value: ""
        function begin() {
            cancel()
            value = desktop.capturePopupInput()
        }
        function take() {
            const original = value
            value = ""
            return original
        }
        function cancel() {
            if (value.length) desktop.releasePopupCapture(value)
            value = ""
        }
        Component.onDestruction: cancel()
    }
    component DockButton: Button {
        id: dockButton
        property string dockKey: ""
        property bool dockEntry: false
        property bool artworkPress: false
        property var keyboardMenu: null
        property var cancelDockPress: null
        focusPolicy: Qt.StrongFocus
        hoverEnabled: true
        background: Rectangle {
            radius: theme.tokens.radius.control
            color: dockButton.artworkFocusInset > 1 || (shellWindow.iconStrip && (!dockButton.down || dockButton.artworkPress))
                ? "transparent" : dockButton.down ? theme.tokens.colors.selection
                : dockButton.hovered || theme.highContrast ? theme.tokens.colors.surface
                : theme.tokens.colors.transparent
            border.width: theme.highContrast ? 1 : 0
            border.color: theme.tokens.colors.border
        }
        Keys.priority: Keys.BeforeItem
        // Only the application and minimized-window buttons use Return.
        // Keep the physical press and release separate, just as for Space.
        property int returnKey: 0
        signal prepareActivation(int key)
        signal finishActivation()
        down: pressed || returnKey !== 0
        function isReturn(event) {
            return dockEntry && (event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
        }
        function canUseReturn(event) {
            return desktop.rootFocused && activeFocus && !pressed && !shellWindow.switcherState.active
                && !dockApplications.pinDragActive && !(event.modifiers & ~Qt.KeypadModifier)
        }
        Keys.onPressed: event => {
            if (isReturn(event)) {
                event.accepted = true
                if (event.isAutoRepeat) return
                dockJump.clear()
                if (returnKey || pressed) cancelDockPress()
                else if (canUseReturn(event)) {
                    shellWindow.revealDockEntry(dockButton)
                    prepareActivation(event.key)
                }
                return
            }
            if (returnKey) {
                cancelDockPress()
                // Overlapping activation keys revoke both presses, in either order.
                if (event.key === Qt.Key_Space) {
                    event.accepted = true
                    return
                }
            }
            shellWindow.handleDockKey(dockButton, event, dockButton.keyboardMenu)
        }
        Keys.onReleased: event => {
            if (isReturn(event)) {
                event.accepted = true
                if (event.isAutoRepeat || !returnKey) return
                if (returnKey !== event.key || !canUseReturn(event)) cancelDockPress()
                else {
                    returnKey = 0
                    finishActivation()
                }
                return
            }
            event.accepted = event.key === Qt.Key_Space && event.isAutoRepeat
        }
        property int artworkFocusInset: 0
        DockFocusRing {
            anchors.leftMargin: dockButton.artworkFocusInset || 1
            anchors.rightMargin: dockButton.artworkFocusInset ? dockButton.artworkFocusInset - dockButton.anchors.rightMargin : 1
        }
    }
    component ApplicationIcon: Luma.PlatformIcon {
        id: appImage
        property real artworkSamples: 2
        property bool fixedSizeTile: false
        required property var info
        property bool useArtwork: shellWindow.toolArtworkEnabled
        readonly property string glyph: useArtwork ? info.artwork || "" : ""
        readonly property string label: info.name || info.application || ""
        // Keep supplied icons, including custom desktop entries, authoritative.
        readonly property bool monogram: !glyph && !info.has_icon && !info.icon
            && notifications.applicationBadge(label).initials.length > 0
        readonly property bool artworkReady: glyph ? artworkLoader.item?.ready ?? false
            : monogram ? badgeLoader.item?.artworkReady ?? false : status !== Image.Loading
        property bool frameExternal: fixedSizeTile
        readonly property string iconSource: {
            const raw = info.icon_url || ""
            const prefix = "image://application-icons/"
            if (!frameExternal || glyph || !raw.startsWith(prefix)) return raw
            return prefix + (theme.scheme === "dark" ? "tile-dark/" : "tile-light/") + raw.slice(prefix.length)
        }
        source: !glyph && !monogram ? iconSource : ""
        Loader {
            id: artworkLoader
            anchors.fill: parent
            active: appImage.visible && appImage.glyph.length > 0
            sourceComponent: DockArtwork {
                glyph: appImage.glyph
                samplesPerPixel: appImage.artworkSamples
                fixedSizeTile: appImage.fixedSizeTile
                dark: theme.scheme === "dark"
            }
        }
        Loader {
            id: badgeLoader
            anchors.centerIn: parent
            active: appImage.visible && appImage.monogram
            sourceComponent: NotificationBadge {
                controller: notifications
                sourceLabel: appImage.label
                applicationTile: appImage.useArtwork
                size: Math.round(Math.min(appImage.width, appImage.height) * (raised ? 1 : 0.94))
                width: size
                height: size
            }
        }
    }
    // Match the compositor's aspect fit without changing its viewport.
    component PreviewEdge: Rectangle {
        required property var sourceWindow
        readonly property real sourceWidth: Math.max(1, sourceWindow?.width || 1)
        readonly property real sourceHeight: Math.max(1, sourceWindow?.height || 1)
        readonly property real fit: Math.min(parent.width / sourceWidth, parent.height / sourceHeight)
        anchors.centerIn: parent
        width: Math.round(sourceWidth * fit) + 2
        height: Math.round(sourceHeight * fit) + 2
        radius: 3
        color: theme.highContrast ? theme.tokens.colors.text : theme.tokens.colors.border
        Accessible.ignored: true
        Repeater {
            model: theme.highContrast ? 0 : 3
            Rectangle {
                required property int index
                anchors.fill: parent
                anchors.margins: -index - 1
                transform: Translate { y: 1 }
                radius: 4 + index
                color: "#12071326"
            }
        }
    }

    component MinimizedDockEntry: Item {
        id: minimizedEntry
        required property var windowInfo
        required property string windowTarget
        readonly property alias activationButton: restoreButton
        readonly property alias previewArea: thumbnailViewport
        readonly property Item chooserButton: null
        readonly property int normalHeight: shellWindow.dockMetric(previewOnly ? 70 : 54)
        readonly property bool previewOnly: shellWindow.iconStrip
        width: Math.min(previewOnly ? shellWindow.previewWidth : shellWindow.dockMetric(shellWindow.verticalDock ? 120 : 104),
                        dockApplications.width)
        height: shellWindow.verticalDock ? Math.min(normalHeight, dockApplications.viewportExtent) : normalHeight
        onXChanged: Qt.callLater(shellWindow.revealFocusedDockEntry)
        onYChanged: Qt.callLater(shellWindow.revealFocusedDockEntry)

        function owner() {
            for (let i = 0; i < dockRepeater.count; ++i) {
                const entry = dockRepeater.itemAt(i)
                if (entry && String(entry.applicationInfo.id) === windowInfo.dock_id) return entry
            }
            return null
        }

        DockButton {
            id: restoreButton
            artworkPress: minimizedEntry.previewOnly && !theme.highContrast
            anchors.fill: parent
            padding: theme.tokens.space.xxs
            dockEntry: true
            dockKey: "minimized:" + minimizedEntry.windowTarget
            hoverEnabled: true
            readonly property bool allowFeedback: visible && desktop.dockGeometry.visible && !dockApplications.moving
                && !dockApplications.pinDragActive && !shellWindow.returningDockMenu && !shellWindow.switcherState.active
                && dockHint.fileDropAnchor !== restoreButton
            readonly property bool nameHintNeeded: !windowLabel.visible || windowLabel.truncated || windowInfo.workspace.length > 0
            readonly property bool showNameHint: hovered && allowFeedback && nameHintNeeded
                && !(desktop.rootFocused && desktop.dockKeyboard.active)
            onHoveredChanged: {
                if (hovered) dockHint.anchorItem = restoreButton
                else if (dockHint.anchorItem === restoreButton) dockHint.anchorItem = null
            }
            text: windowInfo.workspace ? qsTr("%1 · %2").arg(windowInfo.title).arg(windowInfo.workspace) : windowInfo.title
            Accessible.name: windowInfo.workspace
                ? qsTr("Restore %1 on %2").arg(windowInfo.title).arg(windowInfo.workspace)
                : qsTr("Restore %1").arg(windowInfo.title)
            Accessible.description: windowInfo.application
            property string restoreHandle: ""
            PopupPress { id: menuPress }
            keyboardMenu: function() {
                cancelActivation()
                minimizedEntry.owner()?.ensureWindowMenu()?.openKey(restoreButton, minimizedEntry)
            }
            cancelDockPress: function() { cancelActivation() }
            function cancelActivation() {
                returnKey = 0
                if (restoreHandle.length) desktop.cancelDockActivation(restoreHandle)
                restoreHandle = ""
                if (menuPress) menuPress.cancel()
            }
            Accessible.onPressAction: {
                cancelActivation()
                desktop.restoreDockWindowAccessible(minimizedEntry.windowTarget)
            }
            onPressed: prepareActivation(0)
            onClicked: if (!returnKey) finishActivation()
            onPrepareActivation: key => {
                cancelActivation()
                returnKey = key
                restoreHandle = desktop.beginDockWindowRestore(minimizedEntry.windowTarget, desktop.captureInput())
            }
            onFinishActivation: {
                const handle = restoreHandle
                restoreHandle = ""
                if (handle.length) desktop.completeDockActivation(handle, desktop.captureInput())
            }
            onCanceled: cancelActivation()
            onActiveFocusChanged: if (!activeFocus) cancelActivation()
            onVisibleChanged: if (!visible) cancelActivation()
            onEnabledChanged: if (!enabled) cancelActivation()
            Component.onDestruction: cancelActivation()

            Rectangle {
                anchors.fill: parent
                visible: dockHint.fileDropAnchor === restoreButton
                color: "transparent"
                border.width: 2
                border.color: theme.tokens.colors.errorStrong
                radius: theme.tokens.radius.small
                Accessible.ignored: true
            }

            TapHandler {
                acceptedButtons: Qt.RightButton
                onPressedChanged: {
                    if (pressed) {
                        restoreButton.cancelActivation()
                        menuPress.begin()
                    } else {
                        const press = menuPress.value
                        Qt.callLater(function() { desktop.releasePopupCapture(press) })
                    }
                }
                onCanceled: menuPress.cancel()
                onTapped: {
                    const press = menuPress.take()
                    const menu = minimizedEntry.owner()?.ensureWindowMenu()
                    if (menu) menu.openPair(press, desktop.capturePopupInput(), null, minimizedEntry)
                    else desktop.releasePopupCapture(press)
                }
            }
            contentItem: Item {
                Column {
                    id: thumbnailContent
                    anchors.centerIn: parent
                    width: parent.width
                    spacing: theme.tokens.space.xxs
                    Item {
                        id: thumbnailRow
                        readonly property bool livePreview: desktop.minimizedDockPreviewWindows.includes(minimizedEntry.windowTarget)
                        readonly property real iconSize: Math.max(0, Math.min(shellWindow.dockMetric(16), height - 6))
                        readonly property real iconGap: theme.tokens.space.xs
                        // Keep the badge outside the viewport while Core replaces the
                        // preview after a resize. A live frame can precede its notification.
                        readonly property bool cornerBadge: minimizedEntry.previewOnly && iconLane > 0
                        readonly property real iconLane: iconSize >= shellWindow.dockMetric(10)
                            && thumbnailContent.width >= height + iconSize + iconGap ? iconSize + iconGap : 0
                        anchors.horizontalCenter: parent.horizontalCenter
                        // Center the fitted preview and its badge as a pair. A fixed
                        // landscape viewport would leave a gap beside portrait windows.
                        readonly property real frameWidth: cornerBadge && thumbnailFrame.fitted
                            ? Math.ceil((height - 4) * windowInfo.width / windowInfo.height) + 4
                            : height * 1.6
                        width: Math.min(parent.width, Math.min(height * 1.6, frameWidth) + iconLane)
                        height: Math.max(0, Math.min(shellWindow.dockMetric(minimizedEntry.previewOnly ? 38 : 26),
                            restoreButton.availableHeight - (windowLabel.visible ? windowLabel.height + parent.spacing : 0)))
                        // Keep press feedback around the artwork, not the full restore target.
                        Rectangle {
                            anchors.fill: parent
                            anchors.margins: -theme.tokens.space.xs
                            radius: theme.tokens.radius.control
                            visible: restoreButton.artworkPress && (restoreButton.down
                                || dockHint.applicationMenu?.minimizedAnchor === minimizedEntry)
                            color: theme.tokens.colors.selection
                            Accessible.ignored: true
                        }
                        Rectangle {
                            id: thumbnailFrame
                            width: parent.width - parent.iconLane
                            height: parent.height
                            radius: theme.tokens.radius.small
                            color: "transparent"
                            // The compositor can present the first buffer before
                            // the livePreview notification reaches the Shell.
                            readonly property bool fitted: windowInfo.width > 0 && windowInfo.height > 0
                            border.color: fitted ? "transparent" : theme.tokens.colors.muted
                            Accessible.ignored: true
                            Item {
                                id: thumbnailViewport
                                anchors.fill: parent
                                anchors.margins: 2
                                PreviewEdge {
                                    id: fittedEdge
                                    visible: thumbnailFrame.fitted
                                    sourceWindow: minimizedEntry.windowInfo
                                }
                                Rectangle {
                                    visible: thumbnailRow.cornerBadge && !thumbnailRow.livePreview
                                    anchors.centerIn: parent
                                    width: thumbnailFrame.fitted ? fittedEdge.width - 2 : parent.width
                                    height: thumbnailFrame.fitted ? fittedEdge.height - 2 : parent.height
                                    radius: 3
                                    color: theme.tokens.colors.surface
                                    Rectangle {
                                        width: parent.width
                                        height: Math.round(parent.height / 4)
                                        radius: parent.radius
                                        color: theme.tokens.colors.sidebar
                                    }
                                }
                            }
                        }
                        ApplicationIcon {
                            info: windowInfo
                            anchors.verticalCenter: parent.verticalCenter
                            // Touch the frame without covering compositor-owned window pixels.
                            readonly property real badgeBase: thumbnailFrame.fitted
                                ? Math.min(thumbnailFrame.height, fittedEdge.height + 4) : thumbnailFrame.height
                            anchors.verticalCenterOffset: thumbnailRow.cornerBadge ? Math.max(0, (badgeBase - height) / 2) : 0
                            x: thumbnailRow.cornerBadge ? thumbnailFrame.width - 1
                                : thumbnailRow.livePreview ? thumbnailFrame.width + thumbnailRow.iconGap
                                : (thumbnailFrame.width - width) / 2
                            width: thumbnailRow.cornerBadge ? thumbnailRow.iconLane : thumbnailRow.livePreview ? thumbnailRow.iconSize
                                : Math.max(0, Math.min(thumbnailFrame.width, thumbnailFrame.height) - 6)
                            height: width
                            visible: !thumbnailRow.livePreview || thumbnailRow.iconLane > 0
                        }
                    }
                    Label {
                        id: windowLabel
                        width: parent.width
                        visible: !minimizedEntry.previewOnly && restoreButton.availableHeight >= shellWindow.dockMetric(36)
                        horizontalAlignment: Text.AlignHCenter
                        text: windowInfo.title
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pixelSize: shellWindow.dockMetric(theme.tokens.font.caption)
                        Accessible.ignored: true
                    }
                }
            }
        }
    }
    // Sample the stationary button, so growing artwork cannot move the hover target.
    readonly property var toolStrip: [launcherButton, switchApps, switchWindows, workspaceButton, topMenusButton]
    // Reuse a single radial texture through hover, launch and landing.
    // Use the displayed scale so the shadow follows the easing of the icon.
    component DockContactShadow: Loader {
        required property Item artwork
        property real lift: 0
        property real peak: 1
        readonly property real progress: Math.min(1, lift / Math.max(1, peak))
        readonly property real zoom: Math.max(0, Math.min(1, (artwork.scale - 1) * 4))
        readonly property real airborne: Math.min(1, lift / 2)
        // Keep the fixed tool shadows ready on HD previews so entering a
        // tool does not create a second canvas update below its icon.
        property bool prewarm: false
        visible: opacity > 0
        active: shellWindow.iconStrip && !theme.highContrast && !theme.reduceMotion && (opacity > 0 || prewarm)
        width: artwork.width
        height: Math.max(4, width / 5)
        scale: 1 - 0.25 * progress
        opacity: airborne * (1 - 0.35 * progress) + (1 - airborne) * zoom * 0.48
        sourceComponent: Canvas {
            Accessible.ignored: true
            onPaint: {
                if (width <= 0 || height <= 0) return
                const p = getContext("2d")
                p.reset()
                p.scale(width / 2, height / 2)
                const shade = p.createRadialGradient(1, 1, 0, 1, 1, 1)
                shade.addColorStop(0, "#88041124")
                shade.addColorStop(0.55, "#42041124")
                shade.addColorStop(1, "#00041124")
                p.fillStyle = shade
                p.fillRect(0, 0, 2, 2)
            }
        }
    }
    // Static mode acknowledges entry without moving the icon, shifting a
    // neighbour or waiting for the name hint. Only the current anchor lights up.
    component DockHoverPlate: Rectangle {
        required property Item anchorItem
        visible: shellWindow.iconStrip && !theme.dockMagnification
            && !dockHint.menuOpen && !dockHint.keyboardAnchor
            && dockHint.pointerAnchor === anchorItem
        anchors.fill: parent
        anchors.margins: -shellWindow.dockMetric(2)
        z: -2
        radius: width * 0.29
        color: theme.scheme === "dark" ? "#38ffffff" : "#26092d54"
        border.color: theme.highContrast ? theme.tokens.colors.focus : "#42ffffff"
        border.width: theme.highContrast ? 2 : 1
    }
    component ToolArtwork: DockArtwork {
        id: toolArtwork
        // Qt can still report 1× when the compositor presents a 2× output.
        samplesPerPixel: Math.max(2, 1.25 * (desktop.panelDisplays[0]?.scale ?? Screen.devicePixelRatio))
        dark: theme.scheme === "dark"
        required property var button
        property string text: button.Accessible.name
        property bool hintEnabled: visible
        // Menu bar navigation shares dockKeyboard, but only a focused Dock
        // owns the keyboard selection that should suppress pointer feedback.
        readonly property bool keyboardSelection: desktop.rootFocused && desktop.dockKeyboard.active
        readonly property bool showNameHint: hintEnabled && button.hovered && !button.down && !keyboardSelection
        onShowNameHintChanged: {
            if (showNameHint) dockHint.anchorItem = toolArtwork
            else if (dockHint.anchorItem === toolArtwork) dockHint.anchorItem = null
        }
        transformOrigin: Item.Bottom
        // Dim the pressed tool without shrinking its upper edge away from the pointer.
        readonly property bool trackingWave: visible && stripPointer.tracking && !keyboardSelection
        readonly property real signedDistance: {
            if (!trackingWave) return 0
            const pointer = stripPointer
            const point = button.mapFromItem(pointer.parent, pointer.waveX, pointer.point.position.y)
            const pitch = shellWindow.stripCell + shellWindow.stripGap
            return (button.width / 2 - point.x) / pitch
        }
        readonly property real wave: trackingWave ? shellWindow.stripWeight(Math.abs(signedDistance)) : 0
        StripSpread { id: toolSpread; distance: toolArtwork.signedDistance; weight: toolArtwork.wave }
        readonly property real spread: toolSpread.value
        transform: Translate { x: toolArtwork.spread }
        scale: hoverMotion.value
        DockHoverPlate { anchorItem: toolArtwork }
        DockContactShadow {
            artwork: toolArtwork
            prewarm: desktop.headlessPreview && desktop.panelDisplays[0]?.scale === 2
            z: -1
            anchors.horizontalCenter: parent.horizontalCenter
            y: parent.height - height / 2 - 1
        }
        opacity: button.down ? 0.72 : 1
        DockHoverMotion {
            id: hoverMotion
            duration: shellWindow.stripMotionDuration
            animated: theme.dockMagnification && !theme.reduceMotion
            // Match pinned applications across the divider. Reserve the
            // upper inset even for the taller Trash artwork and scrolling rows.
            readonly property real headroom: (shellWindow.height - toolArtwork.height) / 2
                - (dockLayout.scrollingStrip ? 3 : 0) - shellWindow.dockMetric(2)
            readonly property real growth: Math.min(0.25,
                headroom / Math.max(1, toolArtwork.height),
                (shellWindow.stripCell + shellWindow.stripGap) / (shellWindow.fittedCell ? shellWindow.stripIconSize - 2 : shellWindow.dockMetric(46)) - 1)
            targetValue: 1 + Math.max(0, growth) * toolArtwork.wave
        }
    }
    component DockUtilityButton: DockButton {
        id: utility
        property string hintTitle: Accessible.name
        readonly property real toolScale: utilityArtwork.scale
        readonly property real artworkSpread: utilityArtwork.spread
        readonly property alias spaceNumber: spaceLabel
        readonly property string utilityCaption: contentItem.text
        readonly property bool captionFits: contentItem.implicitWidth <= contentItem.width
            && contentItem.implicitHeight <= contentItem.height
        // Keep the contrast caption when there is room for both cues.
        readonly property int captionIcon: shellWindow.wideLabels && height >= 48
            ? Math.min(32, Math.floor(height - captionMetrics.height - 6)) : 0
        FontMetrics { id: captionMetrics; font: utility.font }
        padding: 0
        ToolArtwork {
            id: utilityArtwork
            button: utility
            text: utility.hintTitle
            anchors.centerIn: parent
            anchors.verticalCenterOffset: utility.captionIcon ? -Math.ceil(captionMetrics.height / 2) : 0
            width: utility.captionIcon || Math.min(parent.width, parent.height, shellWindow.spaciousSidebar ? shellWindow.sideIconSize : shellWindow.stripIconSize)
            height: width
            glyph: shellWindow.toolArtworkEnabled || utility.captionIcon ? utility.dockKey : ""
            hintEnabled: visible && !utility.captionIcon
            // The pictorial button hides the compact D1 label. Show the
            // position, never the persistent workspace ID, on the seascape.
            Rectangle {
                visible: !utility.captionIcon && utility.dockKey === "desktops" && workspaceButton.entries.length > 1
                    && workspaceButton.activeIndex >= 0
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.bottom: parent.bottom
                anchors.bottomMargin: Math.round(parent.height * 0.12)
                height: Math.max(12, Math.round(parent.height * 0.38))
                width: Math.max(height, Math.ceil(spaceLabel.implicitWidth) + 6)
                radius: height / 2
                color: "#e009254a"
                border.color: "#bbffffff"
                Accessible.ignored: true
                Text {
                    id: spaceLabel
                    anchors.centerIn: parent
                    text: parent.visible ? String(workspaceButton.activeIndex + 1) : ""
                    font.pixelSize: Math.max(9, Math.round(parent.height * 0.7))
                    font.bold: true
                    color: "white"
                    Accessible.ignored: true
                }
            }
        }
        background: Rectangle {
            radius: theme.tokens.radius.medium
            color: shellWindow.toolArtworkEnabled ? "transparent" : utility.down ? theme.tokens.colors.selection
                : utility.hovered || theme.highContrast ? theme.tokens.colors.surface : theme.tokens.colors.panel
            border.width: !shellWindow.toolArtworkEnabled && (theme.highContrast || utility.hovered) ? 1 : 0
            border.color: theme.tokens.colors.border
        }
        contentItem: Text {
            text: shellWindow.toolArtworkEnabled ? "" : utility.text
            font: utility.font
            topPadding: utility.captionIcon
            color: utility.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }
    component DockWorkspaceMenuButton: DockUtilityButton {
        id: utilityButton
        required property point menuPosition
        readonly property var menu: workspaceLoader.item
        function ensureMenu() {
            workspaceLoader.active = true
            return menu
        }
        function menuSnapshot() {
            return {instantiated: !!menu, visible: menu?.visible ?? false,
                native_focused: menu ? desktop.windowMenuFocused(menu) : false,
                opening: menu ? desktop.launchMenuOpening(menu) : "",
                focused_action: menu?.focusedAction ?? "", focused_visible: menu?.focusedVisible ?? false,
                actions: menu ? menu.workspaceSnapshot(shellWindow.contentItem) : [],
                pending: menu?.pendingAction ?? "", error: menu?.actionError ?? "",
                storage_error: menu?.storageError ?? ""}
        }
        Loader {
            id: workspaceLoader
            active: false
            sourceComponent: WorkspaceMenu {
                bridge: desktop
                dockMenu: true
                parent: utilityButton
                explicitPosition: true
                width: shellWindow.dockWorkspaceMenuWidth
                height: Math.min(shellWindow.dockWorkspaceMenuHeight, Math.ceil(desktopHeight))
                parentPosition: utilityButton.menuPosition
                onDiagnosticsChanged: Qt.callLater(shellWindow.recordSwitcherUi)
            }
        }
        PopupPress { id: workspacePress }
        cancelDockPress: function() { workspacePress.cancel() }
        keyboardMenu: function() {
            workspacePress.cancel()
            ensureMenu()?.openKey()
        }
        onPressed: workspacePress.begin()
        onClicked: {
            const press = workspacePress.take()
            const release = desktop.capturePopupInput()
            const popup = ensureMenu()
            if (popup) {
                popup.openPair(press, release)
            } else {
                desktop.releasePopupCapture(press)
                desktop.releasePopupCapture(release)
            }
        }
        Accessible.onPressAction: {
            workspacePress.cancel()
            ensureMenu()?.openAccessible()
        }
        onCanceled: workspacePress.cancel()
        onVisibleChanged: if (!visible) workspacePress.cancel()
        onEnabledChanged: if (!enabled) workspacePress.cancel()
        onActiveFocusChanged: if (!activeFocus) workspacePress.cancel()
    }
    component DockToolButton: ToolButton {
        id: dockToolButton
        property string dockKey: ""
        property bool dockEntry: false
        property var keyboardMenu: null
        property var cancelDockPress: null
        focusPolicy: Qt.StrongFocus
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: event => shellWindow.handleDockKey(dockToolButton, event, dockToolButton.keyboardMenu)
        Keys.onReleased: event => {
            event.accepted = event.key === Qt.Key_Space && event.isAutoRepeat
        }
        property bool cornerBadge: false
        DockFocusRing {
            anchors.bottomMargin: dockToolButton.cornerBadge ? parent.height - parent.width + 1 : 1
            radius: dockToolButton.cornerBadge ? width / 2 : theme.tokens.radius.medium
        }
    }
    DockMenuControls {
        id: dockMenuControls
        bridge: desktop
        appearance: theme
        verticalDock: shellWindow.verticalDock
        onSnapshotRequested: Qt.callLater(shellWindow.recordSwitcherUi)
    }
    component DockActionLabel: DockMenuControls.ActionLabel { verticalDock: shellWindow.verticalDock }
    component DockMenuLaunchItem: DockMenuControls.LaunchItem { controls: dockMenuControls }
    component DockMenuButton: DockMenuControls.ActionButton { controls: dockMenuControls }
    component DockWindowActionButton: DockMenuControls.WindowAction { controls: dockMenuControls }
    component DockPreferenceButton: DockMenuControls.Preference { controls: dockMenuControls }

    component PreviewGesture: QtObject {
        property string operation: ""
        property string mode: ""
        property bool reverse: false
        property string handle: ""
        function cancel() {
            if (handle.length) desktop.cancelSwitcherPreview(handle)
            handle = ""
        }
        function begin() {
            cancel()
            handle = desktop.beginSwitcherPreview(operation, mode, reverse, desktop.captureInput())
        }
        function complete() {
            const original = handle
            handle = ""
            if (original.length) desktop.completeSwitcherPreview(original, desktop.captureInput())
        }
        function accessible() {
            cancel()
            desktop.switcherPreviewAccessible(operation, mode, reverse)
        }
    }
    component SwitcherButton: Button {
        id: action
        hoverEnabled: true
        contentItem: Text {
            text: action.text
            font: action.font
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: !action.enabled ? theme.tokens.colors.disabled
                : action.highlighted ? theme.tokens.colors.onAccent : theme.tokens.colors.text
        }
        background: Rectangle {
            implicitHeight: shellWindow.dockMetric(30)
            anchors.centerIn: parent
            width: action.width
            height: Math.min(action.height, implicitHeight)
            radius: height / 2
            color: action.highlighted && action.enabled
                ? action.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent
                : action.down ? theme.tokens.colors.selection
                : action.hovered ? theme.tokens.colors.surface : theme.tokens.colors.panel
            border.width: theme.highContrast ? 2 : 1
            border.color: action.highlighted && action.enabled ? theme.tokens.colors.accent : theme.tokens.colors.border
        }
        Layout.preferredHeight: shellWindow.dockMetric(shellWindow.compactSwitcher ? 30 : 54)
        Layout.preferredWidth: shellWindow.dockMetric(32)
        Layout.fillWidth: shellWindow.compactSwitcher
        focusPolicy: Qt.NoFocus
        padding: theme.tokens.space.none
        property var pressedGeneration: 0
        property var pressedSelection: null
        onPressed: {
            pressedGeneration = shellWindow.switcherState.generation
            pressedSelection = shellWindow.switcherState.selected
        }
    }
    component DividerFade: Gradient {
        required property color ink
        GradientStop { position: 0; color: "transparent" }
        GradientStop { position: 0.18; color: ink }
        GradientStop { position: 0.82; color: ink }
        GradientStop { position: 1; color: "transparent" }
    }
    component StripDivider: Rectangle {
        id: divider
        // Give the highlight and its shadow equal whole-pixel widths at fractional scales.
        readonly property real pixelScale: desktop.panelDisplays[0]?.scale ?? 1
        width: theme.tokens.space.hairline
        transform: Scale {
            xScale: Math.round(divider.width * divider.pixelScale) / (divider.width * divider.pixelScale)
        }
        height: shellWindow.denseStrip ? shellWindow.stripIconSize - 4 : shellWindow.dockMetric(42)
        color: theme.highContrast ? theme.tokens.colors.border
             : dockSurface.glass || theme.scheme === "dark" ? "#55ffffff" : "#33000000"
        gradient: dockSurface.glass ? highlightFade : null
        DividerFade { id: highlightFade; ink: "#55ffffff" }
        // The highlight disappears on white wallpaper. Pair it with
        // a shadow on the glass without changing the icon spacing.
        Rectangle {
            visible: dockSurface.glass
            anchors.right: parent.left
            width: parent.width
            height: parent.height
            gradient: DividerFade { ink: "#40081829" }
            Accessible.ignored: true
        }
        Accessible.ignored: true
    }
    Rectangle {
        id: dockSurface
        // Keep the controls laid out for pointer entry and accessible actions.
        HoverHandler { id: switcherHover }
        readonly property bool previewOnly: keyboardPreview.requested && !!keyboardPreview.item?.painted
            && !switcherHover.hovered && !desktop.rootFocused && !theme.highContrast
        opacity: previewOnly ? 0 : 1
        onPreviewOnlyChanged: desktop.setDockPreviewOnly(previewOnly)
        anchors.fill: parent
        radius: theme.tokens.radius.dock
        readonly property bool glass: theme.translucentDock && !theme.highContrast
        readonly property color dockColor: glass && theme.scheme === "dark" && !shellWindow.switcherState.active
            ? theme.tokens.material.darkDockGlass : theme.tokens.colors.dock
        color: Qt.rgba(dockColor.r, dockColor.g, dockColor.b,
                       !glass ? 1 : shellWindow.switcherState.active ? 0.94
                       : theme.scheme === "dark" ? theme.tokens.material.darkDockTintAlpha : theme.tokens.material.dockTintAlpha)
        border.color: glass ? "#32ffffff" : theme.tokens.colors.border
        // Keep the opaque center at the palette color. A narrow bevel
        // catches light along the top and shades the edge facing the desk.
        Rectangle {
            id: opaqueBevel
            anchors.fill: parent
            anchors.margins: 1
            radius: parent.radius - 1
            visible: !dockSurface.glass && !theme.highContrast && !shellWindow.switcherState.active
            readonly property real edge: Math.min(0.5, 5 / Math.max(1,
                shellWindow.verticalDock ? width : height))
            gradient: Gradient {
                orientation: shellWindow.verticalDock ? Gradient.Horizontal : Gradient.Vertical
                GradientStop { position: 0; color: theme.scheme === "dark" ? "#42ffffff" : "#d0ffffff" }
                GradientStop { position: opaqueBevel.edge; color: "#00ffffff" }
                GradientStop { position: 1 - opaqueBevel.edge; color: "#00081930" }
                GradientStop { position: 1; color: "#42081930" }
            }
        }
        // Start both washes on the outer curve. An inset exposes a second
        // highlight where the compositor's reflection is already fading.
        Rectangle {
            visible: parent.glass
            opacity: theme.scheme === "dark" ? 0.45 : 1
            anchors.fill: parent
            radius: parent.radius
            gradient: Gradient {
                orientation: shellWindow.verticalDock ? Gradient.Horizontal : Gradient.Vertical
                // The compositor follows the curved rim. Keep the inner wash
                // broad so it does not draw a second line along the top edge.
                GradientStop { position: 0; color: "#48ffffff" }
                GradientStop { position: 0.12; color: "#29e4f4ff" }
                GradientStop { position: 0.32; color: "#1db3d7ff" }
                GradientStop { position: 0.55; color: "#1791c4ff" }
                // A shaded band below the icons separates their contact
                // shadows from light reflected back through the lower lip.
                GradientStop { position: 0.90; color: "#20081528" }
                GradientStop { position: 0.945; color: "#40081528" }
                GradientStop { position: 1; color: "#45d8efff" }
            }
        }
        // The compositor already shades the curved bevel. Fade the end
        // highlights to clear without adding a straight shadow across it.
        Rectangle {
            id: dockEnds
            anchors.fill: parent
            radius: parent.radius
            visible: dockSurface.glass && !shellWindow.switcherState.active
            opacity: theme.scheme === "dark" ? 0.58 : 1
            readonly property real falloff: Math.min(0.5, radius / Math.max(1,
                shellWindow.verticalDock ? height : width))
            gradient: Gradient {
                orientation: shellWindow.verticalDock ? Gradient.Vertical : Gradient.Horizontal
                GradientStop { position: 0; color: "#85f2fcff" }
                GradientStop { position: dockEnds.falloff * 0.13; color: "#4cd5efff" }
                GradientStop { position: dockEnds.falloff * 0.42; color: "#05b9dfff" }
                GradientStop { position: dockEnds.falloff; color: "#00b9dfff" }
                GradientStop { position: 1 - dockEnds.falloff; color: "#00b9dfff" }
                GradientStop { position: 1 - dockEnds.falloff * 0.42; color: "#05b9dfff" }
                GradientStop { position: 1 - dockEnds.falloff * 0.13; color: "#4cd5efff" }
                GradientStop { position: 1; color: "#85f2fcff" }
            }
        }
        Repeater {
            model: shellWindow.iconStrip ? [shellWindow.launcherFirst ? switchApps.parent : launcherButton, trashButton] : []
            delegate: StripDivider {
                required property Item modelData
                visible: modelData === trashButton || dockApplications.contentWidth > 0
                // Center the hairline between the growing artwork edges. The
                // grid and its pointer targets stay fixed throughout the wave.
                readonly property real shift: {
                    if (!theme.dockMagnification || shellWindow.fittedCell) return 0
                    let left, right, spread
                    if (modelData === trashButton) {
                        left = topMenusButton.toolScale
                        right = trashButton.toolScale
                        spread = topMenusButton.artworkSpread + trashButton.artworkSpread
                    } else {
                        if (dockLayout.scrollingStrip || minimizedRepeater.count || !dockRepeater.count) return 0
                        const last = dockRepeater.itemAt(dockRepeater.count - 1)
                        if (!last) return 0
                        left = last.icon.scale
                        const tool = shellWindow.launcherFirst ? switchApps : launcherButton
                        right = tool.toolScale
                        spread = last.icon.spread + tool.artworkSpread
                    }
                    return (left - right) * shellWindow.stripIconSize / 4 + spread / 2
                }
                readonly property real restingEdge: dockLayout.x + modelData.x
                    - (dockLayout.columnSpacing + shellWindow.stripDividerGap) / 2
                // The tapered bin leaves four more pixels of glass than a square tile.
                readonly property real opticalOffset: modelData === trashButton && !shellWindow.fittedCell
                    ? shellWindow.dockMetric(2) : 0
                x: Math.round((restingEdge + opticalOffset + shift) * pixelScale) / pixelScale
                anchors.verticalCenter: parent.verticalCenter
            }
        }
        Repeater {
            // Draw across the existing gaps without adding cells to the sidebar.
            model: shellWindow.spaciousSidebar ? [shellWindow.launcherFirst ? switchApps.parent : launcherButton, trashButton] : []
            delegate: StripDivider {
                required property Item modelData
                visible: modelData === trashButton || dockApplications.contentHeight > 0
                transformOrigin: Item.TopLeft
                rotation: -90
                x: Math.round((dockSurface.width - height) / 2)
                y: Math.round(dockLayout.y + modelData.y - dockLayout.rowSpacing / 2)
            }
        }
        GridLayout {
            id: dockLayout
            // Keep tracking through gaps without extending click or hint targets.
            HoverHandler {
                id: stripPointer
                // A slow sweep can stay inside one cell longer than the
                // dwell delay. Keep the hint hidden until motion settles.
                readonly property real pointerX: point.position.x
                // Filter one-pixel tremor only for the remote artwork.
                // Hit testing uses the real pointer. Settle at its exact
                // position after a fine adjustment stops.
                readonly property bool remoteWave: desktop.headlessPreview
                property real waveX: 0
                readonly property Timer settleWave: Timer {
                    interval: 100
                    onTriggered: stripPointer.waveX = stripPointer.pointerX
                }
                onPointerXChanged: {
                    const dx = Math.abs(pointerX - waveX)
                    if (tracking && remoteWave && dx <= 1) {
                        // A fine step can be the start of a slow sweep. Allow
                        // one extension per burst so jitter cannot hide the name.
                        if (dockHint.sweeping && !settleWave.running && dx > 0)
                            dockHint.waitForRest()
                        settleWave.restart()
                        return
                    }
                    settleWave.stop()
                    waveX = pointerX
                    // Every step past the tremor filter extends the active sweep.
                    if (tracking && dockHint.sweeping) {
                        if (dockHint.sweepSteps < 3) ++dockHint.sweepSteps
                        dockHint.waitForRest()
                    }
                }
                onHoveredChanged: {
                    settleWave.stop()
                    waveX = pointerX
                    if (remoteWave && tracking && !dockHint.settling) {
                        // Count movement through gaps before a name has an anchor.
                        dockHint.waitForRest()
                    }
                }
                property bool motionReady: true
                // A popup still forwards hover events to the strip. Avoid
                // enlarging a different icon beneath any open Dock menu.
                readonly property bool tracking: hovered && motionReady && !dockHint.menuOpen
                enabled: shellWindow.iconStrip && theme.dockMagnification
                blocking: false
                acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
            }
            anchors.fill: parent
            // Explicit cells keep the app viewport out of the launcher's row
            // when switching between the bottom strip and a sidebar.
            columns: 5
            anchors.leftMargin: shellWindow.utilitiesOnly ? shellWindow.dockMetric(8) + (shellWindow.utilitySpace % 6) / 2
                : shellWindow.iconStrip ? shellWindow.dockMetric(8) : shellWindow.dockSpacing
            anchors.rightMargin: anchors.leftMargin
            // Keep a separate hit target below overflowing icons. Move the
            // row up into the inset so the magnified artwork still fits.
            readonly property bool scrollingStrip: shellWindow.iconStrip && dockScrollBar.visible
            anchors.topMargin: scrollingStrip ? 0 : shellWindow.shortTools ? 3 : (shellWindow.iconStrip ? shellWindow.dockMetric(8) : shellWindow.pairedUtilities ? theme.tokens.space.sm
                : shellWindow.dockMetric(shellWindow.compactSwitcher ? theme.tokens.space.md : theme.tokens.space.section))
                - shellWindow.insetReduction
            anchors.bottomMargin: scrollingStrip ? 6 : anchors.topMargin
            rowSpacing: shellWindow.dockSpacing
            columnSpacing: shellWindow.iconStrip ? shellWindow.stripGap
                : shellWindow.regularBottom && !shellWindow.switcherState.active
                ? shellWindow.dockMetric(theme.tokens.space.sm) : shellWindow.dockSpacing
            DockButton {
                id: launcherButton
                // clicked follows the release edge. Let the popup claim the
                // anchor before applying a pending Dock shrink.
                readonly property bool holdsAnchor: pressed || !!launcherLoader.item?.visible
                property int heldEntries: 0
                onHoldsAnchorChanged: {
                    if (holdsAnchor) {
                        heldEntries = Math.max(heldEntries, dockRepeater.count)
                        desktop.setLauncherAnchorHeld(true)
                    } else Qt.callLater(function() {
                        if (launcherButton.holdsAnchor) return
                        launcherButton.heldEntries = 0
                        desktop.setLauncherAnchorHeld(false)
                    })
                }
                onHoveredChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                onXChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                onWidthChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                readonly property real toolScale: launcherButtonArtwork.scale
                readonly property real artworkSpread: launcherButtonArtwork.spread
                Layout.column: shellWindow.iconStrip && !shellWindow.launcherFirst ? 1 : 0
                Layout.row: shellWindow.verticalDock && !shellWindow.launcherFirst ? 1 : 0
                dockKey: "launcher"
                cancelDockPress: function() { cancelPopupPress() }
                visible: !shellWindow.compactSwitcher
                Layout.preferredWidth: shellWindow.iconStrip ? shellWindow.stripCell : shellWindow.dockMetric(54)
                Layout.preferredHeight: shellWindow.dockUtilityHeight
                Layout.alignment: shellWindow.verticalDock ? Qt.AlignHCenter : Qt.AlignVCenter
                readonly property var previewIcon: shellWindow.switcherState.active && !theme.highContrast
                    ? shellWindow.switcherIcons[shellWindow.selectedIndex] ?? ({}) : ({})
                readonly property bool showPreview: !!previewIcon.name && !hovered && !down && !visualFocus
                Accessible.name: shellWindow.switcherState.active ? qsTranslate("Dock", "Cancel window switcher") : qsTranslate("Dock", "Applications")
                Accessible.description: shellWindow.switcherState.active ? "Return to the desktop without switching" : "Find and launch applications"
                padding: 0
                background: Rectangle {
                    radius: shellWindow.dockMetric(theme.tokens.radius.panel)
                    color: shellWindow.toolArtworkEnabled || launcherButton.showPreview ? "transparent" : launcherButton.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent
                }
                contentItem: Item {
                    ToolArtwork {
                        id: launcherButtonArtwork
                        button: launcherButton
                        anchors.centerIn: parent
                        width: Math.min(parent.height, parent.width, shellWindow.verticalDock && !shellWindow.pairedUtilities ? shellWindow.sideIconSize : shellWindow.stripIconSize)
                        height: width
                        glyph: shellWindow.toolArtworkEnabled ? "launcher" : ""
                    }
                    Grid {
                        visible: !shellWindow.switcherState.active && !shellWindow.toolArtworkEnabled
                        anchors.centerIn: parent
                        columns: 3
                        // Short sidebars cap button height independently of Dock thickness.
                        readonly property int unit: Math.min(shellWindow.dockMetric(8),
                            Math.floor(Math.min(parent.width, parent.height) / 5))
                        spacing: Math.round(unit * 0.375)
                        Repeater {
                            model: 9
                            Rectangle {
                                width: parent.unit
                                height: width
                                radius: shellWindow.dockMetric(2)
                                color: theme.tokens.colors.onAccent
                            }
                        }
                    }
                    Loader {
                        active: launcherButton.showPreview
                        anchors.centerIn: parent
                        width: Math.min(parent.width, parent.height, shellWindow.dockMetric(48))
                        height: width
                        sourceComponent: ApplicationIcon {
                            info: launcherButton.previewIcon
                            useArtwork: true
                            Accessible.ignored: true
                        }
                    }
                    Rectangle {
                        visible: shellWindow.switcherState.active
                        anchors.right: parent.right
                        anchors.top: parent.top
                        width: launcherButton.showPreview ? shellWindow.dockMetric(18) : parent.width
                        height: launcherButton.showPreview ? width : parent.height
                        radius: width / 2
                        color: launcherButton.showPreview ? theme.tokens.colors.accent : "transparent"
                        Repeater {
                            model: 2
                            Rectangle {
                                required property int index
                                anchors.centerIn: parent
                                rotation: index ? 45 : -45
                                width: shellWindow.dockMetric(launcherButton.showPreview ? 9 : 30)
                                height: shellWindow.dockMetric(launcherButton.showPreview ? 2 : 3)
                                radius: height / 2
                                color: theme.tokens.colors.onAccent
                            }
                        }
                    }
                }
                PopupPress { id: launcherPopupPress }
                property bool pressedSwitcher: false
                PreviewGesture { id: launcherCancelGesture; operation: "cancel" }
                function cancelPopupPress() {
                    if (launcherPopupPress) launcherPopupPress.cancel()
                    pressedSwitcher = false
                    launcherCancelGesture.cancel()
                }
                function ensureLauncher() {
                    if (!launcherLoader.active) launcherLoader.active = true
                    return launcherLoader.item
                }
                onPressed: {
                    cancelPopupPress()
                    pressedSwitcher = shellWindow.switcherState.active
                    if (pressedSwitcher) launcherCancelGesture.begin()
                    else launcherPopupPress.begin()
                }
                onClicked: {
                    const cancelSwitcher = pressedSwitcher
                    const press = launcherPopupPress.take()
                    pressedSwitcher = false
                    if (cancelSwitcher) {
                        desktop.releasePopupCapture(press)
                        launcherCancelGesture.complete()
                    } else if (!shellWindow.switcherState.active) {
                        const release = desktop.capturePopupInput()
                        const popup = ensureLauncher()
                        if (popup) {
                            popup.openPair(press, release)
                        } else {
                            desktop.releasePopupCapture(press)
                            desktop.releasePopupCapture(release)
                        }
                    } else {
                        desktop.releasePopupCapture(press)
                    }
                }
                Accessible.onPressAction: {
                    cancelPopupPress()
                    if (shellWindow.switcherState.active)
                        launcherCancelGesture.accessible()
                    else ensureLauncher()?.openAccessible()
                }
                onCanceled: cancelPopupPress()
                onActiveFocusChanged: if (!activeFocus) cancelPopupPress()
                onVisibleChanged: if (!visible) cancelPopupPress()
                onEnabledChanged: if (!enabled) cancelPopupPress()
                Component.onDestruction: cancelPopupPress()
                Loader {
                    id: launcherLoader
                    active: false
                    sourceComponent: launcherButton.launcherComponent
                }
                property Component launcherComponent: WorkspaceMenu {
                    id: applicationDirectory
                    readonly property Item settingsActionItem: fileSettings
                    readonly property Item calculationCopyItem: calculation.copyButton
                    // Keep the compositor mask on the same arc as the search surface.
                    readonly property bool roundedLauncher: !barMenu && !theme.highContrast
                        && !compactLayout && (height >= 420 || fitResults)
                    readonly property int launcherRadius: visible && roundedLauncher ? theme.tokens.radius.dock : 0
                    readonly property bool previewGrid: desktop.headlessPreview && roundedLauncher
                        && !fromPanel && wideSearch && searchMode === "app"
                    onLauncherRadiusChanged: desktop.setPopupRadius("launcher", launcherRadius, previewGrid)
                    onPreviewGridChanged: if (launcherRadius) desktop.setPopupRadius("launcher", launcherRadius, previewGrid)
                    bridge: desktop
                    title: workspacePage ? (alternatePage ? "Window" : "Desktops") : showingActions
                        ? desktop.directory.actionAppName || qsTr("Application actions")
                        : desktop.directory.contentSearch ? qsTr("Search File Contents")
                        : desktop.directory.fileMode ? qsTr("Search Files")
                        : automationMode ? qsTr("Review Automation")
                        : desktop.directory.systemMode ? qsTr("Desktop Actions") : qsTr("Applications")
                    readonly property string emptyMessage: qsTr("No applications found")
                    // The content item's parent exposes the popup's dialog role.
                    Binding {
                        target: applicationDirectory.contentItem?.parent?.Accessible ?? null
                        property: "name"
                        value: applicationDirectory.title
                    }
                    // Preserve the original native parent while moving the same popup between headers.
                    property Item openingHeader: null
                    property Item switchedHeader: null
                    property string originalWindow: ""
                    property bool originalFullscreen: false
                    readonly property bool barMenu: !!openingHeader
                    workspacePage: barMenu && !switchedHeader
                    readonly property Item currentHeader: workspacePage
                        ? (alternatePage ? topPanel.windowAnchor : topPanel.spacesAnchor) : switchedHeader
                    readonly property bool systemMenu: barMenu && !workspacePage
                    navigationEnabled: barMenu
                    pointerHeaders: workspacePage ? [topPanel.spacesAnchor, topPanel.windowAnchor] : []
                    onNavigate: direction => topPanel.selectMenu(direction)
                    onDiagnosticsChanged: if (workspacePage) Qt.callLater(topPanel.record)
                    // The shared header popup also serves the system and file menus.
                    // Build the window grid only on its first visit, then keep
                    // its action callbacks alive across subsequent page changes.
                    property bool windowPageLoaded: false
                    alternateContent: windowPageLoaded ? windowPage : null
                    onAlternatePageChanged: if (alternatePage) windowPageLoaded = true
                    Component {
                        id: windowPage
                        WindowMenuContent { bridge: desktop; menu: applicationDirectory; windowTarget: applicationDirectory.originalWindow }
                    }
                    function prepareHeader(header) {
                        // Avoid converting the previous app rows to menu delegates
                        // before startDirectory publishes the actual header actions.
                        switchingCatalogPage = header !== topPanel.spacesAnchor && header !== topPanel.windowAnchor
                        switchedHeader = switchingCatalogPage ? header : null
                        openingHeader = header
                        const target = desktop.menuInfo
                        originalWindow = target.window
                        originalFullscreen = target.fullscreen
                        alternatePage = header === topPanel.windowAnchor
                        // Set the grid's implicit height before creating the native popup.
                        if (alternatePage) layoutWindowPage()
                    }
                    readonly property bool viewMenu: currentHeader === topPanel.viewAnchor
                    readonly property bool desktopTitleMenu: currentHeader === topPanel.desktopTitleAnchor
                    readonly property bool filesMenu: systemMenu && !viewMenu && !desktopTitleMenu && currentHeader !== topPanel.systemAnchor
                    readonly property bool goMenu: currentHeader === topPanel.goAnchor
                    property bool switchingCatalogPage: false
                    readonly property int orderStart: viewMenu ? desktop.directory.model.orderStart : -1
                    readonly property int orderHeader: orderStart < 0 ? -1 : sectionStarts[0] ?? -1
                    readonly property int mainCount: orderStart < 0 ? desktop.directory.count : orderStart
                    readonly property int columnWidth: Math.min(theme.highContrast ? 276 : 240, shellWindow.launcherPopupWidth)
                    property bool orderOpen: false
                    readonly property bool cascading: orderOpen && orderStart >= 0
                    readonly property int orderTop: Math.min(orderHeader * menuRowHeight + separatorHeight,
                        Math.max(0, shellWindow.launcherPopupHeight - 12 - (desktop.directory.count - mainCount) * menuRowHeight))
                    function openOrder() {
                        if (orderStart < 0 || pendingAction.length || !opened) return
                        orderOpen = true
                        applicationList.focusResult(orderStart)
                        Qt.callLater(fitCatalogPage)
                    }
                    function closeOrder() {
                        orderOpen = false
                        applicationList.focusResult(orderHeader)
                        Qt.callLater(fitCatalogPage)
                    }
                    readonly property int mainMenuHeight: 12 + mainCount * menuRowHeight + sectionStarts.length * separatorHeight
                    readonly property rect orderGeometry: cascading ? Qt.rect(0, orderTop, columnWidth, mainMenuHeight) : Qt.rect(0,0,0,0)
                    onOrderGeometryChanged: if (opened)
                        desktop.setPopupColumns(orderGeometry.width, orderGeometry.height, orderGeometry.y)
                    onOrderStartChanged: if (orderStart < 0) orderOpen = false
                    Timer {
                        id: orderDelay
                        interval: 180
                        onTriggered: if (applicationList.currentIndex === applicationDirectory.orderHeader)
                            applicationDirectory.openOrder()
                    }
                    // Project the pointer path to the near edge of the submenu.
                    // Give diagonal travel a short grace period over sibling rows.
                    Timer {
                        id: orderCrossing
                        interval: 250
                        property point origin: Qt.point(-1, -1)
                        property real lastX: -1
                        property int sibling: -1
                        function reset() {
                            stop()
                            origin = Qt.point(-1, -1)
                            lastX = -1
                        }
                        function approaches(point) {
                            // Project from the parent row, not the last two device samples.
                            // A single vertical step must not reverse an otherwise diagonal path.
                            const retreating = point.x < lastX
                            lastX = point.x
                            if (origin.x < 0 || retreating || point.x <= origin.x
                                    || point.x >= applicationDirectory.columnWidth) return false
                            const edgeY = point.y + (point.y - origin.y)
                                * (applicationDirectory.columnWidth - point.x) / (point.x - origin.x)
                            return edgeY >= applicationDirectory.orderTop - applicationDirectory.padding
                                && edgeY <= applicationDirectory.orderTop + applicationDirectory.padding
                                    + (applicationList.count - applicationDirectory.orderStart) * applicationDirectory.menuRowHeight
                        }
                        onTriggered: {
                            if (!applicationDirectory.cascading || !applicationDirectory.opened
                                    || applicationDirectory.pendingAction.length) return
                            applicationDirectory.closeOrder()
                            applicationList.focusResult(sibling)
                        }
                    }
                    onCascadingChanged: if (!cascading) orderCrossing.reset()
                    // Keep native keyboard focus ready without painting a selection
                    // while the pointer is still on the opening menu title.
                    property bool awaitingRow: false
                    readonly property bool contrastEnabled: theme.highContrast
                    onContrastEnabledChanged: if (contrastEnabled) awaitingRow = false
                    function pointAtCatalogRow(x, y) {
                        // Moving the popup under a stationary pointer must not
                        // change a keyboard selection or cancel a held command.
                        if (!systemMenu || !opened || pendingAction.length) return
                        const point = applicationList.contentItem.mapFromGlobal(x, y)
                        if (orderStart >= 0) {
                            const child = cascading && point.x >= columnWidth
                            if (child) orderCrossing.reset()
                            else orderCrossing.stop()
                            const index = child ? orderStart + Math.floor((point.y - orderTop) / menuRowHeight)
                                : applicationList.indexAt(point.x, point.y)
                            if (index < 0 || index >= applicationList.count || child !== (index >= orderStart)) return
                            const target = applicationList.itemAtIndex(index)
                            if (!target?.enabled || (!child && point.y < target.y + target.sectionGap)) return
                            awaitingRow = false
                            if (index === orderHeader) {
                                orderCrossing.origin = point
                                orderCrossing.lastX = point.x
                                if (cascading) return
                            }
                            if (!child && cascading && orderCrossing.approaches(point)) {
                                orderCrossing.sibling = index
                                orderCrossing.start()
                                return
                            }
                            if (!child && cascading) closeOrder()
                            if (index !== applicationList.currentIndex) applicationList.focusResult(index)
                            if (index === orderHeader) {
                                if (!orderDelay.running) orderDelay.start()
                            } else orderDelay.stop()
                            return
                        }
                        const index = applicationList.indexAt(point.x, point.y)
                        const row = index >= 0 ? applicationList.itemAtIndex(index) : null
                        if (row && row.enabled && point.y >= row.y + row.sectionGap) {
                            awaitingRow = false
                            if (index !== applicationList.currentIndex || !row.activeFocus)
                                applicationList.focusResult(index)
                        }
                    }
                    function selectCatalogHeader(header, pointer = false) {
                        if (!opened || !barMenu || editingName || pendingAction.length || !header.visible || currentHeader === header) return
                        orderDelay.stop()
                        orderOpen = false
                        awaitingRow = pointer && !theme.highContrast
                        // Never carry a held confirmation across a change of actions.
                        cancelFocusedConfirmation()
                        if (workspacePage) {
                            if (header === topPanel.spacesAnchor || header === topPanel.windowAnchor) {
                                alternatePage = header === topPanel.windowAnchor
                                topPanel.selectedMenu = alternatePage ? 1 : 0
                                return
                            }
                            switchedHeader = header
                            alternatePage = false
                            topPanel.selectedMenu = header.menuIndex
                            startDirectory()
                            return
                        }
                        cancelAttempt()
                        if (header === topPanel.spacesAnchor || header === topPanel.windowAnchor) {
                            stopDirectory()
                            alternatePage = header === topPanel.windowAnchor
                            switchedHeader = null
                            topPanel.selectedMenu = alternatePage ? 1 : 0
                            if (!openingRevision.length) startWorkspace()
                            else {
                                closeStaleDesktops()
                                preparePageFocus()
                            }
                            return
                        }
                        // Detach the old delegates before publishing a different
                        // page. Keep the native popup and its input grab intact.
                        switchingCatalogPage = true
                        if (header === topPanel.systemAnchor || header === topPanel.desktopTitleAnchor || header === topPanel.viewAnchor) {
                            desktop.directory.search(">", true, header === topPanel.desktopTitleAnchor, header === topPanel.viewAnchor)
                        } else if (!desktop.directory.showFilesMenu(header === topPanel.goAnchor)) {
                            switchingCatalogPage = false
                            close()
                            return
                        }
                        switchedHeader = header
                        switchingCatalogPage = false
                        topPanel.selectedMenu = header.menuIndex
                        actionError = ""
                        unavailableTarget = ""
                        applicationList.forceLayout()
                        applicationList.focusResult(0, false, true)
                        Qt.callLater(fitCatalogPage)
                    }
                    readonly property bool fromPanel: barMenu || topPanel.searchPopup === applicationDirectory
                    parent: openingHeader ?? (fromPanel ? topPanel.searchAnchor : launcherButton)
                    popupType: Popup.Window
                    palette: Luma.ControlPalette { appearance: theme }
                    readonly property var sectionStarts: systemMenu ? desktop.directory.model.sectionStarts : []
                    readonly property int separatorHeight: 9
                    readonly property int menuRowHeight: theme.highContrast ? 32 : 26
                    readonly property int workspaceHeight: Math.max(1, Math.min(480, Math.ceil(alternatePage ? alternateHeight : desktopHeight),
                        desktop.outputHeight - 48, topPanel.popupBottom(parentPosition.x, width) - parentPosition.y - theme.tokens.space.sm))
                    // Use the captured target so a withdrawal cannot resize a held menu.
                    readonly property bool compactWindowPage: workspacePage && alternatePage && (!originalWindow || originalFullscreen)
                    readonly property int windowPageWidth: compactWindowPage ? (theme.highContrast ? 276 : 240)
                        : theme.highContrast ? 320 : 280
                    // A configure for the previous page may still change the
                    // live popup width. Keep the requested size independent.
                    readonly property int workspaceWidth: Math.min(alternatePage ? windowPageWidth : 360,
                        Math.max(1, desktop.outputWidth - 2 * theme.tokens.space.xl))
                    readonly property int catalogWidth: columnWidth * (cascading ? 2 : 1)
                    width: workspacePage ? workspaceWidth
                        : systemMenu ? catalogWidth
                        : searchWidth
                    readonly property int searchWidth: fromPanel ? shellWindow.dockPopupWidth(600) : shellWindow.launcherPopupWidth
                    // Keep the full-size anchor while filtering so the search
                    // field stays under the pointer as the list contracts.
                    readonly property bool fitResults: !barMenu && !theme.highContrast
                        && shellWindow.launcherPopupHeight >= 420 && searchWidth >= 360
                        && !showingActions && applicationSearch.length > 0
                        && (searchMode === "app" || (fromPanel && searchMode === "file"))
                    readonly property bool fitAppResults: fitResults && searchMode === "app"
                    readonly property int searchRowStep: searchMode === "file" ? 62 + theme.tokens.space.xs : 60
                    readonly property int searchHeight: fitResults
                        ? Math.min(shellWindow.launcherPopupHeight, 124 + searchRowStep * Math.max(1, desktop.directory.count))
                        : shellWindow.launcherPopupHeight
                    onSearchHeightChanged: if (opened && !barMenu) Qt.callLater(fitLauncher)
                    // Float Search slightly above the work area center. Keep
                    // the full search surface clear of a side or bottom Dock.
                    function searchPosition() {
                        const dock = desktop.dockGeometry
                        const left = desktop.dockPosition === "left" ? dock.x + dock.width + theme.tokens.space.md : 0
                        const right = desktop.dockPosition === "right" ? dock.x - theme.tokens.space.md : topPanel.width
                        // The native popup can still report its previous size when reopened.
                        const gap = shellWindow.availableDockPopupHeight - shellWindow.launcherPopupHeight
                        return Qt.point(Math.round((left + right - searchWidth) / 2),
                            topPanel.height + Math.max(theme.tokens.space.xs, Math.round(gap * 0.4)))
                    }
                    readonly property int catalogHeight: Math.min(shellWindow.launcherPopupHeight,
                        12 + Math.max(sectionStarts.length * separatorHeight + Math.max(1, mainCount) * menuRowHeight,
                            cascading ? orderTop + (desktop.directory.count - mainCount) * menuRowHeight : 0)
                        + (actionError.length ? 40 : 0))
                    height: workspacePage ? workspaceHeight : systemMenu ? catalogHeight : searchHeight
                    explicitPosition: true
                    readonly property real headerLeft: currentHeader ? currentHeader.x + currentHeader.parent.x : 0
                    parentPosition: workspacePage ? Qt.point(Math.max(0, Math.min(topPanel.width - width,
                        headerLeft)), topPanel.height) : filesMenu || desktopTitleMenu || viewMenu ? Qt.point(headerLeft, topPanel.height)
                        : systemMenu ? Qt.point(10, topPanel.height) : fromPanel
                        ? searchPosition()
                        : shellWindow.popupAlongDockButton(
                        launcherButton, shellWindow.launcherPopupWidth, shellWindow.launcherPopupHeight)
                    // A scale or contrast change can move the Dock layout
                    // while Qt reuses the last native popup window.
                    function fitLauncher() {
                        if (opened && !barMenu)
                            desktop.repositionPopup(applicationDirectory, width, height)
                    }
                    onParentPositionChanged: if (opened && !barMenu) Qt.callLater(fitLauncher)
                    function fitMenuFrame() {
                        const target = workspacePage ? workspaceHeight : catalogHeight
                        if (!barMenu || !opened || nativeMenuWindow?.height !== target) return
                        const frame = contentItem.parent
                        if (frame && frame === background.parent) {
                            if (frame.height !== target) frame.height = target
                            const targetWidth = workspacePage ? workspaceWidth : catalogWidth
                            if (nativeMenuWindow.width === targetWidth && frame.width !== targetWidth)
                                frame.width = targetWidth
                        }
                        if (workspacePage) Qt.callLater(revealFocus)
                    }
                    // Several layout signals fire during a page change. Send only
                    // the final bounds after the new content has been laid out.
                    function fitWorkspacePage() {
                        if (!workspacePage || !opened) return
                        desktop.repositionPopup(applicationDirectory, workspaceWidth, workspaceHeight)
                        fitMenuFrame()
                    }
                    onWorkspaceWidthChanged: Qt.callLater(fitWorkspacePage)
                    onWorkspaceHeightChanged: Qt.callLater(fitWorkspacePage)
                    // Exported application headers may arrive while the first
                    // popup configure is still in flight. Reconcile the full
                    // rectangle even when Qt already cached the new anchor.
                    onHeaderLeftChanged: if (workspacePage && opened) Qt.callLater(fitWorkspacePage)
                    // A late Wayland configure for the previous header can
                    // arrive after the user has already switched back.
                    function fitCatalogPage() {
                        if (!systemMenu || !opened) return
                        desktop.repositionPopup(applicationDirectory, catalogWidth, catalogHeight)
                        fitMenuFrame()
                    }
                    Connections {
                        target: applicationDirectory.barMenu ? applicationDirectory.nativeMenuWindow : null
                        // A stale configure can change size without changing the anchor.
                        function onWidthChanged() { Qt.callLater(applicationDirectory.fitCurrentPage) }
                        function onHeightChanged() { Qt.callLater(applicationDirectory.fitCurrentPage) }
                        function onXChanged() {
                            Qt.callLater(topPanel.record)
                            Qt.callLater(applicationDirectory.fitCurrentPage)
                        }
                    }
                    function fitCurrentPage() {
                        if (workspacePage) fitWorkspacePage()
                        else fitCatalogPage()
                    }
                    readonly property rect catalogGeometry: {
                        const dock = desktop.dockGeometry
                        if (fromPanel) return Qt.rect(parentPosition.x, parentPosition.y, width, height)
                        return Qt.rect(dock.x + parentPosition.x, dock.y + parentPosition.y, width, height)
                    }
                    onCatalogGeometryChanged: {
                        if (!opened || workspacePage) return
                        if (!sameFittedPress()) cancelKeyboard("layout_changed")
                        const row = applicationList.currentItem
                        if (row?.activationHandle.length && row.activationKey)
                            confirmationStage = "layout_changed"
                        row?.cancelActivation()
                        catalogPinButton.cancelPin()
                    }
                    readonly property bool compactLayout: width < 360
                    readonly property bool narrowHeading: width < 240
                    readonly property bool shortLayout: !fitResults && height < 260
                    readonly property bool veryShortLayout: height < 140
                    readonly property bool shortActions: shortLayout && showingActions
                    readonly property bool shortAppResults: veryShortLayout && searchMode === "app"
                        && !showingActions && !automationMode
                    readonly property bool shortFileResults: veryShortLayout && searchMode === "file"
                    readonly property bool shortSystemResults: veryShortLayout && searchMode === "system" && !automationMode
                    readonly property bool denseSearchResults: shortAppResults || shortFileResults
                    readonly property bool shortPlanLayout: automationMode && height < 360
                    readonly property bool compactResultRows: systemMenu || shortActions || denseSearchResults || shortSystemResults || shortPlanLayout
                    readonly property bool searchTools: !showingActions && !automationMode
                    readonly property bool wideSearch: searchTools && !compactLayout && !shortLayout
                    readonly property bool compactScopes: fromPanel && height < 400 && scopes.visible
                    readonly property bool inlineSearch: !showingActions && (shortLayout || shortPlanLayout || wideSearch)
                    padding: (workspacePage || systemMenu) ? 6 : theme.tokens.space.section
                    topPadding: barMenu ? padding : shortFileResults || shortSystemResults || shortPlanLayout ? theme.tokens.space.xxs
                        : shortLayout ? theme.tokens.space.xs : padding
                    bottomPadding: topPadding
                    focus: true
                    property string openingKey: ""
                    property string unavailableTarget: ""
                    readonly property var unavailableItem: {
                        const item = unavailableTarget && applicationList.currentItem
                        return item && item.launchOwnerKey === unavailableTarget && item.launchError
                            ? item : null
                    }
                    function clearUnavailableTarget() {
                        if (!unavailableItem) unavailableTarget = ""
                    }
                    onUnavailableItemChanged: if (!unavailableItem && unavailableTarget.length)
                        Qt.callLater(clearUnavailableTarget)
                    property string keyboardHandle: ""
                    property int keyboardKey: 0
                    property var fittedPress: null
                    // Do not log key values, launch handles or input receipts.
                    property string confirmationStage: "idle"
                    onConfirmationStageChanged: if (opened) Qt.callLater(shellWindow.recordSwitcherUi)
                    readonly property string searchMode: desktop.directory.fileMode ? "file" : desktop.directory.systemMode ? "system" : "app"
                    readonly property bool automationMode: desktop.directory.automationMode
                    readonly property var automation: desktop.directory.automation
                    readonly property bool browsingHistory: automationMode && automation.status === "history"
                    onAutomationChanged: if (opened) Qt.callLater(shellWindow.recordSwitcherUi)
                    function focusAfterSearch() {
                        if (reviewPlan.visible && reviewPlan.enabled) reviewPlan.forceActiveFocus()
                        else if (calculation.visible) calculation.copyButton.forceActiveFocus(Qt.TabFocusReason)
                        else if (fileSettings.visible && fileSettings.enabled && !applicationList.count)
                            fileSettings.forceActiveFocus(Qt.TabFocusReason)
                        else if (assistantDraft.visible) assistantDraft.forceActiveFocus()
                        else if (olderPlan.visible && olderPlan.enabled) olderPlan.forceActiveFocus()
                        else if (newerPlan.visible && newerPlan.enabled) newerPlan.forceActiveFocus()
                        else if (applicationList.count > 0) applicationList.focusResult(applicationList.currentIndex)
                        else if (tryFiles.visible) tryFiles.forceActiveFocus(Qt.TabFocusReason)
                        else directoryClose.forceActiveFocus()
                    }
                    function browseHistory(offset, button) {
                        desktop.directory.browseAutomationHistory(offset)
                        planPreview.contentItem.contentY = 0
                        if (!button.enabled) focusAfterSearch()
                    }
                    readonly property string fileSearchName: desktop.directory.contentSearch ? qsTr("Search document text") : qsTr("Search filenames")
                    readonly property string locationSummary: {
                        if (desktop.directory.searchLocationsError) return qsTr("Search settings unavailable")
                        const folders = desktop.directory.searchLocations.map(key =>
                            key === "desktop" ? qsTr("Desktop") : key === "documents" ? qsTr("Documents") : qsTr("Downloads"))
                        return folders.length ? qsTr("Folders: %1").arg(folders.join(qsTr(", "))) : qsTr("No search folders selected")
                    }
                    readonly property string fileSummary: emptyFiles.visible || desktop.directory.searchLocationsError || !desktop.directory.searchLocations.length
                        ? locationSummary : desktop.directory.fileFeedback + " · " + locationSummary
                    readonly property bool offerFileHelp: applicationSearch.emptyResults && !desktop.directory.systemMode
                        && !applicationSearch.composing && applicationSearch.text.trim().length && !desktop.directory.message
                    readonly property string fileHelp: qsTr("Type ? to search files") + " · " + locationSummary
                    onLocationSummaryChanged: if (opened) Qt.callLater(shellWindow.recordSwitcherUi)
                    readonly property string fileAnnouncement: opened && desktop.directory.fileMode && !desktop.directory.fileBusy
                        ? fileSearchName + ". " + desktop.directory.fileFeedback : ""
                    property string fileNotice: ""
                    onFileAnnouncementChanged: scheduleFileNotice()
                    function scheduleFileNotice() {
                        fileNoticeDelay.stop()
                        fileNotice = ""
                        if (fileAnnouncement.length) fileNoticeDelay.start()
                    }
                    Timer {
                        id: fileNoticeDelay
                        interval: 400
                        onTriggered: applicationDirectory.fileNotice = applicationDirectory.fileAnnouncement
                    }
                    readonly property bool showingActions: desktop.directory.actionDesktop.length > 0
                    property bool preferGrid: true
                    readonly property bool canBrowse: !fromPanel && wideSearch && height >= 420
                        && searchMode === "app" && !applicationSearch.length
                    readonly property bool wantsGrid: canBrowse && preferGrid
                    property bool gridMode: false
                    readonly property var applicationList: gridMode ? appGrid : resultList
                    // Capture the selection before the old view releases its delegates.
                    // Preserve it only when both views show the same application catalog.
                    onWantsGridChanged: {
                        const preserve = opened && !showingActions && searchMode === "app"
                            && !applicationSearch.length && applicationList?.currentItem
                        const index = preserve ? applicationList.currentIndex : -1
                        const focused = preserve && applicationList.activeFocus
                        if (preserve) cancelAttempt()
                        gridMode = wantsGrid
                        if (index < 0) return
                        applicationList.forceLayout()
                        if (focused) applicationList.focusResult(index)
                        else {
                            applicationList.currentIndex = Math.min(index, applicationList.count - 1)
                            if (applicationList.currentIndex >= 0)
                                applicationList.positionViewAtIndex(applicationList.currentIndex, ListView.Contain)
                        }
                        Qt.callLater(shellWindow.recordSwitcherUi)
                    }
                    function toggleView() {
                        if (!canBrowse) return
                        applicationSearch.forceActiveFocus()
                        preferGrid = !preferGrid
                    }
                    readonly property bool canShowActions: searchMode === "app" && !showingActions && applicationList.currentItem !== null
                        && applicationList.currentItem.hasActions
                    onActionErrorChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                    onShowingActionsChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                    // A native popup can move independently of the Dock's last frame.
                    // Refresh the parent-relative hit targets after Qt applies the configure.
                    Connections {
                        target: applicationDirectory.opened ? applicationSearch.Window.window : null
                        function onXChanged() { Qt.callLater(shellWindow.recordSwitcherUi) }
                        function onYChanged() { Qt.callLater(shellWindow.recordSwitcherUi) }
                        function onWidthChanged() { Qt.callLater(shellWindow.recordSwitcherUi) }
                        function onHeightChanged() { Qt.callLater(shellWindow.recordSwitcherUi) }
                    }
                    function actionSnapshot() {
                        const item = applicationList.currentItem
                        const surface = item?.Window.window?.contentItem
                        const headerSurface = directoryClose.Window.window?.contentItem
                        const planSurface = automationMode && opened ? applicationSearch.Window.window?.contentItem : null
                        return {
                            desktop_id: desktop.directory.actionDesktop,
                            focused: item && item.activeFocus ? item.launchDesktopAction : "",
                            result_offset: applicationList.contentY - applicationList.originY,
                            result_scroll_limit: Math.max(0, applicationList.contentHeight - applicationList.height),
                            grid_columns: gridMode ? appGrid.columns : 0,
                            view_toggle: headerSurface && viewToggle.visible ? shellWindow.buttonGeometry(viewToggle, true, headerSurface) : null,
                            result_display_name: item ? item.displayName : "",
                            result_desktop_id: item ? item.launchTarget : "",
                            result_title: item ? item.titleSnapshot() : null,
                            result: item ? shellWindow.buttonGeometry(item, opened) : null,
                            result_popup_geometry: surface && opened ? shellWindow.buttonGeometry(item, true, surface) : null,
                            status_popup_geometry: surface && opened ? shellWindow.buttonGeometry(catalogStatus, true, surface) : null,
                            clear_search: headerSurface && opened
                                ? shellWindow.buttonGeometry(clearSearch, true, headerSurface) : null,
                            scope_hint: scopeHint.visible ? scopeHint.text : "",
                            file_scope: desktop.directory.fileMode || offerFileHelp ? locationSummary : "",
                            file_settings: headerSurface && opened && fileSettings.visible
                                ? shellWindow.buttonGeometry(fileSettings, true, headerSurface) : null,
                            file_settings_focused: fileSettings.activeFocus,
                            calculation_copy: headerSurface && opened && calculation.visible
                                ? shellWindow.buttonGeometry(calculation.copyButton, true, headerSurface) : null,
                            calculation_feedback: calculation.feedback,
                            search_scopes: headerSurface && opened && scopes.visible && scopes.enabled
                                ? Array.from({length: scopeButtons.count}, (_, i) =>
                                    shellWindow.buttonGeometry(scopeButtons.itemAt(i), true, headerSurface)) : [],
                            result_focused: item !== null && item.activeFocus,
                            result_viewport: shellWindow.buttonGeometry(applicationList, opened),
                            result_in_view: item !== null && (item.orderChoice ? cascading
                                : item.y >= applicationList.contentY
                                  && item.y + item.height <= applicationList.contentY + applicationList.height),
                            review: shellWindow.buttonGeometry(reviewPlan, opened),
                            review_focused: reviewPlan.activeFocus,
                            cancel_plan: shellWindow.buttonGeometry(cancelPlan, opened),
                            assistant_draft: shellWindow.buttonGeometry(assistantDraft, opened),
                            assistant_draft_focused: assistantDraft.activeFocus,
                            assistant_draft_hovered: assistantDraft.hovered,
                            older_plan: shellWindow.buttonGeometry(olderPlan, opened),
                            newer_plan: shellWindow.buttonGeometry(newerPlan, opened),
                            older_plan_focused: olderPlan.activeFocus,
                            newer_plan_focused: newerPlan.activeFocus,
                            plan_preview: planSurface && planPreview.visible ? planPreview.snapshot(planSurface) : null,
                            search: shellWindow.buttonGeometry(applicationSearch, opened),
                            heading: headerSurface && opened ? {
                                text: directoryHeading.text,
                                truncated: directoryHeading.truncated,
                                lines: directoryHeading.lineCount,
                                geometry: shellWindow.buttonGeometry(directoryHeading, true, headerSurface),
                                close: shellWindow.buttonGeometry(directoryClose, true, headerSurface),
                                back: shellWindow.buttonGeometry(actionBack, true, headerSurface)
                            } : null,
                            opening: openingKey,
                            search_focused: applicationSearch.activeFocus,
                            search_placeholder: applicationSearch.placeholderText,
                            search_status: catalogStatus.text,
                            scope_legend: scopeLegend.visible ? scopeLegend.text : "",
                            scope_labels: scopes.visible ? scopes.options.map(option => option.label) : [],
                            confirmation_stage: confirmationStage,
                            search_composing: applicationSearch.composing,
                            preedit_length: applicationSearch.preeditText.length,
                            button: shellWindow.buttonGeometry(catalogActionsButton, opened),
                            pin_button: Object.assign(shellWindow.buttonGeometry(catalogPinButton, opened),
                                {text: catalogPinButton.text, focused: catalogPinButton.activeFocus, down: catalogPinButton.down}),
                            pin_popup_geometry: surface && opened ? shellWindow.buttonGeometry(catalogPinButton, true, surface) : null,
                            error: actionError
                        }
                    }
                    function showActions() {
                        if (!canShowActions || pendingAction.length) return
                        const target = applicationList.currentItem.launchTarget
                        cancelAttempt()
                        if (desktop.directory.showActions(target)) {
                            actionError = ""
                            applicationList.focusResult(0)
                        }
                    }
                    function showApplications() {
                        cancelAttempt()
                        actionError = ""
                        const index = desktop.directory.backToApplications()
                        applicationList.focusResult(index)
                    }
                    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
                    function matchesSearchRow(item, index) {
                        const row = desktop.directory.applicationSearchRow(applicationSearch.text, index)
                        return applicationSearch.activeFocus && !!row.id && !!item.catalogInfo
                            && item.index === index && item.catalogInfo.id === row.id
                            && item.launchTarget === row.desktop_id && item.launchFingerprint === row.entry_fingerprint
                    }
                    // A configure for an earlier filter can temporarily restore a taller
                    // list below the only result. It must not retarget a held Return.
                    function sameFittedPress() {
                        const press = fittedPress
                        if (!press || !opened || openingKey !== press.opening || !fitAppResults || workspacePage
                                || switchingCatalogPage || gridMode || applicationSearch.composing
                                || applicationSearch.text !== press.query || resultList.count !== 1
                                || resultList.currentIndex !== 0 || !press.item || press.item !== resultList.currentItem
                                || !press.item.visible || !press.item.enabled || press.item.launchOwnerKey !== press.owner
                                || press.item.launchFingerprint !== press.fingerprint) return false
                        const rect = catalogGeometry
                        const extra = rect.height - searchHeight
                        return rect.x === press.x && rect.y === press.y && rect.width === press.width
                            && rect.width === searchWidth && searchHeight === press.height
                            && shellWindow.launcherPopupHeight === press.fullHeight
                            && desktop.outputWidth === press.outputWidth && desktop.outputHeight === press.outputHeight
                            && (rect.height === press.fullHeight
                                || (extra >= 0 && rect.height < press.fullHeight && extra % searchRowStep === 0))
                            && desktop.windowMenuFocused(applicationDirectory)
                            && desktop.launchMenuOpening(applicationDirectory) === openingKey
                            && matchesSearchRow(press.item, 0)
                    }
                    function cancelKeyboard(reason = "cancelled") {
                        fittedPress = null
                        if (keyboardHandle.length) {
                            confirmationStage = reason
                            desktop.cancelLaunchAction(keyboardHandle)
                        }
                        keyboardHandle = ""
                        keyboardKey = 0
                    }
                    function cancelAttempt() {
                        cancelKeyboard()
                        if (pendingAction.length) desktop.cancelLaunchAction(pendingAction)
                        pendingAction = ""
                        for (let i = 0; i < applicationList.count; ++i) {
                            const item = applicationList.itemAtIndex(i)
                            if (item) item.cancelActivation()
                        }
                    }
                    function allowLaunch(item) {
                        if (!item.launchError.length) return true
                        actionError = ""
                        unavailableTarget = item.launchOwnerKey
                        catalogFeedbackSpeech.queue()
                        desktop.directory.refresh()
                        return false
                    }
                    function beginCurrent(key) {
                        if (pendingAction.length) return
                        cancelKeyboard()
                        // After Escape, Qt may still report inputMethodComposing
                        // even though Pinyin has no remaining preedit.
                        if (applicationSearch.activeFocus && applicationSearch.composing) return
                        // Search updates the model immediately. A following Return
                        // can arrive before ListView has applied the row changes.
                        const typedApp = applicationSearch.activeFocus && applicationSearch.length > 0
                            && searchMode === "app" && (!fromPanel || fitAppResults) && !showingActions
                        if (typedApp) {
                            if (switchingCatalogPage || gridMode) return
                            // The grid can still own the layout's entire result area.
                            // Give the list its geometry before asking for its delegate.
                            resultList.parent.ensurePolished()
                            resultList.forceLayout()
                            if (resultList.currentIndex < 0 && resultList.count === 1)
                                resultList.currentIndex = 0
                        }
                        const item = applicationList.currentItem
                        if (!item || !opened || desktop.launchMenuOpening(applicationDirectory) !== openingKey) {
                            confirmationStage = !item ? "no_result" : "opening_changed"
                            return
                        }
                        if (typedApp && !matchesSearchRow(item, resultList.currentIndex)) {
                            confirmationStage = "result_changed"
                            return
                        }
                        if (!allowLaunch(item)) {
                            confirmationStage = "unavailable"
                            return
                        }
                        keyboardKey = key
                        keyboardHandle = desktop.beginCatalogActivation(applicationDirectory,
                            item, item.launchTarget, desktop.captureInput())
                        if (keyboardHandle.length && typedApp && fitAppResults && resultList.count === 1
                                && desktop.windowMenuFocused(applicationDirectory)) {
                            fittedPress = {item, opening: openingKey, query: applicationSearch.text,
                                owner: item.launchOwnerKey, fingerprint: item.launchFingerprint,
                                x: catalogGeometry.x, y: catalogGeometry.y, width: catalogGeometry.width,
                                height: searchHeight, fullHeight: shellWindow.launcherPopupHeight,
                                outputWidth: desktop.outputWidth, outputHeight: desktop.outputHeight}
                        }
                        confirmationStage = keyboardHandle.length ? "pressed" : "press_rejected"
                        actionError = keyboardHandle.length ? "" : failureMessage()
                    }
                    function finishCurrent(key) {
                        if (keyboardKey !== key) return
                        if (fittedPress && !sameFittedPress()) {
                            cancelKeyboard("result_changed")
                            return
                        }
                        fittedPress = null
                        const original = keyboardHandle
                        keyboardHandle = ""
                        keyboardKey = 0
                        finishInputActivation(original, true)
                    }
                    function finishInputActivation(handle, keyboard = false) {
                        if (!handle.length) return
                        const receipt = desktop.captureInput()
                        if (!receipt.length) {
                            // A queued release can arrive after Core revokes its press.
                            desktop.cancelLaunchAction(handle)
                            if (keyboard) {
                                confirmationStage = "release_unavailable"
                                actionError = qsTr("Confirmation expired. Select the result again.")
                            }
                            return
                        }
                        const result = desktop.completeCatalogActivation(handle, receipt, searchMode)
                        if (keyboard) confirmationStage = result.length ? "submitted" : "release_rejected"
                        completeActivation(result)
                    }
                    function completeActivation(result) {
                        if (searchMode === "file" && result.length) {
                            close()
                            return
                        }
                        pendingAction = result
                        actionError = pendingAction.length ? "" : failureMessage()
                    }
                    function failureMessage() {
                        return desktop.directory.fileMode ? "Could not select this file. Try again."
                            : desktop.directory.systemMode ? "Desktop action could not be applied." : "Could not open this application."
                    }
                    function launchFailureMessage(reason) {
                        switch (reason) {
                        case "launch_model_changed":
                        case "This application entry changed; choose it again":
                        case "This application is no longer in the application directory":
                            return qsTr("The application list changed. Choose from the updated results.")
                        default:
                            return reason.startsWith("D-Bus ") || reason.startsWith("This desktop action")
                                || reason.startsWith("Daily launch limit reached.")
                                ? reason : failureMessage()
                        }
                    }
                    function identifyLauncher() {
                        if (!opened) return
                        if (!fromPanel) desktop.identifyDockLauncher(applicationDirectory)
                        else if (topPanel.searchPopup === applicationDirectory)
                            desktop.identifyPanelSearch(applicationDirectory)
                    }
                    function openKey() {
                        if (desktop.beginPopupInput(applicationDirectory, 1, desktop.capturePopupInput(), "")) open()
                    }
                    function openPair(press, release, query) {
                        if (!desktop.beginPopupInput(applicationDirectory, 0, press, release)) return
                        awaitingRow = systemMenu && !theme.highContrast
                        if (query !== undefined) applicationSearch.text = query
                        open()
                    }
                    function openAccessible(query) {
                        if (!desktop.beginPopupAccessible(applicationDirectory)) return
                        if (query !== undefined) applicationSearch.text = query
                        open()
                    }
                    background: Item {
                        PopupBackdrop {
                            appearance: theme
                            desktopMenu: applicationDirectory.systemMenu
                            radius: applicationDirectory.launcherRadius || theme.tokens.radius.panel
                            reflectedEdge: desktopMenu || applicationDirectory.roundedLauncher
                            uniformCenter: applicationDirectory.previewGrid
                            width: applicationDirectory.cascading ? applicationDirectory.columnWidth : parent.width
                            height: applicationDirectory.cascading ? applicationDirectory.mainMenuHeight : parent.height
                        }
                        PopupBackdrop {
                            visible: applicationDirectory.cascading
                            appearance: theme
                            desktopMenu: true
                            x: applicationDirectory.columnWidth
                            y: applicationDirectory.orderTop
                            width: applicationDirectory.columnWidth
                            height: parent.height - y
                        }
                    }
                    onOpened: {
                        if (workspacePage) Qt.callLater(fitWorkspacePage)
                        else startDirectory()
                        if (!barMenu) Qt.callLater(fitLauncher)
                    }
                    function startDirectory() {
                        confirmationStage = "idle"
                        pendingAction = ""
                        actionError = ""
                        openingKey = desktop.launchMenuOpening(applicationDirectory)
                        // Each surface owns its text field, but the directory is shared.
                        desktop.directory.search(filesMenu ? "" : systemMenu ? ">" : applicationSearch.text, systemMenu && !filesMenu, desktopTitleMenu, viewMenu)
                        desktop.directory.popup(true, !fromPanel)
                        if (filesMenu && !desktop.directory.showFilesMenu(goMenu)) {
                            switchingCatalogPage = false
                            close()
                            return
                        }
                        switchingCatalogPage = false
                        desktop.directory.refresh()
                        if (systemMenu) applicationList.focusResult(0, false, true)
                        else {
                            applicationSearch.forceActiveFocus()
                            // Keep Enter on the previous result, but let typing
                            // start a fresh app search. Preserve scoped drafts.
                            if (applicationSearch.length && !applicationSearch.composing
                                    && !desktop.directory.fileMode && !desktop.directory.systemMode && !automationMode)
                                applicationSearch.selectAll()
                        }
                        Qt.callLater(applicationDirectory.identifyLauncher)
                        if (shortPlanLayout) Qt.callLater(planPreview.revealStep)
                        catalogFeedbackSpeech.queue()
                    }
                    onAboutToHide: {
                        awaitingRow = false
                        orderDelay.stop()
                        orderOpen = false
                        if (!workspacePage) stopDirectory()
                        desktop.cancelLaunchMenu(applicationDirectory)
                    }
                    function stopDirectory() {
                        cancelAttempt()
                        catalogPinButton.cancelPin()
                        unavailableTarget = ""
                        catalogFeedbackSpeech.visible = false
                        openingKey = ""
                        desktop.directory.backToApplications()
                        desktop.directory.popup(false, false)
                    }
                    Connections {
                        target: desktop
                        function onNativeFocusChanged() {
                            if (applicationDirectory.fittedPress && !desktop.windowMenuFocused(applicationDirectory))
                                applicationDirectory.cancelKeyboard("focus_changed")
                        }
                        function onSystemActionFinished(actionId, accepted) {
                            if (applicationDirectory.pendingAction !== actionId) return
                            applicationDirectory.pendingAction = ""
                            applicationDirectory.actionError = accepted ? "" :
                                (desktop.directory.systemFeedback || applicationDirectory.failureMessage())
                            if (accepted && applicationDirectory.systemMenu) applicationDirectory.close()
                        }
                        function onLaunchActionFinished(actionId, accepted, reason) {
                            if (applicationDirectory.pendingAction !== actionId) return
                            applicationDirectory.pendingAction = ""
                            applicationDirectory.actionError = accepted ? "" : applicationDirectory.launchFailureMessage(reason)
                            // Desktop closes only the original item/opening after
                            // an exact core action/plan acceptance and commit.
                        }
                    }
                    GridLayout {
                        TapHandler {
                            // The nested Wayland backend reports BTN_BACK as ExtraButton4.
                            acceptedButtons: Qt.BackButton | Qt.ExtraButton4
                            enabled: applicationDirectory.showingActions && !applicationDirectory.pendingAction.length
                            onTapped: applicationDirectory.showApplications()
                        }
                        visible: !applicationDirectory.workspacePage
                        anchors.fill: parent
                        columns: 2
                        columnSpacing: theme.tokens.space.xs
                        rowSpacing: applicationDirectory.compactResultRows ? theme.tokens.space.xxs
                            : applicationDirectory.shortLayout ? theme.tokens.space.xs
                            : applicationDirectory.compactScopes ? theme.tokens.space.sm : theme.tokens.space.lg
                        GridLayout {
                            visible: !applicationDirectory.systemMenu
                            Layout.row: 0
                            Layout.columnSpan: 2
                            Layout.fillWidth: true
                            columns: 2
                            columnSpacing: theme.tokens.space.sm
                            rowSpacing: applicationDirectory.shortLayout ? theme.tokens.space.xs : theme.tokens.space.lg
                            RowLayout {
                                Layout.row: 0
                                Layout.column: 0
                                Layout.fillWidth: true
                                visible: !applicationDirectory.inlineSearch
                                ToolButton {
                                    id: actionBack
                                    Layout.preferredWidth: applicationDirectory.narrowHeading ? 24 : implicitWidth
                                    Layout.preferredHeight: applicationDirectory.shortActions ? 24 : implicitHeight
                                    topPadding: applicationDirectory.shortActions ? theme.tokens.space.xxs : padding
                                    bottomPadding: topPadding
                                    visible: applicationDirectory.showingActions
                                    text: qsTr("Back")
                                    hoverEnabled: true
                                    horizontalPadding: applicationDirectory.narrowHeading ? 4 : 8
                                    contentItem: Row {
                                        spacing: 5
                                        Luma.SubmenuChevron {
                                            rotation: 180
                                            anchors.verticalCenter: parent.verticalCenter
                                            ink: theme.tokens.colors.text
                                        }
                                        Label {
                                            visible: !applicationDirectory.narrowHeading
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: actionBack.text
                                            font: actionBack.font
                                        }
                                    }
                                    background: Rectangle {
                                        radius: 8
                                        color: actionBack.down ? theme.tokens.colors.selection
                                            : actionBack.hovered ? theme.tokens.colors.surface : "transparent"
                                        border.width: actionBack.visualFocus ? 2 : theme.highContrast ? 1 : 0
                                        border.color: actionBack.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                                    }
                                    Accessible.name: qsTr("Back to applications")
                                    ToolTip.visible: applicationDirectory.narrowHeading && hovered
                                    ToolTip.text: Accessible.name
                                    onClicked: applicationDirectory.showApplications()
                                    Keys.onLeftPressed: applicationDirectory.showApplications()
                                    Keys.onTabPressed: applicationList.focusResult(applicationList.currentIndex)
                                    Keys.onBacktabPressed: directoryClose.forceActiveFocus()
                                }
                                Label {
                                    id: directoryHeading
                                    text: applicationDirectory.title
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    elide: Text.ElideRight
                                    wrapMode: applicationDirectory.narrowHeading ? Text.WrapAtWordBoundaryOrAnywhere : Text.NoWrap
                                    maximumLineCount: applicationDirectory.narrowHeading ? 2 : 1
                                    textFormat: Text.PlainText
                                    font.pixelSize: applicationDirectory.shortActions
                                        || (applicationDirectory.narrowHeading && applicationDirectory.showingActions)
                                        ? theme.tokens.font.body : applicationDirectory.narrowHeading
                                        ? theme.tokens.font.subtitle : theme.tokens.font.title
                                    font.bold: true
                                    color: theme.tokens.colors.text
                                    Accessible.role: Accessible.Heading
                                    Accessible.name: text
                                    onTruncatedChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                    onLineCountChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                    onWidthChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                            }
                            ToolButton {
                                id: directoryClose
                                Layout.row: 0
                                Layout.column: 1
                                Layout.preferredHeight: applicationDirectory.inlineSearch || applicationDirectory.shortActions
                                    ? 24 : implicitHeight
                                topPadding: applicationDirectory.inlineSearch || applicationDirectory.shortActions
                                    ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                // Distinguish closing the popup from clearing the inline field.
                                readonly property bool keycap: applicationDirectory.inlineSearch && applicationDirectory.searchTools
                                text: keycap ? qsTr("Esc") : "×"
                                font.pixelSize: keycap ? theme.tokens.font.small : theme.tokens.font.title
                                background: Rectangle {
                                    implicitWidth: directoryClose.keycap ? 38 : 24
                                    implicitHeight: 24
                                    radius: 7
                                    color: directoryClose.down ? theme.tokens.colors.selection
                                        : directoryClose.hovered ? theme.tokens.colors.surface : "transparent"
                                    border.width: directoryClose.visualFocus ? 2 : directoryClose.keycap || theme.highContrast ? 1 : 0
                                    border.color: directoryClose.visualFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                                }
                                Accessible.name: desktop.directory.fileMode ? qsTr("Close file search") : qsTr("Close applications")
                                Accessible.description: "Return to the previous application"
                                onClicked: applicationDirectory.close()
                                Keys.onTabPressed: {
                                    if (applicationDirectory.showingActions) actionBack.forceActiveFocus()
                                    else applicationSearch.forceActiveFocus()
                                }
                                Keys.onBacktabPressed: {
                                    if (newerPlan.visible && newerPlan.enabled) newerPlan.forceActiveFocus()
                                    else if (olderPlan.visible && olderPlan.enabled) olderPlan.forceActiveFocus()
                                    else if (catalogPinButton.visible && catalogPinButton.enabled) catalogPinButton.forceActiveFocus()
                                    else if (catalogActionsButton.visible && catalogActionsButton.enabled) catalogActionsButton.forceActiveFocus()
                                    else if (tryFiles.visible) tryFiles.forceActiveFocus(Qt.BacktabFocusReason)
                                    else applicationList.focusResult(applicationList.currentIndex)
                                }
                            }
                            TextField {
                                id: applicationSearch
                                persistentSelection: applicationDirectory.searchMode === "app"
                                readonly property bool composing: preeditText.length > 0
                                onComposingChanged: {
                                    if (composing && applicationDirectory.keyboardHandle.length)
                                        applicationDirectory.cancelKeyboard("result_changed")
                                }
                                onPreeditTextChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                Layout.row: applicationDirectory.inlineSearch ? 0 : 1
                                Layout.column: 0
                                Layout.columnSpan: applicationDirectory.inlineSearch ? 1 : 2
                                Layout.fillWidth: true
                                visible: !applicationDirectory.showingActions
                                readOnly: applicationDirectory.automationMode && applicationDirectory.automation.status === "running"
                                readonly property bool wide: applicationDirectory.wideSearch
                                readonly property string searchHelp: qsTr("Search apps, > actions, >> plans, ? files, ?? text")
                                placeholderText: !applicationDirectory.searchTools || (!wide && width >= 360) ? searchHelp
                                    : width < 178 ? qsTranslate("Search", "Search") : qsTr("Search applications")
                                Label {
                                    id: scopeHint
                                    readonly property string prefix: applicationSearch.text.trim()
                                    text: prefix.length && prefix.length <= 2
                                        ? scopes.options.find(option => option.prefix === prefix)?.hint ?? "" : ""
                                    visible: text.length > 0 && !applicationSearch.composing
                                        && applicationSearch.cursorPosition === applicationSearch.length
                                        && !applicationSearch.selectedText.length && width > 80
                                    x: applicationSearch.leftPadding + applicationSearch.contentWidth + 6
                                    width: Math.max(0, applicationSearch.width - x - applicationSearch.rightPadding)
                                    anchors.verticalCenter: parent.verticalCenter
                                    font: applicationSearch.font
                                    color: theme.tokens.colors.muted
                                    elide: Text.ElideRight
                                    Accessible.ignored: true
                                }
                                Layout.preferredHeight: wide ? 46 : implicitHeight
                                Binding on leftPadding {
                                    when: applicationDirectory.searchTools
                                    value: !applicationSearch.wide ? 24 : theme.highContrast ? 42 : 36
                                }
                                Binding on rightPadding {
                                    when: applicationDirectory.searchTools
                                    value: clearSearch.visible || viewToggle.visible ? (applicationSearch.wide ? 40 : 26) : 12
                                }
                                ToolButton {
                                    id: viewToggle
                                    visible: applicationDirectory.canBrowse && !applicationSearch.composing
                                    anchors.right: parent.right
                                    anchors.rightMargin: 4
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: 32
                                    height: 32
                                    hoverEnabled: true
                                    focusPolicy: Qt.NoFocus
                                    Accessible.name: applicationDirectory.gridMode ? qsTr("List view") : qsTr("Grid view")
                                    ToolTip.visible: hovered
                                    ToolTip.delay: 600
                                    ToolTip.text: Accessible.name + "  Ctrl+G"
                                    onClicked: applicationDirectory.toggleView()
                                    background: Rectangle {
                                        radius: 9
                                        color: viewToggle.down ? theme.tokens.colors.selection
                                            : viewToggle.hovered ? theme.tokens.colors.surface : "transparent"
                                    }
                                    contentItem: Item {
                                        Grid {
                                            anchors.centerIn: parent
                                            columns: 2
                                            spacing: 3
                                            Repeater {
                                                model: applicationDirectory.gridMode ? 6 : 4
                                                Rectangle {
                                                    required property int index
                                                    width: applicationDirectory.gridMode ? (index % 2 ? 11 : 3) : 7
                                                    height: applicationDirectory.gridMode ? 3 : 7
                                                    radius: 1.5
                                                    color: theme.tokens.colors.text
                                                }
                                            }
                                        }
                                    }
                                }
                                ToolButton {
                                    id: clearSearch
                                    anchors.right: parent.right
                                    anchors.rightMargin: applicationSearch.wide ? 4 : 0
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: applicationSearch.wide ? 32 : 24
                                    height: Math.min(width, applicationSearch.height)
                                    visible: applicationDirectory.searchTools && applicationSearch.length > 0
                                        && !applicationSearch.composing && !applicationSearch.readOnly
                                    focusPolicy: Qt.NoFocus
                                    hoverEnabled: true
                                    Accessible.name: qsTr("Clear search")
                                    ToolTip.visible: hovered && visible
                                    ToolTip.delay: 600
                                    ToolTip.text: Accessible.name
                                    onVisibleChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                    onClicked: {
                                        applicationDirectory.cancelKeyboard()
                                        applicationSearch.clear()
                                        applicationSearch.forceActiveFocus()
                                    }
                                    background: Item {
                                        Rectangle {
                                            anchors.centerIn: parent
                                            width: applicationSearch.wide ? 18 : 14
                                            height: width
                                            radius: width / 2
                                            color: clearSearch.down || clearSearch.hovered
                                                ? theme.tokens.colors.text : theme.tokens.colors.muted
                                            Repeater {
                                                model: [45, -45]
                                                Rectangle {
                                                    required property int modelData
                                                    anchors.centerIn: parent
                                                    rotation: modelData
                                                    width: applicationSearch.wide ? 10 : 8
                                                    height: 2
                                                    radius: 1
                                                    color: theme.tokens.colors.surface
                                                }
                                            }
                                        }
                                    }
                                }
                                Binding on font.pixelSize { when: applicationSearch.wide; value: theme.highContrast ? 19 : 22 }
                                background: Rectangle {
                                    // The inline field replaces the separate heading row.
                                    Accessible.role: Accessible.Heading
                                    Accessible.name: applicationDirectory.title
                                    Accessible.ignored: !applicationDirectory.inlineSearch
                                    implicitHeight: applicationSearch.wide ? 46 : 24
                                    radius: applicationSearch.wide ? 13 : 6
                                    readonly property bool integrated: applicationSearch.wide && !theme.highContrast
                                    readonly property color lensInk: applicationSearch.activeFocus && integrated
                                        ? theme.tokens.colors.focus : theme.tokens.colors.muted
                                    color: integrated ? "transparent" : theme.tokens.colors.surface
                                    border.width: integrated ? 0 : applicationSearch.activeFocus && theme.highContrast ? 2 : 1
                                    border.color: applicationSearch.activeFocus ? theme.tokens.colors.focus : theme.tokens.colors.border
                                    Rectangle {
                                        visible: parent.integrated
                                        y: parent.height + 4
                                        width: applicationDirectory.availableWidth
                                        height: 1
                                        color: theme.tokens.colors.text
                                        opacity: theme.scheme === "dark" ? 0.24 : 0.15
                                    }
                                    Item {
                                        visible: applicationDirectory.searchTools
                                        x: 6
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: applicationSearch.wide ? 22 : 14
                                        height: width
                                        Rectangle {
                                            x: 1; y: 1
                                            width: applicationSearch.wide ? 16 : 10
                                            height: width
                                            radius: width / 2
                                            color: "transparent"
                                            border.width: 2
                                            border.color: parent.parent.lensInk
                                        }
                                        Rectangle {
                                            x: applicationSearch.wide ? 13 : 8
                                            y: applicationSearch.wide ? 16 : 10
                                            width: applicationSearch.wide ? 9 : 6
                                            height: 2
                                            radius: 1
                                            rotation: 45
                                            color: parent.parent.lensInk
                                        }
                                    }
                                }
                                Accessible.name: applicationDirectory.automationMode ? "Edit automation instructions"
                                    : desktop.directory.fileMode ? applicationDirectory.fileSearchName
                                    : desktop.directory.systemMode ? qsTr("Search desktop actions") : qsTr("Search applications")
                                Accessible.description: applicationDirectory.automationMode
                                    ? (applicationDirectory.browsingHistory
                                        ? "Type instructions to review a new plan. Tab to browse saved plans."
                                        : applicationDirectory.shortPlanLayout && planPreview.visible
                                        ? "Edit the instructions to update the preview. Use Page Up and Page Down to scroll the steps."
                                        : "Edit the instructions to update the preview. Clear the instructions after the two greater-than signs to see saved plans.")
                                    : "Type two greater-than signs for automation, one for desktop actions, one question mark for filenames, or two for document text."
                                readonly property bool emptyResults: applicationDirectory.opened && !applicationDirectory.automationMode && !calculation.visible
                                    && !desktop.directory.fileMode && !applicationDirectory.showingActions
                                    && (desktop.directory.systemMode ? desktop.ready : desktop.directory.ready)
                                    && desktop.directory.count === 0
                                property bool settledEmpty: false
                                // Legacy readers can still be echoing earlier keys when
                                // a long burst has already reached the end of the query.
                                Timer {
                                    id: keyEchoBurst
                                    property int edits: 0
                                    interval: 100
                                    onTriggered: edits = 0
                                }
                                onTextEdited: {
                                    keyEchoBurst.edits = Math.min(40, keyEchoBurst.edits + 1)
                                    keyEchoBurst.restart()
                                }
                                Timer {
                                    id: emptySearchDelay
                                    onTriggered: applicationSearch.settledEmpty = true
                                }
                                function updateEmptyFeedback() {
                                    if (!emptyResults) {
                                        emptySearchDelay.stop()
                                        settledEmpty = false
                                    } else if (!settledEmpty) {
                                        // Keep the normal delay for short edits and paste.
                                        // Allow up to 2 s for queued legacy character echo.
                                        emptySearchDelay.interval = desktop.hasAnnouncementListener()
                                            ? 250 : Math.max(1200, keyEchoBurst.edits * 50)
                                        emptySearchDelay.restart()
                                    }
                                }
                                onEmptyResultsChanged: updateEmptyFeedback()
                                selectByMouse: true
                                selectionColor: theme.tokens.colors.accent
                                selectedTextColor: theme.tokens.colors.onAccent
                                onTextChanged: {
                                    if (applicationDirectory.opened) applicationDirectory.identifyLauncher()
                                    applicationDirectory.cancelAttempt()
                                    if (calculation) calculation.reset()
                                    if (fileSettings?.pressHandle.length || fileSettings?.pending.length) fileSettings.invalidate()
                                    applicationDirectory.actionError = ""
                                    if (applicationDirectory.confirmationStage === "layout_changed")
                                        applicationDirectory.confirmationStage = "idle"
                                    applicationDirectory.unavailableTarget = ""
                                    desktop.directory.search(text)
                                    if (applicationDirectory.shortPlanLayout && planPreview.visible)
                                        planPreview.contentItem.contentY = 0
                                    applicationList.currentIndex = applicationList.count > 0 ? 0 : -1
                                    updateEmptyFeedback()
                                    if (desktop.directory.fileMode) applicationDirectory.scheduleFileNotice()
                                }
                                onActiveFocusChanged: {
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                    if (activeFocus && applicationDirectory.opened)
                                        Qt.callLater(applicationDirectory.identifyLauncher)
                                    else if (!activeFocus) {
                                        applicationDirectory.unavailableTarget = ""
                                        applicationDirectory.cancelKeyboard("focus_changed")
                                    }
                                }
                                Keys.priority: Keys.BeforeItem
                                Keys.onPressed: event => {
                                    if (scopes.handleShortcut(event)) return
                                    if (!composing && event.key === Qt.Key_C && (event.modifiers === Qt.MetaModifier
                                            || event.modifiers === Qt.ControlModifier) && (selectedText.length || calculation.visible)) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) {
                                            if (selectedText.length) copy()
                                            else calculation.copyResult(text)
                                        }
                                        return
                                    }
                                    if (event.key === Qt.Key_Space && event.modifiers === Qt.MetaModifier
                                            && !inputMethodComposing) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) applicationDirectory.close()
                                        return
                                    }
                                    if (viewToggle.visible && event.modifiers === Qt.ControlModifier && event.key === Qt.Key_G) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) applicationDirectory.toggleView()
                                    } else if (scopes.visible && scopes.enabled
                                            && event.modifiers === Qt.ControlModifier
                                            && event.key >= Qt.Key_1 && event.key <= Qt.Key_4) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) scopes.selectCategory(event.key - Qt.Key_1)
                                    } else if (applicationDirectory.shortPlanLayout && planPreview.visible
                                            && (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown)) {
                                        event.accepted = true
                                        planPreview.scrollPage(event.key === Qt.Key_PageUp ? -1 : 1)
                                    } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat && !applicationDirectory.keyboardHandle.length)
                                            applicationDirectory.beginCurrent(event.key)
                                    } else Luma.TextCommands.handle(applicationSearch, event)
                                }
                                Keys.onReleased: event => {
                                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) applicationDirectory.finishCurrent(event.key)
                                    } else event.accepted = false
                                }
                                Keys.onDownPressed: applicationList.focusResult(0)
                                Keys.onTabPressed: applicationDirectory.focusAfterSearch()
                                Keys.onBacktabPressed: directoryClose.forceActiveFocus()
                            }
                        }
                        ScrollView {
                            id: planPreview
                            visible: applicationDirectory.automationMode && applicationDirectory.automation.steps.length > 0
                            Layout.row: 1
                            Layout.columnSpan: 2
                            Layout.fillWidth: true
                            Layout.fillHeight: applicationDirectory.shortPlanLayout
                            Layout.minimumHeight: applicationDirectory.shortPlanLayout ? 0 : -1
                            Layout.preferredHeight: visible ? Math.min(125, planRows.implicitHeight) : 0
                            contentWidth: availableWidth
                            clip: true
                            readonly property int appliedSteps: applicationDirectory.automation.applied || 0
                            readonly property string planStatus: applicationDirectory.automation.status
                            onAppliedStepsChanged: Qt.callLater(revealStep)
                            onPlanStatusChanged: Qt.callLater(revealStep)
                            onHeightChanged: if (applicationDirectory.shortPlanLayout) Qt.callLater(revealStep)
                            function scrollPage(direction) {
                                const view = contentItem
                                view.contentY = Math.min(Math.max(0, view.contentHeight - view.height),
                                    Math.max(0, view.contentY + direction * view.height))
                            }
                            function revealStep() {
                                if (!applicationDirectory.shortPlanLayout || !visible
                                        || planStatus === "draft" || planStatus === "history") return
                                const terminal = planStatus === "canceled" || planStatus === "completed"
                                const index = terminal ? Math.max(0, appliedSteps - 1) : appliedSteps
                                const item = planSteps.itemAt(index)
                                if (!item) return
                                const view = contentItem
                                if (terminal || item.y < view.contentY)
                                    view.contentY = Math.max(0, Math.min(item.y, view.contentHeight - view.height))
                                else if (item.y + item.height > view.contentY + view.height)
                                    view.contentY = item.y + item.height - view.height
                            }
                            function snapshot(surface) {
                                const view = contentItem
                                const steps = []
                                for (let i = 0; i < planSteps.count; ++i) {
                                    const item = planSteps.itemAt(i)
                                    if (item && item.y >= view.contentY && item.y + item.height <= view.contentY + view.height)
                                        steps.push(i)
                                }
                                return {geometry: shellWindow.buttonGeometry(planPreview, true, surface), visible_steps: steps}
                            }
                            Connections {
                                target: planPreview.contentItem
                                function onContentYChanged() {
                                    if (applicationDirectory.opened && planPreview.visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                            }
                            Column {
                                id: planRows
                                width: parent.width
                                spacing: applicationDirectory.shortPlanLayout ? 0 : theme.tokens.space.xxs
                                Repeater {
                                    id: planSteps
                                    model: applicationDirectory.automationMode ? applicationDirectory.automation.steps : []
                                    Label {
                                        required property int index
                                        required property var modelData
                                        width: planRows.width
                                        padding: applicationDirectory.shortPlanLayout ? theme.tokens.space.hairline : theme.tokens.space.xxs
                                        text: (index + 1) + ". " + modelData.name + " · " + modelData.status
                                        textFormat: Text.PlainText
                                        elide: Text.ElideRight
                                        color: theme.tokens.colors.text
                                    }
                                }
                            }
                        }
                        RowLayout {
                            id: planControls
                            visible: applicationDirectory.automationMode
                                && (applicationDirectory.automation.status === "draft" || applicationDirectory.automation.status === "ready"
                                    || (applicationDirectory.browsingHistory && applicationDirectory.automation.historyCount > 1))
                            Layout.row: applicationDirectory.shortPlanLayout ? 5 : 2
                            Layout.column: applicationDirectory.shortPlanLayout ? 1 : 0
                            Layout.columnSpan: applicationDirectory.shortPlanLayout ? 1 : 2
                            Layout.fillWidth: !applicationDirectory.shortPlanLayout
                            Layout.alignment: applicationDirectory.shortPlanLayout ? Qt.AlignRight | Qt.AlignVCenter : Qt.AlignLeft
                            onYChanged: if (applicationDirectory.opened && visible) Qt.callLater(shellWindow.recordSwitcherUi)
                            Luma.ActionButton {
                                id: reviewPlan
                                appearance: theme
                                primary: true
                                visible: applicationDirectory.automation.status === "draft"
                                enabled: desktop.ready && applicationDirectory.automation.canReview
                                text: "Review plan"
                                Layout.preferredHeight: applicationDirectory.shortPlanLayout ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortPlanLayout ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                onActiveFocusChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onClicked: {
                                    applicationDirectory.cancelAttempt()
                                    desktop.directory.reviewAutomation()
                                    applicationSearch.forceActiveFocus()
                                }
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                            }
                            Luma.ActionButton {
                                id: cancelPlan
                                appearance: theme
                                visible: applicationDirectory.automation.status === "ready"
                                text: applicationDirectory.shortPlanLayout ? "Cancel remaining" : "Cancel remaining steps"
                                Accessible.name: "Cancel remaining steps"
                                Layout.preferredHeight: applicationDirectory.shortPlanLayout ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortPlanLayout ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                onClicked: {
                                    applicationDirectory.cancelAttempt()
                                    desktop.directory.cancelAutomation()
                                    applicationSearch.forceActiveFocus()
                                }
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: applicationList.focusResult(applicationList.currentIndex)
                            }
                            Luma.ActionButton {
                                id: olderPlan
                                appearance: theme
                                visible: applicationDirectory.browsingHistory && applicationDirectory.automation.historyCount > 1
                                enabled: visible && applicationDirectory.automation.historyIndex + 1 < applicationDirectory.automation.historyCount
                                text: applicationDirectory.shortPlanLayout ? "‹" : qsTr("Older plan")
                                Accessible.name: qsTr("Older plan")
                                Layout.preferredHeight: applicationDirectory.shortPlanLayout ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortPlanLayout ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                onActiveFocusChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onClicked: applicationDirectory.browseHistory(1, olderPlan)
                                Keys.onTabPressed: {
                                    if (newerPlan.enabled) newerPlan.forceActiveFocus()
                                    else directoryClose.forceActiveFocus()
                                }
                                Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                            }
                            Luma.ActionButton {
                                id: newerPlan
                                appearance: theme
                                visible: olderPlan.visible
                                enabled: visible && applicationDirectory.automation.historyIndex > 0
                                text: applicationDirectory.shortPlanLayout ? "›" : qsTr("Newer plan")
                                Accessible.name: qsTr("Newer plan")
                                Layout.preferredHeight: applicationDirectory.shortPlanLayout ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortPlanLayout ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                onActiveFocusChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onClicked: applicationDirectory.browseHistory(-1, newerPlan)
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: {
                                    if (olderPlan.enabled) olderPlan.forceActiveFocus()
                                    else applicationSearch.forceActiveFocus()
                                }
                            }
                        }
                        GridView {
                            id: appGrid
                            // Keep icon and label rasters reusable during elastic edge motion.
                            pixelAligned: true
                            Luma.PixelScroll { id: gridScroll; view: appGrid; reduceMotion: theme.reduceMotion }
                            // Short pauses between wheel bursts can end the Wayland
                            // gesture while the pointer is still over a moving tile.
                            Timer { id: gridHoverDelay; interval: 230 }
                            onContentYChanged: if (visible && applicationDirectory.opened) {
                                resultScrollSettled.restart()
                                if (gridScroll.active) gridHoverDelay.restart()
                            }
                            // The actions list replaces the catalog while the
                            // grid has no model. Drop its pooled delegates at
                            // that boundary so old launch targets cannot return.
                            reuseItems: visible
                            Layout.row: 3
                            Layout.columnSpan: 2
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            visible: applicationDirectory.gridMode
                            clip: true
                            readonly property int columns: Math.max(3, Math.floor(width / 106))
                            cellWidth: Math.floor(width / columns)
                            readonly property int tileGap: 4
                            // Share the trailing gap and any spare pixels between both edges.
                            readonly property int tileInset: Math.floor((width - columns * cellWidth + tileGap) / 2)
                            cellHeight: Math.max(94, Math.floor(height / Math.max(1, Math.floor(height / 96))))
                            model: visible ? desktop.directory.model : null
                            delegate: resultList.delegate
                            keyNavigationEnabled: false
                            Accessible.role: Accessible.List
                            Accessible.name: qsTr("Applications")
                            ScrollBar.vertical: ScrollBar {}
                            onCurrentItemChanged: {
                                if (activeFocus && currentItem) currentItem.forceActiveFocus()
                                if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                            }
                            function revealFocusedResult() {
                                if (currentIndex >= 0) positionViewAtIndex(currentIndex, GridView.Contain)
                            }
                            function focusResult(index) {
                                if (!count) return applicationSearch.forceActiveFocus()
                                applicationDirectory.cancelAttempt()
                                currentIndex = Math.max(0, Math.min(index, count - 1))
                                revealFocusedResult()
                                forceActiveFocus()
                                if (currentItem) currentItem.forceActiveFocus()
                            }
                            function moveRows(rows) {
                                // Clamp within this column, including a partial last row.
                                const column = currentIndex % columns
                                const lastRow = Math.floor((count - 1 - column) / columns)
                                const row = Math.floor(currentIndex / columns)
                                const next = Math.max(0, Math.min(row + rows, lastRow))
                                focusResult(next * columns + column)
                            }
                            function previousResult() {
                                if (currentIndex < columns) applicationSearch.forceActiveFocus()
                                else moveRows(-1)
                            }
                            Keys.onPressed: event => {
                                if (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown) {
                                    const rows = Math.max(1, Math.floor(height / cellHeight))
                                    moveRows(event.key === Qt.Key_PageUp ? -rows : rows)
                                    event.accepted = true
                                } else event.accepted = false
                            }
                        }
                        ListView {
                            id: resultList
                            // Offscreen delegates queued during filtering can outlive
                            // their rows. Keep normal prefetch for browsing and scrolling.
                            Binding on cacheBuffer {
                                when: !applicationDirectory.fromPanel && applicationDirectory.searchMode === "app"
                                    && !applicationDirectory.showingActions && applicationSearch.length > 0
                                    && !listScroll.scrolling && !resultList.moving
                                value: 0
                            }
                            Luma.PixelScroll {
                                id: listScroll
                                view: resultList
                                enabled: resultList.visible && resultList.interactive && !applicationDirectory.barMenu
                                    && bottom > resultList.originY
                                reduceMotion: theme.reduceMotion
                            }
                            Timer {
                                id: resultScrollSettled
                                interval: 150
                                onTriggered: if (applicationDirectory.opened) shellWindow.recordSwitcherUi()
                            }
                            onContentYChanged: if (visible && applicationDirectory.opened) resultScrollSettled.restart()
                            // Keep both columns in one native grab and one activation model.
                            interactive: applicationDirectory.orderStart < 0
                            highlightFollowsCurrentItem: interactive
                            displayMarginEnd: interactive ? 0 : count * applicationDirectory.menuRowHeight
                            readonly property int appRowHeight: {
                                const minimum = applicationDirectory.compactScopes && !theme.highContrast ? 48 : 54
                                const stride = Math.max(1, Math.floor((height + spacing) / (minimum + spacing)))
                                return Math.max(minimum, Math.floor((height + spacing) / stride) - spacing)
                            }
                            visible: !applicationDirectory.gridMode && (!applicationDirectory.shortPlanLayout || count > 0)
                            Layout.row: 3
                            Layout.columnSpan: 2
                            Layout.fillWidth: true
                            Layout.fillHeight: !applicationDirectory.shortPlanLayout
                            Layout.preferredHeight: applicationDirectory.shortPlanLayout ? contentHeight : -1
                            model: applicationDirectory.switchingCatalogPage || applicationDirectory.gridMode ? null : desktop.directory.model
                            clip: true
                            spacing: applicationDirectory.systemMenu ? 0 : theme.tokens.space.xs
                            currentIndex: -1
                            onCurrentIndexChanged: {
                                applicationDirectory.unavailableTarget = ""
                                if (applicationDirectory.confirmationStage === "layout_changed")
                                    applicationDirectory.confirmationStage = "idle"
                            }
                            onCountChanged: {
                                if (applicationDirectory.fittedPress && count !== 1)
                                    applicationDirectory.cancelKeyboard("result_changed")
                                // Header changes explicitly focus the first result
                                // once the entire menu has been published.
                                if (applicationDirectory.systemMenu) return
                                if (count === 0) {
                                    const returnToSearch = activeFocus && desktop.directory.fileMode && applicationDirectory.opened
                                    currentIndex = -1
                                    if (returnToSearch) applicationSearch.forceActiveFocus()
                                }
                                else if (currentIndex < 0) currentIndex = 0
                            }
                            keyNavigationEnabled: false
                            Accessible.role: Accessible.List
                            Accessible.name: applicationDirectory.desktopTitleMenu ? qsTr("Desktop menu")
                                : applicationDirectory.viewMenu ? qsTranslate("TopPanel", "View")
                                : applicationDirectory.goMenu ? qsTr("Go") : applicationDirectory.filesMenu ? qsTr("File")
                                : applicationDirectory.systemMenu ? qsTr("Desktop Actions")
                                : desktop.directory.contentSearch ? "Document text results"
                                : desktop.directory.fileMode ? "Filename results"
                                : applicationDirectory.showingActions
                                ? (desktop.directory.actionAppName ? qsTr("Actions for %1").arg(desktop.directory.actionAppName)
                                    : qsTr("Application actions")) : "Application results"
                            Accessible.description: desktop.directory.fileMode ? applicationDirectory.fileNotice : catalogStatus.text
                            ScrollBar.vertical: ScrollBar { policy: resultList.interactive ? ScrollBar.AsNeeded : ScrollBar.AlwaysOff }
                            onHeightChanged: Qt.callLater(revealFocusedResult)
                            function revealFocusedResult() {
                                if (!activeFocus || !currentItem || !applicationDirectory.opened) return
                                forceLayout()
                                if (interactive) positionViewAtIndex(currentIndex, ListView.Contain)
                                else contentY = originY
                                Qt.callLater(shellWindow.recordSwitcherUi)
                            }
                            property string menuPrefix: ""
                            Timer {
                                id: prefixTimeout
                                interval: 850
                                onTriggered: resultList.menuPrefix = ""
                            }
                            Connections {
                                target: applicationDirectory
                                function onOpenedChanged() { resultList.menuPrefix = "" }
                            }
                            function selectByName(event) {
                                if (!applicationDirectory.systemMenu || !event.text.trim()
                                    || (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)))
                                    return false
                                const key = event.text.toLocaleLowerCase()
                                const prefix = menuPrefix + key
                                // Refine the current match first. Repeating an initial cycles its matches.
                                for (const query of menuPrefix ? [prefix, key] : [key]) {
                                    const start = currentIndex + (query === key ? 1 : 0)
                                    for (let i = 0; i < count; ++i) {
                                        const index = (start + i) % count
                                        const row = itemAtIndex(index)
                                        if (!row?.enabled || row.orderChoice !== applicationDirectory.cascading
                                                || !row.displayName.toLocaleLowerCase().startsWith(query)) continue
                                        focusResult(index)
                                        menuPrefix = query
                                        prefixTimeout.restart()
                                        return true
                                    }
                                }
                                return false
                            }
                            function focusResult(index, wrapForward = false, initializing = false) {
                                if (!initializing) applicationDirectory.awaitingRow = false
                                orderCrossing.stop()
                                menuPrefix = ""
                                applicationDirectory.cancelAttempt()
                                if (count === 0) {
                                    if (catalogPinButton.visible && catalogPinButton.enabled) catalogPinButton.forceActiveFocus()
                                    else if (applicationDirectory.showingActions) actionBack.forceActiveFocus()
                                    else applicationSearch.forceActiveFocus()
                                    return
                                }
                                const first = applicationDirectory.cascading ? applicationDirectory.orderStart : 0
                                const last = applicationDirectory.cascading ? count - 1 : applicationDirectory.mainCount - 1
                                let next = Math.max(first, Math.min(index, last))
                                if (applicationDirectory.orderStart >= 0 && wrapForward && (index > last || index < first)) next = first
                                if (applicationDirectory.filesMenu && itemAtIndex(next)?.enabled === false) {
                                    // End and Up from the first row land on the last available action.
                                    if (wrapForward) next = 0
                                    else while (next > 0 && itemAtIndex(next)?.enabled === false) --next
                                }
                                currentIndex = next
                                if (interactive) positionViewAtIndex(currentIndex, ListView.Contain)
                                else contentY = originY
                                forceActiveFocus()
                                if (currentItem) currentItem.forceActiveFocus()
                                applicationDirectory.identifyLauncher()
                                if (applicationDirectory.compactLayout) Qt.callLater(revealFocusedResult)
                            }
                            onCurrentItemChanged: {
                                if (applicationDirectory.fittedPress && currentItem !== applicationDirectory.fittedPress.item)
                                    applicationDirectory.cancelKeyboard("result_changed")
                                if (activeFocus && currentItem && applicationDirectory.visible)
                                    currentItem.forceActiveFocus()
                                if (applicationDirectory.showingActions)
                                    applicationDirectory.actionError = ""
                                if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                            }
                            function previousResult() {
                                if (applicationDirectory.cascading && currentIndex <= applicationDirectory.orderStart) return focusResult(count - 1)
                                if (applicationDirectory.systemMenu && currentIndex <= 0) return focusResult(count - 1)
                                if (currentIndex <= 0) {
                                    if (applicationDirectory.showingActions) actionBack.forceActiveFocus()
                                    else applicationSearch.forceActiveFocus()
                                }
                                else focusResult(currentIndex - 1)
                            }
                            function nextResult(wrap = false) {
                                const next = applicationDirectory.awaitingRow ? 0 : currentIndex + 1
                                focusResult(wrap && next >= count ? 0 : next, wrap)
                            }
                            Keys.onDownPressed: nextResult()
                            Keys.onUpPressed: previousResult()
                            Keys.priority: Keys.BeforeItem
                            Keys.onPressed: event => {
                                if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                    focusResult(event.key === Qt.Key_Home ? 0 : count - 1)
                                    event.accepted = true
                                } else if (currentItem && (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown)
                                        && !(event.modifiers & (Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) {
                                    const direction = event.key === Qt.Key_PageUp ? -1 : 1
                                    const rowsPerPage = Math.max(1, Math.floor((height + spacing) / (currentItem.height + spacing)))
                                    focusResult(currentIndex + direction * rowsPerPage)
                                    event.accepted = true
                                } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                                    event.accepted = true
                                    if (!event.isAutoRepeat && !applicationDirectory.keyboardHandle.length)
                                        applicationDirectory.beginCurrent(event.key)
                                } else event.accepted = false
                            }
                            Keys.onReleased: event => {
                                if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                                    event.accepted = true
                                    if (!event.isAutoRepeat) applicationDirectory.finishCurrent(event.key)
                                } else event.accepted = false
                            }
                            Keys.onTabPressed: {
                                if (applicationDirectory.systemMenu) return resultList.nextResult(true)
                                if (cancelPlan.visible) cancelPlan.forceActiveFocus()
                                else if (catalogPinButton.visible && catalogPinButton.enabled) catalogPinButton.forceActiveFocus()
                                else directoryClose.forceActiveFocus()
                            }
                            Keys.onBacktabPressed: {
                                if (applicationDirectory.systemMenu) return applicationList.previousResult()
                                if (applicationDirectory.showingActions) actionBack.forceActiveFocus()
                                else applicationSearch.forceActiveFocus()
                            }
                            delegate: ItemDelegate {
                                id: applicationResult
                                // Qt may keep removed rows in the content item
                                // during a page switch. They no longer own an action.
                                readonly property bool orderParent: launchTarget === "submenu:order"
                                readonly property bool orderChoice: systemAction.startsWith("system:desktop_order.")
                                visible: index >= 0 && (!orderChoice || applicationDirectory.cascading)
                                required property var catalogInfo
                                required property int index
                                readonly property string launchError: catalogInfo.launch_blocked ? catalogInfo.detail : ""
                                readonly property string actionText: launchError.length ? qsTr("Unavailable")
                                    : fileResult.length ? qsTr("Open…")
                                    : systemAction.length ? (applicationDirectory.automationMode ? qsTr("Run step") : qsTr("Run"))
                                    : catalogInfo.state === "failed" ? qsTr("Retry")
                                    : catalogInfo.state === "running" ? qsTr("Show")
                                    : catalogInfo.state === "starting" ? qsTr("Starting…")
                                    : catalogInfo.state === "running_no_window" ? qsTr("Running") : launchDesktopAction ? qsTr("Run") : qsTr("Open")
                                readonly property string artwork: catalogInfo.artwork || ""
                                readonly property string appSummary: {
                                    switch (artwork) {
                                    case "Files": return qsTr("Browse files and folders")
                                    case "Notes": return qsTr("Write and edit notes")
                                    case "Terminal": return qsTr("Run shell commands")
                                    case "Settings": return qsTr("Customize your desktop")
                                    default: return catalogInfo.desktop_id
                                    }
                                }
                                readonly property string detailText: catalogInfo.state === "running" && catalogInfo.detail === "Running"
                                    ? qsTr("Running") : catalogInfo.state === "starting" && catalogInfo.detail === "Starting…"
                                    ? qsTr("Starting…") : catalogInfo.detail || (launchDesktopAction || systemAction
                                    ? "" : catalogInfo.duplicate_name ? catalogInfo.desktop_id : catalogInfo.comment || appSummary)
                                readonly property string menuShortcut: {
                                    if (!applicationDirectory.systemMenu) return ""
                                    switch (systemAction) {
                                    case "system:desktop.show":
                                    case "system:desktop.restore": return desktop.shortcutLabels.show_desktop
                                    case "system:session.lock": return desktop.shortcutLabels.lock_session
                                    default: return ""
                                    }
                                }
                                readonly property string actionDescription: actionText + ". " + detailText
                                readonly property string launchErrorMessage: catalogInfo.name + ". " + actionDescription
                                readonly property bool actionOnDetailLine: !applicationDirectory.systemMenu && applicationDirectory.width < 240
                                    && !applicationDirectory.veryShortLayout
                                readonly property bool tile: GridView.view === appGrid
                                // Keep the hover fill and optional action label in sync.
                                // Showing the label changes the space available for the title.
                                readonly property bool showHover: hovered && (tile
                                    ? !gridScroll.scrolling && !appGrid.moving && !gridHoverDelay.running
                                    : !applicationDirectory.wideSearch || (!listScroll.scrolling && !resultList.moving))
                                readonly property bool currentResult: tile ? GridView.isCurrentItem : ListView.isCurrentItem
                                width: tile ? appGrid.cellWidth - appGrid.tileGap : applicationDirectory.cascading
                                    ? applicationDirectory.columnWidth - 12 : resultList.width
                                transform: Translate {
                                    x: applicationResult.tile ? appGrid.tileInset
                                        : applicationResult.orderChoice ? applicationDirectory.columnWidth : 0
                                    y: applicationResult.orderChoice ? applicationDirectory.orderTop
                                        - applicationDirectory.mainCount * applicationDirectory.menuRowHeight
                                        - applicationDirectory.sectionStarts.length * applicationDirectory.separatorHeight : 0
                                }
                                readonly property int sectionGap: applicationDirectory.sectionStarts.indexOf(index) >= 0
                                    ? applicationDirectory.separatorHeight : 0
                                // Draw in the existing list spacing so grouping never changes
                                // pointer targets or the number of complete results on screen.
                                Rectangle {
                                    visible: !applicationResult.tile && applicationDirectory.wideSearch
                                        && applicationResult.catalogInfo.after_pins === true
                                    x: 10
                                    width: Math.max(0, parent.width - 2 * x)
                                    y: -Math.ceil(resultList.spacing / 2)
                                    height: 1
                                    color: shellWindow.menuDivider
                                    Accessible.ignored: true
                                }
                                topInset: sectionGap
                                containmentMask: sectionGap ? background : null
                                Rectangle {
                                    visible: applicationResult.sectionGap > 0
                                    x: 8
                                    y: 4
                                    width: Math.max(0, parent.width - 16)
                                    height: 1
                                    color: shellWindow.menuDivider
                                    Accessible.ignored: true
                                }
                                height: tile ? appGrid.cellHeight - appGrid.tileGap : applicationDirectory.systemMenu ? applicationDirectory.menuRowHeight + sectionGap : applicationDirectory.compactResultRows ? implicitHeight
                                    : applicationDirectory.compactLayout ? Math.max(62, implicitHeight)
                                    : applicationDirectory.wideSearch && applicationDirectory.searchMode === "app"
                                    ? applicationList.appRowHeight : 62
                                bottomPadding: tile ? 3 : applicationDirectory.shortFileResults ? theme.tokens.space.hairline
                                    : applicationDirectory.compactResultRows ? theme.tokens.space.xxs : padding
                                // Offset the empty second caption line without staggering icons
                                // or taking space from two-line labels in short cells.
                                readonly property int tileOffset: tile ? Math.min(3, Math.max(0, Math.floor((height - 94) / 2))) : 0
                                topPadding: bottomPadding + sectionGap + 2 * tileOffset
                                readonly property bool trashReview: applicationDirectory.filesMenu
                                    && launchDesktopAction === "ReviewEmptyTrash"
                                enabled: index >= 0 && (systemAction.length ? desktop.ready : desktop.directory.ready
                                    && (!trashReview || (trashButton.hasItems && !desktop.dockTrash.busy)))
                                focus: currentResult
                                highlighted: activeFocus || (applicationSearch.activeFocus && currentResult
                                    && applicationDirectory.searchTools
                                    && (applicationDirectory.wideSearch || (applicationSearch.length && !applicationSearch.composing))
                                    && (applicationDirectory.fromPanel || !desktop.directory.fileMode))
                                Accessible.checkable: systemAction.startsWith("system:desktop_order.")
                                Accessible.checked: systemAction === "system:desktop_order." + theme.desktopItemOrder
                                Accessible.role: applicationDirectory.systemMenu ? Accessible.MenuItem : Accessible.ListItem
                                readonly property string displayName: applicationDirectory.goMenu && launchDesktopAction === "NewWindow"
                                    ? qsTranslate("DesktopCommand", "Home") : applicationDirectory.goMenu && launchDesktopAction === "OpenTrash"
                                    ? qsTranslate("DesktopCommand", "Trash") : applicationDirectory.systemMenu
                                    ? qsTranslate("DesktopCommand", catalogInfo.name) : catalogInfo.name
                                Accessible.name: fileResult && detailText ? displayName + ", in " + detailText : displayName
                                Accessible.description: fileResult ? "Open With" : actionDescription + (menuShortcut ? " " + menuShortcut : "")
                                Accessible.focusable: enabled
                                Accessible.focused: activeFocus
                                Accessible.selectable: true
                                Accessible.selected: currentResult
                                readonly property string launchTarget: catalogInfo.desktop_id
                                function titleSnapshot() {
                                    return {lines: resultTitle.lineCount, truncated: resultTitle.truncated, shortcut: menuShortcut,
                                        shortcut_text: menuShortcut ? resultAction.text : "",
                                        shows_identifier: resultDetail.visible && resultDetail.text === launchTarget,
                                        geometry: shellWindow.buttonGeometry(resultTitle, applicationDirectory.opened),
                                        detail: shellWindow.buttonGeometry(resultDetail, applicationDirectory.opened),
                                        action: shellWindow.buttonGeometry(resultAction, applicationDirectory.opened)}
                                }
                                readonly property string fileResult: catalogInfo.file_result || ""
                                readonly property string systemAction: catalogInfo.system_action || ""
                                readonly property string launchDesktopAction: catalogInfo.desktop_action || ""
                                readonly property bool hasActions: Boolean(catalogInfo.can_pin || (catalogInfo.actions && catalogInfo.actions.length))
                                readonly property bool offersContextActions: hasActions && applicationDirectory.searchMode === "app"
                                    && !applicationDirectory.systemMenu && !applicationDirectory.showingActions
                                    && !applicationDirectory.pendingAction.length
                                TapHandler {
                                    enabled: applicationResult.offersContextActions
                                    acceptedButtons: Qt.RightButton
                                    property string pressedTarget
                                    onPressedChanged: if (pressed) pressedTarget = applicationResult.launchOwnerKey
                                    onTapped: {
                                        if (pressedTarget !== applicationResult.launchOwnerKey || applicationResult.index < 0) return
                                        applicationList.focusResult(applicationResult.index)
                                        if (applicationList.currentItem === applicationResult) applicationDirectory.showActions()
                                    }
                                }
                                readonly property string launchFingerprint: catalogInfo.entry_fingerprint || ""
                                readonly property string launchOwnerKey: "catalog:" + catalogInfo.id + ":" + launchTarget
                                property string activationHandle: ""
                                property int activationKey: 0
                                function cancelActivation() {
                                    if (activationHandle.length) desktop.cancelLaunchAction(activationHandle)
                                    activationHandle = ""
                                    activationKey = 0
                                }
                                function invalidate(entryChanged) {
                                    cancelActivation()
                                    desktop.invalidateLaunchItem(applicationResult, entryChanged === true)
                                }
                                function beginActivation(key) {
                                    orderCrossing.stop()
                                    applicationDirectory.awaitingRow = false
                                    if (orderParent) return applicationDirectory.openOrder()
                                    if (!enabled || !applicationDirectory.opened || applicationDirectory.pendingAction.length) return
                                    cancelActivation()
                                    if (!applicationDirectory.allowLaunch(applicationResult)) return
                                    applicationDirectory.confirmationStage = "idle"
                                    activationKey = key
                                    activationHandle = desktop.beginCatalogActivation(applicationDirectory,
                                        applicationResult, launchTarget, desktop.captureInput())
                                    applicationDirectory.actionError = activationHandle.length ? "" : applicationDirectory.failureMessage()
                                }
                                function finishActivation() {
                                    const original = activationHandle
                                    activationHandle = ""
                                    activationKey = 0
                                    applicationDirectory.finishInputActivation(original)
                                }
                                Accessible.onPressAction: {
                                    if (orderParent) return applicationDirectory.openOrder()
                                    cancelActivation()
                                    if (!enabled || !applicationDirectory.opened || applicationDirectory.pendingAction.length) return
                                    applicationList.currentIndex = index
                                    forceActiveFocus(Qt.OtherFocusReason)
                                    if (!applicationDirectory.allowLaunch(applicationResult)) return
                                    applicationDirectory.completeActivation(desktop.catalogAccessible(applicationDirectory,
                                        applicationResult, launchTarget))
                                }
                                onPressed: {
                                    applicationDirectory.awaitingRow = false
                                    applicationList.currentIndex = index
                                    forceActiveFocus(Qt.MouseFocusReason)
                                    if (!orderParent) beginActivation(0)
                                }
                                onClicked: orderParent ? applicationDirectory.openOrder() : finishActivation()
                                onCanceled: cancelActivation()
                                onActiveFocusChanged: {
                                    if (activeFocus) applicationList.currentIndex = index
                                    else invalidate()
                                }
                                // The first layout after switching views can change the cell
                                // height without another frame on the Dock parent window.
                                onYChanged: if (currentResult && applicationDirectory.opened)
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                onHeightChanged: {
                                    if (activeFocus && applicationDirectory.compactLayout)
                                        Qt.callLater(applicationList.revealFocusedResult)
                                    if (currentResult && applicationDirectory.opened)
                                        Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                onLaunchTargetChanged: invalidate(true)
                                onLaunchFingerprintChanged: invalidate(true)
                                onLaunchOwnerKeyChanged: invalidate(true)
                                onVisibleChanged: if (!visible) invalidate()
                                onEnabledChanged: {
                                    if (enabled) return
                                    invalidate()
                                    if (index >= 0 && trashReview && applicationDirectory.opened && applicationList.currentItem === applicationResult)
                                        applicationList.focusResult(index - 1)
                                }
                                GridView.onPooled: invalidate(true)
                                Component.onDestruction: invalidate()
                                Keys.priority: Keys.BeforeItem
                                Keys.onDownPressed: tile ? appGrid.moveRows(1) : resultList.nextResult()
                                Keys.onUpPressed: applicationList.previousResult()
                                Keys.onRightPressed: {
                                    if (tile) return appGrid.focusResult(index + 1)
                                    if (orderParent) return applicationDirectory.openOrder()
                                    if (applicationDirectory.systemMenu) topPanel.stepCatalogHeader(applicationDirectory, 1)
                                    else if (hasActions) applicationDirectory.showActions()
                                }
                                Keys.onLeftPressed: {
                                    if (tile) return appGrid.focusResult(index - 1)
                                    if (orderChoice) return applicationDirectory.closeOrder()
                                    if (applicationDirectory.systemMenu) topPanel.stepCatalogHeader(applicationDirectory, -1)
                                    else if (applicationDirectory.showingActions) applicationDirectory.showApplications()
                                }
                                Keys.onPressed: event => {
                                    if (scopes.handleShortcut(event)) return
                                    if (offersContextActions && (event.key === Qt.Key_Menu ||
                                            (event.key === Qt.Key_F10 && event.modifiers === Qt.ShiftModifier))) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) applicationDirectory.showActions()
                                    } else if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                        applicationList.focusResult(event.key === Qt.Key_Home ? 0 : applicationList.count - 1)
                                        event.accepted = true
                                    } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat && !activationHandle.length) beginActivation(event.key)
                                    } else if (viewToggle.visible && event.modifiers === Qt.ControlModifier && event.key === Qt.Key_G) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) applicationDirectory.toggleView()
                                    } else event.accepted = !tile && resultList.selectByName(event)
                                }
                                Keys.onReleased: event => {
                                    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat && activationKey === event.key) finishActivation()
                                    } else event.accepted = false
                                }
                                Keys.onTabPressed: {
                                    if (applicationDirectory.systemMenu) return resultList.nextResult(true)
                                    if (fileSettings.visible && fileSettings.enabled) fileSettings.forceActiveFocus()
                                    else if (applicationDirectory.canShowActions) catalogActionsButton.forceActiveFocus()
                                    else if (catalogPinButton.visible && catalogPinButton.enabled) catalogPinButton.forceActiveFocus()
                                    else if (cancelPlan.visible) cancelPlan.forceActiveFocus()
                                    else directoryClose.forceActiveFocus()
                                }
                                Keys.onBacktabPressed: {
                                    if (applicationDirectory.systemMenu) return applicationList.previousResult()
                                    if (applicationDirectory.showingActions) actionBack.forceActiveFocus()
                                    else applicationSearch.forceActiveFocus()
                                }
                                readonly property bool searchHighlight: !tile && applicationDirectory.wideSearch
                                    && !applicationDirectory.systemMenu && !desktop.directory.systemMode
                                    && !theme.highContrast && highlighted && enabled
                                    && !launchError.length && catalogInfo.state !== "failed"
                                readonly property bool solidHighlight: searchHighlight || (applicationDirectory.systemMenu
                                    && ((activeFocus && !applicationDirectory.awaitingRow)
                                        || (orderParent && applicationDirectory.cascading)))
                                background: Rectangle {
                                    // Match the menu corner with a concentric inset highlight.
                                    radius: applicationDirectory.systemMenu && !theme.highContrast
                                        ? theme.tokens.radius.panel - applicationDirectory.padding
                                        : applicationDirectory.systemMenu ? theme.tokens.radius.small
                                        : applicationResult.tile && !theme.highContrast ? theme.tokens.radius.window
                                        : theme.tokens.radius.control
                                    color: applicationResult.solidHighlight ? theme.menuSelection.fill
                                        : applicationDirectory.systemMenu ? "transparent"
                                        : applicationResult.highlighted ? theme.tokens.colors.selection
                                        : !applicationResult.showHover ? "transparent"
                                        : theme.highContrast || (!applicationResult.tile && !applicationDirectory.wideSearch)
                                            ? theme.tokens.colors.surface
                                        : Qt.alpha(theme.tokens.colors.text, 0.09)
                                    // A single filled menu row marks focus. Keep search result outlines separate.
                                    border.width: applicationDirectory.systemMenu ? 0
                                        : applicationResult.activeFocus ? (theme.highContrast ? 2 : 1)
                                        : theme.highContrast ? 1 : 0
                                    border.color: applicationResult.highlighted ? theme.tokens.colors.focus : theme.tokens.colors.border
                                }
                                contentItem: GridLayout {
                                    columns: applicationResult.tile ? 1 : 3
                                    columnSpacing: theme.tokens.space.sm
                                    rowSpacing: applicationDirectory.denseSearchResults ? 0 : theme.tokens.space.xxs
                                    Item {
                                        visible: !applicationDirectory.systemMenu && !applicationResult.launchDesktopAction && !applicationResult.systemAction
                                        Layout.row: 0
                                        Layout.column: 0
                                        Layout.alignment: Qt.AlignHCenter | Qt.AlignVCenter
                                        Layout.rowSpan: applicationResult.tile ? 1 : 2
                                        Layout.preferredWidth: applicationResult.tile ? 48 : applicationDirectory.denseSearchResults
                                            || applicationResult.actionOnDetailLine ? 24 : 36
                                        Layout.preferredHeight: Layout.preferredWidth
                                        ApplicationIcon {
                                            anchors.fill: parent
                                            info: catalogInfo
                                            fixedSizeTile: applicationResult.tile
                                            // Show the bundled PNG until the themed Dock
                                            // artwork paints. External icons keep their source.
                                            useArtwork: true
                                            source: monogram || (glyph && artworkReady) ? "" : iconSource
                                        }
                                    }
                                    Loader {
                                        active: applicationDirectory.systemMenu
                                        visible: active
                                        Layout.row: 0
                                        Layout.column: 0
                                        Layout.preferredWidth: 18
                                        Layout.preferredHeight: 18
                                        sourceComponent: Item {
                                            SystemMenuSymbol {
                                                anchors.centerIn: parent
                                                ink: resultTitle.color
                                                desktopItemOrder: theme.desktopItemOrder
                                                action: applicationResult.orderParent ? "submenu:order"
                                                    : applicationDirectory.goMenu && applicationResult.launchDesktopAction === "NewWindow"
                                                    ? "Home" : applicationResult.systemAction || applicationResult.launchDesktopAction
                                            }
                                        }
                                    }
                                    Label {
                                        id: resultTitle
                                        text: applicationResult.displayName
                                        textFormat: Text.PlainText
                                        Layout.row: applicationResult.tile ? 1 : 0
                                        Layout.column: applicationResult.tile ? 0 : 1
                                        horizontalAlignment: applicationResult.tile ? Text.AlignHCenter : Text.AlignLeft
                                        Layout.minimumWidth: 0
                                        Layout.columnSpan: applicationResult.actionOnDetailLine ? 2 : 1
                                        Layout.fillWidth: true
                                        elide: Text.ElideRight
                                        Layout.preferredHeight: applicationResult.tile ? 36 : -1
                                        verticalAlignment: applicationResult.tile ? Text.AlignTop : Text.AlignVCenter
                                        wrapMode: applicationResult.tile || applicationDirectory.compactLayout
                                            ? Text.WrapAtWordBoundaryOrAnywhere : Text.NoWrap
                                        maximumLineCount: applicationResult.tile || applicationDirectory.compactLayout ? 2 : 1
                                        color: applicationResult.solidHighlight ? theme.menuSelection.ink
                                            : applicationResult.enabled ? theme.tokens.colors.text : theme.tokens.colors.disabled
                                        TextMetrics {
                                            id: naturalTitle
                                            font.family: resultTitle.font.family
                                            font.pixelSize: theme.tokens.font.subtitle
                                            text: applicationDirectory.compactLayout ? resultTitle.text : ""
                                        }
                                        font.pixelSize: applicationResult.tile ? theme.tokens.font.small : applicationDirectory.compactResultRows ? theme.tokens.font.body
                                            : applicationDirectory.compactLayout && naturalTitle.advanceWidth > width * 1.8
                                            ? theme.tokens.font.control : theme.tokens.font.subtitle
                                        Accessible.ignored: true
                                        onLineCountChanged: if (applicationList.currentItem === applicationResult && applicationDirectory.opened)
                                            Qt.callLater(shellWindow.recordSwitcherUi)
                                        onTruncatedChanged: if (applicationList.currentItem === applicationResult && applicationDirectory.opened)
                                            Qt.callLater(shellWindow.recordSwitcherUi)
                                    }
                                    Label {
                                        id: resultDetail
                                        // Preserve identifiers for ambiguous names and accessibility.
                                        text: applicationDirectory.fromPanel && applicationDirectory.wideSearch
                                            && !applicationResult.fileResult && !applicationResult.systemAction
                                            && !catalogInfo.duplicate_name && applicationResult.detailText === catalogInfo.desktop_id
                                            ? qsTr("Application") : applicationResult.detailText
                                        visible: !applicationResult.tile && !applicationDirectory.systemMenu && (!applicationDirectory.shortAppResults || resultTitle.lineCount < 2)
                                            && (text.length > 0 || (!applicationDirectory.shortActions && !applicationResult.systemAction))
                                        textFormat: Text.PlainText
                                        Layout.row: 1
                                        Layout.column: 1
                                        Layout.fillWidth: true
                                        elide: catalogInfo.duplicate_name && text === applicationResult.launchTarget
                                            ? Text.ElideMiddle : Text.ElideRight
                                        color: applicationResult.searchHighlight ? theme.menuSelection.ink
                                            : !applicationResult.enabled ? theme.tokens.colors.disabled
                                            : catalogInfo.state === "failed" || applicationResult.launchError.length
                                              ? theme.tokens.colors.error : theme.tokens.colors.muted
                                        font.pixelSize: theme.tokens.font.small
                                        Accessible.ignored: true
                                    }
                                    Luma.SubmenuChevron {
                                        visible: applicationResult.orderParent
                                        Layout.row: 0
                                        Layout.column: 2
                                        ink: resultAction.color
                                    }
                                    MenuShortcutLabel {
                                        id: resultAction
                                        shortcut: applicationResult.menuShortcut
                                        fallback: applicationResult.searchHighlight && (applicationResult.fileResult.length
                                            || applicationResult.actionText === qsTr("Open"))
                                            ? applicationResult.actionText + "  ↵" : applicationResult.actionText
                                        visible: applicationResult.tile ? false : applicationDirectory.systemMenu ? applicationResult.menuShortcut.length > 0
                                            : (!applicationDirectory.wideSearch || text !== qsTr("Open")
                                            || applicationResult.highlighted || applicationResult.showHover)
                                        Layout.row: applicationResult.actionOnDetailLine ? 1 : 0
                                        Layout.column: 2
                                        Layout.rowSpan: applicationDirectory.systemMenu || applicationResult.actionOnDetailLine ? 1 : 2
                                        color: applicationResult.solidHighlight ? theme.menuSelection.ink
                                            : !applicationResult.enabled ? theme.tokens.colors.disabled
                                            : applicationDirectory.systemMenu ? theme.tokens.colors.muted : theme.tokens.colors.text
                                    }
                                }
                            }
                            Loader {
                                anchors.centerIn: parent
                                parent: resultList
                                active: catalogPinButton.visible && desktop.directory.count === 0
                                    && parent.height >= 112 && parent.width >= 112
                                width: 88
                                height: 88
                                sourceComponent: ApplicationIcon {
                                    info: desktop.directory.actionAppIcon
                                    useArtwork: true
                                    Accessible.ignored: true
                                    source: monogram || (glyph && artworkReady) ? "" : info.icon_url || ""
                                }
                            }
                            Label {
                                id: emptyFiles
                                parent: resultList
                                anchors.centerIn: parent
                                visible: desktop.directory.fileMode && !desktop.directory.count
                                    && !applicationSearch.composing && parent.height >= 44
                                width: Math.max(0, parent.width - 24)
                                horizontalAlignment: Text.AlignHCenter
                                wrapMode: Text.Wrap
                                maximumLineCount: 2
                                elide: Text.ElideRight
                                text: desktop.directory.fileFeedback
                                color: theme.tokens.colors.text
                                Accessible.ignored: true
                            }
                            SearchCalculation {
                                id: calculation
                                parent: resultList
                                anchors.centerIn: parent
                                width: Math.max(0, parent.width - 24)
                                bridge: desktop
                                popup: applicationDirectory
                                field: applicationSearch
                                appearance: theme
                                nextFocus: directoryClose
                                answer: applicationDirectory.opened && applicationDirectory.searchMode === "app"
                                    && !applicationDirectory.showingActions && !applicationSearch.composing
                                    && desktop.directory.ready && desktop.directory.count === 0
                                    ? desktop.directory.calculation(applicationSearch.text) : ({})
                                visible: value.length > 0
                                onFeedbackChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                onVisibleChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                            }
                            Row {
                                anchors.centerIn: parent
                                spacing: theme.tokens.space.md
                                visible: !desktop.directory.fileMode && !applicationDirectory.automationMode
                                    && !catalogPinButton.visible && !calculation.visible && desktop.directory.count === 0
                                Label {
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: applicationDirectory.showingActions ? qsTr("No actions available")
                                        : desktop.directory.systemMode ? "No desktop actions found" : applicationDirectory.emptyMessage
                                    color: theme.tokens.colors.muted
                                    Accessible.ignored: true
                                }
                                ToolButton {
                                    id: tryFiles
                                    visible: applicationDirectory.wideSearch && applicationSearch.emptyResults
                                        && !desktop.directory.systemMode && !desktop.directory.message
                                        && applicationSearch.text.trim().length && !applicationSearch.composing
                                        && resultList.width >= 410 && resultList.height >= 36
                                    text: qsTr("Search filenames")
                                    Accessible.name: text
                                    Accessible.description: "Super+2"
                                    hoverEnabled: true
                                    contentItem: Row {
                                        spacing: theme.tokens.space.md
                                        Label { text: tryFiles.text; color: theme.tokens.colors.accent }
                                        MenuShortcutLabel { shortcut: "Super+2"; color: theme.tokens.colors.muted }
                                    }
                                    background: Rectangle {
                                        radius: 8
                                        color: tryFiles.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
                                        border.width: tryFiles.visualFocus ? 2 : tryFiles.hovered || theme.highContrast ? 1 : 0
                                        border.color: theme.tokens.colors.focus
                                    }
                                    onClicked: scopes.switchTo("?")
                                    Keys.onTabPressed: directoryClose.forceActiveFocus()
                                    Keys.onBacktabPressed: applicationSearch.forceActiveFocus(Qt.BacktabFocusReason)
                                    Keys.onReturnPressed: scopes.switchTo("?")
                                    Keys.onEnterPressed: scopes.switchTo("?")
                                    Keys.onPressed: event => scopes.handleShortcut(event)
                                }
                            }
                        }
                        RowLayout {
                            id: scopes
                            // Keep results stationary while the input method owns candidate selection.
                            enabled: !applicationSearch.composing
                            opacity: enabled ? 1 : applicationDirectory.fromPanel ? 0 : 0.48
                            onEnabledChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                            function selectCategory(index) {
                                applicationSearch.text = options[index].prefix + " "
                                applicationSearch.cursorPosition = applicationSearch.length
                                applicationSearch.forceActiveFocus()
                            }
                            // Change the scope without discarding what the user typed.
                            // Never reinterpret a literal leading marker as a plan.
                            function switchTo(prefix) {
                                const query = applicationSearch.text.replace(/^\s*(?:\?\??|>)\s*/, "")
                                if (!prefix && /^[?>]/.test(query)) return
                                applicationSearch.text = (prefix ? prefix + " " : "") + query
                                applicationSearch.cursorPosition = applicationSearch.length
                                applicationSearch.forceActiveFocus()
                            }
                            function handleShortcut(event) {
                                if (event.modifiers !== Qt.MetaModifier || event.key < Qt.Key_1 || event.key > Qt.Key_3
                                        || applicationSearch.composing || applicationDirectory.automationMode
                                        || applicationDirectory.showingActions || applicationDirectory.barMenu) return false
                                event.accepted = true
                                if (!event.isAutoRepeat) switchTo(["", "?", ">"][event.key - Qt.Key_1])
                                return true
                            }
                            Layout.row: applicationDirectory.fromPanel ? 2 : 4
                            Layout.columnSpan: 2
                            Layout.fillWidth: true
                            spacing: theme.tokens.space.md
                            visible: applicationDirectory.wideSearch && !applicationDirectory.systemMenu
                                && applicationDirectory.width >= 460
                                && applicationDirectory.height >= (applicationDirectory.fromPanel ? 340 : 400)
                                && !applicationSearch.text.length && !desktop.directory.message && !catalogFeedback.visible
                            onVisibleChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                            // Paths share the label's first scene-graph frame. Canvas
                            // textures may arrive after the popup has already mapped.
                            readonly property var options: [
                                {label: qsTr("Files"), prefix: "?", hint: qsTr("Search filenames"),
                                 path: "M1.5 4 Q1.5 2.5 3 2.5 H7 L9 5 H15 Q16.5 5 16.5 6.5 V14 Q16.5 15.5 15 15.5 H3 Q1.5 15.5 1.5 14 Z M2 7.5 H16"},
                                {label: qsTr("Text"), prefix: "??", hint: qsTr("Search document text"),
                                 path: "M4 1.5 H10 L14.5 6 V16.5 H4 Z M10 1.5 V6 H14.5 M6.5 9.5 H12 M6.5 12.5 H10.5"},
                                {label: qsTr("System"), prefix: ">", hint: qsTr("Search desktop actions"),
                                 path: "M14.5 9 A5.5 5.5 0 1 1 3.5 9 A5.5 5.5 0 1 1 14.5 9 Z M11 9 A2 2 0 1 1 7 9 A2 2 0 1 1 11 9 Z"
                                     + " M9 2 V3.5 M9 14.5 V16 M2 9 H3.5 M14.5 9 H16 M4 4 L5.1 5.1 M12.9 12.9 L14 14 M4 14 L5.1 12.9 M12.9 5.1 L14 4"},
                                {label: qsTr("Plans"), prefix: ">>", hint: qsTr("Browse automation plans"),
                                 path: "M1.5 2.5 H4.5 V5.5 H1.5 Z M8 4 H16 M1.5 7.5 H4.5 V10.5 H1.5 Z M8 9 H16 M1.5 12.5 H4.5 V15.5 H1.5 Z M8 14 H16"}
                            ]
                            Repeater {
                                id: scopeButtons
                                model: scopes.options
                                delegate: ToolButton {
                                    id: scope
                                    required property int index
                                    required property var modelData
                                    Layout.fillWidth: true
                                    Layout.preferredWidth: 1
                                    Layout.preferredHeight: applicationDirectory.height < 400 ? 30 : 36
                                    focusPolicy: Qt.NoFocus
                                    hoverEnabled: true
                                    padding: 0
                                    text: modelData.label
                                    Accessible.name: modelData.hint
                                    ToolTip.visible: hovered && !down
                                    ToolTip.delay: 500
                                    ToolTip.text: modelData.hint + "  " + modelData.prefix + "   Ctrl+" + (index + 1)
                                    onClicked: scopes.selectCategory(index)
                                    background: Luma.ToolbarSurface {
                                        appearance: theme
                                        height: scope.height
                                        emphasis: 1
                                        Rectangle {
                                            anchors.fill: parent
                                            radius: parent.radius
                                            color: scope.down ? theme.tokens.colors.selection
                                                : scope.hovered ? theme.tokens.colors.surface : "transparent"
                                            border.color: scope.hovered ? theme.tokens.colors.focus : theme.tokens.colors.border
                                            border.width: theme.highContrast || scope.hovered ? 1 : 0
                                        }
                                    }
                                    contentItem: Item {
                                        Row {
                                            anchors.centerIn: parent
                                            spacing: theme.tokens.space.sm
                                            Shapes.Shape {
                                                width: 18
                                                height: 18
                                                Accessible.ignored: true
                                                Shapes.ShapePath {
                                                    strokeColor: theme.tokens.colors.accent
                                                    strokeWidth: 1.4
                                                    fillColor: "transparent"
                                                    capStyle: Shapes.ShapePath.RoundCap
                                                    joinStyle: Shapes.ShapePath.RoundJoin
                                                    PathSvg { path: scope.modelData.path }
                                                }
                                            }
                                            Label {
                                                text: scope.text
                                                width: Math.min(implicitWidth, Math.max(0, scope.width - 38))
                                                height: 18
                                                verticalAlignment: Text.AlignVCenter
                                                font.pixelSize: theme.tokens.font.body
                                                color: theme.tokens.colors.text
                                                elide: Text.ElideRight
                                                Accessible.ignored: true
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        RowLayout {
                            visible: !applicationDirectory.systemMenu || applicationDirectory.actionError.length > 0
                            Layout.row: 5
                            Layout.columnSpan: applicationDirectory.shortPlanLayout && planControls.visible ? 1 : 2
                            Layout.fillWidth: true
                            Item {
                                Layout.fillWidth: true
                                implicitHeight: catalogFeedback.visible ? catalogFeedback.implicitHeight : catalogStatus.implicitHeight
                                Label {
                                    id: catalogStatus
                                    opacity: text === applicationDirectory.emptyMessage ? 0 : 1
                                    width: parent.width
                                    visible: !catalogFeedback.visible
                                    text: applicationDirectory.shortPlanLayout && applicationDirectory.automation.status === "ready"
                                        ? qsTr("%1 of %2 steps applied.").arg(applicationDirectory.automation.applied)
                                            .arg(applicationDirectory.automation.steps.length)
                                        : applicationDirectory.automationMode ? applicationDirectory.automation.summary
                                        : desktop.directory.fileMode ? applicationDirectory.fileSummary
                                        : calculation.visible ? calculation.feedback || qsTr("Copy result with ⌘C or Ctrl+C")
                                        : applicationDirectory.offerFileHelp ? applicationDirectory.fileHelp
                                        : desktop.directory.systemMode ? desktop.directory.systemFeedback
                                        : desktop.directory.message || (applicationDirectory.confirmationStage === "layout_changed"
                                        && desktop.directory.count > 0 && !applicationDirectory.showingActions
                                        ? qsTr("Press Enter again to open")
                                        : applicationDirectory.showingActions
                                        ? (desktop.directory.count || catalogPinButton.visible ? "" : qsTr("No actions available")) : desktop.directory.count === 0
                                        ? applicationDirectory.emptyMessage : (desktop.directory.count === 1 ? qsTr("%1 application") : qsTr("%1 applications")).arg(desktop.directory.count))
                                    wrapMode: applicationDirectory.shortPlanLayout && applicationDirectory.browsingHistory
                                        ? Text.NoWrap : Text.Wrap
                                    elide: applicationDirectory.shortPlanLayout && applicationDirectory.browsingHistory
                                        ? Text.ElideRight : Text.ElideNone
                                    color: desktop.directory.message ? theme.tokens.colors.error : theme.tokens.colors.muted
                                    font.pixelSize: theme.tokens.font.small
                                    Accessible.focusable: false
                                    Accessible.name: applicationDirectory.automationMode ? applicationDirectory.automation.summary
                                        : desktop.directory.fileMode ? "File search status" : text
                                    Accessible.ignored: desktop.directory.fileMode
                                    onTextChanged: {
                                        if (!desktop.directory.fileMode && applicationDirectory.visible && catalogStatus.text
                                                && catalogStatus.text !== applicationDirectory.emptyMessage)
                                            Accessible.announce(catalogStatus.text, Accessible.Polite)
                                    }
                                }
                                Label {
                                    id: catalogFeedback
                                    // The results area already displays the empty message. Keep its announcement.
                                    opacity: text === applicationDirectory.emptyMessage ? 0 : 1
                                    width: parent.width
                                    visible: text.length > 0
                                    text: applicationDirectory.actionError || (applicationDirectory.unavailableItem ? applicationDirectory.unavailableItem.launchErrorMessage
                                        : applicationDirectory.fileNotice.length ? applicationDirectory.fileSummary
                                        : applicationSearch.settledEmpty ? (applicationDirectory.offerFileHelp
                                            ? applicationDirectory.fileHelp : applicationDirectory.emptyMessage) : "")
                                    readonly property string speechText: applicationDirectory.actionError || (applicationDirectory.unavailableItem
                                        ? text : applicationDirectory.fileNotice || (applicationDirectory.offerFileHelp
                                            ? applicationDirectory.emptyMessage : text))
                                    textFormat: Text.PlainText
                                    wrapMode: Text.Wrap
                                    color: applicationDirectory.actionError.length || applicationDirectory.unavailableItem
                                        ? theme.tokens.colors.error : theme.tokens.colors.muted
                                    font.pixelSize: theme.tokens.font.small
                                    Accessible.ignored: true
                                }
                                AccessibleAnnouncement {
                                    id: catalogFeedbackSpeech
                                    anchors.fill: catalogFeedback
                                    bridge: desktop
                                    sourceVisible: applicationDirectory.opened
                                    announcement: catalogFeedback.speechText
                                }
                            }
                            SettingsLaunchButton {
                                id: fileSettings
                                popup: applicationDirectory
                                bridge: desktop
                                appearance: theme
                                launchDesktopAction: "OpenSearch"
                                text: applicationDirectory.compactLayout ? qsTr("Settings…") : qsTr("File Search Settings…")
                                visible: desktop.directory.fileMode && !applicationDirectory.barMenu
                                enabled: available && !applicationSearch.composing && !applicationDirectory.pendingAction.length
                                Accessible.name: qsTr("File Search Settings…")
                                Accessible.description: applicationDirectory.locationSummary
                                onAvailableChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onRejected: applicationDirectory.actionError = qsTr("Could not open Search settings. Try again.")
                                onActiveFocusChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onVisibleChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                            }
                            Luma.ActionButton {
                                id: assistantDraft
                                appearance: theme
                                visible: applicationDirectory.searchMode === "app" && !applicationDirectory.showingActions
                                    && desktop.directory.assistantDraftAvailable
                                text: applicationDirectory.compactLayout ? qsTr("Review draft") : qsTr("Review assistant draft")
                                Accessible.name: qsTr("Review assistant draft")
                                Layout.preferredHeight: applicationDirectory.shortLayout ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortLayout ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                onXChanged: if (applicationDirectory.opened && visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                onYChanged: if (applicationDirectory.opened && visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                onHoveredChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onActiveFocusChanged: if (applicationDirectory.opened) Qt.callLater(shellWindow.recordSwitcherUi)
                                onClicked: {
                                    const draft = desktop.directory.openAssistantDraft()
                                    if (draft.length) {
                                        applicationSearch.text = draft
                                        applicationSearch.forceActiveFocus()
                                    }
                                }
                                Keys.onTabPressed: {
                                    if (applicationList.count > 0) applicationList.focusResult(applicationList.currentIndex)
                                    else directoryClose.forceActiveFocus()
                                }
                                Keys.onBacktabPressed: applicationSearch.forceActiveFocus()
                            }
                            ToolButton {
                                id: catalogPinButton
                                Layout.preferredHeight: applicationDirectory.shortActions ? 24 : implicitHeight
                                topPadding: applicationDirectory.shortActions ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                readonly property var target: desktop.directory.actionPin
                                property var armedPin: null
                                visible: !applicationDirectory.filesMenu && applicationDirectory.showingActions && Boolean(target.desktop_id)
                                enabled: !applicationDirectory.pendingAction.length
                                down: pressed || Boolean(armedPin?.key)
                                text: target.pinned ? qsTranslate("Dock", "Remove from Dock") : qsTranslate("Dock", "Pin to Dock")
                                Accessible.name: text
                                function capturePin(key = 0) {
                                    return {opening: applicationDirectory.openingKey, desktop_id: target.desktop_id,
                                            fingerprint: target.fingerprint, pinned: Boolean(target.pinned), key: key}
                                }
                                function applyPin(intent) {
                                    if (!intent || !visible || !enabled) return
                                    applicationDirectory.actionError = desktop.setLauncherDockPin(applicationDirectory,
                                        catalogPinButton, intent.opening, intent.desktop_id, intent.fingerprint, !intent.pinned)
                                }
                                function cancelPin() {
                                    armedPin = null
                                }
                                function beginPin(key) {
                                    if (armedPin || !applicationDirectory.openingKey.length) return
                                    armedPin = capturePin(key)
                                }
                                function finishPin(key) {
                                    if (armedPin?.key !== key) return
                                    const intent = armedPin
                                    cancelPin()
                                    // A resize can retire the real press before this popup sees its new geometry.
                                    if (!key || desktop.captureInput().length) applyPin(intent)
                                }
                                function confirmationKey(key) {
                                    return key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space
                                }
                                onPressed: beginPin(0)
                                onClicked: finishPin(0)
                                onCanceled: cancelPin()
                                onEnabledChanged: if (!enabled) cancelPin()
                                onVisibleChanged: {
                                    if (!visible) cancelPin()
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                onActiveFocusChanged: {
                                    if (!activeFocus) cancelPin()
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                onDownChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                onTextChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                onXChanged: if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                onYChanged: if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                Accessible.onPressAction: {
                                    cancelPin()
                                    applyPin(capturePin())
                                }
                                Keys.priority: Keys.BeforeItem
                                Keys.onPressed: event => {
                                    event.accepted = confirmationKey(event.key)
                                    if (event.accepted && !event.isAutoRepeat && desktop.captureInput().length)
                                        beginPin(event.key)
                                }
                                Keys.onReleased: event => {
                                    event.accepted = confirmationKey(event.key)
                                    if (event.accepted && !event.isAutoRepeat) finishPin(event.key)
                                }
                                Keys.onLeftPressed: applicationDirectory.showApplications()
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: {
                                    if (applicationList.count) applicationList.focusResult(applicationList.currentIndex)
                                    else actionBack.forceActiveFocus()
                                }
                            }
                            Label {
                                id: scopeLegend
                                visible: !scopes.visible && applicationDirectory.wideSearch && applicationDirectory.width >= 460
                                    && !applicationSearch.text.length && !desktop.directory.message && !catalogFeedback.visible
                                text: qsTr("> System   >> Plans   ? Files   ?? Text")
                                textFormat: Text.PlainText
                                font.pixelSize: theme.tokens.font.small
                                color: theme.tokens.colors.muted
                                Accessible.ignored: true
                            }
                            ToolButton {
                                id: catalogActionsButton
                                Layout.preferredHeight: applicationDirectory.inlineSearch ? 24 : implicitHeight
                                topPadding: applicationDirectory.inlineSearch ? theme.tokens.space.xxs : padding
                                bottomPadding: topPadding
                                visible: applicationDirectory.canShowActions
                                enabled: !applicationDirectory.pendingAction.length
                                text: qsTr("Actions")
                                Accessible.name: qsTr("Application actions")
                                hoverEnabled: true
                                background: Rectangle {
                                    radius: height / 2
                                    color: catalogActionsButton.down ? theme.tokens.colors.selection
                                        : catalogActionsButton.hovered ? theme.tokens.colors.surface : "transparent"
                                    border.width: catalogActionsButton.visualFocus ? 2 : 0
                                    border.color: theme.tokens.colors.focus
                                }
                                contentItem: Row {
                                    spacing: 6
                                    Label {
                                        anchors.verticalCenter: parent.verticalCenter
                                        text: catalogActionsButton.text
                                        font: catalogActionsButton.font
                                        color: theme.tokens.colors.text
                                    }
                                    Rectangle {
                                        visible: applicationDirectory.wideSearch
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: 16
                                        height: 16
                                        radius: 8
                                        color: "transparent"
                                        border.color: theme.tokens.colors.text
                                        Row {
                                            anchors.centerIn: parent
                                            spacing: 2
                                            Repeater {
                                                model: 3
                                                Rectangle { width: 2; height: 2; radius: 1; color: theme.tokens.colors.text }
                                            }
                                        }
                                    }
                                }
                                onClicked: applicationDirectory.showActions()
                                onVisibleChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                onXChanged: if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                onYChanged: if (visible) Qt.callLater(shellWindow.recordSwitcherUi)
                                Keys.onLeftPressed: applicationList.focusResult(applicationList.currentIndex)
                                Keys.onTabPressed: directoryClose.forceActiveFocus()
                                Keys.onBacktabPressed: applicationList.focusResult(applicationList.currentIndex)
                            }
                        }
                    }
                }
            }
            GridLayout {
                visible: !shellWindow.switcherState.active
                Layout.alignment: shellWindow.verticalDock ? Qt.AlignHCenter : Qt.AlignVCenter
                Layout.minimumWidth: shellWindow.dockUtilityWidth
                Layout.column: shellWindow.verticalDock ? 0 : shellWindow.iconStrip ? 2 : 1
                Layout.row: shellWindow.verticalDock ? 2 : 0
                Layout.preferredWidth: shellWindow.dockUtilityWidth
                Layout.maximumWidth: shellWindow.dockUtilityWidth
                Layout.preferredHeight: shellWindow.dockGroupHeight
                uniformCellWidths: shellWindow.wideLabels || shellWindow.pairedUtilities
                columns: shellWindow.pairedUtilities || shellWindow.iconStrip || shellWindow.wideLabels ? 2 : 1
                columnSpacing: shellWindow.iconStrip ? shellWindow.stripGap : shellWindow.wideLabels ? dockLayout.columnSpacing : theme.tokens.space.xxs
                rowSpacing: shellWindow.dockMetric(theme.tokens.space.xs)
                DockUtilityButton {
                    id: switchApps
                    dockKey: "apps"
                    cancelDockPress: function() { appsGesture.cancel() }
                    Layout.fillWidth: true
                    Layout.preferredHeight: shellWindow.dockUtilityRowHeight
                    text: qsTranslate("Dock", "Apps")
                    font.pixelSize: shellWindow.dockUtilityCaption
                    padding: theme.tokens.space.none
                    Accessible.name: qsTranslate("Dock", "Switch applications")
                    Accessible.description: qsTranslate("Dock", "Preview recently used applications")
                    PreviewGesture { id: appsGesture; operation: "start"; mode: "applications" }
                    Accessible.onPressAction: appsGesture.accessible()
                    onPressed: appsGesture.begin()
                    onClicked: appsGesture.complete()
                    onCanceled: appsGesture.cancel()
                    onVisibleChanged: if (!visible) appsGesture.cancel()
                    onEnabledChanged: if (!enabled) appsGesture.cancel()
                    Component.onDestruction: appsGesture.cancel()
                }
                DockUtilityButton {
                    id: switchWindows
                    dockKey: "windows"
                    cancelDockPress: function() { windowsGesture.cancel() }
                    Layout.fillWidth: true
                    Layout.preferredHeight: shellWindow.dockUtilityRowHeight
                    text: shellWindow.pairedUtilities ? qsTranslate("Dock", "Win.") : qsTranslate("Dock", "Windows")
                    font.pixelSize: shellWindow.dockUtilityCaption
                    padding: theme.tokens.space.none
                    Accessible.name: qsTranslate("Dock", "Switch windows in current application")
                    hintTitle: qsTranslate("Dock", "App Windows")
                    Accessible.description: qsTranslate("Dock", "Preview windows belonging to the active application")
                    PreviewGesture { id: windowsGesture; operation: "start"; mode: "windows" }
                    Accessible.onPressAction: windowsGesture.accessible()
                    onPressed: windowsGesture.begin()
                    onClicked: windowsGesture.complete()
                    onCanceled: windowsGesture.cancel()
                    onVisibleChanged: if (!visible) windowsGesture.cancel()
                    onEnabledChanged: if (!enabled) windowsGesture.cancel()
                    Component.onDestruction: windowsGesture.cancel()
                }
            }
            GridLayout {
                visible: !shellWindow.compactSwitcher
                Layout.alignment: shellWindow.verticalDock ? Qt.AlignHCenter : Qt.AlignVCenter
                Layout.minimumWidth: shellWindow.dockUtilityWidth
                Layout.column: shellWindow.verticalDock ? 0 : shellWindow.iconStrip ? 3 : shellWindow.switcherState.active ? 1 : 2
                Layout.row: shellWindow.verticalDock ? 3 : 0
                Layout.preferredWidth: shellWindow.dockUtilityWidth
                Layout.maximumWidth: shellWindow.dockUtilityWidth
                Layout.preferredHeight: shellWindow.dockGroupHeight
                uniformCellWidths: shellWindow.wideLabels || shellWindow.pairedUtilities
                columns: shellWindow.pairedUtilities || shellWindow.iconStrip || shellWindow.wideLabels ? 2 : 1
                columnSpacing: shellWindow.iconStrip ? shellWindow.stripGap : shellWindow.wideLabels ? dockLayout.columnSpacing : theme.tokens.space.xxs
                rowSpacing: shellWindow.dockMetric(theme.tokens.space.xs)
                DockWorkspaceMenuButton {
                    id: workspaceButton
                    readonly property var entries: desktop.workspaces.entries || []
                    readonly property int activeIndex: entries.findIndex(entry => entry.id === desktop.workspaces.active)
                    readonly property string activeName: activeIndex < 0 ? "" : entries[activeIndex].name
                    dockKey: "desktops"
                    Layout.fillWidth: true
                    Layout.preferredHeight: shellWindow.dockUtilityRowHeight
                    text: qsTranslate("Dock", "D%1").arg(Math.max(1, activeIndex + 1))
                    font.pixelSize: shellWindow.dockMetric(theme.tokens.font.small)
                    Accessible.name: qsTranslate("Dock", "Desktops")
                    Accessible.description: activeName ? qsTranslate("Dock", "%1 is active").arg(activeName) : ""
                    menuPosition: shellWindow.popupAlongDockButton(workspaceButton,
                        shellWindow.dockWorkspaceMenuWidth, menu?.height ?? shellWindow.dockWorkspaceMenuHeight)
                    TextMetrics {
                        id: workspaceButtonMetrics
                        font: workspaceButton.font
                        text: workspaceButton.text
                    }
                }
                DockWorkspaceMenuButton {
                    id: topMenusButton
                    dockKey: "top-menus"
                    Layout.fillWidth: true
                    Layout.preferredHeight: shellWindow.dockUtilityRowHeight
                    text: qsTranslate("Dock", "Menus")
                    font.pixelSize: shellWindow.dockUtilityCaption
                    Accessible.name: qsTranslate("Dock", "Menu bar desktops")
                    hintTitle: qsTranslate("Dock", "Spaces Menu")
                    menuPosition: shellWindow.dockPopupPosition(
                        theme.tokens.space.section, topPanel.height, shellWindow.dockWorkspaceMenuWidth)
                }
            }
            Flickable {
                id: dockApplications
                Layout.column: shellWindow.verticalDock ? 0 : shellWindow.launcherFirst ? 1 : shellWindow.iconStrip ? 0 : 3
                Layout.row: shellWindow.verticalDock && shellWindow.launcherFirst ? 1 : 0
                // Keep the whole lower margin interactive without covering
                // any application, menu or drag handle in the clipped strip.
                ScrollBar.horizontal: ScrollBar {
                    id: dockScrollBar
                    parent: dockLayout.parent
                    x: dockLayout.x + dockApplications.x
                    y: dockLayout.y + dockApplications.y + dockApplications.height
                    width: dockApplications.width
                    height: Math.max(0, parent.height - y)
                    padding: 0
                    minimumSize: Math.min(1, theme.tokens.space.control / Math.max(1, width))
                    policy: ScrollBar.AlwaysOn
                    visible: shellWindow.regularBottom && dockApplications.visible
                        && dockApplications.contentWidth > dockApplications.width
                    focusPolicy: Qt.NoFocus
                    hoverEnabled: true
                    Accessible.name: qsTr("Scroll Dock applications")
                    readonly property int lineHeight: hovered || pressed ? 6 : theme.highContrast ? 4 : 3
                    onPressedChanged: {
                        if (pressed) dockApplications.cancelFlick()
                        dockApplications.rememberPreviewEnd(!pressed)
                        Qt.callLater(shellWindow.recordSwitcherUi)
                    }
                    background: Item {
                        Rectangle {
                            anchors.centerIn: parent
                            width: parent.width
                            height: dockScrollBar.lineHeight
                            radius: height / 2
                            color: theme.tokens.colors.border
                        }
                    }
                    contentItem: Item {
                        Rectangle {
                            anchors.centerIn: parent
                            width: parent.width
                            height: dockScrollBar.lineHeight
                            radius: height / 2
                            color: dockScrollBar.pressed ? theme.tokens.colors.accent
                                : theme.highContrast || dockScrollBar.hovered ? theme.tokens.colors.text : theme.tokens.colors.muted
                        }
                    }
                }
                visible: !shellWindow.switcherState.active && !shellWindow.utilitiesOnly
                Layout.fillWidth: true
                Layout.fillHeight: true
                // Share unused space between the dividers so the next row stays hidden.
                readonly property int sidebarSlack: {
                    if (!shellWindow.verticalDock) return 0
                    const room = dockLayout.height - 4 * dockLayout.rowSpacing
                        - shellWindow.dockUtilityHeight - 2 * shellWindow.dockGroupHeight
                        - trashButton.Layout.preferredHeight
                    const row = shellWindow.dockMetric(54)
                    const stride = row + apps.spacing
                    if (room < row || shellWindow.sidebarEntries * stride - apps.spacing <= room) return 0
                    return (room + apps.spacing) % stride
                }
                Layout.topMargin: Math.floor(sidebarSlack / 2)
                Layout.bottomMargin: sidebarSlack - Layout.topMargin
                // Keep the leading edge on the 8px inset (12 physical pixels at 1.5×).
                // Reserve the extra magnification space at the trailing divider.
                Layout.rightMargin: shellWindow.stripDividerGap - 2 * shellWindow.stripBleed
                contentWidth: shellWindow.verticalDock ? width : apps.implicitWidth
                contentHeight: shellWindow.verticalDock ? apps.implicitHeight : height
                flickableDirection: shellWindow.verticalDock ? Flickable.VerticalFlick : Flickable.HorizontalFlick
                readonly property real viewportExtent: shellWindow.dockExtent(dockApplications)
                // Keep whole entries at the start of the strip. Choose a stable
                // stride for this viewport, independent of how many apps open.
                readonly property int entryWidth: {
                    const preferred = shellWindow.dockMetric(120)
                    if (shellWindow.verticalDock) return Math.min(preferred, width)
                    const gap = apps.spacing
                    // 62 px covers the compact grip, activation and menu.
                    // At 640 px even the Large Dock can show three 92 px items.
                    const minimum = shellWindow.iconStrip
                        ? shellWindow.stripCell + shellWindow.stripGap - gap
                        : Math.max(62, shellWindow.dockMetric(76))
                    if (shellWindow.iconStrip && minimizedRepeater.count)
                        return Math.min(width, Math.max(minimum, shellWindow.stripMetrics.appWidth ?? minimum))
                    const count = Math.max(1, Math.floor((width + gap) / (minimum + gap)))
                    return Math.max(0, Math.floor((width + gap) / count) - gap)
                }
                readonly property real contentExtent: shellWindow.verticalDock ? contentHeight : contentWidth
                readonly property real scrollPosition: shellWindow.verticalDock ? contentY : contentX
                property Item magnificationAnchor: null
                readonly property real fileDropScrollEnd: {
                    if (minimizedRepeater.count === 0)
                        return Math.max(0, contentExtent - viewportExtent)
                    const last = dockRepeater.itemAt(dockRepeater.count - 1)
                    return last ? Math.max(0, shellWindow.dockAxis(last) + shellWindow.dockExtent(last) - viewportExtent) : 0
                }
                clip: true
                onWidthChanged: Qt.callLater(shellWindow.revealFocusedDockEntry)
                onViewportExtentChanged: Qt.callLater(fitAfterResize)
                // Preserve the trailing thumbnail when the remote desktop
                // narrows. An absolute scroll offset would hide it again.
                property bool followPreviewEnd: false
                function rememberPreviewEnd(settled) {
                    followPreviewEnd = settled && (shellWindow.iconStrip || shellWindow.verticalDock)
                        && minimizedRepeater.count > 0 && contentExtent > viewportExtent
                        && scrollPosition >= contentExtent - viewportExtent - 0.001
                }
                function fitAfterResize() {
                    if (followPreviewEnd && !moving && !dockScrollBar.pressed && !pinDragActive) {
                        scrollTo(contentExtent)
                        rememberPreviewEnd(true)
                    }
                    shellWindow.revealFocusedDockEntry()
                    if (!visible || !shellWindow.verticalDock || viewportExtent <= 0
                            || moving || pinDragActive || contentExtent <= viewportExtent) return
                    // A shorter viewport can straddle two rows after a drag.
                    // Keep an intact row in place, otherwise center the closest one.
                    let nearest = null
                    let distance = Infinity
                    for (const entry of shellWindow.dockEntries()) {
                        if (!entry.visible || entry.height <= 0 || entry.height > viewportExtent) continue
                        const delta = Math.max(0, contentY - entry.y,
                            entry.y + entry.height - contentY - viewportExtent)
                        if (delta === 0) return
                        if (delta < distance) {
                            nearest = entry
                            distance = delta
                        }
                    }
                    if (nearest) scrollTo(Math.round(nearest.y + (nearest.height - viewportExtent) / 2))
                }
                onContentExtentChanged: {
                    // A restored preview shortens the grid before Flickable
                    // corrects its offset. Keep the next card under the pointer
                    // instead of presenting an empty slot for a frame.
                    if (shellWindow.verticalDock && minimizedRepeater.count && !moving && !pinDragActive
                            && contentY > Math.max(0, contentHeight - height))
                        contentY = Math.max(0, contentHeight - height)
                    Qt.callLater(shellWindow.revealFocusedDockEntry)
                }
                property string pinDragHandle: ""
                property string pinDragSource: ""
                property Item pinDragGrip: null
                property bool pinDragWasPinned: false
                property point pinDragStart: Qt.point(0, 0)
                property point pinDragPoint: Qt.point(-1, -1)
                property bool pinDragActive: false
                onPinDragActiveChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                readonly property var pinDrop: pinDragActive ? targetPin(pinDragPoint) : null
                readonly property bool pinRemove: pinDragActive && pinDragWasPinned && pinRemovalZone(pinDragPoint)
                readonly property bool pinInsert: pinDragActive && !pinDragWasPinned && pinDrop !== null
                onPinRemoveChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                onPinInsertChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                readonly property real pinDragEndLimit: {
                    if (!pinDragActive) return 0
                    let edge = 0
                    for (let i = 0; i < dockRepeater.count; ++i) {
                        const item = dockRepeater.itemAt(i)
                        if (!item || !item.applicationInfo.pinned) break
                        edge = shellWindow.dockAxis(item) + shellWindow.dockExtent(item)
                    }
                    return Math.max(0, edge - viewportExtent)
                }
                function insideStrip(point) {
                    return point.x >= 0 && point.x < width && point.y >= 0 && point.y < height
                }
                function pinRemovalZone(point) {
                    const rootPoint = mapToItem(shellWindow.contentItem, point.x, point.y)
                    const distance = 64
                    if (desktop.dockPosition === "left")
                        return rootPoint.x >= shellWindow.width + distance
                    if (desktop.dockPosition === "right")
                        return rootPoint.x <= -distance
                    return rootPoint.y <= -distance
                }
                function targetPin(point) {
                    if (!insideStrip(point)) return null
                    const position = shellWindow.dockAxis(point) + scrollPosition
                    let last = null
                    for (let i = 0; i < dockRepeater.count; ++i) {
                        const item = dockRepeater.itemAt(i)
                        if (!item || !item.applicationInfo.pinned) break
                        const start = shellWindow.dockAxis(item)
                        if (position < start + shellWindow.dockExtent(item) / 2)
                            return {anchor: item.applicationInfo.pin_id, after: false,
                                    marker: Math.max(0, start - apps.spacing / 2)}
                        last = item
                    }
                    if (!last) {
                        // A Dock with only running apps still has a first pin slot.
                        const first = dockRepeater.itemAt(0)
                        return !pinDragWasPinned && first && position < Math.min(24, shellWindow.dockExtent(first) / 2)
                            ? {anchor: "", after: false, marker: 2} : null
                    }
                    const end = shellWindow.dockAxis(last) + shellWindow.dockExtent(last)
                    return position < end ? {anchor: last.applicationInfo.pin_id, after: true, marker: end} : null
                }
                function startPinDrag(grip, row, point) {
                    cancelPinDrag()
                    pinDragHandle = desktop.beginDockPinDrag(grip, String(row.id), row.pin_id)
                    if (!pinDragHandle.length) return
                    cancelFlick()
                    pinDragSource = row.pin_id
                    pinDragGrip = grip
                    pinDragWasPinned = row.pinned
                    pinDragStart = point
                    pinDragPoint = point
                }
                function updatePinDrag(point) {
                    if (!pinDragHandle.length) return
                    pinDragPoint = point
                    if (!pinDragActive && Math.abs(point.x - pinDragStart.x)
                            + Math.abs(point.y - pinDragStart.y) >= desktop.dockDragDistance)
                        pinDragActive = true
                }
                function cancelPinDrag() {
                    if (pinDragHandle.length) desktop.cancelDockPinDrag(pinDragHandle)
                    pinDragHandle = ""
                    pinDragSource = ""
                    pinDragGrip = null
                    pinDragActive = false
                    pinDragWasPinned = false
                    pinDragPoint = Qt.point(-1, -1)
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                function finishPinDrag(grip, point) {
                    const remove = pinRemove && pinRemovalZone(point)
                    const shown = pinDrop
                    updatePinDrag(point)
                    let dropped = pinDragActive ? targetPin(point) : null
                    if (!pinDragWasPinned && dropped && (!shown || shown.anchor !== dropped.anchor
                            || shown.after !== dropped.after))
                        dropped = null
                    const error = remove || dropped ? desktop.completeDockPinDrag(grip, pinDragHandle,
                        dropped ? dropped.anchor : "", dropped ? dropped.after : false, remove) : ""
                    cancelPinDrag()
                    return error
                }
                function scrollTo(position) {
                    followPreviewEnd = false
                    const bounded = Math.max(0, Math.min(position, contentExtent - viewportExtent))
                    if (shellWindow.verticalDock) contentY = bounded
                    else contentX = bounded
                }
                // A stationary release can finish scrolling without another frame swap.
                onMovementStarted: followPreviewEnd = false
                onMovementEnded: {
                    rememberPreviewEnd(true)
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                onVisibleChanged: if (!visible) cancelPinDrag()
                DockFileScrollArea { id: dockFileScrollStart; direction: -1 }
                DockFileScrollArea { id: dockFileScrollEnd; direction: 1 }
                Rectangle {
                    parent: dockApplications.contentItem
                    z: theme.tokens.layer.overlay
                    visible: dockApplications.pinDrop !== null
                    readonly property real inset: theme.tokens.space.xs
                    readonly property real slot: visible ? dockApplications.pinDrop.marker - 1.5 : 0
                    x: shellWindow.verticalDock ? inset : slot
                    y: shellWindow.verticalDock ? slot : inset
                    width: shellWindow.verticalDock ? dockApplications.width - 2 * inset : 3
                    height: shellWindow.verticalDock ? 3 : dockApplications.height - 2 * inset
                    color: theme.tokens.colors.focus
                    radius: 1.5
                    Accessible.ignored: true
                }
                Timer {
                    interval: 25
                    repeat: true
                    readonly property int direction: {
                        const point = dockApplications.pinDragPoint
                        if (!dockApplications.insideStrip(point)) return 0
                        const position = shellWindow.dockAxis(point)
                        if (position < 24 && dockApplications.scrollPosition > 0) return -1
                        if (position > dockApplications.viewportExtent - 24
                                && dockApplications.scrollPosition < dockApplications.pinDragEndLimit) return 1
                        return 0
                    }
                    running: dockApplications.pinDragActive && direction !== 0
                    onTriggered: dockApplications.scrollTo(direction < 0 ? dockApplications.scrollPosition - 12
                        : Math.min(dockApplications.pinDragEndLimit, dockApplications.scrollPosition + 12))
                }
                MouseArea {
                    anchors.fill: parent
                    z: theme.tokens.layer.overlay
                    acceptedButtons: Qt.NoButton
                    scrollGestureEnabled: false
                    enabled: !dockApplications.dragging && dockApplications.contentExtent > dockApplications.viewportExtent
                    onWheel: event => {
                        if (event.buttons !== Qt.NoButton || event.modifiers !== Qt.NoModifier
                                || event.angleDelta.x || event.pixelDelta.x) {
                            event.accepted = false
                            return
                        }
                        // Translate the ordinary wheel to the active Dock axis.
                        // A wheel notch must land on a full row in either sidebar.
                        const row = shellWindow.dockMetric(54)
                        const step = shellWindow.verticalDock
                            ? Math.min(row, dockApplications.viewportExtent) + apps.spacing : 72
                        const distance = event.pixelDelta.y || event.angleDelta.y * (step / 120)
                        dockApplications.cancelFlick()
                        dockApplications.scrollTo(dockApplications.scrollPosition - distance)
                        dockApplications.rememberPreviewEnd(true)
                    }
                }
                Grid {
                    id: apps
                    y: shellWindow.shortTools ? Math.round((parent.height - height) / 2) : 0
                    rows: shellWindow.verticalDock ? -1 : 1
                    columns: shellWindow.verticalDock ? 1 : -1
                    flow: shellWindow.verticalDock ? Grid.TopToBottom : Grid.LeftToRight
                    spacing: shellWindow.iconStrip && theme.dockMagnification ? shellWindow.dockMetric(2)
                        : shellWindow.dockMetric(shellWindow.regularBottom ? theme.tokens.space.sm : theme.tokens.space.md)
                    Repeater {
                        id: dockRepeater
                        model: desktop.applications
                        Item {
                            id: applicationEntry
                            required property int index
                            required property var applicationInfo
                            required property string applicationTarget
                            required property var desktopActions
                            onApplicationInfoChanged: {
                                // Catalog reassociation can change the window owner without moving the pin.
                                Qt.callLater(shellWindow.recordSwitcherUi)
                                if (applicationInfo && !applicationInfo.pinned
                                        && shellWindow.pendingUnpinRow === String(applicationInfo.id))
                                    shellWindow.pendingUnpinRow = ""
                            }
                            property alias activationButton: applicationButton
                            property alias chooserButton: windowChooser
                            property alias reorderGrip: pinGrip
                            // Keep a parked pointer from marking a second entry
                            // while the keyboard owns the Dock selection.
                            readonly property bool keyboardSelection: desktop.rootFocused && desktop.dockKeyboard.active
                            // A separate preview can open the same menu without selecting the app icon.
                            readonly property bool ownsWindowMenu: !!windowMenu && windowMenu === dockHint.applicationMenu
                                && !windowMenu.minimizedAnchor?.previewOnly
                            readonly property bool showTools: theme.highContrast || dockApplications.pinDragActive
                                || (dockHint.menuOpen ? ownsWindowMenu
                                    : keyboardSelection ? applicationButton.activeFocus || windowChooser.activeFocus
                                    : applicationButton.hovered || windowChooser.hovered || pinGrip.containsMouse)
                            property alias inlineLabel: dockLabel
                            property alias statusMark: dockStatus
                            property alias recentSeparator: recentSectionSeparator
                            property alias icon: dockIcon
                            property alias dropActive: applicationDrop.containsDrag
                            readonly property bool hasMenu: applicationInfo.window_count > 0 || desktopActions.length > 0
                                || applicationInfo.can_pin || applicationInfo.launch_state === "failed"
                            // A trimmed strip still needs the full focus ring around the running mark.
                            // The utility buttons have no mark and stop at 54px.
                            readonly property int normalHeight: shellWindow.iconStrip && !dockLayout.scrollingStrip
                                ? shellWindow.height - 2 * dockLayout.anchors.topMargin
                                : shellWindow.shortTools || shellWindow.widthTrimmed ? shellWindow.dockUtilityHeight
                                : shellWindow.dockMetric(shellWindow.iconStrip ? 70 : 54)
                            readonly property bool compactRow: shellWindow.verticalDock && height < normalHeight
                            readonly property bool chooserHovered: shellWindow.iconStrip && windowChooser.hovered
                            // Crossing a pin passes two narrow targets. Show the affordance
                            // only on dwell. Press, keyboard focus and drag stay immediate.
                            readonly property Item hoveredEdge: !shellWindow.iconStrip ? null
                                : pinGrip.showHover ? pinGrip : chooserHovered ? windowChooser : null
                            onHoveredEdgeChanged: {
                                if (hoveredEdge) edgeDelay.restart()
                                else edgeDelay.stop()
                            }
                            Timer {
                                id: edgeDelay
                                interval: 180
                            }
                            readonly property bool waveHovered: dockIconHover.hovered
                                || (shellWindow.iconStrip && theme.dockMagnification && (pinGrip.containsMouse || chooserHovered))
                            onWaveHoveredChanged: {
                                if (waveHovered) dockApplications.magnificationAnchor = applicationEntry
                                else if (dockApplications.magnificationAnchor === applicationEntry)
                                    dockApplications.magnificationAnchor = null
                            }
                            readonly property bool canMagnify: waveHovered
                                && applicationButton.showPointerFeedback && !applicationButton.down
                            readonly property real hoverFraction: Math.min(1, Math.max(0,
                                shellWindow.dockAxis(dockIconHover.point.position)
                                    / Math.max(1, shellWindow.dockExtent(applicationButton))))
                            readonly property real stripDistance: shellWindow.iconStrip && stripPointer.tracking
                                ? (x + width / 2 - stripPointer.waveX + dockApplications.x
                                   - dockApplications.contentX + apps.x) / (width + apps.spacing) : 0
                            readonly property real magnificationWeight: {
                                const anchor = dockApplications.magnificationAnchor
                                if (!applicationButton.showPointerFeedback) return 0
                                if (shellWindow.iconStrip) {
                                    if (!stripPointer.tracking || applicationButton.down) return 0
                                    // Follow the layout pointer beyond the clipped app viewport.
                                    // Inside it, preserve the grip, chooser and recent-section rules.
                                    const localX = stripPointer.point.position.x - dockApplications.x
                                    if (localX >= 0 && localX < dockApplications.width
                                            && (!anchor?.canMagnify || applicationInfo.recent !== anchor.applicationInfo.recent))
                                        return 0
                                    return shellWindow.stripWeight(Math.abs(stripDistance))
                                }
                                if (!anchor?.canMagnify) return 0
                                if (anchor === applicationEntry) return 1
                                if (compactRow || applicationInfo.recent !== anchor.applicationInfo.recent
                                        || Math.abs(index - anchor.index) !== 1) return 0
                                const towardEnd = shellWindow.dockAxis(applicationEntry) > shellWindow.dockAxis(anchor)
                                const fraction = towardEnd ? anchor.hoverFraction : 1 - anchor.hoverFraction
                                return 0.28 + 0.28 * fraction
                            }
                            height: shellWindow.verticalDock && dockApplications.viewportExtent > 0
                                ? Math.min(normalHeight, dockApplications.viewportExtent) : normalHeight
                            width: dockApplications.entryWidth
                            Item {
                                id: recentSectionSeparator
                                visible: applicationEntry.applicationInfo.recent_section_start === true
                                readonly property bool side: shellWindow.verticalDock
                                readonly property int thickness: theme.tokens.space.hairline * (dockSurface.glass ? 2 : 1)
                                readonly property real span: Math.max(1, (side ? parent.width : parent.height) - 2 * apps.spacing)
                                readonly property real length: dockSurface.glass ? Math.min(span, shellWindow.dockMetric(42)) : span
                                width: side ? length : thickness
                                height: side ? thickness : length
                                x: side ? Math.round((parent.width - width) / 2) : -Math.ceil((apps.spacing + width - 1) / 2)
                                y: side ? -Math.ceil((apps.spacing + height - 1) / 2) : Math.round((parent.height - height) / 2)
                                StripDivider {
                                    transformOrigin: Item.TopLeft
                                    rotation: parent.side ? -90 : 0
                                    x: parent.side ? 0 : parent.width - width
                                    y: parent.side ? width : 0
                                    height: parent.length
                                    color: theme.tokens.colors.muted
                                }
                                Accessible.ignored: true
                            }
                            onXChanged: Qt.callLater(shellWindow.revealFocusedDockEntry)
                            onYChanged: Qt.callLater(shellWindow.revealFocusedDockEntry)
                            readonly property Popup windowMenu: windowMenuLoader.item
                            Loader {
                                id: windowMenuLoader
                                active: false
                                sourceComponent: applicationEntry.windowMenuComponent
                            }
                            function ensureWindowMenu() {
                                if (!windowMenuLoader.active) windowMenuLoader.active = true
                                return windowMenu
                            }
                            function openWindowMenu(press, release, opener = null) {
                                const menu = ensureWindowMenu()
                                if (menu) {
                                    menu.openPair(press, release, opener)
                                } else {
                                    desktop.releasePopupCapture(press)
                                    desktop.releasePopupCapture(release)
                                }
                            }
                            function menuSnapshot() {
                                return windowMenu ? windowMenu.snapshot() : {
                                    application: applicationInfo.application_id, dock_id: applicationInfo.id,
                                    visible: false, opening: "", native_focused: false, items: [],
                                    state_controls: [], desktop_actions: []
                                }
                            }
                            DockButton {
                                id: applicationButton
                                dockKey: "application:" + applicationInfo.id
                                onDownChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                dockEntry: true
                                hoverEnabled: true
                                readonly property bool allowFeedback: visible && desktop.dockGeometry.visible
                                    && !shellWindow.switcherState.active && !applicationEntry.windowMenu?.visible
                                    && !shellWindow.launcherPopup?.visible && !workspaceButton.menu?.visible && !topMenusButton.menu?.visible
                                    && !dockApplications.moving && !dockApplications.pinDragActive
                                    && !applicationDrop.containsDrag
                                // An empty desktop can return Qt focus to the Dock after
                                // closing a menu without entering Dock keyboard navigation.
                                // A horizontal pass crosses each pin grip. Keep the
                                // wave continuous, but reserve the hint for the grip.
                                readonly property bool showPointerFeedback: allowFeedback && !applicationEntry.keyboardSelection
                                    && (shellWindow.iconStrip ? !pinGrip.pressed : !pinGrip.containsMouse)
                                readonly property bool nameHintNeeded: !dockLabel.visible || dockLabel.truncated
                                // The menu edge and the activation button share one
                                // icon. Keep the same name while crossing between them.
                                readonly property bool overArtwork: hovered || applicationEntry.chooserHovered
                                readonly property bool showNameHint: overArtwork && showPointerFeedback && nameHintNeeded && !pinGrip.containsMouse
                                readonly property int magnificationHeadroom: shellWindow.iconStrip ? shellWindow.dockMetric(12) : theme.dockMagnification
                                    ? shellWindow.dockMetric(10) : 0
                                readonly property int iconHeadroom: applicationEntry.compactRow ? 0 : magnificationHeadroom
                                onHoveredChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                onOverArtworkChanged: {
                                    if (overArtwork) dockHint.anchorItem = applicationButton
                                    else if (dockHint.anchorItem === applicationButton) dockHint.anchorItem = null
                                }
                                cancelDockPress: function() { cancelActivation() }
                                // Keep the enlarged hover range off the button itself. A press
                                // in the gap must not depress the neighbouring application.
                                Item {
                                    anchors.fill: parent
                                    HoverHandler {
                                        id: dockIconHover
                                        // The previous button can end before its chooser. Let the
                                        // next hover handler cover the whole fractional-pixel gap.
                                        margin: shellWindow.iconStrip ? apps.spacing : 0
                                        enabled: theme.dockMagnification
                                        blocking: false
                                        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                                    }
                                }
                                keyboardMenu: function() {
                                    applicationButton.cancelActivation()
                                    if (applicationEntry.hasMenu) applicationEntry.ensureWindowMenu()?.openKey(applicationButton)
                                }
                                anchors.fill: parent
                                anchors.leftMargin: shellWindow.compactBottom && pinGrip.visible ? pinGrip.width : 0
                                anchors.rightMargin: windowChooser.visible ? windowChooser.edgeWidth : 0
                                padding: shellWindow.regularBottom ? shellWindow.dockMetric(2) : shellWindow.dockMetric(4)
                                // Center on the entire row regardless of the optional grip and chooser.
                                readonly property bool sideArtwork: shellWindow.verticalDock && shellWindow.dockArtwork
                                    && !applicationEntry.compactRow
                                artworkPress: shellWindow.iconStrip && !theme.highContrast
                                artworkFocusInset: sideArtwork ? Math.round((applicationEntry.width - height) / 2)
                                    : shellWindow.iconStrip ? 1 : 0
                                leftPadding: shellWindow.iconStrip || sideArtwork ? 0 : shellWindow.regularBottom ? (pinGrip.visible ? pinGrip.width : 0)
                                    : shellWindow.compactBottom ? theme.tokens.space.xxs
                                    : pinGrip.visible ? pinGrip.width + shellWindow.dockMetric(theme.tokens.space.xxs) : padding
                                rightPadding: sideArtwork ? -anchors.rightMargin
                                    : shellWindow.iconStrip && windowChooser.visible ? -windowChooser.edgeWidth
                                    : shellWindow.regularBottom ? 0 : theme.tokens.space.xxs
                                topPadding: shellWindow.iconStrip || sideArtwork || applicationEntry.compactRow ? 0 : shellWindow.verticalDock
                                    ? Math.max(0, (height - shellWindow.dockMetric(41) - iconHeadroom) / 2)
                                    : iconHeadroom ? shellWindow.dockMetric(2) : padding
                                bottomPadding: sideArtwork || applicationEntry.compactRow ? 0 : padding
                                text: applicationInfo.name
                                readonly property string launchFailureReason: applicationInfo.launch_state === "failed"
                                    ? (applicationInfo.detail || "") : ""
                                onLaunchFailureReasonChanged: {
                                    if (launchFailureReason.length && activeFocus && desktop.rootFocused
                                            && desktop.dockKeyboard.active && desktop.hasAnnouncementListener())
                                        Accessible.announce(launchFailureReason, Accessible.Polite)
                                }
                                Accessible.name: {
                                    const name = applicationInfo.name
                                    switch (applicationInfo.launch_state) {
                                    case "starting": return qsTr("%1, starting").arg(name)
                                    case "running_no_window": return qsTr("%1, running without open windows").arg(name)
                                    case "failed": return qsTr("Retry %1").arg(name)
                                    case "stopped": return qsTr("Open %1").arg(name)
                                    case "unavailable": return qsTr("%1, unavailable").arg(name)
                                    default: return (applicationInfo.minimized ? qsTr("Restore %1") : qsTr("Activate %1")).arg(name)
                                    }
                                }
                                Accessible.description: {
                                    const parts = []
                                    const count = applicationInfo.window_count
                                    if ((applicationInfo.launch_state === "failed" || applicationInfo.launch_state === "unavailable")
                                            && applicationInfo.detail) {
                                        const reason = applicationInfo.detail
                                        parts.push(/[.!?…]$/.test(reason) ? reason : reason + ".")
                                    }
                                    if (count === 1)
                                        parts.push(qsTr("1 window."))
                                    else if (count > 1)
                                        parts.push(qsTr("%1 windows.").arg(count))
                                    if (applicationInfo.pinned)
                                        parts.push(qsTr("Pinned to Dock."))
                                    if (applicationInfo.recent)
                                        parts.push(qsTr("Recently closed."))
                                    if (applicationEntry.desktopActions.length > 0 || applicationInfo.can_pin
                                            || applicationInfo.launch_state === "failed") {
                                        parts.push(shellWindow.verticalDock ? qsTr("Press Shift+F10 for the application menu.")
                                            : qsTr("Press Down for the application menu."))
                                    } else if (count > 0) {
                                        parts.push(shellWindow.verticalDock ? qsTr("Press Shift+F10 to choose a window.")
                                            : qsTr("Press Down to choose a window."))
                                    }
                                    return parts.join(" ")
                                }
                                highlighted: applicationInfo.active
                                property string activationHandle: ""
                                property string launchHandle: ""
                                property string pendingLaunch: ""
                                readonly property string launchTarget: applicationInfo.desktop_id || ""
                                readonly property string launchFingerprint: applicationInfo.entry_fingerprint || ""
                                readonly property string fileDropCapability: applicationInfo.file_drop_capability || ""
                                readonly property bool rejectsFileDrop: !fileDropCapability.length
                                readonly property string launchOwnerKey: "dock:" + applicationInfo.id + ":" + (applicationInfo.instance || "")
                                PopupPress { id: applicationPopupPress }
                                PopupPress { id: rightPopupPress }
                                function cancelActivation() {
                                    returnKey = 0
                                    if (activationHandle.length)
                                        desktop.cancelDockActivation(activationHandle)
                                    activationHandle = ""
                                    if (launchHandle.length) desktop.cancelLaunchAction(launchHandle)
                                    if (pendingLaunch.length) desktop.cancelLaunchAction(pendingLaunch)
                                    launchHandle = ""
                                    pendingLaunch = ""
                                    desktop.invalidateLaunchItem(applicationButton)
                                    if (applicationPopupPress) applicationPopupPress.cancel()
                                    if (rightPopupPress) rightPopupPress.cancel()
                                }
                                // This explicit adapter overrides Qt's default
                                // accessiblePressAction. Missing clicked origin
                                // never selects the native accessibility actor.
                                Accessible.onPressAction: {
                                    cancelActivation()
                                    if (applicationTarget.length)
                                        desktop.activateDockAccessible(applicationTarget)
                                    else if (launchFingerprint.length)
                                        pendingLaunch = desktop.launchAccessible(null, applicationButton, launchTarget)
                                }
                                contentItem: Item {
                                    id: dockButtonContent
                                    readonly property int statusGap: shellWindow.dockMetric(2)
                                    readonly property real alongside: applicationEntry.compactRow && dockStatus.visible
                                        ? dockStatus.width + statusGap : 0
                                    DockContactShadow {
                                        artwork: dockIcon
                                        lift: dockIcon.visibleLift
                                        peak: launchMotion.peak
                                        x: dockIcon.x + dockIcon.width / 2 + dockIcon.spread - width / 2
                                        y: dockIcon.y + dockIcon.height - height / 2 - 1
                                    }
                                    ApplicationIcon {
                                        id: dockIcon
                                        DockHoverPlate {
                                            anchorItem: applicationButton
                                            opacity: applicationButton.down ? 0 : 1
                                        }
                                        // The software renderer can paint monogram paths over
                                        // the fixed tools. Cull offscreen tiles and rasterize
                                        // only the ones crossing the Flickable's clip edge.
                                        readonly property bool clipTile: monogram && useArtwork
                                            && dockApplications.contentExtent > dockApplications.viewportExtent
                                        readonly property real tileStart: clipTile
                                            ? shellWindow.dockAxis(applicationEntry) - dockApplications.scrollPosition : 0
                                        readonly property real tileEnd: tileStart + shellWindow.dockExtent(applicationEntry)
                                        visible: !clipTile || (tileEnd > 0 && tileStart < dockApplications.viewportExtent)
                                        layer.enabled: clipTile && visible
                                            && (tileStart < 0 || tileEnd > dockApplications.viewportExtent)
                                        layer.smooth: true
                                        frameExternal: shellWindow.iconStrip || applicationButton.sideArtwork
                                        artworkSamples: Math.max(2, maximumScale * outputDpr)
                                        info: applicationInfo
                                        // Keep the context menu owner distinct after the pointer leaves.
                                        opacity: !theme.highContrast && (contextTap.pressed || applicationEntry.ownsWindowMenu
                                            || ((applicationButton.sideArtwork || applicationButton.artworkPress) && applicationButton.down))
                                            ? 0.72 : 1
                                        onOpacityChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                        // Reserve room for the running mark and hover lift even at 48px.
                                        readonly property int preferredSize: shellWindow.shortTools ? 25
                                            : shellWindow.iconStrip ? shellWindow.stripIconSize
                                            : applicationButton.sideArtwork ? shellWindow.sideIconSize
                                            : shellWindow.dockArtwork && !theme.dockMagnification ? shellWindow.dockMetric(30)
                                            : shellWindow.dockMetric(shellWindow.regularBottom && !theme.dockMagnification
                                                ? (applicationInfo.has_icon ? 38 : 34) : 26)
                                        readonly property real availableWidth: Math.max(0, parent.width - dockButtonContent.alongside)
                                        readonly property real compactScaleLimit: 1 + applicationButton.magnificationHeadroom / preferredSize
                                        // Leave room for both focus strokes and fractional pixel rounding.
                                        readonly property int focusInset: theme.tokens.space.hairline + theme.tokens.space.xxs + 2
                                        readonly property real compactBottom: parent.height - focusInset
                                        anchors.horizontalCenter: parent.horizontalCenter
                                        anchors.horizontalCenterOffset: -dockButtonContent.alongside / 2
                                        y: applicationButton.sideArtwork ? Math.round((parent.height - height) / 2)
                                            : shellWindow.stackedArtwork && shellWindow.compactBottom
                                            ? Math.max(applicationButton.iconHeadroom,
                                                Math.floor((parent.height - height - dockStatus.height) / 2))
                                            : applicationEntry.compactRow
                                            ? Math.min((parent.height + height * maximumScale) / 2, compactBottom) - height
                                            : shellWindow.widthTrimmed && dockLayout.scrollingStrip
                                            ? Math.floor((parent.height - height) / 2)
                                            : applicationButton.iconHeadroom + (shellWindow.fittedCell
                                                ? Math.round((shellWindow.dockMetric(48) - preferredSize) / 2) : 0)
                                                - (shellWindow.widthTrimmed ? Math.round((shellWindow.bottomHeight - shellWindow.height) / 2) : 0)
                                        width: Math.min(height, availableWidth)
                                        height: applicationEntry.compactRow
                                            ? Math.max(0, Math.min(preferredSize, compactBottom - focusInset,
                                                Math.floor((compactBottom - 1) / compactScaleLimit)))
                                            : shellWindow.stackedArtwork ? Math.min(preferredSize, availableWidth) : preferredSize
                                        readonly property real maximumScale: width > 0 && height > 0
                                            ? Math.min(applicationEntry.compactRow ? compactScaleLimit
                                                : 1 + applicationButton.iconHeadroom / height, availableWidth / width,
                                                applicationButton.sideArtwork ? (parent.height - 2) / height : 2)
                                            : 1
                                        transformOrigin: applicationButton.sideArtwork ? Item.Center : Item.Bottom
                                        // At full hover the top is already flush with the viewport.
                                        // Spend part of the magnification space on lifting the base instead.
                                        scale: applicationButton.sideArtwork || visibleLift <= 0 ? dockIconMotion.value : Math.min(dockIconMotion.value,
                                            1 + (applicationButton.iconHeadroom - visibleLift) / Math.max(1, height))
                                        // Move only the artwork. Its caption, click target and pin grip stay put.
                                        DockLaunchMotion {
                                            id: launchMotion
                                            starting: applicationInfo.launch_state === "starting"
                                            // The starting glyph remains visible without repeated remote icon updates.
                                            enabled: (shellWindow.iconStrip || applicationButton.sideArtwork)
                                                && !theme.reduceMotion && !desktop.headlessPreview
                                            peak: shellWindow.dockMetric(10)
                                        }
                                        // A side Dock lifts toward the desktop, away from its status mark.
                                        // Limit the excursion to the space left by the magnified artwork.
                                        readonly property real outputDpr: desktop.panelDisplays[0]?.scale ?? Screen.devicePixelRatio
                                        // Odd physical widths need a half-pixel center to keep both edges on the pixel grid.
                                        readonly property real centerOffset: (width * scale * outputDpr) % 2 === 1
                                            ? 0.5 / outputDpr : 0
                                        readonly property real visibleLift: {
                                            const lift = launchMotion.lift * (1 - 0.5 * applicationEntry.magnificationWeight)
                                            if (!applicationButton.sideArtwork) return Math.min(Math.max(0, y), lift)
                                            // The compositor can present a fractional scale even when Qt reports an integer DPR.
                                            const dpr = outputDpr
                                            const room = Math.max(0, (parent.width - width * scale) / 2 - 1)
                                            return Math.min(Math.floor(room * dpr), Math.round(lift * dpr)) / dpr
                                        }
                                        StripSpread {
                                            id: appSpread
                                            distance: applicationEntry.stripDistance
                                            weight: applicationEntry.magnificationWeight
                                        }
                                        readonly property real spread: appSpread.value
                                        transform: Translate {
                                            x: applicationButton.sideArtwork
                                                ? dockIcon.centerOffset + (desktop.dockPosition === "left" ? 1 : -1) * dockIcon.visibleLift
                                                : dockIcon.spread
                                            y: applicationButton.sideArtwork ? 0 : -dockIcon.visibleLift
                                        }
                                        // Qt Quick applies the window DPR to provider requests.
                                        sourceSize: Qt.size(Math.max(1, Math.ceil(width * maximumScale)),
                                                            Math.max(1, Math.ceil(height * maximumScale)))
                                        DockHoverMotion {
                                            id: dockIconMotion
                                            value: 1
                                            duration: shellWindow.stripMotionDuration
                                            animated: theme.dockMagnification && !theme.reduceMotion
                                            targetValue: 1 + applicationEntry.magnificationWeight * (dockIcon.maximumScale - 1)
                                        }
                                    }
                                    Row {
                                        id: dockCaption
                                        anchors.horizontalCenter: parent.horizontalCenter
                                        // Follow the outside edge, leaving room for the pin and menu targets.
                                        anchors.horizontalCenterOffset: applicationButton.sideArtwork
                                            ? (desktop.dockPosition === "left" ? -1 : 1) * (parent.width / 2 - Math.max(7, Math.ceil(dockStatus.width / 2)))
                                            : applicationEntry.compactRow && dockStatus.visible
                                            ? (dockIcon.width + dockButtonContent.statusGap) / 2 : 0
                                        // Keep the indicator clear of the inner keyboard focus stroke.
                                        y: applicationButton.sideArtwork || applicationEntry.compactRow ? (parent.height - height) / 2
                                            : dockIcon.y + dockIcon.height + (shellWindow.iconStrip ? -1 : 1)
                                        height: Math.max(dockStatus.visible ? dockStatus.height : 0,
                                            dockLabel.visible ? dockLabel.implicitHeight : 0)
                                        spacing: dockButtonContent.statusGap
                                        Item {
                                            id: dockStatus
                                            // Follow the artwork sideways, staying on the baseline during launch.
                                            transform: Translate { x: dockIcon.spread }
                                            anchors.verticalCenter: parent.verticalCenter
                                            width: shellWindow.dockMetric(16)
                                            height: shellWindow.shortTools ? 8 : shellWindow.dockMetric(shortMark ? 9 : 14)
                                            property int transitions: 0
                                            Luma.MotionValue {
                                                id: minimizedMark
                                                targetValue: dockStatus.shortMark && dockStatus.kind === "minimized"
                                                    && !theme.dockSeparateMinimized ? 1 : 0
                                                duration: theme.tokens.motion.control
                                                animated: dockStatus.shortMark && !theme.reduceMotion && !theme.highContrast && !desktop.headlessPreview
                                                    && !theme.dockSeparateMinimized && !shellWindow.switcherState.active
                                                    && (dockStatus.kind === "running" || dockStatus.kind === "minimized")
                                                onRunningChanged: if (running) dockStatus.transitions++
                                            }
                                            readonly property bool shortMark: shellWindow.iconStrip || applicationButton.sideArtwork
                                            readonly property string kind: applicationInfo.recent ? "recent"
                                                : applicationInfo.launch_state === "running" && applicationInfo.minimized
                                                    ? "minimized" : applicationInfo.launch_state
                                            readonly property bool onGlass: theme.translucentDock && !theme.highContrast
                                            readonly property color ink: kind === "failed" || kind === "unavailable"
                                                ? theme.tokens.colors.errorStrong : onGlass ? "#ffffff" : theme.tokens.colors.text
                                            readonly property string glyph: {
                                                switch (kind) {
                                                case "starting": return "…"
                                                case "failed": return "!"
                                                case "unavailable": return "×"
                                                case "minimized": return shortMark ? "" : "↙"
                                                default: return ""
                                                }
                                            }
                                            readonly property bool runningDot: kind === "running" || kind === "running_no_window"
                                                || (kind === "minimized" && shortMark && theme.dockSeparateMinimized)
                                            visible: runningDot ? theme.dockIndicators
                                                : kind === "recent" || glyph.length > 0 || kind === "minimized"
                                            Accessible.ignored: true
                                            Rectangle {
                                                anchors.centerIn: parent
                                                visible: dockStatus.kind !== "recent" && !dockStatus.glyph.length
                                                // Local contrast stays readable across both light and dark backdrops.
                                                readonly property int diameter: shellWindow.dockMetric(shellWindow.dockArtwork ? 4 : 7)
                                                // A grouped minimized window collapses to a short line.
                                                // Separate previews already identify the minimized window.
                                                readonly property real markWidth: diameter
                                                    + (shellWindow.dockMetric(10) - diameter) * minimizedMark.value
                                                readonly property real markHeight: diameter
                                                    + (shellWindow.dockMetric(3) - diameter) * minimizedMark.value
                                                rotation: applicationButton.sideArtwork ? 90 : 0
                                                width: markWidth + (dockStatus.onGlass ? 2 : 0)
                                                height: markHeight + (dockStatus.onGlass ? 2 : 0)
                                                radius: height / 2
                                                color: dockStatus.onGlass ? "#a8101420" : "transparent"
                                                Rectangle {
                                                    anchors.centerIn: parent
                                                    width: parent.markWidth
                                                    height: parent.markHeight
                                                    radius: height / 2
                                                    color: dockStatus.kind === "running_no_window" ? "transparent" : dockStatus.ink
                                                    border.color: dockStatus.ink
                                                    border.width: 1
                                                }
                                            }
                                            Loader {
                                                active: dockStatus.kind === "recent"
                                                anchors.centerIn: parent
                                                sourceComponent: Rectangle {
                                                    width: Math.min(dockStatus.height, shellWindow.dockMetric(9))
                                                    height: width
                                                    radius: width / 2
                                                    color: dockStatus.onGlass ? "#d0101420" : "transparent"
                                                    border.color: dockStatus.ink
                                                    border.width: 1
                                                    Rectangle {
                                                        anchors.horizontalCenter: parent.horizontalCenter
                                                        y: 2
                                                        width: 1
                                                        height: Math.floor(parent.height / 2) - 1
                                                        color: dockStatus.ink
                                                    }
                                                    Rectangle {
                                                        anchors.verticalCenter: parent.verticalCenter
                                                        x: Math.floor(parent.width / 2)
                                                        width: Math.ceil(parent.width / 2) - 2
                                                        height: 1
                                                        color: dockStatus.ink
                                                    }
                                                }
                                            }
                                            readonly property bool startingDots: shortMark && kind === "starting"
                                            Row {
                                                visible: dockStatus.startingDots
                                                rotation: applicationButton.sideArtwork ? 90 : 0
                                                anchors.centerIn: parent
                                                spacing: dockStatus.onGlass ? 0 : shellWindow.dockMetric(1)
                                                Repeater {
                                                    model: dockStatus.startingDots ? 3 : 0
                                                    Rectangle {
                                                        width: shellWindow.dockMetric(3) + (dockStatus.onGlass ? 2 : 0)
                                                        height: width
                                                        radius: width / 2
                                                        color: dockStatus.ink
                                                        border.width: dockStatus.onGlass ? 1 : 0
                                                        border.color: "#a8101420"
                                                    }
                                                }
                                            }
                                            Label {
                                                anchors.centerIn: parent
                                                visible: dockStatus.glyph.length > 0 && !dockStatus.startingDots
                                                text: dockStatus.glyph
                                                style: dockStatus.onGlass ? Text.Outline : Text.Normal
                                                styleColor: dockStatus.kind === "failed" || dockStatus.kind === "unavailable"
                                                    ? "#ddffffff" : "#b0101420"
                                                color: dockStatus.ink
                                                font.pixelSize: shellWindow.dockMetric(13)
                                                font.weight: Font.DemiBold
                                                Accessible.ignored: true
                                            }
                                        }
                                        Label {
                                            id: dockLabel
                                            anchors.verticalCenter: parent.verticalCenter
                                            // Keep short labels for apps sharing the generic icon.
                                            // Named icons expose their full name on hover or keyboard focus.
                                            visible: shellWindow.regularBottom && !shellWindow.iconStrip && !applicationInfo.has_icon && implicitWidth <= width
                                            width: Math.min(implicitWidth, Math.max(0, dockButtonContent.width
                                                - (dockStatus.visible ? dockStatus.width + dockCaption.spacing : 0)))
                                            text: applicationButton.text
                                            textFormat: Text.PlainText
                                            elide: Text.ElideRight
                                            font.pixelSize: shellWindow.dockMetric(theme.tokens.font.caption)
                                            Accessible.ignored: true
                                        }
                                    }
                                }
                                DropArea {
                                    id: applicationDrop
                                    anchors.fill: parent
                                    enabled: applicationButton.enabled && !applicationButton.rejectsFileDrop
                                        && !shellWindow.switcherState.active
                                    readonly property string currentOwner: applicationButton.launchOwnerKey + ":"
                                        + applicationButton.launchFingerprint + ":" + applicationButton.fileDropCapability
                                    property string dropOwner: ""
                                    onEntered: drag => {
                                        if (!shellWindow.offersDockFiles(drag)) { drag.accepted = false; return }
                                        dropOwner = currentOwner
                                        drag.accept(Qt.CopyAction)
                                    }
                                    onExited: dropOwner = ""
                                    onContainsDragChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                    onDropped: drop => {
                                        const owner = dropOwner
                                        dropOwner = ""
                                        if (owner !== currentOwner) {
                                            drop.accepted = false
                                            if (owner) desktop.contentOpen.rejectChangedDockDrop(drop.formats)
                                            return
                                        }
                                        const bindingFormat = "application/x-luma-desktop-file-copy+json"
                                        const desktopCopy = drop.formats.indexOf(bindingFormat) >= 0
                                        if (!applicationButton.rejectsFileDrop && shellWindow.offersDockFiles(drop)
                                                && desktop.contentOpen.openDockDrop(applicationButton.launchTarget, applicationButton.launchFingerprint,
                                                    applicationButton.fileDropCapability, applicationInfo.name, applicationTarget,
                                                    drop.getDataAsArrayBuffer("text/uri-list"), desktopCopy,
                                                    desktopCopy ? drop.getDataAsArrayBuffer(bindingFormat) : new ArrayBuffer(0)))
                                            drop.accept(Qt.CopyAction)
                                        else drop.accepted = false
                                    }
                                }
                                Rectangle {
                                    anchors.fill: parent
                                    visible: applicationDrop.containsDrag
                                    color: "transparent"
                                    border.width: 2
                                    border.color: theme.tokens.colors.focus
                                    radius: theme.tokens.radius.small
                                }
                                // The hover handler extends across gaps. Qt can also deliver
                                // presses in that margin, including on the recent divider.
                                readonly property bool pressInside: pressX >= 0 && pressX < width
                                    && pressY >= 0 && pressY < height
                                onPressed: {
                                    if (pressInside) prepareActivation(0)
                                    else if (returnKey) cancelActivation()
                                }
                                onClicked: if (!returnKey) finishActivation()
                                onPrepareActivation: key => {
                                    cancelActivation()
                                    returnKey = key
                                    if (!key) applicationPopupPress.begin()
                                    if (applicationTarget.length)
                                        activationHandle = desktop.beginDockActivation(applicationTarget, desktop.captureInput())
                                    else if (launchFingerprint.length)
                                        launchHandle = desktop.beginLaunchActivation(null, applicationButton,
                                            launchTarget, desktop.captureInput())
                                }
                                onFinishActivation: {
                                    const handle = activationHandle
                                    const launch = launchHandle
                                    const popupPress = applicationPopupPress.take()
                                    activationHandle = ""
                                    launchHandle = ""
                                    desktop.releasePopupCapture(popupPress)
                                    // Keep the hint through the press, then expose the
                                    // activated window until the next hover entry.
                                    if ((launch.length || handle.length) && dockHint.anchorItem === applicationButton)
                                        dockHint.anchorItem = null
                                    if (launch.length)
                                        pendingLaunch = desktop.completeLaunchActivation(launch, desktop.captureInput())
                                    else if (handle.length)
                                        desktop.completeDockActivation(handle, desktop.captureInput())
                                }
                                onCanceled: cancelActivation()
                                onActiveFocusChanged: if (!activeFocus) cancelActivation()
                                onVisibleChanged: if (!visible) cancelActivation()
                                onEnabledChanged: if (!enabled) cancelActivation()
                                Component.onDestruction: cancelActivation()
                                onLaunchTargetChanged: cancelActivation()
                                onLaunchFingerprintChanged: cancelActivation()
                                onLaunchOwnerKeyChanged: cancelActivation()
                                Connections {
                                    target: desktop
                                    function onLaunchActionFinished(actionId, accepted, reason) {
                                        if (applicationButton.pendingLaunch === actionId)
                                            applicationButton.pendingLaunch = ""
                                    }
                                }
                                onPressAndHold: {
                                    if (!pressInside) return
                                    const press = applicationPopupPress.take()
                                    cancelActivation()
                                    const menu = applicationEntry.hasMenu ? applicationEntry.ensureWindowMenu() : null
                                    if (menu) menu.openHeld(press)
                                    else desktop.releasePopupCapture(press)
                                }
                                DockControlClick {
                                    onBeginMenu: { applicationButton.cancelActivation(); rightPopupPress.begin() }
                                    onCancelMenu: rightPopupPress.cancel()
                                    onOpenMenu: contextTap.openMenu()
                                }
                                TapHandler {
                                    id: contextTap
                                    acceptedButtons: Qt.RightButton
                                    onPressedChanged: {
                                        if (pressed) {
                                            applicationButton.cancelActivation()
                                            rightPopupPress.begin()
                                        } else {
                                            // tapped is delivered in this release
                                            // dispatch; otherwise retire its capture.
                                            const original = rightPopupPress.value
                                            Qt.callLater(function() { desktop.releasePopupCapture(original) })
                                        }
                                    }
                                    onCanceled: rightPopupPress.cancel()
                                    onTapped: openMenu()
                                    function openMenu() {
                                        const press = rightPopupPress.take()
                                        applicationButton.cancelActivation()
                                        if (applicationEntry.hasMenu)
                                            applicationEntry.openWindowMenu(press, desktop.capturePopupInput())
                                        else desktop.releasePopupCapture(press)
                                    }
                                }
                            }
                            DockToolButton {
                                id: windowChooser
                                dockKey: "chooser:" + applicationInfo.id
                                cancelDockPress: function() { cancelPopupPress() }
                                keyboardMenu: function() {
                                    windowChooser.cancelPopupPress()
                                    applicationEntry.ensureWindowMenu()?.openKey(windowChooser)
                                }
                                dockEntry: true
                                readonly property bool stripBadge: shellWindow.iconStrip && !shellWindow.fittedCell
                                readonly property real edgeWidth: stripBadge ? shellWindow.stripEdgeTarget : width
                                cornerBadge: applicationButton.sideArtwork || stripBadge
                                // Only the rounded badge extends into the application's activation area.
                                containmentMask: stripBadge ? badgeHit : null
                                QtObject {
                                    id: badgeHit
                                    function contains(point: point): bool {
                                        const size = windowChooser.width
                                        if (point.x < 0 || point.x >= size || point.y < 0 || point.y >= windowChooser.height)
                                            return false
                                        if (point.x >= size - windowChooser.edgeWidth) return true
                                        if (applicationInfo.window_count <= 1) return false
                                        const dx = point.x - size / 2
                                        const dy = point.y - size / 2
                                        return dx * dx + dy * dy <= size * size / 4
                                    }
                                }
                                // Keep the whole edge clickable without painting over the running mark.
                                Binding {
                                    target: windowChooser.background
                                    property: "opacity"
                                    when: windowChooser.cornerBadge
                                    value: 0
                                }
                                anchors.right: parent.right
                                height: parent.height
                                width: stripBadge ? 2 * shellWindow.stripEdgeTarget - 1
                                    : shellWindow.iconStrip ? shellWindow.stripEdgeTarget : shellWindow.compactBottom ? 24
                                    : shellWindow.dockMetric(shellWindow.verticalDock ? 21
                                        : applicationInfo.window_count <= 1 ? 20 : 28)
                                visible: applicationInfo.window_count > 1 || applicationEntry.desktopActions.length > 0
                                    || applicationInfo.pinned
                                padding: theme.tokens.space.none
                                text: applicationInfo.window_count > 1 ? applicationInfo.window_count + "▾" : "▾"
                                contentItem: Label {
                                    text: windowChooser.cornerBadge ? "" : shellWindow.stackedArtwork && !applicationEntry.showTools && applicationInfo.window_count <= 1 ? ""
                                        : shellWindow.verticalDock && shellWindow.dockArtwork && !applicationEntry.showTools ? ""
                                        : shellWindow.iconStrip ? (windowChooser.hovered || windowChooser.visualFocus ? "⋮" : "") : windowChooser.text
                                    color: applicationEntry.showTools || applicationInfo.window_count > 1
                                        ? theme.tokens.colors.text : theme.tokens.colors.muted
                                    font.pixelSize: Math.max(shellWindow.shortTools ? 11 : 0, shellWindow.dockMetric(theme.tokens.font.small))
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                }
                                Rectangle {
                                    visible: windowChooser.cornerBadge && applicationEntry.showTools
                                        && (!windowChooser.stripBadge || applicationInfo.window_count > 1
                                            || windowChooser.down || windowChooser.activeFocus
                                            || (windowChooser.hovered && !edgeDelay.running))
                                    anchors.horizontalCenter: parent.horizontalCenter
                                    y: Math.round((parent.width - height) / 2)
                                    width: parent.width - (windowChooser.activeFocus ? 8 : 4)
                                    height: width
                                    radius: width / 2
                                    color: windowChooser.down ? theme.tokens.colors.accentPressed
                                        : applicationInfo.window_count > 1 || windowChooser.hovered || windowChooser.activeFocus
                                            ? theme.tokens.colors.accent : "#bf293343"
                                    border.color: "#80ffffff"
                                    Luma.SubmenuChevron {
                                        visible: applicationInfo.window_count <= 1
                                        anchors.centerIn: parent
                                        rotation: 90
                                        scale: Math.min(1, parent.width / 20)
                                        ink: theme.tokens.colors.onAccent
                                    }
                                    Label {
                                        visible: applicationInfo.window_count > 1
                                        anchors.fill: parent
                                        text: String(applicationInfo.window_count)
                                        color: theme.tokens.colors.onAccent
                                        font.pixelSize: shellWindow.dockMetric(11)
                                        font.weight: Font.DemiBold
                                        fontSizeMode: Text.Fit
                                        minimumPixelSize: 7
                                        horizontalAlignment: Text.AlignHCenter
                                        verticalAlignment: Text.AlignVCenter
                                        Accessible.ignored: true
                                    }
                                }
                                Accessible.name: applicationEntry.desktopActions.length > 0 || applicationInfo.pinned
                                    ? qsTranslate("Dock", "Menu for %1").arg(applicationInfo.name) : qsTranslate("Dock", "Choose window for %1").arg(applicationInfo.name)
                                PopupPress { id: chooserPopupPress }
                                function cancelPopupPress() { if (chooserPopupPress) chooserPopupPress.cancel() }
                                onPressed: chooserPopupPress.begin()
                                onClicked: applicationEntry.openWindowMenu(chooserPopupPress.take(), desktop.capturePopupInput(), windowChooser)
                                Accessible.onPressAction: {
                                    cancelPopupPress()
                                    applicationEntry.ensureWindowMenu()?.openAccessible()
                                }
                                onCanceled: cancelPopupPress()
                                onActiveFocusChanged: if (!activeFocus) cancelPopupPress()
                                onVisibleChanged: {
                                    if (visible) return
                                    cancelPopupPress()
                                    if (activeFocus && desktop.rootFocused && !shellWindow.switcherState.active
                                            && applicationButton.visible && applicationButton.enabled) {
                                        applicationButton.forceActiveFocus(Qt.TabFocusReason)
                                        shellWindow.revealDockEntry(applicationButton)
                                        shellWindow.recordDockKeyboardFocus()
                                    }
                                }
                                onEnabledChanged: if (!enabled) cancelPopupPress()
                                Component.onDestruction: cancelPopupPress()
                            }
                            MouseArea {
                                id: pinGrip
                                anchors.left: parent.left
                                anchors.verticalCenter: parent.verticalCenter
                                z: theme.tokens.layer.overlay
                                width: shellWindow.iconStrip ? shellWindow.stripEdgeTarget : shellWindow.compactBottom ? Math.min(14, shellWindow.dockMetric(18))
                                    : shellWindow.dockMetric(18)
                                height: Math.min(parent.height, shellWindow.dockMetric(34))
                                visible: applicationInfo.pinned || (applicationInfo.can_pin && !applicationInfo.pin_candidate_id
                                    && Boolean(applicationInfo.entry_fingerprint)
                                    && (applicationInfo.launch_state === "running"
                                        || applicationInfo.launch_state === "running_no_window"))
                                acceptedButtons: Qt.LeftButton
                                hoverEnabled: true
                                preventStealing: true
                                cursorShape: pressed ? Qt.ClosedHandCursor : dockHint.menuOpen ? Qt.ArrowCursor : Qt.OpenHandCursor
                                property string errorText: ""
                                Accessible.ignored: true
                                // Keep the drag target live, but a parked pointer
                                // must not cover the keyboard selection with a tip.
                                readonly property bool showHover: containsMouse && !dockHint.menuOpen
                                    && !applicationEntry.keyboardSelection
                                readonly property bool showGrip: pressed || (showHover && !edgeDelay.running)
                                // The attached Qt tooltip would cover the icons.
                                // Use the same passive surface as application names.
                                readonly property bool showGripHint: showHover && !pressed && dockHint.overDock
                                    && applicationButton.allowFeedback
                                onShowGripHintChanged: {
                                    if (showGripHint) gripDelay.restart()
                                    else {
                                        gripDelay.stop()
                                        if (dockHint.gripAnchor === pinGrip) dockHint.gripAnchor = null
                                    }
                                }
                                Timer {
                                    id: gripDelay
                                    interval: 600
                                    onTriggered: if (pinGrip.showGripHint) dockHint.gripAnchor = pinGrip
                                }
                                readonly property string text: errorText || (!applicationInfo.pinned ? qsTr("Drag to pin")
                                    : applicationInfo.pin_left || applicationInfo.pin_right
                                        ? qsTr("Drag to reorder or remove") : qsTr("Drag away to remove"))
                                // The left Dock shares this hit target with the running
                                // indicator. Inset only the artwork, keeping the full grip.
                                readonly property int markInset: applicationButton.sideArtwork && desktop.dockPosition === "left"
                                    ? Math.max(10, shellWindow.dockMetric(10)) : 0
                                Rectangle {
                                    anchors.fill: parent
                                    anchors.leftMargin: pinGrip.markInset
                                    radius: theme.tokens.radius.small
                                    color: theme.tokens.colors.surface
                                    visible: pinGrip.showGrip
                                }
                                Grid {
                                    anchors.centerIn: parent
                                    anchors.horizontalCenterOffset: pinGrip.markInset / 2
                                    columns: 2
                                    spacing: 2
                                    // On the left edge the inset dots overlap the keyboard focus ring.
                                    // Keep the drag target active without painting over the selection.
                                    opacity: shellWindow.iconStrip || (applicationButton.sideArtwork && applicationEntry.keyboardSelection)
                                        ? (pinGrip.showGrip ? 1 : 0)
                                        : applicationEntry.showTools ? 1 : shellWindow.toolArtworkEnabled ? 0 : 0.35
                                    Repeater {
                                        model: 6
                                        Rectangle {
                                            width: 2
                                            height: 2
                                            radius: 1
                                            color: theme.tokens.colors.muted
                                        }
                                    }
                                }
                                function cancelDrag() {
                                    if (dockApplications.pinDragGrip === pinGrip)
                                        dockApplications.cancelPinDrag()
                                }
                                onPressed: mouse => {
                                    errorText = ""
                                    dockApplications.startPinDrag(pinGrip, applicationInfo,
                                        mapToItem(dockApplications, mouse.x, mouse.y))
                                }
                                onPositionChanged: mouse => {
                                    if (pressed) dockApplications.updatePinDrag(mapToItem(dockApplications, mouse.x, mouse.y))
                                }
                                onReleased: mouse => {
                                    if (dockApplications.pinDragGrip === pinGrip)
                                        errorText = dockApplications.finishPinDrag(pinGrip, mapToItem(dockApplications, mouse.x, mouse.y))
                                }
                                onCanceled: cancelDrag()
                                onVisibleChanged: if (!visible) cancelDrag()
                                Component.onDestruction: cancelDrag()
                            }
                            property Component windowMenuComponent: Popup {
                                id: windowsMenu
                                onVisibleChanged: {
                                    if (visible) dockHint.applicationMenu = windowsMenu
                                    else if (dockHint.applicationMenu === windowsMenu) dockHint.applicationMenu = null
                                }
                                // Keep initial focus for keyboard and accessibility. The
                                // pointer is still on the Dock, outside the command list.
                                property bool awaitingCommand: false
                                readonly property bool contrastEnabled: theme.highContrast
                                onContrastEnabledChanged: if (contrastEnabled) awaitingCommand = false
                                property bool openingHold: false
                                parent: applicationEntry
                                function snapshot() {
                                    const items = []
                                    for (let i = 0; i < windowItems.count; ++i) {
                                        const item = windowItems.itemAt(i)
                                        if (item) items.push({window: item.windowTarget,
                                            focused: item.activeFocus, index: i,
                                            title: item.text, workspace_label: item.workspaceLabel.text,
                                            workspace_truncated: item.workspaceLabel.truncated,
                                            workspace_stacked: item.stackWorkspace,
                                            title_geometry: shellWindow.buttonGeometry(item.titleLabel, windowsMenu.visible),
                                            workspace_geometry: shellWindow.buttonGeometry(item.workspaceLabel, windowsMenu.visible),
                                            in_view: windowsMenu.itemInView(item, windowFlick)
                                                && windowsMenu.itemInView(item, windowMenuViewport),
                                            geometry: shellWindow.buttonGeometry(item, true)})
                                    }
                                    const stateControls = []
                                    const desktopActions = []
                                    const actionToggle = shellWindow.buttonGeometry(dockActionToggle, windowsMenu.visible)
                                    actionToggle.focused = dockActionToggle.activeFocus
                                    actionToggle.pageHeight = windowsMenu.height
                                    actionToggle.in_view = dockActionToggle.visible && windowsMenu.visible
                                    actionToggle.popup_geometry = shellWindow.buttonGeometry(dockActionToggle, windowsMenu.visible, null)
                                    if (windowsMenu.visible) {
                                        for (const control of windowStateControls()) {
                                            stateControls.push({window: control.windowTarget,
                                                workspace: control.destinationWorkspace,
                                                name: control.text,
                                                operation: control.operation, focused: control.activeFocus,
                                                visible: control.visible, hovered: control.hovered,
                                                in_view: windowsMenu.actionInView(control),
                                                popup_geometry: shellWindow.buttonGeometry(control, true, null),
                                                geometry: shellWindow.buttonGeometry(control, true)})
                                        }
                                        for (let i = 0; i < desktopActionItems.count; ++i) {
                                            const control = desktopActionItems.itemAt(i)
                                            if (control) desktopActions.push({action: control.launchDesktopAction, enabled: control.enabled,
                                                name: control.text, focused: control.activeFocus, hovered: control.hovered,
                                                in_view: windowsMenu.itemInView(control, desktopActionFlick)
                                                    && windowsMenu.itemInView(control, windowMenuViewport),
                                                popup_geometry: shellWindow.buttonGeometry(control, true, null),
                                                geometry: shellWindow.buttonGeometry(control, true)})
                                        }
                                    }
                                    return {application: applicationInfo.application_id,
                                        dock_id: applicationInfo.id,
                                        visible: windowsMenu.visible, opening: windowsMenu.openingKey,
                                        native_focused: desktop.windowMenuFocused(windowsMenu),
                                        current_index: windowList.currentIndex, items: items,
                                        action_heading: shellWindow.buttonGeometry(windowActionHeading, windowsMenu.visible),
                                        action_heading_text: windowActionHeading.text,
                                        thumbnail_enabled: windowThumbnail.visible,
                                        error: windowsMenu.actionError, state_controls: stateControls,
                                        desktop_actions: desktopActions,
                                        launch_failure: windowsMenu.launchFailure,
                                        retry_action: preferenceSnapshot(dockRetry),
                                        desktop_action_toggle: actionToggle,
                                        page: page, awaiting_command: awaitingCommand,
                                        options_action: preferenceSnapshot(optionsButton),
                                        window_actions_page: preferenceSnapshot(windowPageButton),
                                        back_action: preferenceSnapshot(pageBack),
                                        pin_action: preferenceSnapshot(dockPinButton),
                                        pin_move_left: preferenceSnapshot(dockPinLeftButton),
                                        pin_move_right: preferenceSnapshot(dockPinRightButton),
                                        pin_move_start: preferenceSnapshot(dockPinStartButton),
                                        pin_move_end: preferenceSnapshot(dockPinEndButton),
                                        open_action: preferenceSnapshot(dockOpen)}
                                }
                                function preferenceSnapshot(button) {
                                    const geometry = shellWindow.buttonGeometry(button, windowsMenu.visible)
                                    geometry.popup_geometry = shellWindow.buttonGeometry(button, windowsMenu.visible, null)
                                    geometry.focused = button.activeFocus
                                    geometry.down = button.down
                                    geometry.in_view = windowsMenu.visible && windowsMenu.itemInView(button, windowMenuViewport)
                                    geometry.name = button.text
                                    geometry.truncated = button.contentItem.truncated === true
                                    return geometry
                                }
                                popupType: Popup.Window
                                palette: Luma.ControlPalette { appearance: theme }
                                property int preferredMenuWidth: 280
                                property int initialRowsHeight: 0
                                width: Math.min(preferredMenuWidth, shellWindow.dockWindowMenuWidth)
                                padding: theme.tokens.space.md
                                readonly property int heightLimit: Math.min(520, shellWindow.availableDockPopupHeight)
                                readonly property real contentHeightLimit: Math.max(1,
                                    heightLimit - topPadding - bottomPadding)
                                readonly property real scrollHeightLimit: Math.max(1, contentHeightLimit
                                    - (dockQuickActions.visible ? dockQuickActions.implicitHeight + windowMenuLayout.spacing : 0))
                                readonly property bool explicitPosition: true
                                readonly property bool trackNativePointer: true
                                readonly property bool trackNativeEnter: true
                                readonly property var nativeMenuWindow: contentItem.Window.window
                                property point openingPosition: Qt.point(0, 0)
                                // Preserve the icon centre while the list grows or shrinks.
                                readonly property point parentPosition: {
                                    const gap = theme.tokens.space.md
                                    if (!shellWindow.verticalDock)
                                        return Qt.point(openingPosition.x, -Math.ceil(height) - gap)
                                    const dock = desktop.dockGeometry
                                    const top = Math.round(dock.y + openingPosition.y - height / 2)
                                    const y = Math.max(topPanel.height, Math.min(top, desktop.outputHeight - Math.ceil(height) - gap))
                                    return Qt.point(desktop.dockPosition === "right" ? -width - gap : dock.width + gap, y - dock.y)
                                }
                                function reposition() {
                                    if (opened) desktop.repositionPopup(windowsMenu)
                                }
                                onParentPositionChanged: if (opened) Qt.callLater(reposition)
                                readonly property rect layoutGeometry: {
                                    const dock = desktop.dockGeometry
                                    // A bottom menu grows upwards. Track its fixed anchor separately
                                    // so a shorter list cannot revoke Return on the surviving row.
                                    return Qt.rect(dock.x + parentPosition.x, dock.y + openingPosition.y, width, heightLimit)
                                }
                                onLayoutGeometryChanged: if (opened) cancelPresses()
                                onHeightChanged: if (opened) cancelPresses(false, true)
                                readonly property real footerHeight: (dockFailureText.visible
                                    ? dockFailureText.implicitHeight + windowMenuContent.spacing : 0)
                                    + (dockRetry.visible ? dockRetry.implicitHeight + windowMenuContent.spacing : 0)
                                    + (optionsButton.visible ? optionsButton.implicitHeight + windowMenuContent.spacing : 0)
                                    + (windowPageButton.visible ? windowPageButton.implicitHeight + windowMenuContent.spacing : 0)
                                    + (pageBack.visible ? pageBack.implicitHeight + windowMenuContent.spacing : 0)
                                    + (dockPinButton.visible ? dockPinButton.implicitHeight + windowMenuContent.spacing : 0)
                                    + (dockPinMoves.visible ? dockPinMoves.implicitHeight + windowMenuContent.spacing : 0)
                                    + (dockPinEdges.visible ? dockPinEdges.implicitHeight + windowMenuContent.spacing : 0)
                                    + (dockOpen.visible ? dockOpen.implicitHeight + windowMenuContent.spacing : 0)
                                    + (windowMenuError.visible ? windowMenuError.implicitHeight + windowMenuContent.spacing : 0)
                                // A pair of windows can use the remaining preview space when their labels wrap.
                                readonly property real preferredWindowListHeight: windowItems.count <= 2
                                    ? windowList.implicitHeight : Math.min(96, windowList.implicitHeight)
                                // Two-window arrangements add a heading and four controls. Trim
                                // the preview before pushing Close and Pin below the viewport.
                                readonly property real previewBudget: !windowInfo.companion ? 116 : Math.max(72,
                                    scrollHeightLimit - footerHeight - preferredWindowListHeight
                                    - windowActionHeading.implicitHeight - companionHeading.implicitHeight
                                    - windowStateGrid.implicitHeight - 4 * windowMenuContent.spacing)
                                readonly property real previewHeight: Math.max(0, Math.min(116, previewBudget,
                                    Math.floor(scrollHeightLimit / 3),
                                    scrollHeightLimit - preferredWindowListHeight - windowMenuContent.spacing))
                                // Keep the preview and window list together. The outer viewport
                                // can scroll longer sets of actions and footer controls into view.
                                readonly property real windowBodyHeight: Math.max(
                                    preferredWindowListHeight + (windowThumbnail.visible
                                        ? previewHeight + windowMenuContent.spacing : 0),
                                    scrollHeightLimit - footerHeight - windowActionHeading.implicitHeight
                                        - windowStateGrid.implicitHeight - 2 * windowMenuContent.spacing)
                                focus: true
                                closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
                                property string openingKey: ""
                                property Item keyboardOpener: null
                                property Item minimizedAnchor: null
                                property string pendingAction: ""
                                property string pendingLaunch: ""
                                property string pendingLaunchError: ""
                                property string actionError: ""
                                property string dockActionRow: ""
                                property string openingInstance: ""
                                property string dockActionDesktop: ""
                                property string dockActionFingerprint: ""
                                readonly property bool samePinnedApplication: dockPinWasPinned && applicationInfo.pinned
                                    && dockActionRow === String(applicationInfo.id) && dockPinId === applicationInfo.pin_id
                                    && dockActionDesktop === (applicationInfo.desktop_id || "")
                                readonly property bool sameRecentApplication: dockWasRecent && applicationInfo.recent
                                    && dockActionRow === String(applicationInfo.id)
                                    && dockActionDesktop === (applicationInfo.desktop_id || "")
                                // The original instance can retire while its pinned row stays live.
                                // A fresh action can target the stopped pin, or the captured instance.
                                readonly property string dockActionInstance: samePinnedApplication
                                    && !applicationInfo.window_count && !applicationInfo.instance ? "" : openingInstance
                                readonly property bool desktopActionOwnerAvailable: dockActionDesktop.length > 0
                                    && applicationInfo.desktop_id === dockActionDesktop
                                    && (applicationInfo.instance || "") === dockActionInstance
                                readonly property bool failedLaunch: applicationInfo.launch_state === "failed"
                                    && String(applicationInfo.id) === dockActionRow
                                    && (applicationInfo.instance || "") === dockActionInstance
                                    && (applicationInfo.desktop_id || "") === dockActionDesktop
                                readonly property string launchFailure: failedLaunch
                                    ? (applicationInfo.detail || qsTr("The application could not start.")) : ""
                                property string dockPinId: ""
                                property string dockPinFingerprint: ""
                                property string dockPinCandidateName: ""
                                readonly property bool hasPinTarget: applicationInfo.can_pin && dockPinId.length > 0
                                    && dockPinId === (applicationInfo.pin_candidate_id || applicationInfo.pin_id || "")
                                    && dockPinFingerprint === (applicationInfo.pin_candidate_fingerprint || applicationInfo.entry_fingerprint || "")
                                    && applicationInfo.pinned === dockPinWasPinned
                                // Keep a single native popup, opening and input grab across all pages.
                                // The dedicated chooser and keyboard preview retain direct layout access.
                                property bool compactEntry: false
                                property string page: "main"
                                readonly property bool options: page === "options"
                                readonly property bool detail: page === "window" || (!compactEntry && page === "main")
                                property bool returnToActions: false
                                onHasPinTargetChanged: {
                                    if (visible && options && !hasPinTarget) {
                                        cancelPresses()
                                        focusMenuControl(pageBack)
                                    }
                                }
                                function changePage(next) {
                                    if (!visible || !openingKey || pendingAction || pendingLaunch || next === page) return
                                    if (next === "options" && !optionsButton.visible) return
                                    if (next === "window" && !windowPageButton.visible) return
                                    cancelPresses()
                                    awaitingCommand = false
                                    const previous = page
                                    if (previous === "main") returnToActions = showingDesktopActions
                                    page = next
                                    showingDesktopActions = page === "main" && returnToActions && applicationActions.length > 0
                                    windowMenuViewport.contentY = 0
                                    const original = openingKey
                                    Qt.callLater(function() {
                                        if (!visible || openingKey !== original || page !== next) return
                                        if (options) focusMenuControl(dockPinButton.visible ? dockPinButton : pageBack)
                                        else if (page === "window") {
                                            if (windowStateControls().some(item => item.enabled && item.visible)) moveStateFocus(null, 1)
                                            else focusMenuControl(pageBack)
                                        } else {
                                            const opener = previous === "options" ? optionsButton : windowPageButton
                                            if (opener.visible) focusMenuControl(opener)
                                            else if (windowItems.count) choose(windowList.currentIndex)
                                            else focusEmptyMenu()
                                        }
                                        refreshThumbnail()
                                        shellWindow.recordSwitcherUi()
                                    })
                                }
                                property bool dockPinWasPinned: false
                                property bool dockWasRecent: false
                                property string dockPinLeft: ""
                                property string dockPinRight: ""
                                property string dockPinStart: ""
                                property string dockPinEnd: ""
                                property bool showingDesktopActions: false
                                property string selectedWindowTarget: ""
                                property var windowInfo: ({available: false})
                                readonly property var applicationActions: {
                                    const actions = applicationEntry.desktopActions
                                    if (dockActionDesktop !== "org.luma.Files.desktop") return actions
                                    const operations = windowItems.count ? windowInfo.enabled_operations || [] : []
                                    return Array.from(actions).filter(action =>
                                        !["OpenFilesystem", "OpenDesktop", "OpenDocuments", "OpenDownloads"].includes(action.desktop_action)
                                        && !(action.desktop_action === "NewWindow" && operations.includes("new_files_window"))
                                        && !(action.desktop_action === "OpenTrash" && operations.includes("open_files_trash")))
                                }
                                readonly property bool needsActionToggle: showingDesktopActions ? windowItems.count > 0
                                    : applicationActions.length > 0
                                readonly property var filesQuickActions: [
                                    {operation: "new_files_window", label: qsTranslate("DesktopCommand", "New Window")},
                                    {operation: "open_files_trash", label: qsTranslate("DesktopCommand", "Open Trash")}
                                ]
                                readonly property bool showsFilesQuickActions: {
                                    const operations = windowInfo.enabled_operations || []
                                    return !showingDesktopActions && filesQuickActions.some(action => operations.includes(action.operation))
                                }
                                function windowStateControls() {
                                    const controls = []
                                    for (const repeater of [quickWindowItems, windowStateItems, windowWorkspaceItems]) {
                                        for (let i = 0; i < (repeater?.count || 0); ++i) {
                                            const control = repeater.itemAt(i)
                                            if (control) controls.push(control)
                                        }
                                    }
                                    return controls
                                }
                                function focusedStateControl() {
                                    return windowStateControls().find(control => control.activeFocus) || null
                                }
                                function refreshWindowInfo() {
                                    if (!visible) return
                                    const focused = focusedStateControl()
                                    windowInfo = desktop.menuWindowInfo(selectedWindowTarget)
                                    if (!focused || (focused.enabled && focused.visible)) return
                                    const original = openingKey
                                    const target = selectedWindowTarget
                                    Qt.callLater(function() {
                                        if (!visible || openingKey !== original || selectedWindowTarget !== target
                                                || pendingAction.length || !desktop.windowMenuFocused(windowsMenu)) return
                                        const current = focusedStateControl()
                                        if ((current && current.enabled && current.visible)
                                                || footerControls().some(control => control.activeFocus)) return
                                        const row = windowItems.itemAt(windowList.currentIndex)
                                        if (row && !row.activeFocus) choose(windowList.currentIndex)
                                    })
                                }
                                function itemInView(item, viewport) {
                                    const top = item.mapToItem(viewport.contentItem, 0, 0).y
                                    return item.visible && top >= viewport.contentY
                                        && top + item.height <= viewport.contentY + viewport.height
                                }
                                function reveal(item, viewport) {
                                    const top = item.mapToItem(viewport.contentItem, 0, 0).y
                                    const bottom = top + item.height
                                    viewport.contentY = Math.max(0, Math.min(viewport.contentHeight - viewport.height,
                                        Math.max(bottom - viewport.height, Math.min(top, viewport.contentY))))
                                }
                                function actionInView(control) {
                                    return control.parent === dockQuickActions ? control.visible
                                        : itemInView(control, windowMenuViewport)
                                }
                                function revealMenuControl(control) {
                                    if (control.parent !== dockQuickActions) reveal(control, windowMenuViewport)
                                }
                                function revealFocusedControl() {
                                    if (!visible || !desktop.windowMenuFocused(windowsMenu)) return
                                    let control = focusedStateControl() || footerControls().find(item => item.activeFocus)
                                    if (!control && showingDesktopActions) {
                                        control = desktopActionItems.itemAt(focusedDesktopActionIndex())
                                        if (control) reveal(control, desktopActionFlick)
                                    } else if (!control) {
                                        const row = windowItems.itemAt(windowList.currentIndex)
                                        if (row && row.activeFocus) {
                                            control = row
                                            reveal(control, windowFlick)
                                        }
                                    }
                                    if (control && control.visible && control.enabled) {
                                        revealMenuControl(control)
                                        shellWindow.recordSwitcherUi()
                                    }
                                }
                                function refreshThumbnail() {
                                    // The menu can stay open with its preview scrolled out of view.
                                    if (visible) desktop.identifyDockWindowMenu(windowsMenu)
                                    if (visible && selectedWindowTarget.length && itemInView(windowThumbnail, windowMenuViewport))
                                        desktop.showDockThumbnail(windowsMenu, thumbnailViewport,
                                            applicationTarget, selectedWindowTarget)
                                    else desktop.clearDockThumbnail(windowsMenu)
                                }
                                onSelectedWindowTargetChanged: {
                                    refreshWindowInfo()
                                    Qt.callLater(refreshThumbnail)
                                }
                                Connections {
                                    target: desktop
                                    function onChanged() {
                                        windowsMenu.refreshWindowInfo()
                                        if (windowsMenu.visible) {
                                            Qt.callLater(windowsMenu.refreshThumbnail)
                                            Qt.callLater(shellWindow.recordSwitcherUi)
                                        }
                                    }
                                    function onPopupPointerMoved(popup, x, y, held) {
                                        if (popup !== windowsMenu || (held && !windowsMenu.openingHold) || windowsMenu.pendingAction.length) return
                                        // Layout can move a footer under a stationary pointer while
                                        // reopening. Only actual pointer motion should take keyboard focus.
                                        for (const button of windowsMenu.footerControls()) {
                                            if (button.enabled && button.contains(button.mapFromGlobal(x, y))
                                                    && windowsMenu.itemInView(button, windowMenuViewport)) {
                                                windowsMenu.awaitingCommand = false
                                                button.forceActiveFocus(Qt.MouseFocusReason)
                                                return
                                            }
                                        }
                                        if (windowsMenu.showingDesktopActions) {
                                            for (let i = 0; i < desktopActionItems.count; ++i) {
                                                const item = desktopActionItems.itemAt(i)
                                                if (item?.enabled && item.contains(item.mapFromGlobal(x, y))
                                                        && windowsMenu.itemInView(item, desktopActionFlick)
                                                        && windowsMenu.itemInView(item, windowMenuViewport)) {
                                                    windowsMenu.awaitingCommand = false
                                                    item.forceActiveFocus(Qt.MouseFocusReason)
                                                    return
                                                }
                                            }
                                            return
                                        }
                                        // A reposition can put an action under a footer hover.
                                        // Keep following the pointer across action rows, without
                                        // replacing focus chosen by keyboard navigation.
                                        if (!held) {
                                            const controls = windowsMenu.windowStateControls()
                                            const byMouse = item => item.activeFocus && item.focusReason === Qt.MouseFocusReason
                                            if (windowsMenu.footerControls().some(byMouse) || controls.some(byMouse)) {
                                                for (const control of controls) {
                                                    if (control.enabled && control.contains(control.mapFromGlobal(x, y))
                                                            && windowsMenu.actionInView(control)) {
                                                        control.forceActiveFocus(Qt.MouseFocusReason)
                                                        return
                                                    }
                                                }
                                            }
                                        }
                                        if (!windowFlick.visible) return
                                        const at = windowFlick.mapFromGlobal(x, y)
                                        if (at.x < 0 || at.y < 0 || at.x >= windowFlick.width || at.y >= windowFlick.height)
                                            return
                                        const point = windowFlick.mapToItem(windowList, at.x, at.y)
                                        const row = windowList.childAt(point.x, point.y)
                                        if (row && row.windowTarget !== undefined && !row.activeFocus) {
                                            row.forceActiveFocus(Qt.MouseFocusReason)
                                            Qt.callLater(shellWindow.recordSwitcherUi)
                                        }
                                    }
                                }
                                function refreshSelectedWindow() {
                                    const item = windowItems.itemAt(windowList.currentIndex)
                                    selectedWindowTarget = item ? item.windowTarget : ""
                                }
                                function windowItemsChanged(removedTarget) {
                                    // Closing unloads the row model. Do not queue focus work
                                    // against delegates whose context is being destroyed.
                                    if (!visible) {
                                        selectedWindowTarget = ""
                                        windowList.currentIndex = -1
                                        return
                                    }
                                    if (removedTarget.length && removedTarget === minimizedAnchor?.windowTarget) {
                                        close()
                                        return
                                    }
                                    // Repeater.itemAt() has no dependency for a
                                    // row removed at the same selected index.
                                    // Revoke the removed selection immediately.
                                    // Other rows may change without replacing
                                    // the original selected window or gesture.
                                    const lostSelection = removedTarget.length && removedTarget === selectedWindowTarget
                                    if (lostSelection && page === "window") {
                                        close()
                                        return
                                    }
                                    if (lostSelection) {
                                        cancelPresses()
                                        selectedWindowTarget = ""
                                    }
                                    // Capture the focused row before Column repositions the survivors.
                                    const focusedRow = removedTarget.length && !lostSelection
                                        ? windowList.children.find(item => item.activeFocus
                                            && item.windowTarget === selectedWindowTarget) : null
                                    const keepInView = focusedRow && itemInView(focusedRow, windowFlick)
                                        && itemInView(focusedRow, windowMenuViewport)
                                    const original = openingKey
                                    Qt.callLater(function() {
                                        if (selectedWindowTarget.length) {
                                            for (let i = 0; i < windowItems.count; ++i) {
                                                const item = windowItems.itemAt(i)
                                                if (item && item.windowTarget === selectedWindowTarget) {
                                                    windowList.currentIndex = i
                                                    break
                                                }
                                            }
                                        }
                                        if (windowList.currentIndex >= windowItems.count)
                                            windowList.currentIndex = windowItems.count - 1
                                        refreshSelectedWindow()
                                        const row = windowItems.itemAt(windowList.currentIndex)
                                        if (visible && openingKey === original && desktop.windowMenuFocused(windowsMenu)
                                                && !footerControls().some(control => control.activeFocus)) {
                                            if (showingDesktopActions) {
                                                // Window updates can hide Back or replace the focused action.
                                                if (focusedDesktopActionIndex() < 0) focusDesktopAction(0)
                                            } else if (lostSelection) {
                                                if (row && !row.activeFocus) choose(windowList.currentIndex)
                                                else if (!windowItems.count) {
                                                    const sameInstance = openingInstance.length && desktopActionOwnerAvailable
                                                        && String(applicationInfo.id) === dockActionRow
                                                    if (samePinnedApplication || sameInstance) focusEmptyMenu()
                                                }
                                            } else if (keepInView && row === focusedRow && row.activeFocus) {
                                                windowList.forceLayout()
                                                revealFocusedControl()
                                            }
                                        }
                                        shellWindow.recordSwitcherUi()
                                    })
                                }
                                function moveStateFocus(control, direction) {
                                    if (!visible || !selectedWindowTarget.length) return
                                    if (windowPageButton.visible) {
                                        changePage("window")
                                        return
                                    }
                                    const controls = windowStateControls().filter(item => item.visible && item.enabled)
                                    if (!controls.length) return
                                    const index = controls.indexOf(control)
                                    if (control && index < 0) return
                                    if (index === 0 && direction < 0) choose(windowList.currentIndex)
                                    else focusMenuControl(controls[(index + direction + controls.length) % controls.length])
                                }
                                Component.onCompleted: desktop.registerPopup(windowsMenu)
                                function openAtEntry(opener = null, anchor = null, pointer = false, held = false) {
                                    // Reopening creates the action delegates before the new row is selected.
                                    // Keep the last window's commands out of that first accessibility update.
                                    if (!visible && windowInfo.available) windowInfo = {available: false}
                                    compactEntry = pointer && !anchor && !opener
                                    page = "main"
                                    openingHold = held && !applicationInfo.window_count
                                    awaitingCommand = pointer && !theme.highContrast && !applicationInfo.window_count
                                    shellWindow.returningDockMenu = null
                                    keyboardOpener = !pointer && desktop.rootFocused && opener?.activeFocus ? opener : null
                                    minimizedAnchor = anchor
                                    // Pointer scrolling may have moved the keyboard opener out of view.
                                    if (keyboardOpener) shellWindow.revealDockEntry(keyboardOpener)
                                    // Size before anchoring and keep the width until dismissal.
                                    // Stopped pins and recents without app actions have no preview.
                                    const simple = (applicationInfo.recent || applicationInfo.pinned)
                                        && !applicationEntry.desktopActions.length && !applicationInfo.window_count
                                        && applicationInfo.launch_state === "stopped" && applicationInfo.entry_fingerprint
                                    initialRowsHeight = 0
                                    preferredMenuWidth = 280
                                    if (simple) {
                                        // The launch identity is bound onOpened. Measure the actual
                                        // label and reserve the rows before the first buffer maps.
                                        dockPinWasPinned = applicationInfo.pinned
                                        const rows = [dockOpen]
                                        if (applicationInfo.can_pin) rows.push(optionsButton)
                                        const left = applicationInfo.pin_left
                                        const right = applicationInfo.pin_right
                                        // Reserve width for the second page without reserving its height.
                                        const movesWidth = left && right ? dockPinLeftButton.implicitWidth
                                            + dockPinMoves.spacing + dockPinRightButton.implicitWidth : 0
                                        const widest = Math.max(movesWidth, dockPinButton.implicitWidth,
                                            dockPinStartButton.implicitWidth, dockPinEndButton.implicitWidth,
                                            ...rows.map(row => row.implicitWidth))
                                        preferredMenuWidth = Math.min(280, Math.max(168,
                                            Math.ceil(widest + 2 * (padding + theme.tokens.space.panel))))
                                        initialRowsHeight = rows.reduce((sum, row) => sum + row.implicitHeight, 0)
                                            + (rows.length - 1) * windowMenuContent.spacing
                                    }
                                    const target = anchor || applicationEntry
                                    if (shellWindow.verticalDock) {
                                        openingPosition = target.mapToItem(shellWindow.contentItem, 0, target.height / 2)
                                    } else {
                                        const center = target.mapToItem(shellWindow.contentItem, target.width / 2, 0)
                                        const dock = desktop.dockGeometry
                                        openingPosition = shellWindow.dockPopupPosition(
                                            Math.round(dock.x + center.x - width / 2), dock.y, width)
                                    }
                                    open()
                                }
                                function openKey(opener, anchor = null) {
                                    if (desktop.beginPopupInput(windowsMenu, 1, desktop.capturePopupInput(), ""))
                                        openAtEntry(opener, anchor)
                                }
                                function openPair(press, release, opener = null, anchor = null) {
                                    const fromKeyboard = opener && desktop.popupCaptureTrigger(press) === 3 // Space pair
                                    if (desktop.beginPopupInput(windowsMenu, 0, press, release))
                                        openAtEntry(opener, anchor, !fromKeyboard)
                                }
                                function openHeld(press) {
                                    if (desktop.beginPopupInput(windowsMenu, 5, press, "")) openAtEntry(null, null, true, true)
                                }
                                function openAccessible() {
                                    if (desktop.beginPopupAccessible(windowsMenu)) openAtEntry()
                                }
                                function restoreOpener() {
                                    const opener = keyboardOpener
                                    keyboardOpener = null
                                    const control = opener?.visible && opener.enabled ? opener : applicationButton
                                    if (opener && control.visible && control.enabled) {
                                        control.forceActiveFocus(Qt.TabFocusReason)
                                        shellWindow.revealDockEntry(control)
                                        shellWindow.recordDockKeyboardFocus()
                                    }
                                }
                                function cancelPresses(keepKeyboardWindowPresses = false, keepFocusedWindow = false) {
                                    // The repeater can still reference a delegate whose QML methods
                                    // have already been cleared during menu teardown.
                                    dockRetry?.cancelActivation?.()
                                    dockOpen?.cancelActivation?.()
                                    optionsButton?.cancelConfirmation?.()
                                    pageBack?.cancelConfirmation?.()
                                    windowPageButton?.cancelConfirmation?.()
                                    dockPinButton?.cancelConfirmation?.()
                                    dockPinLeftButton?.cancelConfirmation?.()
                                    dockPinRightButton?.cancelConfirmation?.()
                                    dockPinStartButton?.cancelConfirmation?.()
                                    dockPinEndButton?.cancelConfirmation?.()
                                    for (let i = 0; i < windowItems.count; ++i) {
                                        const item = windowItems.itemAt(i)
                                        const retained = keepFocusedWindow && item?.activeFocus && item.windowTarget === selectedWindowTarget
                                        if (!(keepKeyboardWindowPresses || retained) || !item?.activationKey)
                                            item?.cancelActivation?.()
                                    }
                                    for (const item of windowStateControls()) {
                                        // A sibling closing can also shrink the menu while
                                        // Return is held on a state action for the surviving window.
                                        const retained = keepFocusedWindow && item?.activeFocus && item.windowTarget === selectedWindowTarget
                                        if (!(keepKeyboardWindowPresses || retained) || !item?.stateKey)
                                            item?.cancelState?.()
                                    }
                                    for (let i = 0; i < desktopActionItems.count; ++i) {
                                        desktopActionItems.itemAt(i)?.cancelActivation?.()
                                    }
                                }
                                function cancelPendingLaunch() {
                                    const original = pendingLaunch
                                    pendingLaunch = ""
                                    pendingLaunchError = ""
                                    if (original.length) desktop.cancelLaunchAction(original)
                                }
                                function footerControls() {
                                    return [dockRetry, dockActionToggle, windowPageButton, optionsButton, pageBack,
                                            dockPinButton, dockPinLeftButton, dockPinRightButton,
                                            dockPinStartButton, dockPinEndButton, dockOpen]
                                        .filter(control => control.visible)
                                }
                                function clearRememberedFocus() {
                                    for (const repeater of [windowItems, quickWindowItems, windowStateItems,
                                            windowWorkspaceItems, desktopActionItems]) {
                                        for (let i = 0; i < repeater.count; ++i) {
                                            const item = repeater.itemAt(i)
                                            if (item?.focus) item.focus = false
                                        }
                                    }
                                    for (const control of footerControls()) {
                                        if (control.focus) control.focus = false
                                    }
                                }
                                function focusMenuControl(control) {
                                    control.forceActiveFocus(Qt.TabFocusReason)
                                    revealMenuControl(control)
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                function focusEmptyMenu() {
                                    if (dockRetry.visible && dockRetry.enabled) focusMenuControl(dockRetry)
                                    else if (applicationActions.length) showDesktopActions(true)
                                    else {
                                        const control = footerControls().find(item => item.enabled)
                                        if (control) focusMenuControl(control)
                                    }
                                }
                                function focusDesktopAction(index, direction = 1) {
                                    cancelPresses()
                                    const count = desktopActionItems.count
                                    const footer = footerControls()
                                    const total = count + footer.length
                                    if (!total) return
                                    let next = (index + total) % total
                                    for (let step = 0; step < total; ++step) {
                                        const candidate = next < count ? desktopActionItems.itemAt(next) : footer[next - count]
                                        if (candidate?.enabled) break
                                        if (step + 1 === total) return
                                        next = (next + direction + total) % total
                                    }
                                    if (actionError.length) {
                                        const previous = focusedDesktopActionIndex()
                                        if (previous >= 0 && previous !== next) actionError = ""
                                    }
                                    const item = next < count ? desktopActionItems.itemAt(next) : null
                                    if (item) {
                                        item.forceActiveFocus(Qt.TabFocusReason)
                                        reveal(item, desktopActionFlick)
                                        reveal(item, windowMenuViewport)
                                    } else if (next >= count) focusMenuControl(footer[next - count])
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                function focusedDesktopActionIndex() {
                                    for (let i = 0; i < desktopActionItems.count; ++i) {
                                        const item = desktopActionItems.itemAt(i)
                                        if (item && item.activeFocus) return i
                                    }
                                    return -1
                                }
                                function showDesktopActions(show) {
                                    if (pendingAction.length) return
                                    if (show && !applicationActions.length) return
                                    if (!show && !windowItems.count) return
                                    cancelPresses()
                                    cancelPendingLaunch()
                                    actionError = ""
                                    showingDesktopActions = show
                                    windowMenuViewport.contentY = 0
                                    const original = openingKey
                                    Qt.callLater(function() {
                                        if (!visible || openingKey !== original) return
                                        if (showingDesktopActions) focusDesktopAction(0)
                                        else choose(Math.max(0, windowList.currentIndex))
                                    })
                                    Qt.callLater(refreshThumbnail)
                                }
                                function choose(index) {
                                    if (!visible || !openingKey.length
                                            || desktop.windowMenuOpening(windowsMenu) !== openingKey) return
                                    const count = windowItems.count
                                    const footer = footerControls()
                                    const total = count + footer.length
                                    if (!total) return
                                    cancelPresses()
                                    const next = (index + total) % total
                                    if (next >= count) {
                                        focusMenuControl(footer[next - count])
                                        return
                                    }
                                    windowList.currentIndex = next
                                    const item = windowItems.itemAt(next)
                                    if (item) {
                                        item.forceActiveFocus(Qt.TabFocusReason)
                                        reveal(item, windowFlick)
                                        if (windowThumbnail.visible) windowMenuViewport.contentY = 0
                                        else reveal(item, windowMenuViewport)
                                    }
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                                function pageMenu(direction) {
                                    const actions = showingDesktopActions
                                    const items = actions ? desktopActionItems : windowItems
                                    const list = actions ? desktopActionList : windowList
                                    const viewport = actions ? desktopActionFlick : windowFlick
                                    const index = actions ? focusedDesktopActionIndex() : Math.max(0, windowList.currentIndex)
                                    if (index < 0) {
                                        if (direction < 0) focusDesktopAction(items.count - 1, -1)
                                        return
                                    }
                                    const item = items.itemAt(index)
                                    if (!item || item.height <= 0) return
                                    const top = viewport.mapToItem(windowMenuViewport.contentItem, 0, 0).y
                                    const height = Math.min(viewport.height, windowMenuViewport.height - top)
                                    const step = Math.max(1, Math.floor((height + list.spacing)
                                        / (item.height + list.spacing)))
                                    const next = Math.max(0, Math.min(items.count - 1, index + direction * step))
                                    if (actions) focusDesktopAction(next, direction > 0 ? -1 : 1)
                                    else choose(next)
                                }
                                function tabWindows(direction) {
                                    const controls = []
                                    for (const group of [windowItems, quickWindowItems, windowStateItems]) {
                                        for (let i = 0; i < group.count; ++i) {
                                            const item = group.itemAt(i)
                                            if (item && item.visible && item.enabled)
                                                controls.push({item: item, windowIndex: group === windowItems ? i : -1})
                                        }
                                    }
                                    for (const item of footerControls()) {
                                        if (item.enabled) controls.push({item: item, windowIndex: -1})
                                    }
                                    if (!controls.length) return false
                                    const current = controls.findIndex(control => control.item.activeFocus)
                                    const next = current < 0 ? (direction < 0 ? controls.length - 1 : 0)
                                        : (current + direction + controls.length) % controls.length
                                    const control = controls[next]
                                    if (control.windowIndex >= 0) choose(control.windowIndex)
                                    else {
                                        cancelPresses()
                                        focusMenuControl(control.item)
                                    }
                                    return true
                                }
                                function handleKey(event) {
                                    if (page !== "main" && (event.key === Qt.Key_Escape || event.key === Qt.Key_Left)) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) changePage("main")
                                        return true
                                    }
                                    if (options && [Qt.Key_Tab, Qt.Key_Backtab, Qt.Key_Up, Qt.Key_Down, Qt.Key_Right,
                                                    Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown].includes(event.key)) {
                                        const controls = footerControls().filter(item => item.enabled)
                                        event.accepted = true
                                        cancelPresses()
                                        if (!controls.length) return true
                                        const previous = controls.findIndex(item => item.activeFocus)
                                        const backward = event.key === Qt.Key_Backtab || event.key === Qt.Key_Up
                                            || (event.key === Qt.Key_Tab && event.modifiers & Qt.ShiftModifier)
                                        const index = [Qt.Key_Home, Qt.Key_PageUp].includes(event.key) ? 0
                                            : [Qt.Key_End, Qt.Key_PageDown].includes(event.key) ? controls.length - 1
                                            : (previous + (backward ? -1 : 1) + controls.length) % controls.length
                                        focusMenuControl(controls[index])
                                        return true
                                    }
                                    if (event.key === Qt.Key_Escape) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) {
                                            if (keyboardOpener && desktop.windowMenuFocused(windowsMenu))
                                                shellWindow.returningDockMenu = windowsMenu
                                            cancelPresses()
                                            desktop.cancelWindowMenu(windowsMenu)
                                            close()
                                        }
                                        return true
                                    }
                                    if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
                                    if (awaitingCommand && [Qt.Key_Down, Qt.Key_Up, Qt.Key_Left, Qt.Key_Right,
                                            Qt.Key_Tab, Qt.Key_Backtab, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp,
                                            Qt.Key_PageDown, Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter].includes(event.key)) {
                                        awaitingCommand = false
                                        if (event.key === Qt.Key_Down) {
                                            event.accepted = true
                                            return true
                                        }
                                    }
                                    const count = showingDesktopActions ? desktopActionItems.count : windowItems.count
                                    if (count && (event.key === Qt.Key_Home || event.key === Qt.Key_End)) {
                                        event.accepted = true
                                        if (!pendingAction.length) {
                                            const next = event.key === Qt.Key_Home ? 0 : count - 1
                                            if (showingDesktopActions) focusDesktopAction(next, event.key === Qt.Key_End ? -1 : 1)
                                            else choose(next)
                                        }
                                        return true
                                    }
                                    if (count && (event.key === Qt.Key_PageUp || event.key === Qt.Key_PageDown)) {
                                        event.accepted = true
                                        if (!pendingAction.length)
                                            pageMenu(event.key === Qt.Key_PageUp ? -1 : 1)
                                        return true
                                    }
                                    if (!showingDesktopActions && (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab)) {
                                        const backward = event.key === Qt.Key_Backtab || (event.modifiers & Qt.ShiftModifier)
                                        event.accepted = tabWindows(backward ? -1 : 1)
                                        return event.accepted
                                    }
                                    if (showingDesktopActions && event.key === Qt.Key_Left && windowItems.count > 0) {
                                        event.accepted = true
                                        if (!event.isAutoRepeat) showDesktopActions(false)
                                        return true
                                    }
                                    let direction = 0
                                    if (event.key === Qt.Key_Up || event.key === Qt.Key_Left
                                            || event.key === Qt.Key_Backtab) direction = -1
                                    else if (event.key === Qt.Key_Down || event.key === Qt.Key_Right) direction = 1
                                    else if (event.key === Qt.Key_Tab) direction = event.modifiers & Qt.ShiftModifier ? -1 : 1
                                    if (!direction) return false
                                    event.accepted = true
                                    const footerIndex = footerControls().findIndex(control => control.activeFocus)
                                    if (showingDesktopActions) {
                                        const actionIndex = footerIndex < 0 ? focusedDesktopActionIndex() : -1
                                        const index = actionIndex >= 0 ? actionIndex
                                            : desktopActionItems.count + Math.max(0, footerIndex)
                                        focusDesktopAction(index + direction, direction)
                                    } else {
                                        const index = footerIndex >= 0 ? windowItems.count + footerIndex : windowList.currentIndex
                                        choose(index + direction)
                                    }
                                    return true
                                }
                                onOpened: {
                                    pendingAction = ""
                                    actionError = applicationInfo.launch_state === "unavailable" ? applicationInfo.detail : ""
                                    windowMenuViewport.contentY = 0
                                    dockActionRow = String(applicationInfo.id)
                                    openingInstance = applicationInfo.instance || ""
                                    dockActionDesktop = applicationInfo.desktop_id || ""
                                    dockActionFingerprint = applicationInfo.entry_fingerprint || ""
                                    dockPinId = applicationInfo.pin_candidate_id || applicationInfo.pin_id || ""
                                    dockPinFingerprint = applicationInfo.pin_candidate_fingerprint || applicationInfo.entry_fingerprint || ""
                                    dockPinCandidateName = applicationInfo.pin_candidate_name || ""
                                    dockPinWasPinned = applicationInfo.pinned
                                    dockWasRecent = applicationInfo.recent
                                    dockPinLeft = applicationInfo.pin_left || ""
                                    dockPinRight = applicationInfo.pin_right || ""
                                    dockPinStart = applicationInfo.pin_start || ""
                                    dockPinEnd = applicationInfo.pin_end || ""
                                    showingDesktopActions = !windowItems.count && applicationActions.length > 0
                                    refreshWindowInfo()
                                    openingKey = desktop.windowMenuOpening(windowsMenu)
                                    if (keyboardOpener && !shellWindow.verticalDock && windowItems.count)
                                        desktop.holdDockMenuAnchor(windowsMenu)
                                    Qt.callLater(refreshThumbnail)
                                    const original = openingKey
                                    Qt.callLater(function() {
                                        if (visible && openingKey === original
                                                && desktop.windowMenuOpening(windowsMenu) === original) {
                                            if (dockRetry.visible && dockRetry.enabled) focusMenuControl(dockRetry)
                                            else if (showingDesktopActions) focusDesktopAction(0)
                                            else if (minimizedAnchor) {
                                                for (let i = 0; i < windowItems.count; ++i) {
                                                    if (windowItems.itemAt(i)?.windowTarget === minimizedAnchor.windowTarget) {
                                                        choose(i)
                                                        return
                                                    }
                                                }
                                                close()
                                            } else choose(0)
                                        }
                                    })
                                }
                                onAboutToHide: {
                                    desktop.clearDockThumbnail(windowsMenu)
                                    cancelPresses()
                                    // The next opening selects its own initial row. Retire the
                                    // previous item before Qt can restore it on native focus.
                                    clearRememberedFocus()
                                    cancelPendingLaunch()
                                    desktop.cancelWindowMenu(windowsMenu)
                                    dockActionRow = ""
                                    openingInstance = ""
                                    dockActionFingerprint = ""
                                    dockPinId = ""
                                    dockPinFingerprint = ""
                                    dockPinCandidateName = ""
                                    dockPinLeft = ""
                                    dockPinRight = ""
                                    dockPinStart = ""
                                    dockPinEnd = ""
                                    openingKey = ""
                                    pendingAction = ""
                                }
                                onClosed: {
                                    minimizedAnchor = null
                                    if (shellWindow.returningDockMenu === windowsMenu)
                                        Qt.callLater(shellWindow.restoreDockMenuOpener)
                                    else keyboardOpener = null
                                    shellWindow.recordSwitcherUi()
                                }
                                Connections {
                                    target: windowsMenu.contentItem ? windowsMenu.contentItem.Window.window : null
                                    function onFrameSwapped() {
                                        if (windowsMenu.visible && windowsMenu.showingDesktopActions)
                                            Qt.callLater(shellWindow.recordSwitcherUi)
                                    }
                                    function onActiveChanged() {
                                        Qt.callLater(windowsMenu.refreshThumbnail)
                                        Qt.callLater(shellWindow.recordSwitcherUi)
                                    }
                                }
                                Connections {
                                    target: desktop
                                    function onLaunchActionFinished(actionId, accepted, reason) {
                                        if (windowsMenu.pendingLaunch !== actionId) return
                                        windowsMenu.pendingLaunch = ""
                                        const message = windowsMenu.pendingLaunchError
                                        windowsMenu.pendingLaunchError = ""
                                        windowsMenu.actionError = accepted ? "" : (reason.startsWith("D-Bus ") || reason.startsWith("This desktop action")
                                            ? reason : message)
                                        Qt.callLater(shellWindow.recordSwitcherUi)
                                    }
                                    function onWindowActionFinished(actionId, accepted, reason) {
                                        if (windowsMenu.pendingAction !== actionId) return
                                        windowsMenu.pendingAction = ""
                                        windowsMenu.actionError = accepted ? "" : "Could not complete this window action."
                                        // Desktop closes only after accepted and a second
                                        // exact popup/item/opening lifetime validation.
                                    }
                                }
                                background: PopupBackdrop { appearance: theme; reflectedEdge: true }
                                contentItem: ColumnLayout {
                                    id: windowMenuLayout
                                    spacing: theme.tokens.space.xs
                                    Accessible.role: Accessible.PopupMenu
                                    Accessible.name: windowsMenu.options ? qsTranslate("Dock", "Options")
                                        : windowsMenu.page === "window" ? qsTranslate("Dock", "Window actions")
                                        : (windowsMenu.showingDesktopActions || !applicationInfo.window_count
                                        ? qsTranslate("Dock", "Actions for %1") : qsTranslate("Dock", "Windows for %1")).arg(applicationInfo.name)
                                    Flickable {
                                        id: windowMenuViewport
                                        Layout.fillWidth: true
                                        implicitHeight: Math.min(Math.max(contentHeight, windowsMenu.initialRowsHeight), windowsMenu.scrollHeightLimit)
                                        contentWidth: width
                                        contentHeight: windowMenuContent.implicitHeight
                                        interactive: contentHeight > height
                                        clip: true
                                        boundsBehavior: Flickable.StopAtBounds
                                        onContentYChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        onHeightChanged: {
                                            Qt.callLater(windowsMenu.revealFocusedControl)
                                            Qt.callLater(windowsMenu.refreshThumbnail)
                                        }
                                        onContentHeightChanged: Qt.callLater(windowsMenu.revealFocusedControl)
                                        ScrollBar.vertical: ScrollBar {}
                                    }
                                    RowLayout {
                                        id: dockQuickActions
                                        Layout.fillWidth: true
                                        spacing: theme.tokens.space.xs
                                        visible: windowsMenu.page === "main"
                                            && (windowsMenu.needsActionToggle || windowsMenu.showsFilesQuickActions)
                                        Repeater {
                                            id: quickWindowItems
                                            model: windowsMenu.visible && !windowsMenu.showingDesktopActions
                                                ? windowsMenu.filesQuickActions : []
                                            delegate: DockWindowActionButton {
                                                menu: windowsMenu
                                                quick: true
                                                Layout.preferredWidth: 110
                                            }
                                        }
                                        DockMenuButton {
                                            id: dockActionToggle
                                            // Give quick commands the room for their symbols. On the
                                            // secondary page Back remains a full-width text target.
                                            readonly property bool compact: windowsMenu.showsFilesQuickActions
                                            Layout.fillWidth: !compact
                                            Layout.preferredWidth: compact ? 30 : implicitWidth
                                            ToolTip.visible: compact && hovered && !down
                                            ToolTip.delay: 500
                                            ToolTip.text: Accessible.name
                                            contentItem: Label {
                                                text: dockActionToggle.compact ? "" : dockActionToggle.text
                                                color: dockActionToggle.down ? dockActionToggle.colors.onAccent : dockActionToggle.colors.text
                                                horizontalAlignment: Text.AlignHCenter
                                                verticalAlignment: Text.AlignVCenter
                                                elide: Text.ElideRight
                                                Accessible.ignored: true
                                                PanelSymbol {
                                                    anchors.centerIn: parent
                                                    visible: dockActionToggle.compact
                                                    glyph: "more"
                                                    ink: parent.color
                                                }
                                            }
                                            visible: windowsMenu.needsActionToggle
                                            text: windowsMenu.showingDesktopActions ? qsTranslate("Dock", "Back") : qsTranslate("Dock", "Actions")
                                            Accessible.name: windowsMenu.showingDesktopActions ? qsTranslate("Dock", "Back to windows") : qsTranslate("Dock", "Application actions")
                                            onClicked: windowsMenu.showDesktopActions(!windowsMenu.showingDesktopActions)
                                            onActiveFocusChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                                            Keys.priority: Keys.BeforeItem
                                            Keys.onPressed: event => {
                                                if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                                    event.accepted = true
                                                    if (!event.isAutoRepeat)
                                                        windowsMenu.showDesktopActions(!windowsMenu.showingDesktopActions)
                                                } else event.accepted = windowsMenu.handleKey(event)
                                            }
                                        }
                                    }
                                }
                                ColumnLayout {
                                    id: windowMenuContent
                                    parent: windowMenuViewport.contentItem
                                    width: windowMenuViewport.width
                                    spacing: theme.tokens.space.xs
                                    Keys.priority: Keys.BeforeItem
                                    Keys.onPressed: event => { event.accepted = windowsMenu.handleKey(event) }
                                    DockPreferenceButton {
                                        id: pageBack
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        visible: windowsMenu.page !== "main"
                                        destination: "main"
                                        symbol: ""
                                        text: qsTranslate("Dock", "Back")
                                    }
                                    Rectangle {
                                        id: windowThumbnail
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: windowsMenu.previewHeight
                                        visible: windowsMenu.detail && !windowsMenu.showingDesktopActions
                                            && Layout.preferredHeight >= 50 && windowsMenu.selectedWindowTarget.length > 0
                                        radius: theme.tokens.radius.control
                                        color: theme.tokens.colors.sidebar
                                        readonly property bool ready: desktop.dockThumbnailWindow === windowsMenu.selectedWindowTarget
                                        // Smithay fits the live surface inside this inset viewport.
                                        // Draw the edge behind the fitted window, not the letterbox.
                                        Item {
                                            id: thumbnailViewport
                                            anchors.fill: parent
                                            anchors.margins: 5
                                            PreviewEdge {
                                                visible: windowThumbnail.ready
                                                sourceWindow: windowsMenu.windowInfo.window
                                            }
                                        }
                                        onXChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        onYChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        onWidthChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        onHeightChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        onVisibleChanged: Qt.callLater(windowsMenu.refreshThumbnail)
                                        Label {
                                            anchors.centerIn: parent
                                            visible: !windowThumbnail.ready
                                            text: qsTranslate("Dock", "Preview unavailable")
                                            color: theme.tokens.colors.muted
                                        }
                                    }
                                    Flickable {
                                        id: windowFlick
                                        visible: !windowsMenu.options && !windowsMenu.showingDesktopActions
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: Math.min(windowList.implicitHeight,
                                            Math.max(40, windowsMenu.windowBodyHeight
                                                - (windowThumbnail.visible
                                                    ? windowThumbnail.Layout.preferredHeight + windowMenuContent.spacing : 0)), 320)
                                        contentWidth: width
                                        contentHeight: windowList.implicitHeight
                                        onContentHeightChanged: if (windowsMenu.opened) {
                                            // Reflow can move a pointer target. A focused key
                                            // action still belongs to its original window;
                                            // the delegate cancels it on focus or target loss.
                                            windowsMenu.cancelPresses(true)
                                            Qt.callLater(windowsMenu.revealFocusedControl)
                                        }
                                        clip: true
                                        boundsBehavior: Flickable.StopAtBounds
                                        ScrollBar.vertical: ScrollBar { }
                                        Column {
                                            id: windowList
                                            width: windowFlick.width
                                            property int currentIndex: -1
                                            onCurrentIndexChanged: windowsMenu.refreshSelectedWindow()
                                            Repeater {
                                                id: windowItems
                                                // Hidden menus need no live delegates or focus targets.
                                                model: windowsMenu.visible ? applicationInfo.windowsModel : null
                                                delegate: ItemDelegate {
                                                    id: windowItem
                                                    required property int index
                                                    required property var windowInfo
                                                    required property string windowTarget
                                                    property alias titleLabel: windowCaption
                                                    property alias workspaceLabel: windowWorkspace
                                                    readonly property bool stackWorkspace: windowWorkspace.text.length > 0
                                                        && workspaceMetrics.advanceWidth > Math.floor(availableWidth / 2)
                                                    readonly property string windowTitle: windowInfo.title || qsTr("Untitled window")
                                                    width: windowList.width
                                                    text: (windowInfo.minimized ? "↙ " : "") + windowTitle
                                                    focusPolicy: Qt.StrongFocus
                                                    hoverEnabled: false
                                                    // Keep titles aligned when the selection moves between windows.
                                                    leftPadding: 26
                                                    highlighted: activeFocus || (windowsMenu.detail && windowList.currentIndex === index)
                                                    background: Rectangle {
                                                        implicitHeight: 28
                                                        radius: theme.tokens.radius.medium
                                                        color: windowItem.highlighted ? windowItem.palette.highlight : "transparent"
                                                        Item {
                                                            visible: windowItem.Accessible.selected
                                                            anchors.verticalCenter: parent.verticalCenter
                                                            x: 7
                                                            width: 12
                                                            height: 12
                                                            rotation: -48
                                                            Rectangle {
                                                                x: 0; y: 2; width: 2; height: 6; radius: 1
                                                                color: windowItem.highlighted ? windowItem.palette.highlightedText : windowItem.palette.text
                                                            }
                                                            Rectangle {
                                                                x: 0; y: 6; width: 12; height: 2; radius: 1
                                                                color: windowItem.highlighted ? windowItem.palette.highlightedText : windowItem.palette.text
                                                            }
                                                        }
                                                    }
                                                    Accessible.role: Accessible.MenuItem
                                                    Accessible.name: {
                                                        const name = windowWorkspace.text.length
                                                            ? qsTr("%1, %2").arg(windowTitle).arg(windowWorkspace.text) : windowTitle
                                                        return windowInfo.minimized ? qsTr("%1, Minimized").arg(name) : name
                                                    }
                                                    Accessible.description: windowTarget === windowsMenu.selectedWindowTarget
                                                        ? (windowsMenu.windowInfo.tile_size_summary || "") : ""
                                                    Accessible.selected: windowList.currentIndex === index
                                                    contentItem: GridLayout {
                                                        columns: windowItem.stackWorkspace ? 1 : 2
                                                        columnSpacing: theme.tokens.space.sm
                                                        rowSpacing: theme.tokens.space.hairline
                                                        Label {
                                                            id: windowCaption
                                                            Layout.fillWidth: true
                                                            Layout.minimumWidth: 1
                                                            text: windowItem.text
                                                            textFormat: Text.PlainText
                                                            font: windowItem.font
                                                            elide: Text.ElideRight
                                                            color: windowItem.highlighted ? windowItem.palette.highlightedText
                                                                : windowItem.palette.text
                                                            Accessible.ignored: true
                                                        }
                                                        Label {
                                                            id: windowWorkspace
                                                            visible: text.length > 0
                                                            Layout.fillWidth: windowItem.stackWorkspace
                                                            Layout.maximumWidth: windowItem.stackWorkspace
                                                                ? windowItem.availableWidth : Math.floor(windowItem.availableWidth / 2)
                                                            text: windowItem.windowInfo.workspace_label || ""
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: theme.tokens.font.small
                                                            wrapMode: windowItem.stackWorkspace ? Text.Wrap : Text.NoWrap
                                                            elide: windowItem.stackWorkspace ? Text.ElideNone : Text.ElideRight
                                                            color: windowItem.highlighted ? windowItem.palette.highlightedText
                                                                : windowItem.palette.text
                                                            Accessible.ignored: true
                                                        }
                                                        TextMetrics {
                                                            id: workspaceMetrics
                                                            font: windowWorkspace.font
                                                            text: windowWorkspace.text
                                                        }
                                                    }
                                                    property string activationHandle: ""
                                                    property int activationKey: 0
                                                    function cancelActivation() {
                                                        if (activationHandle.length) desktop.cancelWindowActivation(activationHandle)
                                                        activationHandle = ""
                                                        activationKey = 0
                                                    }
                                                    function beginActivation(key) {
                                                        if (windowsMenu.pendingAction.length) return
                                                        cancelActivation()
                                                        activationKey = key
                                                        activationHandle = desktop.beginWindowActivation(windowsMenu,
                                                            windowItem, windowTarget, desktop.captureInput())
                                                        windowsMenu.actionError = activationHandle.length ? "" : "Could not activate this window."
                                                    }
                                                    function finishActivation() {
                                                        const receipt = desktop.captureInput()
                                                        if (!activationHandle.length || !receipt.length) { cancelActivation(); return }
                                                        const handle = activationHandle
                                                        activationHandle = ""
                                                        activationKey = 0
                                                        windowsMenu.pendingAction = desktop.completeWindowActivation(windowsMenu,
                                                            windowItem, windowTarget, handle, receipt)
                                                        windowsMenu.actionError = windowsMenu.pendingAction.length ? "" : "Could not activate this window."
                                                    }
                                                    onPressed: {
                                                        forceActiveFocus(Qt.MouseFocusReason)
                                                        windowList.currentIndex = index
                                                        beginActivation(0)
                                                    }
                                                    onClicked: finishActivation()
                                                    onCanceled: cancelActivation()
                                                    onActiveFocusChanged: {
                                                        if (activeFocus) windowList.currentIndex = index
                                                        else cancelActivation()
                                                    }
                                                    onVisibleChanged: if (!visible) cancelActivation()
                                                    onEnabledChanged: if (!enabled) cancelActivation()
                                                    onWindowTargetChanged: {
                                                        cancelActivation()
                                                        windowsMenu.refreshSelectedWindow()
                                                    }
                                                    Component.onDestruction: cancelActivation()
                                                    Accessible.onPressAction: {
                                                        cancelActivation()
                                                        if (!windowsMenu.pendingAction.length) {
                                                            windowsMenu.pendingAction = desktop.activateWindowAccessible(
                                                                windowsMenu, windowItem, windowTarget)
                                                            windowsMenu.actionError = windowsMenu.pendingAction.length ? "" : "Could not activate this window."
                                                        }
                                                    }
                                                    Keys.priority: Keys.BeforeItem
                                                    Keys.onPressed: event => {
                                                        if (event.key === Qt.Key_Right && !event.isAutoRepeat) {
                                                            event.accepted = true
                                                            windowsMenu.moveStateFocus(null, 1)
                                                            return
                                                        }
                                                        if (windowsMenu.handleKey(event)) return
                                                        if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                                            event.accepted = true
                                                            if (!event.isAutoRepeat && !activationHandle.length) beginActivation(event.key)
                                                        }
                                                    }
                                                    Keys.onReleased: event => {
                                                        if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                                            event.accepted = true
                                                            if (!event.isAutoRepeat && activationKey === event.key) finishActivation()
                                                        }
                                                    }
                                                }
                                                onItemAdded: (index, item) => { windowsMenu.windowItemsChanged("") }
                                                onItemRemoved: (index, item) => {
                                                    item.cancelActivation()
                                                    windowsMenu.windowItemsChanged(item.windowTarget)
                                                }
                                            }
                                        }
                                    }
                                    Label {
                                        id: windowActionHeading
                                        Layout.fillWidth: true
                                        leftPadding: theme.tokens.space.sm
                                        font.weight: Font.DemiBold
                                        textFormat: Text.PlainText
                                        visible: windowStateGrid.visible
                                        text: {
                                            if (!windowsMenu.selectedWindowTarget.length) return qsTranslate("Dock", "Window actions")
                                            const item = windowItems.itemAt(windowList.currentIndex)
                                            return item ? qsTranslate("Dock", "Actions for %1").arg(item.windowInfo.title
                                                || qsTranslate("WindowMenuContent", "Untitled window"))
                                                : qsTranslate("Dock", "Window actions")
                                        }
                                        elide: Text.ElideRight
                                        font.pixelSize: theme.tokens.font.caption
                                    }
                                    Label {
                                        id: companionHeading
                                        Layout.fillWidth: true
                                        leftPadding: theme.tokens.space.sm
                                        textFormat: Text.PlainText
                                        readonly property var companion: windowsMenu.windowInfo.companion
                                        visible: windowStateGrid.visible && !!companion
                                        text: companion ? qsTranslate("WindowMenuContent", "Arrange with %1").arg(
                                            companion.title || qsTranslate("WindowMenuContent", "Untitled window")) : ""
                                        elide: Text.ElideRight
                                        font.pixelSize: theme.tokens.font.caption
                                    }
                                    GridLayout {
                                        id: windowStateGrid
                                        Layout.fillWidth: true
                                        visible: windowsMenu.detail && !windowsMenu.showingDesktopActions && windowItems.count > 0
                                        columns: 4
                                        uniformCellWidths: true
                                        columnSpacing: theme.tokens.space.xs
                                        rowSpacing: theme.tokens.space.xxs
                                        Repeater {
                                            id: windowStateItems
                                            model: windowsMenu.visible ? [{operation: "minimize", label: "Minimize"},
                                                {operation: "maximize", label: "Fill"},
                                                {operation: "unmaximize", label: "Restore from Fill"},
                                                {operation: "fullscreen", label: "Full Screen"},
                                                {operation: "unfullscreen", label: "Exit Full Screen"},
                                                {operation: "center", label: qsTr("Center Window")},
                                                {operation: "move_to_other_display", label: "Move to Other Display"},
                                                {operation: "move_window_here", label: qsTr("Move Window Here")}]
                                                .concat(Array.from(desktop.tileMenuActions), [
                                                    {operation: "application_overview", label: qsTr("Show Application Windows")},
                                                    {operation: "minimize_application", label: qsTr("Minimize All Windows")},
                                                    {operation: "restore_application", label: qsTr("Restore All Windows")},
                                                    {operation: "move_application_here", label: qsTr("Move All Windows Here")},
                                                    {operation: "close", label: qsTr("Close Window")}])
                                                : []
                                            delegate: DockWindowActionButton { menu: windowsMenu }
                                        }
                                        Repeater {
                                            id: windowWorkspaceItems
                                            model: windowsMenu.visible && !windowsMenu.showingDesktopActions
                                                ? desktop.workspaceEntries : null
                                            delegate: DockWindowActionButton {
                                                required property var workspaceInfo
                                                required property string workspaceTarget
                                                menu: windowsMenu
                                                destinationWorkspace: workspaceTarget
                                                readonly property string destinationName: workspaceInfo.custom_name == null
                                                    ? qsTranslate("WorkspaceMenu", "Desktop %1").arg(workspaceInfo.id) : workspaceInfo.name
                                                modelData: ({operation: "move_window_to_workspace",
                                                    label: qsTranslate("Dock", "Move to %1").arg(destinationName)})
                                                visible: menu.windowInfo.available
                                                    && (menu.windowInfo.workspace_destinations || []).includes(destinationWorkspace)
                                                Accessible.description: qsTranslate("Dock", "Move the selected window to %1").arg(destinationName)
                                            }
                                        }
                                    }
                                    Label {
                                        Layout.fillWidth: true
                                        visible: windowsMenu.showingDesktopActions && !desktopActionItems.count
                                        text: qsTranslate("Dock", "No actions available")
                                        color: theme.tokens.colors.muted
                                    }
                                    Flickable {
                                        id: desktopActionFlick
                                        visible: windowsMenu.showingDesktopActions && desktopActionItems.count > 0
                                        Layout.fillWidth: true
                                            Layout.preferredHeight: Math.min(desktopActionList.implicitHeight,
                                                Math.max(40, Math.min(320, windowsMenu.scrollHeightLimit - windowsMenu.footerHeight)))
                                        contentWidth: width
                                        contentHeight: desktopActionList.implicitHeight
                                        clip: true
                                        boundsBehavior: Flickable.StopAtBounds
                                        ScrollBar.vertical: ScrollBar {}
                                        Grid {
                                            id: desktopActionList
                                            width: desktopActionFlick.width
                                            columns: windowsMenu.dockActionDesktop === "org.luma.Files.desktop"
                                                && !windowItems.count && desktopActionItems.count === 2 ? 2 : 1
                                            columnSpacing: desktopActionList.columns > 1 ? theme.tokens.space.xs : 0
                                            Repeater {
                                                id: desktopActionItems
                                                model: windowsMenu.visible && windowsMenu.showingDesktopActions
                                                    ? windowsMenu.applicationActions : []
                                                delegate: DockMenuLaunchItem {
                                                    required property var modelData
                                                    menu: windowsMenu
                                                    width: (desktopActionList.width
                                                        - (desktopActionList.columns - 1) * desktopActionList.columnSpacing)
                                                        / desktopActionList.columns
                                                    required property int index
                                                    readonly property bool review: launchTarget === "org.luma.Files.desktop"
                                                        && launchDesktopAction === "ReviewEmptyTrash"
                                                    readonly property int sectionGap: review && index > 0 && desktopActionList.columns === 1 ? 9 : 0
                                                    topInset: sectionGap
                                                    topPadding: bottomPadding + sectionGap
                                                    containmentMask: sectionGap ? background : null
                                                    Rectangle {
                                                        visible: parent.sectionGap > 0
                                                        x: 8
                                                        y: 4
                                                        width: Math.max(0, parent.width - 16)
                                                        height: 1
                                                        color: shellWindow.menuDivider
                                                        Accessible.ignored: true
                                                    }
                                                    enabled: desktop.directory.ready && (!review || (trashButton.hasItems && !desktop.dockTrash.busy))
                                                    onEnabledChanged: {
                                                        // Qt can clear activeFocus before enabledChanged.
                                                        if (review && !enabled && windowsMenu.opened
                                                                && desktop.windowMenuFocused(windowsMenu)
                                                                && (activeFocus || (windowsMenu.focusedDesktopActionIndex() < 0
                                                                    && !windowsMenu.footerControls().some(item => item.activeFocus))))
                                                            windowsMenu.focusDesktopAction(index - 1, -1)
                                                        Qt.callLater(shellWindow.recordSwitcherUi)
                                                    }
                                                    text: launchTarget === "org.luma.Files.desktop"
                                                        ? qsTranslate("DesktopCommand", modelData.name) : modelData.name
                                                    Accessible.description: blockedReason
                                                    launchTarget: windowsMenu.dockActionDesktop
                                                    launchDesktopAction: modelData.desktop_action
                                                    launchFingerprint: modelData.entry_fingerprint
                                                    launchOwnerKey: "dock-action:" + windowsMenu.dockActionRow
                                                        + ":" + windowsMenu.dockActionInstance + ":" + launchDesktopAction
                                                    launchBlocked: modelData.launch_blocked || !windowsMenu.desktopActionOwnerAvailable
                                                    blockedReason: !windowsMenu.desktopActionOwnerAvailable
                                                        ? qsTr("The application changed. Reopen this menu if the action stays unavailable.")
                                                        : modelData.detail
                                                }
                                            }
                                        }
                                    }
                                    Label {
                                        id: dockFailureText
                                        Layout.fillWidth: true
                                        text: windowsMenu.launchFailure
                                        visible: !windowsMenu.options && text.length > 0
                                        textFormat: Text.PlainText
                                        wrapMode: Text.Wrap
                                        color: theme.tokens.colors.errorStrong
                                        Accessible.name: text
                                        Accessible.ignored: dockRetry.visible
                                    }
                                    DockMenuLaunchItem {
                                        id: dockRetry
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        visible: !windowsMenu.options && windowsMenu.failedLaunch && launchFingerprint.length > 0
                                            && launchFingerprint === applicationInfo.entry_fingerprint
                                        text: qsTranslate("Dock", "Retry")
                                        Accessible.description: windowsMenu.launchFailure
                                        launchTarget: windowsMenu.dockActionDesktop
                                        launchFingerprint: windowsMenu.dockActionFingerprint
                                        launchOwnerKey: "dock-retry:" + windowsMenu.dockActionRow
                                            + ":" + windowsMenu.dockActionInstance
                                        launchError: qsTr("Could not retry the application.")
                                    }
                                    DockPreferenceButton {
                                        id: windowPageButton
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        visible: windowsMenu.page === "main" && windowsMenu.compactEntry
                                            && !windowsMenu.showingDesktopActions && windowsMenu.selectedWindowTarget.length > 0
                                        symbol: "OpenDesktop"
                                        destination: "window"
                                        text: qsTranslate("Dock", "Window actions")
                                    }
                                    DockPreferenceButton {
                                        id: optionsButton
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        destination: "options"
                                        symbol: "steps"
                                        visible: windowsMenu.page === "main" && windowsMenu.hasPinTarget
                                        text: qsTranslate("Dock", "Options")
                                        Layout.topMargin: desktopActionFlick.visible ? 6 : 0
                                        Rectangle {
                                            visible: desktopActionFlick.visible
                                            y: -5
                                            x: 6
                                            width: parent.width - 12
                                            height: 1
                                            color: theme.tokens.colors.text
                                            opacity: theme.highContrast ? 1 : 0.18
                                        }
                                    }
                                    DockPreferenceButton {
                                        id: dockPinButton
                                        symbol: windowsMenu.dockPinWasPinned ? "unpin" : "pin"
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        visible: windowsMenu.options && windowsMenu.hasPinTarget
                                        text: windowsMenu.dockPinCandidateName
                                            ? qsTranslate("Dock", "Keep %1 in Dock").arg(windowsMenu.dockPinCandidateName)
                                            : windowsMenu.dockPinWasPinned ? qsTranslate("Dock", "Remove from Dock") : qsTranslate("Dock", "Pin to Dock")
                                        submit: function(keyboard) {
                                            const error = desktop.setDockPin(windowsMenu, dockPinButton, windowsMenu.openingKey,
                                                windowsMenu.dockActionRow, windowsMenu.dockPinId, !windowsMenu.dockPinWasPinned)
                                            if (!error.length && keyboard && windowsMenu.dockPinWasPinned)
                                                shellWindow.pendingUnpinRow = windowsMenu.dockActionRow
                                            return error
                                        }
                                    }
                                    RowLayout {
                                        id: dockPinMoves
                                        Layout.fillWidth: true
                                        spacing: theme.tokens.space.xs
                                        visible: windowsMenu.options && windowsMenu.hasPinTarget
                                            && (windowsMenu.dockPinLeft.length > 0 || windowsMenu.dockPinRight.length > 0)
                                        DockPreferenceButton {
                                            id: dockPinLeftButton
                                            symbol: "shiftBack"
                                            menu: windowsMenu
                                            Layout.fillWidth: true
                                            visible: windowsMenu.dockPinLeft.length > 0
                                            text: shellWindow.verticalDock ? qsTranslate("Dock", "Move Up") : qsTranslate("Dock", "Move Left")
                                            submit: function() {
                                                return desktop.moveDockPin(windowsMenu, dockPinLeftButton, windowsMenu.openingKey,
                                                    windowsMenu.dockActionRow, windowsMenu.dockPinId, windowsMenu.dockPinLeft, -1)
                                            }
                                        }
                                        DockPreferenceButton {
                                            id: dockPinRightButton
                                            symbol: "shiftForward"
                                            menu: windowsMenu
                                            Layout.fillWidth: true
                                            visible: windowsMenu.dockPinRight.length > 0
                                            text: shellWindow.verticalDock ? qsTranslate("Dock", "Move Down") : qsTranslate("Dock", "Move Right")
                                            submit: function() {
                                                return desktop.moveDockPin(windowsMenu, dockPinRightButton, windowsMenu.openingKey,
                                                    windowsMenu.dockActionRow, windowsMenu.dockPinId, windowsMenu.dockPinRight, 1)
                                            }
                                        }
                                    }
                                    ColumnLayout {
                                        id: dockPinEdges
                                        Layout.fillWidth: true
                                        spacing: theme.tokens.space.xs
                                        visible: windowsMenu.options && windowsMenu.hasPinTarget
                                            && (windowsMenu.dockPinStart.length > 0 || windowsMenu.dockPinEnd.length > 0)
                                        DockPreferenceButton {
                                            id: dockPinStartButton
                                            symbol: "shiftEdgeBack"
                                            menu: windowsMenu
                                            Layout.fillWidth: true
                                            visible: windowsMenu.dockPinStart.length > 0
                                            text: qsTranslate("Dock", "Move to Start")
                                            submit: function() {
                                                return desktop.moveDockPin(windowsMenu, dockPinStartButton, windowsMenu.openingKey,
                                                    windowsMenu.dockActionRow, windowsMenu.dockPinId, windowsMenu.dockPinStart, -1, true)
                                            }
                                        }
                                        DockPreferenceButton {
                                            id: dockPinEndButton
                                            symbol: "shiftEdgeForward"
                                            menu: windowsMenu
                                            Layout.fillWidth: true
                                            visible: windowsMenu.dockPinEnd.length > 0
                                            text: qsTranslate("Dock", "Move to End")
                                            submit: function() {
                                                return desktop.moveDockPin(windowsMenu, dockPinEndButton, windowsMenu.openingKey,
                                                    windowsMenu.dockActionRow, windowsMenu.dockPinId, windowsMenu.dockPinEnd, 1, true)
                                            }
                                        }
                                    }
                                    DockMenuLaunchItem {
                                        id: dockOpen
                                        symbol: "openApp"
                                        menu: windowsMenu
                                        Layout.fillWidth: true
                                        visible: !windowsMenu.options && (windowsMenu.samePinnedApplication || windowsMenu.sameRecentApplication)
                                            && windowsMenu.desktopActionOwnerAvailable
                                            && applicationInfo.launch_state === "stopped" && launchFingerprint.length > 0
                                            && launchFingerprint === applicationInfo.entry_fingerprint
                                        text: qsTranslate("Dock", "Open")
                                        Accessible.description: qsTranslate("Dock", "Open %1 from the Dock.").arg(applicationInfo.name)
                                        launchTarget: windowsMenu.dockActionDesktop
                                        launchFingerprint: windowsMenu.dockActionFingerprint
                                        launchOwnerKey: "dock-open:" + windowsMenu.dockActionRow + ":" + windowsMenu.dockActionInstance
                                        launchError: qsTr("Could not open the application.")
                                    }
                                    Item {
                                        Layout.fillWidth: true
                                        implicitHeight: windowMenuError.implicitHeight
                                        visible: windowsMenu.actionError.length > 0
                                        Label {
                                            id: windowMenuError
                                            width: parent.width
                                            text: windowsMenu.actionError
                                            textFormat: Text.PlainText
                                            wrapMode: Text.Wrap
                                            color: theme.tokens.colors.errorStrong
                                            Accessible.ignored: true
                                        }
                                        AccessibleAnnouncement {
                                            anchors.fill: windowMenuError
                                            bridge: desktop
                                            sourceVisible: windowsMenu.opened
                                            announcement: windowMenuError.text
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Item {
                        visible: minimizedRepeater.count > 0
                        width: shellWindow.verticalDock ? dockApplications.width : theme.tokens.space.hairline
                        height: shellWindow.verticalDock ? theme.tokens.space.hairline
                            : shellWindow.dockMetric(shellWindow.iconStrip ? 70 : 54)
                        StripDivider {
                            visible: shellWindow.iconStrip
                            anchors.centerIn: parent
                        }
                        Rectangle {
                            visible: !shellWindow.iconStrip
                            anchors.fill: parent
                            color: theme.tokens.colors.muted
                        }
                        Accessible.ignored: true
                    }
                    Repeater {
                        id: minimizedRepeater
                        model: desktop.minimizedDockWindows
                        delegate: MinimizedDockEntry {}
                        onCountChanged: {
                            if (!count) dockApplications.followPreviewEnd = false
                            Qt.callLater(shellWindow.recordSwitcherUi)
                        }
                    }
                }
            }
            DockButton {
                id: trashButton
                artworkPress: shellWindow.iconStrip
                // Clear the drag-generated hover before normal pointer input resumes.
                hoverEnabled: stripPointer.motionReady && !trashDrop.containsDrag
                readonly property real toolScale: trashButtonArtwork.scale
                readonly property real artworkSpread: trashButtonArtwork.spread
                Layout.column: shellWindow.verticalDock ? 0 : 4
                Layout.row: shellWindow.verticalDock ? 4 : 0
                Layout.leftMargin: shellWindow.stripDividerGap
                dockKey: "trash"
                visible: !shellWindow.switcherState.active
                enabled: windowTarget.length > 0 || launchFingerprint.length > 0
                Layout.alignment: Qt.AlignHCenter | Qt.AlignVCenter
                Layout.preferredWidth: shellWindow.iconStrip ? shellWindow.stripCell : shellWindow.dockMetric(shellWindow.compactBottom ? 34 : 42)
                // The 53px artwork grows upward on hover. Keep its rim and base
                // clickable without changing the icon center or covering the scrollbar.
                Layout.preferredHeight: shellWindow.iconStrip ? dockLayout.height
                    : shellWindow.dockMetric(shellWindow.shortSidebar ? 32 : 42)
                padding: 0
                Accessible.name: qsTranslate("DesktopCommand", "Trash")
                readonly property bool hasItems: desktop.dockTrash.contents === "full"
                readonly property string contentsLabel: hasItems ? qsTranslate("Dock", "Trash contains items")
                    : desktop.dockTrash.contents === "empty" ? qsTranslate("Dock", "Trash is empty") : ""
                Accessible.description: desktop.dockTrash.message || contentsLabel || qsTranslate("Dock", "Drop files here to move them to Trash")
                readonly property string windowTarget: desktop.dockTrashTarget
                readonly property string launchTarget: "org.luma.Files.desktop"
                readonly property string launchDesktopAction: "OpenTrash"
                readonly property string launchFingerprint: desktop.directory.dockTrashFingerprint
                readonly property string launchOwnerKey: "dock-trash"
                readonly property bool launchDockTrash: true
                property string actionHandle: ""
                property string launchHandle: ""
                cancelDockPress: function() { cancelAction(); trashMenuPress.cancel() }
                keyboardMenu: function() {
                    cancelDockPress()
                    const menu = ensureMenu()
                    if (menu && desktop.beginPopupInput(menu, 1, desktop.capturePopupInput(), ""))
                        menu.present(true)
                }
                function ensureMenu() {
                    if (!enabled || trashDrop.containsDrag) return null
                    trashMenuLoader.active = true
                    return trashMenuLoader.item
                }
                function cancelAction() {
                    if (actionHandle.length) desktop.cancelDockActivation(actionHandle)
                    if (launchHandle.length) desktop.cancelLaunchAction(launchHandle)
                    actionHandle = ""
                    launchHandle = ""
                }
                PopupPress { id: trashMenuPress }
                DockControlClick {
                    onBeginMenu: { trashButton.cancelAction(); trashMenuPress.begin() }
                    onCancelMenu: trashMenuPress.cancel()
                    onOpenMenu: trashContextTap.openMenu()
                }
                TapHandler {
                    id: trashContextTap
                    acceptedButtons: Qt.RightButton
                    onPressedChanged: {
                        if (pressed) {
                            trashButton.cancelAction()
                            trashMenuPress.begin()
                        } else {
                            const original = trashMenuPress.value
                            Qt.callLater(() => desktop.releasePopupCapture(original))
                        }
                    }
                    onCanceled: trashMenuPress.cancel()
                    onTapped: openMenu()
                    function openMenu() {
                        const press = trashMenuPress.take()
                        const menu = trashButton.ensureMenu()
                        if (!menu) desktop.releasePopupCapture(press)
                        else if (desktop.beginPopupInput(menu, 0, press, desktop.capturePopupInput()))
                            menu.present(false)
                    }
                }
                Loader {
                    id: trashMenuLoader
                    active: false
                    sourceComponent: Popup {
                        id: trashMenu
                        property bool awaitingCommand: false
                        readonly property bool contrastEnabled: theme.highContrast
                        onContrastEnabledChanged: if (contrastEnabled) awaitingCommand = false
                        parent: shellWindow.contentItem
                        popupType: Popup.Window
                        focus: true
                        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
                        palette: Luma.ControlPalette { appearance: theme }
                        background: PopupBackdrop { appearance: theme; reflectedEdge: true }
                        width: shellWindow.dockPopupWidth(216)
                        padding: theme.tokens.space.xs
                        readonly property bool dockTrashMenu: true
                        readonly property bool trackNativePointer: true
                        readonly property bool trackNativeEnter: true
                        readonly property var nativeMenuWindow: contentItem.Window.window
                        readonly property bool explicitPosition: true
                        readonly property point parentPosition: shellWindow.popupAlongDockButton(
                            trashButton, width, Math.ceil(height))
                        function reposition() { if (opened) desktop.repositionPopup(trashMenu) }
                        onParentPositionChanged: if (opened) Qt.callLater(reposition)
                        readonly property string selectedWindowTarget: trashButton.windowTarget
                        readonly property var windowInfo: ({available: !!selectedWindowTarget, window: !!selectedWindowTarget,
                            enabled_operations: ["open_files_trash"]})
                        property bool keyboardOpener: false
                        property string pendingAction: ""
                        property string pendingLaunch: ""
                        property string pendingLaunchError: ""
                        property string actionError: ""
                        Component.onCompleted: desktop.registerPopup(trashMenu)
                        function present(keyboard) {
                            shellWindow.returningDockMenu = null
                            keyboardOpener = keyboard
                            awaitingCommand = !keyboard && !theme.highContrast
                            pendingAction = ""
                            pendingLaunch = ""
                            actionError = ""
                            open()
                        }
                        function identify() {
                            if (opened) desktop.identifyDockWindowMenu(trashMenu)
                        }
                        function restoreOpener() {
                            if (!keyboardOpener) return
                            keyboardOpener = false
                            if (trashButton.visible && trashButton.enabled) {
                                trashButton.forceActiveFocus(Qt.TabFocusReason)
                                shellWindow.recordDockKeyboardFocus()
                            }
                        }
                        function openItem() { return selectedWindowTarget.length ? reuseTrash : launchTrash }
                        function moveStateFocus(item, direction) {
                            if (pendingAction.length || pendingLaunch.length) return
                            const revealFirst = awaitingCommand && direction > 0
                            awaitingCommand = false
                            const first = openItem()
                            if (revealFirst && first.enabled) return
                            const next = item === first && reviewTrash.enabled ? reviewTrash : first
                            if (next.enabled) next.forceActiveFocus(direction < 0 ? Qt.BacktabFocusReason : Qt.TabFocusReason)
                        }
                        function handleKey(event) {
                            if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
                            if (event.key === Qt.Key_Home || event.key === Qt.Key_End) {
                                event.accepted = true
                                awaitingCommand = false
                                if (pendingAction.length || pendingLaunch.length) return true
                                const row = event.key === Qt.Key_End && reviewTrash.enabled ? reviewTrash : openItem()
                                if (row.enabled) row.forceActiveFocus(Qt.OtherFocusReason)
                                return true
                            }
                            if ([Qt.Key_Up, Qt.Key_Down, Qt.Key_Tab, Qt.Key_Backtab].includes(event.key)) {
                                event.accepted = true
                                const back = event.key === Qt.Key_Up || event.key === Qt.Key_Backtab || (event.modifiers & Qt.ShiftModifier)
                                moveStateFocus(reviewTrash.activeFocus ? reviewTrash : openItem(), back ? -1 : 1)
                                return true
                            }
                            return false
                        }
                        function snapshot() {
                            return {visible: visible, native_focused: desktop.windowMenuFocused(trashMenu),
                                opening: desktop.windowMenuOpening(trashMenu), open_focused: openItem().activeFocus,
                                review_focused: reviewTrash.activeFocus, review_enabled: reviewTrash.enabled,
                                pending: pendingAction || pendingLaunch, error: actionError}
                        }
                        onOpened: {
                            Qt.callLater(reposition)
                            if (openItem().enabled) openItem().forceActiveFocus(Qt.PopupFocusReason)
                            else if (reviewTrash.enabled) reviewTrash.forceActiveFocus(Qt.PopupFocusReason)
                            Qt.callLater(identify)
                            Qt.callLater(shellWindow.recordSwitcherUi)
                        }
                        onAboutToHide: {
                            desktop.cancelWindowMenu(trashMenu)
                            reuseTrash.cancelState()
                            launchTrash.cancelActivation()
                            reviewTrash.cancelActivation()
                        }
                        onClosed: {
                            if (keyboardOpener) {
                                shellWindow.returningDockMenu = trashMenu
                                Qt.callLater(shellWindow.restoreDockMenuOpener)
                            }
                            Qt.callLater(shellWindow.recordSwitcherUi)
                        }
                        Connections {
                            target: desktop
                            function onPopupPointerMoved(popup, x, y, held) {
                                if (popup !== trashMenu || !trashMenu.opened || held
                                        || trashMenu.pendingAction.length || trashMenu.pendingLaunch.length) return
                                for (const row of [trashMenu.openItem(), reviewTrash]) {
                                    const at = row.mapFromGlobal(x, y)
                                    if (row.enabled && row.visible && row.contains(at)) {
                                        trashMenu.awaitingCommand = false
                                        row.forceActiveFocus(Qt.MouseFocusReason)
                                    }
                                }
                            }
                            function onNativeFocusChanged() {
                                Qt.callLater(trashMenu.identify)
                                Qt.callLater(shellWindow.recordSwitcherUi)
                            }
                            function onWindowActionFinished(id, accepted, reason) {
                                if (id !== trashMenu.pendingAction) return
                                trashMenu.pendingAction = ""
                                if (accepted) { trashMenu.keyboardOpener = false; trashMenu.close() }
                                else trashMenu.actionError = qsTr("Could not open Trash.")
                            }
                            function onLaunchActionFinished(id, accepted, reason) {
                                if (id !== trashMenu.pendingLaunch) return
                                trashMenu.pendingLaunch = ""
                                if (accepted) { trashMenu.keyboardOpener = false; trashMenu.close() }
                                else trashMenu.actionError = trashMenu.pendingLaunchError
                            }
                        }
                        contentItem: ColumnLayout {
                            spacing: theme.tokens.space.xxs
                            Accessible.name: qsTr("Trash actions")
                            Accessible.role: Accessible.PopupMenu
                            Keys.onPressed: event => trashMenu.handleKey(event)
                            DockWindowActionButton {
                                id: reuseTrash
                                Layout.preferredHeight: 30
                                readonly property bool selected: enabled && ((activeFocus && !trashMenu.awaitingCommand) || down)
                                background: Rectangle {
                                    radius: theme.tokens.radius.medium
                                    color: reuseTrash.selected ? theme.menuSelection.fill : "transparent"
                                }
                                contentItem: DockActionLabel {
                                    text: reuseTrash.text
                                    symbol: "OpenTrash"
                                    color: !reuseTrash.enabled ? theme.tokens.colors.disabled
                                        : reuseTrash.selected ? theme.menuSelection.ink : theme.tokens.colors.text
                                }
                                menu: trashMenu
                                quick: true
                                modelData: ({operation: "open_files_trash", label: qsTranslate("DesktopCommand", "Open Trash")})
                                enabled: visible && !trashMenu.pendingLaunch.length
                                Accessible.role: Accessible.MenuItem
                                Accessible.description: qsTr("Open or return to the existing Trash window")
                            }
                            DockMenuLaunchItem {
                                id: launchTrash
                                menu: trashMenu
                                Layout.fillWidth: true
                                Layout.preferredHeight: 30
                                visible: !trashMenu.selectedWindowTarget.length
                                enabled: visible && !!launchFingerprint && desktop.directory.ready
                                text: qsTranslate("DesktopCommand", "Open Trash")
                                launchTarget: trashButton.launchTarget
                                launchOwnerKey: "dock-trash-open"
                                launchDesktopAction: "OpenTrash"
                                launchFingerprint: trashButton.launchFingerprint
                                launchError: qsTr("Could not open Trash.")
                            }
                            // A non-interactive gap separates browsing from the deletion review.
                            Rectangle {
                                Layout.fillWidth: true
                                Layout.leftMargin: 8
                                Layout.rightMargin: 8
                                Layout.topMargin: 2
                                Layout.bottomMargin: 2
                                implicitHeight: 1
                                color: shellWindow.menuDivider
                                Accessible.ignored: true
                            }
                            DockMenuLaunchItem {
                                id: reviewTrash
                                menu: trashMenu
                                Layout.fillWidth: true
                                Layout.preferredHeight: 30
                                enabled: trashButton.hasItems && !desktop.dockTrash.busy
                                    && !!launchFingerprint && desktop.directory.ready && !trashMenu.pendingAction.length
                                text: qsTranslate("DesktopCommand", "Empty Trash…")
                                Accessible.description: qsTranslate("Dock", "Review the items before permanently deleting them")
                                launchTarget: trashButton.launchTarget
                                launchOwnerKey: "dock-trash-empty-review"
                                launchDesktopAction: "ReviewEmptyTrash"
                                launchFingerprint: desktop.directory.dockEmptyTrashFingerprint
                                launchError: qsTranslate("Dock", "Could not open the Empty Trash review.")
                                onEnabledChanged: {
                                    if (!enabled && activeFocus && trashMenu.openItem().enabled)
                                        trashMenu.openItem().forceActiveFocus(Qt.OtherFocusReason)
                                    Qt.callLater(shellWindow.recordSwitcherUi)
                                }
                            }
                            Label {
                                Layout.fillWidth: true
                                visible: text.length > 0
                                text: trashMenu.actionError
                                textFormat: Text.PlainText
                                wrapMode: Text.Wrap
                                color: theme.tokens.colors.errorStrong
                                Accessible.role: Accessible.AlertMessage
                            }
                        }
                    }
                }
                contentItem: Item {
                    ToolArtwork {
                        id: trashButtonArtwork
                        opacity: trashButton.down || (trashButton.artworkPress && (trashContextTap.pressed || trashMenuLoader.item?.visible)) ? 0.72 : 1
                        button: trashButton
                        // The compact glyph also needs an input-transparent hint outside the Dock.
                        hintEnabled: trashButton.visible && !trashDrop.containsDrag && !trashMenuLoader.item?.visible
                        text: trashButton.contentsLabel || trashButton.Accessible.name
                        anchors.centerIn: parent
                        width: shellWindow.stackedArtwork ? Math.min(parent.width, parent.height)
                            : shellWindow.verticalDock ? Math.min(parent.height, shellWindow.dockMetric(shellWindow.spaciousSidebar ? 42 : 38))
                            : shellWindow.fittedCell ? Math.round(shellWindow.stripIconSize * 53 / 48) : shellWindow.dockMetric(53)
                        height: width
                        glyph: shellWindow.toolArtworkEnabled ? (trashButton.hasItems ? "full" : "trash") : ""
                    }
                    Item {
                        id: trashGlyph
                        visible: !shellWindow.toolArtworkEnabled
                        anchors.centerIn: parent
                        width: shellWindow.dockMetric(18)
                        height: shellWindow.dockMetric(21)
                        readonly property color ink: trashButton.enabled ? theme.tokens.colors.text : theme.tokens.colors.muted
                        Rectangle { anchors.horizontalCenter: parent.horizontalCenter; width: parent.width * 0.4;
                            height: parent.height * 0.17; radius: 1; color: parent.ink }
                        Rectangle { y: parent.height * 0.22; width: parent.width; height: 2; radius: 1; color: parent.ink }
                        Rectangle { x: parent.width * 0.14; y: parent.height * 0.42; width: parent.width * 0.72;
                            height: parent.height * 0.58; radius: 2; color: "transparent"; border.width: 1.5; border.color: parent.ink }
                        Column {
                            visible: trashButton.hasItems
                            anchors.horizontalCenter: parent.horizontalCenter
                            y: parent.height * 0.57
                            spacing: 2
                            Rectangle { width: 7; height: 2; radius: 1; color: trashGlyph.ink }
                            Rectangle { width: 5; height: 2; radius: 1; color: trashGlyph.ink }
                        }
                    }
                }
                DropArea {
                    id: trashDrop
                    anchors.fill: parent
                    enabled: trashButton.visible && trashButton.enabled
                    onEntered: drag => {
                        if (!desktop.dockTrash.busy && shellWindow.offersDockFiles(drag)) drag.accept(Qt.CopyAction)
                        else drag.accepted = false
                    }
                    onDropped: drop => {
                        const desktopBinding = "application/x-luma-desktop-file-copy+json"
                        const filesBinding = "application/x-luma-file-drag-identities+json"
                        const binding = drop.formats.indexOf(desktopBinding) >= 0 ? desktopBinding : filesBinding
                        const hasBinding = drop.formats.indexOf(binding) >= 0
                        if (shellWindow.offersDockFiles(drop) && desktop.dockTrash.drop(
                                drop.getDataAsArrayBuffer("text/uri-list"), hasBinding,
                                hasBinding ? drop.getDataAsArrayBuffer(binding) : new ArrayBuffer(0)))
                            drop.accept(Qt.CopyAction)
                        else drop.accepted = false
                    }
                    onContainsDragChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                }
                Rectangle {
                    anchors.fill: parent
                    visible: trashDrop.containsDrag
                    color: "transparent"
                    border.width: 2
                    border.color: theme.tokens.colors.focus
                    radius: theme.tokens.radius.small
                    Accessible.ignored: true
                }
                onPressed: {
                    cancelAction()
                    if (windowTarget.length) actionHandle = desktop.beginDockTrash(windowTarget, desktop.captureInput())
                    else launchHandle = desktop.beginLaunchActivation(null, trashButton, launchTarget, desktop.captureInput())
                }
                onClicked: {
                    const action = actionHandle
                    const launch = launchHandle
                    actionHandle = ""
                    launchHandle = ""
                    if (action.length) desktop.completeDockActivation(action, desktop.captureInput())
                    else if (launch.length) desktop.completeLaunchActivation(launch, desktop.captureInput())
                }
                Accessible.onPressAction: {
                    cancelAction()
                    if (windowTarget.length) desktop.openDockTrashAccessible(windowTarget)
                    else desktop.launchAccessible(null, trashButton, launchTarget)
                }
                onCanceled: cancelAction()
                onWindowTargetChanged: cancelAction()
                onLaunchFingerprintChanged: cancelAction()
                onActiveFocusChanged: {
                    if (!activeFocus) cancelAction()
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                onVisibleChanged: {
                    if (!visible) { cancelDockPress(); trashMenuLoader.item?.close() }
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                onEnabledChanged: {
                    if (!enabled) { cancelDockPress(); trashMenuLoader.item?.close() }
                    Qt.callLater(shellWindow.recordSwitcherUi)
                }
                onXChanged: Qt.callLater(shellWindow.recordSwitcherUi)
                onYChanged: Qt.callLater(shellWindow.recordSwitcherUi)
            }
            Loader {
                id: switcherLoader
                Layout.column: shellWindow.compactSwitcher ? 0 : 2
                Layout.row: 0
                property bool loadedOnce: false
                visible: shellWindow.switcherState.active
                active: visible || loadedOnce
                onLoaded: loadedOnce = true
                sourceComponent: dockLayout.switcherContent
                Layout.fillWidth: true
                Layout.preferredHeight: shellWindow.dockMetric(shellWindow.verticalDock
                    ? (shellWindow.shortSidebar ? 128 : 184)
                    : shellWindow.compactSwitcher ? 72 : 54)
            }
            property Component switcherContent: GridLayout {
                id: switcherLayout
                readonly property alias track: switcherTrack
                readonly property alias position: switcherPosition
                readonly property alias previousButton: switchPrevious
                readonly property alias nextButton: switchNext
                readonly property alias confirmButton: switchConfirm
                readonly property alias cancelButton: switchCancel
                readonly property alias scopeText: switcherScope.text
                readonly property alias scopeTruncated: switcherScope.truncated
                readonly property alias workspaceLabel: switcherScope.workspaceName
                readonly property bool positionFits: switcherPosition.visible && !switcherPosition.truncated
                    && switcherPosition.contentWidth <= switcherPosition.width
                readonly property bool confirmLabelFits: switchConfirm.implicitContentWidth > 0
                    && switchConfirm.implicitContentWidth <= switchConfirm.availableWidth
                columns: shellWindow.verticalDock ? (shellWindow.shortSidebar ? 2 : 1)
                    : shellWindow.compactSwitcher ? 4 : 5
                columnSpacing: shellWindow.dockMetric(theme.tokens.space.sm)
                rowSpacing: shellWindow.dockMetric(theme.tokens.space.xs)
                ColumnLayout {
                    Layout.columnSpan: shellWindow.compactSwitcher ? switcherLayout.columns : 1
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    spacing: theme.tokens.space.hairline
                    RowLayout {
                        id: switcherScope
                        readonly property bool windowMode: shellWindow.switcherState.mode === "windows"
                        readonly property int currentPosition: shellWindow.selectedIndex + 1
                        readonly property int entryCount: shellWindow.switcherState.entries.length
                        readonly property string workspaceName: desktop.switcherWorkspace
                        readonly property string modeLabel: windowMode ? "Windows" : "Applications"
                        readonly property string sidebarHeading: workspaceName || (windowMode ? "Windows" : "Apps")
                        readonly property string hints: (shellWindow.switcherState.truncated ? " · Recent subset" : "")
                            + (shellWindow.compactSwitcher ? " · " + shellWindow.switcherHint : "")
                        readonly property string detail: modeLabel + " · " + currentPosition + " / " + entryCount + hints
                        readonly property string destinationDetail: workspaceName.length
                            ? workspaceName + " · " + detail : detail
                        readonly property string positionText: currentPosition + "/" + entryCount
                        readonly property string text: shellWindow.verticalDock
                            ? sidebarHeading + " · " + positionText : destinationDetail
                        readonly property bool truncated: switcherScopeHeading.truncated
                        Layout.fillWidth: true
                        spacing: theme.tokens.space.xs
                        onTruncatedChanged: if (shellWindow.switcherState.active) Qt.callLater(shellWindow.recordSwitcherUi)
                        Label {
                            id: switcherScopeHeading
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            elide: Text.ElideRight
                            font.pixelSize: shellWindow.dockMetric(shellWindow.verticalDock
                                ? theme.tokens.font.micro : theme.tokens.font.caption)
                            color: theme.tokens.colors.muted
                            text: shellWindow.verticalDock ? switcherScope.sidebarHeading
                                : (switcherScope.workspaceName.length ? switcherScope.workspaceName + " · " : "")
                                    + switcherScope.modeLabel + switcherScope.hints
                            textFormat: Text.PlainText
                            Accessible.name: switcherScope.destinationDetail
                        }
                        Label {
                            id: switcherPosition
                            Layout.minimumWidth: implicitWidth
                            text: switcherScope.positionText
                            font: switcherScopeHeading.font
                            color: theme.tokens.colors.muted
                            Accessible.ignored: true
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        wrapMode: shellWindow.shortSidebar ? Text.Wrap : Text.NoWrap
                        maximumLineCount: shellWindow.shortSidebar ? 2 : 1
                        font.pixelSize: shellWindow.dockMetric(theme.tokens.font.subtitle)
                        font.bold: true
                        color: theme.tokens.colors.text
                        text: shellWindow.selectedEntry.name || "No window available"
                        textFormat: Text.PlainText
                        Accessible.name: text
                        Accessible.description: switcherScope.destinationDetail
                        AccessibleAnnouncement {
                            anchors.fill: parent
                            bridge: desktop
                            sourceVisible: switcherLayout.visible
                            announcement: {
                                if (shellWindow.selectedIndex < 0) return ""
                                const scope = switcherScope.windowMode ? qsTr("Windows") : qsTr("Applications")
                                const name = shellWindow.selectedEntry.name || qsTr("Untitled window")
                                const position = qsTr("%1 of %2").arg(switcherScope.currentPosition)
                                    .arg(switcherScope.entryCount)
                                const state = shellWindow.selectedEntry.minimized ? qsTr("Minimized") : ""
                                const subset = shellWindow.switcherState.truncated ? qsTr("Recent subset") : ""
                                return [scope, name, position, switcherScope.workspaceName, state, subset]
                                    .filter(part => part.length).join(". ")
                            }
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: !shellWindow.compactSwitcher
                        elide: Text.ElideRight
                        font.pixelSize: shellWindow.dockMetric(theme.tokens.font.caption)
                        color: theme.tokens.colors.muted
                        text: shellWindow.switcherHint
                    }
                    Rectangle {
                        id: switcherTrack
                        Layout.fillWidth: true
                        Layout.preferredHeight: 4
                        radius: 2
                        color: theme.tokens.colors.border
                        Accessible.ignored: true
                        Rectangle {
                            width: parent.width * switcherProgress.value
                            height: parent.height
                            radius: parent.radius
                            color: theme.tokens.colors.accent
                        }
                    }
                }
                SwitcherButton {
                    id: switchPrevious
                    text: "‹"
                    font.pixelSize: shellWindow.dockMetric(theme.tokens.font.title)
                    enabled: shellWindow.switcherState.entries.length > 1
                    Accessible.name: "Previous switcher item"
                    PreviewGesture { id: previousGesture; operation: "cycle"; reverse: true }
                    Accessible.onPressAction: previousGesture.accessible()
                    onPressed: previousGesture.begin()
                    onClicked: previousGesture.complete()
                    onCanceled: previousGesture.cancel()
                    onVisibleChanged: if (!visible) previousGesture.cancel()
                    onEnabledChanged: if (!enabled) previousGesture.cancel()
                    Component.onDestruction: previousGesture.cancel()
                }
                SwitcherButton {
                    id: switchNext
                    text: "›"
                    font.pixelSize: shellWindow.dockMetric(theme.tokens.font.title)
                    enabled: shellWindow.switcherState.entries.length > 1
                    Accessible.name: "Next switcher item"
                    PreviewGesture { id: nextGesture; operation: "cycle" }
                    Accessible.onPressAction: nextGesture.accessible()
                    onPressed: nextGesture.begin()
                    onClicked: nextGesture.complete()
                    onCanceled: nextGesture.cancel()
                    onVisibleChanged: if (!visible) nextGesture.cancel()
                    onEnabledChanged: if (!enabled) nextGesture.cancel()
                    Component.onDestruction: nextGesture.cancel()
                }
                SwitcherButton {
                    id: switchConfirm
                    Layout.preferredWidth: shellWindow.dockMetric(shellWindow.shortSidebar ? 32 : 58)
                    text: "Switch"
                    font.pixelSize: shellWindow.dockMetric(shellWindow.shortSidebar
                        ? theme.tokens.font.micro : theme.tokens.font.small)
                    enabled: shellWindow.selectedIndex >= 0
                    highlighted: true
                    Accessible.name: "Activate selected switcher item"
                    Accessible.description: switcherScope.workspaceName.length
                        ? qsTr("%1, %2").arg(shellWindow.selectedEntry.name).arg(switcherScope.workspaceName)
                        : shellWindow.selectedEntry.name || ""
                    property string confirmationHandle: ""
                    function cancelConfirmation() {
                        if (confirmationHandle.length)
                            desktop.cancelSwitcherConfirmation(confirmationHandle)
                        confirmationHandle = ""
                    }
                    Accessible.onPressAction: {
                        cancelConfirmation()
                        desktop.confirmSwitcherAccessible()
                    }
                    onPressed: {
                        cancelConfirmation()
                        confirmationHandle = desktop.beginSwitcherConfirmation(desktop.captureInput())
                    }
                    onClicked: {
                        const handle = confirmationHandle
                        confirmationHandle = ""
                        if (handle.length)
                            desktop.completeSwitcherConfirmation(handle, desktop.captureInput())
                    }
                    onCanceled: cancelConfirmation()
                    onVisibleChanged: if (!visible) cancelConfirmation()
                    onEnabledChanged: if (!enabled) cancelConfirmation()
                    Component.onDestruction: cancelConfirmation()
                }
                SwitcherButton {
                    id: switchCancel
                    text: "×"
                    font.pixelSize: shellWindow.dockMetric(theme.tokens.font.heading)
                    Accessible.name: "Cancel window switcher"
                    PreviewGesture { id: cancelGesture; operation: "cancel" }
                    Accessible.onPressAction: cancelGesture.accessible()
                    onPressed: cancelGesture.begin()
                    onClicked: cancelGesture.complete()
                    onCanceled: cancelGesture.cancel()
                    onVisibleChanged: if (!visible) cancelGesture.cancel()
                    onEnabledChanged: if (!enabled) cancelGesture.cancel()
                    Component.onDestruction: cancelGesture.cancel()
                }
            }
        }
    }
}
