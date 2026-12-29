//! X11 layout acknowledgement combines ConfigureNotify with an actual sized buffer.
use std::cmp::{Ordering, Reverse};

use smithay::{
    backend::renderer::utils::with_renderer_surface_state,
    desktop::Window,
    output::Output,
    reexports::wayland_server::Resource,
    utils::{Logical, Point, Rectangle, Size},
    wayland::seat::WaylandFocus,
    xwayland::{xwm::WmWindowType, X11Surface, XWaylandClientData},
};

use crate::tiling::size_refusal;
use crate::window_layout::WindowLayout;
use crate::Luma;

mod resize;
pub(crate) use resize::constrain_x11_resize;

struct X11LayoutTarget {
    rect: Rectangle<i32, Logical>,
    fitted: bool,
    clamped_offset: Option<Point<i32, Logical>>,
}

impl X11LayoutTarget {
    fn exact(rect: Rectangle<i32, Logical>) -> Self {
        Self {
            rect,
            fitted: false,
            clamped_offset: None,
        }
    }
}

pub(crate) fn x11_can_fit(surface: &X11Surface) -> bool {
    !surface.is_override_redirect()
        && surface.is_transient_for().is_none()
        && surface
            .window_type()
            .is_none_or(|kind| kind == WmWindowType::Normal)
}

fn x11_client_scale(surface: &X11Surface) -> f64 {
    surface
        .wl_surface()
        .and_then(|surface| surface.client())
        .and_then(|client| {
            client
                .get_data::<XWaylandClientData>()
                .map(|data| data.compositor_state.client_scale())
        })
        .unwrap_or(1.0)
}

fn client_pixels(length: i32, scale: f64) -> i64 {
    i64::from((f64::from(length) * scale).round() as i32)
}

pub fn x11_size_refusal(surface: &X11Surface, size: Size<i32, Logical>) -> Option<&'static str> {
    // Compare in X11 client pixels using the same rounding as ConfigureWindow.
    let scale = x11_client_scale(surface);
    let width = client_pixels(size.w, scale);
    let height =
        client_pixels(size.h, scale) - client_pixels(surface.server_caption_height(), scale);
    let hints = surface.size_hints().unwrap_or_default();
    let (min_w, min_h) = hints.min_size.or(hints.base_size).unwrap_or((1, 1));
    if width < i64::from(min_w.max(1)) || height < i64::from(min_h.max(1)) {
        return Some("minimum_size");
    }
    if hints
        .max_size
        .is_some_and(|(w, h)| (w > 0 && width > i64::from(w)) || (h > 0 && height > i64::from(h)))
    {
        return Some("maximum_size");
    }
    // ICCCM 4.1.2.3 substitutes the minimum for a missing base for
    // resize increments. Aspect bounds subtract only an explicit base.
    if let Some((step_w, step_h)) = hints.size_increment {
        let (base_w, base_h) = hints.base_size.or(hints.min_size).unwrap_or((0, 0));
        let aligned = |extent: i64, base: i32, step: i32| {
            let delta = extent - i64::from(base.max(0));
            step <= 0 || (delta >= 0 && delta % i64::from(step) == 0)
        };
        if !aligned(width, base_w, step_w) || !aligned(height, base_h, step_h) {
            return Some("size_increment");
        }
    }
    if let Some((lower, upper)) = hints.aspect {
        let (base_w, base_h) = hints.base_size.unwrap_or((0, 0));
        let content_w = width - i64::from(base_w.max(0));
        let content_h = height - i64::from(base_h.max(0));
        let outside = |num: i32, den: i32, ordering: Ordering| {
            num > 0
                && den > 0
                && (content_w <= 0
                    || content_h <= 0
                    || (content_w * i64::from(den)).cmp(&(content_h * i64::from(num))) == ordering)
        };
        if outside(lower.numerator, lower.denominator, Ordering::Less)
            || outside(upper.numerator, upper.denominator, Ordering::Greater)
        {
            return Some("aspect_ratio");
        }
    }
    None
}

pub(crate) fn fit_x11_size(
    surface: &X11Surface,
    preferred: Size<i32, Logical>,
    available: Size<i32, Logical>,
) -> Option<Size<i32, Logical>> {
    let limit = preferred.clamp((0, 0), available);
    if x11_size_refusal(surface, limit).is_none() {
        return Some(limit);
    }
    let scale = x11_client_scale(surface);
    let hints = surface.size_hints().unwrap_or_default();
    let (min_w, min_h) = hints.min_size.or(hints.base_size).unwrap_or((1, 1));
    let (max_w, max_h) = hints.max_size.unwrap_or_default();
    let (base_w, base_h) = hints.base_size.or(hints.min_size).unwrap_or_default();
    let (step_w, step_h) = hints.size_increment.unwrap_or_default();
    let caption = client_pixels(surface.server_caption_height(), scale);
    let axis = |limit, min: i32, max, base: i32, step, outer: i64| {
        (1..=limit).filter_map(move |logical| {
            let pixels = client_pixels(logical, scale) - outer;
            let delta = pixels - i64::from(base.max(0));
            (pixels >= i64::from(min.max(1))
                && (max <= 0 || pixels <= i64::from(max))
                && (step <= 0 || (delta >= 0 && delta % i64::from(step) == 0)))
                .then_some((logical, pixels))
        })
    };
    let mut widths: Vec<_> = axis(limit.w, min_w, max_w, base_w, step_w, 0).collect();
    let mut heights: Vec<_> = axis(limit.h, min_h, max_h, base_h, step_h, caption).collect();
    let extend_width = widths.is_empty();
    let extend_height = heights.is_empty();
    // If only one axis cannot fit, allow the smallest legal overflow there.
    // The other axis still has to fit the work area, and the pair must satisfy
    // the aspect hints. The search never requests more than the preferred size.
    match (extend_width, extend_height) {
        (true, true) => return None,
        (true, false) => widths.extend(axis(preferred.w, min_w, max_w, base_w, step_w, 0)),
        (false, true) => heights.extend(axis(preferred.h, min_h, max_h, base_h, step_h, caption)),
        (false, false) => {}
    }
    let (aspect_w, aspect_h) = hints.base_size.unwrap_or_default();
    let aspect_w = i64::from(aspect_w.max(0));
    let aspect_h = i64::from(aspect_h.max(0));
    let candidate = |(width, pixels): (i32, i64)| {
        let mut min_height = 0;
        let mut max_height = i64::MAX;
        if let Some((lower, upper)) = hints.aspect {
            let content_w = pixels - aspect_w;
            if lower.numerator > 0 && lower.denominator > 0 {
                min_height = aspect_h + 1;
                max_height = aspect_h
                    + content_w * i64::from(lower.denominator) / i64::from(lower.numerator);
            }
            if upper.numerator > 0 && upper.denominator > 0 {
                let denominator = i64::from(upper.numerator);
                let numerator = content_w * i64::from(upper.denominator);
                min_height = aspect_h + ((numerator + denominator - 1) / denominator).max(1);
            }
            if min_height > 0 && content_w <= 0 {
                return None;
            }
        }
        let index = if extend_height {
            heights.partition_point(|&(_, pixels)| pixels < min_height)
        } else {
            heights
                .partition_point(|&(_, pixels)| pixels <= max_height)
                .checked_sub(1)?
        };
        let &(height, pixels) = heights.get(index)?;
        (min_height..=max_height)
            .contains(&pixels)
            .then_some((width, height))
    };
    let size = if extend_height {
        widths
            .into_iter()
            .filter_map(candidate)
            .min_by_key(|&(width, height)| (height, Reverse(width)))
    } else if extend_width {
        widths.into_iter().find_map(candidate)
    } else {
        widths.into_iter().rev().find_map(candidate)
    };
    size.map(Into::into)
}

#[derive(Clone, Default)]
pub struct X11Layout {
    pub pending: Option<Rectangle<i32, Logical>>,
    configured: bool,
    confirmed: Option<Rectangle<i32, Logical>>,
    maximized: (bool, bool),
    fullscreen: bool,
    apply_cached: bool,
}

impl Luma {
    pub fn x11_applied_layout(&self, window: &Window) -> ((bool, bool), bool) {
        self.window_layouts
            .get(window)
            .and_then(|layout| layout.x11.as_ref())
            .map(|x11| (x11.maximized, x11.fullscreen))
            .unwrap_or_default()
    }

    pub fn set_x11_maximized_axes(&mut self, window: &Window, axes: (bool, bool)) {
        if window
            .x11_surface()
            .is_none_or(|x| x.is_override_redirect())
            || (axes != (false, false) && crate::tiling::fixed_size(window))
        {
            return;
        }
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        layout.retain_floating_preference(self.retained_geometry(window));
        layout.maximized = axes;
        layout.drag_restore = None;
        layout.center_on_commit = false;
        if axes != (false, false) {
            layout.tile = None;
        }
        if axes != (false, false) && layout.floating.is_none() {
            layout.floating = self.retained_geometry(window);
        }
        self.cancel_window_interactions(window);
        layout.save_on_commit = true;
        self.window_layouts.insert(window.clone(), layout);
        self.configure_x11_layout(window);
    }

    pub fn x11_layout_geometry(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        self.x11_layout_target(window).map(|target| target.rect)
    }

    fn x11_layout_target(&self, window: &Window) -> Option<X11LayoutTarget> {
        let layout = self.window_layouts.get(window)?;
        let output = self.layout_output(window, layout)?;
        if layout.fullscreen {
            return self
                .space
                .output_geometry(&output)
                .map(X11LayoutTarget::exact);
        }
        let mut rect = self
            .layout_floating_rect(window, layout)
            .or_else(|| self.retained_geometry(window))?;
        let work = self.output_work_area(&output)?;
        let maximized = layout.configured_maximized();
        if layout.before_output_fit.is_some() {
            rect.loc = crate::window_state::fit_window_origin(rect, work);
            return Some(X11LayoutTarget::exact(rect));
        }
        if let Some(tile) = layout.tile.filter(|_| layout.drag_restore.is_none()) {
            return Some(X11LayoutTarget::exact(self.tile_rect(window, tile, work)));
        }
        if maximized == (false, false)
            && layout.floating.is_some()
            && self.mapped_windows.contains(window)
        {
            if let Some(surface) = window.x11_surface().filter(|surface| x11_can_fit(surface)) {
                let exceeds = rect.size.w > work.size.w || rect.size.h > work.size.h;
                let fitted = exceeds
                    .then(|| fit_x11_size(surface, rect.size, work.size))
                    .flatten()
                    .filter(|&size| size != rect.size);
                rect.size = fitted.unwrap_or(rect.size);
                if layout.center_on_commit {
                    rect.loc = Self::centered_window_origin(window, rect.size, work);
                    return Some(X11LayoutTarget {
                        rect,
                        fitted: fitted.is_some(),
                        clamped_offset: None,
                    });
                }
                if layout.drag_restore.is_none() && layout.transfer_output.is_none() {
                    let position = self.fit_floating_position(window, rect, work, work.loc);
                    return Some(X11LayoutTarget {
                        rect: position.rect,
                        fitted: fitted.is_some(),
                        clamped_offset: position.clamped_offset,
                    });
                }
                if exceeds {
                    rect.loc = layout.drag_restore.map_or_else(
                        || crate::window_state::fit_window_origin(rect, work),
                        |drag| drag.location(rect.size),
                    );
                    return Some(X11LayoutTarget {
                        rect,
                        fitted: fitted.is_some(),
                        clamped_offset: None,
                    });
                }
            }
        }
        if let Some(drag) = layout.drag_restore {
            return Some(X11LayoutTarget::exact(Rectangle::new(
                drag.location(rect.size),
                rect.size,
            )));
        }
        if maximized != (false, false) {
            rect.size.w = if maximized.0 {
                work.size.w
            } else {
                rect.size.w.min(work.size.w)
            };
            rect.size.h = if maximized.1 {
                work.size.h
            } else {
                rect.size.h.min(work.size.h)
            };
            // The other axis can also need repositioning after a desktop resize.
            rect.loc = crate::window_state::fit_window_origin(rect, work);
        } else {
            rect.loc =
                crate::window_state::fit_window_origin(rect, self.space.output_geometry(&output)?);
        }
        Some(X11LayoutTarget::exact(rect))
    }

    fn x11_tile_is_invalid(&self, window: &Window) -> bool {
        self.window_layouts.get(window).is_some_and(|layout| {
            layout.tile.is_some()
                && !layout.fullscreen
                && layout.drag_restore.is_none()
                && self
                    .x11_layout_geometry(window)
                    .is_some_and(|rect| size_refusal(window, rect.size).is_some())
        })
    }

    pub fn refresh_x11_tile_hints(&mut self, window: &Window) {
        if self
            .tile_preview
            .as_ref()
            .is_some_and(|preview| preview.window == *window)
        {
            let pointer = self.seat.get_pointer().unwrap();
            self.update_tile_preview(window, pointer.current_location());
        }
        let target_changed = self.tile_margins
            && self.window_layouts.get(window).is_some_and(|layout| {
                layout.tile.is_some()
                    && !layout.fullscreen
                    && layout.drag_restore.is_none()
                    && !self.minimized_windows.contains_key(window)
                    && self.x11_layout_geometry(window).is_some_and(|target| {
                        let configured = layout
                            .x11
                            .as_ref()
                            .and_then(|x11| x11.pending)
                            .or_else(|| layout.applied_tile.map(|(_, rect)| rect));
                        configured.is_some_and(|configured| configured != target)
                    })
            });
        if target_changed || self.x11_tile_is_invalid(window) {
            self.configure_x11_layout(window);
        }
    }

    pub fn configure_x11_layout(&mut self, window: &Window) {
        let Some(surface) = window.x11_surface() else {
            return;
        };
        if self.x11_tile_is_invalid(window) {
            self.window_layouts.get_mut(window).unwrap().tile = None;
        }
        let Some(target) = self.x11_layout_target(window) else {
            return;
        };
        if let Some(offset) = target.clamped_offset {
            self.window_store.set_floating_offset(window, Some(offset));
        }
        self.window_layouts
            .get_mut(window)
            .unwrap()
            .configured_floating_fit = target.fitted.then_some(target.rect);
        self.send_x11_layout(window, surface, target.rect);
    }

    pub(crate) fn finish_x11_resize(
        &mut self,
        window: &Window,
        preferred: Rectangle<i32, Logical>,
        output: Option<Output>,
        restore: bool,
        refit: bool,
    ) {
        let Some(surface) = window.x11_surface() else {
            return;
        };
        if !self.mapped_windows.contains(window)
            || self.window_is_constrained(window)
            || self
                .window_layouts
                .get(window)
                .is_some_and(WindowLayout::is_pending)
        {
            return;
        }
        let save = !restore && self.owns_window_placement(window);
        if !restore && !save && !refit {
            return;
        }
        // The fit and the placement checkpoint both wait for confirmed X11
        // geometry and a matching buffer. The floating rectangle stays preferred.
        let mut layout = WindowLayout::restored(preferred, (false, false), false, None);
        layout.output = output;
        layout.save_on_commit = save;
        self.window_layouts.insert(window.clone(), layout);
        if refit || !restore {
            self.configure_x11_layout(window);
        } else {
            self.send_x11_layout(window, surface, preferred);
        }
    }

    pub(crate) fn move_x11_floating_window(
        &mut self,
        window: &Window,
        mut rect: Rectangle<i32, Logical>,
    ) {
        let Some(surface) = window.x11_surface() else {
            return;
        };
        if let Some(layout) = self
            .window_layouts
            .get_mut(window)
            .filter(|layout| layout.before_output_fit.is_some())
        {
            if let Some(floating) = layout.floating.as_mut() {
                floating.loc = rect.loc;
            }
            if let Some(pending) = layout.x11.as_ref().and_then(|x11| x11.pending) {
                // Keep the size configure in flight and supersede only its origin.
                rect.size = pending.size;
                self.send_x11_layout(window, surface, rect);
                return;
            }
            rect.size = surface.geometry().size;
        }
        let _ = surface.configure(rect);
    }

    fn send_x11_layout(
        &mut self,
        window: &Window,
        surface: &X11Surface,
        rect: Rectangle<i32, Logical>,
    ) {
        let layout = self.window_layouts.get_mut(window).unwrap();
        let maximized = layout.configured_maximized();
        let x11 = layout.x11.get_or_insert_with(|| X11Layout {
            confirmed: Some(surface.geometry()),
            ..Default::default()
        });
        // ConfigureWindow does not emit ConfigureNotify when geometry is unchanged.
        // Reuse the last confirmed geometry only when no different request is in flight.
        x11.configured = if x11.pending.is_none() {
            x11.confirmed == Some(rect) && surface.geometry() == rect
        } else {
            x11.pending == Some(rect) && x11.configured
        };
        x11.apply_cached = x11.configured;
        x11.pending = Some(rect);
        let result = surface
            .set_maximized_axes(maximized.0, maximized.1)
            .and_then(|_| surface.set_fullscreen(layout.fullscreen));
        if let Err(error) = result {
            tracing::warn!(%error, "X11 layout state update failed");
        }
        if let Err(error) = surface.configure(rect) {
            tracing::warn!(%error, "X11 layout configure failed");
        }
        self.needs_redraw = true;
    }

    /// A no-op ConfigureWindow may not notify us. Apply cached matches outside
    /// the pointer grab, since the application path may refresh pointer focus.
    pub fn apply_cached_x11_layouts(&mut self) {
        let cached: Vec<_> = self
            .window_layouts
            .iter_mut()
            .filter_map(|(window, layout)| {
                let x11 = layout.x11.as_mut()?;
                std::mem::take(&mut x11.apply_cached).then(|| window.clone())
            })
            .collect();
        for window in cached {
            self.apply_x11_layout(&window);
        }
    }

    /// Record the confirmed geometry and report whether a layout consumes the move.
    pub fn x11_layout_configured(
        &mut self,
        window: &Window,
        geometry: Rectangle<i32, Logical>,
    ) -> bool {
        let Some(layout) = self.window_layouts.get_mut(window) else {
            return false;
        };
        let managed = layout.before_output_fit.is_none() || layout.is_pending();
        if let Some(x11) = layout.x11.as_mut() {
            x11.confirmed = Some(geometry);
            // Older events must not roll back a newer requested position.
            if x11.pending == Some(geometry) {
                x11.configured = true;
            }
        }
        if managed {
            self.apply_x11_layout(window);
        }
        managed
    }

    pub fn apply_x11_layout(&mut self, window: &Window) {
        let Some(mut layout) = self.window_layouts.get(window).cloned() else {
            return;
        };
        let Some(x11) = layout.x11.as_ref() else {
            return;
        };
        let Some(rect) = x11.pending else { return };
        if !x11.configured || !self.window_has_buffer(window) {
            return;
        }
        let size = window
            .wl_surface()
            .and_then(|s| with_renderer_surface_state(&s, |state| state.surface_size()).flatten());
        if size != Some(rect.size) {
            return;
        }
        let follow_pointer = layout.drag_restore.is_some()
            && self
                .x11_layout_geometry(window)
                .is_some_and(|next| next != rect);
        if follow_pointer && (layout.applied_tile.is_some() || x11.maximized == (true, true)) {
            // Wait for the current pointer anchor before publishing the first
            // restored position. The sized X11 buffer may have arrived late.
            self.configure_x11_layout(window);
            return;
        }
        if layout.transfer_output.is_some() {
            self.commit_display_transfer(window, &mut layout);
        }
        if let Some(location) = self
            .minimized_windows
            .get_mut(window)
            .or_else(|| self.window_store.restoring_mut(window))
        {
            *location = rect.loc;
        } else if self.space.element_location(window).is_some() {
            self.relocate_window(window, rect.loc);
        }
        if layout.before_output_fit == Some(rect.size) {
            self.finish_floating_position(window, rect.loc);
        }
        if layout.center_on_commit {
            if let Some(floating) = layout.floating.as_mut() {
                floating.loc = rect.loc;
            }
        }
        if !follow_pointer {
            layout.finish_released_drag(rect.loc);
        }
        if layout.maximized == (false, false)
            && !layout.fullscreen
            && layout.tile.is_none()
            && !follow_pointer
            && layout.configured_floating_fit.is_none()
            && layout
                .before_output_fit
                .is_none_or(|size| size == rect.size)
        {
            self.window_layouts.remove(window);
        } else {
            let current = self.window_layouts.get_mut(window).unwrap();
            current.center_on_commit = false;
            if layout.center_on_commit {
                current.floating = layout.floating;
            }
            if !follow_pointer {
                current.finish_released_drag(rect.loc);
                current.commit_floating_fit();
            }
            current.applied_tile = layout
                .tile
                .filter(|_| !layout.fullscreen && layout.drag_restore.is_none())
                .map(|tile| (tile, rect));
            let x11 = current.x11.as_mut().unwrap();
            x11.pending = None;
            x11.apply_cached = false;
            x11.maximized = layout.configured_maximized();
            x11.fullscreen = layout.fullscreen;
            current.minimize_on_commit = false;
            if follow_pointer {
                self.configure_x11_layout(window);
            } else {
                current.save_on_commit = false;
            }
        }
        if layout.minimize_on_commit {
            self.minimize_window_state(window);
        } else if layout.fullscreen {
            // _NET_WM_STATE can be requested after map. Only the committed
            // buffer proves that the presentation actually entered fullscreen.
            self.resume_gesture_focus(window);
        }
        if layout.save_on_commit && !follow_pointer {
            self.save_committed_window_layout(window, &layout);
        }
        self.layout_shell();
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }
}
