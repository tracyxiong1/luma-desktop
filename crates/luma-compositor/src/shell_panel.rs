//! Classify a panel from the current title of a verified Shell window.
//! No identity or title survives a commit, remap or process replacement.
use smithay::{
    desktop::Window,
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};

use crate::Luma;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ShellPanel {
    Wallpaper,
    DesktopItems,
    MenuBar,
    Overview,
    SwitcherPreview,
    WorkRailStatus,
    Notification,
    ScreenSharing,
    ScreenKeyboard,
    OpenWith,
    DesktopOpenWith,
    SearchOpenWith,
    Dock,
}

impl ShellPanel {
    fn from_title(title: Option<&str>) -> Self {
        match title.unwrap_or_default() {
            "Luma Desktop Background" => Self::Wallpaper,
            t if t.starts_with("Luma Desktop Background: ") => Self::Wallpaper,
            "Luma Desktop Items" => Self::DesktopItems,
            "Luma Menu Bar" => Self::MenuBar,
            "Luma Overview" => Self::Overview,
            "Luma Switcher Preview" => Self::SwitcherPreview,
            "Luma Work Rail Status" => Self::WorkRailStatus,
            "Luma Notification" => Self::Notification,
            "Luma Screen Sharing" => Self::ScreenSharing,
            "Luma Screen Keyboard" => Self::ScreenKeyboard,
            "Luma Open With" => Self::OpenWith,
            "Luma Desktop Open With" => Self::DesktopOpenWith,
            "Luma Search Open With" => Self::SearchOpenWith,
            // The Dock is the remaining Shell toplevel, including before
            // its first title. Never classify an arbitrary app this way.
            _ => Self::Dock,
        }
    }

    pub(crate) fn background(self) -> bool {
        matches!(self, Self::Wallpaper | Self::DesktopItems)
    }

    pub(crate) fn content_dialog(self) -> bool {
        matches!(
            self,
            Self::OpenWith | Self::DesktopOpenWith | Self::SearchOpenWith
        )
    }

    pub(crate) fn role(self) -> &'static str {
        match self {
            Self::Wallpaper | Self::DesktopItems => "background",
            Self::MenuBar => "panel",
            _ => "shell",
        }
    }

    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Wallpaper => "wallpaper",
            Self::DesktopItems => "desktop_items",
            Self::MenuBar => "menu_bar",
            Self::Overview => "overview",
            Self::SwitcherPreview => "switcher_preview",
            Self::WorkRailStatus => "work_rail_status",
            Self::Notification => "notification",
            Self::ScreenSharing => "screen_sharing",
            Self::ScreenKeyboard => "screen_keyboard",
            Self::OpenWith | Self::DesktopOpenWith | Self::SearchOpenWith => "content_dialog",
            Self::Dock => "dock",
        }
    }
}

impl Luma {
    fn read_shell_title<T>(
        &self,
        window: &Window,
        read: impl FnOnce(Option<&str>) -> T,
    ) -> Option<T> {
        // The title is a layout hint, never proof of Shell identity.
        if !self.is_shell(window) {
            return None;
        }
        let top = window.toplevel()?;
        Some(with_states(top.wl_surface(), |states| {
            let data = states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .map(|data| data.lock().unwrap());
            read(data.as_ref().and_then(|attrs| attrs.title.as_deref()))
        }))
    }

    pub(crate) fn shell_panel(&self, window: &Window) -> Option<ShellPanel> {
        self.read_shell_title(window, ShellPanel::from_title)
    }

    pub(crate) fn shell_title_matches(&self, window: &Window, title: &str) -> bool {
        self.read_shell_title(window, |actual| actual == Some(title))
            .unwrap_or(false)
    }

    pub(crate) fn wallpaper_output(&self, window: &Window) -> Option<&smithay::output::Output> {
        self.read_shell_title(window, |title| {
            let title = title?;
            if title == "Luma Desktop Background" {
                return self.space.outputs().next();
            }
            let name = title.strip_prefix("Luma Desktop Background: ")?;
            self.space.outputs().find(|output| output.name() == name)
        })
        .flatten()
    }

    pub(crate) fn is_desktop_background(&self, window: &Window) -> bool {
        self.shell_panel(window).is_some_and(ShellPanel::background)
    }

    pub(crate) fn is_content_dialog(&self, window: &Window) -> bool {
        self.shell_panel(window)
            .is_some_and(ShellPanel::content_dialog)
    }

    pub(crate) fn content_dialog_on_desktop(&self, window: &Window) -> bool {
        matches!(
            self.shell_panel(window),
            Some(ShellPanel::DesktopOpenWith | ShellPanel::SearchOpenWith)
        )
    }

    pub(crate) fn is_menu_bar(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::MenuBar)
    }

    pub(crate) fn is_wallpaper(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::Wallpaper)
    }

    pub(crate) fn is_desktop_items(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::DesktopItems)
    }

    pub(crate) fn is_dock(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::Dock)
    }

    pub(crate) fn is_overview_status(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::Overview)
    }

    pub(crate) fn is_switcher_preview(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::SwitcherPreview)
    }

    pub(crate) fn is_work_rail_status(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::WorkRailStatus)
    }

    pub(crate) fn is_notification(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::Notification)
    }

    pub(crate) fn is_screencast_indicator(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::ScreenSharing)
    }

    pub(crate) fn is_screen_keyboard(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::ScreenKeyboard)
    }

    pub(crate) fn is_desktop_content_dialog(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::DesktopOpenWith)
    }

    pub(crate) fn is_search_content_dialog(&self, window: &Window) -> bool {
        self.shell_panel(window) == Some(ShellPanel::SearchOpenWith)
    }
}

#[cfg(test)]
mod tests {
    use super::ShellPanel::*;

    #[test]
    fn authenticated_panel_titles_keep_their_protocol_roles() {
        for (title, panel, role, name) in [
            (
                "Luma Desktop Background",
                Wallpaper,
                "background",
                "wallpaper",
            ),
            (
                "Luma Desktop Background: HEADLESS-2",
                Wallpaper,
                "background",
                "wallpaper",
            ),
            (
                "Luma Desktop Items",
                DesktopItems,
                "background",
                "desktop_items",
            ),
            ("Luma Menu Bar", MenuBar, "panel", "menu_bar"),
            ("Luma Overview", Overview, "shell", "overview"),
            (
                "Luma Switcher Preview",
                SwitcherPreview,
                "shell",
                "switcher_preview",
            ),
            (
                "Luma Work Rail Status",
                WorkRailStatus,
                "shell",
                "work_rail_status",
            ),
            ("Luma Notification", Notification, "shell", "notification"),
            (
                "Luma Screen Sharing",
                ScreenSharing,
                "shell",
                "screen_sharing",
            ),
            (
                "Luma Screen Keyboard",
                ScreenKeyboard,
                "shell",
                "screen_keyboard",
            ),
            ("Luma Open With", OpenWith, "shell", "content_dialog"),
            (
                "Luma Desktop Open With",
                DesktopOpenWith,
                "shell",
                "content_dialog",
            ),
            (
                "Luma Search Open With",
                SearchOpenWith,
                "shell",
                "content_dialog",
            ),
            ("Luma", Dock, "shell", "dock"),
        ] {
            let current = super::ShellPanel::from_title(Some(title));
            assert_eq!(current, panel);
            assert_eq!((current.role(), current.name()), (role, name));
            assert_eq!(current.background(), role == "background");
            assert_eq!(current.content_dialog(), name == "content_dialog");
        }
    }

    #[test]
    fn only_wallpaper_accepts_an_output_suffix() {
        for title in [
            None,
            Some(""),
            Some("Luma Desktop Background:HEADLESS-2"),
            Some("Luma Menu Bar: HEADLESS-2"),
            Some("Luma Open With "),
        ] {
            assert_eq!(super::ShellPanel::from_title(title), Dock);
        }
    }
}
