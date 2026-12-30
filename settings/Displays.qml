import Qt.labs.platform as Platform
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: window
    palette: Luma.ControlPalette { appearance: theme }
    title: Qt.application.displayName
    visible: false
    width: 740
    height: 600
    minimumWidth: 320
    minimumHeight: 88
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: window; appearance: theme }
    property string section: "displays"
    // Store section keys only. Search queries and individual controls stay out of history.
    property var sectionTrail: ["displays"]
    property int trailIndex: 0
    function canVisit(step) {
        const target = trailIndex + step
        return !sectionsDrawer.visible && !finder.searching && target >= 0 && target < sectionTrail.length
    }
    function visitSection(step) {
        if (!canVisit(step)) return
        trailIndex += step
        openSection(sectionTrail[trailIndex])
        focusNavigation(compactNavigation ? finder.sectionsButton : selectedNavigation())
        Qt.callLater(record)
    }
    Shortcut {
        sequences: ["Ctrl+[", "Meta+[", "Alt+Left", "Back"]
        enabled: window.canVisit(-1)
        autoRepeat: false
        onActivated: window.visitSection(-1)
    }
    Shortcut {
        sequences: ["Ctrl+]", "Meta+]", "Alt+Right", "Forward"]
        enabled: window.canVisit(1)
        autoRepeat: false
        onActivated: window.visitSection(1)
    }
    TapHandler {
        parent: window.contentItem
        acceptedButtons: Qt.BackButton | Qt.ExtraButton4
        enabled: window.canVisit(-1)
        onTapped: window.visitSection(-1)
    }
    TapHandler {
        parent: window.contentItem
        acceptedButtons: Qt.ForwardButton | Qt.ExtraButton3
        enabled: window.canVisit(1)
        onTapped: window.visitSection(1)
    }
    readonly property bool compactWidth: width < 580
    property bool compactNavigation: false
    property Item resumeNavigation: null
    readonly property string sidebarSection: finder.searching ? "" : section
    readonly property bool linkTypeAvailable: !preferences.saving && !preferences.closing
    property bool allowClose: false
    onClosing: close => {
        if (keyboardSettings.model.saving || (!allowClose && !preferences.requestClose())) close.accepted = false
    }
    Connections { target: preferences; function onCloseReady() { window.allowClose = true; window.close() } }
    Connections { target: screenReaderSettings; function onChanged() { window.record() } }
    Shortcut { sequences: ["Ctrl+F", "Meta+F"]; enabled: !sectionsDrawer.visible; onActivated: finder.focusSearch() }
    Shortcut { sequences: ["Ctrl+W", "Meta+W"]; enabled: !sectionsDrawer.visible; onActivated: window.close() }

    // The sidebar is inside a closed drawer on narrow screens. Keep menu
    // availability tied to the service, not the drawer's inherited visibility.
    component SectionCommand: Platform.MenuItem {
        required property Item navigation
        readonly property bool current: window.sidebarSection === navigation.sectionKey
        text: navigation.Accessible.name || navigation.text
        checkable: true
        Component.onCompleted: checked = current
        onCurrentChanged: checked = current
        onTriggered: {
            if (visible && enabled) window.openSearchResult({section: navigation.sectionKey, navigation: navigation})
            // A platform toggle also fires for the already selected page.
            checked = current
        }
    }
    Platform.MenuBar {
        window: chrome.targetWindow
        Platform.Menu {
            id: fileMenu
            title: qsTr("File")
            onAboutToShow: chrome.presentedMenu = fileMenu
            onAboutToHide: if (chrome.presentedMenu === fileMenu) chrome.presentedMenu = null
            Platform.MenuItem {
                text: qsTr("Close Window") + "\tCtrl+W"
                enabled: !sectionsDrawer.visible && !keyboardSettings.model.saving && !preferences.closing
                onTriggered: window.close()
            }
        }
        Platform.Menu {
            id: viewMenu
            title: qsTr("View")
            onAboutToShow: chrome.presentedMenu = viewMenu
            onAboutToHide: if (chrome.presentedMenu === viewMenu) chrome.presentedMenu = null
            Platform.MenuItem {
                text: qsTr("Find a Setting") + "\tCtrl+F"
                enabled: !sectionsDrawer.visible
                onTriggered: finder.focusSearch()
            }
            Platform.MenuSeparator {}
            SectionCommand { navigation: displayNavigation }
            SectionCommand { navigation: appearanceNavigation }
            SectionCommand { navigation: wallpaperNavigation }
            SectionCommand { navigation: widgetsNavigation; visible: widgetSettings.available }
            Platform.MenuSeparator {}
            SectionCommand { navigation: applicationsNavigation }
            SectionCommand { navigation: recoveryNavigation }
            SectionCommand { navigation: searchNavigation }
            SectionCommand { navigation: usageNavigation; visible: usageTime.available }
            Platform.MenuSeparator {}
            SectionCommand { navigation: soundNavigation }
            SectionCommand { navigation: mouseNavigation }
            SectionCommand { navigation: keyboardNavigation }
            SectionCommand { navigation: accessibilityNavigation; visible: screenReaderSettings.model.available }
            SectionCommand { navigation: batteryNavigation }
        }
    }
    Component.onCompleted: updateNavigationLayout()
    onCompactWidthChanged: Qt.callLater(updateNavigationLayout)
    onActiveChanged: if (!active) sectionsDrawer.close()
    component SchemeButton: RadioButton {
        id: scheme
        required property string mode
        Layout.fillWidth: true
        Layout.preferredWidth: 1
        implicitHeight: window.height < 300 ? 32 : 112
        padding: 0
        checked: theme.mode === mode
        hoverEnabled: true
        onClicked: window.chooseAppearance(mode, scheme)
        indicator: null
        topInset: -3
        bottomInset: -3
        leftInset: -3
        rightInset: -3
        background: Rectangle {
            radius: 10
            color: scheme.down || (scheme.checked && !preview.visible)
                ? theme.tokens.colors.selection : "transparent"
            border.width: scheme.visualFocus || (scheme.checked && !preview.visible) ? 2 : 0
            border.color: theme.tokens.colors.focus
        }
        contentItem: Item {
            Item {
                id: preview
                // Reuse the miniature desktop during scroll. Pressed feedback extends
                // four pixels outside the layer, so draw it directly while pressed.
                // Software layers can retain a clipped miniature on scaled outputs.
                layer.enabled: visible && appearancePage.visible && !scheme.down
                    && Screen.devicePixelRatio === 1 && (window.displayState.output.scale || 1) === 1
                visible: height > 0
                width: Math.min(140, parent.width - 14)
                height: parent.height < 64 ? 0 : 78
                anchors.horizontalCenter: parent.horizontalCenter
                y: 4
                Image {
                    anchors.fill: parent
                    source: "../ui/wallpapers/blue-hour.jpg"
                    sourceSize.width: 320
                    fillMode: Image.PreserveAspectCrop
                }
                // Both halves share the same coordinates so Auto shows a
                // single window split at its midpoint, even on narrow screens.
                Repeater {
                    model: scheme.mode === "auto" ? 2 : 1
                    Item {
                        id: slice
                        required property int index
                        readonly property bool dark: scheme.mode === "dark" || index === 1
                        width: scheme.mode === "auto" ? preview.width / 2 : preview.width
                        height: preview.height
                        x: index * width
                        clip: true
                        Rectangle {
                            x: -slice.x
                            width: preview.width
                            height: preview.height
                            color: slice.dark ? "#3308152c" : "#22ffffff"
                            // The menu and Dock share the window's split in Auto.
                            Rectangle {
                                width: parent.width
                                height: 8
                                color: slice.dark ? "#cc15181f" : "#d9f7f9ff"
                                Repeater {
                                    model: [0.08, 0.17, 0.27, 0.77, 0.87]
                                    Rectangle {
                                        required property real modelData
                                        x: Math.round(parent.width * modelData)
                                        y: 3
                                        width: Math.max(2, Math.round(parent.width * 0.055))
                                        height: 2
                                        radius: 1
                                        color: slice.dark ? "#e9edf7" : "#465266"
                                    }
                                }
                            }
                            Rectangle {
                                anchors.horizontalCenter: parent.horizontalCenter
                                y: parent.height - 12
                                width: Math.min(42, parent.width - 10)
                                height: 9
                                radius: 4
                                color: slice.dark ? "#cc323744" : "#d9edf1fa"
                                Row {
                                    anchors.centerIn: parent
                                    spacing: 2
                                    Repeater {
                                        model: ["#389aff", "#ffb340", "#8e72ea", "#39bb84", "#f66565"]
                                        Rectangle { width: 4; height: 4; radius: 1; color: modelData }
                                    }
                                }
                            }
                            Rectangle {
                                x: Math.round(parent.width * 0.10)
                                y: 13
                                width: Math.round(parent.width * 0.62)
                                height: 36
                                radius: 5
                                color: slice.dark ? "#ad333640" : "#cce6ebf4"
                                border.color: "#38ffffff"
                            }
                            Rectangle {
                                x: Math.round(parent.width * 0.22)
                                y: 22
                                width: Math.round(parent.width * 0.67)
                                height: 39
                                radius: 5
                                color: slice.dark ? "#202126" : "#ffffff"
                                border.color: slice.dark ? "#76777e" : "#cbd1da"
                                Row {
                                    x: 5
                                    y: 5
                                    spacing: 2
                                    Repeater {
                                        model: ["#ff5f57", "#febc2e", "#28c840"]
                                        Rectangle { width: 3; height: 3; radius: 1.5; color: modelData }
                                    }
                                }
                                Rectangle {
                                    x: 1
                                    y: 12
                                    width: parent.width - 2
                                    height: 1
                                    color: slice.dark ? "#474851" : "#dee1e7"
                                }
                                Rectangle {
                                    x: 5
                                    y: 17
                                    width: Math.round(parent.width * 0.26)
                                    height: 6
                                    radius: 2
                                    color: theme.tokens.colors.accent
                                }
                                Repeater {
                                    model: 2
                                    Rectangle {
                                        required property int index
                                        x: Math.round(parent.width * 0.44)
                                        y: 18 + 6 * index
                                        width: Math.round(parent.width * (index ? 0.29 : 0.44))
                                        height: 2
                                        radius: 1
                                        color: slice.dark ? "#666976" : "#c2c7d3"
                                    }
                                }
                            }
                        }
                    }
                }
                Rectangle {
                    anchors.fill: parent
                    anchors.margins: -4
                    color: "transparent"
                    radius: 12
                    border.width: 5
                    border.color: scheme.down ? theme.tokens.colors.selection : theme.tokens.colors.surface
                }
                Rectangle {
                    anchors.fill: parent
                    color: "transparent"
                    radius: 9
                    border.color: theme.highContrast ? theme.tokens.colors.text : "#380e1830"
                }
            }
            // The cached miniature clips anything outside its bounds at 1×.
            // Keep the selection and hover ring independent of that layer.
            Rectangle {
                visible: preview.visible && (scheme.checked || (scheme.hovered && !window.pageInMotion))
                anchors.fill: preview
                anchors.margins: -4
                color: "transparent"
                radius: 12
                border.width: scheme.checked ? 2 : 1
                border.color: scheme.checked ? theme.tokens.colors.accent : theme.tokens.colors.muted
            }
            Label {
                anchors.horizontalCenter: parent.horizontalCenter
                y: preview.visible ? preview.y + preview.height + 8 : (parent.height - height) / 2
                text: scheme.text
                color: theme.tokens.colors.text
                font.weight: scheme.checked ? Font.DemiBold : Font.Normal
                Accessible.ignored: true
            }
        }
    }

    function selectedNavigation() {
        const entry = finder.entries.find(candidate => candidate.section === section)
        return entry ? entry.navigation : null
    }
    function focusNavigation(control) {
        if (!active || !control || !control.visible || !control.enabled) return false
        control.forceActiveFocus(Qt.TabFocusReason)
        return true
    }
    function focusResumedNavigation() {
        if (!focusNavigation(resumeNavigation)) focusNavigation(selectedNavigation())
        resumeNavigation = null
    }
    function updateNavigationLayout() {
        if (compactWidth === compactNavigation) return
        // Capture keyboard focus before the shared sidebar changes parent or
        // the Sections button is hidden.
        const category = active ? focusedSidebarItem() : null
        const sectionsFocused = active && finder.sectionsButton.activeFocus
        compactNavigation = compactWidth
        if (compactNavigation) {
            if (category) {
                resumeNavigation = category
                focusNavigation(finder.sectionsButton)
            }
        } else if (sectionsDrawer.visible) {
            resumeNavigation = category
            sectionsDrawer.close()
        } else {
            if (sectionsFocused) focusResumedNavigation()
            else resumeNavigation = null
        }
    }
    function openSection(name, result = null) {
        resumeNavigation = null
        finder.clearSearch()
        finder.remember(name, result)
        if (sectionTrail[trailIndex] !== name) {
            sectionTrail = sectionTrail.slice(0, trailIndex + 1).concat(name).slice(-32)
            trailIndex = sectionTrail.length - 1
        }
        section = name
        sectionsDrawer.close()
        if (name === "applications") preferences.activate()
    }
    function openSearchResult(entry) {
        openSection(entry.section, entry)
        if (entry.mimeType) preferences.showType(entry.mimeType, entry.typeQuery)
        Qt.callLater(function() {
            if (section !== entry.section || finder.searching) return
            const destination = entry.destination
            const control = destination && destination.visible && destination.enabled ? destination
                : (compactWidth ? finder.sectionsButton : entry.navigation)
            control.forceActiveFocus(Qt.TabFocusReason)
            if (control === destination) revealControl(control, true)
            else if (destination === keyboardPage.layoutControl && keyboardPage.state.busy)
                keyboardPage.layoutSearchFallback = control
            record()
        })
    }
    function activePage() {
        switch (section) {
        case "appearance": return appearancePage
        case "applications": return defaultApplicationsPage
        case "recovery": return recoveryPage
        case "wallpaper": return wallpaperPage
        case "search": return searchPage
        case "sound": return soundPage
        case "mouse": return mousePage
        case "keyboard": return keyboardPage
        case "accessibility": return accessibilityPage
        case "battery": return batteryPage
        case "widgets": return widgetsPage
        case "usage": return usagePage
        default: return page
        }
    }
    readonly property var displayState: displays.model
    component DimensionArrow: Rectangle {
        required property bool increase
        required property bool pressed
        width: 18
        height: 11
        x: parent.width - width - 4
        y: parent.height / 2 - (increase ? height : 0)
        radius: 4
        color: pressed ? theme.tokens.colors.accentPressed : theme.tokens.colors.selection
        Repeater {
            model: 2
            Rectangle {
                required property int index
                x: index ? 8 : 5
                y: 5
                width: 5
                height: 2
                radius: 1
                rotation: (index === 0) === parent.increase ? -42 : 42
                color: parent.pressed ? theme.tokens.colors.onAccent : parent.enabled
                    ? theme.tokens.colors.text : theme.tokens.colors.disabled
            }
        }
    }
    component DisplayDivider: Rectangle {
        Layout.columnSpan: 2
        Layout.fillWidth: true
        implicitHeight: 1
        color: theme.highContrast ? theme.tokens.colors.border : Qt.alpha(theme.tokens.colors.text, 0.10)
    }
    component DisplayDimension: SpinBox {
        id: dimension
        implicitHeight: Math.max(26, contentItem.implicitHeight + 8)
        leftPadding: 10
        rightPadding: 30
        up.indicator: DimensionArrow { increase: true; pressed: dimension.up.pressed }
        down.indicator: DimensionArrow { increase: false; pressed: dimension.down.pressed }
        background: Rectangle {
            radius: 7
            color: theme.tokens.colors.surface
            border.width: dimension.visualFocus ? 2 : 1
            border.color: dimension.visualFocus ? theme.tokens.colors.focus
                : theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.17)
        }
        required property string axis
        required property int minimum
        // Host resizes can go below the minimum for a new output request.
        // Show the current draft faithfully until the user edits it.
        from: Math.min(minimum, window.displayState.draft[axis])
        to: Math.max(minimum, window.displayState["max_" + axis])
        stepSize: 4
        editable: true
        value: draftValue()
        enabled: window.displayState.can_edit
        Component.onCompleted: displays.watchEditor(contentItem)

        function draftValue() {
            return Math.max(from, Math.min(to, window.displayState.draft[axis]))
        }
        function submitValue() {
            if (value === draftValue()) return
            const draft = window.displayState.draft
            displays.edit(axis === "width" ? value : draft.width,
                          axis === "height" ? value : draft.height, draft.scale)
        }
        onValueModified: submitValue()
        // The AT-SPI Value setter also changes value. Wait for the bound
        // range and draft to settle before treating a difference as an edit.
        onValueChanged: Qt.callLater(submitValue)
    }
    function outputEncoding(output) {
        if (!output || output.color_encoding !== "srgb") return ""
        const refresh = output.refresh_millihz ? " · " + qsTr("%1 Hz virtual mode").arg(output.refresh_millihz / 1000) : ""
        return "SDR sRGB" + refresh
    }
    function chooseAppearance(mode, control) {
        control.forceActiveFocus(Qt.TabFocusReason)
        if (theme.mode !== mode || theme.error.length > 0) theme.choose(mode)
    }
    Connections {
        target: displays
        function onChanged() {
            if (window.displayState.confirming && !confirmDisplay.visible) confirmDisplay.open()
            else if (!window.displayState.confirming && confirmDisplay.visible) confirmDisplay.close()
        }
    }
    Dialog {
        id: confirmDisplay
        readonly property real layoutWidth: Math.max(0, Math.min(400, window.width - 24))
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: layoutWidth
        title: qsTr("Keep these display settings?")
        modal: true
        closePolicy: Popup.NoAutoClose
        onOpened: revertDisplay.forceActiveFocus(Qt.TabFocusReason)
        Shortcut {
            sequence: "Escape"
            enabled: confirmDisplay.visible && window.displayState.can_decide
            onActivated: displays.decideDisplay(false)
        }
        contentItem: Item {
            implicitHeight: countdown.implicitHeight
            Label {
                id: countdown
                // Measure wrapping from the window width, before the dialog lays out its content.
                width: Math.max(0, confirmDisplay.layoutWidth - confirmDisplay.leftPadding - confirmDisplay.rightPadding)
                wrapMode: Text.WordWrap
                text: qsTr("The previous display settings will return in %1 seconds.").arg(window.displayState.confirmation_seconds)
            }
        }
        footer: DialogButtonBox {
            Button {
                id: revertDisplay
                text: qsTr("Revert")
                enabled: window.displayState.can_decide
                onClicked: displays.decideDisplay(false)
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
            }
            Button {
                id: keepDisplay
                text: qsTr("Keep")
                highlighted: true
                enabled: window.displayState.can_keep
                onClicked: displays.decideDisplay(true)
                DialogButtonBox.buttonRole: DialogButtonBox.ActionRole
            }
        }
    }
    function box(item) {
        const p = item.mapToItem(window.contentItem, 0, 0)
        let focused = window.activeFocusItem
        while (focused && focused !== item) focused = focused.parent
        return {x: p.x + window.contentItem.x, y: p.y + window.contentItem.y,
            width: item.width, height: item.height,
            enabled: item.enabled, focused: focused === item, active_focus_on_tab: item.activeFocusOnTab, focus_policy: item.focusPolicy || 0}
    }
    function revealControl(control, fromSearch = false) {
        const flick = activePage().contentItem
        if (!control || !flick || !flick.contentItem) return
        // Keep the corner name, action and modifier together when they
        // stack vertically. Very short windows still reveal the focus.
        if (section === "appearance") {
            const row = hotCornerRows().find(item =>
                control === item.actionControl || control === item.modifierControl)
            if (row && hotCornerGroup.height + 16 <= flick.height)
                control = hotCornerGroup
            else if (row && row.height <= flick.height)
                control = row
        }
        const point = control.mapToItem(flick.contentItem, 0, 0)
        const inset = Math.min(8, Math.max(0, (flick.height - control.height) / 2))
        let top = flick.contentY
        // Leave context on either side of a search hit. Normal Tab navigation
        // should still move the page by only the minimum required distance.
        if (fromSearch) top = point.y - (flick.height - control.height) / 2
        else if (point.y < top + inset) top = point.y - inset
        else if (point.y + control.height > top + flick.height - inset)
            top = point.y + control.height + inset - flick.height
        top = Math.max(flick.originY, Math.min(top,
            flick.originY + Math.max(0, flick.contentHeight - flick.height)))
        if (Math.abs(top - flick.contentY) > 0.5) {
            flick.cancelFlick()
            flick.contentY = top
        }
    }
    function revealFocusedControl() {
        if (focusScrolledAway || section === "recovery" || section === "battery") return
        const controls = section === "appearance"
            ? [lightAppearance, darkAppearance, autoAppearance, lightStart, darkStart, saveSchedule, resetSchedule,
               accentChoice, languageChoice, contrastCheck, reduceMotionCheck,
               menuBarAutoHideChoice, titleBarDoubleClickChoice, tileByDraggingCheck, fillByDraggingCheck, tileWithAltCheck, tileMarginsCheck,
               translucentMenuBarCheck, translucentDockCheck, dockAutoHideCheck, dockSizeChoice, dockPositionChoice,
               dockMagnificationCheck, dockSeparateMinimizedCheck, dockRecentAppsCheck, dockIndicatorsCheck, translucentPopupsCheck, applicationBlurCheck]
            : (section === "applications" ? defaultApplicationsPage.focusControls
                : section === "wallpaper" ? wallpaperPage.focusControls
                : section === "search" ? searchPage.focusControls
                : section === "sound" ? soundPage.focusControls()
                : section === "mouse" ? mousePage.focusControls
                : section === "keyboard" ? keyboardPage.focusControls
                : section === "accessibility" ? accessibilityPage.focusControls
                : section === "widgets" ? widgetsPage.focusControls()
                : section === "usage" ? usagePage.focusControls
                : [...outputArrangement.screenItems(), desktopWidth, desktopHeight, scaleChoice, virtualPrimaryScale,
                   secondaryToggle, virtualScaleChoice, rotationChoice, resetButton, applyButton])
        if (section === "appearance") {
            for (const row of hotCornerRows())
                controls.push(row.actionControl, row.modifierControl)
        }
        const control = controls.find(candidate => {
            let item = window.activeFocusItem
            while (item && item !== candidate) item = item.parent
            return item === candidate
        })
        revealControl(section === "usage" ? usagePage.revealTarget(control) : control)
    }
    function hotCornerRows() {
        const rows = []
        for (let i = 0; i < hotCornerRepeater.count; ++i) {
            const row = hotCornerRepeater.itemAt(i)
            if (row) rows.push(row)
        }
        return rows
    }
    function focusedSidebarItem() {
        let item = activeFocusItem
        while (item && item.parent !== sidebarNavigation) item = item.parent
        return item
    }
    function navigateSidebar(event) {
        const key = event.key
        if (key !== Qt.Key_Up && key !== Qt.Key_Down && key !== Qt.Key_Home && key !== Qt.Key_End) return false
        if (event.modifiers & (Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return false
        const controls = sidebarNavigation.children.filter(item => item.activeFocusOnTab && item.visible && item.enabled)
        const current = controls.indexOf(focusedSidebarItem())
        if (current < 0) return false
        let next = 0
        if (key === Qt.Key_End) next = controls.length - 1
        else if (key === Qt.Key_Up) next = Math.max(0, current - 1)
        else if (key === Qt.Key_Down) next = Math.min(controls.length - 1, current + 1)
        return focusNavigation(controls[next])
    }
    function revealSidebarFocus() { revealSidebarItem(focusedSidebarItem()) }
    function revealSidebarAfterResize() {
        revealSidebarItem(focusedSidebarItem() || selectedNavigation())
    }
    onSectionChanged: Qt.callLater(function() { revealSidebarItem(selectedNavigation()) })
    function revealSidebarItem(item) {
        if (!item || !item.visible || sidebar.height <= 0) return
        const top = sidebarNavigation.y + item.y
        if (top < sidebar.contentY) sidebar.contentY = top
        else if (top + item.height > sidebar.contentY + sidebar.height)
            sidebar.contentY = top + item.height - sidebar.height
    }
    // Resizing should preserve a manual scroll away from the focused row.
    // Check once at the end of the gesture, before a resize can reflow rows.
    property bool focusScrolledAway: false
    onPageInMotionChanged: {
        if (pageInMotion || !activePage()?.activeFocus || !activeFocusItem) return
        const view = activePage().contentItem
        const top = activeFocusItem.mapToItem(view, 0, 0).y
        focusScrolledAway = top >= view.height || top + activeFocusItem.height <= 0
    }
    onActiveFocusItemChanged: {
        focusScrolledAway = false
        record()
        Qt.callLater(revealFocusedControl)
        Qt.callLater(revealSidebarFocus)
    }
    // A newly opened search result can take focus before its page has
    // a viewport. Narrowing the window can also wrap rows above the focus.
    Connections {
        target: window.activePage()
        enabled: !!target?.activeFocus && !window.pageInMotion
        function onWidthChanged() { Qt.callLater(window.revealFocusedControl) }
        function onHeightChanged() { Qt.callLater(window.revealFocusedControl) }
    }
    function record() {
        if (!displays.diagnosticsEnabled) return
        const outputLines = []
        const outputBoxes = []
        for (let i = 0; i < outputSummary.count; ++i) {
            const label = outputSummary.itemAt(i)
            if (label && label.visible) {
                outputLines.push(label.text)
                outputBoxes.push(box(label))
            }
        }
        const arrangementCells = outputArrangement.visible ? outputArrangement.screenItems().map(item =>
            ({name: item.modelData.name, rect: box(item), details: item.details,
              label: item.shortName, label_visible: item.contentItem.visible})) : []
        displays.recordUi({width: box(desktopWidth), height: box(desktopHeight),
            display_controls: box(displayControls), display_controls_visible: displayControls.visible,
            display_actions_visible: applyButton.visible, displayed_width: desktopWidth.value, displayed_height: desktopHeight.value,
            display_image: box(displayImage), display_image_ready: displayImage.status === Image.Ready,
            scale: box(scaleChoice), apply: box(applyButton), reset: box(resetButton),
            scale_option: scaleChoice.popup.visible && scaleChoice.popup.contentItem.currentItem
                ? box(scaleChoice.popup.contentItem.currentItem) : null,
            scale_highlighted: scaleChoice.highlightedIndex,
            confirmation_visible: confirmDisplay.opened, keep_display: box(keepDisplay), revert_display: box(revertDisplay),
            virtual_primary_scale: box(virtualPrimaryScale), virtual_primary_popup: virtualPrimaryScale.popup.visible,
            virtual_scale: box(virtualScaleChoice), virtual_scale_popup: virtualScaleChoice.popup.visible,
            rotation: box(rotationChoice), rotation_popup: rotationChoice.popup.visible,
            secondary_toggle: box(secondaryToggle),
            history_back: box(historyBack), history_forward: box(historyForward),
            history_visible: historyControls.visible, history_open: historyBack.listing || historyForward.listing,
            close: box(chrome.closeButton), chrome:chrome.diagnostics(), resizeFrame:chrome.resizeFrame.diagnostics(), appearance: box(appearanceNavigation), light: box(lightAppearance), dark: box(darkAppearance), section: section, scheme: theme.scheme, viewport: box(activePage()), applications: box(applicationsNavigation), defaults: defaultApplicationsPage.diagnostics(), window_height: window.height,
            scroll_limit: Math.max(0, activePage().contentItem.contentHeight - activePage().contentItem.height),
            scrolling: activePage().contentItem.moving, content_y: activePage().contentItem.contentY,
            reduce_motion: theme.reduceMotion, theme_error: theme.error, motion_control: box(reduceMotionCheck),
            language: theme.language, language_choice: box(languageChoice),
            language_displayed: languageChoice.currentText, language_popup: languageChoice.popup.opened,
            high_contrast: theme.highContrast, contrast_control: box(contrastCheck),
            menu_bar_auto_hide: theme.menuBarAutoHide, menu_bar_auto_hide_control: box(menuBarAutoHideChoice),
            menu_bar_auto_hide_popup: menuBarAutoHideChoice.popup.visible,
            menu_bar_auto_hide_highlighted: menuBarAutoHideChoice.highlightedIndex,
            title_bar_double_click: theme.titleBarDoubleClick, title_bar_double_click_control: box(titleBarDoubleClickChoice),
            title_bar_double_click_popup: titleBarDoubleClickChoice.popup.visible,
            title_bar_double_click_highlighted: titleBarDoubleClickChoice.highlightedIndex,
            tile_margins: theme.tileMargins, tile_margins_control: box(tileMarginsCheck),
            tile_by_dragging: theme.tileByDragging, tile_by_dragging_control: box(tileByDraggingCheck),
            fill_by_dragging: theme.fillByDragging, fill_by_dragging_control: box(fillByDraggingCheck),
            tile_with_alt: theme.tileWithAlt, tile_with_alt_control: box(tileWithAltCheck),
            hot_corners: hotCornerRows().map(row => ({key: row.modelData.key,
                action: box(row.actionControl), modifier: box(row.modifierControl),
                action_popup: row.actionControl.popup.visible, modifier_popup: row.modifierControl.popup.visible,
                action_highlighted: row.actionControl.highlightedIndex, modifier_highlighted: row.modifierControl.highlightedIndex})),
            translucent_menu_bar: theme.translucentMenuBar, material_control: box(translucentMenuBarCheck),
            translucent_dock: theme.translucentDock, dock_material_control: box(translucentDockCheck),
            dock_auto_hide: theme.dockAutoHide, dock_auto_hide_control: box(dockAutoHideCheck),
            dock_size: theme.dockSize, dock_size_control: box(dockSizeChoice),
            dock_size_popup: dockSizeChoice.popup.visible,
            dock_size_highlighted: dockSizeChoice.highlightedIndex,
            dock_position: theme.dockPosition, dock_position_control: box(dockPositionChoice),
            dock_position_popup: dockPositionChoice.popup.visible, dock_position_highlighted: dockPositionChoice.highlightedIndex,
            dock_indicators: theme.dockIndicators,
            dock_indicators_control: box(dockIndicatorsCheck),
            dock_magnification: theme.dockMagnification,
            dock_magnification_control: box(dockMagnificationCheck),
            dock_separate_minimized: theme.dockSeparateMinimized,
            dock_separate_minimized_control: box(dockSeparateMinimizedCheck),
            dock_recent_apps: theme.dockRecentApps,
            dock_recent_apps_control: box(dockRecentAppsCheck),
            translucent_popups: theme.translucentPopups, popup_material_control: box(translucentPopupsCheck),
            application_blur: theme.applicationBlur, application_blur_control: box(applicationBlurCheck),
            mode: theme.mode, automatic: box(autoAppearance), light_start: box(lightStart), dark_start: box(darkStart),
            save_schedule: box(saveSchedule), reset_schedule: box(resetSchedule),
            schedule_draft: {light: lightStart.text, dark: darkStart.text, dirty: scheduleEditor.dirty},
            appearance_choices: [accentChoice, menuBarAutoHideChoice, titleBarDoubleClickChoice, dockSizeChoice, dockPositionChoice]
                .map(choice => ({value: choice.currentValue, text: choice.displayText})),
            accent_swatches: swatches.visible ? swatches.children.slice(0, swatchItems.count).map(item => box(item)) : [],
            accent: theme.accent, accent_choice: box(accentChoice), accent_displayed: accentChoice.currentValue,
            accent_popup: accentChoice.popup.visible,
            native_focused: displays.windowFocused(window),
            recovery_navigation: box(recoveryNavigation), recovery: recoveryPage.diagnostics(),
            wallpaper_navigation: box(wallpaperNavigation), wallpaper: wallpaperPage.diagnostics(),
            search_navigation: box(searchNavigation), search: searchPage.diagnostics(),
            battery_navigation: box(batteryNavigation), battery: batteryPage.diagnostics(),
            sound_navigation: box(soundNavigation), sound: soundPage.diagnostics(),
            mouse_navigation: box(mouseNavigation), mouse: mousePage.diagnostics(),
            keyboard_navigation: box(keyboardNavigation), keyboard: keyboardPage.diagnostics(),
            accessibility_available: screenReaderSettings.model.available,
            accessibility_navigation: box(accessibilityNavigation), accessibility: accessibilityPage.diagnostics(),
            widgets_navigation: box(widgetsNavigation), widgets: widgetsPage.diagnostics(),
            usage_navigation: box(usageNavigation), usage: usagePage.diagnostics(),
            finder: finder.diagnostics(),
            compact_width: compactWidth, sections_open: sectionsDrawer.opened, sections_visible: sectionsDrawer.visible,
            sections_button: compactWidth ? box(finder.sectionsButton) : ({}),
            displays_navigation: box(displayNavigation), sections_viewport: box(sidebar),
            sidebar_y: sidebar.contentY, sidebar_limit: sidebar.contentHeight - sidebar.height,
            display_output_lines: outputLines, display_output_boxes: outputBoxes,
            display_arrangement: {visible: outputArrangement.visible, bounds: box(outputArrangement),
                scale: outputArrangement.diagramScale, cells: arrangementCells},
            display_status: {text: displayStatus.text, geometry: box(displayStatus)},
            focus_item: window.activeFocusItem ? window.activeFocusItem.toString() : ""})
    }
    // Avoid rebuilding the entire diagnostics map on every scrolling frame.
    // Keep the first frames free of geometry queries and JSON writes.
    property var scrollingPage: null
    readonly property bool pageInMotion: (scrollingPage !== null && scrollingPage !== sidebar)
        || !!activePage()?.contentItem?.moving || !!activePage()?.ScrollBar.vertical?.pressed
    component PageScroll: Luma.PixelScroll {
        reduceMotion: theme.reduceMotion
        enabled: view.visible && bottom > view.originY
        onActiveChanged: {
            if (active) window.scrollingPage = view
            else if (window.scrollingPage === view) {
                window.scrollingPage = null
                Qt.callLater(window.record)
            }
        }
    }
    Timer { id: scrollSample; interval: 500 }
    Timer { id: firstScrollSample; interval: 100; onTriggered: window.record() }
    onFrameSwapped: {
        defaultApplicationsPage.finishResultReveal()
        if (!displays.diagnosticsEnabled) return
        if (sidebar.moving || scrollingPage === sidebar || activePage().contentItem.moving
                || scrollingPage === activePage().contentItem) {
            if (scrollSample.running) return
            scrollSample.start()
            firstScrollSample.start()
            return
        } else {
            firstScrollSample.stop()
            scrollSample.stop()
        }
        record()
    }
    component SectionButton: ToolButton {
        id: entry
        required property string sectionKey
        required property color tint
        required property string symbol
        readonly property bool showHover: hovered && !sidebarScroll.scrolling && !sidebar.moving
        readonly property bool current: window.sidebarSection === sectionKey
        readonly property bool accented: current && (chrome.emphasis >= 0.5 || theme.highContrast)
        Layout.fillWidth: true
        // Keep the compact density when the sidebar shares a short window.
        implicitHeight: window.height >= 560 ? 32 : 28
        leftPadding: 9
        rightPadding: 8
        verticalPadding: 4
        Accessible.name: text
        Accessible.selected: current
        onClicked: window.openSection(sectionKey)
        Keys.onReturnPressed: click()
        Keys.onEnterPressed: click()
        background: Rectangle {
            radius: height / 2
            color: entry.current ? chrome.sidebarHighlight(entry.down ? theme.tokens.colors.accentPressed : theme.tokens.colors.accent)
                : entry.down || (theme.highContrast && entry.showHover) ? theme.tokens.colors.selection
                : entry.showHover
                    ? Qt.alpha(theme.tokens.colors.text, 0.11) : "transparent"
            border.color: entry.accented ? theme.tokens.colors.onAccent : theme.tokens.colors.focus
            border.width: window.active && entry.visualFocus ? 2 : theme.highContrast && entry.current ? 1 : 0
        }
        readonly property Component artwork: Component {
            Rectangle {
                implicitWidth: 20
                implicitHeight: 20
                radius: 5
                gradient: Gradient {
                    GradientStop { position: 0; color: Qt.lighter(entry.tint, 1.24) }
                    GradientStop { position: 1; color: entry.tint }
                }
                Canvas {
                    anchors.fill: parent
                    onPaint: {
                        const ctx = getContext("2d")
                        ctx.reset()
                        ctx.strokeStyle = "white"
                        ctx.lineWidth = 1.45
                        ctx.lineCap = "round"
                        ctx.lineJoin = "round"
                        ctx.path = entry.symbol
                        ctx.stroke()
                    }
                }
            }
        }
        contentItem: RowLayout {
            spacing: 7
            Loader { sourceComponent: entry.artwork }
            Text {
                Layout.fillWidth: true
                text: entry.text
                font: entry.font
                color: entry.accented ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                elide: Text.ElideRight
                Accessible.ignored: true
            }
        }
    }
    component HistoryButton: ToolButton {
        id: historyButton
        required property int direction
        readonly property bool listing: historyMenu.visible
        width: 30
        height: 28
        focusPolicy: Qt.NoFocus
        hoverEnabled: true
        enabled: window.canVisit(direction)
        text: direction < 0 ? qsTr("Back") : qsTr("Forward")
        Accessible.name: text
        Luma.WindowHint {
            appearance: theme
            text: historyButton.text
            visible: window.active && historyButton.enabled && historyButton.hovered
                && !historyPointer.pressed && !historyButton.down && !historyMenu.visible
        }
        background: Luma.ToolbarFeedback {
            button: historyButton
            appearance: theme
            pressed: historyButton.down || historyPointer.containsPress || historyMenu.visible
        }
        contentItem: Item {
            Repeater {
                model: 2
                Rectangle {
                    required property int index
                    x: (parent.width - width) / 2
                    y: (parent.height - height) / 2 + (index ? 3 : -3)
                    width: 10
                    height: 2
                    radius: 1
                    rotation: historyButton.direction * (index ? -45 : 45)
                    color: historyButton.enabled ? chrome.captionInk : theme.tokens.colors.disabled
                }
            }
        }
        onClicked: window.visitSection(direction)
        MouseArea {
            id: historyPointer
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton | Qt.RightButton
            property bool holding: false
            onPressed: mouse => {
                holding = false
                if (mouse.button === Qt.RightButton) historyButton.showHistory()
            }
            onPressAndHold: mouse => {
                if (mouse.button !== Qt.LeftButton) return
                holding = true
                historyButton.showHistory()
            }
            function rowAt(x, y) {
                const list = historyMenu.contentItem
                if (!list.contains(list.mapFromItem(this, x, y))) return -1
                for (let i = 0; i < historyMenu.count; ++i) {
                    const row = historyMenu.itemAt(i)
                    if (row?.contains(row.mapFromItem(this, x, y))) return i
                }
                return -1
            }
            onPositionChanged: mouse => {
                if (holding && historyMenu.visible) historyMenu.currentIndex = rowAt(mouse.x, mouse.y)
            }
            onReleased: mouse => {
                if (mouse.button !== Qt.LeftButton) return
                if (!holding) {
                    if (contains(Qt.point(mouse.x, mouse.y))) historyButton.click()
                } else if (historyMenu.visible) {
                    const index = rowAt(mouse.x, mouse.y)
                    if (index >= 0) {
                        historyMenu.close()
                        window.visitSection(historyMenu.entries[index].step)
                    }
                }
                holding = false
            }
            onCanceled: holding = false
        }
        function showHistory() {
            const items = []
            for (let step = direction; window.canVisit(step); step += direction) {
                const key = window.sectionTrail[window.trailIndex + step]
                const entry = finder.entries.find(candidate => candidate.section === key)
                if (entry) items.push({step, label: entry.navigation.Accessible.name || entry.navigation.text})
            }
            historyMenu.entries = items
            if (items.length) historyMenu.open()
        }
        Menu {
            id: historyMenu
            y: historyButton.height + 4
            popupType: Popup.Item
            property var entries: []
            padding: 6
            margins: 10
            width: 212
            height: Math.min(implicitHeight, window.height - 2 * margins)
            background: Luma.MenuSurface { appearance: theme }
            onVisibleChanged: Qt.callLater(window.record)
            Repeater {
                model: historyMenu.entries
                MenuItem {
                    required property var modelData
                    id: historyRow
                    text: modelData.label
                    implicitHeight: 30
                    background: Rectangle {
                        radius: 10
                        color: historyRow.highlighted ? theme.tokens.colors.accent : "transparent"
                    }
                    contentItem: Label {
                        text: historyRow.text
                        leftPadding: 6
                        verticalAlignment: Text.AlignVCenter
                        color: historyRow.highlighted ? theme.tokens.colors.onAccent : theme.tokens.colors.text
                        elide: Text.ElideRight
                    }
                    onTriggered: window.visitSection(modelData.step)
                }
            }
        }
    }
    header: Luma.WindowTitleBar {
        id: chrome
        targetWindow: window
        appearance: theme
        modalBlocked: sectionsDrawer.visible
        sectionHeading: !window.compactNavigation
        sectionLeadingWidth: historyControls.visible ? historyControls.width + 10 : 0
        Luma.ToolbarSurface {
            id: historyControls
            appearance: theme
            emphasis: chrome.emphasis
            visible: chrome.sectionHeading && chrome.height >= 36
            x: chrome.sidebarSize.width + 24
            anchors.verticalCenter: parent.verticalCenter
            z: 2
            width: 62
            height: 30
            HistoryButton { id: historyBack; direction: -1; x: 1; y: 1 }
            HistoryButton { id: historyForward; direction: 1; x: 31; y: 1 }
        }
        blendIntoContent: sectionHeading
        readonly property var selectedPage: window.selectedNavigation()
        displayCaption: finder.showingRecent ? finder.recentTitle
            : finder.searching ? qsTr("Search Results")
            : selectedPage?.Accessible.name || selectedPage?.text || caption
        sidebarSize: window.compactNavigation ? Qt.size(0, 0) : Qt.size(sidebarSlot.width, sidebarSlot.height)
        implicitHeight: window.height < 180 ? 28 : 40
    }
    Luma.SidebarDrawer {
        id: sectionsDrawer
        reduceMotion: theme.reduceMotion
        width: Math.min(232, window.width - 24)
        height: window.height
        onOpened: {
            window.focusResumedNavigation()
            Qt.callLater(window.record)
        }
        onClosed: Qt.callLater(function() {
            if (!sectionsDrawer.visible) {
                if (window.compactNavigation) window.focusNavigation(finder.sectionsButton)
                else if (window.resumeNavigation) window.focusResumedNavigation()
            }
            window.record()
        })
    }
    GridLayout {
        anchors.fill: parent
        columns: 2
        columnSpacing: theme.tokens.space.none
        rowSpacing: theme.tokens.space.none
        Item {
            id: sidebarSlot
            visible: !window.compactNavigation
            Layout.row: 0
            Layout.column: 0
            Layout.rowSpan: 2
            Layout.fillHeight: true
            Layout.preferredWidth: 160
            ColumnLayout {
                id: sidebarSearch
                z: 1
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
            }
        }
        Rectangle {
            parent: window.compactNavigation ? sectionsDrawer.contentItem : sidebarSlot
            anchors.fill: parent
            color: chrome.splitMaterial ? chrome.sidebarFill : theme.tokens.colors.sidebar
            bottomLeftRadius: parent === sidebarSlot && window.visibility === Window.Windowed
                ? theme.tokens.radius.window : 0
            Keys.onPressed: event => {
                if (event.key === Qt.Key_Escape && sectionsDrawer.visible) {
                    sectionsDrawer.close()
                    event.accepted = true
                } else event.accepted = window.navigateSidebar(event)
            }
            Flickable {
                id: sidebar
                onHeightChanged: Qt.callLater(window.revealSidebarAfterResize)
                onContentHeightChanged: Qt.callLater(window.revealSidebarAfterResize)
                PageScroll { id: sidebarScroll; view: sidebar }
                anchors.fill: parent
                anchors.topMargin: window.compactNavigation ? 0 : sidebarSearch.height
                clip: true
                contentWidth: width
                contentHeight: Math.max(height, sidebarNavigation.implicitHeight + 2 * sidebarNavigation.anchors.margins)
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: ScrollBar { palette.dark: theme.tokens.colors.text }
            }
            ColumnLayout {
                id: sidebarNavigation
                parent: sidebar.contentItem
                anchors { fill: parent; margins: 8 }
                spacing: 2
                SectionButton {
                    id: displayNavigation
                    text: qsTr("Displays")
                    Accessible.name: qsTr("Displays")
                    sectionKey: "displays"
                    tint: "#2576d7"
                    symbol: "M4 5H16V13H4Z M10 13V16 M7 16H13"
                }
                SectionButton {
                    id: appearanceNavigation
                    text: qsTr("Appearance")
                    Accessible.name: qsTr("Appearance")
                    sectionKey: "appearance"
                    tint: "#353b49"
                    symbol: "M10 4A6 6 0 1 1 9.99 4Z M10 5V15 M8 6V14 M6 8V12"
                }
                SectionButton {
                    id: applicationsNavigation
                    text: qsTr("Default Apps")
                    Accessible.name: qsTr("Default Applications")
                    sectionKey: "applications"
                    tint: "#187ae0"
                    symbol: "M4 5H16V15H4Z M4 8H16 M7 8V15"
                }
                SectionButton {
                    id: recoveryNavigation
                    text: qsTr("Recovery")
                    Accessible.name: qsTr("Session Recovery")
                    sectionKey: "recovery"
                    tint: "#239861"
                    symbol: "M4 9A6 6 0 1 1 5 14 M3 5L4 9L8 8 M10 7V10L13 12"
                }
                SectionButton {
                    id: wallpaperNavigation
                    text: qsTr("Wallpaper")
                    Accessible.name: qsTr("Wallpaper")
                    sectionKey: "wallpaper"
                    tint: "#1596a6"
                    symbol: "M3 15L8 8L12 13L14 10L18 15Z M13 5A1.5 1.5 0 1 0 13.01 5Z"
                }
                SectionButton {
                    id: searchNavigation
                    text: qsTr("Search")
                    Accessible.name: qsTr("Search")
                    sectionKey: "search"
                    tint: "#5862c6"
                    symbol: "M9 4A5 5 0 1 1 8.99 4Z M13 13L16 16"
                }
                SectionButton {
                    id: soundNavigation
                    text: qsTr("Sound")
                    sectionKey: "sound"
                    tint: "#df3657"
                    symbol: "M4 8H6L10 5V15L6 12H4Z M13 8Q15 10 13 12 M15 6Q19 10 15 14"
                }
                SectionButton {
                    id: mouseNavigation
                    text: qsTr("Mouse")
                    Accessible.name: qsTr("Mouse and Trackpad")
                    sectionKey: "mouse"
                    tint: "#737d8f"
                    symbol: "M6 8A4 4 0 0 1 14 8V12A4 4 0 0 1 6 12Z M10 5V8"
                }
                SectionButton {
                    id: keyboardNavigation
                    text: qsTr("Keyboard")
                    sectionKey: "keyboard"
                    tint: "#626c7c"
                    symbol: "M3 5H17V15H3Z M6 8H6.2 M9 8H9.2 M12 8H12.2 M14.5 8H14.7 M7 12H13"
                }
                SectionButton {
                    id: accessibilityNavigation
                    visible: screenReaderSettings.model.available
                    text: qsTr("Accessibility")
                    sectionKey: "accessibility"
                    tint: "#216cd4"
                    symbol: "M10 4A1.4 1.4 0 1 1 9.99 4Z M4 8Q10 10 16 8 M10 9V11L7 16 M10 11L13 16"
                }
                SectionButton {
                    id: batteryNavigation
                    text: qsTr("Battery")
                    sectionKey: "battery"
                    tint: "#239b45"
                    symbol: "M3 7H15V13H3Z M17 9V11 M5 9H11V11H5Z"
                }
                SectionButton {
                    id: widgetsNavigation
                    visible: widgetSettings.available
                    text: qsTr("Widgets")
                    Accessible.name: qsTr("Desktop Widgets")
                    sectionKey: "widgets"
                    tint: "#7552d3"
                    symbol: "M4 4H9V9H4Z M12 4H16V9H12Z M4 12H16V16H4Z"
                }
                SectionButton {
                    id: usageNavigation
                    visible: usageTime.available
                    text: qsTr("Usage Time")
                    Accessible.name: qsTr("Usage Time")
                    sectionKey: "usage"
                    tint: "#7351cb"
                    symbol: "M5 4H15L6 16H14L5 4Z"
                }
                Item { Layout.fillHeight: true }
            }
        }
        SettingsFinder {
            id: finder
            settingsWindow: window
            sectionsAvailable: window.compactNavigation
            sidebarSearchSlot: sidebarSearch
            onSectionsRequested: sectionsDrawer.open()
            Layout.row: 0
            Layout.column: 1
            Layout.rowSpan: searching ? 2 : 1
            Layout.fillWidth: true
            Layout.fillHeight: searching
            onOpenResult: entry => window.openSearchResult(entry)
            entries: [
                {title: "Displays", section: "displays", navigation: displayNavigation,
                    keywords: "monitor output screen resolution sdr srgb 显示器 显示 分辨率"},
                {title: "Display scale", section: "displays", navigation: displayNavigation, destination: scaleChoice,
                    available: !window.displayState.virtual_secondary_available && !window.displayState.multiple_outputs,
                    keywords: "dpi hidpi pixels magnification 缩放 比例"},
                {title: "Primary display scale", section: "displays", navigation: displayNavigation, destination: virtualPrimaryScale,
                    available: window.displayState.virtual_secondary_available,
                    keywords: "monitor output dpi hidpi magnification 主屏 缩放 比例"},
                {title: "Secondary display", section: "displays", navigation: displayNavigation, destination: secondaryToggle,
                    available: window.displayState.virtual_secondary_available,
                    keywords: "monitor output connect disconnect 副屏 双屏"},
                {title: "Secondary display scale", section: "displays", navigation: displayNavigation, destination: virtualScaleChoice,
                    available: window.displayState.virtual_scale_supported,
                    keywords: "monitor output dpi hidpi magnification 副屏 缩放 比例"},
                {title: "Secondary display rotation", section: "displays", navigation: displayNavigation, destination: rotationChoice,
                    available: window.displayState.virtual_scale_supported,
                    keywords: "monitor output rotate orientation 副屏 旋转"},
                {title: "Appearance", section: "appearance", navigation: appearanceNavigation,
                    keywords: "theme scheme colors 主题 外观"},
                {title: "Light appearance", section: "appearance", navigation: appearanceNavigation, destination: lightAppearance,
                    keywords: "theme scheme mode bright 亮色 浅色"},
                {title: "Dark appearance", section: "appearance", navigation: appearanceNavigation, destination: darkAppearance,
                    keywords: "theme scheme mode night 暗色 深色 夜间"},
                {title: "Auto appearance", section: "appearance", navigation: appearanceNavigation, destination: autoAppearance,
                    keywords: "theme schedule sunrise sunset automatic 定时 自动"},
                {title: "Accent color", section: "appearance", navigation: appearanceNavigation, destination: accentChoice,
                    keywords: "theme highlight graphite 强调色 颜色 石墨色"},
                {title: "Display language", section: "appearance", navigation: appearanceNavigation, destination: languageChoice,
                    keywords: "language locale translation english chinese 简体中文 英语 英文 语言 界面语言"},
                {title: "Increase contrast", section: "appearance", navigation: appearanceNavigation, destination: contrastCheck,
                    keywords: "accessibility high contrast 对比度 无障碍"},
                {title: "Reduce motion", section: "appearance", navigation: appearanceNavigation, destination: reduceMotionCheck,
                    keywords: "accessibility animation effects 动画 减少动态效果"},
                {title: "Hide menu bar", section: "appearance", navigation: appearanceNavigation, destination: menuBarAutoHideChoice,
                    keywords: "menu bar visibility auto hide desktop fullscreen top edge 菜单栏 自动 隐藏 全屏"},
                {title: "Double-click title bar", section: "appearance", navigation: appearanceNavigation,
                    destination: titleBarDoubleClickChoice, keywords: "window titlebar fill zoom minimize title bar 双击 标题栏 填满 最小化"},
                {title: "Tiled window margins", section: "appearance", navigation: appearanceNavigation,
                    destination: tileMarginsCheck, keywords: "tiling gap spacing windows 平铺 边距 间距"},
                {title: "Drag to side edges to tile", section: "appearance", navigation: appearanceNavigation,
                    destination: tileByDraggingCheck, keywords: "window left right half quarter snap 拖动 侧边 平铺"},
                {title: "Drag to top edge to fill", section: "appearance", navigation: appearanceNavigation,
                    destination: fillByDraggingCheck, keywords: "window top menu bar maximize snap 拖动 顶部 填满"},
                {title: tileWithAltCheck.text, section: "appearance", navigation: appearanceNavigation,
                    destination: tileWithAltCheck, keywords: "window option Alt drag half quarter snap 拖动 平铺"},
                {title: "Translucent menu bar", section: "appearance", navigation: appearanceNavigation, destination: translucentMenuBarCheck,
                    keywords: "transparency blur material 菜单栏 透明"},
                {title: "Translucent Dock", section: "appearance", navigation: appearanceNavigation, destination: translucentDockCheck,
                    keywords: "transparency blur material 程序坞 透明"},
                {title: "Automatically hide the Dock", section: "appearance", navigation: appearanceNavigation, destination: dockAutoHideCheck,
                    keywords: "dock bottom edge hide 程序坞 隐藏"},
                {title: "Dock size", section: "appearance", navigation: appearanceNavigation, destination: dockSizeChoice,
                    keywords: "dock small medium large 程序坞 大小"},
                {title: "Dock position", section: "appearance", navigation: appearanceNavigation, destination: dockPositionChoice,
                    keywords: "dock left bottom right 程序坞 位置 左侧 底部 右侧"},
                {title: "Magnify Dock icons", section: "appearance", navigation: appearanceNavigation,
                    destination: dockMagnificationCheck, keywords: "dock hover enlarge 程序坞 放大 悬停"},
                {title: "Show minimized windows separately", section: "appearance", navigation: appearanceNavigation,
                    destination: dockSeparateMinimizedCheck, keywords: "dock minimized restore 程序坞 最小化 还原"},
                {title: dockRecentAppsCheck.text, section: "appearance", navigation: appearanceNavigation,
                    destination: dockRecentAppsCheck, keywords: "dock recent reopen closed apps 程序坞 最近 关闭"},
                {title: dockIndicatorsCheck.text, section: "appearance", navigation: appearanceNavigation,
                    destination: dockIndicatorsCheck, keywords: "dock indicators dots running open 程序坞 指示点 运行 打开"},
                {title: "Hot Corners", section: "appearance", navigation: appearanceNavigation,
                    destination: hotCornerRepeater.itemAt(0)?.actionControl,
                    keywords: "corner dwell show desktop window application overview 热角 显示桌面 总览"},
                {title: "Translucent popups", section: "appearance", navigation: appearanceNavigation, destination: translucentPopupsCheck,
                    keywords: "transparency blur material 弹窗 透明"},
                {title: "Application background blur", section: "appearance", navigation: appearanceNavigation, destination: applicationBlurCheck,
                    keywords: "transparency material 应用 背景模糊"},
                {title: "Default Applications", section: "applications", navigation: applicationsNavigation,
                    destination: defaultApplicationsPage.typeSearch,
                    keywords: "handler mime file type association open with 默认应用 文件关联 打开方式"},
                {title: "Web links (HTTP and HTTPS)", section: "applications", navigation: applicationsNavigation,
                    destination: defaultApplicationsPage.typeSearch, mimeType: "web-links", typeQuery: "web links",
                    available: window.linkTypeAvailable,
                    keywords: "default browser website 默认浏览器 浏览器 网页链接"},
                {title: "Email links (mailto)", section: "applications", navigation: applicationsNavigation,
                    destination: defaultApplicationsPage.typeSearch, mimeType: "x-scheme-handler/mailto", typeQuery: "mailto",
                    available: window.linkTypeAvailable,
                    keywords: "default mail client email address 默认邮件 邮件链接 邮件客户端"},
                {title: "Session Recovery", section: "recovery", navigation: recoveryNavigation,
                    keywords: "restore startup reopen applications documents 恢复 会话"},
                {title: "Wallpaper", section: "wallpaper", navigation: wallpaperNavigation, destination: wallpaperPage.chooseImage,
                    keywords: "desktop background picture image 壁纸 桌面背景"},
                {title: "Click wallpaper to show desktop", section: "wallpaper", navigation: wallpaperNavigation,
                    destination: wallpaperPage.wallpaperClickControl, keywords: "reveal hide restore windows grouped work 点击壁纸 显示桌面"},
                {title: "Desktop items", section: "wallpaper", navigation: wallpaperNavigation, destination: wallpaperPage.desktopItems,
                    keywords: "show hide icons folders files 显示桌面图标 隐藏桌面图标 显示桌面文件 隐藏桌面文件 显示桌面项目 隐藏桌面项目"},
                {title: "Sort Desktop Items", section: "wallpaper", navigation: wallpaperNavigation,
                    destination: wallpaperPage.desktopItemOrder,
                    keywords: "icons order name size modified extension 桌面 图标 排序"},
                {title: "Calendar widget", section: "wallpaper", navigation: wallpaperNavigation, destination: wallpaperPage.calendar,
                    keywords: "desktop date month 日历 月历"},
                {title: "Launcher Search", section: "search", navigation: searchNavigation,
                    keywords: "index documents files folders location indexing 搜索 索引 文件"},
                {title: "Sound", section: "sound", navigation: soundNavigation,
                    keywords: "audio playback device speaker headphone volume mute 声音 音频 耳机 扬声器 音量 静音"},
                {title: "Reverse scrolling", section: "mouse", navigation: mouseNavigation, destination: mousePage.reverseControl,
                    keywords: "mouse trackpad touchpad pointer scrolling direction natural wheel 鼠标 触控板 滚动 方向 自然滚动"},
                {title: "Keyboard layout", section: "keyboard", navigation: keyboardNavigation,
                    destination: keyboardPage.layoutControl,
                    keywords: "input language dvorak qwerty xkb 键盘 布局 键位"},
                {title: "Keyboard shortcuts", section: "keyboard", navigation: keyboardNavigation,
                    destination: keyboardPage.shortcutControl,
                    keywords: "hotkey binding show desktop lock stop sharing 快捷键 组合键 冲突"},
                {title: "Screen Reader", section: "accessibility", navigation: accessibilityNavigation,
                    destination: accessibilityPage.toggleControl, available: screenReaderSettings.model.available,
                    keywords: "accessibility orca speech narration 无障碍 屏幕阅读器 读屏"},
                {title: "Battery", section: "battery", navigation: batteryNavigation,
                    keywords: "power electricity charge charging charger ac ups time remaining 电池 电源 电量 充电 续航"},
                {title: "Desktop Widgets", section: "widgets", navigation: widgetsNavigation,
                    available: widgetSettings.available,
                    keywords: "extension import permissions cards 扩展 小组件"},
                {title: "Usage Time", section: "usage", navigation: usageNavigation, destination: usagePage.trackingControl,
                    available: usageTime.available,
                    keywords: "screen time foreground app history statistics 使用时间 屏幕时间"}
            ]
        }
        DefaultApplications {
            id: defaultApplicationsPage
            settingsWindow: window
            visible: !finder.searching && window.section === "applications"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        SessionRecovery {
            id: recoveryPage
            PageScroll { view: recoveryPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "recovery"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Wallpaper {
            id: wallpaperPage
            PageScroll { view: wallpaperPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "wallpaper"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Search {
            id: searchPage
            PageScroll { view: searchPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "search"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Battery {
            id: batteryPage
            PageScroll { view: batteryPage.contentItem }
            settingsWindow: window
            monitor: batteryStatus
            visible: !finder.searching && window.section === "battery"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Sound {
            id: soundPage
            PageScroll { view: soundPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "sound"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Mouse {
            id: mousePage
            PageScroll { view: mousePage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "mouse"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Keyboard {
            id: keyboardPage
            PageScroll { view: keyboardPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "keyboard"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Accessibility {
            id: accessibilityPage
            PageScroll { view: accessibilityPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "accessibility"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Widgets {
            id: widgetsPage
            PageScroll { view: widgetsPage.contentItem }
            settingsWindow: window
            visible: !finder.searching && window.section === "widgets"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        UsageTime {
            id: usagePage
            settingsWindow: window
            visible: !finder.searching && window.section === "usage"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        ScrollView {
            id: appearancePage
            PageScroll { view: appearancePage.contentItem }
            visible: !finder.searching && window.section === "appearance"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                width: appearancePage.availableWidth
                spacing: theme.tokens.space.panel
                onHeightChanged: if (appearancePage.visible) Qt.callLater(window.revealFocusedControl)
                Pane {
                    Layout.topMargin: theme.tokens.space.panel
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    padding: theme.tokens.space.section
                    background: Rectangle { radius: theme.tokens.radius.large; color: theme.tokens.colors.surface; border.color: theme.tokens.colors.border }
                    RowLayout {
                        anchors.fill: parent
                        spacing: theme.tokens.space.md
                        uniformCellSizes: true
                        SchemeButton {
                            id: lightAppearance
                            mode: "light"
                            Keys.onRightPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onDownPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onLeftPressed: window.chooseAppearance("light", lightAppearance)
                            Keys.onUpPressed: window.chooseAppearance("light", lightAppearance)
                            text: qsTr("Light")
                            Accessible.name: qsTr("Light appearance")
                        }
                        SchemeButton {
                            id: darkAppearance
                            mode: "dark"
                            Keys.onRightPressed: window.chooseAppearance("auto", autoAppearance)
                            Keys.onDownPressed: window.chooseAppearance("auto", autoAppearance)
                            Keys.onLeftPressed: window.chooseAppearance("light", lightAppearance)
                            Keys.onUpPressed: window.chooseAppearance("light", lightAppearance)
                            text: qsTr("Dark")
                            Accessible.name: qsTr("Dark appearance")
                        }
                        SchemeButton {
                            id: autoAppearance
                            mode: "auto"
                            Keys.onLeftPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onUpPressed: window.chooseAppearance("dark", darkAppearance)
                            text: qsTr("Auto")
                            Accessible.name: qsTr("Auto appearance")
                            Accessible.description: qsTr("Switch between Light and Dark at the scheduled local times.")
                        }
                    }
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    text: qsTr("Applies to Luma’s Dock, menus, Notes, Files, System Settings, and file chooser.")
                    color: theme.tokens.colors.muted
                }
                ColumnLayout {
                    id: scheduleEditor
                    visible: theme.mode === "auto"
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    spacing: theme.tokens.space.md
                    property string baseLight
                    property string baseDark
                    readonly property bool dirty: lightStart.text !== baseLight || darkStart.text !== baseDark
                    function loadCurrent() {
                        baseLight = theme.lightTime
                        baseDark = theme.darkTime
                        lightStart.text = baseLight
                        darkStart.text = baseDark
                    }
                    Component.onCompleted: loadCurrent()
                    Connections {
                        target: theme
                        function onChanged() {
                            if (theme.mode !== "auto" || (!scheduleEditor.dirty &&
                                    (scheduleEditor.baseLight !== theme.lightTime || scheduleEditor.baseDark !== theme.darkTime))) {
                                scheduleEditor.loadCurrent()
                            }
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: qsTr("Use this computer’s local time in 24-hour HH:MM format.")
                        color: theme.tokens.colors.muted
                    }
                    GridLayout {
                        columns: 2
                        columnSpacing: theme.tokens.space.section
                        rowSpacing: theme.tokens.space.md
                        Label { text: qsTr("Light starts") }
                        TextField {
                            id: lightStart
                            Accessible.name: qsTr("Light starts")
                            maximumLength: 5
                            placeholderText: "HH:MM"
                            selectByMouse: true
                        }
                        Label { text: qsTr("Dark starts") }
                        TextField {
                            id: darkStart
                            Accessible.name: qsTr("Dark starts")
                            maximumLength: 5
                            placeholderText: "HH:MM"
                            selectByMouse: true
                        }
                    }
                    RowLayout {
                        spacing: theme.tokens.space.md
                        Button {
                            id: saveSchedule
                            text: qsTr("Save schedule")
                            enabled: scheduleEditor.dirty
                            onClicked: {
                                if (theme.chooseSchedule(lightStart.text, darkStart.text,
                                                         scheduleEditor.baseLight, scheduleEditor.baseDark)) {
                                    scheduleEditor.loadCurrent()
                                } else {
                                    Qt.callLater(function() { window.revealControl(appearanceError) })
                                }
                            }
                        }
                        Button {
                            id: resetSchedule
                            text: qsTr("Reset")
                            Accessible.name: qsTr("Reset schedule")
                            enabled: scheduleEditor.dirty
                            onClicked: { theme.reload(); scheduleEditor.loadCurrent() }
                        }
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    spacing: theme.tokens.space.md
                    Label {
                        id: accentLabel
                        Layout.fillWidth: true
                        text: qsTr("Accent color")
                    }
                    Row {
                        id: swatches
                        readonly property var previews: theme.accentPreviews
                        visible: appearancePage.availableWidth >= 2 * theme.tokens.space.page
                            + accentLabel.implicitWidth + implicitWidth + 142 + 2 * theme.tokens.space.md
                        Repeater {
                            id: swatchItems
                            model: theme.accentChoices
                            delegate: AbstractButton {
                                id: swatch
                                required property var modelData
                                readonly property bool selected: theme.accent === modelData.value
                                width: 26
                                height: 26
                                text: qsTr(modelData.label)
                                // The adjacent combo provides one tab stop for the same choices.
                                focusPolicy: Qt.NoFocus
                                Accessible.name: text
                                Accessible.role: Accessible.RadioButton
                                Accessible.checked: selected
                                ToolTip.visible: hovered && !window.pageInMotion
                                ToolTip.delay: 500
                                ToolTip.text: text
                                onClicked: {
                                    if (!selected && !theme.chooseAccent(modelData.value))
                                        Qt.callLater(function() { window.revealControl(appearanceError) })
                                }
                                background: Rectangle {
                                    radius: width / 2
                                    color: "transparent"
                                    border.color: swatch.selected ? theme.tokens.colors.text : theme.tokens.colors.muted
                                    border.width: swatch.selected ? 2 : swatch.hovered && !window.pageInMotion ? 1 : 0
                                }
                                contentItem: Item {
                                    Rectangle {
                                        anchors.centerIn: parent
                                        width: swatch.down && !theme.reduceMotion ? 16 : 18
                                        height: width
                                        radius: width / 2
                                        color: swatches.previews[swatch.modelData.value]
                                    }
                                }
                            }
                        }
                    }
                    Rectangle {
                        visible: !swatches.visible
                        Layout.preferredWidth: theme.tokens.space.control
                        Layout.preferredHeight: width
                        radius: width / 2
                        color: theme.tokens.colors.accent
                    }
                    PreferenceChoice {
                        id: accentChoice
                        Layout.preferredWidth: 142
                        model: theme.accentChoices.map(choice => ({
                            value: choice.value, label: qsTr(choice.label)
                        }))
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.accent)
                        Accessible.name: qsTr("Accent color")
                        Accessible.onPressAction: popup.open()
                        onActivated: index => {
                            if (!theme.chooseAccent(valueAt(index))) {
                                currentIndex = Qt.binding(() => savedIndex(theme.accent))
                                Qt.callLater(function() { window.revealControl(appearanceError) })
                            }
                        }
                        Connections {
                            target: accentChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    spacing: theme.tokens.space.md
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: qsTr("Display language")
                    }
                    PreferenceChoice {
                        id: languageChoice
                        Layout.preferredWidth: 142
                        // Keep both language names recognizable in either interface.
                        model: [{value: "system", label: qsTr("System default")},
                                {value: "en", label: "English"}, {value: "zh-CN", label: "简体中文"}]
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.language)
                        Accessible.name: qsTr("Display language")
                        Accessible.onPressAction: popup.open()
                        onActivated: index => {
                            if (!theme.chooseLanguage(valueAt(index))) {
                                currentIndex = Qt.binding(() => savedIndex(theme.language))
                                Qt.callLater(() => window.revealControl(appearanceError))
                            }
                        }
                    }
                }
                Label {
                    id: appearanceError
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    visible: theme.error.length > 0
                    text: qsTr(theme.error)
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.error
                    Accessible.role: Accessible.AlertMessage
                }
                PreferenceGroup {
                    PreferenceToggle {
                        id: contrastCheck
                        text: qsTr("Increase contrast")
                        Accessible.description: qsTr("Increase contrast for Luma text, focus indicators, and controls.")
                        checked: theme.highContrast
                        onClicked: theme.chooseHighContrast(!theme.highContrast)
                    }
                    PreferenceToggle {
                        id: reduceMotionCheck
                        text: qsTr("Reduce motion")
                        Accessible.description: qsTr("Skip animations in the Dock, app switcher, and window controls.")
                        checked: theme.reduceMotion
                        onClicked: theme.chooseReducedMotion(!theme.reduceMotion)
                    }
                }
                GridLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    columns: width >= menuBarAutoHideLabel.implicitWidth + menuBarAutoHideChoice.implicitWidth + columnSpacing ? 2 : 1
                    columnSpacing: theme.tokens.space.md
                    Label {
                        id: menuBarAutoHideLabel
                        Layout.fillWidth: true
                        text: qsTr("Hide menu bar")
                    }
                    PreferenceChoice {
                        id: menuBarAutoHideChoice
                        model: [{text: qsTr("Always"), value: "always"},
                                {text: qsTr("On Desktop"), value: "desktop"},
                                {text: qsTr("In Full Screen"), value: "fullscreen"},
                                {text: qsTr("Never"), value: "never"}]
                        textRole: "text"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.menuBarAutoHide)
                        Accessible.name: menuBarAutoHideLabel.text
                        Accessible.description: qsTr("Move the pointer to the top edge or press Super+F2 to show the hidden menu bar.")
                        Accessible.onPressAction: popup.open()
                        onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                        onActivated: index => {
                            if (!theme.chooseMenuBarAutoHide(valueAt(index)))
                                currentIndex = Qt.binding(() => savedIndex(theme.menuBarAutoHide))
                        }
                        Connections {
                            target: menuBarAutoHideChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                }
                GridLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    columns: width >= titleBarDoubleClickLabel.implicitWidth + titleBarDoubleClickChoice.implicitWidth + columnSpacing ? 2 : 1
                    columnSpacing: theme.tokens.space.md
                    Label {
                        id: titleBarDoubleClickLabel
                        Layout.fillWidth: true
                        text: qsTr("Double-click title bar")
                    }
                    PreferenceChoice {
                        id: titleBarDoubleClickChoice
                        model: [{text: qsTr("Fill work area"), value: "fill"},
                                {text: qsTr("Minimize"), value: "minimize"},
                                {text: qsTr("No action"), value: "none"}]
                        textRole: "text"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.titleBarDoubleClick)
                        Accessible.name: titleBarDoubleClickLabel.text
                        Accessible.onPressAction: popup.open()
                        onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                        onActivated: index => {
                            if (!theme.chooseTitleBarDoubleClick(valueAt(index)))
                                currentIndex = Qt.binding(() => savedIndex(theme.titleBarDoubleClick))
                        }
                        Connections {
                            target: titleBarDoubleClickChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                }
                PreferenceGroup {
                    PreferenceToggle {
                        id: tileByDraggingCheck
                        text: qsTr("Drag to side edges to tile")
                        Accessible.description: qsTr("Drag to a side for a half tile, or a corner for a quarter tile.")
                        checked: theme.tileByDragging
                        onClicked: theme.chooseTileByDragging(!theme.tileByDragging)
                    }
                    PreferenceToggle {
                        id: fillByDraggingCheck
                        text: qsTr("Drag to top edge to fill")
                        Accessible.description: qsTr("Drag a window to the top edge to fill the display’s work area.")
                        checked: theme.fillByDragging
                        onClicked: theme.chooseFillByDragging(!theme.fillByDragging)
                    }
                    PreferenceToggle {
                        id: tileWithAltCheck
                        text: qsTr("Hold Alt while dragging to tile")
                        Accessible.description: qsTr("Hold the left Alt key to preview half and quarter tiles near an edge.")
                        checked: theme.tileWithAlt
                        onClicked: theme.chooseTileWithAlt(!theme.tileWithAlt)
                    }
                    PreferenceToggle {
                        id: tileMarginsCheck
                        text: qsTr("Tiled window margins")
                        Accessible.description: qsTr("Leave space around tiled windows when their size limits allow it.")
                        checked: theme.tileMargins
                        onClicked: theme.chooseTileMargins(!theme.tileMargins)
                    }
                    PreferenceToggle {
                        id: translucentMenuBarCheck
                        text: qsTr("Translucent menu bar")
                        Accessible.description: qsTr("Show a blurred background through the menu bar. Increase contrast uses a solid background.")
                        checked: theme.translucentMenuBar
                        onClicked: theme.chooseTranslucentMenuBar(!theme.translucentMenuBar)
                    }
                    PreferenceToggle {
                        id: translucentDockCheck
                        text: qsTr("Translucent Dock")
                        Accessible.description: qsTr("Show a blurred background through the Dock. Increase contrast uses a solid background.")
                        checked: theme.translucentDock
                        onClicked: theme.chooseTranslucentDock(!theme.translucentDock)
                    }
                    PreferenceToggle {
                        id: dockAutoHideCheck
                        text: qsTr("Automatically hide the Dock")
                        Accessible.description: qsTr("Toggle with Super+Alt+D. Move the pointer to the center of the Dock's screen edge or press Super+F6 to show it.")
                        rightPadding: dockToggleHint.visible ? 156 : 58
                        Luma.ShortcutLabel {
                            id: dockToggleHint
                            visible: dockAutoHideCheck.width >= 360
                            shortcut: "Super+Alt+D"
                            expandOnHover: true
                            color: theme.tokens.colors.muted
                            anchors.verticalCenter: parent.verticalCenter
                            anchors.right: parent.right
                            anchors.rightMargin: 58
                        }
                        checked: theme.dockAutoHide
                        onClicked: theme.chooseDockAutoHide(!theme.dockAutoHide)
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    spacing: theme.tokens.space.md
                    Label { Layout.fillWidth: true; text: qsTr("Dock size") }
                    PreferenceChoice {
                        id: dockSizeChoice
                        model: [{text: qsTr("Small"), value: "small"}, {text: qsTr("Medium"), value: "medium"},
                                {text: qsTr("Large"), value: "large"}]
                        textRole: "text"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.dockSize)
                        Accessible.name: qsTr("Dock size")
                        Accessible.onPressAction: popup.open()
                        onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                        onActivated: index => {
                            if (!theme.chooseDockSize(valueAt(index)))
                                currentIndex = Qt.binding(() => savedIndex(theme.dockSize))
                        }
                        Connections {
                            target: dockSizeChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    spacing: theme.tokens.space.md
                    Label { Layout.fillWidth: true; text: qsTr("Dock position") }
                    PreferenceChoice {
                        id: dockPositionChoice
                        model: [{text: qsTr("Left"), value: "left"}, {text: qsTr("Bottom"), value: "bottom"},
                                {text: qsTr("Right"), value: "right"}]
                        textRole: "text"
                        valueRole: "value"
                        currentIndex: savedIndex(theme.dockPosition)
                        Accessible.name: qsTr("Dock position")
                        Accessible.onPressAction: popup.open()
                        onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                        onActivated: index => {
                            if (!theme.chooseDockPosition(valueAt(index)))
                                currentIndex = Qt.binding(() => savedIndex(theme.dockPosition))
                        }
                        Connections {
                            target: dockPositionChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                }
                PreferenceGroup {
                    PreferenceToggle {
                        id: dockMagnificationCheck
                        text: qsTr("Magnify Dock icons")
                        Accessible.description: qsTr("Enlarge each application icon when the pointer rests over its Dock button.")
                        checked: theme.dockMagnification
                        onClicked: theme.chooseDockMagnification(!theme.dockMagnification)
                    }
                    PreferenceToggle {
                        id: dockSeparateMinimizedCheck
                        text: qsTr("Show minimized windows separately")
                        Accessible.description: qsTr("Restore each minimized window from its own Dock item.")
                        checked: theme.dockSeparateMinimized
                        onClicked: theme.chooseDockSeparateMinimized(!theme.dockSeparateMinimized)
                    }
                    PreferenceToggle {
                        id: dockRecentAppsCheck
                        text: qsTr("Show recently closed apps in the Dock")
                        Accessible.description: qsTr("Keep up to three recently closed apps from this session available to reopen.")
                        checked: theme.dockRecentApps
                        onClicked: theme.chooseDockRecentApps(!theme.dockRecentApps)
                    }
                    PreferenceToggle {
                        id: dockIndicatorsCheck
                        text: qsTr("Show indicators for open applications")
                        Accessible.description: qsTr("Show a dot beside each open app in the Dock.")
                        checked: theme.dockIndicators
                        onClicked: theme.chooseDockIndicators(!theme.dockIndicators)
                    }
                }
                Label {
                    Layout.leftMargin: theme.tokens.space.page
                    text: qsTr("Hot Corners")
                    font.bold: true
                    Accessible.role: Accessible.Heading
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.muted
                    text: qsTr("Pause at a screen corner to run its action. Hold the selected key before entering the corner.")
                }
                PreferenceGroup {
                    id: hotCornerGroup
                    Repeater {
                        id: hotCornerRepeater
                        model: [{key: "top_left", name: qsTr("Top left")},
                                {key: "top_right", name: qsTr("Top right")},
                                {key: "bottom_left", name: qsTr("Bottom left")},
                                {key: "bottom_right", name: qsTr("Bottom right")}]
                        delegate: GridLayout {
                            id: cornerRow
                            required property var modelData
                            property alias actionControl: cornerActionChoice
                            property alias modifierControl: cornerModifierChoice
                            readonly property var binding: theme.hotCorners[modelData.key]
                            Layout.fillWidth: true
                            Layout.leftMargin: 14
                            Layout.rightMargin: 14
                            Layout.topMargin: 8
                            Layout.bottomMargin: 8
                            columns: width >= 440 ? 3 : 1
                            columnSpacing: theme.tokens.space.md
                            Label {
                                text: cornerRow.modelData.name
                                Layout.preferredWidth: 90
                                Layout.fillWidth: cornerRow.columns === 1
                                wrapMode: Text.WordWrap
                            }
                            PreferenceChoice {
                                id: cornerActionChoice
                                Layout.preferredWidth: 190
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                model: [{text: qsTr("Off"), value: "off"},
                                        {text: qsTr("Show Desktop"), value: "show_desktop"},
                                        {text: qsTr("Window Overview"), value: "window_overview"},
                                        {text: qsTr("Application Overview"), value: "application_overview"}]
                                textRole: "text"
                                valueRole: "value"
                                currentIndex: savedIndex(cornerRow.binding.action)
                                Accessible.name: qsTr("%1 corner action").arg(cornerRow.modelData.name)
                                Accessible.onPressAction: popup.open()
                                onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                                onActivated: index => {
                                    if (!theme.chooseHotCornerAction(cornerRow.modelData.key, valueAt(index)))
                                        currentIndex = Qt.binding(() => savedIndex(cornerRow.binding.action))
                                }
                                Connections {
                                    target: cornerActionChoice.popup
                                    function onOpened() { window.record() }
                                    function onClosed() { window.record() }
                                }
                            }
                            PreferenceChoice {
                                id: cornerModifierChoice
                                Layout.preferredWidth: 140
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                enabled: cornerRow.binding.action !== "off"
                                model: [{text: qsTr("No modifier"), value: "none"},
                                        {text: qsTr("Hold Super"), value: "super"},
                                        {text: qsTr("Hold Ctrl"), value: "control"},
                                        {text: qsTr("Hold Shift"), value: "shift"},
                                        {text: qsTr("Hold Alt"), value: "alt"}]
                                textRole: "text"
                                valueRole: "value"
                                currentIndex: savedIndex(cornerRow.binding.modifier)
                                Accessible.name: qsTr("%1 corner modifier").arg(cornerRow.modelData.name)
                                Accessible.onPressAction: popup.open()
                                onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                                onActivated: index => {
                                    if (!theme.chooseHotCornerModifier(cornerRow.modelData.key, valueAt(index)))
                                        currentIndex = Qt.binding(() => savedIndex(cornerRow.binding.modifier))
                                }
                                Connections {
                                    target: cornerModifierChoice.popup
                                    function onOpened() { window.record() }
                                    function onClosed() { window.record() }
                                }
                            }
                        }
                    }
                }
                PreferenceGroup {
                    PreferenceToggle {
                        id: translucentPopupsCheck
                        text: qsTr("Translucent desktop menus")
                        Accessible.description: qsTr("Show blurred backgrounds in desktop menus and panels. Increase contrast uses solid backgrounds.")
                        checked: theme.translucentPopups
                        onClicked: theme.chooseTranslucentPopups(!theme.translucentPopups)
                    }
                    PreferenceToggle {
                        id: applicationBlurCheck
                        text: qsTr("Application background blur")
                        Accessible.description: qsTr("Allow supported Wayland apps to blur the background through their translucent regions. Increase contrast turns this off.")
                        checked: theme.applicationBlur
                        onClicked: theme.chooseApplicationBlur(!theme.applicationBlur)
                    }
                }
            }
        }
        ScrollView {
            id: page
            PageScroll { view: page.contentItem }
            visible: !finder.searching && window.section === "displays"
            Layout.row: 1; Layout.column: 1
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                width: page.availableWidth
                spacing: window.compactWidth ? theme.tokens.space.md : theme.tokens.space.control
                Item { Layout.preferredHeight: 4 }
                Label {
                    visible: window.compactNavigation
                    text: qsTr("Displays")
                    Accessible.role: Accessible.Heading
                    font.pixelSize: theme.tokens.font.page
                    font.bold: true
                    Layout.leftMargin: theme.tokens.space.page
                }
                Rectangle {
                    visible: !window.displayState.multiple_outputs
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    implicitHeight: displaySummary.implicitHeight + (window.compactWidth ? 24 : 36)
                    radius: 11
                    color: theme.tokens.colors.surface
                    border.color: theme.highContrast ? theme.tokens.colors.text : Qt.alpha(theme.tokens.colors.text, 0.10)
                    Row {
                        id: displaySummary
                        anchors.centerIn: parent
                        spacing: theme.tokens.space.page
                        Item {
                            id: monitor
                            visible: !window.compactWidth && parent.parent.width >= 364
                            anchors.verticalCenter: parent.verticalCenter
                            width: bezel.width
                            height: bezel.height + 15
                            readonly property var desktop: visible && wallpapers.displays.length === 1
                                ? wallpapers.get(wallpapers.displays[0].name) : null
                            readonly property real ratio: window.displayState.ready
                                ? window.displayState.output.width / Math.max(1, window.displayState.output.height) : 1.6
                            Rectangle {
                                anchors.horizontalCenter: parent.horizontalCenter
                                anchors.top: bezel.bottom
                                width: Math.min(24, bezel.width * 0.30)
                                height: 13
                                gradient: Gradient {
                                    GradientStop { position: 0; color: "#767c87" }
                                    GradientStop { position: 0.35; color: "#b1b7bf" }
                                    GradientStop { position: 1; color: "#e2e6eb" }
                                }
                            }
                            Rectangle {
                                anchors.horizontalCenter: parent.horizontalCenter
                                anchors.bottom: parent.bottom
                                width: Math.min(48, bezel.width * 0.55)
                                height: 3
                                radius: 1.5
                                gradient: Gradient {
                                    GradientStop { position: 0; color: "#e4e7ed" }
                                    GradientStop { position: 1; color: "#777b85" }
                                }
                            }
                            Rectangle {
                                id: bezel
                                width: Math.round(Math.min(140, 76 * monitor.ratio)) + 8
                                height: Math.round(Math.min(76, 140 / monitor.ratio)) + 8
                                radius: 7
                                color: "#141619"
                                border.color: theme.highContrast ? theme.tokens.colors.text
                                    : theme.scheme === "dark" ? "#858790" : "#54565c"
                                Rectangle {
                                    anchors.fill: parent
                                    anchors.margins: 4
                                    color: displayImage.backdrop
                                    Luma.WallpaperImage {
                                        id: displayImage
                                        anchors.fill: parent
                                        customSource: monitor.desktop ? monitor.desktop.source : ""
                                        placement: monitor.desktop ? monitor.desktop.imageFit : "fill"
                                        loadImage: !!monitor.desktop
                                        asynchronous: true
                                        sourceSize.width: 320
                                        Accessible.ignored: true
                                    }
                                    Rectangle {
                                        anchors.fill: parent
                                        anchors.margins: -2
                                        radius: 5
                                        color: "transparent"
                                        border.width: 2
                                        border.color: bezel.color
                                    }
                                }
                            }
                        }
                        Column {
                            anchors.verticalCenter: parent.verticalCenter
                            width: Math.min(Math.max(resolution.implicitWidth, pixels.implicitWidth, encoding.implicitWidth), displaySummary.parent.width - 28
                                - (monitor.visible ? monitor.width + displaySummary.spacing : 0))
                            spacing: theme.tokens.space.sm
                            Label {
                                id: resolution
                                width: parent.width
                                text: window.displayState.ready ? window.displayState.output.width + " × " + window.displayState.output.height + " · "
                                    + Math.round(window.displayState.output.scale * 100) + "%" : qsTr("Connecting…")
                                font.pixelSize: theme.tokens.font.subtitle
                                font.weight: Font.DemiBold
                                wrapMode: Text.WordWrap
                            }
                            Label {
                                id: pixels
                                width: parent.width
                                text: window.displayState.ready ? qsTr("%1 × %2 rendered pixels").arg(window.displayState.output.physical_width).arg(window.displayState.output.physical_height) : ""
                                color: theme.tokens.colors.muted
                                font.pixelSize: theme.tokens.font.small
                                wrapMode: Text.WordWrap
                            }
                            Label {
                                id: encoding
                                width: parent.width
                                text: window.outputEncoding(window.displayState.output)
                                visible: !window.displayState.multiple_outputs && text.length > 0
                                color: theme.tokens.colors.muted
                                font.pixelSize: theme.tokens.font.small
                                wrapMode: Text.WordWrap
                            }
                        }
                    }
                }
                DisplayArrangement {
                    id: outputArrangement
                    appearance: theme
                    outputs: window.displayState.ready && window.displayState.multiple_outputs
                        ? window.displayState.outputs : []
                    canNavigate: window.displayState.can_edit_virtual_primary
                    visible: outputs.length > 1
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    implicitHeight: window.compactWidth ? 64 : 96
                    onRevealScale: primary => {
                        const control = primary ? virtualPrimaryScale : virtualScaleChoice
                        control.forceActiveFocus(Qt.TabFocusReason)
                        window.revealControl(control)
                    }
                }
                Repeater {
                    id: outputSummary
                    model: window.displayState.multiple_outputs ? window.displayState.outputs : []
                    delegate: Label {
                        required property var modelData
                        Layout.fillWidth: true
                        Layout.leftMargin: theme.tokens.space.page
                        Layout.rightMargin: theme.tokens.space.page
                        text: (modelData.primary ? qsTr("Primary display") : qsTr("Secondary display"))
                            + "   " + modelData.width + " × " + modelData.height
                            + " · " + Math.round(modelData.scale * 100) + "%"
                            + (modelData.rotation ? " · " + modelData.rotation + "°" : "")
                            + (modelData.color_encoding ? " · " + window.outputEncoding(modelData) : "")
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                    }
                }
                PreferenceGroup {
                    id: displayControls
                    visible: !window.displayState.remote && !window.displayState.multiple_outputs
                        && !window.displayState.virtual_secondary_available
                    GridLayout {
                        columns: 2
                        Layout.fillWidth: true
                        Layout.leftMargin: 14
                        Layout.rightMargin: 14
                        Layout.topMargin: 8
                        Layout.bottomMargin: 8
                        columnSpacing: theme.tokens.space.md
                        rowSpacing: 8
                        Label { Layout.fillWidth: true; wrapMode: Text.WordWrap; text: qsTr("Desktop width") }
                        DisplayDimension {
                            id: desktopWidth
                            Layout.preferredWidth: 130
                            axis: "width"
                            minimum: 640
                            Accessible.name: qsTr("Desktop width")
                        }
                        DisplayDivider {}
                        Label { Layout.fillWidth: true; wrapMode: Text.WordWrap; text: qsTr("Desktop height") }
                        DisplayDimension {
                            id: desktopHeight
                            Layout.preferredWidth: 130
                            axis: "height"
                            minimum: 480
                            Accessible.name: qsTr("Desktop height")
                        }
                        DisplayDivider {}
                        Label { Layout.fillWidth: true; wrapMode: Text.WordWrap; text: qsTr("Scale") }
                        PreferenceChoice {
                            id: scaleChoice
                            onHighlightedIndexChanged: if (popup.visible) Qt.callLater(window.record)
                            Connections {
                                target: scaleChoice.popup
                                function onOpened() { Qt.callLater(window.record) }
                                function onClosed() { Qt.callLater(window.record) }
                            }
                            Layout.preferredWidth: 130
                            model: window.displayState.supported_scales.map(value => Math.round(value*100) + "%")
                            currentIndex: window.displayState.supported_scales.indexOf(window.displayState.draft.scale)
                            enabled: window.displayState.can_edit
                            Accessible.name: qsTr("Display scale")
                            Accessible.onPressAction: if (enabled) popup.open()
                            onActivated: displays.edit(window.displayState.draft.width, window.displayState.draft.height, window.displayState.supported_scales[index])
                        }
                    }
                }
                RowLayout {
                    visible: window.displayState.virtual_secondary_available
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    Label { text: qsTr("Primary display scale"); Layout.fillWidth: window.compactWidth; wrapMode: Text.WordWrap }
                    PreferenceChoice {
                        id: virtualPrimaryScale
                        Layout.fillWidth: !window.compactWidth
                        Layout.preferredWidth: window.compactWidth ? 96 : implicitWidth
                        model: window.displayState.supported_scales.map(value => Math.round(value * 100) + "%")
                        currentIndex: window.displayState.supported_scales.indexOf(window.displayState.draft.primary_scale)
                        enabled: window.displayState.can_edit_virtual_primary
                        Accessible.name: qsTr("Primary display scale")
                        Accessible.onPressAction: if (enabled) popup.open()
                        onActivated: displays.edit_virtual_primary(window.displayState.supported_scales[index])
                    }
                }
                Button {
                    id: secondaryToggle
                    visible: window.displayState.virtual_secondary_available
                    enabled: window.displayState.can_toggle_secondary
                    Layout.leftMargin: theme.tokens.space.page
                    text: window.displayState.virtual_secondary_connected
                        ? qsTr("Disconnect Secondary Display") : qsTr("Connect Secondary Display")
                    onClicked: displays.toggle_secondary()
                }
                RowLayout {
                    visible: window.displayState.virtual_scale_supported
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    Label { text: qsTr("Secondary display scale"); Layout.fillWidth: window.compactWidth; wrapMode: Text.WordWrap }
                    PreferenceChoice {
                        id: virtualScaleChoice
                        Layout.fillWidth: !window.compactWidth
                        Layout.preferredWidth: window.compactWidth ? 96 : implicitWidth
                        model: window.displayState.supported_scales.map(value => Math.round(value * 100) + "%")
                        currentIndex: window.displayState.supported_scales.indexOf(window.displayState.draft.scale)
                        enabled: window.displayState.can_edit_virtual_scale
                        Accessible.name: qsTr("Secondary display scale")
                        Accessible.onPressAction: if (enabled) popup.open()
                        onActivated: displays.edit_virtual_scale(window.displayState.supported_scales[index])
                    }
                }
                RowLayout {
                    visible: window.displayState.virtual_scale_supported
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page
                    Layout.rightMargin: theme.tokens.space.page
                    Label { text: qsTr("Secondary display rotation"); Layout.fillWidth: window.compactWidth; wrapMode: Text.WordWrap }
                    PreferenceChoice {
                        id: rotationChoice
                        Layout.fillWidth: !window.compactWidth
                        Layout.preferredWidth: window.compactWidth ? 96 : implicitWidth
                        model: window.displayState.supported_rotations.map(value => value + "°")
                        currentIndex: window.displayState.supported_rotations.indexOf(window.displayState.draft.rotation)
                        enabled: window.displayState.can_edit_virtual_scale
                        Accessible.name: qsTr("Secondary display rotation")
                        Accessible.onPressAction: if (enabled) popup.open()
                        onActivated: displays.edit_virtual_rotation(window.displayState.supported_rotations[index])
                    }
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    font.pixelSize: theme.tokens.font.small
                    color: theme.tokens.colors.muted
                    visible: displayControls.visible
                    text: qsTr("Larger scale makes text and controls easier to read. Changes apply to this desktop session.")
                }
                Label {
                    id: displayStatus
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    text: window.displayState.remote && !window.displayState.error && window.displayState.ready
                        ? qsTr("To resize, choose “Desktop %1×%2” or “Desktop size” under display options in your browser’s top toolbar. Fit only scales the preview.")
                            .arg(window.displayState.output.width).arg(window.displayState.output.height)
                        : qsTr(window.displayState.message)
                    color: window.displayState.error ? theme.tokens.colors.error : theme.tokens.colors.muted
                    Accessible.role: Accessible.AlertMessage
                }
                RowLayout {
                    visible: !window.displayState.remote && (window.displayState.busy ||
                        window.displayState.virtual_secondary_available || !window.displayState.multiple_outputs)
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    Item { Layout.fillWidth: true }
                    Luma.ActivityIndicator {
                        busy: window.displayState.busy
                        reduceMotion: theme.reduceMotion
                        implicitWidth: 28
                        implicitHeight: 28
                    }
                    PreferenceButton {
                        id: resetButton
                        text: qsTr("Reset")
                        enabled: window.displayState.can_reset
                        onClicked: displays.reset()
                    }
                    PreferenceButton {
                        id: applyButton
                        text: qsTr("Apply")
                        highlighted: true
                        enabled: window.displayState.can_apply
                        onClicked: displays.apply()
                    }
                }
                Item { Layout.preferredHeight: 8 }
            }
        }
    }
}
