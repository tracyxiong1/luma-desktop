use smithay::{
    delegate_fractional_scale, delegate_viewporter,
    desktop::{find_popup_root_surface, Window},
    output::Scale,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{Rectangle, Transform},
    wayland::{
        compositor::{get_parent, send_surface_state, with_states},
        fractional_scale::{with_fractional_scale, FractionalScaleHandler},
        seat::WaylandFocus,
    },
};

use crate::Luma;

impl FractionalScaleHandler for Luma {
    fn new_fractional_scale(&mut self, surface: WlSurface) {
        self.send_scale(&surface);
    }
}

impl Luma {
    fn common_output_scale(&self) -> Option<f64> {
        let mut scales = self
            .space
            .outputs()
            .map(|output| output.current_scale().fractional_scale());
        let first = scales.next().unwrap_or(1.0);
        scales.all(|scale| scale == first).then_some(first)
    }

    pub(crate) fn window_scale(&self, window: &Window) -> f64 {
        if let Some(scale) = self.common_output_scale() {
            return scale;
        }
        let output = if window.toplevel().is_some() {
            // A pending transfer can draw for the destination while
            // window_output still presents the buffer on the source.
            let destination = self
                .window_layouts
                .get(window)
                .and_then(|layout| layout.transfer_output.as_ref())
                .filter(|output| self.space.output_geometry(output).is_some());
            // A fitted native window can have more raw overlap with a different
            // output. Use the output that actually presents its committed layout.
            destination.or_else(|| self.window_output(window))
        } else {
            self.retained_geometry(window)
                .and_then(|rect| self.output_for_window_rect(window, rect))
        };
        output
            .or_else(|| self.space.outputs().next())
            .map_or(1.0, |output| output.current_scale().fractional_scale())
    }

    pub fn send_scale(&self, surface: &WlSurface) {
        let scale = self
            .cursor
            .surface()
            .filter(|current| *current == surface)
            .and_then(|_| self.cursor_output())
            .map(|output| output.current_scale().fractional_scale())
            .or_else(|| self.common_output_scale())
            .unwrap_or_else(|| self.surface_scale(surface));
        with_states(surface, |states| {
            with_fractional_scale(states, |state| state.set_preferred_scale(scale));
            send_surface_state(surface, states, scale.ceil() as i32, Transform::Normal);
        });
    }

    fn surface_scale(&self, surface: &WlSurface) -> f64 {
        let mut root = surface.clone();
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        if let Some(popup) = self.popups.find_popup(&root) {
            if let Ok(parent) = find_popup_root_surface(&popup) {
                root = parent;
            }
        }
        self.window_ids
            .keys()
            .find(|window| window.wl_surface().is_some_and(|s| *s == root))
            .map_or_else(
                || {
                    self.space
                        .outputs()
                        .next()
                        .map_or(1.0, |o| o.current_scale().fractional_scale())
                },
                |window| self.window_scale(window),
            )
    }

    pub(crate) fn update_window_scale(&self, window: &Window) {
        let scale = self.window_scale(window);
        // The surface traversal already holds each state lock.
        window.with_surfaces(|surface, states| {
            with_fractional_scale(states, |state| state.set_preferred_scale(scale));
            send_surface_state(surface, states, scale.ceil() as i32, Transform::Normal);
        });
    }

    pub(crate) fn map_window_with_scale(
        &mut self,
        window: &Window,
        location: smithay::utils::Point<i32, smithay::utils::Logical>,
    ) {
        let old_scale = self.window_scale(window);
        self.space.map_element(window.clone(), location, false);
        if self.window_scale(window) != old_scale {
            self.update_window_scale(window);
        }
    }

    pub fn set_scale(&mut self, scale: f64) -> bool {
        if ![1.0, 1.25, 1.5, 2.0].contains(&scale)
            || self.pending_output.is_some()
            || self.virtual_secondary.is_some()
            || self.space.outputs().nth(1).is_some()
        {
            return false;
        }
        let Some(output) = self.space.outputs().next().cloned() else {
            return false;
        };
        self.output_preview = None;
        let scale_changed = output.current_scale().fractional_scale() != scale;
        if scale_changed {
            self.cancel_pointer_gestures_for_output_change();
        }
        output.change_current_state(None, None, Some(Scale::Fractional(scale)), None);
        self.refresh_output_surfaces();
        if scale_changed {
            self.cancel_resize_for_output_change();
        }
        true
    }

    pub fn refresh_output_surfaces(&mut self) {
        self.clear_tile_preview();
        let Some(output) = self.space.outputs().next().cloned() else {
            return;
        };
        let held_window = self.with_held_floating_move(|grab, window| {
            if let Some(area) = self.window_work_area(window) {
                grab.note_deferred_output_fit(window, area.size);
            }
            window.clone()
        });
        let held_resize = self.held_resize_window();
        let windows: Vec<_> = self.space.elements().cloned().collect();
        for window in windows {
            if held_window.as_ref() == Some(&window) {
                self.update_window_scale(&window);
                continue;
            }
            let waiting_for_resize = window.toplevel().is_some_and(|top| {
                crate::grabs::resize_grab::defer_released_resize_reflow(
                    top.wl_surface(),
                    Default::default(),
                )
            });
            if let Some(location) = self.space.element_location(&window).filter(|_| {
                !waiting_for_resize
                    && held_resize.as_ref() != Some(&window)
                    && !self.is_shell(&window)
            }) {
                // Keep ordinary floating windows above the reserved Dock area,
                // using the same bounds as restore. Fullscreen keeps the full
                // output; unmanaged X11 popups retain their previous bounds.
                let area = self.window_work_area(&window);
                let position = match area.filter(|_| self.can_restore_floating_position(&window)) {
                    Some(area) => self.restore_floating_position(
                        &window,
                        Rectangle::new(location, window.geometry().size),
                        area,
                    ),
                    None => self.clamp_window_location(&window, location),
                };
                self.relocate_window(&window, position);
            }
            self.update_window_scale(&window);
            self.reflow_floating_window(&window);
        }
        self.refresh_startup_fits();
        let constrained: Vec<_> = self
            .window_layouts
            .iter()
            // A suspended client may acknowledge without redrawing. Reflow
            // its layout when it is mapped again, before requiring a buffer.
            .filter(|(window, layout)| {
                !self.minimized_windows.contains_key(*window) && layout.before_output_fit.is_none()
            })
            .map(|(window, _)| window.clone())
            .collect();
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
            let output = self.window_output(window).unwrap_or(&output);
            window.send_frame(
                output,
                self.start_time.elapsed(),
                Some(std::time::Duration::ZERO),
                |_, _| Some(output.clone()),
            );
        }
        self.layout_shell();
        self.space.refresh();
        self.refresh_overview();
        self.needs_redraw = true;
    }
}

delegate_fractional_scale!(Luma);
delegate_viewporter!(Luma);
