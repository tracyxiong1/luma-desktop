// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use smithay::{
    desktop::{
        find_popup_root_surface, get_popup_toplevel_coords, PopupKeyboardGrab, PopupKind,
        PopupManager, PopupPointerGrab, PopupUngrabStrategy, Window,
    },
    input::{
        pointer::{Focus, GrabStartData as PointerGrabStartData},
        Seat,
    },
    output::Output,
    reexports::{
        wayland_protocols::xdg::shell::server::{
            xdg_popup::XdgPopup,
            xdg_positioner::XdgPositioner,
            xdg_surface::XdgSurface,
            xdg_toplevel::{self, XdgToplevel},
            xdg_wm_base::XdgWmBase,
        },
        wayland_server::{
            backend::ClientId,
            delegate_dispatch, delegate_global_dispatch,
            protocol::{wl_output, wl_seat, wl_surface::WlSurface},
            Client, DataInit, Dispatch, DisplayHandle, Resource,
        },
    },
    utils::{Rectangle, Serial},
    wayland::{
        compositor::with_states,
        seat::WaylandFocus,
        shell::xdg::{
            PopupSurface, PositionerState, ToplevelSurface, XdgPositionerUserData, XdgShellHandler,
            XdgShellState, XdgShellSurfaceUserData, XdgSurfaceUserData, XdgToplevelSurfaceData,
            XdgWmBaseUserData,
        },
    },
};

use crate::{
    focus::KeyboardFocus,
    grabs::{resize_grab, MoveSurfaceGrab, ResizeSurfaceGrab},
    Luma,
};

impl Luma {
    fn role_window(&self, top: &ToplevelSurface) -> Option<Window> {
        self.window_ids
            .keys()
            .find(|window| {
                window
                    .toplevel()
                    .is_some_and(|role| role.xdg_toplevel() == top.xdg_toplevel())
            })
            .cloned()
    }

    pub(super) fn sync_role_parent(&mut self, top: &ToplevelSurface) -> bool {
        let Some(window) = self.role_window(top) else {
            return false;
        };
        self.refresh_window_parent(&window);
        self.sync_minimized_parent(&window);
        true
    }
}

impl XdgShellHandler for Luma {
    fn xdg_shell_state(&mut self) -> &mut XdgShellState {
        &mut self.xdg_shell_state
    }

    fn new_toplevel(&mut self, surface: ToplevelSurface) {
        let count = (self.window_ids.len() % 4) as i32;
        let window = Window::new_wayland_window(surface);
        self.register_window(&window, Some((80 + count * 60, 70 + count * 50).into()));
    }

    fn toplevel_destroyed(&mut self, surface: ToplevelSurface) {
        self.retire_foreign_role(&surface);
        if let Some(window) = self.role_window(&surface) {
            self.remove_window(&window);
        }
        self.needs_redraw = true;
    }

    fn parent_changed(&mut self, surface: ToplevelSurface) {
        if self.sync_role_parent(&surface) {
            self.enforce_modal_focus();
        }
    }

    fn minimize_request(&mut self, surface: ToplevelSurface) {
        let window = self
            .window_ids
            .keys()
            .find(|w| w.toplevel() == Some(&surface))
            .cloned();
        if let Some(window) = window {
            self.request_minimize_window(&window);
        }
    }

    fn maximize_request(&mut self, surface: ToplevelSurface) {
        self.request_layout(&surface, "maximize", None);
    }
    fn unmaximize_request(&mut self, surface: ToplevelSurface) {
        self.request_layout(&surface, "unmaximize", None);
    }
    fn fullscreen_request(
        &mut self,
        surface: ToplevelSurface,
        output: Option<wl_output::WlOutput>,
    ) {
        let output = output.as_ref().and_then(Output::from_resource);
        self.request_layout(&surface, "fullscreen", output);
    }
    fn unfullscreen_request(&mut self, surface: ToplevelSurface) {
        self.request_layout(&surface, "unfullscreen", None);
    }

    fn new_popup(&mut self, surface: PopupSurface, _positioner: PositionerState) {
        // Toolkits may reuse a hidden wl_surface after destroying its popup
        // role. It was outside the tracked tree during output scale changes.
        self.send_scale(surface.wl_surface());
        self.unconstrain_popup(&surface);
        self.track_clipboard_menu(&surface);
        let _ = self.popups.track_popup(PopupKind::Xdg(surface));
    }

    fn popup_destroyed(&mut self, surface: PopupSurface) {
        self.forget_clipboard_menu(&surface);
        // Finish the focus transition in this protocol dispatch. A physical key
        // can be dispatched before the event loop's end-of-turn cleanup.
        self.popups.cleanup();
        self.cleanup_popup_grab();
        self.refresh_keyboard_grab();
        if let Some(grab) = self.popup_grab.as_ref() {
            let focus = grab.current_grab();
            let serial = grab.serial();
            if let Some(keyboard) = self.seat.get_keyboard() {
                if keyboard.has_grab(serial) {
                    keyboard.set_focus(self, focus, serial);
                }
            }
        }
    }

    fn reposition_request(
        &mut self,
        surface: PopupSurface,
        positioner: PositionerState,
        token: u32,
    ) {
        surface.with_pending_state(|state| {
            let geometry = positioner.get_geometry();
            state.geometry = geometry;
            state.positioner = positioner;
        });
        self.unconstrain_popup(&surface);
        surface.send_repositioned(token);
    }

    fn move_request(&mut self, surface: ToplevelSurface, seat: wl_seat::WlSeat, serial: Serial) {
        if !self.remote_input.allows_input() {
            return;
        }
        let seat = Seat::from_resource(&seat).unwrap();

        let wl_surface = surface.wl_surface();

        if let Some(start_data) = check_grab(&seat, wl_surface, serial) {
            let pointer = seat.get_pointer().unwrap();

            let window = self
                .space
                .elements()
                .find(|w| {
                    w.toplevel()
                        .is_some_and(|top| top.wl_surface() == wl_surface)
                })
                .cloned();
            let Some(window) = window
                .filter(|w| self.mapped_windows.contains(w) && self.window_on_desktop_scene(w))
            else {
                return;
            };
            let initial_window_rect = Rectangle::new(
                self.space.element_location(&window).unwrap(),
                window.geometry().size,
            );
            let layout_drag =
                self.new_layout_drag(&window, start_data.location, initial_window_rect);
            if self.window_is_constrained(&window) && layout_drag.is_none() {
                return;
            }

            // A late commit from the previous resize must not undo this move.
            resize_grab::cancel(wl_surface);
            self.window_store.take_resize_output(&window);
            self.window_placements.cancel_secondary_restore(&window);

            let presentation_anchor = self
                .presentation_fit(&window)
                .map(|fit| fit.unproject(start_data.location) - initial_window_rect.loc.to_f64());
            let mut grab = MoveSurfaceGrab {
                start_data,
                initial_window_rect,
                pointer_remap: Default::default(),
                alignment: Default::default(),
                presentation_anchor,
                initial_output: self.window_output(&window).cloned(),
                initial_work_area: self.window_work_area(&window),
                deferred_output_fits: Default::default(),
                window: Some(window),
                layout_drag,
                save_move: false,
            };

            // A client can wait for a drag threshold before requesting the move.
            // Its last motion may already have arrived in the same input batch.
            // A tiled window still waits for a subsequent gesture to detach.
            let location = pointer.current_location();
            if grab.layout_drag.is_none() && location != grab.start_data.location {
                grab.move_to_pointer(self, location);
            }
            pointer.set_grab(self, grab, serial, Focus::Clear);
            self.set_operation_cursor(Some(smithay::input::pointer::CursorIcon::Grabbing));
        }
    }

    fn resize_request(
        &mut self,
        surface: ToplevelSurface,
        seat: wl_seat::WlSeat,
        serial: Serial,
        edges: xdg_toplevel::ResizeEdge,
    ) {
        if !self.remote_input.allows_input() {
            return;
        }
        let seat = Seat::from_resource(&seat).unwrap();

        let wl_surface = surface.wl_surface();

        if let Some(start_data) = check_grab(&seat, wl_surface, serial) {
            let window = self
                .space
                .elements()
                .find(|w| {
                    w.toplevel()
                        .is_some_and(|top| top.wl_surface() == wl_surface)
                })
                .cloned();
            let Some(window) = window.filter(|w| {
                self.mapped_windows.contains(w)
                    && self.window_on_desktop_scene(w)
                    && !self.window_is_constrained(w)
            }) else {
                return;
            };
            let initial_window_location = self.space.element_location(&window).unwrap();
            let initial_window_size = window.geometry().size;
            let edges = resize_grab::ResizeEdge::from(edges);
            ResizeSurfaceGrab::start(
                self,
                start_data,
                serial,
                window,
                edges,
                Rectangle::new(initial_window_location, initial_window_size),
            );
        }
    }

    fn grab(&mut self, surface: PopupSurface, seat: wl_seat::WlSeat, serial: Serial) {
        if self.session_locked() {
            return;
        }
        // Retire denied Shell roles even while Remote is draining/fenced.
        let Ok(authorization) = self.authorize_popup_grab(&surface, &seat, serial) else {
            return;
        };
        let serial = authorization.serial;
        if !self.remote_input.allows_input() {
            surface.send_popup_done();
            return;
        }
        let Some(seat) = Seat::from_resource(&seat) else {
            return;
        };
        self.popups.cleanup();
        self.cleanup_popup_grab();
        let popup_surface = surface.wl_surface().clone();
        let kind = PopupKind::Xdg(surface);
        let root_window = find_popup_root_surface(&kind).ok().and_then(|root| {
            self.space
                .elements()
                .find(|w| w.wl_surface().is_some_and(|s| *s == root))
                .cloned()
        });
        let Some(root_window) = root_window else {
            return;
        };
        if !self.window_on_desktop_scene(&root_window) {
            if let PopupKind::Xdg(popup) = &kind {
                popup.send_popup_done();
            }
            return;
        }
        let Some(root) = KeyboardFocus::for_window(&root_window) else {
            return;
        };
        let Ok(mut grab) = self.popups.grab_popup(root, kind, &seat, serial) else {
            return;
        };
        let keyboard = seat.get_keyboard();
        let pointer = seat.get_pointer();
        let ime = keyboard.as_ref().and_then(|keyboard| {
            keyboard
                .with_grab(|_, grab| {
                    grab.downcast_ref::<smithay::wayland::input_method::InputMethodKeyboardGrab>()
                        .cloned()
                })
                .flatten()
        });
        // Validate both devices before changing either device's focus or grab.
        if let Some(keyboard) = keyboard.as_ref() {
            if keyboard.is_grabbed()
                && ime.is_none()
                && !(keyboard.has_grab(serial)
                    || keyboard.has_grab(grab.previous_serial().unwrap_or(serial)))
            {
                grab.ungrab(PopupUngrabStrategy::All);
                return;
            }
        }
        if let Some(pointer) = pointer.as_ref() {
            if pointer.is_grabbed()
                && !(pointer.has_grab(serial)
                    || pointer.has_grab(grab.previous_serial().unwrap_or_else(|| grab.serial())))
            {
                grab.ungrab(PopupUngrabStrategy::All);
                return;
            }
        }
        self.remember_shell_popup_focus(&root_window, &popup_surface);
        if ime.is_some() {
            self.ime_keyboard_grab = ime;
        }
        if let Some(keyboard) = keyboard {
            keyboard.set_focus(self, grab.current_grab(), serial);
            keyboard.set_grab(self, PopupKeyboardGrab::new(&grab), serial);
        }
        if let Some(pointer) = pointer {
            pointer.set_grab(self, PopupPointerGrab::new(&grab), serial, Focus::Keep);
        }
        self.popup_grab = Some(grab);
        self.publish_popup_context(authorization);
    }
}

delegate_global_dispatch!(Luma: [XdgWmBase: ()] => XdgShellState);
delegate_dispatch!(Luma: [XdgWmBase: XdgWmBaseUserData] => XdgShellState);
delegate_dispatch!(Luma: [XdgPositioner: XdgPositionerUserData] => XdgShellState);
delegate_dispatch!(Luma: [XdgSurface: XdgSurfaceUserData] => XdgShellState);
delegate_dispatch!(Luma: [XdgPopup: XdgShellSurfaceUserData] => XdgShellState);

impl Dispatch<XdgToplevel, XdgShellSurfaceUserData> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        role: &XdgToplevel,
        request: xdg_toplevel::Request,
        data: &XdgShellSurfaceUserData,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        // A native assignment supersedes an import even if the target is unchanged.
        // In that case Smithay has no parent_changed notification to send.
        if matches!(request, xdg_toplevel::Request::SetParent { .. }) {
            state.foreign_parents.forget(role);
        }
        <XdgShellState as Dispatch<XdgToplevel, XdgShellSurfaceUserData, Self>>::request(
            state, client, role, request, data, display, init,
        );
    }

    fn destroyed(
        state: &mut Self,
        client: ClientId,
        role: &XdgToplevel,
        data: &XdgShellSurfaceUserData,
    ) {
        <XdgShellState as Dispatch<XdgToplevel, XdgShellSurfaceUserData, Self>>::destroyed(
            state, client, role, data,
        );
    }
}

fn check_grab(
    seat: &Seat<Luma>,
    surface: &WlSurface,
    serial: Serial,
) -> Option<PointerGrabStartData<Luma>> {
    let pointer = seat.get_pointer()?;

    // Check that this surface has a click grab.
    if !pointer.has_grab(serial) {
        return None;
    }

    let start_data = pointer.grab_start_data()?;

    let (focus, _) = start_data.focus.as_ref()?;
    // If the focus was for a different surface, ignore the request.
    if !focus.surface.id().same_client_as(&surface.id()) {
        return None;
    }

    Some(start_data)
}

/// Should be called on `WlSurface::commit`
pub fn handle_commit(
    popups: &mut PopupManager,
    top: Option<&ToplevelSurface>,
    surface: &WlSurface,
) {
    if let Some(top) = top {
        debug_assert_eq!(top.wl_surface(), surface);
        let initial_configure_sent = with_states(surface, |states| {
            states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .unwrap()
                .lock()
                .unwrap()
                .initial_configure_sent
        });

        if !initial_configure_sent {
            crate::gtk_shell::send_configure(top);
        }
    }

    // Handle popup commits.
    popups.commit(surface);
    if let Some(popup) = popups.find_popup(surface) {
        match popup {
            PopupKind::Xdg(ref xdg) => {
                if !xdg.is_initial_configure_sent() {
                    // NOTE: This should never fail as the initial configure is always
                    // allowed.
                    xdg.send_configure().expect("initial configure failed");
                }
            }
            PopupKind::InputMethod(ref _input_method) => {}
        }
    }
}

impl Luma {
    fn request_layout(&mut self, surface: &ToplevelSurface, command: &str, output: Option<Output>) {
        if let Some(window) = self
            .window_ids
            .keys()
            .find(|w| w.toplevel() == Some(surface))
            .cloned()
        {
            if !self.set_window_layout_on_output(&window, command, output)
                && surface.is_initial_configure_sent()
            {
                crate::gtk_shell::send_configure(surface);
            }
        }
    }

    fn unconstrain_popup(&self, popup: &PopupSurface) {
        let Ok(root) = find_popup_root_surface(&PopupKind::Xdg(popup.clone())) else {
            return;
        };
        let Some(window) = self
            .space
            .elements()
            .find(|w| w.wl_surface().is_some_and(|s| *s == root))
        else {
            return;
        };

        let Some(output_geo) = self.window_output_rect(window) else {
            return;
        };
        let window_geo = self.space.element_geometry(window).unwrap();

        // The target geometry for the positioner should be relative to its parent's geometry, so
        // we will compute that here.
        let mut target = if self.is_dock(window)
            && self
                .active_shell_popup()
                .is_some_and(|(_, active)| active == popup.wl_surface())
        {
            // The first positioner used the previous output geometry. When Qt
            // resizes the live menu, slide it between the bar and the Dock.
            self.dock_popup_area(output_geo)
        } else {
            self.presentation_fit(window)
                .map_or(output_geo, |fit| fit.source_bounds())
        };
        target.loc -= get_popup_toplevel_coords(&PopupKind::Xdg(popup.clone()));
        target.loc -= window_geo.loc;

        popup.with_pending_state(|state| {
            state.geometry = state.positioner.get_unconstrained_geometry(target);
        });
    }
}
