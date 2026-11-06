//! X11 layout acknowledgement combines ConfigureNotify with an actual sized buffer.
use smithay::{
    backend::renderer::utils::with_renderer_surface_state,
    desktop::Window,
    utils::{Logical, Rectangle},
    wayland::seat::WaylandFocus,
};

use crate::Luma;

#[derive(Clone, Default)]
pub struct X11Layout {
    pub pending: Option<Rectangle<i32, Logical>>,
    configured: bool,
    confirmed: Option<Rectangle<i32, Logical>>,
    maximized: (bool, bool),
    fullscreen: bool,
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
        {
            return;
        }
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        layout.maximized = axes;
        if axes != (false, false) && layout.floating.is_none() {
            layout.floating = self.retained_geometry(window);
        }
        self.cancel_window_interactions(window);
        self.window_layouts.insert(window.clone(), layout);
        self.configure_x11_layout(window);
    }

    pub fn x11_layout_geometry(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        let layout = self.window_layouts.get(window)?;
        if layout.fullscreen {
            return self.output_rect();
        }
        let mut rect = layout.floating.or_else(|| self.retained_geometry(window))?;
        let work = self.work_area()?;
        let output = self.output_rect()?;
        if layout.maximized.0 {
            rect.loc.x = work.loc.x;
            rect.size.w = work.size.w;
        } else {
            rect.loc.x = rect.loc.x.clamp(
                output.loc.x,
                output.loc.x + (output.size.w - rect.size.w).max(0),
            );
        }
        if layout.maximized.1 {
            rect.loc.y = work.loc.y;
            rect.size.h = work.size.h;
        } else {
            rect.loc.y = rect.loc.y.clamp(
                output.loc.y,
                output.loc.y + (output.size.h - rect.size.h).max(0),
            );
        }
        Some(rect)
    }

    pub fn configure_x11_layout(&mut self, window: &Window) {
        let Some(surface) = window.x11_surface() else {
            return;
        };
        let Some(rect) = self.x11_layout_geometry(window) else {
            return;
        };
        let layout = self.window_layouts.get_mut(window).unwrap();
        let x11 = layout.x11.get_or_insert_with(|| X11Layout {
            confirmed: Some(surface.geometry()),
            ..Default::default()
        });
        // ConfigureWindow does not emit ConfigureNotify when geometry is unchanged.
        // Reuse the last confirmed geometry only when no different request is in flight.
        x11.configured = if x11.pending.is_none() {
            x11.confirmed == Some(rect)
        } else {
            x11.pending == Some(rect) && x11.configured
        };
        x11.pending = Some(rect);
        let result = surface
            .set_maximized_axes(layout.maximized.0, layout.maximized.1)
            .and_then(|_| surface.set_fullscreen(layout.fullscreen));
        if let Err(error) = result {
            tracing::warn!(%error, "X11 layout state update failed");
        }
        if let Err(error) = surface.configure(rect) {
            tracing::warn!(%error, "X11 layout configure failed");
        }
        self.apply_x11_layout(window);
        self.needs_redraw = true;
    }

    pub fn x11_layout_configured(&mut self, window: &Window, geometry: Rectangle<i32, Logical>) {
        if let Some(x11) = self
            .window_layouts
            .get_mut(window)
            .and_then(|s| s.x11.as_mut())
        {
            x11.confirmed = Some(geometry);
            // Older events must not roll back a newer requested position.
            if x11.pending == Some(geometry) {
                x11.configured = true;
            }
        }
        self.apply_x11_layout(window);
    }

    pub fn apply_x11_layout(&mut self, window: &Window) {
        let Some(layout) = self.window_layouts.get(window).cloned() else {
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
        if let Some(location) = self
            .minimized_windows
            .get_mut(window)
            .or_else(|| self.restoring_windows.get_mut(window))
        {
            *location = rect.loc;
        } else if self.space.element_location(window).is_some() {
            self.space.map_element(window.clone(), rect.loc, false);
        }
        if layout.maximized == (false, false) && !layout.fullscreen {
            self.window_layouts.remove(window);
        } else {
            let x11 = self
                .window_layouts
                .get_mut(window)
                .unwrap()
                .x11
                .as_mut()
                .unwrap();
            x11.pending = None;
            x11.maximized = layout.maximized;
            x11.fullscreen = layout.fullscreen;
        }
        self.layout_shell();
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }
}
