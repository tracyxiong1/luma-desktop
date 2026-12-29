//! Transient and verified X11 window-group modality.
use smithay::{
    backend::renderer::utils::with_renderer_surface_state,
    delegate_xdg_dialog,
    desktop::Window,
    input::pointer::MotionEvent,
    utils::{IsAlive, SERIAL_COUNTER},
    wayland::{
        compositor::with_states,
        seat::WaylandFocus,
        shell::xdg::{dialog::XdgDialogHandler, ToplevelSurface, XdgToplevelSurfaceData},
    },
};

use crate::Luma;

impl XdgDialogHandler for Luma {
    fn modal_changed(&mut self, _: ToplevelSurface, _: bool) {
        self.enforce_modal_focus();
    }
}

delegate_xdg_dialog!(Luma);

impl Luma {
    pub fn window_has_buffer(&self, window: &Window) -> bool {
        window.wl_surface().is_some_and(|surface| {
            surface.alive()
                && with_renderer_surface_state(&surface, |state| state.buffer().is_some())
                    .unwrap_or(false)
        })
    }

    pub fn modal_hint(&self, window: &Window) -> bool {
        if let Some(x11) = window.x11_surface() {
            // Smithay 0.7 calls the _NET_WM_STATE_MODAL accessor is_popup.
            return !x11.is_override_redirect() && x11.is_popup();
        }
        window.toplevel().is_some_and(|top| {
            crate::gtk_shell::modal_hint(top.wl_surface())
                || with_states(top.wl_surface(), |states| {
                    states
                        .data_map
                        .get::<XdgToplevelSurfaceData>()
                        .unwrap()
                        .lock()
                        .unwrap()
                        .modal
                })
        })
    }

    /// Select the topmost group modal, then follow explicit modal children.
    pub fn modal_target(&self, window: &Window) -> Window {
        self.modal_route(window).0
    }

    fn modal_route(&self, window: &Window) -> (Window, Option<(&Window, u32)>) {
        let group_modal = self
            .x11_group_modal(window)
            .filter(|(dialog, _)| !self.is_window_descendant(window, dialog));
        let mut target = group_modal.map_or(window, |(dialog, _)| dialog).clone();
        // Most windows have no transients. Check the reverse index before
        // walking the stacking order, including after each nested dialog.
        let mut visited = Vec::new();
        while self.window_store.children(&target).next().is_some() {
            visited.push(target.clone());
            let child = self.space.elements().rfind(|child| {
                self.window_store.parent(*child) == Some(&target)
                    && self.trusted_transient_relation(child, &target)
                    && self.mapped_windows.contains(*child)
                    && self.window_workspace_admitted(child)
                    && self.modal_hint(child)
                    && self.window_has_buffer(child)
                    && !visited.contains(*child)
            });
            let Some(child) = child else { break };
            target = child.clone();
        }
        (target, group_modal)
    }

    pub(crate) fn modal_activation_target(&mut self, window: &Window) -> Window {
        let (target, group_modal) = self.modal_route(window);
        if let Some((dialog, group)) = group_modal {
            self.x11_group_modal_returns
                .insert(dialog.clone(), (window.clone(), group));
        }
        target
    }

    pub(crate) fn retire_group_modal_return(&mut self, window: &Window) -> Option<Window> {
        let previous = self.x11_group_modal_returns.remove(window);
        self.x11_group_modal_returns
            .retain(|_, (member, _)| member != window);
        // The dialog's X11 resource may already be retired. Check the live
        // member against the group recorded when the input was redirected.
        previous
            .filter(|(member, group)| self.verified_x11_window_group(member) == Some(*group))
            .map(|(member, _)| member)
    }

    pub(crate) fn x11_modal_changed(&mut self) {
        let stale: Vec<_> = self
            .x11_group_modal_returns
            .iter()
            .filter(|(dialog, (member, group))| {
                !self.is_x11_group_modal(dialog)
                    || self.verified_x11_window_group(dialog) != Some(*group)
                    || self.verified_x11_window_group(member) != Some(*group)
                    || self.is_window_descendant(member, dialog)
            })
            .map(|(dialog, _)| dialog.clone())
            .collect();
        for dialog in stale {
            self.x11_group_modal_returns.remove(&dialog);
        }
        self.enforce_modal_focus();
    }

    // An embedded editor may put its own child XID in WM_TRANSIENT_FOR.
    // That XID is not a managed toplevel. Never infer ownership from it or
    // install a lasting parent relation. Only consider the active launch,
    // with both processes independently admitted by XRes and the worker.
    pub(crate) fn foreground_embedded_dialog(&self, dialog: &Window) -> bool {
        let Some(parent) = dialog.x11_surface().and_then(|x| x.is_transient_for()) else {
            return false;
        };
        let Some(active) = self.active_window.as_ref() else {
            return false;
        };
        self.modal_hint(dialog)
            && !self.is_x11_group_modal(dialog)
            && self.window_ids.get(dialog) > self.window_ids.get(active)
            && self.verified_x11_owner_process(active).is_some()
            && self.verified_x11_owner_process(dialog).is_some()
            && self.launch_same_client(dialog, active)
            && self.popup_return_target_valid(active)
            && self.on_current_workspace(dialog)
            && !self.window_ids.keys().any(|window| {
                window
                    .x11_surface()
                    .is_some_and(|x| x.window_id() == parent)
            })
    }

    fn is_x11_group_modal(&self, window: &Window) -> bool {
        self.xwm
            .as_ref()
            .zip(window.x11_surface())
            .is_some_and(|(xwm, surface)| xwm.is_group_modal(surface))
    }

    fn x11_group_modal(&self, window: &Window) -> Option<(&Window, u32)> {
        let group = self.verified_x11_window_group(window)?;
        if !self.window_on_desktop_scene(window) {
            return None;
        }
        self.space
            .elements()
            .rfind(|dialog| {
                self.is_x11_group_modal(dialog)
                    && self.verified_x11_window_group(dialog) == Some(group)
                    && self.trusted_transient_relation(dialog, window)
                    && self.mapped_windows.contains(*dialog)
                    && self.window_workspace_admitted(dialog)
                    && self.window_on_desktop_scene(dialog)
                    && self.window_has_buffer(dialog)
            })
            .map(|dialog| (dialog, group))
    }

    pub fn refresh_window_parent(&mut self, window: &Window) -> Option<Window> {
        let parent = if let Some(parent) = self.screenshot.file_chooser_parent(window) {
            Some(parent.clone())
        } else if let Some(top) = window.toplevel() {
            top.parent().and_then(|surface| {
                self.window_ids
                    .keys()
                    .find(|w| {
                        self.mapped_windows.contains(*w)
                            && w.wl_surface().is_some_and(|s| *s == surface)
                    })
                    .cloned()
            })
        } else {
            window
                .x11_surface()
                .and_then(|x| x.is_transient_for())
                .and_then(|id| {
                    self.window_ids
                        .keys()
                        .find(|w| w.x11_surface().is_some_and(|x| x.window_id() == id))
                        .cloned()
                })
        };
        let parent = parent.filter(|parent| self.trusted_transient_relation(window, parent));
        if !self.window_store.set_parent(window, parent.clone()) {
            return None;
        }
        if parent.is_none() {
            if let Some(top) = window.toplevel() {
                self.foreign_parents.set_local_parent(top, None);
            }
        }
        self.assign_window_workspace(window, parent.as_ref());
        parent
    }

    pub(crate) fn center_transient(&mut self, window: &Window, parent: &Window) {
        if self.window_is_constrained(window) {
            return;
        }
        if window
            .x11_surface()
            .is_some_and(|x| x.is_override_redirect())
        {
            return;
        }
        if self.space.element_location(window).is_none() {
            return;
        }
        if let Some(parent_rect) = self.retained_geometry(parent) {
            let size = window.geometry().size;
            let location = parent_rect.loc
                + smithay::utils::Point::from((
                    (parent_rect.size.w - size.w) / 2,
                    (parent_rect.size.h - size.h) / 2,
                ));
            let location = self.clamp_window_location(window, location);
            if let Some(x11) = window.x11_surface() {
                let _ = x11.configure(smithay::utils::Rectangle::new(location, size));
            }
            self.space.map_element(window.clone(), location, false);
        }
    }

    pub fn enforce_modal_focus(&mut self) {
        // Cancel a newly blocked touch even if the contact remains stationary.
        self.validate_touch_target();
        if let Some(active) = self.active_window.clone() {
            let target = self.modal_target(&active);
            if target != active {
                self.activate(&active);
            }
        }
        self.refresh_modal_pointer();
        self.needs_redraw = true;
    }

    pub fn refresh_modal_pointer(&mut self) {
        self.refresh_layout_pointer(None);
    }

    pub(crate) fn refresh_layout_pointer(&mut self, relocated: Option<&Window>) {
        self.discard_inactive_fullscreen_dock_reveal();
        self.discard_inactive_menu_bar_reveal();
        if !self.remote_input.allows_input() {
            return;
        }
        // Surface commits can refresh hit testing during the rollback. The
        // pinch timer will resolve focus again at the latest cursor position.
        if self.has_deferred_pointer_motion() {
            return;
        }
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        // Complete an existing press/release pair before changing its target.
        if pointer.is_grabbed() {
            return;
        }
        let location = pointer.current_location();
        let under = self.surface_under(location);
        // Staying on the same surface can still change its local coordinates.
        let moved_under_pointer = relocated.is_some_and(|window| {
            window.wl_surface().is_some_and(|root| {
                under
                    .as_ref()
                    .is_some_and(|(focus, _)| focus.surface == *root)
            })
        });
        if moved_under_pointer
            || pointer.current_focus() != under.as_ref().map(|(surface, _)| surface.clone())
        {
            pointer.motion(
                self,
                under,
                &MotionEvent {
                    location,
                    serial: SERIAL_COUNTER.next_serial(),
                    time: self.start_time.elapsed().as_millis() as u32,
                },
            );
            pointer.frame(self);
        }
    }

    pub fn raise_window(&mut self, window: &Window) {
        self.space.raise_element(window, false);
        if let (Some(xwm), Some(x11)) = (self.xwm.as_mut(), window.x11_surface()) {
            if let Err(error) = xwm.raise_window(x11) {
                tracing::warn!(%error, "X11 stacking update failed");
            }
        }
    }

    pub fn raise_window_ancestors(&mut self, window: &Window) {
        let mut chain = vec![window.clone()];
        while let Some(parent) = self.window_store.parent(chain.last().unwrap()) {
            if chain.contains(parent) {
                break;
            }
            chain.push(parent.clone());
        }
        // Raise the whole transient tree, with the focused branch last. Raising
        // only the root would cover non-modal children when restoring its group.
        let mut pending = vec![chain.last().unwrap().clone()];
        let mut raised = Vec::new();
        while let Some(window) = pending.pop() {
            if raised.contains(&window) {
                continue;
            }
            raised.push(window.clone());
            self.raise_window(&window);
            if self.window_store.children(&window).next().is_none() {
                continue;
            }
            let mut children: Vec<_> = self
                .space
                .elements()
                .filter(|child| self.window_store.parent(*child) == Some(&window))
                .cloned()
                .collect();
            children.sort_by_key(|child| chain.contains(child));
            pending.extend(children.into_iter().rev());
        }
    }
}
