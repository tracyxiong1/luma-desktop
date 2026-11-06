//! Native minimization preserves protocol mapping and transient relationships.
use smithay::{
    desktop::Window,
    reexports::wayland_protocols::xdg::shell::server::xdg_toplevel,
    utils::{Logical, Point, Rectangle},
    wayland::seat::WaylandFocus,
};

use crate::Luma;

impl Luma {
    fn window_group_root(&self, window: &Window) -> Window {
        let mut root = window.clone();
        let mut visited = vec![root.clone()];
        while let Some(parent) = self.window_parents.get(&root) {
            if visited.contains(parent) {
                break;
            }
            root = parent.clone();
            visited.push(root.clone());
        }
        root
    }

    fn window_group(&self, window: &Window) -> Vec<Window> {
        let root = self.window_group_root(window);
        let mut group: Vec<_> = self
            .window_ids
            .keys()
            .filter(|w| self.mapped_windows.contains(*w) && self.window_group_root(w) == root)
            .cloned()
            .collect();
        group.sort_by_key(|w| self.window_ids.get(w).copied().unwrap_or_default());
        group
    }

    pub fn minimize_window(&mut self, window: &Window) -> bool {
        if !self.mapped_windows.contains(window)
            || window.toplevel().is_none()
            || self.is_shell(window)
        {
            return false;
        }
        let group = self.window_group(window);
        let was_active = self
            .active_window
            .as_ref()
            .is_some_and(|w| group.contains(w));
        for window in &group {
            if let Some(location) = self.space.element_location(window) {
                self.minimized_windows.insert(window.clone(), location);
                self.space.unmap_elem(window);
            }
        }
        for window in &group {
            self.cancel_window_interactions(window);
            window.set_activated(false);
            if let Some(top) = window.toplevel() {
                top.with_pending_state(|state| {
                    state.states.set(xdg_toplevel::State::Suspended);
                });
                crate::gtk_shell::send_pending_configure(top);
            }
        }
        if was_active {
            self.focus_next_window(None);
        }
        self.refresh_modal_pointer();
        self.needs_redraw = true;
        true
    }

    pub fn restore_minimized(&mut self, window: &Window) {
        for window in self.window_group(window) {
            if let Some(location) = self.minimized_windows.remove(&window) {
                let location = self.clamp_window_location(&window, location);
                self.space.map_element(window.clone(), location, false);
                if let Some(surface) = window.wl_surface() {
                    self.send_scale(&surface);
                }
                if let Some(top) = window.toplevel() {
                    top.with_pending_state(|state| {
                        state.states.unset(xdg_toplevel::State::Suspended);
                    });
                    crate::gtk_shell::send_pending_configure(top);
                }
            }
        }
    }

    pub fn sync_minimized_parent(&mut self, window: &Window) -> bool {
        let hidden_parent = self
            .window_parents
            .get(window)
            .is_some_and(|parent| self.minimized_windows.contains_key(parent));
        hidden_parent && self.minimize_window(window)
    }

    pub fn retained_geometry(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        self.space.element_geometry(window).or_else(|| {
            self.minimized_windows
                .get(window)
                .map(|location| Rectangle::new(*location, window.geometry().size))
        })
    }

    fn clamp_window_location(
        &self,
        window: &Window,
        location: Point<i32, Logical>,
    ) -> Point<i32, Logical> {
        let output = self
            .space
            .outputs()
            .next()
            .and_then(|o| self.space.output_geometry(o));
        if let Some(output) = output {
            let size = window.geometry().size;
            return (
                location
                    .x
                    .clamp(output.loc.x, output.loc.x + (output.size.w - size.w).max(0)),
                location
                    .y
                    .clamp(output.loc.y, output.loc.y + (output.size.h - size.h).max(0)),
            )
                .into();
        }
        location
    }
}
