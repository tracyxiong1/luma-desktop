use crate::{dock_keyboard::ShellEntryTarget, window_layout::MENU_BAR_HEIGHT, Luma};
use smithay::{
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle},
};

const REVEAL_STRIP_HEIGHT: i32 = 4;

#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub(crate) enum MenuBarAutoHide {
    Always,
    Desktop,
    #[default]
    Fullscreen,
    Never,
}

impl MenuBarAutoHide {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "always" => Some(Self::Always),
            "desktop" => Some(Self::Desktop),
            "fullscreen" => Some(Self::Fullscreen),
            "never" => Some(Self::Never),
            _ => None,
        }
    }

    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Always => "always",
            Self::Desktop => "desktop",
            Self::Fullscreen => "fullscreen",
            Self::Never => "never",
        }
    }

    fn hides(self, fullscreen: bool) -> bool {
        match self {
            Self::Always => true,
            Self::Desktop => !fullscreen,
            Self::Fullscreen => fullscreen,
            Self::Never => false,
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
pub(crate) enum MenuBarScene {
    Desktop,
    Fullscreen(Window),
}

impl MenuBarScene {
    fn is_fullscreen(&self) -> bool {
        matches!(self, Self::Fullscreen(_))
    }

    fn matches(&self, fullscreen: Option<&Window>) -> bool {
        match self {
            Self::Desktop => fullscreen.is_none(),
            Self::Fullscreen(window) => fullscreen == Some(window),
        }
    }
}

impl Luma {
    pub(crate) fn set_menu_bar_auto_hide(&mut self, mode: MenuBarAutoHide) {
        if self.menu_bar_auto_hide == mode {
            return;
        }
        let old_reservation = self.menu_bar_reservation();
        self.menu_bar_auto_hide = mode;
        self.update_menu_bar_reveal(None);
        if self.menu_bar_reservation() != old_reservation {
            self.refresh_output_surfaces();
        }
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }

    pub(crate) fn menu_bar_reservation(&self) -> i32 {
        if self.menu_bar_auto_hide.hides(false) {
            0
        } else {
            MENU_BAR_HEIGHT
        }
    }

    pub(crate) fn update_menu_bar_reveal(&mut self, position: Option<Point<f64, Logical>>) {
        let reveal = position
            .zip(self.output_rect())
            .filter(|_| !self.session_locked())
            .and_then(|(point, output)| {
                let strip = |height| {
                    Rectangle::new(
                        output.loc,
                        (output.size.w, output.size.h.min(height)).into(),
                    )
                    .to_f64()
                    .contains(point)
                };
                if !strip(MENU_BAR_HEIGHT) {
                    return self
                        .menu_bar_reveal
                        .as_ref()
                        .filter(|_| self.held_panel_press(Self::is_menu_bar).is_some())
                        .cloned();
                }
                let scene = self
                    .primary_fullscreen_window()
                    .map_or(MenuBarScene::Desktop, MenuBarScene::Fullscreen);
                if !self.menu_bar_auto_hide.hides(scene.is_fullscreen()) {
                    return None;
                }
                let exposed_popup = self
                    .space
                    .elements()
                    .any(|window| self.is_menu_bar(window) && self.shell_popup_open_for(window));
                (self.menu_bar_reveal.as_ref() == Some(&scene)
                    || exposed_popup
                    || (strip(REVEAL_STRIP_HEIGHT) && self.fullscreen_edge_input_ready(false)))
                .then_some(scene)
            });
        self.needs_redraw |= self.menu_bar_reveal != reveal;
        self.menu_bar_reveal = reveal;
    }

    pub(crate) fn discard_inactive_menu_bar_reveal(&mut self) {
        if self.menu_bar_reveal.as_ref().is_some_and(|scene| {
            self.session_locked()
                || self.overview.scene.is_some()
                || self.switcher.active
                || self.screen_keyboard_visible()
                || !scene.matches(self.primary_fullscreen_window().as_ref())
        }) {
            self.update_menu_bar_reveal(None);
        }
    }

    pub(crate) fn menu_bar_admitted(
        &self,
        bar: &Window,
        output: &Output,
        fullscreen: Option<&Window>,
    ) -> bool {
        self.space.outputs().next() == Some(output)
            && (!self.menu_bar_auto_hide.hides(fullscreen.is_some())
                || self
                    .menu_bar_reveal
                    .as_ref()
                    .is_some_and(|scene| scene.matches(fullscreen))
                || self.panel_keyboard_active(ShellEntryTarget::MenuBar)
                || self.shell_popup_open_for(bar))
    }
}
