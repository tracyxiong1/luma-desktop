use crate::{
    window_layout::{DOCK_HEIGHT, DOCK_MARGIN},
    Luma,
};
use smithay::{
    desktop::Window,
    utils::{Logical, Point, Rectangle},
};

impl Luma {
    pub(crate) fn dock_bounds(output: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        let width = 520.min(output.size.w - 2 * DOCK_MARGIN).max(1);
        Rectangle::new(
            (
                output.loc.x + (output.size.w - width) / 2,
                output.loc.y + output.size.h - DOCK_HEIGHT - DOCK_MARGIN,
            )
                .into(),
            (width, DOCK_HEIGHT).into(),
        )
    }

    pub(crate) fn set_dock_auto_hide(&mut self, enabled: bool) {
        if self.dock_auto_hide != enabled {
            self.dock_auto_hide = enabled;
            self.dock_pointer_revealed = false;
            self.refresh_output_surfaces();
            self.refresh_modal_pointer();
        }
    }

    pub(crate) fn update_dock_reveal(&mut self, position: Option<Point<f64, Logical>>) {
        if !self.dock_auto_hide {
            return;
        }
        let revealed = position
            .zip(self.output_rect())
            .is_some_and(|(point, output)| {
                let dock = Self::dock_bounds(output);
                let bottom = output.loc.y + output.size.h;
                // Cross the four-pixel bottom edge to open. The same horizontal
                // strip retains the Dock as the pointer crosses its bottom margin.
                let top = if self.dock_pointer_revealed {
                    dock.loc.y
                } else {
                    bottom - 4
                };
                !self.session_locked()
                    && point.x >= f64::from(dock.loc.x)
                    && point.x < f64::from(dock.loc.x + dock.size.w)
                    && point.y >= f64::from(top)
                    && point.y < f64::from(bottom)
            });
        self.needs_redraw |= self.dock_pointer_revealed != revealed;
        self.dock_pointer_revealed = revealed;
    }

    pub(crate) fn dock_admitted(&self, window: &Window) -> bool {
        self.dock_pointer_revealed
            || self.switcher.active
            || self.dock_keyboard_active()
            || self.active_shell_popup().is_some_and(|(root, _)| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == root)
            })
    }
}
