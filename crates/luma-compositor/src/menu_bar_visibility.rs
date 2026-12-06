use crate::{window_layout::MENU_BAR_HEIGHT, Luma};
use smithay::{
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle},
};

const REVEAL_STRIP_HEIGHT: i32 = 4;

impl Luma {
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
                if self.fullscreen_menu_bar_reveal.is_some()
                    && (strip(MENU_BAR_HEIGHT)
                        || self.held_panel_press(Self::is_menu_bar).is_some())
                {
                    // Keep the same panel around for a held press until its paired release.
                    return self.fullscreen_menu_bar_reveal.clone();
                }
                if strip(MENU_BAR_HEIGHT)
                    && self
                        .space
                        .elements()
                        .any(|window| self.is_menu_bar(window) && self.shell_popup_open_for(window))
                {
                    return self.primary_fullscreen_window();
                }
                if strip(REVEAL_STRIP_HEIGHT) && self.fullscreen_edge_input_ready(false) {
                    return self.primary_fullscreen_window();
                }
                None
            });
        self.needs_redraw |= self.fullscreen_menu_bar_reveal != reveal;
        self.fullscreen_menu_bar_reveal = reveal;
    }

    pub(crate) fn discard_inactive_fullscreen_menu_bar(&mut self) {
        if self.fullscreen_menu_bar_reveal.is_some()
            && (self.session_locked()
                || self.overview.scene.is_some()
                || self.switcher.active
                || self.screen_keyboard_visible()
                || self.primary_fullscreen_window() != self.fullscreen_menu_bar_reveal)
        {
            self.update_menu_bar_reveal(None);
        }
    }

    pub(crate) fn fullscreen_menu_bar_admitted(
        &self,
        bar: &Window,
        output: &Output,
        fullscreen: &Window,
    ) -> bool {
        self.space.outputs().next() == Some(output)
            && (self.fullscreen_menu_bar_reveal.as_ref() == Some(fullscreen)
                || self.shell_popup_open_for(bar))
    }
}
