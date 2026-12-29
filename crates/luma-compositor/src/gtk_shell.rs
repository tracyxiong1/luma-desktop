//! GTK modal, configure and per-surface menu metadata.
use serde::Serialize;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Mutex,
};

use smithay::{
    reexports::wayland_server::{
        backend::ClientId, protocol::wl_surface::WlSurface, Client, DataInit, Dispatch,
        DisplayHandle, GlobalDispatch, New, Resource, Weak,
    },
    utils::Serial,
    wayland::{
        compositor::with_states,
        shell::xdg::{SurfaceCachedState, ToplevelSurface},
    },
    xwayland::X11Surface,
};

use crate::Luma;

mod protocol {
    #![allow(dead_code, non_camel_case_types, unused_unsafe, unused_variables)]
    #![allow(
        non_upper_case_globals,
        non_snake_case,
        unused_imports,
        missing_docs,
        clippy::all
    )]
    use smithay::reexports::wayland_server::{self, protocol::*};
    pub mod __interfaces {
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/gtk-shell.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/gtk-shell.xml");
}

use protocol::{
    gtk_shell1::{self, GtkShell1},
    gtk_surface1::{self, GtkSurface1},
};

#[derive(Default)]
struct SurfaceHints(Mutex<Vec<Weak<GtkSurface1>>>);

pub struct GtkSurfaceData {
    surface: WlSurface,
    modal: AtomicBool,
    properties: Mutex<Option<BusProperties>>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct BusApplication {
    pub id: String,
    pub owner: String,
}

impl BusApplication {
    pub(crate) fn valid_id(id: &str) -> bool {
        id.len() <= 248
            && id.contains('.')
            && id.split('.').all(|part| {
                !part.is_empty()
                    && !part.as_bytes()[0].is_ascii_digit()
                    && part
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
            })
    }

    pub fn new(id: String, owner: String) -> Option<Self> {
        (Self::valid_id(&id) && unique_bus(&owner)).then_some(Self { id, owner })
    }
}

#[derive(Clone, Default)]
pub(crate) struct BusProperties {
    pub application: Option<BusApplication>,
    pub menu: Option<MenuExport>,
}

#[derive(Clone, Serialize)]
pub struct MenuExport {
    bus: String,
    menu: String,
    window_actions: Option<String>,
    application_actions: Option<String>,
}

impl MenuExport {
    fn new(
        menu: Option<String>,
        bus: Option<String>,
        window_actions: Option<String>,
        application_actions: Option<String>,
    ) -> Option<Self> {
        Some(Self {
            menu: menu.filter(|path| object_path(path))?,
            bus: bus.filter(|name| unique_bus(name))?,
            window_actions: window_actions.filter(|path| object_path(path)),
            application_actions: application_actions.filter(|path| object_path(path)),
        })
    }
}

pub(crate) fn object_path(path: &str) -> bool {
    path.len() <= 512
        && path.strip_prefix('/').is_some_and(|suffix| {
            suffix.is_empty()
                || suffix.split('/').all(|part| {
                    !part.is_empty() && part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                })
        })
}

pub(crate) fn unique_bus(bus: &str) -> bool {
    bus.len() <= 255
        && bus.strip_prefix(':').is_some_and(|suffix| {
            suffix.contains('.')
                && suffix.split('.').all(|part| {
                    !part.is_empty()
                        && part
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
                })
        })
}

pub(crate) fn bus_properties(surface: &WlSurface) -> BusProperties {
    surfaces(surface)
        .iter()
        .rev()
        .find_map(|hint| {
            hint.data::<GtkSurfaceData>()?
                .properties
                .lock()
                .ok()?
                .clone()
        })
        .unwrap_or_default()
}

pub fn x11_menu_export(surface: &X11Surface) -> Option<MenuExport> {
    let properties = surface.gtk_menu_properties();
    MenuExport::new(
        properties.menubar.or(properties.app_menu),
        properties.bus,
        properties.window_actions,
        properties.app_actions,
    )
}

pub fn init(display: &DisplayHandle) {
    // v4 supplies explicit surface release. v5 titlebar gestures are not supported.
    display.create_global::<Luma, GtkShell1, _>(4, ());
}

fn surfaces(surface: &WlSurface) -> Vec<GtkSurface1> {
    with_states(surface, |states| {
        let Some(hints) = states.data_map.get::<SurfaceHints>() else {
            return Vec::new();
        };
        let mut hints = hints.0.lock().unwrap();
        let live: Vec<_> = hints
            .iter()
            .filter_map(|hint| hint.upgrade().ok())
            .collect();
        hints.retain(|hint| hint.upgrade().is_ok());
        live
    })
}

pub fn modal_hint(surface: &WlSurface) -> bool {
    surfaces(surface).iter().any(|hint| {
        hint.data::<GtkSurfaceData>()
            .is_some_and(|data| data.modal.load(Ordering::Relaxed))
    })
}

fn configure(top: &ToplevelSurface) {
    let hints = surfaces(top.wl_surface());
    if hints.is_empty() {
        return;
    }
    use smithay::reexports::wayland_protocols::xdg::shell::server::xdg_toplevel::State;
    let pending = top.with_pending_state(|state| state.clone());
    let (horizontal, vertical) = with_states(top.wl_surface(), |states| {
        let mut cached = states.cached_state.get::<SurfaceCachedState>();
        let state = cached.current();
        (
            state.max_size.w == 0 || state.max_size.w > state.min_size.w,
            state.max_size.h == 0 || state.max_size.h > state.min_size.h,
        )
    });
    let fixed =
        pending.states.contains(State::Fullscreen) || pending.states.contains(State::Maximized);
    let mut tiled = Vec::new();
    for (state, value) in [
        (State::TiledTop, 2_u32),
        (State::TiledRight, 3),
        (State::TiledBottom, 4),
        (State::TiledLeft, 5),
    ] {
        if pending.states.contains(state) {
            tiled.push(value);
        }
    }
    if !tiled.is_empty() {
        tiled.insert(0, 1);
    }
    let mut edges = Vec::new();
    if !fixed {
        if vertical {
            edges.extend([1_u32, 3]);
        }
        if horizontal {
            edges.extend([2, 4]);
        }
    }
    let bytes = |values: &[u32]| {
        values
            .iter()
            .flat_map(|v| v.to_ne_bytes())
            .collect::<Vec<_>>()
    };
    for hint in hints {
        hint.configure(bytes(&tiled));
        if hint.version() >= 2 {
            hint.configure_edges(bytes(&edges));
        }
    }
}

pub fn send_configure(top: &ToplevelSurface) -> Serial {
    configure(top);
    top.send_configure()
}

pub fn send_pending_configure(top: &ToplevelSurface) -> Option<Serial> {
    top.has_pending_changes().then(|| send_configure(top))
}

impl GlobalDispatch<GtkShell1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<GtkShell1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        let shell = data.init(resource, ());
        shell.capabilities(0);
    }
}

impl Dispatch<GtkShell1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &GtkShell1,
        request: gtk_shell1::Request,
        _: &(),
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        match request {
            gtk_shell1::Request::GetGtkSurface {
                gtk_surface,
                surface,
            } => {
                let hint = data.init(
                    gtk_surface,
                    GtkSurfaceData {
                        surface: surface.clone(),
                        modal: AtomicBool::new(false),
                        properties: Mutex::new(None),
                    },
                );
                with_states(&surface, |states| {
                    states
                        .data_map
                        .insert_if_missing_threadsafe(SurfaceHints::default);
                    let mut hints = states
                        .data_map
                        .get::<SurfaceHints>()
                        .unwrap()
                        .0
                        .lock()
                        .unwrap();
                    hints.retain(|hint| hint.upgrade().is_ok());
                    hints.push(hint.downgrade());
                });
            }
            // Launch tokens, bell and menu integration require their own policy.
            gtk_shell1::Request::SetStartupId { .. }
            | gtk_shell1::Request::NotifyLaunch { .. }
            | gtk_shell1::Request::SystemBell { .. } => {}
        }
    }
}

impl Dispatch<GtkSurface1, GtkSurfaceData> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        _: &GtkSurface1,
        request: gtk_surface1::Request,
        data: &GtkSurfaceData,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        match request {
            gtk_surface1::Request::SetModal => {
                data.modal.store(true, Ordering::Relaxed);
                state.enforce_modal_focus();
            }
            gtk_surface1::Request::UnsetModal | gtk_surface1::Request::Release => {
                data.modal.store(false, Ordering::Relaxed);
                state.enforce_modal_focus();
            }
            gtk_surface1::Request::SetDbusProperties {
                application_id,
                menubar_path,
                app_menu_path,
                unique_bus_name,
                window_object_path,
                application_object_path,
            } => {
                // GTK publishes this even when the application exports no menu.
                // A hint is useful only alongside a verified launch and bus owner.
                let application = application_id
                    .zip(unique_bus_name.clone())
                    .and_then(|(id, owner)| BusApplication::new(id, owner));
                let menu = MenuExport::new(
                    menubar_path.or(app_menu_path),
                    unique_bus_name,
                    window_object_path,
                    application_object_path,
                );
                *data.properties.lock().unwrap() = Some(BusProperties { application, menu });
            }
            gtk_surface1::Request::Present { .. } | gtk_surface1::Request::RequestFocus { .. } => {}
            _ => unreachable!(),
        }
    }

    fn destroyed(state: &mut Self, _: ClientId, _: &GtkSurface1, data: &GtkSurfaceData) {
        data.modal.store(false, Ordering::Relaxed);
        if data.surface.is_alive() {
            state.enforce_modal_focus();
        }
    }
}
