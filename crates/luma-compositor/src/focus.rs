use crate::{shell_input::InputOrigin, Luma};
use smithay::{
    backend::input::{KeyState, Keycode},
    desktop::{PopupKind, Window},
    input::{
        keyboard::{keysyms, KeyboardTarget, KeysymHandle, ModifiersState},
        Seat, SeatHandler,
    },
    reexports::wayland_server::{protocol::wl_surface::WlSurface, Resource},
    utils::{IsAlive, Logical, Point, Serial},
    wayland::{compositor::with_states, seat::WaylandFocus, shell::xdg::XdgToplevelSurfaceData},
    xwayland::X11Surface,
};
use std::borrow::Cow;

const MAX_POPUP_FOCUS_SURFACES: usize = 64;

#[derive(Clone, Debug, PartialEq)]
pub enum KeyboardFocus {
    Wayland(WlSurface),
    X11(WlSurface, Box<X11Surface>),
}

/// A Shell popup borrows the seat, possibly from an application. Keep the actual resources,
/// including destroyed popup surfaces, instead of an asynchronously read ID.
pub struct ShellPopupFocus {
    origin: InputOrigin,
    shell: Window,
    target: Option<Window>,
    surfaces: Vec<WlSurface>,
}

impl ShellPopupFocus {
    fn contains(&self, focus: &KeyboardFocus) -> bool {
        self.shell
            .wl_surface()
            .is_some_and(|surface| *surface == *focus.surface())
            || self.surfaces.contains(focus.surface())
    }
}

impl KeyboardFocus {
    /// The app ID is a client hint for key and gesture conventions, never an ownership proof.
    pub(crate) fn wayland_app_matches(&self, matches: impl FnOnce(&str) -> bool) -> bool {
        let Self::Wayland(surface) = self else {
            return false;
        };
        with_states(surface, |states| {
            states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .is_some_and(|data| data.lock().unwrap().app_id.as_deref().is_some_and(matches))
        })
    }

    pub fn for_window(window: &Window) -> Option<Self> {
        if let Some(x11) = window.x11_surface() {
            Some(Self::X11(x11.wl_surface()?, Box::new(x11.clone())))
        } else {
            Some(Self::Wayland(window.toplevel()?.wl_surface().clone()))
        }
    }

    pub fn surface(&self) -> &WlSurface {
        match self {
            Self::Wayland(surface) | Self::X11(surface, _) => surface,
        }
    }

    fn leave_surface(&self, seat: &Seat<Luma>, data: &mut Luma, serial: Serial) {
        data.ime_gate.focus_changed();
        // A fresh enter, even into the same client, starts a new field.
        data.ime_gate.clear_text_fields();
        match self {
            Self::Wayland(surface) => {
                if let Some(copy) = data.clipboard_copy.as_mut() {
                    copy.left(surface, serial, &mut data.departed_copies);
                }
                KeyboardTarget::leave(surface, seat, data, serial)
            }
            Self::X11(_, window) => KeyboardTarget::leave(&**window, seat, data, serial),
        }
    }
}

impl IsAlive for KeyboardFocus {
    fn alive(&self) -> bool {
        self.surface().alive()
    }
}

impl WaylandFocus for KeyboardFocus {
    fn wl_surface(&self) -> Option<Cow<'_, WlSurface>> {
        Some(Cow::Borrowed(self.surface()))
    }
}

impl From<PopupKind> for KeyboardFocus {
    fn from(popup: PopupKind) -> Self {
        Self::Wayland(popup.wl_surface().clone())
    }
}

impl From<KeyboardFocus> for WlSurface {
    fn from(focus: KeyboardFocus) -> Self {
        focus.surface().clone()
    }
}

impl KeyboardTarget<Luma> for KeyboardFocus {
    fn enter(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        keys: Vec<KeysymHandle<'_>>,
        serial: Serial,
    ) {
        if !data.lock_allows_keyboard(self.surface()) {
            return;
        }
        data.ime_gate.focus_changed();
        match self {
            Self::Wayland(surface) => {
                data.issue_dock_entry(seat, surface, serial);
                KeyboardTarget::enter(surface, seat, data, keys, serial)
            }
            Self::X11(_, window) => KeyboardTarget::enter(&**window, seat, data, keys, serial),
        }
    }
    fn leave(&self, seat: &Seat<Luma>, data: &mut Luma, serial: Serial) {
        self.leave_surface(seat, data, serial);
        // Smithay 0.7 reports a cleared focus through the target's leave hook.
        data.focus_changed(seat, None);
    }
    fn replace(
        &self,
        replaced: Self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        keys: Vec<KeysymHandle<'_>>,
        modifiers: ModifiersState,
        serial: Serial,
    ) {
        // The seat callback will receive the new target after this transition.
        replaced.leave_surface(seat, data, serial);
        self.enter(seat, data, keys, serial);
        self.modifiers(seat, data, modifiers, serial);
    }
    fn key(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        key: KeysymHandle<'_>,
        state: KeyState,
        serial: Serial,
        time: u32,
    ) {
        if !data.lock_allows_keyboard(self.surface()) {
            return;
        }
        match self {
            Self::Wayland(surface) => {
                if let Some(copy) = data.clipboard_copy.as_mut() {
                    copy.delivered(surface, key.raw_code(), state, serial);
                }
                if state == KeyState::Pressed
                    && data
                        .clipboard_menu
                        .tracks_generation(data.clipboard_generation)
                {
                    let opens_menu = key.modified_sym().raw() == keysyms::KEY_Menu
                        || data
                            .shell_input_delivery
                            .is_some_and(|delivery| delivery.shift_f10);
                    data.observe_clipboard_menu_input(seat, surface, serial, opens_menu);
                }
                data.issue_shell_key(
                    seat,
                    surface,
                    key.raw_code().raw().saturating_sub(8),
                    state,
                    serial,
                    time,
                );
                KeyboardTarget::key(surface, seat, data, key, state, serial, time);
                if state == KeyState::Pressed {
                    data.remote_key_redraw
                        .pressed(surface, data.remote_input.input_source());
                }
            }
            Self::X11(surface, window) => {
                // The X server forwards these to its focused client. Only
                // capture gestures that can open a new toplevel.
                let code = key.raw_code().raw().saturating_sub(8);
                if matches!(code, 29 | 97 | 24 | 63) {
                    data.issue_shell_key(seat, surface, code, state, serial, time);
                }
                KeyboardTarget::key(&**window, seat, data, key, state, serial, time)
            }
        }
    }

    fn virtual_key_sent(&self, data: &mut Luma, key: Keycode, state: KeyState, serial: Serial) {
        if let Self::Wayland(surface) = self {
            data.delivered_window_key(surface, key, state, serial);
        }
        if let (Self::Wayland(surface), Some(copy)) = (self, data.clipboard_copy.as_mut()) {
            copy.delivered(surface, key, state, serial);
            if let Some(wait) = data.switcher.pending_copy.as_mut() {
                wait.acknowledge(copy, serial);
            }
        }
    }

    fn modifiers(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        modifiers: ModifiersState,
        serial: Serial,
    ) {
        if !data.lock_allows_keyboard(self.surface()) {
            return;
        }
        match self {
            Self::Wayland(surface) => {
                KeyboardTarget::modifiers(surface, seat, data, modifiers, serial)
            }
            Self::X11(_, window) => {
                KeyboardTarget::modifiers(&**window, seat, data, modifiers, serial)
            }
        }
    }
}

impl Luma {
    pub(crate) fn remote_focus_target(&self) -> Option<Window> {
        self.shell_popup_focus
            .as_ref()
            .and_then(|saved| saved.target.clone())
            .or_else(|| self.retiring_dock_target())
            .or_else(|| {
                self.seat
                    .get_keyboard()?
                    .current_focus()
                    .and_then(|focus| self.window_for_keyboard_focus(&focus))
            })
            .filter(|window| self.popup_return_target_valid(window))
    }

    pub(crate) fn restore_remote_focus(&mut self, window: Window) {
        if self.popup_return_target_valid(&window) {
            let target = self.modal_target(&window);
            if self.popup_return_target_valid(&target) {
                self.activate(&target);
            }
        }
    }

    pub(crate) fn window_for_keyboard_focus(&self, focus: &KeyboardFocus) -> Option<Window> {
        use smithay::{desktop::find_popup_root_surface, wayland::compositor::get_parent};
        let mut surface = focus.surface().clone();
        if let Some(popup) = self.popups.find_popup(&surface) {
            if let Ok(root) = find_popup_root_surface(&popup) {
                surface = root;
            }
        }
        while let Some(parent) = get_parent(&surface) {
            surface = parent;
        }
        self.space
            .elements()
            .find(|window| {
                self.mapped_windows.contains(*window)
                    && window.wl_surface().is_some_and(|s| *s == surface)
            })
            .cloned()
    }

    pub(crate) fn popup_return_target_valid(&self, window: &Window) -> bool {
        window.alive()
            && self.window_ids.contains_key(window)
            && self.mapped_windows.contains(window)
            && self.window_workspace_admitted(window)
            && self.window_on_desktop_scene(window)
            && self.space.element_location(window).is_some()
            && self.window_has_buffer(window)
            && !self.minimized_windows.contains_key(window)
            && self.window_store.restoring(window).is_none()
            && !self.is_shell(window)
            && !window
                .x11_surface()
                .is_some_and(|x| x.is_override_redirect())
    }

    /// Call only after both grabs have been accepted, before changing focus.
    pub fn remember_shell_popup_focus(&mut self, shell: &Window, popup: &WlSurface) {
        if self.remember_dock_popup(shell, popup) {
            return;
        }
        let focused = self.seat.get_keyboard().and_then(|k| k.current_focus());
        let origin = self.capture_shell_input_origin();
        if self.is_shell(shell) {
            if let Some(saved) = self.shell_popup_focus.as_mut().filter(|saved| {
                Some(saved.origin) == origin
                    && saved.shell == *shell
                    && focused.as_ref().is_some_and(|f| saved.contains(f))
            }) {
                saved.surfaces.retain(|surface| {
                    surface.alive() || focused.as_ref().is_some_and(|f| f.surface() == surface)
                });
                if !saved.surfaces.contains(popup) {
                    if saved.surfaces.len() >= MAX_POPUP_FOCUS_SURFACES {
                        // Discard the optional return intent rather than retain
                        // an unbounded chain of cached popup wl_surfaces.
                        self.shell_popup_focus = None;
                    } else {
                        saved.surfaces.push(popup.clone());
                    }
                }
                return;
            }
        }
        self.shell_popup_focus = None;
        let Some(origin) = origin.filter(|_| self.is_shell(shell)) else {
            return;
        };
        let target = focused
            .as_ref()
            .and_then(|focus| self.window_for_keyboard_focus(focus))
            .filter(|window| self.popup_return_target_valid(window));
        // An empty desktop can lend the seat without an application to
        // restore. The popup still owns any keys received during that borrow.
        self.shell_popup_focus = Some(ShellPopupFocus {
            origin,
            shell: shell.clone(),
            target,
            surfaces: vec![popup.clone()],
        });
    }

    pub(crate) fn shell_popup_return(
        &self,
        matches_shell: impl FnOnce(&Window) -> bool,
    ) -> Option<Option<Window>> {
        let saved = self.shell_popup_focus.as_ref()?;
        let focused = self.seat.get_keyboard()?.current_focus()?;
        (self.capture_shell_input_origin() == Some(saved.origin)
            && saved.contains(&focused)
            && self.pending_activation.is_none()
            && matches_shell(&saved.shell))
        .then(|| {
            saved
                .target
                .as_ref()
                .filter(|target| self.popup_return_target_valid(target))
                .cloned()
        })
    }

    pub fn invalidate_popup_return(&mut self, window: &Window) {
        self.invalidate_dock_return(window);
        if let Some(saved) = self.shell_popup_focus.as_mut() {
            if saved.shell == *window {
                self.shell_popup_focus = None;
            } else if saved.target.as_ref() == Some(window) {
                saved.target = None;
            }
        }
    }

    pub fn has_shell_popup_grab(&self) -> bool {
        self.popup_grab
            .as_ref()
            .and_then(|grab| grab.keyboard_grab_start_data().focus.as_ref())
            .and_then(|focus| self.window_for_keyboard_focus(focus))
            .is_some_and(|window| self.is_shell(&window))
    }

    pub fn refresh_keyboard_grab(&mut self) {
        use smithay::wayland::input_method::{InputMethodKeyboardGrab, InputMethodSeat};
        let Some(keyboard) = self.seat.get_keyboard() else {
            return;
        };
        if !self.remote_input.allows_input() {
            self.ime_keyboard_grab = None;
            if keyboard.is_grabbed() {
                keyboard.unset_grab(self);
            }
            return;
        }
        let current_ime = keyboard
            .with_grab(|_, grab| grab.downcast_ref::<InputMethodKeyboardGrab>().cloned())
            .flatten();
        if let Some(ime) = current_ime.as_ref() {
            self.ime_keyboard_grab = Some(ime.clone());
        }
        if !self.seat.input_method().keyboard_grabbed() {
            self.ime_keyboard_grab = None;
        }
        if let Some(popup) = self.popup_grab.as_ref().filter(|p| !p.has_ended()) {
            if current_ime.is_some() || !keyboard.is_grabbed() {
                let serial = popup.serial();
                let grab = smithay::desktop::PopupKeyboardGrab::new(popup);
                if self.has_shell_popup_grab() {
                    keyboard.set_grab(self, crate::ime_gate::ShellTextGrab(grab, serial), serial);
                } else {
                    keyboard.set_grab(self, grab, serial);
                }
            }
        } else if !keyboard.is_grabbed() {
            if let Some(ime) = self.ime_keyboard_grab.clone() {
                keyboard.set_grab(self, ime, smithay::utils::SERIAL_COUNTER.next_serial());
            }
        }
    }

    pub fn cleanup_popup_grab(&mut self) {
        if !self
            .popup_grab
            .as_ref()
            .is_some_and(|grab| grab.has_ended())
        {
            return;
        }
        // A dying Wayland connection can destroy its popup before Core reads
        // EOF on the Shell control socket or withdraws the parent window.
        if let Some(target) = self.shell_popup_return(|shell| {
            shell
                .wl_surface()
                .and_then(|surface| surface.client())
                .is_none()
        }) {
            self.restore_after_borrow_loss(target);
            return;
        }
        // Closing a menu bar popup returns keyboard focus to the app.
        // Qt cancels a pressed Dock button on window deactivation. Deliver
        // its release first, then re-evaluate the original return target.
        if self.pressed_pointer_buttons.contains(&0x110)
            && self
                .shell_popup_focus
                .as_ref()
                .is_some_and(|saved| self.is_menu_bar(&saved.shell))
            && self
                .seat
                .get_pointer()
                .and_then(|p| p.current_focus())
                .is_some_and(|focus| {
                    self.mapped_windows.iter().any(|window| {
                        window.wl_surface().as_deref() == Some(&focus.surface)
                            && self.is_dock(window)
                    })
                })
        {
            return;
        }
        // Pointer ungrab may itself move keyboard focus back to the Shell root.
        // Decide ownership first and restore independently of has_grab(serial).
        let focused = self.seat.get_keyboard().and_then(|k| k.current_focus());
        let restore = self.shell_popup_focus.take().and_then(|saved| {
            let can_restore = focused.as_ref().is_some_and(|f| saved.contains(f))
                && self.is_shell(&saved.shell)
                && self.mapped_windows.contains(&saved.shell)
                && self.pending_activation.is_none();
            saved
                .target
                .filter(|target| can_restore && self.popup_return_target_valid(target))
        });
        self.release_popup_grab();
        self.finish_menu_popup_escape();
        if let Some(original) = restore {
            let target = self.modal_target(&original);
            if self.popup_return_target_valid(&target) {
                self.activate(&target);
            }
        }
    }

    pub fn release_popup_grab(&mut self) {
        // Explicit activation and switcher entry replace the old return intent.
        self.shell_popup_focus = None;
        let Some(grab) = self.popup_grab.take() else {
            return;
        };
        let serial = smithay::utils::SERIAL_COUNTER.next_serial();
        if let Some(pointer) = self.seat.get_pointer() {
            if pointer.has_grab(grab.serial()) {
                let location = pointer.current_location();
                let under = self.surface_under(location);
                pointer.motion(
                    self,
                    under,
                    &smithay::input::pointer::MotionEvent {
                        location,
                        serial,
                        time: self.start_time.elapsed().as_millis() as u32,
                    },
                );
                pointer.unset_grab(self, serial, self.start_time.elapsed().as_millis() as u32);
                pointer.frame(self);
            }
        }
        if let Some(keyboard) = self.seat.get_keyboard() {
            if keyboard.has_grab(grab.serial()) {
                keyboard.unset_grab(self);
                let next = grab.current_grab().filter(IsAlive::alive).filter(|focus| {
                    self.space.elements().any(|window| {
                        self.mapped_windows.contains(window)
                            && !self.is_wallpaper(window)
                            && (!self.is_desktop_items(window)
                                || self.desktop_items_keyboard_active())
                            && window
                                .wl_surface()
                                .is_some_and(|surface| *surface == *focus.surface())
                    })
                });
                keyboard.set_focus(self, next, serial);
            }
        }
    }

    pub fn update_activation(&mut self, focused: Option<&KeyboardFocus>) {
        self.update_dock_keyboard_focus(focused);
        if self
            .shell_popup_focus
            .as_ref()
            .is_some_and(|saved| focused.is_some_and(|focus| !saved.contains(focus)))
        {
            self.shell_popup_focus = None;
        }
        let previous = self.active_window.clone();
        self.active_window = focused.and_then(|focus| self.window_for_keyboard_focus(focus));
        self.publish_deferred_x11_selections(focused);
        if previous != self.active_window {
            self.cancel_work_rail_keyboard();
            self.revoke_client_activation();
            self.cancel_switcher_on_focus_change(previous.as_ref());
        }
        if let Some(window) = self.active_window.as_ref().filter(|w| !self.is_shell(w)) {
            if self.grouped_work.enabled && self.grouped_work_window(window) {
                self.grouped_work.anchor = Some(window.clone());
            }
            if let Some(id) = self.window_ids.get(window) {
                self.workspaces.focus(*id);
                self.applications.activated(*id);
            }
        }
        for window in self.space.elements() {
            window.set_activated(self.active_window.as_ref() == Some(window));
            if let Some(top) = window.toplevel() {
                crate::gtk_shell::send_pending_configure(top);
            }
        }
        self.needs_redraw = true;
    }

    pub fn handle_first_map(&mut self, window: &Window) {
        let Some(surface) = window.wl_surface() else {
            return;
        };
        if !self.window_has_buffer(window) {
            return;
        }
        self.finish_window_restore(window);
        if self.mapped_windows.contains(window) {
            return;
        }
        if let Some(location) = self.window_store.take_unmapped(window) {
            self.space.map_element(window.clone(), location, false);
        }
        self.send_scale(&surface);
        self.mapped_windows.insert(window.clone());
        if self.is_shell(window) {
            self.layout_shell();
            if self.is_search_content_dialog(window)
                || (self.is_desktop_content_dialog(window)
                    && !self.enter_desktop_items_dialog(window))
            {
                self.activate(window);
            }
            return;
        }
        if self.trusted_portal_surface(&surface) && !self.screenshot.is_file_chooser(&surface) {
            self.cancel_overview();
            self.assign_window_workspace(window, None);
            self.claim_window_workspace(window);
            if let Some(location) = self.space.element_location(window) {
                let position = self.clamp_window_location(window, location);
                self.relocate_window(window, position);
            }
            self.activate(window);
            return;
        }
        if window
            .x11_surface()
            .is_some_and(|x| x.is_override_redirect())
        {
            // Menus keep their X11 coordinates and focus policy, but belong to
            // their transient parent's fullscreen scene from their first buffer.
            self.refresh_window_parent(window);
            return;
        }
        // A withdrawn role keeps its previous origin when it maps again.
        struct Presented;
        let first = window.user_data().insert_if_missing(|| Presented);
        let (launch_foreground, launch_authority) = self.launch_first_map(window);
        let parent = self.refresh_window_parent(window);
        if parent.is_none() {
            let placement = self.apply_window_placement(window);
            let (mut location, minimized) = placement.unwrap_or_default();
            // Shell surfaces already occupy the cascade before the first app opens.
            // Use the committed client size and the same work area as Center Window.
            if first
                && placement.is_none()
                && launch_foreground
                && window.toplevel().is_some()
                && !self.is_trusted_portal_window(window)
                && !self.window_layouts.contains_key(window)
                && !self.window_is_constrained(window)
                && self
                    .mapped_windows
                    .iter()
                    .all(|other| other == window || self.is_shell(other))
            {
                location = self
                    .window_work_area(window)
                    .map(|area| Self::centered_window_origin(window, window.geometry().size, area));
            }
            let location = location.or_else(|| self.space.element_location(window));
            if let Some(location) = location {
                // The first committed buffer supplies the actual window size.
                // Use the same bounds as output changes and restore, without
                // raising a newly mapped background window here.
                let position = self.clamp_window_location(window, location);
                self.relocate_window(window, position);
            }
            if minimized && self.minimize_window_state(window) && !launch_foreground {
                self.layout_shell();
                self.enforce_modal_focus();
                return;
            }
        }
        let take_focus = if let Some(parent) = parent {
            self.center_transient(window, &parent);
            if self.sync_minimized_parent(window) {
                return;
            }
            // A transient of an inactive app must not steal another app's focus.
            launch_foreground
                || self.active_window.as_ref() == Some(&parent)
                    && self.trusted_transient_relation(window, &parent)
        } else {
            launch_foreground || first && self.take_new_window_focus(window)
        };
        if take_focus {
            let result = self.activate_with_authority(window, launch_authority.clone());
            if let Some(authority) = &launch_authority {
                self.finish_shell_action(authority, result);
            }
            if result != crate::shell_actions::ActionState::Applied {
                self.layout_shell();
            }
        } else {
            if let Some(active) = self.active_window.clone() {
                // Mapping a background window must not cover the foreground app.
                self.raise_window_ancestors(&active);
            }
            // Mapping puts new windows above the existing panels, even when
            // the desktop has no active application to raise.
            self.layout_shell();
        }
        if window.x11_surface().is_some() {
            self.restore_x11_document_placement(window);
        } else {
            self.remember_initial_profile_placement(window);
        }
        self.enforce_modal_focus();
    }

    /// Stop presenting a native role without destroying its compositor identity.
    pub fn unmap_window(&mut self, window: &Window) {
        let location = self
            .space
            .element_location(window)
            .or_else(|| self.minimized_windows.get(window).copied());
        self.withdraw_window(window, location);
        if let Some(top) = window.toplevel() {
            self.foreign_parents.forget(top.xdg_toplevel());
            use smithay::wayland::{
                compositor::with_states,
                shell::xdg::{SurfaceCachedState, XdgToplevelSurfaceData},
            };
            with_states(top.wl_surface(), |states| {
                *states
                    .data_map
                    .get::<XdgToplevelSurfaceData>()
                    .unwrap()
                    .lock()
                    .unwrap() = Default::default();
                let mut cached = states.cached_state.get::<SurfaceCachedState>();
                *cached.pending() = Default::default();
                *cached.current() = Default::default();
            });
        }
    }

    pub fn remove_window(&mut self, window: &Window) {
        self.window_placements.forget(window);
        self.window_owners.remove(window);
        self.withdraw_window(window, None);
        if let Some(id) = self.forget_window_identity(window) {
            self.workspaces.forget(id);
        }
        self.remove_launch_activation_target(window);
    }

    /// Remove focus, stacking and interactive operations for unmap or destruction.
    fn withdraw_window(&mut self, window: &Window, unmapped: Option<Point<i32, Logical>>) {
        self.forget_ssd_window(window);
        self.ssd_windows.remove(window);
        self.window_store.withdraw_position(window, unmapped);
        self.x11_title_clicks.forget(window);
        self.cancel_startup_fit(window);
        self.window_placements.cancel_secondary_restore(window);
        let shell_return = self
            .dock_return_on_withdrawal(window)
            .or_else(|| self.shell_popup_return(|shell| shell == window));
        self.retire_selected_screenshot_window(window);
        self.withdraw_screencast_window(window);
        if self.grouped_work.anchor.as_ref() == Some(window) {
            self.grouped_work.anchor = None;
            self.grouped_work.cancel_press();
        }
        if self.mapped_windows.contains(window) {
            if let Some(id) = self.window_ids.get(window) {
                self.switcher.withdraw_window(*id);
            }
            // Removing the last desktop item can unmap the grid while the
            // wallpaper's own menu still has the seat. Retire the grid's
            // receipts without stranding that unrelated grab behind an app.
            let grid_under_menu = self.is_desktop_items(window)
                && self
                    .shell_popup_return(|root| self.is_wallpaper(root))
                    .is_some();
            if self.is_wallpaper(window)
                || grid_under_menu
                || self.is_notification(window)
                || self.is_screencast_indicator(window)
                || self.is_overview_status(window)
                || self.is_switcher_preview(window)
                || self.is_work_rail_status(window)
            {
                // Qt withdraws these panels asynchronously. Retire their own
                // authority without invalidating a new host shortcut or input
                // already delivered to another Shell root.
                if let Some(surface) = window.wl_surface() {
                    self.shell_input.revoke_surface(&surface);
                }
            } else if self.is_shell(window) {
                // A later remap of this same role cannot revive pre-withdraw input.
                self.launch_intents.revoke_foreground();
                self.shell_input.revoke();
            }
        }
        self.invalidate_popup_return(window);
        // A remapped xdg role can retain its Window identity. Restore focus
        // only to a mapping that survived lock or disconnection.
        self.session_lock.withdraw_focus(window);
        if self.remote_return_target.as_ref() == Some(window) {
            self.remote_return_target = None;
        }
        let was_active = self.active_window.as_ref() == Some(window);
        self.screenshot.retire_file_chooser_parent(window);
        let parent = self.window_store.take_parent(window);
        let group_return = self.retire_group_modal_return(window);
        self.space.unmap_elem(window);
        self.mapped_windows.remove(window);
        self.minimized_windows.shift_remove(window);
        if let Some(cache) = self.dock_thumbnail_cache.as_mut() {
            cache.forget(window);
        }
        self.window_layouts.remove(window);
        self.window_store.take_restoring(window);
        if self
            .pending_activation
            .as_ref()
            .is_some_and(|p| &p.window == window)
        {
            self.cancel_pending_activation();
        }
        // xdg-shell transfers surviving children to the vanished parent's parent.
        // Update the protocol attributes too, so a later refresh cannot revive it.
        let children: Vec<_> = self.window_store.children(window).cloned().collect();
        for child in children {
            let inherited = parent.as_ref().filter(|candidate| {
                self.mapped_windows.contains(*candidate)
                    && self.trusted_transient_relation(&child, candidate)
            });
            self.window_store.set_parent(&child, inherited.cloned());
            let inherited = self.window_store.parent(&child);
            if let Some(top) = child.toplevel() {
                let surface = inherited.and_then(|p| p.wl_surface().map(|s| s.into_owned()));
                self.foreign_parents.set_local_parent(top, surface);
            }
        }
        self.cancel_window_interactions(window);
        if let Some(parent) = parent.as_ref() {
            self.restore_reopened_secondary_window(parent);
        }
        if let Some(target) = shell_return {
            self.restore_after_borrow_loss(target);
        } else if was_active && !self.return_from_desktop_items_dialog(window) {
            self.focus_next_window(parent.or(group_return));
            self.startup_window_withdrawn(window);
        }
        self.complete_pending_activation();
        self.enforce_modal_focus();
        self.needs_redraw = true;
    }

    pub fn focus_next_window(&mut self, parent: Option<Window>) {
        let next = parent
            .filter(|p| {
                self.mapped_windows.contains(p)
                    && self.window_workspace_admitted(p)
                    && self.window_on_desktop_scene(p)
                    && self.space.element_location(p).is_some()
            })
            .or_else(|| {
                self.space
                    .elements()
                    .rfind(|w| {
                        self.mapped_windows.contains(*w)
                            && self.window_workspace_admitted(w)
                            && self.window_on_desktop_scene(w)
                            && !self.is_shell(w)
                            && !w.x11_surface().is_some_and(|x| x.is_override_redirect())
                    })
                    .cloned()
            });
        if let Some(next) = next {
            self.activate(&next);
        } else {
            self.seat.get_keyboard().unwrap().set_focus(
                self,
                None,
                smithay::utils::SERIAL_COUNTER.next_serial(),
            );
        }
    }

    pub fn cancel_window_interactions(&mut self, window: &Window) {
        self.cancel_window_interactions_inner(window, false);
    }

    pub(crate) fn cancel_window_interactions_for_output_change(&mut self, window: &Window) {
        self.cancel_window_interactions_inner(window, true);
    }

    fn cancel_window_interactions_inner(
        &mut self,
        window: &Window,
        preserve_released_resize: bool,
    ) {
        use crate::grabs::{MoveSurfaceGrab, ResizeSurfaceGrab};
        use smithay::{
            desktop::{find_popup_root_surface, PopupManager},
            input::pointer::Focus,
            wayland::compositor::get_parent,
        };
        self.cancel_window_touch(window);
        let Some(surface) = window.wl_surface() else {
            return;
        };
        let belongs = |focus: &WlSurface| {
            let mut root = focus.clone();
            while let Some(parent) = get_parent(&root) {
                root = parent;
            }
            if let Some(popup) = self.popups.find_popup(&root) {
                if let Ok(parent) = find_popup_root_surface(&popup) {
                    root = parent;
                }
            }
            root == *surface
        };
        let pointer = self.seat.get_pointer().unwrap();
        let cancelled = pointer
            .with_grab(|_, grab| {
                let owns = grab
                    .start_data()
                    .focus
                    .as_ref()
                    .is_some_and(|(s, _)| belongs(&s.surface))
                    || grab
                        .downcast_ref::<MoveSurfaceGrab>()
                        .is_some_and(|g| g.window.as_ref() == Some(window))
                    || grab
                        .downcast_ref::<ResizeSurfaceGrab>()
                        .is_some_and(|g| g.window() == window);
                owns.then(|| grab.start_data().clone())
            })
            .flatten();
        let popups: Vec<_> = PopupManager::popups_for_surface(&surface)
            .map(|(p, _)| p)
            .collect();
        for popup in popups {
            let _ = PopupManager::dismiss_popup(&surface, &popup);
        }
        self.cleanup_popup_grab();
        let serial = smithay::utils::SERIAL_COUNTER.next_serial();
        if let Some(mut start_data) = cancelled {
            // Drain the old press sequence without delivering releases to a
            // new target, even if the original role is destroyed or remapped.
            start_data.focus = None;
            pointer.set_grab(
                self,
                MoveSurfaceGrab {
                    start_data,
                    window: None,
                    initial_window_rect: Default::default(),
                    pointer_remap: Default::default(),
                    alignment: Default::default(),
                    presentation_anchor: None,
                    initial_output: None,
                    initial_work_area: None,
                    deferred_output_fits: Default::default(),
                    layout_drag: None,
                    save_move: false,
                },
                serial,
                Focus::Clear,
            );
            let location = pointer.current_location();
            let under = self.surface_under(location);
            pointer.motion(
                self,
                under,
                &smithay::input::pointer::MotionEvent {
                    location,
                    serial,
                    time: self.start_time.elapsed().as_millis() as u32,
                },
            );
            if self.pressed_pointer_buttons.is_empty() {
                pointer.unset_grab(self, serial, self.start_time.elapsed().as_millis() as u32);
            }
            pointer.frame(self);
        }
        let awaiting_resize = preserve_released_resize
            && window.toplevel().is_some()
            && crate::grabs::resize_grab::waiting_for_final_frame(&surface);
        if !awaiting_resize {
            self.window_store.take_resize_output(window);
            if window.toplevel().is_some() {
                crate::grabs::resize_grab::cancel(&surface);
            }
        }
        self.refresh_modal_pointer();
    }
}
