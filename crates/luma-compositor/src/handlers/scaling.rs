use smithay::{
    delegate_fractional_scale, delegate_viewporter,
    output::Scale,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::Transform,
    wayland::{
        compositor::{send_surface_state, with_states},
        fractional_scale::{with_fractional_scale, FractionalScaleHandler},
    },
};

use crate::Luma;

impl FractionalScaleHandler for Luma {
    fn new_fractional_scale(&mut self, surface: WlSurface) {
        self.send_scale(&surface);
    }
}

impl Luma {
    pub fn send_scale(&self, surface: &WlSurface) {
        let scale = self
            .space
            .outputs()
            .next()
            .map(|output| output.current_scale().fractional_scale())
            .unwrap_or(1.0);
        with_states(surface, |states| {
            with_fractional_scale(states, |state| state.set_preferred_scale(scale));
            send_surface_state(surface, states, scale.ceil() as i32, Transform::Normal);
        });
    }

    pub fn set_scale(&mut self, scale: f64) -> bool {
        if ![1.0, 1.25, 1.5, 2.0].contains(&scale)
            || self.pending_output.is_some()
            || self.space.outputs().nth(1).is_some()
        {
            return false;
        }
        let Some(output) = self.space.outputs().next().cloned() else {
            return false;
        };
        output.change_current_state(None, None, Some(Scale::Fractional(scale)), None);
        self.refresh_output_surfaces();
        true
    }

    pub fn refresh_output_surfaces(&mut self) {
        self.clear_tile_preview();
        let Some(output) = self.space.outputs().next().cloned() else {
            return;
        };
        let scale = output.current_scale().fractional_scale();
        let windows: Vec<_> = self.space.elements().cloned().collect();
        for window in windows {
            // with_surfaces already holds the surface state lock. Use the
            // supplied state rather than re-entering with_states here.
            window.with_surfaces(|surface, states| {
                with_fractional_scale(states, |state| state.set_preferred_scale(scale));
                send_surface_state(surface, states, scale.ceil() as i32, Transform::Normal);
            });
            if self.is_shell(&window) {
                continue;
            }
            if let Some(location) = self.space.element_location(&window) {
                // Keep ordinary floating windows above the reserved Dock area,
                // using the same bounds as restore. Fullscreen keeps the full
                // output; unmanaged X11 popups retain their previous bounds.
                let position = self.clamp_window_location(&window, location);
                self.relocate_window(&window, position);
            }
        }
        let constrained: Vec<_> = self.window_layouts.keys().cloned().collect();
        for window in constrained {
            self.configure_window_layout(&window);
        }
        // Release a pending frame once for hidden desktops so clients can
        // commit output configures without a continuously rendered background.
        for window in self
            .space
            .elements()
            .filter(|w| !self.on_current_workspace(w))
        {
            window.send_frame(
                &output,
                self.start_time.elapsed(),
                Some(std::time::Duration::ZERO),
                |_, _| Some(output.clone()),
            );
        }
        self.layout_shell();
        self.space.refresh();
        self.needs_redraw = true;
    }
}

delegate_fractional_scale!(Luma);
delegate_viewporter!(Luma);
