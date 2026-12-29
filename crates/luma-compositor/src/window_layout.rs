//! Floating, tiled, work-area fill and fullscreen geometry transactions.
use std::{collections::VecDeque, time::Duration};

use smithay::{
    desktop::{space::SpaceElement, Window, WindowSurfaceType},
    output::Output,
    reexports::{
        calloop::timer::{TimeoutAction, Timer},
        wayland_protocols::xdg::shell::server::xdg_toplevel,
        wayland_server::protocol::wl_surface::WlSurface,
    },
    utils::{Logical, Point, Rectangle, Serial, Size},
    wayland::{
        compositor::with_states,
        shell::xdg::{ToplevelState, ToplevelStateSet, ToplevelSurface, XdgToplevelSurfaceData},
    },
    xwayland::xwm::WmWindowType,
};

use crate::{
    grabs::resize_grab::ResizeEdge,
    shell_panel::ShellPanel,
    tiling::{fit_wayland_size, maximize_wayland_size, size_refusal, DragLayout, LayoutDrag, Tile},
    window_placement::LayoutCheckpoint,
    Luma,
};

pub const MENU_BAR_HEIGHT: i32 = 28;
pub const DOCK_MARGIN: i32 = 16;
const TILE_BUFFER_GRACE: Duration = Duration::from_secs(1);

#[derive(Clone, Copy, PartialEq)]
pub(crate) struct WindowFit {
    pub(crate) scale: f64,
    pub(crate) bounds: Rectangle<i32, Logical>,
    translation: Point<f64, Logical>,
}

pub(crate) struct FloatingPosition {
    pub(crate) rect: Rectangle<i32, Logical>,
    pub(crate) clamped_offset: Option<Point<i32, Logical>>,
}

impl WindowFit {
    pub(crate) fn floating(
        window: &Window,
        geometry: Rectangle<i32, Logical>,
        bounds: Rectangle<i32, Logical>,
    ) -> Option<Self> {
        if geometry.size.w <= bounds.size.w && geometry.size.h <= bounds.size.h {
            return None;
        }
        let needs_fit = if let Some(x11) = window.x11_surface() {
            crate::x11_layout::x11_size_refusal(x11, bounds.size) == Some("minimum_size")
        } else {
            let fitted = fit_wayland_size(window, geometry.size, bounds.size)?;
            fitted.w > bounds.size.w || fitted.h > bounds.size.h
        };
        if !needs_fit {
            return None;
        }
        Self::new(geometry, bounds, false)
    }

    fn new(
        window: Rectangle<i32, Logical>,
        bounds: Rectangle<i32, Logical>,
        centered: bool,
    ) -> Option<Self> {
        if window.size.is_empty() || bounds.size.is_empty() {
            return None;
        }
        let window = window.to_f64();
        let output = bounds.to_f64();
        let scale = (output.size.w / window.size.w).min(output.size.h / window.size.h);
        (scale < 1.0).then(|| {
            let slack = output.size - window.size.upscale(scale);
            let origin = if centered {
                output.loc + (slack / 2.0).to_point()
            } else {
                Self::clamp_origin(window.loc, output.loc, slack)
            };
            Self {
                scale,
                bounds,
                translation: origin - window.loc.upscale(scale),
            }
        })
    }

    pub(crate) fn project(self, point: Point<f64, Logical>) -> Point<f64, Logical> {
        point.upscale(self.scale) + self.translation
    }

    pub(crate) fn unproject(self, point: Point<f64, Logical>) -> Point<f64, Logical> {
        (point - self.translation).downscale(self.scale)
    }

    pub(crate) fn source_bounds(self) -> Rectangle<i32, Logical> {
        Rectangle::from_extremities(
            self.unproject(self.bounds.loc.to_f64()).to_i32_ceil(),
            self.unproject((self.bounds.loc + self.bounds.size.to_point()).to_f64())
                .to_i32_floor(),
        )
    }

    fn clamp_origin(
        point: Point<f64, Logical>,
        origin: Point<f64, Logical>,
        slack: Size<f64, Logical>,
    ) -> Point<f64, Logical> {
        Point::from((
            point.x.clamp(origin.x, origin.x + slack.w.max(0.0)),
            point.y.clamp(origin.y, origin.y + slack.h.max(0.0)),
        ))
    }

    fn fit_popup(mut self, geometry: Rectangle<i32, Logical>) -> Self {
        let origin = self.project(geometry.loc.to_f64());
        let bounds = self.bounds.to_f64();
        let slack = bounds.size - geometry.size.to_f64().upscale(self.scale);
        self.translation += Self::clamp_origin(origin, bounds.loc, slack) - origin;
        self
    }

    pub(crate) fn projected_rect(self, rect: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        Rectangle::from_extremities(
            self.project(rect.loc.to_f64()).to_i32_floor(),
            self.project((rect.loc + rect.size.to_point()).to_f64())
                .to_i32_ceil(),
        )
    }
}

fn has_tiled_edge(states: &ToplevelStateSet) -> bool {
    TILED_EDGES.into_iter().any(|edge| states.contains(edge))
}

const TILED_EDGES: [xdg_toplevel::State; 4] = [
    xdg_toplevel::State::TiledLeft,
    xdg_toplevel::State::TiledRight,
    xdg_toplevel::State::TiledTop,
    xdg_toplevel::State::TiledBottom,
];

fn tiled_edges(states: &ToplevelStateSet) -> [bool; 4] {
    TILED_EDGES.map(|edge| states.contains(edge))
}

#[derive(Clone)]
struct LayoutFrame {
    source: ToplevelState,
    source_size: Size<i32, Logical>,
    keeps_source_output: bool,
}

fn layout_mode(states: &ToplevelStateSet) -> (bool, bool) {
    (
        states.contains(xdg_toplevel::State::Maximized),
        states.contains(xdg_toplevel::State::Fullscreen),
    )
}

impl LayoutFrame {
    fn can_reuse_contents(
        &self,
        acknowledged: &ToplevelState,
        current_size: Size<i32, Logical>,
        fill_keeps_origin: impl FnOnce() -> bool,
    ) -> bool {
        let (was_maximized, was_fullscreen) = layout_mode(&self.source.states);
        let (maximized, fullscreen) = layout_mode(&acknowledged.states);
        let edges = tiled_edges(&acknowledged.states);
        self.source.decoration_mode == acknowledged.decoration_mode
            && was_fullscreen == fullscreen
            && tiled_edges(&self.source.states) == edges
            && self.source_size == acknowledged.size.unwrap_or(current_size)
            && (was_maximized == maximized
                || (!fullscreen
                    && edges == [false; 4]
                    && self.source_size == current_size
                    && fill_keeps_origin()))
    }
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
struct LayoutConfigure {
    tile: Option<(Tile, Rectangle<i32, Logical>)>,
    checkpoint: Option<LayoutCheckpoint>,
}

#[derive(Clone, Default)]
pub struct WindowLayout {
    pub maximized: (bool, bool),
    pub fullscreen: bool,
    pub floating: Option<Rectangle<i32, Logical>>,
    pub pending: Option<Serial>,
    pub x11: Option<crate::x11_layout::X11Layout>,
    pub(crate) tile: Option<Tile>,
    configured_tile: Option<(Tile, Rectangle<i32, Logical>)>,
    pub(crate) configured_floating_fit: Option<Rectangle<i32, Logical>>,
    waiting_for_tile_buffer: bool,
    pub(crate) applied_tile: Option<(Tile, Rectangle<i32, Logical>)>,
    pub(crate) drag_restore: Option<LayoutDrag>,
    pub(crate) center_on_commit: bool,
    pub(crate) save_on_commit: bool,
    pub(crate) minimize_on_commit: bool,
    pub(crate) output: Option<Output>,
    pub(crate) transfer_output: Option<Output>,
    pub(crate) fullscreen_transfer: bool,
    layout_frame: Option<LayoutFrame>,
    layout_configures: VecDeque<(Serial, LayoutConfigure)>,
    pub(crate) before_output_fit: Option<Size<i32, Logical>>,
}

impl WindowLayout {
    pub(crate) fn configured_maximized(&self) -> (bool, bool) {
        // Keep the pre-drag mode available for Escape or a cancelled input lease.
        if self.drag_restore.is_some() {
            (false, false)
        } else {
            self.maximized
        }
    }

    fn remember_configure(&mut self, serial: Serial, configure: LayoutConfigure) {
        let previous = self
            .layout_configures
            .back()
            .map_or_else(LayoutConfigure::default, |(_, previous)| *previous);
        if configure != previous {
            self.layout_configures.push_back((serial, configure));
        }
    }

    fn earlier_configure(&mut self, serial: Serial) -> Option<&mut LayoutConfigure> {
        let covered = self
            .layout_configures
            .partition_point(|(sent, _)| *sent <= serial);
        // A retry can attach the correct tile buffer after an initial commit
        // with the same serial. Keep the matching configure until superseded.
        self.layout_configures.drain(..covered.checked_sub(1)?);
        self.layout_configures
            .front_mut()
            .map(|(_, configure)| configure)
    }

    pub fn is_pending(&self) -> bool {
        self.pending.is_some() || self.x11.as_ref().is_some_and(|x11| x11.pending.is_some())
    }

    pub(crate) fn preferred_floating_size(
        &self,
        rect: Rectangle<i32, Logical>,
    ) -> Size<i32, Logical> {
        self.before_output_fit
            .filter(|_| {
                self.is_pending() || self.floating.is_some_and(|target| target.size == rect.size)
            })
            .unwrap_or(rect.size)
    }

    pub(crate) fn retain_floating_preference(&mut self, current: Option<Rectangle<i32, Logical>>) {
        if self.before_output_fit.is_some() {
            self.floating = current.map(|mut rect| {
                rect.size = self.preferred_floating_size(rect);
                rect
            });
            self.pending = None;
            self.before_output_fit = None;
        }
    }

    pub(crate) fn commit_floating_fit(&mut self) {
        // Keep the original rectangle available for Escape and another tile
        // until the drag has actually been released.
        if self.drag_restore.is_some() {
            return;
        }
        if let Some(fit) = self.configured_floating_fit.take() {
            self.before_output_fit = self.floating.map(|rect| rect.size);
            self.floating = Some(fit);
            self.output = None;
        }
    }

    pub(crate) fn finish_released_drag(&mut self, location: Point<i32, Logical>) {
        if !self.drag_restore.is_some_and(|drag| drag.released) {
            return;
        }
        self.drag_restore = None;
        self.output = None;
        if let Some(fit) = self.configured_floating_fit.as_mut() {
            fit.loc = location;
            if let Some(floating) = self.floating.as_mut() {
                floating.loc = location;
            }
        }
    }

    pub(crate) fn restored(
        floating: Rectangle<i32, Logical>,
        maximized: (bool, bool),
        fullscreen: bool,
        tile: Option<Tile>,
    ) -> Self {
        Self {
            floating: Some(floating),
            maximized,
            fullscreen,
            tile,
            ..Self::default()
        }
    }
}

impl Luma {
    /// Geometry commits must not raise a background window. Smithay's
    /// map_element also moves an existing element to the top, so restore the
    /// original elements above it without changing activation or X11 stacking.
    pub fn relocate_window(&mut self, window: &Window, location: Point<i32, Logical>) {
        let above: Vec<_> = self
            .space
            .elements()
            .skip_while(|candidate| *candidate != window)
            .skip(1)
            .cloned()
            .collect();
        self.map_window_with_scale(window, location);
        for above in above {
            self.space.raise_element(&above, false);
        }
    }

    pub fn output_rect(&self) -> Option<Rectangle<i32, Logical>> {
        self.space
            .outputs()
            .next()
            .and_then(|o| self.space.output_geometry(o))
    }

    pub fn work_area(&self) -> Option<Rectangle<i32, Logical>> {
        self.output_work_area(self.space.outputs().next()?)
    }

    pub fn output_work_area(&self, output: &Output) -> Option<Rectangle<i32, Logical>> {
        let mut area = self.space.output_geometry(output)?;
        if self.space.outputs().next() == Some(output) {
            let output_height = area.size.h;
            let menu_bar = self.menu_bar_reservation();
            area.loc.y += menu_bar;
            area.size.h = (area.size.h - menu_bar).max(1);
            if !self.dock_auto_hide {
                let clearance = self.bottom_dock_clearance(area.size.w, output_height);
                area.size.h = (area.size.h - clearance).max(1);
                area = self.inset_dock_sides(area);
            }
        }
        Some(area)
    }

    pub(crate) fn output_at(&self, point: Point<f64, Logical>) -> Option<&Output> {
        self.space.outputs().find(|o| {
            self.space
                .output_geometry(o)
                .is_some_and(|r| r.to_f64().contains(point))
        })
    }

    pub(crate) fn output_for_rect(&self, rect: Rectangle<i32, Logical>) -> Option<&Output> {
        self.space
            .outputs()
            .enumerate()
            .max_by_key(|(index, output)| {
                let overlap = self
                    .space
                    .output_geometry(output)
                    .and_then(|area| area.intersection(rect));
                (
                    overlap.map_or(0, |r| i64::from(r.size.w) * i64::from(r.size.h)),
                    std::cmp::Reverse(*index),
                )
            })
            .map(|(_, output)| output)
    }

    pub(crate) fn output_for_window_rect(
        &self,
        window: &Window,
        rect: Rectangle<i32, Logical>,
    ) -> Option<&Output> {
        let overlap = self.output_for_rect(rect)?;
        let title_output = self.output_at(rect.loc.to_f64()).unwrap_or(overlap);
        // The raw buffer of a fitted floating window may overlap another
        // display more than the one that actually contains its title and frame.
        if title_output != overlap
            && self.supports_floating_fit(window)
            && !self.window_is_constrained(window)
            && self
                .output_work_area(title_output)
                .is_some_and(|area| WindowFit::floating(window, rect, area).is_some())
        {
            return Some(title_output);
        }
        Some(overlap)
    }

    pub(crate) fn window_output(&self, window: &Window) -> Option<&Output> {
        match self.shell_panel(window) {
            Some(ShellPanel::SwitcherPreview) => return self.switcher_output(),
            Some(ShellPanel::Wallpaper) => return self.wallpaper_output(window),
            _ => {}
        }
        // Every remaining choice resolves to a mapped output. With just one,
        // skip the layout lookups and overlap calculation for this window.
        let mut outputs = self.space.outputs();
        let first = outputs.next()?;
        if outputs.next().is_none() {
            return Some(first);
        }
        self.window_layouts
            .get(window)
            .and_then(|layout| layout.output.as_ref())
            .filter(|output| self.space.output_geometry(output).is_some())
            .or_else(|| {
                self.window_store
                    .resize_output(window)
                    .filter(|output| self.space.output_geometry(output).is_some())
            })
            .or_else(|| self.initial_window_placement_output(window))
            .or_else(|| {
                self.retained_geometry(window)
                    .and_then(|rect| self.output_for_window_rect(window, rect))
            })
            .or(Some(first))
    }

    pub(crate) fn window_output_rect(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        self.space.output_geometry(self.window_output(window)?)
    }

    pub(crate) fn window_work_area(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        self.output_work_area(self.window_output(window)?)
            .map(|area| self.ssd_client_area(window, area))
    }

    pub(crate) fn layout_output(&self, window: &Window, layout: &WindowLayout) -> Option<Output> {
        layout
            .transfer_output
            .as_ref()
            .filter(|output| self.space.output_geometry(output).is_some())
            .cloned()
            .or_else(|| self.window_output(window).cloned())
    }

    pub(crate) fn layout_floating_rect(
        &self,
        window: &Window,
        layout: &WindowLayout,
    ) -> Option<Rectangle<i32, Logical>> {
        self.floating_transfer_target(window, layout)
            .map(|target| target.rect)
            .or(layout.floating)
    }

    fn floating_transfer_target(
        &self,
        window: &Window,
        layout: &WindowLayout,
    ) -> Option<FloatingPosition> {
        let rect = layout.floating?;
        let area = self.output_work_area(layout.transfer_output.as_ref()?)?;
        let source = self.window_work_area(window)?;
        Some(self.fit_floating_position(window, rect, area, source.loc))
    }

    pub(crate) fn fit_floating_position(
        &self,
        window: &Window,
        mut rect: Rectangle<i32, Logical>,
        area: Rectangle<i32, Logical>,
        source: Point<i32, Logical>,
    ) -> FloatingPosition {
        let offset = self
            .window_store
            .floating_offset(window)
            .unwrap_or(rect.loc - source);
        let requested = area.loc + offset;
        rect.loc = requested;
        rect.loc = crate::window_state::fit_window_origin(rect, area);
        FloatingPosition {
            rect,
            clamped_offset: (rect.loc != requested).then_some(offset),
        }
    }

    pub(crate) fn restore_floating_position(
        &mut self,
        window: &Window,
        rect: Rectangle<i32, Logical>,
        area: Rectangle<i32, Logical>,
    ) -> Point<i32, Logical> {
        let target = self.fit_floating_position(window, rect, area, area.loc);
        let temporarily_fitted = self.window_layouts.get(window).is_some_and(|layout| {
            layout.configured_floating_fit.is_some()
                || layout
                    .before_output_fit
                    .is_some_and(|preferred| preferred != rect.size)
        });
        // A small buffer can fit the old position before the preferred size
        // arrives. Keep the offset until that larger rectangle also fits.
        if target.clamped_offset.is_some() || !temporarily_fitted {
            self.window_store
                .set_floating_offset(window, target.clamped_offset);
        }
        target.rect.loc
    }

    fn refit_painted_wayland_position(
        &mut self,
        window: &Window,
        top: &ToplevelSurface,
        previous_extent: Option<Size<i32, Logical>>,
    ) {
        if !self.can_restore_floating_position(window) {
            return;
        }
        let Some(location) = self.space.element_location(window) else {
            return;
        };
        let area = if let Some(size) = previous_extent {
            // Keep a client resize on the output that contained its old frame.
            let previous = Rectangle::new(location, size);
            self.output_for_window_rect(window, previous)
                .and_then(|output| self.output_work_area(output))
                .map(|area| self.ssd_client_area(window, area))
                .filter(|area| area.contains_rect(previous))
        } else {
            self.window_work_area(window)
        };
        let Some(area) = area else { return };
        let rect = Rectangle::new(location, window.geometry().size);
        if self
            .fit_floating_position(window, rect, area, area.loc)
            .rect
            .loc
            == location
            || crate::grabs::resize_grab::in_progress(top.wl_surface())
            || self.with_held_floating_move(|_, held| held == window) == Some(true)
        {
            return;
        }
        let location = self.restore_floating_position(window, rect, area);
        self.relocate_window(window, location);
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }

    fn wayland_fill_keeps_origin(
        &self,
        window: &Window,
        layout: &WindowLayout,
        size: Size<i32, Logical>,
    ) -> bool {
        if layout.transfer_output.is_some()
            || layout.drag_restore.is_some()
            || layout.before_output_fit.is_some()
            || !self.supports_floating_fit(window)
        {
            return false;
        }
        let Some(area) = self.window_work_area(window) else {
            return false;
        };
        let target = if layout.maximized == (true, true) {
            area.loc
        } else {
            let Some(floating) = layout.floating else {
                return false;
            };
            self.fit_floating_position(window, Rectangle::new(floating.loc, size), area, area.loc)
                .rect
                .loc
        };
        self.space.element_location(window) == Some(target)
    }

    pub(crate) fn finish_floating_position(
        &mut self,
        window: &Window,
        location: Point<i32, Logical>,
    ) {
        if self
            .window_store
            .floating_offset(window)
            .is_some_and(|offset| {
                self.window_work_area(window)
                    .is_some_and(|area| area.loc + offset == location)
            })
        {
            self.window_store.set_floating_offset(window, None);
        }
    }

    // Keep the source output authoritative until the destination configure commits.
    pub(crate) fn commit_display_transfer(&mut self, window: &Window, layout: &mut WindowLayout) {
        let target = self.floating_transfer_target(window, layout);
        layout.fullscreen_transfer = false;
        if let Some(output) = layout
            .transfer_output
            .take()
            .filter(|output| self.space.output_geometry(output).is_some())
        {
            self.window_placements.cancel_secondary_restore(window);
            if let Some(target) = target {
                layout.floating = Some(target.rect);
                self.window_store
                    .set_floating_offset(window, target.clamped_offset);
            }
            layout.output = Some(output);
        }
        self.window_layouts.insert(window.clone(), layout.clone());
    }

    pub(crate) fn other_display(&self, window: &Window) -> Option<&Output> {
        // On a single-output desktop no window can transfer. Keep the
        // second output available for both the forward and wraparound cases.
        let mut outputs = self.space.outputs().peekable();
        let first = outputs.next()?;
        outputs.peek()?;
        let source = self.window_output(window)?;
        let destination = if first == source {
            outputs.next()?
        } else {
            outputs.find(|output| *output == source)?;
            outputs.next().unwrap_or(first)
        };
        self.can_move_window_to_display(window, destination)
            .then_some(destination)
    }

    pub(crate) fn can_move_window_to_display(&self, window: &Window, destination: &Output) -> bool {
        if !self.supports_toplevel_layout(window)
            || self.is_trusted_portal_window(window)
            || !self.mapped_windows.contains(window)
            || !self.window_workspace_admitted(window)
            || self.window_store.restoring(window).is_some()
            || !(self.minimized_windows.contains_key(window)
                || (self.space.element_location(window).is_some()
                    && self.window_has_buffer(window)))
            || self.modal_target(window) != *window
            || self
                .window_output(window)
                .is_none_or(|source| source == destination)
            || self
                .window_store
                .children(window)
                .any(|child| self.mapped_windows.contains(child))
        {
            return false;
        }
        let layout = self.window_layouts.get(window);
        if layout.is_some_and(|layout| layout.is_pending() || layout.drag_restore.is_some()) {
            return false;
        }
        let Some(area) = self.output_work_area(destination) else {
            return false;
        };
        // In fullscreen the tile is only a restore target. Check its size
        // when leaving fullscreen on the destination.
        layout
            .filter(|layout| !layout.fullscreen)
            .and_then(|layout| layout.tile)
            .is_none_or(|tile| {
                size_refusal(window, self.tile_rect(window, tile, area).size).is_none()
            })
    }

    pub(crate) fn move_to_other_display(&mut self, window: &Window) -> bool {
        let Some(destination) = self.other_display(window).cloned() else {
            return false;
        };
        self.transfer_window_to_display(window, destination)
    }

    pub(crate) fn move_window_to_display(&mut self, window: &Window, destination: Output) -> bool {
        self.can_move_window_to_display(window, &destination)
            && self.transfer_window_to_display(window, destination)
    }

    fn transfer_window_to_display(&mut self, window: &Window, destination: Output) -> bool {
        let Some(current) = self.retained_geometry(window) else {
            return false;
        };
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        layout.retain_floating_preference(Some(current));
        layout.floating.get_or_insert(current);
        self.cancel_window_interactions(window);
        if self.minimized_windows.contains_key(window) {
            return self.transfer_minimized_window(window, layout, destination);
        }
        layout.save_on_commit = true;
        self.begin_display_transfer(window, layout, destination);
        true
    }

    fn transfer_minimized_window(
        &mut self,
        window: &Window,
        mut layout: WindowLayout,
        destination: Output,
    ) -> bool {
        let Some(area) = self.output_work_area(&destination) else {
            return false;
        };
        layout.transfer_output = Some(destination);
        let Some(floating) = self.floating_transfer_target(window, &layout) else {
            return false;
        };
        let location = if layout.fullscreen || layout.maximized == (true, true) {
            area.loc
        } else if let Some(tile) = layout.tile {
            self.tile_rect(window, tile, area).loc
        } else {
            floating.rect.loc
        };
        // A minimized client can have no live buffer. Move its restore target
        // now and let the normal unminimize path configure it on that output.
        layout.save_on_commit = false;
        self.commit_display_transfer(window, &mut layout);
        self.minimized_windows.insert(window.clone(), location);
        self.save_committed_window_layout(window, &layout);
        self.needs_redraw = true;
        true
    }

    pub(crate) fn can_center_window(&self, window: &Window) -> bool {
        self.can_center_with_tiling(window, self.can_tile(window))
    }

    pub(crate) fn can_center_with_tiling(&self, window: &Window, can_tile: bool) -> bool {
        can_tile
            && self.supports_floating_fit(window)
            && !self.window_is_fullscreen(window)
            && !self
                .window_layouts
                .get(window)
                .is_some_and(|layout| layout.is_pending() || layout.drag_restore.is_some())
            && self.window_work_area(window).is_some()
    }

    fn center_window(&mut self, window: &Window) -> bool {
        if !self.can_center_window(window) {
            return false;
        }
        let Some(current) = self.retained_geometry(window) else {
            return false;
        };
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        layout.retain_floating_preference(Some(current));
        layout.floating.get_or_insert(current);
        layout.output = self.window_output(window).cloned();
        layout.maximized = (false, false);
        layout.tile = None;
        layout.center_on_commit = true;
        layout.save_on_commit = true;
        self.cancel_window_interactions(window);
        self.window_store.set_floating_offset(window, None);
        self.window_layouts.insert(window.clone(), layout);
        self.configure_window_layout(window);
        true
    }

    pub(crate) fn arrange_window_pair(
        &mut self,
        window: &Window,
        first: Tile,
        second: Tile,
        companion: Option<u64>,
    ) -> bool {
        if !self.can_center_window(window) {
            return false;
        }
        let Some(output) = self.window_output(window).cloned() else {
            return false;
        };
        let workspace = self.window_workspace(window);
        let Some(other) = self
            .space
            .elements()
            .rev()
            .find(|candidate| {
                *candidate != window
                    && self.can_center_window(candidate)
                    && self.window_workspace(candidate) == workspace
                    && self.window_output(candidate) == Some(&output)
            })
            .filter(|other| {
                companion.is_none_or(|expected| self.window_ids.get(*other) == Some(&expected))
            })
            .cloned()
        else {
            return false;
        };
        let Some(area) = self.output_work_area(&output) else {
            return false;
        };
        let windows = [(window, first), (&other, second)];
        if windows.iter().any(|(window, tile)| {
            size_refusal(window, self.tile_rect(window, *tile, area).size).is_some()
        }) {
            return false;
        }
        let Some((floating, other_floating)) = self
            .retained_geometry(window)
            .zip(self.retained_geometry(&other))
        else {
            return false;
        };
        // Validate both targets before cancelling grabs or sending either configure.
        self.cancel_window_interactions(window);
        self.cancel_window_interactions(&other);
        for ((target, tile), rect) in windows.into_iter().zip([floating, other_floating]) {
            self.arrange_window(target, DragLayout::Tile(tile), rect, Some(output.clone()));
        }
        true
    }

    pub(crate) fn centered_window_origin(
        window: &Window,
        size: Size<i32, Logical>,
        area: Rectangle<i32, Logical>,
    ) -> Point<i32, Logical> {
        let rect = Rectangle::new(area.loc, size);
        let displayed = WindowFit::floating(window, rect, area)
            .map_or(size, |fit| size.to_f64().upscale(fit.scale).to_i32_ceil());
        area.loc + ((area.size - displayed).clamp((0, 0), area.size) / 2).to_point()
    }

    pub(crate) fn begin_display_transfer(
        &mut self,
        window: &Window,
        mut layout: WindowLayout,
        destination: Output,
    ) {
        layout.transfer_output = Some(destination);
        layout.fullscreen_transfer = false;
        self.window_layouts.insert(window.clone(), layout);
        self.configure_window_layout(window);
    }

    fn x11_popup_presentation_parent(&self, window: &Window) -> Option<&Window> {
        let popup = window.x11_surface()?;
        if !popup.is_override_redirect() || popup.window_type() == Some(WmWindowType::Dnd) {
            return None;
        }
        let parent = self.window_store.parent(window)?;
        let surface = parent.x11_surface()?;
        // A shared Wayland connection does not establish X11 client identity.
        // Require the live, verified transient and the same X11 resource owner.
        (crate::x11_layout::x11_can_fit(surface)
            && popup.is_transient_for() == Some(surface.window_id())
            && self
                .window_owners
                .same_client(window, parent, self.xwayland_generation)
            && self.mapped_windows.contains(parent)
            && self.window_workspace_admitted(parent)
            && self.window_on_desktop_scene(parent))
        .then_some(parent)
    }

    fn supports_floating_fit(&self, window: &Window) -> bool {
        if let Some(x11) = window.x11_surface() {
            return crate::x11_layout::x11_can_fit(x11);
        }
        window.toplevel().is_some()
            && !self.is_shell(window)
            && !self.is_trusted_portal_window(window)
            && self.window_store.parent(window).is_none()
    }

    pub(crate) fn has_saved_floating_position(
        &self,
        window: &Window,
        layout: &WindowLayout,
    ) -> bool {
        layout.before_output_fit.is_none()
            && layout.drag_restore.is_none()
            && self.supports_floating_fit(window)
    }

    pub(crate) fn can_restore_floating_position(&self, window: &Window) -> bool {
        self.supports_floating_fit(window)
            && !self.window_is_constrained(window)
            && !self
                .window_layouts
                .get(window)
                .is_some_and(|layout| layout.transfer_output.is_some())
    }

    /// Present an oversized window within the area reserved by its
    /// committed layout. Keep client coordinates and saved geometry separate.
    pub(crate) fn presentation_fit(&self, window: &Window) -> Option<WindowFit> {
        let geometry = self.space.element_geometry(window)?;
        // A host resize moves the Dock before Qt commits its narrower row.
        // Keep the entire old row visible and hit-test it in the same space.
        if self.is_dock(window) && self.dock_edge == crate::dock_visibility::DockEdge::Bottom {
            let output = self.space.output_geometry(self.space.outputs().next()?)?;
            if geometry.size.w > output.size.w - 2 * DOCK_MARGIN
                && !self.shell_popup_open_for(window)
            {
                return WindowFit::new(geometry, self.dock_bounds(output), true);
            }
        }
        if let Some(parent) = self.x11_popup_presentation_parent(window) {
            return Some(self.presentation_fit(parent)?.fit_popup(geometry));
        }
        if window.x11_surface().is_some() {
            if !self.supports_floating_fit(window) || self.window_is_constrained(window) {
                return None;
            }
            return WindowFit::floating(window, geometry, self.window_work_area(window)?);
        }
        window.toplevel()?;
        if self.window_is_fullscreen(window) {
            WindowFit::new(geometry, self.window_output_rect(window)?, true)
        } else if self.window_is_maximized(window) {
            WindowFit::new(geometry, self.window_work_area(window)?, true)
        } else {
            if !self.supports_floating_fit(window) || self.window_tile(window).is_some() {
                return None;
            }
            WindowFit::floating(window, geometry, self.window_work_area(window)?)
        }
    }

    /// Resize an ordinary mapped window when its output changes. Remember the
    /// original size while the output still constrains it, without checkpointing a temporary size.
    pub(crate) fn reflow_floating_window(&mut self, window: &Window) -> bool {
        self.reflow_floating_window_from(window, None)
    }

    pub(crate) fn reflow_floating_window_from(
        &mut self,
        window: &Window,
        before_fit: Option<Size<i32, Logical>>,
    ) -> bool {
        let x11 = window.x11_surface();
        let eligible = if let Some(top) = window.toplevel() {
            top.parent().is_none()
        } else {
            x11.is_some_and(crate::x11_layout::x11_can_fit)
                && !self.x11_geometry_grab_active(window)
        };
        if !eligible
            || self.is_shell(window)
            || self.is_trusted_portal_window(window)
            || !self.mapped_windows.contains(window)
            || self.window_is_constrained(window)
        {
            return false;
        }
        if window
            .toplevel()
            .is_some_and(|top| crate::grabs::resize_grab::defer_output_reflow(top.wl_surface()))
        {
            return false;
        }
        let Some(rect) = self.retained_geometry(window) else {
            return false;
        };
        let Some(area) = self.window_work_area(window) else {
            return false;
        };
        let previous = self.window_layouts.get(window);
        if previous.is_some_and(|layout| layout.before_output_fit.is_none()) {
            return false;
        }
        let pending = previous.is_some_and(WindowLayout::is_pending);
        let last_target = previous.and_then(|layout| layout.floating);
        let preferred_geometry = Rectangle::new(rect.loc, before_fit.unwrap_or(rect.size));
        let preferred = previous.map_or(preferred_geometry.size, |layout| {
            layout.preferred_floating_size(preferred_geometry)
        });
        let target = if let Some(surface) = x11 {
            crate::x11_layout::fit_x11_size(surface, preferred, area.size).unwrap_or(rect.size)
        } else if let Some(size) = fit_wayland_size(window, preferred, area.size) {
            size
        } else {
            return false;
        };
        let mut new_rect = Rectangle::new(rect.loc, target);
        let x11_needs_move = if let Some(surface) = x11 {
            let fitted = self.fit_floating_position(window, new_rect, area, area.loc);
            if let Some(offset) = fitted.clamped_offset {
                self.window_store.set_floating_offset(window, Some(offset));
            }
            new_rect = fitted.rect;
            surface.geometry().loc != new_rect.loc
        } else {
            false
        };
        if target == rect.size && !pending && !x11_needs_move {
            if preferred == target {
                self.cancel_output_fit(window);
            } else if last_target.is_none_or(|last| last.size != rect.size) {
                let layout = self.window_layouts.entry(window.clone()).or_default();
                layout.floating = Some(rect);
                layout.before_output_fit = Some(preferred);
            }
            return false;
        }
        if last_target
            .is_some_and(|last| last.size == target && (x11.is_none() || last.loc == new_rect.loc))
        {
            return false;
        }
        let mut layout = previous.cloned().unwrap_or_default();
        layout.floating = Some(new_rect);
        layout.before_output_fit = Some(preferred);
        if let Some(output) = self.window_store.resize_output(window) {
            layout.output = Some(output.clone());
        }
        self.window_layouts.insert(window.clone(), layout);
        self.configure_window_layout(window);
        true
    }

    pub(crate) fn cancel_output_fit(&mut self, window: &Window) -> bool {
        let is_fit = self
            .window_layouts
            .get(window)
            .is_some_and(|layout| layout.before_output_fit.is_some());
        if is_fit {
            self.window_layouts.remove(window);
        }
        is_fit
    }

    pub fn window_is_maximized(&self, window: &Window) -> bool {
        self.presented_wayland_states(window)
            .is_some_and(|states| states.contains(xdg_toplevel::State::Maximized))
            || self.x11_applied_layout(window).0 == (true, true)
    }

    pub fn window_is_fullscreen(&self, window: &Window) -> bool {
        self.presented_wayland_states(window)
            .is_some_and(|states| states.contains(xdg_toplevel::State::Fullscreen))
            || self.x11_applied_layout(window).1
    }

    fn presented_wayland_states(&self, window: &Window) -> Option<ToplevelStateSet> {
        let top = window.toplevel()?;
        Some(
            self.window_layouts
                .get(window)
                .and_then(|layout| layout.layout_frame.as_ref())
                .map_or_else(
                    || top.current_state().states,
                    |frame| frame.source.states.clone(),
                ),
        )
    }

    pub(crate) fn fullscreen_ancestor<'a>(&'a self, window: &'a Window) -> Option<&'a Window> {
        self.window_store
            .ancestors_inclusive(window)
            .find(|candidate| self.window_is_fullscreen(candidate))
    }

    pub fn window_is_constrained(&self, window: &Window) -> bool {
        self.window_layouts.get(window).is_some_and(|s| {
            s.maximized.0
                || s.maximized.1
                || s.fullscreen
                || s.tile.is_some()
                || s.applied_tile.is_some()
                || s.drag_restore.is_some()
        }) || self.window_is_maximized(window)
            || self.x11_applied_layout(window).0 != (false, false)
            || self.window_is_fullscreen(window)
    }

    pub fn window_tile(&self, window: &Window) -> Option<Tile> {
        if window.x11_surface().is_none()
            && !self
                .presented_wayland_states(window)
                .as_ref()
                .is_some_and(has_tiled_edge)
        {
            return None;
        }
        self.window_layouts
            .get(window)?
            .applied_tile
            .map(|(tile, _)| tile)
    }

    pub fn tile_refusal(&self, window: &Window, tile: Tile) -> Option<&'static str> {
        self.tile_refusals(window)(tile)
    }

    fn can_drag_from_layout(&self, window: &Window) -> bool {
        self.window_layouts.get(window).is_some_and(|layout| {
            layout.floating.is_some()
                && !layout.is_pending()
                && layout.drag_restore.is_none()
                && !layout.fullscreen
                && !self.window_is_fullscreen(window)
                && (self.window_tile(window).is_some()
                    || (layout.maximized == (true, true) && self.window_is_maximized(window)))
        }) && self.can_tile(window)
    }

    pub(crate) fn new_layout_drag(
        &self,
        window: &Window,
        pointer: Point<f64, Logical>,
        rect: Rectangle<i32, Logical>,
    ) -> Option<LayoutDrag> {
        if !self.can_drag_from_layout(window) {
            return None;
        }
        let anchor = if self.window_is_maximized(window) {
            // A large maximized buffer can be fitted to a smaller displayed frame.
            self.presentation_fit(window)
                .map_or(rect, |fit| fit.projected_rect(rect))
        } else {
            rect
        };
        // The press on an SSD is above client y=0. Keep that negative
        // offset when detaching a maximized or tiled window.
        let height = crate::xdg_decoration::frame_rect(self, window).map_or(0, |bar| bar.size.h);
        Some(LayoutDrag::new(pointer, anchor, height))
    }

    pub fn active_layout_drag(&self, window: &Window) -> bool {
        self.window_layouts
            .get(window)
            .and_then(|layout| layout.drag_restore)
            .is_some_and(|drag| !drag.released)
    }

    pub fn begin_layout_drag(&mut self, window: &Window, drag: LayoutDrag) -> bool {
        if !self.can_drag_from_layout(window) {
            return false;
        }
        self.window_layouts.get_mut(window).unwrap().drag_restore = Some(drag);
        self.configure_window_layout(window);
        true
    }

    pub fn move_layout_drag(&mut self, window: &Window, position: Point<f64, Logical>) {
        let Some(layout) = self.window_layouts.get_mut(window) else {
            return;
        };
        let Some(drag) = layout.drag_restore.as_mut() else {
            return;
        };
        drag.pointer = position;
        let location = drag.location(window.geometry().size);
        if !layout.is_pending() && self.space.element_location(window) != Some(location) {
            if window.x11_surface().is_some() {
                self.configure_x11_layout(window);
            } else {
                self.relocate_window(window, location);
                self.needs_redraw = true;
            }
        }
    }

    pub fn finish_layout_drag(&mut self, window: &Window, keep_floating: bool) {
        let location = self.space.element_location(window);
        let Some(layout) = self.window_layouts.get_mut(window) else {
            return;
        };
        let Some(drag) = layout.drag_restore.as_mut() else {
            return;
        };
        if drag.released {
            return;
        }
        if keep_floating {
            self.window_store.set_floating_offset(window, None);
            drag.released = true;
            layout.tile = None;
            layout.maximized = (false, false);
            if layout.is_pending() {
                layout.save_on_commit = true;
            } else if let Some(location) =
                location.filter(|_| layout.configured_floating_fit.is_some())
            {
                layout.finish_released_drag(location);
                let saved = layout.clone();
                layout.commit_floating_fit();
                self.save_committed_window_layout(window, &saved);
            } else {
                self.window_layouts.remove(window);
                self.save_window_placement(window);
            }
        } else {
            layout.drag_restore = None;
            self.configure_window_layout(window);
        }
    }

    /// Also called inside the pointer grab, so this must not re-enter the seat
    /// or cancel the grab. The caller has already ended its interaction.
    pub(crate) fn arrange_window(
        &mut self,
        window: &Window,
        arrangement: DragLayout,
        floating: Rectangle<i32, Logical>,
        output: Option<Output>,
    ) {
        let output = output.or_else(|| self.window_output(window).cloned());
        let layout = self.window_layouts.entry(window.clone()).or_default();
        layout.output = output;
        layout.retain_floating_preference(Some(floating));
        layout.floating.get_or_insert(floating);
        let (tile, maximized) = match arrangement {
            DragLayout::Tile(tile) => (Some(tile), (false, false)),
            DragLayout::Fill => (None, (true, true)),
        };
        layout.tile = tile;
        layout.drag_restore = None;
        layout.center_on_commit = false;
        layout.maximized = maximized;
        layout.save_on_commit = true;
        self.configure_window_layout(window);
    }

    /// A configure is sent even for repeated requests, as required by xdg-shell.
    pub fn set_window_layout(&mut self, window: &Window, command: &str) -> bool {
        self.set_window_layout_on_output(window, command, None)
    }

    pub(crate) fn set_window_layout_on_output(
        &mut self,
        window: &Window,
        command: &str,
        output: Option<Output>,
    ) -> bool {
        if command == "move_to_other_display" {
            return self.move_to_other_display(window);
        }
        if command == "center" {
            return self.center_window(window);
        }
        if window
            .x11_surface()
            .is_some_and(|x| x.is_override_redirect())
            || self.is_shell(window)
            || self.output_rect().is_none()
            || (command == "maximize" && crate::tiling::fixed_size(window))
        {
            return false;
        }
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        let awaiting_initial_commit = window
            .toplevel()
            .is_some_and(|top| !top.is_initial_configure_sent());
        layout.retain_floating_preference(self.retained_geometry(window));
        layout.drag_restore = None;
        layout.center_on_commit = false;
        if let Some(tile) = Tile::from_command(command) {
            if !self.can_tile(window)
                || layout.fullscreen
                || layout.is_pending()
                || self.tile_refusal(window, tile).is_some()
            {
                return false;
            }
            let Some(floating) = self.retained_geometry(window) else {
                return false;
            };
            self.cancel_window_interactions(window);
            self.arrange_window(window, DragLayout::Tile(tile), floating, None);
            return true;
        }
        match command {
            "maximize" => {
                layout.maximized = (true, true);
                layout.tile = None;
            }
            "unmaximize" => layout.maximized = (false, false),
            "fullscreen" => {
                layout.fullscreen = true;
                // A user-initiated display move retains its destination.
                if let Some(output) = output.filter(|output| {
                    (layout.transfer_output.is_none() || layout.fullscreen_transfer)
                        && self.space.output_geometry(output).is_some()
                }) {
                    layout.transfer_output = (awaiting_initial_commit
                        || self.window_output(window) != Some(&output))
                    .then_some(output);
                    layout.fullscreen_transfer = layout.transfer_output.is_some();
                }
            }
            "unfullscreen" => {
                layout.fullscreen = false;
                if layout.fullscreen_transfer {
                    layout.transfer_output = None;
                    layout.fullscreen_transfer = false;
                }
            }
            "untile" if layout.tile.is_some() && !layout.fullscreen => layout.tile = None,
            _ => return false,
        }
        if (layout.maximized.0 || layout.maximized.1 || layout.fullscreen)
            && layout.floating.is_none()
            && (self.mapped_windows.contains(window) || window.x11_surface().is_some())
        {
            layout.floating = self.retained_geometry(window);
        }
        if layout.output.is_none() && !awaiting_initial_commit {
            layout.output = self.window_output(window).cloned();
        }
        self.cancel_window_interactions(window);
        layout.save_on_commit = true;
        self.window_layouts.insert(window.clone(), layout);
        self.configure_window_layout(window);
        true
    }

    pub fn configure_window_layout(&mut self, window: &Window) {
        if window.x11_surface().is_some() {
            self.configure_x11_layout(window);
            return;
        }
        if let Some(top) = window
            .toplevel()
            .filter(|top| top.is_initial_configure_sent())
        {
            self.update_window_scale(window);
            self.send_wayland_layout(window, top);
        }
    }

    pub(crate) fn configure_initial_window_layout(
        &mut self,
        window: &Window,
        top: &ToplevelSurface,
    ) {
        // Size the authenticated Dock on its first configure. The fallback
        // Dock role also matches Shell surfaces whose title is still unset.
        if self.shell_title_matches(window, "Luma") {
            if let Some(output) = self.output_rect() {
                let size = self.dock_bounds(output).size;
                top.with_pending_state(|state| state.size = Some(size));
            }
            return;
        }
        let output = self.window_output(window).cloned();
        if let Some(layout) = self.window_layouts.get_mut(window) {
            // A fitted saved floating window already has an initial size.
            if layout.before_output_fit.is_some() && !layout.save_on_commit {
                return;
            }
            if !layout.fullscreen
                && layout.maximized == (false, false)
                && layout.tile.is_none()
                && layout.floating.is_none()
            {
                self.window_layouts.remove(window);
                return;
            }
            // A saved placement can identify the source display only at the
            // initial commit, once the client has set its app ID and title.
            layout.output = output;
            if layout.fullscreen_transfer && layout.transfer_output == layout.output {
                layout.transfer_output = None;
                layout.fullscreen_transfer = false;
            }
            self.send_wayland_layout(window, top);
        }
    }

    fn send_wayland_layout(&mut self, window: &Window, top: &ToplevelSurface) {
        let Some(mut layout) = self.window_layouts.get(window).cloned() else {
            return;
        };
        let output = self.layout_output(window, &layout);
        let outer_area = output
            .as_ref()
            .and_then(|output| self.output_work_area(output));
        let work_area = outer_area.map(|area| {
            crate::xdg_decoration::client_area(
                area,
                crate::xdg_decoration::requested_height(self, window),
            )
        });
        let floating = self.layout_floating_rect(window, &layout);
        let mut configured_tile = None;
        let mut configured_floating_fit = None;
        let maximized = layout.configured_maximized() == (true, true);
        let rect = if layout.fullscreen {
            output
                .as_ref()
                .and_then(|output| self.space.output_geometry(output))
        } else if maximized {
            work_area.map(|mut area| {
                let scale = output
                    .as_ref()
                    .map_or(1.0, |output| output.current_scale().fractional_scale());
                let limit = Size::<i32, Logical>::from(self.output_max_size)
                    .to_f64()
                    .downscale(scale)
                    .to_i32_floor();
                area.size = maximize_wayland_size(window, area.size, limit);
                area
            })
        } else {
            if let Some(tile) = layout.tile.filter(|_| layout.drag_restore.is_none()) {
                configured_tile = outer_area
                    .map(|area| self.tile_rect(window, tile, area))
                    .filter(|rect| size_refusal(window, rect.size).is_none())
                    .map(|rect| (tile, rect));
                if configured_tile.is_none() {
                    layout.tile = None;
                }
            }
            if configured_tile.is_none()
                && layout.before_output_fit.is_none()
                && top.parent().is_none()
                && self.mapped_windows.contains(window)
            {
                configured_floating_fit = floating.zip(work_area).and_then(|(mut rect, area)| {
                    let size = fit_wayland_size(window, rect.size, area.size)?;
                    if size == rect.size {
                        return None;
                    }
                    rect.size = size;
                    Some(rect)
                });
            }
            configured_tile
                .map(|(_, rect)| rect)
                .or(configured_floating_fit)
                .or(floating)
        };
        let tile = configured_tile.map(|(tile, _)| tile);
        let edges = [
            matches!(
                tile,
                Some(Tile::Left | Tile::Top | Tile::Bottom | Tile::TopLeft | Tile::BottomLeft)
            ),
            matches!(
                tile,
                Some(Tile::Right | Tile::Top | Tile::Bottom | Tile::TopRight | Tile::BottomRight)
            ),
            matches!(
                tile,
                Some(Tile::Left | Tile::Right | Tile::Top | Tile::TopLeft | Tile::TopRight)
            ),
            matches!(
                tile,
                Some(
                    Tile::Left | Tile::Right | Tile::Bottom | Tile::BottomLeft | Tile::BottomRight
                )
            ),
        ];
        if self.mapped_windows.contains(window) {
            let source = top.current_state();
            let current_size = window.geometry().size;
            let source_size = source.size.unwrap_or(current_size);
            let size_changes = source_size != rect.map_or(current_size, |target| target.size);
            let moving = layout.transfer_output.is_some();
            let mode_changes = layout_mode(&source.states) != (maximized, layout.fullscreen);
            let edges_change = tiled_edges(&source.states) != edges;
            if layout.layout_frame.is_some()
                || moving
                || mode_changes
                || edges_change
                || size_changes
            {
                let frame = layout.layout_frame.get_or_insert(LayoutFrame {
                    source,
                    source_size,
                    keeps_source_output: false,
                });
                // Superseding or canceling a transfer keeps the source output
                // authoritative until the replacement configure is applied.
                frame.keeps_source_output |= moving;
            }
        }
        top.with_pending_state(|state| {
            if maximized {
                state.states.set(xdg_toplevel::State::Maximized);
            } else {
                state.states.unset(xdg_toplevel::State::Maximized);
            }
            if layout.fullscreen {
                state.states.set(xdg_toplevel::State::Fullscreen);
            } else {
                state.states.unset(xdg_toplevel::State::Fullscreen);
            }
            for (flag, tiled) in TILED_EDGES.into_iter().zip(edges) {
                if tiled {
                    state.states.set(flag);
                } else {
                    state.states.unset(flag);
                }
            }
            state.states.unset(xdg_toplevel::State::Resizing);
            state.size = rect.map(|r| r.size);
        });
        let serial = crate::gtk_shell::send_configure(top);
        layout.pending = Some(serial);
        layout.configured_tile = configured_tile;
        layout.configured_floating_fit = configured_floating_fit;
        layout.waiting_for_tile_buffer = false;
        let checkpoint = if layout.save_on_commit
            && !layout.center_on_commit
            && self.owns_window_placement(window)
        {
            LayoutCheckpoint::for_layout(&layout)
        } else {
            None
        };
        layout.remember_configure(
            serial,
            LayoutConfigure {
                tile: configured_tile,
                checkpoint,
            },
        );
        self.window_layouts.insert(window.clone(), layout);
        self.needs_redraw = true;
    }

    pub fn apply_window_layout(
        &mut self,
        window: &Window,
        root_contents_committed: bool,
        previous_extent: Option<Size<i32, Logical>>,
    ) {
        if window.x11_surface().is_some() {
            self.apply_x11_layout(window);
            return;
        }
        let Some(top) = window.toplevel() else { return };
        let Some(mut layout) = self.window_layouts.get(window).cloned() else {
            // A floating client can grow its own buffer without a layout configure.
            if previous_extent.is_some() {
                self.refit_painted_wayland_position(window, top, previous_extent);
            }
            return;
        };
        if self.tile_margins
            && layout.drag_restore.is_none()
            && layout.configured_tile.is_some_and(|(tile, rect)| {
                self.layout_output(window, &layout)
                    .and_then(|output| self.output_work_area(&output))
                    .is_some_and(|area| self.tile_rect(window, tile, area) != rect)
            })
        {
            // A client can commit new size hints after accepting its tile.
            self.send_wayland_layout(window, top);
            return;
        }
        if layout.before_output_fit.is_some() && layout.pending.is_none() {
            // A client can complete the fit with a cropped frame and expand
            // its viewport on a later commit without another configure.
            if root_contents_committed {
                self.refit_painted_wayland_position(window, top, None);
            }
            return;
        }
        let (current, acknowledged) = with_states(top.wl_surface(), |states| {
            let attributes = states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .unwrap()
                .lock()
                .unwrap();
            (attributes.current_serial, attributes.current.clone())
        });
        // A client may commit an older configure before acknowledging the most
        // recent request. Present that committed state with its correct geometry
        // while retaining the newer transaction as pending.
        let latest_committed = layout
            .pending
            .is_none_or(|pending| current.is_some_and(|current| current >= pending));
        let transferring = layout.transfer_output.is_some();
        let keeps_source_output = layout
            .layout_frame
            .as_ref()
            .is_some_and(|frame| frame.keeps_source_output);
        if (transferring || keeps_source_output) && !latest_committed {
            return;
        }
        let size = window.geometry().size;
        if !self.window_has_buffer(window) {
            return;
        }
        if latest_committed
            && layout
                .configured_tile
                .is_some_and(|(_, rect)| rect.size != size)
        {
            // A matching configure can be acknowledged with the old
            // buffer still attached. Geometry is clipped to that buffer,
            // so allow the render pipeline to supply the new buffer.
            if let Some(serial) = layout.pending {
                if layout.waiting_for_tile_buffer {
                    return;
                }
                let target = window.clone();
                if self
                    .loop_handle
                    .insert_source(
                        Timer::from_duration(TILE_BUFFER_GRACE),
                        move |_, _, state| {
                            if let Some(current) = state.window_layouts.get_mut(&target) {
                                if current.pending == Some(serial)
                                    && current.waiting_for_tile_buffer
                                {
                                    current.tile = None;
                                    state.configure_window_layout(&target);
                                }
                            }
                            TimeoutAction::Drop
                        },
                    )
                    .is_ok()
                {
                    layout.waiting_for_tile_buffer = true;
                    self.window_layouts.insert(window.clone(), layout);
                    return;
                }
            }
            layout.tile = None;
            self.window_layouts.insert(window.clone(), layout);
            self.configure_window_layout(window);
            return;
        }
        if let Some(frame) = layout
            .layout_frame
            .as_ref()
            .filter(|_| !root_contents_committed)
        {
            let scale_changes = self
                .window_output(window)
                .zip(layout.transfer_output.as_ref())
                .is_some_and(|(source, destination)| {
                    self.space.output_geometry(destination).is_some()
                        && source.current_scale().fractional_scale()
                            != destination.current_scale().fractional_scale()
                });
            if !latest_committed
                || scale_changes
                || !frame.can_reuse_contents(&acknowledged, size, || {
                    self.wayland_fill_keeps_origin(window, &layout, size)
                })
            {
                return;
            }
        }
        let layout_committed = latest_committed && layout.pending.is_some();
        let remember = layout_committed && layout.save_on_commit;
        let mut earlier_checkpoint = None;
        if latest_committed {
            layout.applied_tile = layout.configured_tile;
            layout.pending = None;
            layout.waiting_for_tile_buffer = false;
            layout.layout_configures.clear();
        } else if root_contents_committed {
            let stored = self.window_layouts.get_mut(window).unwrap();
            if let Some(configure) = current.and_then(|serial| stored.earlier_configure(serial)) {
                let tile = configure
                    .tile
                    .filter(|_| has_tiled_edge(&acknowledged.states));
                if tile.is_some_and(|(_, target)| target.size != size) {
                    return;
                }
                earlier_checkpoint = configure.checkpoint.take();
                layout.applied_tile = tile;
                stored.applied_tile = tile;
            }
        }
        if let Some(mut frame) = layout.layout_frame.take() {
            if !latest_committed {
                // The client drew for an earlier same-output configure.
                // Compare subsequent commits against what is now presented.
                frame.source_size = acknowledged.size.unwrap_or(size);
                frame.source = acknowledged;
                layout.layout_frame = Some(frame);
            }
            self.window_layouts.get_mut(window).unwrap().layout_frame = layout.layout_frame.clone();
        }
        if transferring {
            self.commit_display_transfer(window, &mut layout);
        }
        let location = if self.window_is_fullscreen(window) {
            self.window_output_rect(window)
                .map(|r| r.loc + Point::from(((r.size.w - size.w) / 2, (r.size.h - size.h) / 2)))
        } else if self.window_is_maximized(window) {
            self.window_work_area(window).map(|r| r.loc)
        } else if let Some(drag) = layout.drag_restore {
            layout
                .applied_tile
                .filter(|_| has_tiled_edge(&top.current_state().states))
                .map(|(_, rect)| rect.loc)
                .or_else(|| latest_committed.then(|| drag.location(size)))
        } else if let Some((_, rect)) = layout.applied_tile {
            has_tiled_edge(&top.current_state().states).then_some(rect.loc)
        } else if layout.center_on_commit {
            latest_committed
                .then(|| self.window_work_area(window))
                .flatten()
                .map(|area| Self::centered_window_origin(window, size, area))
        } else if !latest_committed && layout.configured_tile.is_some() {
            // An older floating commit must not move a dragged window back
            // to its original location before the tile configure is applied.
            None
        } else if layout.before_output_fit.is_some() {
            self.space.element_location(window).map(|loc| {
                if latest_committed && self.can_restore_floating_position(window) {
                    if let Some(area) = self.window_work_area(window) {
                        return self.restore_floating_position(
                            window,
                            Rectangle::new(loc, size),
                            area,
                        );
                    }
                }
                self.clamp_window_location(window, loc)
            })
        } else {
            layout.floating.map(|rect| {
                if transferring {
                    if let Some(area) = self.window_work_area(window) {
                        return crate::window_state::fit_window_origin(
                            Rectangle::new(rect.loc, size),
                            area,
                        );
                    }
                } else if latest_committed && self.supports_floating_fit(window) {
                    if let Some(area) = self.window_work_area(window) {
                        return self.restore_floating_position(
                            window,
                            Rectangle::new(rect.loc, size),
                            area,
                        );
                    }
                }
                self.clamp_window_location(window, rect.loc)
            })
        };
        let old_origin = self.space.element_location(window);
        if let Some(location) = location {
            if let Some(retained) = self
                .minimized_windows
                .get_mut(window)
                .or_else(|| self.window_store.unmapped_mut(window))
            {
                *retained = location;
            } else if self.space.element_location(window).is_some() {
                self.relocate_window(window, location);
            }
            if latest_committed {
                layout.finish_released_drag(location);
                if layout.center_on_commit {
                    if let Some(floating) = layout.floating.as_mut() {
                        floating.loc = location;
                    }
                    if let Some(fitted) = layout.configured_floating_fit.as_mut() {
                        fitted.loc = location;
                    }
                }
            }
        }
        if latest_committed {
            layout.center_on_commit = false;
        }
        if remember {
            self.save_committed_window_layout(window, &layout);
            layout.save_on_commit = false;
        } else if let Some(checkpoint) = earlier_checkpoint {
            self.save_presented_layout_checkpoint(window, checkpoint);
        }
        if latest_committed {
            layout.commit_floating_fit();
        }
        if latest_committed
            && layout.maximized == (false, false)
            && !layout.fullscreen
            && layout.tile.is_none()
            && layout.before_output_fit.is_none_or(|preferred| {
                size == preferred
                    && layout
                        .floating
                        .is_some_and(|target| target.size == preferred)
            })
        {
            self.window_layouts.remove(window);
        } else if latest_committed {
            self.window_layouts.insert(window.clone(), layout);
        }
        if layout_committed {
            // A transfer can change the assigned output without changing the
            // rectangle's dominant overlap, or before the relocation sees it.
            self.update_window_scale(window);
        }
        self.layout_shell();
        let moved = old_origin != self.space.element_location(window);
        self.refresh_layout_pointer(moved.then_some(window));
        self.needs_redraw = true;
    }

    pub fn is_window_descendant(&self, window: &Window, ancestor: &Window) -> bool {
        self.window_store
            .ancestors_inclusive(window)
            .any(|candidate| candidate == ancestor)
    }

    fn desktop_items_revealed_on(&self, output: &Output) -> bool {
        self.space.outputs().next() == Some(output) && self.desktop_items_keyboard_active()
    }

    /// Only the foreground application's fullscreen tree replaces the desktop.
    pub fn foreground_fullscreen_on(&self, output: &Output) -> Option<Window> {
        self.foreground_fullscreen_omitting(output, |_| false)
    }

    pub(crate) fn foreground_fullscreen_omitting(
        &self,
        output: &Output,
        omits: impl Fn(&Window) -> bool,
    ) -> Option<Window> {
        if self.workspaces.desktop_shown || self.desktop_items_revealed_on(output) {
            return None;
        }
        let top = self.space.elements().rfind(|w| {
            !self.is_shell(w)
                && !omits(w)
                && self.window_workspace_admitted(w)
                && self.on_current_workspace(w)
                && self.grouped_work_contains(w)
                && !w.x11_surface().is_some_and(|x| x.is_override_redirect())
                && self.mapped_windows.contains(*w)
                && {
                    let root = self.fullscreen_ancestor(w).unwrap_or(w);
                    !omits(root) && self.window_output(root) == Some(output)
                }
        })?;
        self.fullscreen_ancestor(top).cloned()
    }

    pub fn window_is_presented(&self, window: &Window) -> bool {
        self.space.outputs().any(|output| {
            let fullscreen = self.foreground_fullscreen_on(output);
            self.window_is_presented_on(window, output, fullscreen.as_ref())
        })
    }

    pub(crate) fn desktop_items_popup_on(
        &self,
        output: &Output,
        fullscreen: Option<&Window>,
    ) -> Option<(&Window, &WlSurface)> {
        let (root, popup) = self.active_shell_popup()?;
        self.space.elements().find_map(|window| {
            (window
                .toplevel()
                .is_some_and(|top| top.wl_surface() == root)
                && self.is_desktop_items(window)
                && self.window_is_presented_on(window, output, fullscreen))
            .then_some((window, popup))
        })
    }

    pub(crate) fn window_is_presented_on(
        &self,
        window: &Window,
        output: &Output,
        fullscreen: Option<&Window>,
    ) -> bool {
        // The Shell registration and title are stable for this decision.
        // Resolve them here, never from a role supplied by the caller.
        let panel = self.shell_panel(window);
        let on_primary = || self.space.outputs().next() == Some(output);
        let mapped = || {
            self.mapped_windows.contains(window)
                && self.space.element_location(window).is_some()
                && self.window_has_buffer(window)
        };
        match panel {
            Some(ShellPanel::ScreenKeyboard) => {
                return self.screen_keyboard_visible() && on_primary() && mapped()
            }
            Some(ShellPanel::Overview) => {
                return self.overview.scene.is_some() && on_primary() && mapped()
            }
            Some(ShellPanel::Notification) => return on_primary() && mapped(),
            Some(ShellPanel::ScreenSharing) => {
                return self.screencast.shared_output() == Some(output) && mapped()
            }
            // Never present a stale preview while Qt withdraws the overlay.
            Some(ShellPanel::SwitcherPreview) => {
                return self.switcher.active
                    && self.switcher.keyboard
                    && self.switcher_output() == Some(output)
                    && mapped()
            }
            Some(ShellPanel::WorkRailStatus) => {
                return self.work_rail_status_visible_on(output) && mapped()
            }
            _ => (),
        }
        let dock = panel == Some(ShellPanel::Dock);
        let wallpaper = panel == Some(ShellPanel::Wallpaper);
        let fit = self.presentation_fit(window);
        let fullscreen_dock = dock
            && fullscreen.is_some_and(|full| self.fullscreen_dock_admitted(window, output, full));
        let menu_bar = panel == Some(ShellPanel::MenuBar);
        let exposed_menu_bar = menu_bar && self.menu_bar_admitted(window, output, fullscreen);
        self.window_workspace_admitted(window)
            && self.window_on_desktop_scene(window)
            && (!menu_bar || exposed_menu_bar)
            && (!self.dock_auto_hide || !dock || fullscreen_dock || self.dock_admitted(window))
            && (!wallpaper || self.wallpaper_output(window) == Some(output))
            // A client can attach a wider buffer than the fullscreen configure.
            // Use the assigned output for both scene composition and hit testing.
            && self
                .fullscreen_ancestor(window)
                .is_none_or(|full| self.window_output(full) == Some(output))
            && fit.is_none_or(|_| {
                let owner = self.x11_popup_presentation_parent(window).unwrap_or(window);
                self.window_output(owner) == Some(output)
            })
            && (!self.desktop_items_revealed_on(output)
                || (self.is_shell(window)
                    && (!panel.is_some_and(ShellPanel::content_dialog) || panel == Some(ShellPanel::DesktopOpenWith))))
            && mapped()
            && (self.space.outputs().nth(1).is_none()
                || self
                    .space
                    .element_bbox(window)
                    .zip(self.space.output_geometry(output))
                    .is_some_and(|(geometry, area)| {
                        fit.map_or(geometry, |fit| fit.projected_rect(geometry)).overlaps(area)
                    }))
            && fullscreen.is_none_or(|full| {
                self.is_window_descendant(window, full)
                    || fullscreen_dock
                    || exposed_menu_bar
                    || (self.overview.scene.is_some() && wallpaper)
                    || panel.is_some_and(ShellPanel::content_dialog)
                    || self.is_trusted_portal_window(window)
                    || ((self.switcher.active || self.dock_keyboard_active())
                        && self.is_shell(window)
                        && !panel.is_some_and(ShellPanel::background))
            })
    }

    pub fn window_under(&self, pos: Point<f64, Logical>) -> Option<(&Window, Point<i32, Logical>)> {
        self.window_hit(pos, false)
            .map(|(window, location, _)| (window, location))
    }

    pub(crate) fn frame_resize_border_at(
        &self,
        pos: Point<f64, Logical>,
    ) -> Option<(&Window, ResizeEdge)> {
        if (self.xdisplay.is_none() && self.ssd_windows.is_empty())
            || self.overview.scene.is_some()
            || self.switcher.active
            || self.screen_keyboard_visible()
            || self.grouped_work_card_at(pos).is_some()
            || self.touch_sequence.caption.is_some()
            || self.seat.get_pointer().is_some_and(|p| p.is_grabbed())
        {
            return None;
        }
        let (window, _, edges) = self.window_hit(pos, true)?;
        (!edges.is_empty()).then_some((window, edges))
    }

    fn window_hit(
        &self,
        pos: Point<f64, Logical>,
        resize_border: bool,
    ) -> Option<(&Window, Point<i32, Logical>, ResizeEdge)> {
        if self.session_locked() {
            return None;
        }
        let output = self.output_at(pos)?;
        let fullscreen = self.foreground_fullscreen_on(output);
        if let Some((window, _)) = self.desktop_items_popup_on(output, fullscreen.as_ref()) {
            let location = self.space.element_location(window)? - window.geometry().loc;
            if window
                .surface_under(
                    pos - location.to_f64(),
                    WindowSurfaceType::POPUP | WindowSurfaceType::SUBSURFACE,
                )
                .is_some()
            {
                return Some((window, location, ResizeEdge::empty()));
            }
        }
        let indicator = self.screencast.active_generation().and_then(|_| {
            self.space.elements().find(|window| {
                self.is_screencast_indicator(window)
                    && self.window_is_presented_on(window, output, fullscreen.as_ref())
            })
        });
        let windows = indicator.into_iter().chain(self.space.elements().rev().filter(|w| {
            self.window_is_presented_on(w, output, fullscreen.as_ref())
                && !self.is_screencast_indicator(w)
                && (self.overview.scene.is_none() || self.is_overview_status(w) || self.is_notification(w))
                && !self.is_wallpaper(w)
                && !self.is_work_rail_status(w)
                // The X11 drag icon can follow the pointer across a native drop site.
                && !w.x11_surface().is_some_and(|x11| x11.window_type() == Some(WmWindowType::Dnd))
        }));
        let mut desktop_items = None;
        let mut border = None;
        let resize_border = resize_border
            && self
                .output_work_area(output)
                .is_some_and(|area| area.to_f64().contains(pos));
        for window in windows {
            let (Some(origin), Some(bounds)) = (
                self.space.element_location(window),
                self.space.element_bbox(window),
            ) else {
                continue;
            };
            let location = origin - window.geometry().loc;
            if let Some(bar) = crate::xdg_decoration::frame_rect(self, window) {
                let edges = if resize_border {
                    self.ssd_resize_edges(window, pos)
                } else {
                    ResizeEdge::empty()
                };
                if bar.to_f64().contains(pos) {
                    return Some((window, location, edges));
                }
                if !edges.is_empty() && border.is_none() {
                    border = Some((window, location, edges));
                }
            }
            let fit = self.presentation_fit(window);
            if fit.is_some_and(|fit| !fit.bounds.to_f64().contains(pos)) {
                continue;
            }
            let client_point = fit.map_or(pos, |fit| fit.unproject(pos));
            if bounds.to_f64().contains(client_point)
                && window.is_in_input_region(&(client_point - location.to_f64()))
            {
                let hit = (window, location, ResizeEdge::empty());
                if self.is_desktop_items(window) {
                    desktop_items = Some(hit);
                } else {
                    return Some(hit);
                }
            } else if resize_border && border.is_none() && window.x11_surface().is_some() {
                let frame = Rectangle::new(origin, window.geometry().size);
                let frame = fit.map_or(frame, |fit| fit.projected_rect(frame));
                let edges = self.x11_frame_resize_edges(window, frame, pos);
                if !edges.is_empty() {
                    border = Some((window, location, edges));
                }
            }
        }
        // Leave real surface input, including desktop items, with its original
        // target. The resize border occupies only unclaimed space.
        desktop_items.or(border)
    }

    fn x11_frame_resize_edges(
        &self,
        window: &Window,
        frame: Rectangle<i32, Logical>,
        pos: Point<f64, Logical>,
    ) -> ResizeEdge {
        const BORDER: i32 = 5;
        let outside = Rectangle::new(
            frame.loc - Point::from((BORDER, BORDER)),
            frame.size + Size::from((2 * BORDER, 2 * BORDER)),
        );
        if frame.to_f64().contains(pos) || !outside.to_f64().contains(pos) {
            return ResizeEdge::empty();
        }
        let Some(surface) = window
            .x11_surface()
            .filter(|s| s.server_caption_can_resize())
        else {
            return ResizeEdge::empty();
        };
        if self.window_is_constrained(window)
            || self.modal_target(window) != *window
            || self
                .window_layouts
                .get(window)
                .is_some_and(WindowLayout::is_pending)
        {
            return ResizeEdge::empty();
        }
        let hints = surface.size_hints().unwrap_or_default();
        let (min_width, min_height) = hints.min_size.unwrap_or_default();
        let (max_width, max_height) = hints.max_size.unwrap_or_default();
        let end = frame.loc + frame.size.to_point();
        let mut edges = ResizeEdge::empty();
        if max_width <= 0 || max_width > min_width.max(1) {
            if pos.x < f64::from(frame.loc.x) {
                edges |= ResizeEdge::LEFT;
            } else if pos.x >= f64::from(end.x) {
                edges |= ResizeEdge::RIGHT;
            }
        }
        if max_height <= 0 || max_height > min_height.max(1) {
            if pos.y < f64::from(frame.loc.y) {
                edges |= ResizeEdge::TOP;
            } else if pos.y >= f64::from(end.y) {
                edges |= ResizeEdge::BOTTOM;
            }
        }
        edges
    }
}
