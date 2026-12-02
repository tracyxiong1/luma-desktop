// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use smithay::{
    delegate_xdg_foreign, delegate_xdg_shell,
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
        wayland_protocols::xdg::shell::server::xdg_toplevel,
        wayland_server::{
            protocol::{wl_output, wl_seat, wl_surface::WlSurface},
            Resource,
        },
    },
    utils::{Rectangle, Serial},
    wayland::{
        compositor::with_states,
        seat::WaylandFocus,
        shell::xdg::{
            PopupSurface, PositionerState, ToplevelSurface, XdgShellHandler, XdgShellState,
            XdgToplevelSurfaceData,
        },
        xdg_foreign::{XdgForeignHandler, XdgForeignState},
    },
};

use crate::{
    focus::KeyboardFocus,
    grabs::{resize_grab, MoveSurfaceGrab, ResizeSurfaceGrab},
    tiling::TileDrag,
    Luma,
};

impl XdgForeignHandler for Luma {
    fn xdg_foreign_state(&mut self) -> &mut XdgForeignState {
        &mut self.xdg_foreign_state
    }
}

delegate_xdg_foreign!(Luma);

impl XdgShellHandler for Luma {
    fn xdg_shell_state(&mut self) -> &mut XdgShellState {
        &mut self.xdg_shell_state
    }

    fn new_toplevel(&mut self, surface: ToplevelSurface) {
        let count = (self.window_ids.len() % 4) as i32;
        let window = Window::new_wayland_window(surface);
        self.window_ids.insert(window.clone(), self.next_window_id);
        self.next_window_id += 1;
        self.unmapped_windows
            .insert(window, (80 + count * 60, 70 + count * 50).into());
    }

    fn toplevel_destroyed(&mut self, surface: ToplevelSurface) {
        XdgForeignState::remove_toplevel(self, surface.wl_surface());
        let window = self
            .window_ids
            .keys()
            .find(|w| w.toplevel() == Some(&surface))
            .cloned();
        if let Some(window) = window {
            self.remove_window(&window);
        }
        self.needs_redraw = true;
    }

    fn parent_changed(&mut self, surface: ToplevelSurface) {
        let window = self
            .window_ids
            .keys()
            .find(|w| w.toplevel() == Some(&surface))
            .cloned();
        if let Some(window) = window {
            self.refresh_window_parent(&window);
            self.sync_minimized_parent(&window);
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
        let _ = self.popups.track_popup(PopupKind::Xdg(surface));
    }

    fn popup_destroyed(&mut self, _surface: PopupSurface) {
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
            let tile_drag = (self.tile_drag_floating_rect(&window).is_some()
                && self.can_tile(&window))
            .then(|| TileDrag::new(start_data.location, initial_window_rect));
            if self.window_is_constrained(&window) && tile_drag.is_none() {
                return;
            }

            // A late commit from the previous resize must not undo this move.
            resize_grab::cancel(wl_surface);
            self.window_placements.cancel_secondary_restore(&window);

            let presentation_anchor = self
                .presentation_fit(&window)
                .map(|fit| fit.unproject(start_data.location) - initial_window_rect.loc.to_f64());
            let grab = MoveSurfaceGrab {
                start_data,
                initial_window_rect,
                presentation_anchor,
                initial_work_area: self.window_work_area(&window),
                deferred_output_fits: Default::default(),
                window: Some(window),
                tile_drag,
                save_move: false,
            };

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
            let pointer = seat.get_pointer().unwrap();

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
            self.window_placements.cancel_secondary_restore(&window);
            self.floating_position_offsets.remove(&window);
            let canceled_fit = self.cancel_output_fit(&window);

            surface.with_pending_state(|state| {
                state.states.set(xdg_toplevel::State::Resizing);
                if canceled_fit {
                    state.size = Some(initial_window_size);
                }
            });

            crate::gtk_shell::send_pending_configure(&surface);

            let edges = resize_grab::ResizeEdge::from(edges);
            let scale = self.presentation_fit(&window).map_or(1.0, |fit| fit.scale);
            let grab = ResizeSurfaceGrab::start(
                start_data,
                window,
                edges,
                Rectangle::new(initial_window_location, initial_window_size),
                scale,
                None,
            );

            pointer.set_grab(self, grab, serial, Focus::Clear);
            self.set_operation_cursor(Some(edges.cursor()));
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

// Xdg Shell
delegate_xdg_shell!(Luma);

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
pub fn handle_commit<'a>(
    popups: &mut PopupManager,
    mut windows: impl Iterator<Item = &'a Window>,
    surface: &WlSurface,
) {
    // Handle toplevel commits.
    if let Some(window) = windows
        .find(|w| w.toplevel().is_some_and(|top| top.wl_surface() == surface))
        .cloned()
    {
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
            crate::gtk_shell::send_configure(window.toplevel().unwrap());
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
            && self.space.outputs().nth(1).is_none()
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
