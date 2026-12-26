use crate::{
    shell_gestures::GestureKind,
    window_layout::{DOCK_MARGIN, MENU_BAR_HEIGHT},
    Luma,
};
use smithay::{
    desktop::Window,
    input::pointer::ClickGrab,
    output::Output,
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            RegistrationToken,
        },
        wayland_server::{protocol::wl_data_source::WlDataSource, Weak},
    },
    utils::{Logical, Point, Rectangle, Transform},
    wayland::{compositor::get_parent, selection::data_device::with_source_metadata},
};
use std::time::Duration;

const FULLSCREEN_DOCK_DWELL: Duration = Duration::from_millis(400);
const COMPACT_WORK_HEIGHT: i32 = 152;
const MIN_BOTTOM_DOCK_THICKNESS: i32 = 48;
pub(crate) const BOTTOM_EDGE_INSET: i32 = 6;

pub(crate) struct FullscreenDockReveal {
    window: Window,
    timer: Option<RegistrationToken>,
    file_drag: bool,
}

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
    pub width: i32,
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

    pub(crate) fn icon_pitch(self) -> i32 {
        // 48px artwork at 125% magnification plus a 2px gutter.
        let thickness = self.dimensions().1;
        (60 * thickness + 44) / 88 + (2 * thickness + 44) / 88
    }

    fn side_height(self, items: u32) -> i32 {
        // Keep six utilities and a divider gap, then one 54px row per
        // application with 8px between rows. Overflow scrolls as before.
        let (base, thickness) = self.dimensions();
        let height = match items {
            0 => 342,
            1 => 396,
            2 => 458,
            _ => {
                // Match the independently rounded Shell row and gap at each size.
                let pitch = (54 * thickness + 44) / 88 + (8 * thickness + 44) / 88;
                let extra = i64::from(items - 3) * i64::from(pitch);
                return i32::try_from(i64::from(base) + extra).unwrap_or(i32::MAX);
            }
        };
        (height * thickness + 44) / 88
    }

    fn bottom_width(self, items: u32, output_width: i32) -> i32 {
        // Six fixed controls share the app pitch. Include both insets and
        // dividers, subtracting the trailing gap after the last control.
        let thickness = self.dimensions().1;
        let metric = |px| (px * thickness + 44) / 88;
        let trim = 2 * (metric(8) + metric(5)) - metric(4);
        // Keep the launcher under the pointer when the first app opens.
        let cells = i64::from(items.max(1)) + 6;
        // An empty strip needs only the Trash divider.
        let trim = if items == 0 { trim - metric(5) } else { trim };
        let ideal = cells * i64::from(self.icon_pitch()) + i64::from(trim);
        i32::try_from(ideal)
            .unwrap_or(i32::MAX)
            .min(output_width - 2 * DOCK_MARGIN)
            .max(1)
    }

    // Keep the icon pitch independent of the glass above and below it.
    pub(crate) fn bottom_thickness(self) -> i32 {
        match self {
            Self::Small => 66,
            Self::Medium => 76,
            Self::Large => 90,
        }
    }

    fn bottom_metrics(self, output_width: i32, output_height: i32) -> (i32, i32) {
        // Preserve room for windows on short outputs while keeping the Dock's
        // controls usable. The stored size remains the preferred size.
        let minimum = MIN_BOTTOM_DOCK_THICKNESS + 2 * BOTTOM_EDGE_INSET;
        let reserve = (output_height - MENU_BAR_HEIGHT - COMPACT_WORK_HEIGHT).max(minimum);
        let margin = ((reserve - MIN_BOTTOM_DOCK_THICKNESS) / 2).min(DOCK_MARGIN);
        // Tie the glass to the available icon pitch, independent of how many
        // apps are running. Opening an app must never resize a filled window.
        let preferred = self.bottom_thickness();
        let width_limit = if self == Self::Large {
            preferred
        } else {
            56 + (output_width - 320).max(0) / 10
        };
        let thickness = preferred
            .min(width_limit)
            .min((reserve - 2 * DOCK_MARGIN).max(MIN_BOTTOM_DOCK_THICKNESS));
        (thickness, margin)
    }
}

impl Luma {
    fn dock_clearance(&self) -> i32 {
        self.dock_size.dimensions().1 + 2 * DOCK_MARGIN
    }

    pub(crate) fn bottom_dock_thickness(&self) -> i32 {
        self.space
            .outputs()
            .next()
            .and_then(|output| self.space.output_geometry(output))
            .map(|output| {
                self.dock_size
                    .bottom_metrics(output.size.w, output.size.h)
                    .0
            })
            .unwrap_or_else(|| self.dock_size.bottom_thickness())
    }

    pub(crate) fn bottom_dock_clearance(&self, output_width: i32, output_height: i32) -> i32 {
        if self.dock_edge == DockEdge::Bottom {
            let (thickness, margin) = self.dock_size.bottom_metrics(output_width, output_height);
            thickness + margin + BOTTOM_EDGE_INSET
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
        let thickness = self.dock_size.dimensions().1;
        let (location, size) = match self.dock_edge {
            DockEdge::Bottom => {
                let (thickness, _) = self.dock_size.bottom_metrics(output.size.w, output.size.h);
                let width = self.dock_size.bottom_width(self.dock_items, output.size.w);
                (
                    (
                        output.loc.x + (output.size.w - width) / 2,
                        output.loc.y + output.size.h - thickness - BOTTOM_EDGE_INSET,
                    ),
                    (width, thickness),
                )
            }
            DockEdge::Left | DockEdge::Right => {
                let usable_height = output.size.h - MENU_BAR_HEIGHT;
                let height = self
                    .dock_size
                    .side_height(self.dock_items)
                    .min(usable_height - 2 * DOCK_MARGIN)
                    .max(1);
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

    pub(crate) fn set_dock_items(&mut self, items: u32) {
        let output = self.output_rect();
        let previous = output.map(|area| self.dock_bounds(area));
        self.dock_items = items;
        if previous != output.map(|area| self.dock_bounds(area)) {
            self.layout_shell();
            // Recentering can move a different icon under a stationary
            // pointer without changing the focused Wayland surface.
            let dock = self.space.elements().find(|w| self.is_dock(w)).cloned();
            self.refresh_layout_pointer(dock.as_ref());
            self.needs_redraw = true;
        }
    }

    pub(crate) fn set_dock_layout(&mut self, auto_hide: bool, size: DockSize, edge: DockEdge) {
        if (self.dock_auto_hide, self.dock_size, self.dock_edge) != (auto_hide, size, edge) {
            self.dock_auto_hide = auto_hide;
            self.dock_size = size;
            self.dock_edge = edge;
            self.dock_pointer_revealed = false;
            self.reset_fullscreen_dock_reveal();
            self.refresh_output_surfaces();
            self.refresh_modal_pointer();
        }
    }

    pub(crate) fn update_dock_reveal(&mut self, position: Option<Point<f64, Logical>>) {
        let Some((point, output)) = position
            .zip(self.output_rect())
            .filter(|_| !self.session_locked())
        else {
            self.reset_fullscreen_dock_reveal();
            self.set_dock_pointer_revealed(false);
            return;
        };
        let at_edge = self
            .dock_reveal_strip(output, false)
            .to_f64()
            .contains(point);
        if at_edge || self.fullscreen_dock_reveal.is_some() {
            if let Some(fullscreen) = self.primary_fullscreen_window() {
                self.set_dock_pointer_revealed(false);
                self.update_fullscreen_dock_reveal(fullscreen, point, output, at_edge);
                return;
            }
        }
        self.reset_fullscreen_dock_reveal();
        let revealed = self.dock_auto_hide
            && (self
                .dock_reveal_strip(output, self.dock_pointer_revealed)
                .to_f64()
                .contains(point)
                || self.held_dock_press().is_some());
        self.set_dock_pointer_revealed(revealed);
    }

    fn set_dock_pointer_revealed(&mut self, revealed: bool) {
        self.needs_redraw |= self.dock_pointer_revealed != revealed;
        self.dock_pointer_revealed = revealed;
    }

    pub(crate) fn primary_fullscreen_window(&self) -> Option<Window> {
        self.space
            .outputs()
            .next()
            .and_then(|primary| self.foreground_fullscreen_on(primary))
    }

    pub(crate) fn discard_inactive_fullscreen_dock_reveal(&mut self) {
        if self.fullscreen_dock_reveal.as_ref().is_some_and(|reveal| {
            self.primary_fullscreen_window().as_ref() != Some(&reveal.window)
                || (reveal.file_drag && !self.pointer_file_drag_active())
        }) {
            self.reset_fullscreen_dock_reveal();
        }
    }

    pub(crate) fn discard_finished_fullscreen_dock_drag(&mut self) {
        if self
            .fullscreen_dock_reveal
            .as_ref()
            .is_some_and(|reveal| reveal.file_drag)
            && !self.pointer_file_drag_active()
        {
            self.reset_fullscreen_dock_reveal();
        }
    }

    pub(crate) fn set_dock_file_drag_source(&mut self, source: Option<WlDataSource>) {
        use smithay::reexports::wayland_server::Resource;

        self.dock_file_drag_source = source
            .filter(|source| {
                with_source_metadata(source, |data| {
                    data.mime_types.iter().any(|mime| mime == "text/uri-list")
                })
                .unwrap_or(false)
            })
            .map(|source| source.downgrade());
        if self.dock_file_drag_source.is_some() {
            // Smithay installs the drag grab after its start callback.
            self.loop_handle
                .insert_idle(|state| state.arm_fullscreen_dock_for_file_drag());
        }
    }

    pub(crate) fn arm_fullscreen_dock_for_file_drag(&mut self) {
        if self.cursor.inside
            && self.pointer_file_drag_active()
            && self.primary_fullscreen_window().is_some()
        {
            let position = self
                .seat
                .get_pointer()
                .map(|pointer| pointer.current_location());
            self.update_dock_reveal(position);
        }
    }

    fn pointer_file_drag_active(&self) -> bool {
        self.xwayland_file_drag_has_grab()
            || (self
                .dock_file_drag_source
                .as_ref()
                .is_some_and(Weak::is_alive)
                && self.client_pointer_drag_active())
    }

    fn dock_reveal_strip(
        &self,
        output: Rectangle<i32, Logical>,
        revealed: bool,
    ) -> Rectangle<i32, Logical> {
        let mut strip = self.dock_bounds(output);
        // A revealed Dock spans the margin back to its edge. A hidden Dock
        // listens only in the outer four logical pixels.
        let right = output.loc.x + output.size.w;
        let bottom = output.loc.y + output.size.h;
        match self.dock_edge {
            DockEdge::Bottom => {
                if !revealed {
                    strip.loc.y = bottom - 4;
                }
                strip.size.h = bottom - strip.loc.y;
            }
            DockEdge::Left => {
                strip.size.w = if revealed {
                    strip.loc.x + strip.size.w - output.loc.x
                } else {
                    4
                };
                strip.loc.x = output.loc.x;
            }
            DockEdge::Right => {
                if !revealed {
                    strip.loc.x = right - 4;
                }
                strip.size.w = right - strip.loc.x;
            }
        }
        strip
    }

    pub(crate) fn fullscreen_edge_input_ready(&self, file_drag: bool) -> bool {
        !self.session_locked()
            && self.remote_input.allows_input()
            && !self.switcher.active
            && self.overview.scene.is_none()
            && !self.screen_keyboard_visible()
            && self.host_pointer_gesture.is_none()
            && !self.has_deferred_pointer_motion()
            && (file_drag
                || (self.pressed_pointer_buttons.is_empty()
                    && self
                        .seat
                        .get_pointer()
                        .is_some_and(|pointer| !pointer.is_grabbed())))
    }

    fn update_fullscreen_dock_reveal(
        &mut self,
        fullscreen: Window,
        point: Point<f64, Logical>,
        primary: Rectangle<i32, Logical>,
        at_edge: bool,
    ) {
        let file_drag = self.pointer_file_drag_active();
        if let Some(reveal) = &self.fullscreen_dock_reveal {
            let remains = if reveal.timer.is_some() {
                reveal.file_drag == file_drag
                    && at_edge
                    && self.fullscreen_edge_input_ready(file_drag)
            } else {
                (!reveal.file_drag || file_drag)
                    && (self
                        .dock_reveal_strip(primary, true)
                        .to_f64()
                        .contains(point)
                        || self.held_dock_press().is_some())
            };
            if reveal.window == fullscreen && remains {
                return;
            }
        }
        self.reset_fullscreen_dock_reveal();
        if !at_edge || !self.fullscreen_edge_input_ready(file_drag) {
            return;
        }
        if let Ok(timer) = self.loop_handle.insert_source(
            Timer::from_duration(FULLSCREEN_DOCK_DWELL),
            |_, _, state| {
                state.finish_fullscreen_dock_dwell();
                TimeoutAction::Drop
            },
        ) {
            self.fullscreen_dock_reveal = Some(FullscreenDockReveal {
                window: fullscreen,
                timer: Some(timer),
                file_drag,
            });
        }
    }

    fn finish_fullscreen_dock_dwell(&mut self) {
        let Some(mut reveal) = self.fullscreen_dock_reveal.take() else {
            return;
        };
        if self.cursor.inside
            && reveal.file_drag == self.pointer_file_drag_active()
            && self.fullscreen_edge_input_ready(reveal.file_drag)
            && self.primary_fullscreen_window().as_ref() == Some(&reveal.window)
            && self
                .output_rect()
                .zip(self.seat.get_pointer())
                .is_some_and(|(primary, pointer)| {
                    self.dock_reveal_strip(primary, false)
                        .to_f64()
                        .contains(pointer.current_location())
                })
        {
            reveal.timer = None;
            self.fullscreen_dock_reveal = Some(reveal);
            self.needs_redraw = true;
            self.refresh_modal_pointer();
        }
    }

    pub(crate) fn reset_fullscreen_dock_reveal(&mut self) {
        if let Some(reveal) = self.fullscreen_dock_reveal.take() {
            if let Some(timer) = reveal.timer {
                self.loop_handle.remove(timer);
            } else {
                self.needs_redraw = true;
            }
        }
    }

    pub(crate) fn cancel_fullscreen_dock_dwell(&mut self) {
        if self
            .fullscreen_dock_reveal
            .as_ref()
            .is_some_and(|reveal| reveal.timer.is_some())
        {
            self.reset_fullscreen_dock_reveal();
        }
    }

    pub(crate) fn fullscreen_dock_shown(&self) -> bool {
        self.fullscreen_dock_reveal
            .as_ref()
            .is_some_and(|reveal| reveal.timer.is_none())
    }

    pub(crate) fn held_dock_press(&self) -> Option<Window> {
        self.held_panel_press(Self::is_dock)
    }

    pub(crate) fn held_panel_press(
        &self,
        is_panel: impl Fn(&Self, &Window) -> bool,
    ) -> Option<Window> {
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
                is_panel(self, window)
                    && window
                        .toplevel()
                        .is_some_and(|top| top.wl_surface() == &root)
            })
            .cloned()
    }

    pub(crate) fn retire_dock_pointer(&mut self) {
        self.update_menu_bar_reveal(None);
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
            || self.shell_popup_open_for(window)
    }

    pub(crate) fn fullscreen_dock_admitted(
        &self,
        dock: &Window,
        output: &Output,
        fullscreen: &Window,
    ) -> bool {
        self.space.outputs().next() == Some(output)
            && (self
                .fullscreen_dock_reveal
                .as_ref()
                .is_some_and(|reveal| reveal.timer.is_none() && &reveal.window == fullscreen)
                || self.shell_popup_open_for(dock))
    }

    pub(crate) fn shell_popup_open_for(&self, window: &Window) -> bool {
        self.active_shell_popup().is_some_and(|(root, _)| {
            window
                .toplevel()
                .is_some_and(|top| top.wl_surface() == root)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::{DockSize, DOCK_MARGIN};

    #[test]
    fn narrow_glass_respects_size_and_short_output_limits() {
        assert_eq!(DockSize::Medium.bottom_metrics(320, 480).0, 56);
        assert_eq!(DockSize::Medium.bottom_metrics(360, 480).0, 60);
        assert_eq!(DockSize::Medium.bottom_metrics(420, 480).0, 66);
        assert_eq!(DockSize::Medium.bottom_metrics(520, 480).0, 76);
        assert_eq!(DockSize::Small.bottom_metrics(420, 480).0, 66);
        assert_eq!(DockSize::Large.bottom_metrics(320, 480).0, 90);
        assert_eq!(DockSize::Medium.bottom_metrics(320, 240).0, 48);
    }

    #[test]
    fn side_dock_reserves_only_visible_rows_until_scroll() {
        for size in [DockSize::Small, DockSize::Medium, DockSize::Large] {
            let heights = [0, 1, 2, 3].map(|items| size.side_height(items));
            assert!(heights.windows(2).all(|pair| pair[0] < pair[1]));
            assert_eq!(heights[3], size.dimensions().0);
            assert_eq!(size.side_height(u32::MAX), i32::MAX);
        }
        assert_eq!(DockSize::Medium.side_height(1), 396);
        assert_eq!(DockSize::Medium.side_height(6), 706);
        assert_eq!(DockSize::Small.side_height(4), 502);
        assert_eq!(DockSize::Large.side_height(4), 689);
    }

    #[test]
    fn bottom_dock_fits_more_entries_without_consuming_the_margins() {
        for size in [DockSize::Small, DockSize::Medium, DockSize::Large] {
            let growth = size.bottom_width(1, 1280) - size.bottom_width(0, 1280);
            assert!((4..=6).contains(&growth));
            assert_eq!(
                size.bottom_width(2, 1280) - size.bottom_width(1, 1280),
                size.icon_pitch()
            );
            assert_eq!(
                size.bottom_width(4, 1280) - size.bottom_width(3, 1280),
                size.icon_pitch()
            );
            assert!(size.bottom_width(5, 1280) > size.bottom_width(4, 1280));
            assert_eq!(size.bottom_width(4, 320), 320 - 2 * DOCK_MARGIN);
            assert_eq!(size.bottom_width(u32::MAX, 1280), 1280 - 2 * DOCK_MARGIN);
        }
        assert_eq!(DockSize::Medium.bottom_width(3, 1280), 580);
        assert_eq!(DockSize::Medium.bottom_width(4, 1280), 642);
        assert_eq!(DockSize::Medium.bottom_width(4, 552), 520);
    }
}
