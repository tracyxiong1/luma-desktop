//! Window lifecycle operations preserve identity and transient relationships.
use smithay::{
    desktop::Window,
    reexports::wayland_protocols::xdg::shell::server::xdg_toplevel,
    utils::{Logical, Point, Rectangle},
    wayland::seat::WaylandFocus,
};

use crate::{shell_actions::ActionState, Luma};

mod store;
pub(crate) use store::WindowStore;

pub(crate) fn fit_window_origin(
    window: Rectangle<i32, Logical>,
    area: Rectangle<i32, Logical>,
) -> Point<i32, Logical> {
    (
        window.loc.x.clamp(
            area.loc.x,
            area.loc.x + (area.size.w - window.size.w).max(0),
        ),
        window.loc.y.clamp(
            area.loc.y,
            area.loc.y + (area.size.h - window.size.h).max(0),
        ),
    )
        .into()
}

impl Luma {
    pub(crate) fn window_group_root(&self, window: &Window) -> Window {
        self.window_store
            .ancestors_inclusive(window)
            .last()
            .unwrap_or(window)
            .clone()
    }

    pub(crate) fn window_group(&self, window: &Window) -> Vec<Window> {
        let mut group = self.window_store.subtree(self.window_group_root(window));
        // An unmapped intermediate role must not hide a mapped descendant.
        group.retain(|w| self.mapped_windows.contains(w) && self.window_ids.contains_key(w));
        group.sort_by_key(|w| self.window_ids.get(w).copied().unwrap_or_default());
        group
    }

    /// An accepted explicit request supersedes earlier complete focus gestures.
    /// Passive parent/child state synchronization must not create this barrier.
    pub fn request_minimize_window(&mut self, window: &Window) -> bool {
        if !self.minimize_window(window) {
            return false;
        }
        self.note_focus_choice_without_receipt();
        true
    }

    pub fn minimize_window(&mut self, window: &Window) -> bool {
        if !self.minimize_window_state(window) {
            return false;
        }
        self.save_window_minimization(&self.window_group_root(window));
        true
    }

    fn application_window_roots(&self, application: u64) -> Vec<(Window, u64)> {
        let Some(app) = self
            .applications
            .model
            .iter()
            .find(|app| app.id == application && app.root_window_ids.len() > 1)
        else {
            return Vec::new();
        };
        self.window_ids
            .iter()
            .filter(|(window, id)| {
                app.root_window_ids.contains(id) && self.mapped_windows.contains(*window)
            })
            .map(|(window, id)| (window.clone(), *id))
            .collect()
    }

    pub(crate) fn minimize_application_windows(&mut self, application: u64) -> bool {
        let mut roots = self.application_window_roots(application);
        roots.retain(|(window, _)| {
            !self.minimized_windows.contains_key(window)
                || self.window_store.restoring(window).is_some()
        });
        // Check the entire set before moving any root out of the scene.
        if roots.iter().any(|(window, _)| {
            !self.allows_control(window, crate::placement_protocol::Control::Minimize)
        }) {
            return false;
        }
        let active = self
            .active_window
            .as_ref()
            .map(|window| self.window_group_root(window));
        // Minimize the active group last so focus goes directly to another app.
        roots.sort_by_key(|(window, id)| (active.as_ref() == Some(window), *id));
        let mut all_minimized = !roots.is_empty();
        for (window, _) in roots {
            all_minimized &=
                self.minimize_window(&window) && self.minimized_windows.contains_key(&window);
        }
        all_minimized
    }

    pub(crate) fn restore_application_windows(&mut self, application: u64) -> ActionState {
        let mut roots = self.application_window_roots(application);
        roots.retain(|(window, _)| self.minimized_windows.contains_key(window));
        if roots.is_empty() {
            return ActionState::Failed;
        }
        roots.sort_by_key(|(_, id)| *id);
        for (window, _) in &roots {
            self.restore_minimized(window);
        }
        // The workspace and keyboard focus stay where they were. In
        // particular, restoring a window should not cover the active one.
        if let Some(active) = self.active_window.clone() {
            self.raise_window_ancestors(&active);
        }
        self.refresh_modal_pointer();
        self.needs_redraw = true;
        if roots
            .iter()
            .any(|(window, _)| self.minimized_windows.contains_key(window))
        {
            ActionState::Failed
        } else if roots
            .iter()
            .any(|(window, _)| self.window_store.restoring(window).is_some())
        {
            ActionState::Submitted
        } else {
            ActionState::Applied
        }
    }

    pub(crate) fn move_application_windows_here(
        &mut self,
        application: u64,
        workspace: u64,
    ) -> bool {
        let mut roots = self.application_window_roots(application);
        if roots.len() < 2 || workspace != self.workspaces.active {
            return false;
        }
        roots.retain(|(window, _)| !self.on_current_workspace(window));
        if roots.is_empty()
            || roots
                .iter()
                .any(|(window, _)| !self.can_relocate_window_group(window))
        {
            return false;
        }
        // Preflight the whole selection, then relocate each complete window tree
        // before publishing any focus or scene changes.
        for (window, _) in roots {
            self.relocate_window_group(&window, workspace);
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus();
        true
    }

    pub(crate) fn can_request_window_close(&self, window: &Window) -> bool {
        self.mapped_windows.contains(window)
            && !self.is_shell(window)
            && self.window_store.restoring(window).is_none()
            && self.modal_target(window) == *window
            && window.x11_surface().map_or_else(
                || window.toplevel().is_some(),
                |surface| !surface.is_override_redirect() && surface.supports_close_request(),
            )
    }

    pub(crate) fn request_window_close(&self, window: &Window) -> bool {
        if !self.can_request_window_close(window) {
            return false;
        }
        if let Some(surface) = window.x11_surface() {
            return surface.request_close().unwrap_or_else(|error| {
                tracing::warn!(%error, "X11 window close request failed");
                false
            });
        }
        if let Some(surface) = window.toplevel() {
            surface.send_close();
            return true;
        }
        false
    }

    pub(crate) fn close_after_activation(
        &mut self,
        window: &Window,
        focus: ActionState,
    ) -> ActionState {
        match focus {
            ActionState::Applied if self.request_window_close(window) => ActionState::Submitted,
            ActionState::Applied => ActionState::Failed,
            ActionState::Deferred => {
                // XWayland restores asynchronously. Keep this operation tied to
                // the existing activation authority until the new buffer arrives.
                self.pending_activation
                    .as_mut()
                    .unwrap()
                    .close_after_restore = true;
                ActionState::Deferred
            }
            other => other,
        }
    }

    pub(crate) fn minimize_window_state(&mut self, window: &Window) -> bool {
        if !self.mapped_windows.contains(window)
            || window
                .x11_surface()
                .is_some_and(|x| x.is_override_redirect())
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
            if let Some(location) = self
                .space
                .element_location(window)
                .or_else(|| self.window_store.restoring(window).copied())
            {
                if let Some(x11) = window.x11_surface() {
                    let thumbnail = self
                        .dock_thumbnail_cache
                        .as_ref()
                        .and_then(|cache| cache.capture(window));
                    if let Err(error) = self.xwm.as_mut().unwrap().set_minimized(x11, true) {
                        tracing::warn!(%error, "X11 minimize failed");
                        continue;
                    }
                    if let (Some(cache), Some(texture)) =
                        (&mut self.dock_thumbnail_cache, thumbnail)
                    {
                        cache.remember(window, texture);
                    }
                }
                self.window_store.take_restoring(window);
                self.minimized_windows.insert(window.clone(), location);
                self.space.unmap_elem(window);
                self.invalidate_popup_return(window);
            }
        }
        if self
            .pending_activation
            .as_ref()
            .is_some_and(|p| group.contains(&p.window))
        {
            self.cancel_pending_activation();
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
        let root = self.window_group_root(window);
        let was_minimized = self.minimized_windows.contains_key(&root);
        for window in self.window_group(window) {
            if let Some(location) = self.minimized_windows.get(&window).copied() {
                let area = self
                    .window_work_area(&window)
                    .filter(|_| self.can_restore_floating_position(&window));
                let location = match area {
                    Some(area) => self.restore_floating_position(
                        &window,
                        Rectangle::new(location, window.geometry().size),
                        area,
                    ),
                    None => self.clamp_window_location(&window, location),
                };
                if let Some(x11) = window.x11_surface() {
                    if let Err(error) = self.xwm.as_mut().unwrap().set_minimized(x11, false) {
                        tracing::warn!(%error, "X11 restore failed");
                        self.minimized_windows.insert(window.clone(), location);
                        continue;
                    }
                    self.minimized_windows.shift_remove(&window);
                    self.window_store.begin_restore(&window, location);
                    if !self.reflow_floating_window(&window) {
                        if self.window_layouts.contains_key(&window) {
                            self.configure_window_layout(&window);
                        } else {
                            let _ = x11.configure(Rectangle::new(location, window.geometry().size));
                        }
                    }
                    continue;
                }
                self.minimized_windows.shift_remove(&window);
                self.space.map_element(window.clone(), location, false);
                if let Some(surface) = window.wl_surface() {
                    self.send_scale(&surface);
                }
                if let Some(top) = window.toplevel() {
                    top.with_pending_state(|state| {
                        state.states.unset(xdg_toplevel::State::Suspended);
                    });
                    if !self.reflow_floating_window(&window) {
                        if self
                            .window_layouts
                            .get(&window)
                            .is_some_and(|layout| layout.before_output_fit.is_none())
                        {
                            self.configure_window_layout(&window);
                        } else {
                            crate::gtk_shell::send_pending_configure(top);
                        }
                    }
                }
            }
        }
        if was_minimized
            && !self.minimized_windows.contains_key(&root)
            && self.window_store.restoring(&root).is_none()
        {
            self.save_window_minimization(&root);
            self.restore_reopened_secondary_window(&root);
        }
    }

    /// XWayland may replace wl_surface when its frame is remapped. Wait for
    /// its actual buffer before presenting or sending keyboard enter.
    pub fn finish_window_restore(&mut self, window: &Window) {
        if let Some(location) = self.window_store.take_restoring(window) {
            if let Some(cache) = self.dock_thumbnail_cache.as_mut() {
                cache.forget(window);
            }
            self.space.map_element(window.clone(), location, false);
            if let Some(surface) = window.wl_surface() {
                self.send_scale(&surface);
            }
            // An iconified X11 document had no buffer when restore was requested.
            // Persist the actual remap independently of any pending focus request.
            self.save_window_minimization(window);
            self.restore_reopened_secondary_window(window);
            self.complete_pending_activation();
            if let Some(active) = self.active_window.clone() {
                self.raise_window_ancestors(&active);
            }
            self.layout_shell();
            self.needs_redraw = true;
        }
    }

    pub fn complete_pending_activation(&mut self) {
        self.refresh_shell_actions();
        if let Some(pending) = self.pending_activation.clone() {
            if !self.group_is_restoring(&pending.window) {
                self.pending_activation = None;
                let mut result =
                    self.activate_with_authority(&pending.window, pending.authority.clone());
                if pending.close_after_restore {
                    result = self.close_after_activation(&pending.window, result);
                }
                if let Some(authority) = pending.authority {
                    self.finish_shell_action(&authority, result);
                }
            }
        }
    }

    pub fn group_is_restoring(&self, window: &Window) -> bool {
        self.window_group(window)
            .iter()
            .any(|w| self.window_store.restoring(w).is_some())
    }

    pub fn sync_minimized_parent(&mut self, window: &Window) -> bool {
        let hidden_parent = self
            .window_store
            .parent(window)
            .is_some_and(|parent| self.minimized_windows.contains_key(parent));
        hidden_parent && self.minimize_window_state(window)
    }

    pub fn retained_geometry(&self, window: &Window) -> Option<Rectangle<i32, Logical>> {
        self.space.element_geometry(window).or_else(|| {
            self.minimized_windows
                .get(window)
                .or_else(|| self.window_store.restoring(window))
                .map(|location| Rectangle::new(*location, window.geometry().size))
        })
    }

    pub fn clamp_window_location(
        &self,
        window: &Window,
        location: Point<i32, Logical>,
    ) -> Point<i32, Logical> {
        let unmanaged = window
            .x11_surface()
            .is_some_and(|surface| surface.is_override_redirect());
        let area = self
            .fullscreen_ancestor(window)
            .and_then(|full| self.window_output_rect(full))
            .or_else(|| {
                let output = self.output_for_window_rect(
                    window,
                    Rectangle::new(location, window.geometry().size),
                )?;
                if unmanaged {
                    self.space.output_geometry(output)
                } else {
                    self.output_work_area(output)
                        .map(|area| self.ssd_client_area(window, area))
                }
            });
        area.map_or(location, |area| {
            fit_window_origin(Rectangle::new(location, window.geometry().size), area)
        })
    }
}
