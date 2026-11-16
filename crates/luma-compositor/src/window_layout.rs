//! Floating, work-area fill and fullscreen geometry transactions.
use smithay::{
    desktop::{space::SpaceElement, Window},
    reexports::wayland_protocols::xdg::shell::server::xdg_toplevel,
    utils::{Logical, Point, Rectangle, Serial},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};

use crate::Luma;

pub const MENU_BAR_HEIGHT: i32 = 28;
pub const DOCK_HEIGHT: i32 = 88;
pub const DOCK_MARGIN: i32 = 16;

#[derive(Clone, Default)]
pub struct WindowLayout {
    pub maximized: (bool, bool),
    pub fullscreen: bool,
    pub floating: Option<Rectangle<i32, Logical>>,
    pub pending: Option<Serial>,
    pub x11: Option<crate::x11_layout::X11Layout>,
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
        self.space.map_element(window.clone(), location, false);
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
        let mut rect = self.output_rect()?;
        rect.loc.y += MENU_BAR_HEIGHT;
        rect.size.h = (rect.size.h - MENU_BAR_HEIGHT - DOCK_HEIGHT - 2 * DOCK_MARGIN).max(1);
        Some(rect)
    }

    pub fn window_is_maximized(&self, window: &Window) -> bool {
        window.toplevel().is_some_and(|top| {
            top.current_state()
                .states
                .contains(xdg_toplevel::State::Maximized)
        }) || self.x11_applied_layout(window).0 == (true, true)
    }

    pub fn window_is_fullscreen(&self, window: &Window) -> bool {
        window.toplevel().is_some_and(|top| {
            top.current_state()
                .states
                .contains(xdg_toplevel::State::Fullscreen)
        }) || self.x11_applied_layout(window).1
    }

    pub fn window_is_constrained(&self, window: &Window) -> bool {
        self.window_layouts
            .get(window)
            .is_some_and(|s| s.maximized.0 || s.maximized.1 || s.fullscreen)
            || self.window_is_maximized(window)
            || self.x11_applied_layout(window).0 != (false, false)
            || self.window_is_fullscreen(window)
    }

    /// A configure is sent even for repeated requests, as required by xdg-shell.
    pub fn set_window_layout(&mut self, window: &Window, command: &str) -> bool {
        if window
            .x11_surface()
            .is_some_and(|x| x.is_override_redirect())
            || self.is_shell(window)
            || self.output_rect().is_none()
        {
            return false;
        }
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        match command {
            "maximize" => layout.maximized = (true, true),
            "unmaximize" => layout.maximized = (false, false),
            "fullscreen" => layout.fullscreen = true,
            "unfullscreen" => layout.fullscreen = false,
            _ => return false,
        }
        if (layout.maximized.0 || layout.maximized.1 || layout.fullscreen)
            && layout.floating.is_none()
            && (self.mapped_windows.contains(window) || window.x11_surface().is_some())
        {
            layout.floating = self.retained_geometry(window);
        }
        self.cancel_window_interactions(window);
        self.window_layouts.insert(window.clone(), layout);
        self.configure_window_layout(window);
        true
    }

    pub fn configure_window_layout(&mut self, window: &Window) {
        if window.x11_surface().is_some() {
            self.configure_x11_layout(window);
            return;
        }
        let Some(top) = window.toplevel() else { return };
        let Some(layout) = self.window_layouts.get(window).cloned() else {
            return;
        };
        let rect = if layout.fullscreen {
            self.output_rect()
        } else if layout.maximized == (true, true) {
            self.work_area()
        } else {
            layout.floating
        };
        top.with_pending_state(|state| {
            if layout.maximized == (true, true) {
                state.states.set(xdg_toplevel::State::Maximized);
            } else {
                state.states.unset(xdg_toplevel::State::Maximized);
            }
            if layout.fullscreen {
                state.states.set(xdg_toplevel::State::Fullscreen);
            } else {
                state.states.unset(xdg_toplevel::State::Fullscreen);
            }
            state.states.unset(xdg_toplevel::State::Resizing);
            state.size = rect.map(|r| r.size);
        });
        let serial = crate::gtk_shell::send_configure(top);
        self.window_layouts.get_mut(window).unwrap().pending = Some(serial);
        self.needs_redraw = true;
    }

    pub fn apply_window_layout(&mut self, window: &Window) {
        if window.x11_surface().is_some() {
            self.apply_x11_layout(window);
            return;
        }
        let Some(top) = window.toplevel() else { return };
        let Some(layout) = self.window_layouts.get(window).cloned() else {
            return;
        };
        let current = with_states(top.wl_surface(), |states| {
            states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .unwrap()
                .lock()
                .unwrap()
                .current_serial
        });
        // A client may commit an older configure before acknowledging the most
        // recent request. Present that committed state with its correct geometry
        // while retaining the newer transaction as pending.
        let latest_committed = layout
            .pending
            .is_none_or(|pending| current.is_some_and(|current| current >= pending));
        if !self.window_has_buffer(window) {
            return;
        }
        let size = window.geometry().size;
        let location = if self.window_is_fullscreen(window) {
            self.output_rect()
                .map(|r| r.loc + Point::from(((r.size.w - size.w) / 2, (r.size.h - size.h) / 2)))
        } else if self.window_is_maximized(window) {
            self.work_area().map(|r| r.loc)
        } else {
            layout
                .floating
                .map(|r| self.clamp_window_location(window, r.loc))
        };
        if let Some(location) = location {
            if let Some(retained) = self
                .minimized_windows
                .get_mut(window)
                .or_else(|| self.unmapped_windows.get_mut(window))
            {
                *retained = location;
            } else if self.space.element_location(window).is_some() {
                self.relocate_window(window, location);
            }
        }
        if latest_committed && layout.maximized == (false, false) && !layout.fullscreen {
            self.window_layouts.remove(window);
        } else if latest_committed {
            self.window_layouts.get_mut(window).unwrap().pending = None;
        }
        self.layout_shell();
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }

    pub fn is_window_descendant(&self, window: &Window, ancestor: &Window) -> bool {
        let mut current = window;
        let mut visited = Vec::new();
        loop {
            if current == ancestor {
                return true;
            }
            if visited.contains(&current) {
                return false;
            }
            visited.push(current);
            let Some(parent) = self.window_parents.get(current) else {
                return false;
            };
            current = parent;
        }
    }

    /// Only the foreground application's fullscreen tree replaces the desktop.
    pub fn foreground_fullscreen(&self) -> Option<Window> {
        let mut top = self.space.elements().rfind(|w| {
            !self.is_shell(w)
                && self.window_workspace_admitted(w)
                && self.on_current_workspace(w)
                && !w.x11_surface().is_some_and(|x| x.is_override_redirect())
                && self.mapped_windows.contains(*w)
        })?;
        let mut visited = Vec::new();
        loop {
            if self.window_is_fullscreen(top) {
                return Some(top.clone());
            }
            if visited.contains(&top) {
                return None;
            }
            visited.push(top);
            top = self.window_parents.get(top)?;
        }
    }

    pub fn window_is_presented(&self, window: &Window) -> bool {
        self.window_workspace_admitted(window)
            && self.on_current_workspace(window)
            && self.mapped_windows.contains(window)
            && self.space.element_location(window).is_some()
            && self.window_has_buffer(window)
            && self.foreground_fullscreen().is_none_or(|full| {
                self.is_window_descendant(window, &full)
                    || self.is_content_dialog(window)
                    || ((self.switcher.active || self.dock_keyboard_active())
                        && self.is_shell(window))
            })
    }

    pub fn window_under(&self, pos: Point<f64, Logical>) -> Option<(&Window, Point<i32, Logical>)> {
        self.space
            .elements()
            .rev()
            .filter(|w| self.window_is_presented(w))
            .find_map(|w| {
                let location = self.space.element_location(w)? - w.geometry().loc;
                if self.space.element_bbox(w)?.to_f64().contains(pos)
                    && w.is_in_input_region(&(pos - location.to_f64()))
                {
                    Some((w, location))
                } else {
                    None
                }
            })
    }
}
