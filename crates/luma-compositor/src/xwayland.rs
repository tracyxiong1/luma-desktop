//! Rootless X11 compatibility in this session only. The launcher supplies a private cookie.
use crate::{
    focus::KeyboardFocus,
    grabs::{resize_grab::ResizeEdge, MoveSurfaceGrab, ResizeSurfaceGrab},
    tiling::TileDrag,
    Luma,
};
use smithay::{
    delegate_xwayland_shell,
    desktop::Window,
    input::pointer::{Focus, GrabStartData},
    reexports::{calloop::EventLoop, wayland_server::protocol::wl_surface::WlSurface},
    utils::{Logical, Rectangle, SERIAL_COUNTER},
    wayland::{
        selection::{data_device, primary_selection, SelectionTarget},
        xwayland_shell::{XWaylandShellHandler, XWaylandShellState},
    },
    xwayland::{
        xwm::{Reorder, ResizeEdge as X11ResizeEdge, XwmId},
        X11Surface, X11Wm, XWayland, XWaylandEvent, XwmHandler,
    },
};
use std::process::Stdio;

pub fn start(
    event_loop: &mut EventLoop<'static, Luma>,
    state: &mut Luma,
) -> Result<(), Box<dyn std::error::Error>> {
    let number = std::env::var("LUMA_XWAYLAND_DISPLAY")?.parse()?;
    let environment = ["LUMA_XWAYLAND_AUTH", "LD_LIBRARY_PATH"]
        .into_iter()
        .filter_map(|name| {
            std::env::var(name)
                .ok()
                .map(|value| (name.to_owned(), value))
        });
    let (server, client) = XWayland::spawn(
        &state.display_handle,
        Some(number),
        environment,
        false,
        Stdio::inherit(),
        Stdio::inherit(),
        |_| (),
    )?;
    let handle = event_loop.handle();
    let source = event_loop
        .handle()
        .insert_source(server, move |event, _, state| match event {
            XWaylandEvent::Ready {
                x11_socket,
                display_number,
            } => match X11Wm::start_wm(handle.clone(), x11_socket, client.clone()) {
                Ok(wm) => {
                    state.invalidate_window_owner_source();
                    state.xwayland_generation = state
                        .xwayland_generation
                        .checked_add(1)
                        .expect("Xwayland identity exhausted");
                    state.xwm = Some(wm);
                    state.xdisplay = Some(display_number);
                    println!("LUMA_XWAYLAND_READY :{display_number}");
                }
                Err(error) => {
                    tracing::error!(%error, "X11 WM startup failed");
                    state.loop_signal.stop();
                }
            },
            XWaylandEvent::Error => {
                tracing::error!("XWayland startup failed");
                state.loop_signal.stop();
            }
        })?;
    state.xwayland_source = Some(source);
    Ok(())
}

impl XWaylandShellHandler for Luma {
    fn xwayland_shell_state(&mut self) -> &mut XWaylandShellState {
        &mut self.xwayland_shell_state
    }
    fn surface_associated(&mut self, _: XwmId, _: WlSurface, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.handle_first_map(&window);
            // The first buffer can precede its X11 association; it needs the same
            // layout application as a later wl_surface commit.
            self.apply_window_layout(&window);
        }
        self.needs_redraw = true;
    }
}
delegate_xwayland_shell!(Luma);

impl Luma {
    fn x11_window(&self, x11: &X11Surface) -> Option<Window> {
        self.window_ids
            .keys()
            // Destroy callbacks arrive after alive=false. Numeric XIDs can be
            // reused, so retain the exact surface lifetime even during teardown.
            .find(|w| {
                w.x11_surface()
                    .is_some_and(|surface| surface.same_window_instance(x11))
            })
            .cloned()
    }

    fn insert_x11(&mut self, x11: X11Surface, location: smithay::utils::Point<i32, Logical>) {
        if self.x11_window(&x11).is_some() {
            return;
        }
        let window = Window::new_x11_window(x11);
        self.window_ids.insert(window.clone(), self.next_window_id);
        self.next_window_id += 1;
        self.space.map_element(window.clone(), location, false);
        self.handle_first_map(&window);
        self.needs_redraw = true;
    }

    fn x11_grab(&self, surface: &X11Surface) -> Option<(Window, GrabStartData<Self>)> {
        if !self.remote_input.allows_input() {
            return None;
        }
        let window = self.x11_window(surface)?;
        if !self.window_is_presented(&window) || surface.is_override_redirect() {
            return None;
        }
        let pointer = self.seat.get_pointer()?;
        let grab = pointer.grab_start_data()?;
        // Require the actual pointer grab to belong to this window, not another X11 client.
        if grab.focus.as_ref().map(|(s, _)| &s.0) != surface.wl_surface().as_ref() {
            return None;
        }
        Some((window, grab))
    }
}

impl XwmHandler for Luma {
    fn lifecycle_fence(
        &mut self,
        xwm: XwmId,
        id: u64,
        outcome: Result<(), smithay::xwayland::xwm::LifecycleFenceFailure>,
    ) {
        self.complete_window_owner_fence(xwm, id, outcome);
    }
    fn allow_selection_access(&mut self, xwm: XwmId, target: SelectionTarget) -> bool {
        match target {
            SelectionTarget::Clipboard => self
                .active_window
                .as_ref()
                .and_then(|w| w.x11_surface())
                .is_some_and(|x| x.xwm_id() == Some(xwm)),
            SelectionTarget::Primary => matches!(
                self.seat.get_keyboard().and_then(|keyboard| keyboard.current_focus()),
                Some(KeyboardFocus::X11(_, window)) if window.xwm_id() == Some(xwm)
            ),
        }
    }
    fn send_selection(
        &mut self,
        _: XwmId,
        target: SelectionTarget,
        mime_type: String,
        fd: std::os::fd::OwnedFd,
    ) {
        let result = match target {
            SelectionTarget::Clipboard => {
                data_device::request_data_device_client_selection(&self.seat, mime_type, fd)
                    .map_err(|error| error.to_string())
            }
            SelectionTarget::Primary => {
                primary_selection::request_primary_client_selection(&self.seat, mime_type, fd)
                    .map_err(|error| error.to_string())
            }
        };
        if let Err(error) = result {
            tracing::warn!(?target, %error, "Wayland selection transfer to X11 failed");
        }
    }
    fn new_selection(&mut self, xwm: XwmId, target: SelectionTarget, mime_types: Vec<String>) {
        if self.allow_selection_access(xwm, target) {
            match target {
                SelectionTarget::Clipboard => {
                    self.clipboard_generation += 1;
                    data_device::set_data_device_selection(
                        &self.display_handle,
                        &self.seat,
                        mime_types,
                        xwm,
                    );
                }
                SelectionTarget::Primary => {
                    self.primary_generation += 1;
                    primary_selection::set_primary_selection(
                        &self.display_handle,
                        &self.seat,
                        mime_types,
                        xwm,
                    );
                }
            }
        }
    }
    fn cleared_selection(&mut self, xwm: XwmId, target: SelectionTarget) {
        match target {
            SelectionTarget::Clipboard => {
                if data_device::current_data_device_selection_userdata(&self.seat)
                    .is_some_and(|owner| *owner == xwm)
                {
                    data_device::clear_data_device_selection(&self.display_handle, &self.seat);
                }
            }
            SelectionTarget::Primary => {
                if primary_selection::current_primary_selection_userdata(&self.seat)
                    .is_some_and(|owner| *owner == xwm)
                {
                    primary_selection::clear_primary_selection(&self.display_handle, &self.seat);
                    self.primary_generation += 1;
                }
            }
        }
    }
    fn xwm_state(&mut self, _: XwmId) -> &mut X11Wm {
        self.xwm.as_mut().unwrap()
    }
    fn new_window(&mut self, _: XwmId, _: X11Surface) {}
    fn new_override_redirect_window(&mut self, _: XwmId, _: X11Surface) {}

    fn minimize_request(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.request_minimize_window(&window);
        }
    }

    fn unminimize_request(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.activate(&window);
        }
    }

    fn maximize_axes_request(
        &mut self,
        _: XwmId,
        surface: X11Surface,
        horizontal: bool,
        vertical: bool,
    ) {
        if let Some(window) = self.x11_window(&surface) {
            self.set_x11_maximized_axes(&window, (horizontal, vertical));
        }
    }

    fn fullscreen_request(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.set_window_layout(&window, "fullscreen");
        }
    }

    fn unfullscreen_request(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.set_window_layout(&window, "unfullscreen");
        }
    }

    fn modal_request(&mut self, _: XwmId, surface: X11Surface, modal: bool) {
        if let Err(error) = surface.set_modal(modal) {
            tracing::warn!(%error, "X11 modal state update failed");
            return;
        }
        self.enforce_modal_focus();
    }

    fn property_notify(
        &mut self,
        _: XwmId,
        surface: X11Surface,
        property: smithay::xwayland::xwm::WmWindowProperty,
    ) {
        use smithay::xwayland::xwm::WmWindowProperty;
        if let Some(window) = self.x11_window(&surface) {
            if property == WmWindowProperty::TransientFor {
                self.refresh_window_parent(&window);
                self.sync_minimized_parent(&window);
                self.enforce_modal_focus();
            } else if property == WmWindowProperty::NormalHints {
                self.refresh_x11_tile_hints(&window);
            }
        }
        self.needs_redraw = true;
    }

    fn map_window_request(&mut self, _: XwmId, surface: X11Surface) {
        if let Err(error) = surface.set_mapped(true) {
            tracing::warn!(%error, "X11 map failed");
            return;
        }
        let count = self.space.elements().count() as i32;
        let location = (80 + (count % 4) * 60, 70 + (count % 4) * 50).into();
        let _ = surface.configure(Rectangle::new(location, surface.geometry().size));
        let initial_axes = surface.maximized_axes();
        let initial_fullscreen = surface.is_fullscreen();
        self.insert_x11(surface.clone(), location);
        if let Some(window) = self.x11_window(&surface) {
            if initial_axes != (false, false) {
                self.set_x11_maximized_axes(&window, initial_axes);
            }
            if initial_fullscreen {
                self.set_window_layout(&window, "fullscreen");
            }
        }
    }
    fn mapped_override_redirect_window(&mut self, _: XwmId, surface: X11Surface) {
        let location = surface.geometry().loc;
        self.insert_x11(surface, location);
    }
    fn unmapped_window(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.remove_window(&window);
        }
        if !surface.is_override_redirect() {
            let _ = surface.set_mapped(false);
        }
    }
    fn destroyed_window(&mut self, _: XwmId, surface: X11Surface) {
        if let Some(window) = self.x11_window(&surface) {
            self.remove_window(&window);
        }
    }
    fn configure_request(
        &mut self,
        _: XwmId,
        surface: X11Surface,
        _: Option<i32>,
        _: Option<i32>,
        w: Option<u32>,
        h: Option<u32>,
        _: Option<Reorder>,
    ) {
        if let Some(window) = self.x11_window(&surface) {
            if let Some(layout) = self.window_layouts.get(&window) {
                let geometry = layout
                    .x11
                    .as_ref()
                    .and_then(|state| state.pending)
                    .or_else(|| self.x11_layout_geometry(&window));
                let _ = surface.configure(geometry);
                return;
            }
        }
        let mut geometry = surface.geometry();
        if let Some(width) = w {
            geometry.size.w = width.clamp(1, u16::MAX.into()) as i32;
        }
        if let Some(height) = h {
            geometry.size.h = height.clamp(1, u16::MAX.into()) as i32;
        }
        let _ = surface.configure(geometry);
    }
    fn configure_notify(
        &mut self,
        _: XwmId,
        surface: X11Surface,
        geometry: Rectangle<i32, Logical>,
        _: Option<u32>,
    ) {
        if let Some(window) = self.x11_window(&surface) {
            if self.window_layouts.contains_key(&window) {
                self.x11_layout_configured(&window, geometry);
                return;
            }
            if let Some(location) = self
                .minimized_windows
                .get_mut(&window)
                .or_else(|| self.restoring_windows.get_mut(&window))
            {
                *location = geometry.loc;
            } else {
                self.relocate_window(&window, geometry.loc);
            }
        }
        self.needs_redraw = true;
    }
    fn move_request(&mut self, _: XwmId, surface: X11Surface, _: u32) {
        let Some((window, start_data)) = self.x11_grab(&surface) else {
            return;
        };
        let initial_window_rect = Rectangle::new(
            self.space.element_location(&window).unwrap(),
            window.geometry().size,
        );
        let tile_drag = (self.tile_drag_floating_rect(&window).is_some() && self.can_tile(&window))
            .then(|| TileDrag::new(start_data.location, initial_window_rect));
        if self.window_is_constrained(&window) && tile_drag.is_none() {
            return;
        }
        let grab = MoveSurfaceGrab {
            start_data,
            initial_window_rect,
            window: Some(window),
            tile_drag,
        };
        self.seat.get_pointer().unwrap().set_grab(
            self,
            grab,
            SERIAL_COUNTER.next_serial(),
            Focus::Clear,
        );
    }
    fn resize_request(&mut self, _: XwmId, surface: X11Surface, _: u32, edge: X11ResizeEdge) {
        let Some((window, start_data)) = self.x11_grab(&surface) else {
            return;
        };
        if self.window_is_constrained(&window) {
            return;
        }
        let edges = match edge {
            X11ResizeEdge::Top => ResizeEdge::TOP,
            X11ResizeEdge::Bottom => ResizeEdge::BOTTOM,
            X11ResizeEdge::Left => ResizeEdge::LEFT,
            X11ResizeEdge::Right => ResizeEdge::RIGHT,
            X11ResizeEdge::TopLeft => ResizeEdge::TOP_LEFT,
            X11ResizeEdge::TopRight => ResizeEdge::TOP_RIGHT,
            X11ResizeEdge::BottomLeft => ResizeEdge::BOTTOM_LEFT,
            X11ResizeEdge::BottomRight => ResizeEdge::BOTTOM_RIGHT,
        };
        let rect = Rectangle::new(
            self.space.element_location(&window).unwrap(),
            window.geometry().size,
        );
        let grab = ResizeSurfaceGrab::start(start_data, window, edges, rect);
        self.seat.get_pointer().unwrap().set_grab(
            self,
            grab,
            SERIAL_COUNTER.next_serial(),
            Focus::Clear,
        );
    }
    fn disconnected(&mut self, xwm: XwmId) {
        if let Some(wm) = self.xwm.as_mut() {
            wm.cancel_xdnd(&self.loop_handle);
        }
        self.invalidate_window_owner_source();
        let windows: Vec<_> = self
            .window_ids
            .keys()
            .filter(|w| w.x11_surface().is_some())
            .cloned()
            .collect();
        for window in windows {
            self.remove_window(&window);
        }
        self.xdisplay = None;
        self.cleared_selection(xwm, SelectionTarget::Clipboard);
        self.cleared_selection(xwm, SelectionTarget::Primary);
        self.xwm = None;
        tracing::warn!("XWayland disconnected; native Wayland clients remain running");
    }
}
