// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
mod compositor;
mod data_device;
mod scaling;
pub(crate) mod text_input;
pub(crate) mod xdg_foreign;
mod xdg_shell;

use crate::{clipboard_history::SelectionOwner, focus::KeyboardFocus, Luma};

//
// Wl Seat
//

use smithay::input::{Seat, SeatHandler, SeatState};
use smithay::reexports::wayland_server::protocol::{
    wl_data_source::WlDataSource, wl_surface::WlSurface,
};
use smithay::reexports::wayland_server::{
    backend::{ClientId, ObjectId},
    Resource,
};
use smithay::utils::{Logical, Point, Serial};
use smithay::wayland::output::OutputHandler;
use smithay::wayland::seat::WaylandFocus;
use smithay::wayland::selection::data_device::{
    set_data_device_focus, ClientDndGrabHandler, DataDeviceHandler, DataDeviceState,
    ExternalOfferEvent, ServerDndGrabHandler,
};
use smithay::wayland::selection::primary_selection::{
    set_primary_focus, PrimarySelectionHandler, PrimarySelectionState,
};
use smithay::wayland::selection::{
    clear_destroyed_client_selection, SelectionHandler, SelectionSource, SelectionTarget,
};
use smithay::{delegate_primary_selection, delegate_seat};

impl SeatHandler for Luma {
    type KeyboardFocus = KeyboardFocus;
    type PointerFocus = crate::pointer_focus::PointerFocus;
    type TouchFocus = WlSurface;

    fn seat_state(&mut self) -> &mut SeatState<Luma> {
        &mut self.seat_state
    }

    fn cursor_image(
        &mut self,
        _seat: &Seat<Self>,
        image: smithay::input::pointer::CursorImageStatus,
    ) {
        // A repeated set_cursor can change the hotspot on the same surface.
        self.cursor.image = image;
        self.needs_redraw = true;
    }

    fn focus_changed(&mut self, seat: &Seat<Self>, focused: Option<&KeyboardFocus>) {
        self.clipboard_reads.end_menu_replay();
        self.remote_text_input.reset();
        let dh = &self.display_handle;
        let client = focused
            .filter(|_| !self.session_locked())
            .and_then(|s| dh.get_client(s.surface().id()).ok());
        set_primary_focus(dh, seat, client.clone());
        set_data_device_focus(dh, seat, client);
        self.update_activation(focused);
    }
}

delegate_seat!(Luma);
smithay::delegate_pointer_gestures!(Luma);
impl smithay::wayland::tablet_manager::TabletSeatHandler for Luma {}
smithay::delegate_cursor_shape!(Luma);

//
// Wl Data Device
//

impl SelectionHandler for Luma {
    type SelectionUserData = SelectionOwner;

    fn allow_unfocused_clipboard_selection(
        &self,
        seat: &Seat<Self>,
        device: &ObjectId,
        serial: Serial,
    ) -> bool {
        seat == &self.seat && self.allow_delayed_clipboard_copy(device, serial)
    }

    fn new_selection(
        &mut self,
        target: SelectionTarget,
        source: Option<SelectionSource>,
        seat: Seat<Self>,
    ) {
        if seat != self.seat {
            return;
        }
        let mimes = source.as_ref().map(SelectionSource::mime_types);
        match target {
            SelectionTarget::Clipboard => {
                self.clipboard_menu_selection_changed(mimes.as_deref());
                self.paste_selection_changed(source.as_ref());
                self.clipboard_copy = None;
                self.clipboard_snapshot = None;
                self.clipboard_retired_generation = None;
                self.clipboard_generation += 1;
                self.observe_history_selection(mimes.as_deref());
                if let (Some(source), Some(mimes)) = (source, mimes.as_deref()) {
                    self.capture_clipboard_snapshot(source, mimes);
                }
                if self.clipboard_snapshot.is_some() {
                    self.observe_remote_clipboard_selection(None);
                    self.hold_xwayland_clipboard();
                    return;
                }
                self.observe_remote_clipboard_selection(mimes.as_deref());
            }
            SelectionTarget::Primary => self.primary_generation += 1,
        }
        self.publish_xwayland_selection(target, mimes);
    }

    fn defer_client_clipboard_offer(&self, seat: &Seat<Self>, source: &SelectionSource) -> bool {
        seat == &self.seat && self.clipboard_snapshot_queued_for(source)
    }

    fn selection_source_destroyed(&mut self, target: SelectionTarget, source: SelectionSource) {
        if target == SelectionTarget::Clipboard
            && self.departed_copies.cancelled.remove(&source.id())
        {
            return;
        }
        if target == SelectionTarget::Clipboard && self.retain_clipboard_snapshot(&source) {
            return;
        }
        let seat = self.seat.clone();
        if clear_destroyed_client_selection(&self.display_handle, &seat, target, &source) {
            let copy = if target == SelectionTarget::Clipboard {
                self.clipboard_copy
                    .take_if(|copy| copy.retired_own_source(&source, self.clipboard_generation))
            } else {
                None
            };
            self.new_selection(target, None, seat);
            if target == SelectionTarget::Clipboard {
                self.clipboard_retired_generation = Some(self.clipboard_generation);
            }
            if let Some(copy) = copy {
                self.clipboard_copy = Some(copy);
            }
        }
    }

    fn send_selection(
        &mut self,
        target: SelectionTarget,
        mime_type: String,
        fd: std::os::fd::OwnedFd,
        seat: Seat<Self>,
        owner: &Self::SelectionUserData,
    ) {
        if seat != self.seat {
            return;
        }
        match owner {
            SelectionOwner::Xwayland { xwm, generation } => {
                let current = match target {
                    SelectionTarget::Clipboard => self.clipboard_generation,
                    SelectionTarget::Primary => self.primary_generation,
                };
                if *generation != current {
                    return;
                }
                if let Some(xwm) = self.xwm.as_mut().filter(|state| state.id() == *xwm) {
                    if let Err(error) =
                        xwm.send_selection(target, mime_type, fd, self.loop_handle.clone())
                    {
                        tracing::warn!(?target, %error, "X11 to Wayland selection transfer failed");
                    }
                }
            }
            SelectionOwner::History(id) if target == SelectionTarget::Clipboard => {
                self.deliver_history_entry(*id, &mime_type, fd);
            }
            SelectionOwner::Remote(id) if target == SelectionTarget::Clipboard => {
                self.deliver_remote_clipboard(*id, &mime_type, fd);
            }
            SelectionOwner::Snapshot(generation) if target == SelectionTarget::Clipboard => {
                let _ = self.deliver_clipboard_snapshot(*generation, &mime_type, fd);
            }
            SelectionOwner::History(_)
            | SelectionOwner::Remote(_)
            | SelectionOwner::Snapshot(_) => {}
        }
    }

    fn send_client_clipboard(
        &mut self,
        source: &SelectionSource,
        recipient: &ClientId,
        offer: &ObjectId,
        mime_type: &str,
        fd: std::os::fd::OwnedFd,
        seat: Seat<Self>,
    ) -> Option<std::os::fd::OwnedFd> {
        if seat == self.seat {
            let fd = self.deliver_protected_paste(source, recipient, Some(offer), mime_type, fd)?;
            let fd = self.send_clipboard_snapshot(source, mime_type, fd)?;
            self.relay_clipboard_read(source, recipient, offer, mime_type, fd, true)
        } else {
            Some(fd)
        }
    }
}

impl DataDeviceHandler for Luma {
    fn data_device_state(&self) -> &DataDeviceState {
        &self.data_device_state
    }
}

impl ClientDndGrabHandler for Luma {
    fn started(&mut self, source: Option<WlDataSource>, _: Option<WlSurface>, seat: Seat<Self>) {
        if seat == self.seat {
            self.cancel_file_drag_motion();
            self.file_drag_entered = None;
            self.clear_dock_folder_release();
            self.set_dock_file_drag_source(source);
            self.begin_outgoing();
            self.file_drag_start = self
                .dock_file_drag_source
                .as_ref()
                .and_then(|_| self.capture_shell_input_origin());
        }
    }

    fn dropped(&mut self, target: Option<WlSurface>, validated: bool, seat: Seat<Self>) {
        if seat == self.seat {
            self.cancel_file_drag_motion();
            self.outgoing.clear_motion();
            self.file_drag_start = None;
            if self.dock_file_drag_source.is_some() {
                // Smithay reports protocol validation, not consumption by the app.
                let sequence = self.file_drag_outcome.map_or(1, |v| v.0.wrapping_add(1));
                if validated {
                    if let (Some(entered), Some(client)) = (
                        self.file_drag_entered,
                        target.as_ref().and_then(|surface| surface.client()),
                    ) {
                        self.schedule_file_drop_flush(client.id(), entered);
                    }
                }
                let elapsed = self
                    .file_drag_entered
                    .take()
                    .map(|t| t.elapsed().as_micros());
                self.file_drag_outcome = Some((sequence, validated, elapsed));
            }
            self.dock_file_drag_source = None;
            self.record_dock_folder_release(target.as_ref(), validated, None);
        }
    }

    fn external_drag_motion(
        &mut self,
        source: &WlDataSource,
        target: Option<&WlSurface>,
        location: Point<f64, Logical>,
        time: u32,
    ) -> bool {
        self.outgoing.motion(None, location);
        let target = target.and_then(|target| {
            self.window_under(location)
                .map(|(window, _)| window)
                .filter(|window| window.wl_surface().as_deref() == Some(target))
                .and_then(|window| window.x11_surface())
                .cloned()
        });
        let Some(xwm) = self.xwm.as_mut() else {
            return false;
        };
        match xwm.update_xdnd(source, target.as_ref(), location, time, &self.loop_handle) {
            Ok(handled) => {
                if handled {
                    self.outgoing.motion(target.as_ref(), location);
                }
                handled
            }
            Err(error) => {
                tracing::warn!(%error, "XWayland drag motion failed");
                xwm.cancel_xdnd(&self.loop_handle);
                false
            }
        }
    }

    fn external_drag_finish(&mut self, source: &WlDataSource, released: bool) -> bool {
        use crate::xwayland::OutgoingRelease;
        let allowed = released && self.remote_input.allows_input();
        let allowed = match self.take_outgoing_release(source, allowed) {
            OutgoingRelease::Deferred => {
                // The external bridge now owns the one terminal response.
                // Smithay leaves its grab without calling dropped in this case.
                self.cancel_file_drag_motion();
                self.file_drag_start = None;
                self.file_drag_entered = None;
                self.dock_file_drag_source = None;
                return true;
            }
            OutgoingRelease::Cancel => false,
            OutgoingRelease::Immediate => allowed,
        };
        self.xwm
            .as_mut()
            .is_some_and(|xwm| xwm.finish_xdnd(source, allowed, &self.loop_handle))
    }
}
impl ServerDndGrabHandler for Luma {
    fn external_offer(&mut self, id: u64, event: ExternalOfferEvent, seat: Seat<Self>) {
        if seat != self.seat || !self.remote_input.allows_input() {
            return;
        }
        if matches!(
            &event,
            ExternalOfferEvent::Receive(_) | ExternalOfferEvent::Finished
        ) {
            self.dock_folder_drop.end_x11_refusal(id);
        }
        let Some(wm) = self.xwm.as_mut() else {
            return;
        };
        if let Err(error) = wm.xdnd_import_reply(id, event, &self.loop_handle) {
            tracing::warn!(%error, "XWayland offer reply failed");
            self.xwayland_drop_target = None;
            if let Some(id) = wm.cancel_xdnd_import(&self.loop_handle) {
                // The receiving client's offer lock is held during this callback.
                self.loop_handle
                    .insert_idle(move |state| state.withdraw_xwayland_file_offer_id(id));
            }
        }
    }
}

impl PrimarySelectionHandler for Luma {
    fn primary_selection_state(&self) -> &PrimarySelectionState {
        &self.primary_selection_state
    }
}

delegate_primary_selection!(Luma);

//
// Wl Output & Xdg Output
//

impl OutputHandler for Luma {}
