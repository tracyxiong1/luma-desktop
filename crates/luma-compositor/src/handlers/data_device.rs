//! Filter late copies before Smithay changes the clipboard owner.

use crate::Luma;
use smithay::{
    reexports::wayland_server::{
        delegate_dispatch, delegate_global_dispatch,
        protocol::{
            wl_data_device::{Request, WlDataDevice},
            wl_data_device_manager::WlDataDeviceManager,
            wl_data_source::WlDataSource,
        },
        Client, DataInit, Dispatch, DisplayHandle, Resource,
    },
    wayland::selection::{
        current_core_clipboard_source,
        data_device::{DataDeviceState, DataDeviceUserData, DataSourceUserData},
    },
};

delegate_global_dispatch!(Luma: [WlDataDeviceManager: ()] => DataDeviceState);
delegate_dispatch!(Luma: [WlDataDeviceManager: ()] => DataDeviceState);
delegate_dispatch!(Luma: [WlDataSource: DataSourceUserData] => DataDeviceState);

impl Dispatch<WlDataDevice, DataDeviceUserData> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        device: &WlDataDevice,
        request: Request,
        data: &DataDeviceUserData,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        if let Request::SetSelection {
            source: Some(source),
            serial,
        } = &request
        {
            let id = source.id();
            if state.departed_copies.cancelled.contains(&id) {
                return;
            }
            // Check the original gesture independently of the client's current focus.
            if state.superseded_copy(&device.id(), (*serial).into()) {
                // A repeated request must never cancel the current source, even
                // while its offer is deferred for the initial snapshot.
                let current = current_core_clipboard_source(&state.seat);
                if current
                    .as_ref()
                    .or_else(|| state.deferred_clipboard_source())
                    .is_none_or(|s| s.id() != id)
                {
                    state.departed_copies.cancelled.insert(id);
                    source.cancelled();
                }
                return;
            }
        }
        <DataDeviceState as Dispatch<WlDataDevice, DataDeviceUserData, Self>>::request(
            state, client, device, request, data, display, init,
        );
    }
}
