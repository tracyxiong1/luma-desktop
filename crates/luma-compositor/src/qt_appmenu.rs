//! The KDE Wayland per-surface DBusMenu address protocol.
use std::sync::Mutex;

use serde::Serialize;
use smithay::{
    reexports::wayland_server::{
        protocol::wl_surface::WlSurface, Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch,
        New, Resource, Weak,
    },
    wayland::compositor::with_states,
    xwayland::X11Surface,
};

use crate::{gtk_shell, Luma};

mod protocol {
    #![allow(dead_code, non_camel_case_types, unused_unsafe, unused_variables)]
    #![allow(non_upper_case_globals, non_snake_case, unused_imports, clippy::all)]
    use smithay::reexports::wayland_server::{self, protocol::*};
    mod __interfaces {
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/kde-appmenu.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/kde-appmenu.xml");
}

use protocol::{
    org_kde_kwin_appmenu::{self, OrgKdeKwinAppmenu},
    org_kde_kwin_appmenu_manager::{self, OrgKdeKwinAppmenuManager},
};

#[derive(Clone, Serialize)]
pub struct Address {
    bus: String,
    menu: String,
}

impl Address {
    fn new(bus: String, menu: String) -> Option<Self> {
        (gtk_shell::unique_bus(&bus) && gtk_shell::object_path(&menu)).then_some(Self { bus, menu })
    }
}

#[derive(Default)]
struct Export(Mutex<Option<Weak<OrgKdeKwinAppmenu>>>);

#[derive(Default)]
pub struct MenuData(Mutex<Option<Address>>);

pub fn init(display: &DisplayHandle) {
    display.create_global::<Luma, OrgKdeKwinAppmenuManager, _>(1, ());
}

pub fn menu_export(surface: &WlSurface) -> Option<Address> {
    with_states(surface, |states| {
        let slot = states.data_map.get::<Export>()?.0.lock().ok()?;
        let resource = slot.as_ref()?.upgrade().ok()?;
        let address = resource.data::<MenuData>()?.0.lock().ok()?.clone();
        address
    })
}

pub fn x11_menu_export(surface: &X11Surface) -> Option<Address> {
    let (bus, menu) = surface.dbus_menu_address()?;
    Address::new(bus, menu)
}

impl GlobalDispatch<OrgKdeKwinAppmenuManager, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<OrgKdeKwinAppmenuManager>,
        _: &(),
        init: &mut DataInit<'_, Self>,
    ) {
        init.init(resource, ());
    }
}

impl Dispatch<OrgKdeKwinAppmenuManager, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &OrgKdeKwinAppmenuManager,
        request: org_kde_kwin_appmenu_manager::Request,
        _: &(),
        _: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let org_kde_kwin_appmenu_manager::Request::Create { id, surface } = request;
        let menu = init.init(id, MenuData::default());
        with_states(&surface, |states| {
            states
                .data_map
                .insert_if_missing_threadsafe(Export::default);
            *states.data_map.get::<Export>().unwrap().0.lock().unwrap() = Some(menu.downgrade());
        });
    }
}

impl Dispatch<OrgKdeKwinAppmenu, MenuData> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &OrgKdeKwinAppmenu,
        request: org_kde_kwin_appmenu::Request,
        data: &MenuData,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        match request {
            org_kde_kwin_appmenu::Request::SetAddress {
                service_name,
                object_path,
            } => {
                *data.0.lock().unwrap() = Address::new(service_name, object_path);
            }
            org_kde_kwin_appmenu::Request::Release => *data.0.lock().unwrap() = None,
        }
    }
}
