//! xdg-foreign-v2 grants authorize one exact role until ownership changes.
//! A native set_parent, or another import targeting the same parent, replaces
//! the old owner. Never infer ownership from equality of wl_surfaces.
use crate::Luma;
use smithay::{
    reexports::{
        wayland_protocols::xdg::{
            foreign::zv2::server::{
                zxdg_exported_v2::{self as exported, ZxdgExportedV2 as Exported},
                zxdg_exporter_v2::{self as exporter, ZxdgExporterV2 as Exporter},
                zxdg_imported_v2::{self as imported, ZxdgImportedV2 as Imported},
                zxdg_importer_v2::{self as importer, ZxdgImporterV2 as Importer},
            },
            shell::server::xdg_toplevel::XdgToplevel,
        },
        wayland_server::{
            backend::ClientId, protocol::wl_surface::WlSurface, Client, DataInit, Dispatch,
            DisplayHandle, GlobalDispatch, New, Resource,
        },
    },
    wayland::{
        compositor::with_states,
        shell::{
            is_valid_parent,
            xdg::{ToplevelSurface, XdgShellHandler, XdgToplevelSurfaceData},
        },
    },
};
use std::{collections::HashMap, fs::File, io::Read};
use wayland_backend::protocol::ProtocolError;

struct Grant {
    object: Exported,
    parent: ToplevelSurface,
}

#[derive(Default)]
pub(crate) struct ForeignParents {
    exports: HashMap<String, Grant>,
    imports: HashMap<Imported, String>,
    owners: HashMap<XdgToplevel, Imported>,
}

impl ForeignParents {
    pub(crate) fn new(display: &DisplayHandle) -> Self {
        display.create_global::<Luma, Exporter, _>(1, ());
        display.create_global::<Luma, Importer, _>(1, ());
        Self::default()
    }

    fn parent(&self, handle: &str) -> Option<&ToplevelSurface> {
        let grant = self.exports.get(handle)?;
        (grant.object.is_alive() && grant.parent.alive()).then_some(&grant.parent)
    }

    pub(crate) fn is_parent(&self, child: &ToplevelSurface, parent: &ToplevelSurface) -> bool {
        self.owners
            .get(child.xdg_toplevel())
            .filter(|owner| owner.is_alive())
            .and_then(|owner| self.imports.get(owner))
            .and_then(|handle| self.parent(handle))
            .is_some_and(|role| role.xdg_toplevel() == parent.xdg_toplevel())
    }

    // Core can clear a rejected hint or transfer a child on unmap.
    // Neither operation grants authority to the displaced import.
    pub(crate) fn set_local_parent(&mut self, child: &ToplevelSurface, parent: Option<WlSurface>) {
        self.forget(child.xdg_toplevel());
        write_parent(child, parent);
    }

    pub(crate) fn forget(&mut self, child: &XdgToplevel) {
        self.owners.remove(child);
    }
}

impl Luma {
    fn foreign_role(&self, surface: &WlSurface) -> Option<ToplevelSurface> {
        self.xdg_shell_state
            .toplevel_surfaces()
            .iter()
            .find(|top| top.wl_surface() == surface)
            .cloned()
    }

    pub(crate) fn retire_foreign_surface(&mut self, surface: &WlSurface) {
        // A client can destroy its wl_surface before its xdg_toplevel.
        if self.foreign_parents.exports.is_empty() {
            return;
        }
        if let Some(top) = self.foreign_role(surface) {
            self.retire_foreign_role(&top);
        }
    }

    pub(crate) fn retire_foreign_role(&mut self, top: &ToplevelSurface) {
        self.foreign_parents.forget(top.xdg_toplevel());
        self.revoke_exports(|grant| grant.parent.xdg_toplevel() == top.xdg_toplevel());
    }

    fn revoke_exports(&mut self, revoke: impl Fn(&Grant) -> bool) {
        let links = &mut self.foreign_parents;
        let count = links.exports.len();
        links.exports.retain(|_, grant| !revoke(grant));
        if count == links.exports.len() {
            return;
        }
        // An import may still have no children. It must be invalidated too.
        links.imports.retain(|object, handle| {
            let keep = links.exports.contains_key(handle);
            if !keep && object.is_alive() {
                object.destroyed();
            }
            keep
        });
        self.detach_revoked();
    }

    fn detach_revoked(&mut self) {
        let links = &mut self.foreign_parents;
        let detached: Vec<_> = links
            .owners
            .extract_if(|_, owner| !links.imports.contains_key(owner))
            .map(|(child, _)| child)
            .collect();
        // Retire every affected edge before selecting the next modal target.
        let mut changed = false;
        for role in detached {
            if let Some(child) = self
                .xdg_shell_state
                .get_toplevel(&role)
                .filter(ToplevelSurface::alive)
            {
                write_parent(&child, None);
                changed |= self.sync_role_parent(&child);
            }
        }
        if changed {
            self.enforce_modal_focus();
        }
    }
}

fn write_parent(child: &ToplevelSurface, parent: Option<WlSurface>) {
    with_states(child.wl_surface(), |states| {
        let role = states.data_map.get::<XdgToplevelSurfaceData>().unwrap();
        role.lock().unwrap().parent = parent;
    });
}

impl GlobalDispatch<Exporter, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        new: New<Exporter>,
        _: &(),
        init: &mut DataInit<'_, Self>,
    ) {
        init.init(new, ());
    }
}

impl GlobalDispatch<Importer, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        new: New<Importer>,
        _: &(),
        init: &mut DataInit<'_, Self>,
    ) {
        init.init(new, ());
    }
}

impl Dispatch<Exporter, ()> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &Exporter,
        request: exporter::Request,
        _: &(),
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let exporter::Request::ExportToplevel { id, surface } = request else {
            return;
        };
        let object = init.init(id, ());
        let Some(parent) = state.foreign_role(&surface).filter(ToplevelSurface::alive) else {
            resource.post_error(
                exporter::Error::InvalidSurface,
                "expected a live xdg_toplevel",
            );
            return;
        };
        let mut bytes = [0; 16];
        let entropy = File::open("/dev/urandom").and_then(|mut f| f.read_exact(&mut bytes));
        let handle = format!("{:032x}", u128::from_ne_bytes(bytes));
        if entropy.is_err() || state.foreign_parents.exports.contains_key(&handle) {
            client.kill(
                display,
                ProtocolError {
                    code: 3, // wl_display.error.implementation in wayland.xml
                    object_id: 1,
                    object_interface: "wl_display".into(),
                    message: "cannot issue an export handle".into(),
                },
            );
            return;
        }
        state.foreign_parents.exports.insert(
            handle.clone(),
            Grant {
                object: object.clone(),
                parent,
            },
        );
        object.handle(handle);
    }
}

impl Dispatch<Exported, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &Exported,
        _: exported::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
    }

    fn destroyed(state: &mut Self, _: ClientId, object: &Exported, _: &()) {
        state.revoke_exports(|grant| &grant.object == object);
    }
}

impl Dispatch<Importer, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        _: &Importer,
        request: importer::Request,
        _: &(),
        _: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let importer::Request::ImportToplevel { id, handle } = request else {
            return;
        };
        let object = init.init(id, ());
        if state.foreign_parents.parent(&handle).is_some() {
            state.foreign_parents.imports.insert(object, handle);
        } else {
            object.destroyed();
        }
    }
}

impl Dispatch<Imported, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        resource: &Imported,
        request: imported::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        let imported::Request::SetParentOf { surface } = request else {
            return;
        };
        let links = &state.foreign_parents;
        let Some(parent) = links
            .imports
            .get(resource)
            .and_then(|handle| links.parent(handle))
        else {
            return;
        };
        let Some(child) = state.foreign_role(&surface).filter(ToplevelSurface::alive) else {
            resource.post_error(
                imported::Error::InvalidSurface,
                "expected a live xdg_toplevel",
            );
            return;
        };
        if !is_valid_parent(&surface, parent.wl_surface()) {
            resource.post_error(imported::Error::InvalidSurface, "invalid parent relation");
            return;
        }
        let parent = parent.wl_surface().clone();
        state
            .foreign_parents
            .owners
            .insert(child.xdg_toplevel().clone(), resource.clone());
        write_parent(&child, Some(parent));
        state.parent_changed(child);
    }

    fn destroyed(state: &mut Self, _: ClientId, object: &Imported, _: &()) {
        if state.foreign_parents.imports.remove(object).is_some() {
            state.detach_revoked();
        }
    }
}
