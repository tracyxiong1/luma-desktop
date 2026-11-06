// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
mod compositor;
mod scaling;
pub(crate) mod text_input;
mod xdg_shell;

use crate::{focus::KeyboardFocus, Luma};

//
// Wl Seat
//

use smithay::input::{Seat, SeatHandler, SeatState};
use smithay::reexports::wayland_server::protocol::wl_surface::WlSurface;
use smithay::reexports::wayland_server::Resource;
use smithay::wayland::output::OutputHandler;
use smithay::wayland::selection::data_device::{
    set_data_device_focus, ClientDndGrabHandler, DataDeviceHandler, DataDeviceState,
    ServerDndGrabHandler,
};
use smithay::wayland::selection::{SelectionHandler, SelectionSource, SelectionTarget};
use smithay::{delegate_data_device, delegate_output, delegate_seat};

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
        _image: smithay::input::pointer::CursorImageStatus,
    ) {
    }

    fn focus_changed(&mut self, seat: &Seat<Self>, focused: Option<&KeyboardFocus>) {
        let dh = &self.display_handle;
        let client = focused.and_then(|s| dh.get_client(s.surface().id()).ok());
        set_data_device_focus(dh, seat, client);
        self.update_activation(focused);
    }
}

delegate_seat!(Luma);

//
// Wl Data Device
//

impl SelectionHandler for Luma {
    type SelectionUserData = smithay::xwayland::xwm::XwmId;

    fn new_selection(
        &mut self,
        target: SelectionTarget,
        source: Option<SelectionSource>,
        _: Seat<Self>,
    ) {
        if target != SelectionTarget::Clipboard {
            return;
        }
        self.clipboard_generation += 1;
        if let Some(xwm) = self.xwm.as_mut() {
            if let Err(error) = xwm.new_selection(target, source.map(|source| source.mime_types()))
            {
                tracing::warn!(%error, "Wayland to X11 clipboard offer failed");
            }
        }
    }

    fn send_selection(
        &mut self,
        target: SelectionTarget,
        mime_type: String,
        fd: std::os::fd::OwnedFd,
        _: Seat<Self>,
        owner: &Self::SelectionUserData,
    ) {
        if target != SelectionTarget::Clipboard {
            return;
        }
        if let Some(xwm) = self.xwm.as_mut().filter(|xwm| xwm.id() == *owner) {
            if let Err(error) = xwm.send_selection(target, mime_type, fd, self.loop_handle.clone())
            {
                tracing::warn!(%error, "X11 to Wayland clipboard transfer failed");
            }
        }
    }
}

impl DataDeviceHandler for Luma {
    fn data_device_state(&self) -> &DataDeviceState {
        &self.data_device_state
    }
}

impl ClientDndGrabHandler for Luma {}
impl ServerDndGrabHandler for Luma {}

delegate_data_device!(Luma);

//
// Wl Output & Xdg Output
//

impl OutputHandler for Luma {}
delegate_output!(Luma);
