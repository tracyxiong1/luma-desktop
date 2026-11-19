//! The owning Wayland connection declares a stable slot before mapping.
use smithay::{
    reexports::wayland_server::{Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch, New},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};

use crate::Luma;

mod protocol {
    #![allow(clippy::all)]
    use smithay::reexports::wayland_server::{self, protocol::*};
    mod __interfaces {
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/luma-window-placement-v1.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/luma-window-placement-v1.xml");
}
use protocol::luma_window_placement_v1::{LumaWindowPlacementV1, Request};

pub(crate) const MAX_PROFILE_SLOTS: u32 = 8;

pub(crate) fn valid_identity(identity: &str) -> bool {
    identity.len() == 32
        && identity
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub(crate) struct ProfileSlot {
    pub slot: u32,
    pub identity: String,
}

pub(crate) fn init(display: &DisplayHandle) {
    display.create_global::<Luma, LumaWindowPlacementV1, _>(1, ());
}

impl GlobalDispatch<LumaWindowPlacementV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<LumaWindowPlacementV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        data.init(resource, ());
    }
}

impl Dispatch<LumaWindowPlacementV1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &LumaWindowPlacementV1,
        request: Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        if let Request::SetSlot {
            surface,
            slot,
            identity,
        } = request
        {
            if (1..=MAX_PROFILE_SLOTS).contains(&slot)
                && (valid_identity(&identity) || (slot == 1 && identity.is_empty()))
            {
                with_states(&surface, |states| {
                    // Admission is deferred until the actual root has its desktop ID
                    // and the compositor has bound the registered launch process.
                    if states.data_map.get::<XdgToplevelSurfaceData>().is_none() {
                        states
                            .data_map
                            .insert_if_missing_threadsafe(|| ProfileSlot { slot, identity });
                    }
                });
            }
        }
    }
}
