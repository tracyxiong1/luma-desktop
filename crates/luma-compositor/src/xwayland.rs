//! Rootless X11 compatibility in this session only. The launcher supplies a private cookie.
use crate::{
    clipboard_history::SelectionOwner,
    focus::KeyboardFocus,
    grabs::{resize_grab::ResizeEdge, MoveSurfaceGrab, ResizeSurfaceGrab},
    tiling::LayoutDrag,
    window_state::fit_window_origin,
    x11_layout::{fit_x11_size, x11_can_fit},
    Luma,
};
use smithay::{
    backend::input::KeyState,
    delegate_xwayland_shell,
    desktop::{utils::bbox_from_surface_tree, PopupManager, Window},
    input::{
        keyboard::{FilterResult, Keycode},
        pointer::{ClickGrab, Focus, GrabStartData},
    },
    reexports::wayland_server::protocol::{
        wl_data_device_manager::DndAction, wl_surface::WlSurface,
    },
    reexports::wayland_server::Resource,
    utils::{Logical, Point, Rectangle, Serial, Size, SERIAL_COUNTER},
    wayland::{
        compositor::get_parent,
        selection::{data_device, primary_selection, SelectionTarget},
        xwayland_shell::{XWaylandShellHandler, XWaylandShellState},
    },
    xwayland::{
        xwm::{Reorder, ResizeEdge as X11ResizeEdge, XdndImportEvent, XdndImportTarget, XwmId},
        X11Surface, X11Wm, XWaylandClientData, XwmHandler,
    },
};
mod cancelled_click;
mod caption;
pub(crate) use caption::{CaptionPress, TitleBarDoubleClick, TitleClicks};
pub(crate) mod caption_text;
mod caption_touch;
pub(crate) use caption_touch::CaptionTouch;
mod drag_barrier;
mod drag_icon;
mod drop_site;
pub(crate) use drop_site::DropSite;
mod outgoing;
pub(crate) use outgoing::{Outgoing, OutgoingRelease};
mod lifecycle;
pub(crate) use lifecycle::XwaylandRuntime;

pub(crate) struct FileOffer {
    id: u64,
    target: XdndImportTarget,
    drag: data_device::ServerDnDGrab<Luma>,
}

#[derive(Clone, Copy)]
struct FrameMoveGeometry {
    rect: Rectangle<i32, Logical>,
    anchor: Option<Point<f64, Logical>>,
    work_area: Option<Rectangle<i32, Logical>>,
    layout_drag: Option<LayoutDrag>,
}

impl Luma {
    pub(crate) fn publish_xwayland_selection(
        &mut self,
        target: SelectionTarget,
        mut mimes: Option<Vec<String>>,
    ) {
        let defer = self.xwm.is_some()
            && mimes.is_some()
            && (self.session_locked() || self.x11_selection_wm(target).is_none());
        // Displace any previous X11 owner now. Clients that query TARGETS
        // immediately cannot read the offer until X11 has focus.
        *self.deferred_x11_selection(target) = if defer {
            mimes.replace(Vec::new())
        } else {
            None
        };
        self.set_xwayland_selection(target, mimes);
    }

    fn set_xwayland_selection(&mut self, target: SelectionTarget, mimes: Option<Vec<String>>) {
        if let Some(xwm) = self.xwm.as_mut() {
            if let Err(error) = xwm.new_selection(target, mimes) {
                tracing::warn!(?target, %error, "Wayland to X11 selection offer failed");
            }
        }
    }

    pub(crate) fn hold_xwayland_clipboard(&mut self) {
        self.deferred_x11_clipboard = None;
        self.set_xwayland_selection(SelectionTarget::Clipboard, Some(Vec::new()));
    }

    pub(crate) fn publish_prepared_xwayland_clipboard(&mut self, mut mimes: Vec<String>) {
        let target = SelectionTarget::Clipboard;
        let defer = self.session_locked() || self.x11_selection_wm(target).is_none();
        let deferred = defer.then(|| std::mem::take(&mut mimes));
        self.deferred_x11_clipboard = None;
        if self.refresh_xwayland_selection(target, mimes, !defer) {
            self.deferred_x11_clipboard = deferred;
        }
    }

    fn refresh_xwayland_selection(
        &mut self,
        target: SelectionTarget,
        mimes: Vec<String>,
        replace_owner: bool,
    ) -> bool {
        let Some(xwm) = self.xwm.as_mut() else {
            return false;
        };
        match xwm.refresh_native_selection(target, mimes, replace_owner) {
            Ok(updated) => updated,
            Err(error) => {
                tracing::warn!(?target, %error, "Wayland to X11 selection refresh failed");
                false
            }
        }
    }

    fn deferred_x11_selection(&mut self, target: SelectionTarget) -> &mut Option<Vec<String>> {
        match target {
            SelectionTarget::Clipboard => &mut self.deferred_x11_clipboard,
            SelectionTarget::Primary => &mut self.deferred_x11_primary,
        }
    }

    fn active_x11_wm(&self) -> Option<XwmId> {
        self.active_window.as_ref()?.x11_surface()?.xwm_id()
    }

    fn primary_x11_wm(focused: Option<&KeyboardFocus>) -> Option<XwmId> {
        match focused {
            Some(KeyboardFocus::X11(_, window)) => window.xwm_id(),
            _ => None,
        }
    }

    fn x11_selection_wm(&self, target: SelectionTarget) -> Option<XwmId> {
        match target {
            SelectionTarget::Clipboard => self.active_x11_wm(),
            SelectionTarget::Primary => Self::primary_x11_wm(
                self.seat
                    .get_keyboard()
                    .and_then(|keyboard| keyboard.current_focus())
                    .as_ref(),
            ),
        }
    }

    pub(crate) fn publish_deferred_x11_selections(&mut self, focused: Option<&KeyboardFocus>) {
        if self.session_locked() {
            return;
        }
        for (target, authority) in [
            (SelectionTarget::Clipboard, self.active_x11_wm()),
            (SelectionTarget::Primary, Self::primary_x11_wm(focused)),
        ] {
            if authority.is_none() {
                continue;
            }
            let Some(mimes) = self.deferred_x11_selection(target).take() else {
                continue;
            };
            // A fresh owner prompts clients to discard any cached empty offer.
            // Requests addressed to the placeholder cannot read the new data.
            self.refresh_xwayland_selection(target, mimes, true);
        }
    }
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
            self.apply_x11_layout(&window);
        }
        self.needs_redraw = true;
    }
}
delegate_xwayland_shell!(Luma);

impl Luma {
    // The XWM reader requires strictly increasing, nonzero tickets. Keep them
    // independent of public owner proof IDs and never reuse them on restart.
    pub(crate) fn next_xwm_fence(&mut self) -> Option<u64> {
        self.last_xwm_fence = self.last_xwm_fence.checked_add(1)?;
        Some(self.last_xwm_fence)
    }

    fn xwayland_drop_site(
        &self,
        location: Point<f64, Logical>,
    ) -> Option<(XdndImportTarget, Point<f64, Logical>)> {
        let (surface, offset) = self.surface_under(location)?;
        let (window, window_origin) = self.window_under(location)?;
        let top = window.toplevel()?.wl_surface();
        let origin = surface.displayed_origin(offset);
        // Match Window::surface_under's tree, not the union with unrelated
        // popups. A passive hint can disappear when the offer is accepted.
        let mut root = surface.surface.clone();
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        let mut bounds = if &root == top {
            let mut bounds = window.bbox();
            bounds.loc += window_origin;
            bounds
        } else {
            let (popup, position) =
                PopupManager::popups_for_surface(top).find(|(p, _)| p.wl_surface() == &root)?;
            let popup_origin =
                window_origin + window.geometry().loc + position - popup.geometry().loc;
            bbox_from_surface_tree(&root, popup_origin)
        };
        if let Some(fit) = self.presentation_fit(window) {
            bounds = Rectangle::from_extremities(
                fit.project(bounds.loc.to_f64()).to_i32_round(),
                fit.project((bounds.loc + bounds.size.to_point()).to_f64())
                    .to_i32_round(),
            )
            .intersection(fit.bounds)?;
        }
        Some((
            XdndImportTarget {
                surface: surface.surface,
                offset: origin,
                bounds,
            },
            origin + (location - offset),
        ))
    }

    fn xwayland_drag_origin(&self) -> Option<(X11Surface, Serial, Point<f64, Logical>)> {
        if !self.remote_input.allows_input() {
            return None;
        }
        self.xwayland_click_origin()
    }

    fn xwayland_click_origin(&self) -> Option<(X11Surface, Serial, Point<f64, Logical>)> {
        if !self.pressed_pointer_buttons.contains(&0x110) {
            return None;
        }
        let (window, serial, start) = self.xwayland_implicit_grab()?;
        (start.button == 0x110).then_some((
            window,
            serial,
            self.seat.get_pointer()?.current_location(),
        ))
    }

    fn xwayland_implicit_grab(&self) -> Option<(X11Surface, Serial, GrabStartData<Self>)> {
        let pointer = self.seat.get_pointer()?;
        let (grab, start) = pointer.with_grab(|serial, grab| {
            grab.downcast_ref::<ClickGrab<Self>>()?;
            Some((serial, grab.start_data().clone()))
        })??;
        let (focus, _) = start.focus.as_ref()?;
        focus.surface.client()?.get_data::<XWaylandClientData>()?;
        self.mapped_windows
            .iter()
            .filter_map(Window::x11_surface)
            .find(|x11| x11.wl_surface().as_ref() == Some(&focus.surface))
            .map(|x11| (x11.clone(), grab, start))
    }

    pub(crate) fn xwayland_file_drag_has_grab(&self) -> bool {
        self.xwm
            .as_ref()
            .and_then(X11Wm::xdnd_import_held)
            .is_some_and(|serial| {
                self.seat
                    .get_pointer()
                    .is_some_and(|pointer| pointer.has_grab(serial))
            })
    }

    pub(crate) fn move_xwayland_file_drag(
        &mut self,
        location: Point<f64, Logical>,
        serial: Serial,
        time: u32,
    ) {
        if !self.xwayland_file_drag_has_grab() {
            self.check_xwayland_crossing(location);
            return;
        }
        let target = self.xwayland_drop_site(location);
        let site = target.as_ref().map(|(site, _)| site);
        let wm = self.xwm.as_mut().unwrap();
        if let Err(error) = wm.move_xdnd_import(site.cloned()) {
            tracing::warn!(%error, "failed to position the XWayland drop site");
            self.cancel_xwayland_file_drag();
            return;
        }
        let current = site.and_then(|site| wm.xdnd_import_offer(site));
        self.track_xwayland_drop_site(site, true);
        if let Some(offer) = self.xwayland_file_offer.as_mut() {
            if let Some((_, point)) = target.filter(|_| current == Some(offer.id)) {
                offer.drag.external_motion(
                    (offer.target.surface.clone(), offer.target.offset),
                    point,
                    serial,
                    time,
                );
            } else {
                self.withdraw_xwayland_file_offer();
            }
        }
    }

    pub(crate) fn release_xwayland_file_drag(&mut self, location: Point<f64, Logical>) {
        self.xwayland_drop_target = None;
        if self.xwayland_file_drag_has_grab() {
            let target = self.xwayland_drop_site(location).map(|(site, _)| site);
            let wm = self.xwm.as_mut().unwrap();
            wm.release_xdnd_import(target.as_ref(), &self.loop_handle);
            if !wm.xdnd_import_pending() {
                self.withdraw_xwayland_file_offer();
            }
        }
    }

    pub(crate) fn withdraw_xwayland_file_offer(&mut self) {
        if let Some(offer) = self.xwayland_file_offer.take() {
            offer.drag.external_cancel();
        }
    }

    pub(crate) fn withdraw_xwayland_file_offer_id(&mut self, id: u64) {
        if self
            .xwayland_file_offer
            .as_ref()
            .is_some_and(|offer| offer.id == id)
        {
            self.withdraw_xwayland_file_offer();
        }
    }

    pub(crate) fn expire_xwayland_file_drag(&mut self) {
        self.expire_pending_outgoing();
        self.expire_xwayland_crossing();
        let Some(wm) = self.xwm.as_mut() else {
            return;
        };
        let lost_grab = wm.xdnd_import_held().is_some_and(|serial| {
            !self
                .seat
                .get_pointer()
                .is_some_and(|pointer| pointer.has_grab(serial))
        });
        if lost_grab {
            self.cancel_xwayland_file_drag();
        } else if wm.expire_xdnd_import(&self.loop_handle).is_some() {
            self.xwayland_drop_target = None;
            self.withdraw_xwayland_file_offer();
        }
    }

    pub(crate) fn cancel_xwayland_file_drag(&mut self) {
        self.xwayland_drop_target = None;
        if let Some(wm) = self.xwm.as_mut() {
            wm.cancel_xdnd_import(&self.loop_handle);
        }
        self.withdraw_xwayland_file_offer();
    }

    pub(crate) fn retire_xwayland_file_drag_input(&mut self, time: u32) -> bool {
        self.cancel_pending_outgoing();
        let grabbed = self.xwayland_file_drag_has_grab();
        let pointer = self.seat.get_pointer().filter(|_| grabbed);
        let over_native_target = pointer.as_ref().is_some_and(|pointer| {
            self.xwayland_file_offer.as_ref().is_some_and(|offer| {
                self.xwayland_drop_site(pointer.current_location())
                    .is_some_and(|(site, _)| site == offer.target)
            })
        });
        let origin = pointer
            .and_then(|pointer| pointer.grab_start_data())
            .and_then(|start| start.focus.map(|(focus, _)| focus.surface));
        self.cancel_xwayland_file_drag();

        // The X11 toolkit also holds an input grab. Cancel it while the original
        // XWayland keyboard focus can still receive the event.
        if let Some(keyboard) = self.seat.get_keyboard().filter(|keyboard| {
            keyboard.current_focus().is_some_and(|focus| {
                matches!(&focus, KeyboardFocus::X11(surface, _) if Some(surface) == origin.as_ref())
            })
        }) {
            for state in [KeyState::Pressed, KeyState::Released] {
                keyboard.input::<(), _>(
                    self,
                    Keycode::from(9u32),
                    state,
                    SERIAL_COUNTER.next_serial(),
                    time,
                    |_, _, _| FilterResult::Forward,
                );
            }
        }
        over_native_target
    }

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

    fn insert_x11(&mut self, x11: X11Surface, before_output_fit: Option<Size<i32, Logical>>) {
        if self.x11_window(&x11).is_some() {
            return;
        }
        let geometry = x11.geometry();
        let window = Window::new_x11_window(x11);
        if let Some(preferred) = before_output_fit {
            let layout = self.window_layouts.entry(window.clone()).or_default();
            layout.floating = Some(geometry);
            layout.before_output_fit = Some(preferred);
        }
        self.register_window(&window, None);
        self.space.map_element(window.clone(), geometry.loc, false);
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
        if grab.focus.as_ref().map(|(s, _)| &s.surface) != surface.wl_surface().as_ref() {
            return None;
        }
        Some((window, grab))
    }

    fn begin_frame_move(&mut self, window: Window, start_data: GrabStartData<Self>) -> bool {
        let Some(geometry) = self.frame_move_geometry(&window, start_data.location) else {
            return false;
        };
        if let Some(top) = window.toplevel() {
            // Same rule as xdg_toplevel.move: a late resize cannot undo a move.
            crate::grabs::resize_grab::cancel(top.wl_surface());
            self.window_store.take_resize_output(&window);
        }
        self.window_placements.cancel_secondary_restore(&window);
        let grab = MoveSurfaceGrab {
            start_data,
            initial_window_rect: geometry.rect,
            pointer_remap: Default::default(),
            alignment: Default::default(),
            presentation_anchor: geometry.anchor,
            initial_output: self.window_output(&window).cloned(),
            initial_work_area: geometry.work_area,
            deferred_output_fits: Default::default(),
            window: Some(window),
            layout_drag: geometry.layout_drag,
            save_move: false,
        };
        self.seat.get_pointer().unwrap().set_grab(
            self,
            grab,
            SERIAL_COUNTER.next_serial(),
            Focus::Clear,
        );
        self.set_operation_cursor(Some(smithay::input::pointer::CursorIcon::Grabbing));
        true
    }

    pub(crate) fn begin_frame_resize(
        &mut self,
        window: Window,
        start_data: GrabStartData<Self>,
        edges: ResizeEdge,
    ) {
        let Some(location) = self.space.element_location(&window) else {
            return;
        };
        if self.window_is_constrained(&window) {
            return;
        }
        let rect = Rectangle::new(location, window.geometry().size);
        ResizeSurfaceGrab::start(
            self,
            start_data,
            SERIAL_COUNTER.next_serial(),
            window,
            edges,
            rect,
        );
    }

    fn frame_move_geometry(
        &self,
        window: &Window,
        location: Point<f64, Logical>,
    ) -> Option<FrameMoveGeometry> {
        let initial_window_rect =
            Rectangle::new(self.space.element_location(window)?, window.geometry().size);
        let layout_drag = self.new_layout_drag(window, location, initial_window_rect);
        if self.window_is_constrained(window) && layout_drag.is_none() {
            return None;
        }
        Some(FrameMoveGeometry {
            rect: initial_window_rect,
            anchor: self
                .presentation_fit(window)
                .map(|fit| fit.unproject(location) - initial_window_rect.loc.to_f64()),
            work_area: self.window_work_area(window),
            layout_drag,
        })
    }

    pub(crate) fn x11_geometry_grab_active(&self, window: &Window) -> bool {
        self.touch_sequence
            .caption
            .as_ref()
            .is_some_and(|contact| contact.moves(window))
            || self.seat.get_pointer().is_some_and(|pointer| {
                pointer
                    .with_grab(|_, grab| {
                        grab.downcast_ref::<MoveSurfaceGrab>()
                            .is_some_and(|g| g.window.as_ref() == Some(window))
                            || grab
                                .downcast_ref::<ResizeSurfaceGrab>()
                                .is_some_and(|g| g.window() == window)
                    })
                    .unwrap_or(false)
            })
    }
}

impl XwmHandler for Luma {
    fn xdnd_import(&mut self, xwm: XwmId, event: XdndImportEvent) {
        if self.xwm.as_ref().map(X11Wm::id) != Some(xwm) {
            return;
        }
        match event {
            XdndImportEvent::Owner { owner, timestamp } => {
                // XFixes can reach the XWM after the corresponding physical
                // crossing. Keep only that as-yet unclaimed sample.
                let crossing = self
                    .xwayland_drop_target
                    .take()
                    .filter(|site| !site.published);
                self.cancel_xwayland_file_drag();
                self.xwayland_drop_target = crossing;
                let Some((window, grab, location)) =
                    self.xwayland_drag_origin().filter(|_| owner != 0)
                else {
                    return;
                };
                if self
                    .xwm
                    .as_mut()
                    .unwrap()
                    .begin_xdnd_import(&window, grab, owner, timestamp)
                {
                    tracing::debug!(?grab, "tracking X11 drag origin");
                    self.clear_dock_folder_release();
                    self.move_xwayland_file_drag(
                        location,
                        SERIAL_COUNTER.next_serial(),
                        self.start_time.elapsed().as_millis() as u32,
                    );
                    self.arm_fullscreen_dock_for_file_drag();
                }
            }
            XdndImportEvent::Enter { id, target } => {
                let Some(pointer) = self.seat.get_pointer() else {
                    return;
                };
                let location = pointer.current_location();
                if !self.xwayland_file_drag_has_grab() {
                    return;
                }
                let Some((_, point)) = self
                    .xwayland_drop_site(location)
                    .filter(|(site, _)| site == &target)
                else {
                    return;
                };
                self.withdraw_xwayland_file_offer();
                let mut mime_types = vec!["text/uri-list".to_owned()];
                // Only the Dock can refuse a stale, already negotiated drop
                // without requesting the source's file list.
                mime_types.extend(self.dock_x11_offer_marker(&target.surface, id));
                let metadata = data_device::SourceMetadata {
                    mime_types,
                    dnd_action: DndAction::Copy,
                };
                let mut drag = data_device::ServerDnDGrab::new_external(
                    &self.display_handle,
                    self.seat.clone(),
                    id,
                    metadata,
                );
                drag.external_motion(
                    (target.surface.clone(), target.offset),
                    point,
                    SERIAL_COUNTER.next_serial(),
                    self.start_time.elapsed().as_millis() as u32,
                );
                self.xwayland_file_offer = Some(FileOffer { id, target, drag });
            }
            XdndImportEvent::Leave { id } => {
                self.withdraw_xwayland_file_offer_id(id);
            }
            XdndImportEvent::Drop { id } => {
                if self
                    .xwayland_file_offer
                    .as_ref()
                    .is_some_and(|offer| offer.id == id)
                {
                    let offer = self.xwayland_file_offer.take().unwrap();
                    let validated = if self.remote_input.allows_input() {
                        offer.drag.external_drop()
                    } else {
                        offer.drag.external_cancel();
                        false
                    };
                    self.record_dock_folder_release(
                        Some(&offer.target.surface),
                        validated,
                        Some(id),
                    );
                    if validated {
                        return;
                    }
                }
                self.cancel_xwayland_file_drag();
            }
        }
    }
    fn lifecycle_fence(
        &mut self,
        xwm: XwmId,
        id: u64,
        outcome: Result<(), smithay::xwayland::xwm::LifecycleFenceFailure>,
    ) {
        if !self.outgoing_fence(xwm, id, outcome.is_ok())
            && !self.finish_xwayland_drop_site(xwm, id, outcome.is_ok())
        {
            self.complete_window_owner_fence(xwm, id, outcome);
        }
    }
    fn allow_selection_access(&mut self, xwm: XwmId, target: SelectionTarget) -> bool {
        !self.session_locked() && self.x11_selection_wm(target) == Some(xwm)
    }
    fn send_selection(
        &mut self,
        _: XwmId,
        target: SelectionTarget,
        mime_type: String,
        fd: std::os::fd::OwnedFd,
    ) {
        if target == SelectionTarget::Clipboard {
            if let Some(id) = self.remote_clipboard_id() {
                self.deliver_remote_clipboard(id, &mime_type, fd);
                return;
            }
            let owner = data_device::current_data_device_selection_userdata(&self.seat)
                .as_deref()
                .cloned();
            if let Some(SelectionOwner::History(id)) = owner {
                self.deliver_history_entry(id, &mime_type, fd);
                return;
            }
        }
        let result = match target {
            SelectionTarget::Clipboard => {
                let Some(fd) = self.deliver_x11_protected_paste(&mime_type, fd) else {
                    return;
                };
                let Some(fd) =
                    self.deliver_clipboard_snapshot(self.clipboard_generation, &mime_type, fd)
                else {
                    return;
                };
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
            *self.deferred_x11_selection(target) = None;
            match target {
                SelectionTarget::Clipboard => {
                    self.clipboard_generation += 1;
                    self.observe_history_selection(None);
                    self.observe_remote_clipboard_selection(Some(&mime_types));
                    data_device::set_data_device_selection(
                        &self.display_handle,
                        &self.seat,
                        mime_types,
                        SelectionOwner::Xwayland {
                            xwm,
                            generation: self.clipboard_generation,
                        },
                    );
                }
                SelectionTarget::Primary => {
                    self.primary_generation += 1;
                    primary_selection::set_primary_selection(
                        &self.display_handle,
                        &self.seat,
                        mime_types,
                        SelectionOwner::Xwayland {
                            xwm,
                            generation: self.primary_generation,
                        },
                    );
                }
            }
        }
    }
    fn cleared_selection(&mut self, xwm: XwmId, target: SelectionTarget) {
        match target {
            SelectionTarget::Clipboard => {
                if data_device::current_data_device_selection_userdata(&self.seat).is_some_and(
                    |owner| matches!(&*owner, SelectionOwner::Xwayland { xwm: id, .. } if *id == xwm),
                ) {
                    self.clipboard_generation += 1;
                    self.observe_remote_clipboard_selection(None);
                    data_device::clear_data_device_selection(&self.display_handle, &self.seat);
                }
            }
            SelectionTarget::Primary => {
                if primary_selection::current_primary_selection_userdata(&self.seat).is_some_and(
                    |owner| matches!(&*owner, SelectionOwner::Xwayland { xwm: id, .. } if *id == xwm),
                ) {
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
        self.x11_modal_changed();
    }

    fn window_group_retired(&mut self, _: XwmId) {
        self.x11_modal_changed();
    }

    fn property_notify(
        &mut self,
        _: XwmId,
        surface: X11Surface,
        property: smithay::xwayland::xwm::WmWindowProperty,
    ) {
        use smithay::xwayland::xwm::WmWindowProperty;
        if let Some(window) = self.x11_window(&surface) {
            // Toolkits reset several hints while withdrawing a window.
            // Apply their final caption once the XWM batch (including any
            // unmap) has drained. Never reconfigure an already retired frame.
            if property == WmWindowProperty::TransientFor {
                self.refresh_window_parent(&window);
                self.sync_minimized_parent(&window);
                self.x11_modal_changed();
                self.deferred_x11_captions.insert(window);
            } else if matches!(
                property,
                WmWindowProperty::MotifHints
                    | WmWindowProperty::WindowType
                    | WmWindowProperty::Protocols
            ) {
                self.deferred_x11_captions.insert(window);
            } else if property == WmWindowProperty::Hints {
                self.x11_modal_changed();
            } else if property == WmWindowProperty::NormalHints {
                self.refresh_x11_tile_hints(&window);
            }
        }
        self.needs_redraw = true;
    }

    fn startup_notification_fragment(
        &mut self,
        _: XwmId,
        sender: u32,
        begin: bool,
        data: [u8; 20],
    ) {
        self.external_startups.fragment(
            sender,
            begin,
            data,
            self.next_window_id,
            std::time::Instant::now(),
        );
    }

    fn map_window_request(&mut self, _: XwmId, surface: X11Surface) {
        let initial_axes = surface.maximized_axes();
        let initial_fullscreen = surface.is_fullscreen();
        let requested = surface.geometry().size;
        let count = self.space.elements().count() as i32;
        let location = (80 + (count % 4) * 60, 70 + (count % 4) * 50).into();
        let mut geometry = Rectangle::new(location, requested);
        if initial_axes == (false, false) && !initial_fullscreen && x11_can_fit(&surface) {
            if let Some(area) = self.work_area() {
                if requested.w > area.size.w || requested.h > area.size.h {
                    geometry.size =
                        fit_x11_size(&surface, requested, area.size).unwrap_or(requested);
                }
                geometry.loc = fit_window_origin(geometry, area);
            }
        }
        // Send the geometry on the XWM connection before mapping the frame.
        if let Err(error) = surface.configure(geometry) {
            tracing::warn!(%error, "X11 initial configuration failed");
        }
        if let Err(error) = surface.set_mapped(true) {
            tracing::warn!(%error, "X11 map failed");
            return;
        }
        let before_output_fit = (surface.geometry().size != requested).then_some(requested);
        self.insert_x11(surface.clone(), before_output_fit);
        if let Some(window) = self.x11_window(&surface) {
            if initial_axes != (false, false) {
                self.set_x11_maximized_axes(&window, initial_axes);
            }
            if initial_fullscreen {
                self.set_window_layout(&window, "fullscreen");
            }
        }
    }
    fn mapped_override_redirect_window(&mut self, xwm: XwmId, surface: X11Surface) {
        if surface.window_type() == Some(smithay::xwayland::xwm::WmWindowType::Dnd)
            && self.xwm.as_ref().map(X11Wm::id) == Some(xwm)
        {
            if let Some(runtime) = &self.xwayland_runtime {
                runtime.drag_icon_mapped(surface.window_id());
            }
        }
        self.insert_x11(surface, None);
    }
    fn unmapped_window(&mut self, _: XwmId, surface: X11Surface) {
        self.retire_outgoing_window(&surface);
        if let Some(window) = self.x11_window(&surface) {
            self.remove_window(&window);
        }
        if !surface.is_override_redirect() {
            let _ = surface.set_mapped(false);
        }
    }
    fn destroyed_window(&mut self, _: XwmId, surface: X11Surface) {
        self.retire_outgoing_window(&surface);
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
        // X11 requests size the client area, while the desktop lays out the outer frame.
        let h = h.map(|height| height.saturating_add(surface.server_caption_height() as u32));
        if let Some(window) = self.x11_window(&surface) {
            if self.mapped_windows.contains(&window)
                && self.window_layouts.get(&window).is_some_and(|layout| {
                    layout.before_output_fit.is_some()
                        && layout.floating.is_some_and(|rect| {
                            w.is_some_and(|width| width != rect.size.w as u32)
                                || h.is_some_and(|height| height != rect.size.h as u32)
                        })
                })
            {
                self.cancel_output_fit(&window);
            }
            if let Some(layout) = self.window_layouts.get(&window) {
                let geometry = layout
                    .x11
                    .as_ref()
                    .and_then(|state| state.pending)
                    .or_else(|| {
                        if layout.before_output_fit.is_some() {
                            Some(surface.geometry())
                        } else {
                            self.x11_layout_geometry(&window)
                        }
                    });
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
            if self.x11_layout_configured(&window, geometry) {
                return;
            }
            if let Some(location) = self
                .minimized_windows
                .get_mut(&window)
                .or_else(|| self.window_store.restoring_mut(&window))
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
        self.begin_frame_move(window, start_data);
    }
    fn resize_request(&mut self, _: XwmId, surface: X11Surface, _: u32, edge: X11ResizeEdge) {
        let Some((window, start_data)) = self.x11_grab(&surface) else {
            return;
        };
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
        self.begin_frame_resize(window, start_data, edges);
    }
    fn disconnected(&mut self, xwm: XwmId) {
        self.cancel_pending_outgoing();
        self.external_startups = Default::default();
        self.cancel_xwayland_file_drag();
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
        self.deferred_x11_clipboard = None;
        self.deferred_x11_primary = None;
        self.xwm = None;
        self.retire_xwayland_process();
        tracing::warn!("XWayland disconnected; native Wayland clients remain running");
    }
}
