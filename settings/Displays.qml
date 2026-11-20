import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../ui/Luma" as Luma

ApplicationWindow {
    id: window
    palette: Luma.ControlPalette { appearance: theme }
    title: "System Settings"
    visible: true
    width: 740
    height: 600
    minimumWidth: 580
    minimumHeight: 300
    color: "transparent"
    background: Luma.WindowBackdrop { targetWindow: window; appearance: theme }
    property string section: "displays"
    property bool allowClose: false
    onClosing: close => { if (!allowClose && !preferences.requestClose()) close.accepted = false }
    Connections { target: preferences; function onCloseReady() { window.allowClose = true; window.close() } }
    function activePage() {
        switch (section) {
        case "appearance": return appearancePage
        case "applications": return defaultApplicationsPage
        case "recovery": return recoveryPage
        case "wallpaper": return wallpaperPage
        case "search": return searchPage
        case "widgets": return widgetsPage
        case "usage": return usagePage
        default: return page
        }
    }
    readonly property var displayState: displays.model
    function outputEncoding(output) {
        if (!output || output.color_encoding !== "srgb") return ""
        const refresh = output.refresh_millihz ? " · " + (output.refresh_millihz / 1000) + " Hz virtual mode" : ""
        return "SDR sRGB" + refresh
    }
    function chooseAppearance(mode, control) {
        control.forceActiveFocus(Qt.TabFocusReason)
        if (theme.mode !== mode || theme.error.length > 0) theme.choose(mode)
    }
    function fitToOutput() {
        if (!displayState.ready || visibility !== Window.Windowed) return
        const area = displayState.output.work_area
        if (!area) return
        // Floating windows are not globally resized by an output change.
        // Keep this application's controls reachable on a smaller desktop.
        width = Math.min(width, Math.max(minimumWidth, area.width))
        height = Math.min(height, Math.max(minimumHeight, area.height))
    }
    Connections {
        target: displays
        function onChanged() { window.fitToOutput() }
    }
    function box(item) {
        const p = item.mapToItem(window.contentItem, 0, 0)
        let focused = window.activeFocusItem
        while (focused && focused !== item) focused = focused.parent
        return {x: p.x + window.contentItem.x, y: p.y + window.contentItem.y,
            width: item.width, height: item.height,
            enabled: item.enabled, focused: focused === item, active_focus_on_tab: item.activeFocusOnTab, focus_policy: item.focusPolicy || 0}
    }
    function revealControl(control) {
        const flick = activePage().contentItem
        if (!control || !flick || !flick.contentItem) return
        const point = control.mapToItem(flick.contentItem, 0, 0)
        let top = flick.contentY
        if (point.y < top + 8) top = point.y - 8
        else if (point.y + control.height > top + flick.height - 8)
            top = point.y + control.height + 8 - flick.height
        top = Math.max(flick.originY, Math.min(top,
            flick.originY + Math.max(0, flick.contentHeight - flick.height)))
        if (Math.abs(top - flick.contentY) > 0.5) {
            flick.cancelFlick()
            flick.contentY = top
        }
    }
    function revealFocusedControl() {
        if (section === "recovery") return
        const controls = section === "appearance"
            ? [lightAppearance, darkAppearance, autoAppearance, lightStart, darkStart, saveSchedule, resetSchedule,
               accentChoice, contrastCheck, reduceMotionCheck,
               translucentMenuBarCheck, translucentDockCheck, translucentPopupsCheck, applicationBlurCheck]
            : (section === "applications" ? defaultApplicationsPage.focusControls
                : section === "wallpaper" ? wallpaperPage.focusControls
                : section === "search" ? searchPage.focusControls
                : section === "widgets" ? widgetsPage.focusControls()
                : section === "usage" ? usagePage.focusControls
                : [desktopWidth, desktopHeight, scaleChoice, secondaryToggle, virtualScaleChoice, rotationChoice, resetButton, applyButton])
        const control = controls.find(candidate => {
            let item = window.activeFocusItem
            while (item && item !== candidate) item = item.parent
            return item === candidate
        })
        revealControl(control)
    }
    onActiveFocusItemChanged: { record(); Qt.callLater(revealFocusedControl) }
    onHeightChanged: Qt.callLater(revealFocusedControl)
    function record() {
        const outputLines = []
        for (let i = 0; i < outputSummary.count; ++i) {
            const label = outputSummary.itemAt(i)
            if (label && label.visible) outputLines.push(label.text)
        }
        displays.recordUi({width: box(desktopWidth), height: box(desktopHeight),
            scale: box(scaleChoice), apply: box(applyButton), reset: box(resetButton),
            virtual_scale: box(virtualScaleChoice), virtual_scale_popup: virtualScaleChoice.popup.visible,
            rotation: box(rotationChoice), rotation_popup: rotationChoice.popup.visible,
            secondary_toggle: box(secondaryToggle),
            close: box(chrome.closeButton), chrome:chrome.diagnostics(), resizeFrame:chrome.resizeFrame.diagnostics(), appearance: box(appearanceNavigation), light: box(lightAppearance), dark: box(darkAppearance), section: section, scheme: theme.scheme, viewport: box(activePage()), applications: box(applicationsNavigation), defaults: defaultApplicationsPage.diagnostics(), window_height: window.height,
            scrolling: activePage().contentItem.moving, content_y: activePage().contentItem.contentY,
            reduce_motion: theme.reduceMotion, theme_error: theme.error, motion_control: box(reduceMotionCheck),
            high_contrast: theme.highContrast, contrast_control: box(contrastCheck),
            translucent_menu_bar: theme.translucentMenuBar, material_control: box(translucentMenuBarCheck),
            translucent_dock: theme.translucentDock, dock_material_control: box(translucentDockCheck),
            translucent_popups: theme.translucentPopups, popup_material_control: box(translucentPopupsCheck),
            application_blur: theme.applicationBlur, application_blur_control: box(applicationBlurCheck),
            mode: theme.mode, automatic: box(autoAppearance), light_start: box(lightStart), dark_start: box(darkStart),
            save_schedule: box(saveSchedule), reset_schedule: box(resetSchedule),
            schedule_draft: {light: lightStart.text, dark: darkStart.text, dirty: scheduleEditor.dirty},
            accent: theme.accent, accent_choice: box(accentChoice), accent_displayed: accentChoice.currentValue,
            accent_popup: accentChoice.popup.visible,
            native_focused: displays.windowFocused(window),
            recovery_navigation: box(recoveryNavigation), recovery: recoveryPage.diagnostics(),
            wallpaper_navigation: box(wallpaperNavigation), wallpaper: wallpaperPage.diagnostics(),
            search_navigation: box(searchNavigation), search: searchPage.diagnostics(),
            widgets_navigation: box(widgetsNavigation), widgets: widgetsPage.diagnostics(),
            usage_navigation: box(usageNavigation), usage: usagePage.diagnostics(),
            display_output_lines: outputLines,
            focus_item: window.activeFocusItem ? window.activeFocusItem.toString() : ""})
    }
    onFrameSwapped: { defaultApplicationsPage.finishResultReveal(); record() }
    header: Luma.WindowTitleBar { id: chrome; targetWindow: window; appearance: theme }
    RowLayout {
        anchors.fill: parent
        spacing: theme.tokens.space.none
        Rectangle {
            Layout.fillHeight: true
            Layout.preferredWidth: 160
            color: theme.tokens.colors.sidebar
            ColumnLayout {
                anchors { fill: parent; margins: theme.tokens.space.section }
                spacing: height < (300 + (widgetSettings.available ? 75 : 0) + (usageTime.available ? 45 : 0))
                    ? theme.tokens.space.xs : theme.tokens.space.xl
                Label { text: "System Settings"; font.pixelSize: theme.tokens.font.label; font.bold: true }
                ToolButton {
                    id: displayNavigation
                    Layout.fillWidth: true
                    text: "Displays"
                    Accessible.name: "Displays"
                    onClicked: window.section = "displays"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "displays" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: displayNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: appearanceNavigation
                    Layout.fillWidth: true
                    text: "Appearance"
                    Accessible.name: "Appearance"
                    onClicked: window.section = "appearance"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "appearance" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: appearanceNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: applicationsNavigation
                    Layout.fillWidth: true
                    text: "Default Apps"
                    Accessible.name: "Default Applications"
                    onClicked: { window.section = "applications"; preferences.activate() }
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "applications" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: applicationsNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: recoveryNavigation
                    Layout.fillWidth: true
                    text: "Recovery"
                    Accessible.name: "Session Recovery"
                    onClicked: window.section = "recovery"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "recovery" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: recoveryNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: wallpaperNavigation
                    Layout.fillWidth: true
                    text: "Wallpaper"
                    Accessible.name: "Wallpaper"
                    onClicked: window.section = "wallpaper"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "wallpaper" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: wallpaperNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: searchNavigation
                    Layout.fillWidth: true
                    text: "Search"
                    Accessible.name: "Search"
                    onClicked: window.section = "search"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "search" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: searchNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: widgetsNavigation
                    Layout.fillWidth: true
                    visible: widgetSettings.available
                    text: "Widgets"
                    Accessible.name: "Desktop Widgets"
                    onClicked: window.section = "widgets"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "widgets" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: widgetsNavigation.visualFocus ? 2 : 0 }
                }
                ToolButton {
                    id: usageNavigation
                    Layout.fillWidth: true
                    visible: usageTime.available
                    text: "Usage Time"
                    onClicked: window.section = "usage"
                    background: Rectangle { radius: theme.tokens.radius.medium; color: window.section === "usage" ? theme.tokens.colors.selection : theme.tokens.colors.transparent; border.color: theme.tokens.colors.focus; border.width: usageNavigation.visualFocus ? 2 : 0 }
                }
                Item { Layout.fillHeight: true }
            }
        }
        DefaultApplications {
            id: defaultApplicationsPage
            settingsWindow: window
            visible: window.section === "applications"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        SessionRecovery {
            id: recoveryPage
            visible: window.section === "recovery"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Wallpaper {
            id: wallpaperPage
            settingsWindow: window
            visible: window.section === "wallpaper"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Search {
            id: searchPage
            settingsWindow: window
            visible: window.section === "search"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        Widgets {
            id: widgetsPage
            settingsWindow: window
            visible: window.section === "widgets"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        UsageTime {
            id: usagePage
            settingsWindow: window
            visible: window.section === "usage"
            Layout.fillWidth: true
            Layout.fillHeight: true
        }
        ScrollView {
            id: appearancePage
            visible: window.section === "appearance"
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                width: appearancePage.availableWidth
                spacing: theme.tokens.space.panel
                Item { Layout.preferredHeight: theme.tokens.space.xs }
                Label { text: "Appearance"; font.pixelSize: theme.tokens.font.page; font.bold: true; Layout.leftMargin: theme.tokens.space.page }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    text: "Choose the colors for your desktop."
                    color: theme.tokens.colors.muted
                }
                Pane {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    padding: theme.tokens.space.section
                    background: Rectangle { radius: theme.tokens.radius.large; color: theme.tokens.colors.surface; border.color: theme.tokens.colors.border }
                    RowLayout {
                        anchors.fill: parent
                        spacing: theme.tokens.space.panel
                        RadioButton {
                            id: lightAppearance
                            Keys.onRightPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onDownPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onLeftPressed: window.chooseAppearance("light", lightAppearance)
                            Keys.onUpPressed: window.chooseAppearance("light", lightAppearance)
                            text: "Light"
                            Accessible.name: "Light appearance"
                            checked: theme.mode === "light"
                            onClicked: window.chooseAppearance("light", lightAppearance)
                        }
                        RadioButton {
                            id: darkAppearance
                            Keys.onRightPressed: window.chooseAppearance("auto", autoAppearance)
                            Keys.onDownPressed: window.chooseAppearance("auto", autoAppearance)
                            Keys.onLeftPressed: window.chooseAppearance("light", lightAppearance)
                            Keys.onUpPressed: window.chooseAppearance("light", lightAppearance)
                            text: "Dark"
                            Accessible.name: "Dark appearance"
                            checked: theme.mode === "dark"
                            onClicked: window.chooseAppearance("dark", darkAppearance)
                        }
                        RadioButton {
                            id: autoAppearance
                            Keys.onLeftPressed: window.chooseAppearance("dark", darkAppearance)
                            Keys.onUpPressed: window.chooseAppearance("dark", darkAppearance)
                            text: "Auto"
                            Accessible.name: "Auto appearance"
                            Accessible.description: "Switch between Light and Dark at the scheduled local times."
                            checked: theme.mode === "auto"
                            onClicked: window.chooseAppearance("auto", autoAppearance)
                        }
                    }
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    text: "Applies to Luma’s Dock, menus, Notes, Files, System Settings, and file chooser."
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
                        text: "Use this computer’s local time in 24-hour HH:MM format."
                        color: theme.tokens.colors.muted
                    }
                    GridLayout {
                        columns: 2
                        columnSpacing: theme.tokens.space.section
                        rowSpacing: theme.tokens.space.md
                        Label { text: "Light starts" }
                        TextField {
                            id: lightStart
                            Accessible.name: "Light starts"
                            maximumLength: 5
                            placeholderText: "HH:MM"
                            selectByMouse: true
                        }
                        Label { text: "Dark starts" }
                        TextField {
                            id: darkStart
                            Accessible.name: "Dark starts"
                            maximumLength: 5
                            placeholderText: "HH:MM"
                            selectByMouse: true
                        }
                    }
                    RowLayout {
                        spacing: theme.tokens.space.md
                        Button {
                            id: saveSchedule
                            text: "Save schedule"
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
                            text: "Reset"
                            Accessible.name: "Reset schedule"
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
                    Label { text: "Accent color" }
                    Rectangle {
                        Layout.preferredWidth: theme.tokens.space.control
                        Layout.preferredHeight: width
                        radius: width / 2
                        color: theme.tokens.colors.accent
                    }
                    ComboBox {
                        id: accentChoice
                        Layout.preferredWidth: 142
                        model: theme.accentChoices
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: indexOfValue(theme.accent)
                        Accessible.name: "Accent color"
                        Accessible.onPressAction: popup.open()
                        onActivated: index => {
                            if (!theme.chooseAccent(valueAt(index))) {
                                currentIndex = Qt.binding(() => indexOfValue(theme.accent))
                                Qt.callLater(function() { window.revealControl(appearanceError) })
                            }
                        }
                        Connections {
                            target: accentChoice.popup
                            function onOpened() { window.record() }
                            function onClosed() { window.record() }
                        }
                    }
                    Item { Layout.fillWidth: true }
                }
                Label {
                    id: appearanceError
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    visible: theme.error.length > 0
                    text: theme.error
                    wrapMode: Text.WordWrap
                    color: theme.tokens.colors.error
                    Accessible.role: Accessible.AlertMessage
                }
                CheckBox {
                    id: contrastCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Increase contrast"
                    Accessible.description: "Increase contrast for Luma text, focus indicators, and controls."
                    checked: theme.highContrast
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseHighContrast(!theme.highContrast)
                }
                CheckBox {
                    id: reduceMotionCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Reduce motion"
                    Accessible.description: "Skip movement in the switcher and window button icons."
                    checked: theme.reduceMotion
                    // Keep the check mark tied to the saved setting on write failure.
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseReducedMotion(!theme.reduceMotion)
                }
                CheckBox {
                    id: translucentMenuBarCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Translucent menu bar"
                    Accessible.description: "Show a blurred background through the menu bar. Increase contrast uses a solid background."
                    checked: theme.translucentMenuBar
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseTranslucentMenuBar(!theme.translucentMenuBar)
                }
                CheckBox {
                    id: translucentDockCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Translucent Dock"
                    Accessible.description: "Show a blurred background through the Dock. Increase contrast uses a solid background."
                    checked: theme.translucentDock
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseTranslucentDock(!theme.translucentDock)
                }
                CheckBox {
                    id: translucentPopupsCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Translucent desktop menus"
                    Accessible.description: "Show blurred backgrounds in desktop menus and panels. Increase contrast uses solid backgrounds."
                    checked: theme.translucentPopups
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseTranslucentPopups(!theme.translucentPopups)
                }
                CheckBox {
                    id: applicationBlurCheck
                    Layout.leftMargin: theme.tokens.space.page
                    text: "Application background blur"
                    Accessible.description: "Allow supported Wayland apps to blur the background through their translucent regions. Increase contrast turns this off."
                    checked: theme.applicationBlur
                    nextCheckState: function() { return checkState }
                    onClicked: theme.chooseApplicationBlur(!theme.applicationBlur)
                }
            }
        }
        ScrollView {
            id: page
            visible: window.section === "displays"
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                width: page.availableWidth
                spacing: theme.tokens.space.panel
                Item { Layout.preferredHeight: 4 }
                Label { text: "Displays"; font.pixelSize: theme.tokens.font.page; font.bold: true; Layout.leftMargin: theme.tokens.space.page }
                Rectangle {
                    visible: !window.displayState.multiple_outputs
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    implicitHeight: 148
                    radius: theme.tokens.radius.large
                    color: theme.tokens.colors.surface
                    border.color: theme.tokens.colors.border
                    Column {
                        anchors.centerIn: parent
                        spacing: theme.tokens.space.md
                        Rectangle {
                            width: 114; height: 72; radius: theme.tokens.radius.small
                            color: theme.tokens.colors.illustration; border { width: 4; color: theme.tokens.colors.illustrationEdge }
                            anchors.horizontalCenter: parent.horizontalCenter
                            Rectangle {
                                width: 48; height: 4; radius: theme.tokens.radius.tiny; color: theme.tokens.colors.illustrationEdge
                                anchors { top: parent.bottom; topMargin: 5; horizontalCenter: parent.horizontalCenter }
                            }
                        }
                        Label {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: window.displayState.ready ? window.displayState.output.width + " × " + window.displayState.output.height + " · "
                                + Math.round(window.displayState.output.scale * 100) + "%" : "Connecting…"
                            font.pixelSize: theme.tokens.font.control
                        }
                        Label {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: window.displayState.ready ? window.displayState.output.physical_width + " × " + window.displayState.output.physical_height + " rendered pixels" : ""
                            color: theme.tokens.colors.muted; font.pixelSize: theme.tokens.font.small
                        }
                        Label {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: window.outputEncoding(window.displayState.output)
                            visible: !window.displayState.multiple_outputs && text.length > 0
                            color: theme.tokens.colors.muted
                            font.pixelSize: theme.tokens.font.small
                        }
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
                GridLayout {
                    visible: !window.displayState.multiple_outputs && !window.displayState.virtual_secondary_available
                    columns: 2
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    columnSpacing: theme.tokens.space.section; rowSpacing: theme.tokens.space.control
                    Label { text: "Desktop width" }
                    SpinBox {
                        id: desktopWidth
                        Layout.fillWidth: true
                        from: 640; to: Math.max(640, window.displayState.max_width); stepSize: 4; editable: true
                        value: window.displayState.draft.width
                        enabled: window.displayState.can_edit
                        Component.onCompleted: displays.watchEditor(contentItem)
                        Accessible.name: "Desktop width"
                        onValueChanged: {
                            if (value !== window.displayState.draft.width)
                                displays.edit(value, window.displayState.draft.height, window.displayState.draft.scale)
                        }
                    }
                    Label { text: "Desktop height" }
                    SpinBox {
                        id: desktopHeight
                        Layout.fillWidth: true
                        from: 480; to: Math.max(480, window.displayState.max_height); stepSize: 4; editable: true
                        value: window.displayState.draft.height
                        enabled: window.displayState.can_edit
                        Component.onCompleted: displays.watchEditor(contentItem)
                        Accessible.name: "Desktop height"
                        onValueChanged: {
                            if (value !== window.displayState.draft.height)
                                displays.edit(window.displayState.draft.width, value, window.displayState.draft.scale)
                        }
                    }
                    Label { text: "Scale" }
                    ComboBox {
                        id: scaleChoice
                        Layout.fillWidth: true
                        model: window.displayState.supported_scales.map(value => Math.round(value*100) + "%")
                        currentIndex: window.displayState.supported_scales.indexOf(window.displayState.draft.scale)
                        enabled: window.displayState.can_edit
                        Accessible.name: "Display scale"
                        Accessible.onPressAction: if (enabled) popup.open()
                        onActivated: displays.edit(window.displayState.draft.width, window.displayState.draft.height, window.displayState.supported_scales[index])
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
                    Label { text: qsTr("Secondary display scale") }
                    ComboBox {
                        id: virtualScaleChoice
                        Layout.fillWidth: true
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
                    Label { text: qsTr("Secondary display rotation") }
                    ComboBox {
                        id: rotationChoice
                        Layout.fillWidth: true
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
                    visible: !window.displayState.multiple_outputs && !window.displayState.virtual_secondary_available
                    text: "Larger scale makes text and controls easier to read. Changes apply to this desktop session."
                }
                Label {
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    wrapMode: Text.WordWrap
                    text: window.displayState.message
                    color: window.displayState.error ? theme.tokens.colors.error : theme.tokens.colors.muted
                    Accessible.role: Accessible.AlertMessage
                }
                RowLayout {
                    visible: window.displayState.busy || window.displayState.virtual_scale_supported
                        || (!window.displayState.multiple_outputs && !window.displayState.virtual_secondary_available)
                    Layout.fillWidth: true
                    Layout.leftMargin: theme.tokens.space.page; Layout.rightMargin: theme.tokens.space.page
                    Item { Layout.fillWidth: true }
                    BusyIndicator { running: window.displayState.busy; visible: running; implicitWidth: 28; implicitHeight: 28 }
                    Button {
                        id: resetButton
                        text: "Reset"
                        visible: !window.displayState.virtual_secondary_available || window.displayState.virtual_scale_supported
                        enabled: window.displayState.can_reset
                        onClicked: displays.reset()
                    }
                    Button {
                        id: applyButton
                        text: "Apply"
                        highlighted: true
                        visible: !window.displayState.virtual_secondary_available || window.displayState.virtual_scale_supported
                        enabled: window.displayState.can_apply
                        onClicked: displays.apply()
                    }
                }
                Item { Layout.preferredHeight: 8 }
            }
        }
    }
}
