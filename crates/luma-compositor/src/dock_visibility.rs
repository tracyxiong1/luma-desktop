use crate::{window_layout::DOCK_MARGIN, Luma};
use smithay::{
    desktop::Window,
    utils::{Logical, Point, Rectangle},
};

#[derive(Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum DockSize {
    Small,
    #[default]
    Medium,
    Large,
}

impl DockSize {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "small" => Some(Self::Small),
            "medium" => Some(Self::Medium),
            "large" => Some(Self::Large),
            _ => None,
        }
    }

    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Small => "small",
            Self::Medium => "medium",
            Self::Large => "large",
        }
    }

    fn dimensions(self) -> (i32, i32) {
        match self {
            Self::Small => (448, 76),
            Self::Medium => (520, 88),
            Self::Large => (616, 104),
        }
    }
}

impl Luma {
    pub(crate) fn dock_clearance(&self) -> i32 {
        self.dock_size.dimensions().1 + 2 * DOCK_MARGIN
    }

    pub(crate) fn dock_bounds(&self, output: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        let (preferred_width, height) = self.dock_size.dimensions();
        let width = preferred_width.min(output.size.w - 2 * DOCK_MARGIN).max(1);
        Rectangle::new(
            (
                output.loc.x + (output.size.w - width) / 2,
                output.loc.y + output.size.h - height - DOCK_MARGIN,
            )
                .into(),
            (width, height).into(),
        )
    }

    pub(crate) fn set_dock_layout(&mut self, auto_hide: bool, size: DockSize) {
        if (self.dock_auto_hide, self.dock_size) != (auto_hide, size) {
            self.dock_auto_hide = auto_hide;
            self.dock_size = size;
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
                let dock = self.dock_bounds(output);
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
