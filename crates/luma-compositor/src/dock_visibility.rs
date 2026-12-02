use crate::{
    shell_gestures::GestureKind,
    window_layout::{DOCK_MARGIN, MENU_BAR_HEIGHT},
    Luma,
};
use smithay::{
    desktop::Window,
    input::pointer::ClickGrab,
    output::Output,
    utils::{Logical, Point, Rectangle, Transform},
    wayland::compositor::get_parent,
};

#[derive(Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum DockSize {
    Small,
    #[default]
    Medium,
    Large,
}

#[derive(Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum DockEdge {
    #[default]
    Bottom,
    Left,
    Right,
}

#[derive(Clone, PartialEq)]
pub(crate) struct DockOutputLayout {
    pub primary: Output,
    pub geometry: Rectangle<i32, Logical>,
    pub scale: f64,
    pub transform: Transform,
    pub size: DockSize,
    pub edge: DockEdge,
    pub single: bool,
}

impl DockEdge {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "bottom" => Some(Self::Bottom),
            "left" => Some(Self::Left),
            "right" => Some(Self::Right),
            _ => None,
        }
    }

    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Bottom => "bottom",
            Self::Left => "left",
            Self::Right => "right",
        }
    }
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
    fn dock_clearance(&self) -> i32 {
        self.dock_size.dimensions().1 + 2 * DOCK_MARGIN
    }

    pub(crate) fn bottom_dock_clearance(&self) -> i32 {
        if self.dock_edge == DockEdge::Bottom {
            self.dock_clearance()
        } else {
            0
        }
    }

    pub(crate) fn inset_dock_sides(
        &self,
        mut area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        if self.dock_edge != DockEdge::Bottom {
            let reserved = self.dock_clearance().min((area.size.w - 1).max(0));
            if self.dock_edge == DockEdge::Left {
                area.loc.x += reserved;
            }
            area.size.w -= reserved;
        }
        area
    }

    pub(crate) fn dock_bounds(&self, output: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        let (length, thickness) = self.dock_size.dimensions();
        let (location, size) = match self.dock_edge {
            DockEdge::Bottom => {
                let width = length.min(output.size.w - 2 * DOCK_MARGIN).max(1);
                (
                    (
                        output.loc.x + (output.size.w - width) / 2,
                        output.loc.y + output.size.h - thickness - DOCK_MARGIN,
                    ),
                    (width, thickness),
                )
            }
            DockEdge::Left | DockEdge::Right => {
                let usable_height = output.size.h - MENU_BAR_HEIGHT;
                let height = length.min(usable_height - 2 * DOCK_MARGIN).max(1);
                let width = thickness.min(output.size.w - 2 * DOCK_MARGIN).max(1);
                let x = if self.dock_edge == DockEdge::Left {
                    output.loc.x + DOCK_MARGIN
                } else {
                    output.loc.x + output.size.w - width - DOCK_MARGIN
                };
                (
                    (
                        x,
                        output.loc.y + MENU_BAR_HEIGHT + (usable_height - height) / 2,
                    ),
                    (width, height),
                )
            }
        };
        Rectangle::new(location.into(), size.into())
    }

    pub(crate) fn dock_popup_area(
        &self,
        mut output: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let dock = self.dock_bounds(output);
        output.loc.y += MENU_BAR_HEIGHT;
        output.size.h = (output.size.h - MENU_BAR_HEIGHT).max(1);
        match self.dock_edge {
            DockEdge::Bottom => output.size.h = (dock.loc.y - output.loc.y).max(1),
            DockEdge::Left => {
                let dock_end = dock.loc.x + dock.size.w;
                output.size.w = (output.loc.x + output.size.w - dock_end).max(1);
                output.loc.x = dock_end;
            }
            DockEdge::Right => output.size.w = (dock.loc.x - output.loc.x).max(1),
        }
        output
    }

    pub(crate) fn set_dock_layout(&mut self, auto_hide: bool, size: DockSize, edge: DockEdge) {
        if (self.dock_auto_hide, self.dock_size, self.dock_edge) != (auto_hide, size, edge) {
            self.dock_auto_hide = auto_hide;
            self.dock_size = size;
            self.dock_edge = edge;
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
                let mut strip = self.dock_bounds(output);
                // A revealed Dock stays open while crossing the margin back
                // to its edge. A hidden Dock uses only the outer four pixels.
                let right = output.loc.x + output.size.w;
                let bottom = output.loc.y + output.size.h;
                match self.dock_edge {
                    DockEdge::Bottom => {
                        if !self.dock_pointer_revealed {
                            strip.loc.y = bottom - 4;
                        }
                        strip.size.h = bottom - strip.loc.y;
                    }
                    DockEdge::Left => {
                        strip.size.w = if self.dock_pointer_revealed {
                            strip.loc.x + strip.size.w - output.loc.x
                        } else {
                            4
                        };
                        strip.loc.x = output.loc.x;
                    }
                    DockEdge::Right => {
                        if !self.dock_pointer_revealed {
                            strip.loc.x = right - 4;
                        }
                        strip.size.w = right - strip.loc.x;
                    }
                }
                !self.session_locked()
                    && (strip.to_f64().contains(point) || self.held_dock_press().is_some())
            });
        self.needs_redraw |= self.dock_pointer_revealed != revealed;
        self.dock_pointer_revealed = revealed;
    }

    pub(crate) fn held_dock_press(&self) -> Option<Window> {
        if !self.pressed_pointer_buttons.contains(&0x110) {
            return None;
        }
        let start = self.seat.get_pointer()?.with_grab(|_, grab| {
            grab.downcast_ref::<ClickGrab<Luma>>()?;
            let start = grab.start_data();
            if start.button != 0x110 {
                return None;
            }
            start.focus.as_ref().map(|(focus, _)| focus.surface.clone())
        })??;
        let mut root = start;
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        self.space
            .elements()
            .find(|window| {
                self.is_dock(window)
                    && window
                        .toplevel()
                        .is_some_and(|top| top.wl_surface() == &root)
            })
            .cloned()
    }

    pub(crate) fn retire_dock_pointer(&mut self) {
        if !self.cancel_held_dock_press(None) {
            self.update_dock_reveal(None);
        }
    }

    pub(crate) fn cancel_held_dock_press(&mut self, position: Option<Point<f64, Logical>>) -> bool {
        let Some(dock) = self.held_dock_press() else {
            return false;
        };
        self.shell_input.cancel_held(GestureKind::Button, 0x110);
        self.cancel_window_interactions(&dock);
        self.update_dock_reveal(position);
        true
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
