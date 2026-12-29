use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use smithay::{
    backend::renderer::element::Id,
    desktop::Window,
    utils::{Logical, Point, Rectangle, Size},
    wayland::{compositor::with_states, shell::xdg::SurfaceCachedState},
};

use crate::Luma;

const TILE_MARGIN: i32 = 8;
const TOP_EDGE: f64 = 18.0;
const ALT_TILE_DISTANCE: f64 = 96.0;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Tile {
    Left,
    Right,
    Top,
    Bottom,
    TopLeft,
    TopRight,
    BottomLeft,
    BottomRight,
}

#[derive(Clone, Copy)]
pub struct LayoutDrag {
    pub pointer: Point<f64, Logical>,
    horizontal: f64,
    vertical: f64,
    pub released: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum DragLayout {
    Tile(Tile),
    Fill,
}

impl LayoutDrag {
    pub fn new(
        pressed: Point<f64, Logical>,
        tiled: Rectangle<i32, Logical>,
        caption_height: i32,
    ) -> Self {
        let local = pressed - tiled.loc.to_f64();
        Self {
            pointer: pressed,
            horizontal: (local.x / f64::from(tiled.size.w.max(1))).clamp(0.0, 1.0),
            vertical: local.y.max(-f64::from(caption_height)),
            released: false,
        }
    }

    pub fn location(self, size: Size<i32, Logical>) -> Point<i32, Logical> {
        let x = self.horizontal * f64::from((size.w - 1).max(0));
        let y = self.vertical.min(f64::from((size.h - 1).max(0)));
        (self.pointer - Point::from((x, y))).to_i32_round()
    }
}

impl Tile {
    pub const ALL: [Self; 8] = [
        Self::Left,
        Self::Right,
        Self::Top,
        Self::Bottom,
        Self::TopLeft,
        Self::TopRight,
        Self::BottomLeft,
        Self::BottomRight,
    ];

    const EDGE: f64 = 18.0;
    const CORNER: f64 = 30.0;

    fn at_pointer(output: Rectangle<i32, Logical>, position: Point<f64, Logical>) -> Option<Self> {
        if !output.to_f64().contains(position) {
            return None;
        }
        let offset = position - output.loc.to_f64();
        let left = offset.x < Self::EDGE;
        if !left && offset.x < f64::from(output.size.w) - Self::EDGE {
            return None;
        }
        let top = offset.y < Self::CORNER;
        let bottom = offset.y >= f64::from(output.size.h) - Self::CORNER;
        Some(match (left, top, bottom) {
            (true, true, _) => Self::TopLeft,
            (false, true, _) => Self::TopRight,
            (true, _, true) => Self::BottomLeft,
            (false, _, true) => Self::BottomRight,
            (true, _, _) => Self::Left,
            (false, _, _) => Self::Right,
        })
    }

    fn at_alt_pointer(
        output: Rectangle<i32, Logical>,
        position: Point<f64, Logical>,
    ) -> Option<Self> {
        let bounds = output.to_f64();
        if !bounds.contains(position) {
            return None;
        }
        let offset = position - bounds.loc;
        // Leave the middle of even a small display available for ordinary moves.
        let horizontal = (bounds.size.w / 6.0).min(ALT_TILE_DISTANCE);
        let vertical = (bounds.size.h / 6.0).min(ALT_TILE_DISTANCE);
        let side = if offset.x < horizontal {
            Some(Self::Left)
        } else if offset.x >= bounds.size.w - horizontal {
            Some(Self::Right)
        } else {
            None
        };
        let top = offset.y < vertical;
        let bottom = offset.y >= bounds.size.h - vertical;
        match (side, top, bottom) {
            (Some(Self::Left), true, _) => Some(Self::TopLeft),
            (Some(Self::Right), true, _) => Some(Self::TopRight),
            (Some(Self::Left), _, true) => Some(Self::BottomLeft),
            (Some(Self::Right), _, true) => Some(Self::BottomRight),
            (None, true, _) => Some(Self::Top),
            (None, _, true) => Some(Self::Bottom),
            (side, _, _) => side,
        }
    }

    pub fn name(self) -> &'static str {
        self.command().trim_start_matches("tile_")
    }

    pub fn command(self) -> &'static str {
        match self {
            Self::Left => "tile_left",
            Self::Right => "tile_right",
            Self::Top => "tile_top",
            Self::Bottom => "tile_bottom",
            Self::TopLeft => "tile_top_left",
            Self::TopRight => "tile_top_right",
            Self::BottomLeft => "tile_bottom_left",
            Self::BottomRight => "tile_bottom_right",
        }
    }

    pub fn from_command(command: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|tile| tile.command() == command)
    }

    pub(crate) fn is_top_or_bottom_half(self) -> bool {
        matches!(self, Self::Top | Self::Bottom)
    }

    fn rect(self, area: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        let (half_width, half_height) = (area.size.w / 2, area.size.h / 2);
        let (x, width) = match self {
            Self::Left | Self::TopLeft | Self::BottomLeft => (0, half_width),
            Self::Right | Self::TopRight | Self::BottomRight => {
                (half_width, area.size.w - half_width)
            }
            Self::Top | Self::Bottom => (0, area.size.w),
        };
        let (y, height) = match self {
            Self::Top | Self::TopLeft | Self::TopRight => (0, half_height),
            Self::Bottom | Self::BottomLeft | Self::BottomRight => {
                (half_height, area.size.h - half_height)
            }
            Self::Left | Self::Right => (0, area.size.h),
        };
        Rectangle::new(area.loc + Point::from((x, y)), (width, height).into())
    }

    // Split the output first, then reserve exactly one caption per tile.
    // Insets, minimum size checks and actual configure sizes must agree.
    fn client_rect(
        self,
        area: Rectangle<i32, Logical>,
        margins: bool,
        height: i32,
        check: impl FnOnce(Size<i32, Logical>) -> Option<&'static str>,
    ) -> Rectangle<i32, Logical> {
        let outer = self.fitted_rect(area, margins, |mut size| {
            size.h = (size.h - height).max(1);
            check(size)
        });
        crate::xdg_decoration::client_area(outer, height)
    }

    fn fitted_rect(
        self,
        area: Rectangle<i32, Logical>,
        margins: bool,
        refusal: impl FnOnce(Size<i32, Logical>) -> Option<&'static str>,
    ) -> Rectangle<i32, Logical> {
        let cell = self.rect(area);
        if margins && cell.size.w > 2 * TILE_MARGIN && cell.size.h > 2 * TILE_MARGIN {
            let inset = Rectangle::new(
                cell.loc + Point::from((TILE_MARGIN, TILE_MARGIN)),
                (cell.size.w - 2 * TILE_MARGIN, cell.size.h - 2 * TILE_MARGIN).into(),
            );
            if refusal(inset.size).is_none() {
                return inset;
            }
        }
        cell
    }
}

pub struct TilePreview {
    pub id: Id,
    pub window: Window,
    layout: DragLayout,
    pub rect: Rectangle<i32, Logical>,
    pub refusal: Option<&'static str>,
    pub output: smithay::output::Output,
}

pub(crate) fn wayland_size_limits(
    window: &Window,
) -> Option<(Size<i32, Logical>, Size<i32, Logical>)> {
    let top = window.toplevel()?;
    Some(with_states(top.wl_surface(), |states| {
        let mut cached = states.cached_state.get::<SurfaceCachedState>();
        let limits = cached.current();
        (
            limits.min_size.clamp((1, 1), (i32::MAX, i32::MAX)),
            limits.max_size,
        )
    }))
}

fn within_maximum(size: Size<i32, Logical>, max: Size<i32, Logical>) -> bool {
    (max.w <= 0 || size.w <= max.w) && (max.h <= 0 || size.h <= max.h)
}

/// Both axes must be explicitly locked. A zero upper bound in xdg-shell
/// means unlimited and a minimum by itself is not a fixed-size declaration.
pub(crate) fn fixed_size(window: &Window) -> bool {
    if let Some(x) = window.x11_surface() {
        return x.size_hints().is_some_and(|hints| {
            hints
                .min_size
                .zip(hints.max_size)
                .is_some_and(|(min, max)| min == max && min.0 > 0 && min.1 > 0)
        });
    }
    window.toplevel().is_some_and(|top| {
        with_states(top.wl_surface(), |states| {
            let mut cached = states.cached_state.get::<SurfaceCachedState>();
            let limits = cached.current();
            limits.min_size == limits.max_size && limits.max_size.w > 0 && limits.max_size.h > 0
        })
    })
}

/// Fit a floating window independently on each axis. If the work area is
/// smaller than the client's minimum on one axis, use that axis's minimum.
pub(crate) fn fit_wayland_size(
    window: &Window,
    preferred: Size<i32, Logical>,
    bounds: Size<i32, Logical>,
) -> Option<Size<i32, Logical>> {
    let (min, max) = wayland_size_limits(window)?;
    let size = preferred.clamp(min, (bounds.w.max(min.w), bounds.h.max(min.h)));
    within_maximum(size, max).then_some(size)
}

/// Request the work area's aspect ratio when the client needs more logical
/// pixels. Respect its maximum hints and the session's configured size limit.
pub(crate) fn maximize_wayland_size(
    window: &Window,
    bounds: Size<i32, Logical>,
    limit: Size<i32, Logical>,
) -> Size<i32, Logical> {
    let Some((min, max)) = wayland_size_limits(window) else {
        return bounds;
    };
    if min.w <= bounds.w && min.h <= bounds.h {
        return bounds;
    }
    let grow = (f64::from(min.w) / f64::from(bounds.w)).max(f64::from(min.h) / f64::from(bounds.h));
    let ceiling = |required, advertised, capacity| {
        let advertised = if advertised > 0 { advertised } else { i32::MAX };
        advertised.min(capacity).max(required)
    };
    let upper = (
        ceiling(min.w, max.w, limit.w),
        ceiling(min.h, max.h, limit.h),
    );
    bounds
        .to_f64()
        .upscale(grow)
        .to_i32_ceil()
        .clamp(min, upper)
}

fn size_check(window: &Window) -> impl Fn(Size<i32, Logical>) -> Option<&'static str> + '_ {
    let limits = wayland_size_limits(window);
    move |size| {
        if let Some(x11) = window.x11_surface() {
            return crate::x11_layout::x11_size_refusal(x11, size);
        }
        let (min, max) = limits?;
        if size.w < min.w || size.h < min.h {
            Some("minimum_size")
        } else if !within_maximum(size, max) {
            Some("maximum_size")
        } else {
            None
        }
    }
}

pub fn size_refusal(window: &Window, size: Size<i32, Logical>) -> Option<&'static str> {
    size_check(window)(size)
}

impl Luma {
    pub(crate) fn set_drag_layout_preferences(
        &mut self,
        tile_by_dragging: bool,
        fill_by_dragging: bool,
        tile_with_alt: bool,
    ) {
        if (
            self.tile_by_dragging,
            self.fill_by_dragging,
            self.tile_with_alt,
        ) == (tile_by_dragging, fill_by_dragging, tile_with_alt)
        {
            return;
        }
        self.tile_by_dragging = tile_by_dragging;
        self.fill_by_dragging = fill_by_dragging;
        self.tile_with_alt = tile_with_alt;
        self.clear_tile_preview();
    }

    pub(crate) fn alt_tiling_active(&self) -> bool {
        self.tile_with_alt
            && self
                .system_keys
                .matches_physical_modifier(crate::hot_corners::Modifier::Alt)
    }

    pub(crate) fn tile_rect(
        &self,
        window: &Window,
        tile: Tile,
        area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let height = crate::xdg_decoration::requested_height(self, window);
        tile.client_rect(area, self.tile_margins, height, |size| {
            size_refusal(window, size)
        })
    }

    // Read the committed Wayland limits once for all eight directions in a
    // control row. A command constructs its own check against the current area.
    pub(crate) fn tile_refusals<'a>(
        &'a self,
        window: &'a Window,
    ) -> impl Fn(Tile) -> Option<&'static str> + 'a {
        let height = crate::xdg_decoration::requested_height(self, window);
        let limits = self
            .window_output(window)
            .and_then(|output| self.output_work_area(output))
            .map(|area| (area, size_check(window)));
        move |tile| {
            let (area, check) = limits.as_ref()?;
            check(
                tile.client_rect(*area, self.tile_margins, height, check)
                    .size,
            )
        }
    }

    pub(crate) fn set_tile_margins(&mut self, enabled: bool) {
        if self.tile_margins == enabled {
            return;
        }
        self.tile_margins = enabled;
        self.clear_tile_preview();
        let tiled: Vec<_> = self
            .window_layouts
            .iter()
            .filter(|(window, layout)| {
                layout.tile.is_some()
                    && layout.maximized == (false, false)
                    && !layout.fullscreen
                    && layout.drag_restore.is_none()
                    && layout.before_output_fit.is_none()
                    && !self.minimized_windows.contains_key(*window)
            })
            .map(|(window, _)| window.clone())
            .collect();
        for window in tiled {
            self.configure_window_layout(&window);
            // A hidden workspace does not continuously deliver frame callbacks.
            if !self.window_is_presented(&window) {
                if let Some(output) = self.window_output(&window) {
                    window.send_frame(
                        output,
                        self.start_time.elapsed(),
                        Some(Duration::ZERO),
                        |_, _| Some(output.clone()),
                    );
                }
            }
        }
        self.needs_redraw = true;
    }

    pub(crate) fn supports_toplevel_layout(&self, window: &Window) -> bool {
        (window.toplevel().is_some()
            || window
                .x11_surface()
                .is_some_and(|window| window.alive() && !window.is_override_redirect()))
            && !self.is_shell(window)
            && self.window_store.parent(window).is_none()
    }

    pub fn can_tile(&self, window: &Window) -> bool {
        self.can_tile_with(
            window,
            || self.window_is_presented(window),
            || self.modal_target(window),
        )
    }

    pub(crate) fn can_tile_with(
        &self,
        window: &Window,
        visible: impl FnOnce() -> bool,
        modal_target: impl FnOnce() -> Window,
    ) -> bool {
        self.supports_toplevel_layout(window)
            && (window.toplevel().is_none()
                || Self::offered_controls(window)
                    .contains(crate::placement_protocol::Control::Maximize))
            && visible()
            && modal_target() == *window
    }

    fn drag_layout_at(
        &self,
        bounds: Rectangle<i32, Logical>,
        position: Point<f64, Logical>,
    ) -> Option<DragLayout> {
        if self.alt_tiling_active() {
            return Tile::at_alt_pointer(bounds, position).map(DragLayout::Tile);
        }
        if self.tile_by_dragging {
            if let Some(tile) = Tile::at_pointer(bounds, position) {
                return Some(DragLayout::Tile(tile));
            }
        }
        (self.fill_by_dragging
            && bounds.to_f64().contains(position)
            && position.y - f64::from(bounds.loc.y) < TOP_EDGE)
            .then_some(DragLayout::Fill)
    }

    pub(crate) fn pointer_in_drag_layout_zone(&self, pointer: Point<f64, Logical>) -> bool {
        self.output_at(pointer)
            .and_then(|output| self.space.output_geometry(output))
            .is_some_and(|bounds| self.drag_layout_at(bounds, pointer).is_some())
    }

    fn drag_layout_rect(
        &self,
        window: &Window,
        layout: DragLayout,
        area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        match layout {
            DragLayout::Tile(tile) => self.tile_rect(window, tile, area),
            DragLayout::Fill => self.ssd_client_area(window, area),
        }
    }

    fn drag_layout_refusal(
        window: &Window,
        layout: DragLayout,
        rect: Rectangle<i32, Logical>,
    ) -> Option<&'static str> {
        if layout == DragLayout::Fill
            && window.x11_surface().is_some_and(|surface| {
                surface.server_caption_height() > 0 && !surface.server_caption_can_maximize()
            })
        {
            return Some("maximize_disabled");
        }
        size_refusal(window, rect.size)
    }

    pub fn update_tile_preview(&mut self, window: &Window, position: Point<f64, Logical>) {
        let candidate = self
            .output_at(position)
            .filter(|_| self.can_preview_tile(window))
            .and_then(|output| {
                Some((
                    self.drag_layout_at(self.space.output_geometry(output)?, position)?,
                    self.output_work_area(output)?,
                    output.clone(),
                ))
            });
        let Some((layout, area, output)) = candidate else {
            self.clear_tile_preview();
            return;
        };
        let rect = self.drag_layout_rect(window, layout, area);
        let refusal = Self::drag_layout_refusal(window, layout, rect);
        if self.tile_preview.as_ref().is_some_and(|preview| {
            preview.window == *window
                && preview.layout == layout
                && preview.rect == rect
                && preview.refusal == refusal
        }) {
            return;
        }
        self.tile_preview = Some(TilePreview {
            id: Id::new(),
            window: window.clone(),
            layout,
            rect,
            refusal,
            output,
        });
        self.needs_redraw = true;
    }

    pub fn clear_tile_preview(&mut self) {
        if self.tile_preview.take().is_some() {
            self.needs_redraw = true;
        }
    }

    pub fn tile_preview_model(&self) -> Option<Value> {
        let preview = self.tile_preview.as_ref()?;
        let (action, tile) = match preview.layout {
            DragLayout::Tile(tile) => ("tile", Some(tile.name())),
            DragLayout::Fill => ("fill", None),
        };
        Some(json!({
            "window": self.window_ids.get(&preview.window),
            "action": action,
            "tile": tile,
            "x": preview.rect.loc.x, "y": preview.rect.loc.y,
            "width": preview.rect.size.w, "height": preview.rect.size.h,
            "refusal": preview.refusal,
        }))
    }

    pub(crate) fn drag_layout_at_release(
        &self,
        window: &Window,
        position: Point<f64, Logical>,
    ) -> Option<(DragLayout, smithay::output::Output)> {
        let preview = self.tile_preview.as_ref()?;
        let output = self.output_at(position)?;
        let bounds = self.space.output_geometry(output)?;
        let rect = self.drag_layout_rect(window, preview.layout, self.output_work_area(output)?);
        (preview.window == *window
            && preview.output == *output
            && preview.refusal.is_none()
            && rect == preview.rect
            && self.drag_layout_at(bounds, position) == Some(preview.layout)
            && self.can_preview_tile(window)
            && Self::drag_layout_refusal(window, preview.layout, rect).is_none())
        .then(|| (preview.layout, output.clone()))
    }

    pub(crate) fn cancel_layout_drag(&mut self) -> bool {
        let window = self
            .seat
            .get_pointer()
            .unwrap()
            .with_grab(|_, grab| {
                let moving = grab.downcast_ref::<crate::grabs::MoveSurfaceGrab>()?;
                moving.layout_drag?;
                moving.window.clone()
            })
            .flatten();
        let Some(window) = window else {
            return false;
        };
        self.cancel_window_interactions(&window);
        true
    }

    fn can_preview_tile(&self, window: &Window) -> bool {
        self.can_tile(window)
            && (!self.window_is_constrained(window) || self.active_layout_drag(window))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn margins_respect_the_size_of_each_half_and_current_minimum() {
        let area = Rectangle::new((-640, 28).into(), (1281, 675).into());
        let minimum =
            |width| move |size: Size<i32, Logical>| (size.w < width).then_some("minimum_size");
        // At 625 px the extra pixel on the right is needed for the inset.
        assert_eq!(
            Tile::Left.fitted_rect(area, true, minimum(625)),
            Tile::Left.rect(area)
        );
        assert_eq!(
            Tile::Right.fitted_rect(area, true, minimum(625)),
            Rectangle::new((8, 36).into(), (625, 659).into())
        );
        assert_eq!(
            Tile::Left.fitted_rect(area, true, minimum(624)),
            Rectangle::new((-632, 36).into(), (624, 659).into())
        );
    }

    #[test]
    fn disabled_or_oversized_margins_skip_the_inset_check() {
        for (margins, width) in [(false, 1280), (true, 32)] {
            let area = Rectangle::new((0, 0).into(), (width, 720).into());
            assert_eq!(
                Tile::Left.fitted_rect(area, margins, |_| unreachable!()),
                Tile::Left.rect(area)
            );
        }
    }
}
