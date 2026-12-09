//! Deliver confirmed Dock requests to the exact managed Files surface.
use std::{
    fs::File,
    io::Write,
    os::fd::AsFd,
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
    time::{Duration, Instant},
};

use rustix::fs::{fcntl_add_seals, memfd_create, MemfdFlags, SealFlags};
use serde_json::{json, Value};
use smithay::{
    desktop::Window,
    reexports::wayland_server::{
        protocol::wl_surface::WlSurface, Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch,
        New, Resource,
    },
    wayland::{compositor::with_states, seat::WaylandFocus},
};

use crate::{
    launch_intents::decimal,
    shell_actions::{ActionState, ActivationAuthority},
    shell_input::InputOrigin,
    Luma,
};

mod protocol {
    #![allow(clippy::all)]
    use smithay::reexports::wayland_server::{self, protocol::*};
    mod __interfaces {
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/luma-folder-open-v1.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/luma-folder-open-v1.xml");
}
use protocol::{
    luma_folder_open_v1::{LumaFolderOpenV1, Request as OpenRequest},
    luma_folder_target_v1::{LumaFolderTargetV1, Request as TargetRequest},
};

const FILES: &str = "org.luma.Files.desktop";
const RELEASE_TTL: Duration = Duration::from_secs(2);
const REQUEST_TTL: Duration = Duration::from_secs(12);
// Leave room in the 4096-byte Wayland message for headers and the request ID.
const INLINE_INTENT_BYTES: usize = 4000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum FilesWindowView {
    Home,
    Trash,
}

#[derive(Default)]
pub(crate) struct FolderDrop {
    release: Option<(InputOrigin, Instant)>,
    pending: Option<PendingDrop>,
    new_window: Option<PendingFilesWindow>,
}

struct PendingFilesWindow {
    target: LumaFolderTargetV1,
    instance: u64,
    view: FilesWindowView,
    first_id: u64,
    workspace: u64,
    authority: ActivationAuthority,
    surface: Option<WlSurface>,
}

#[derive(PartialEq, Eq)]
enum Delivery {
    Reserved,
    Sent,
    Finished(bool),
}

struct PendingDrop {
    action: String,
    application: u64,
    window: Window,
    target: LumaFolderTargetV1,
    previous_focus: Option<Window>,
    origin: InputOrigin,
    expires: Instant,
    delivery: Delivery,
}

type FolderTarget = Mutex<Option<LumaFolderTargetV1>>;

pub(crate) fn init(display: &DisplayHandle) {
    display.create_global::<Luma, LumaFolderOpenV1, _>(6, ());
}

impl Luma {
    pub(crate) fn clear_dock_folder_release(&mut self) {
        self.dock_folder_drop.release = None;
        if self
            .dock_folder_drop
            .pending
            .as_ref()
            .is_some_and(|p| p.delivery == Delivery::Reserved)
        {
            self.dock_folder_drop.pending = None;
        }
    }

    pub(crate) fn record_dock_folder_release(&mut self, target: Option<&WlSurface>, valid: bool) {
        self.dock_folder_drop.release = None;
        if valid
            && target.is_some_and(|target| {
                self.space.elements().any(|window| {
                    self.is_dock(window) && window.wl_surface().as_deref() == Some(target)
                })
            })
        {
            self.dock_folder_drop.release = self
                .capture_shell_input_origin()
                .map(|origin| (origin, Instant::now()));
        }
    }

    fn folder_target(&self, window: &Window, application: u64) -> Option<LumaFolderTargetV1> {
        let id = self.window_ids.get(window)?;
        let app = self
            .applications
            .model
            .iter()
            .find(|app| app.id == application)?;
        if app.desktop_id.as_deref() != Some(FILES)
            || self.applications.application_for(*id) != Some(application)
            || !self.mapped_windows.contains(window)
            || window.toplevel()?.parent().is_some()
            || self.launch_window_instance(window).is_none()
        {
            return None;
        }
        with_states(window.wl_surface()?.as_ref(), |states| {
            let target = states.data_map.get::<FolderTarget>()?.lock().ok()?;
            target.as_ref().filter(|target| target.is_alive()).cloned()
        })
    }

    fn new_files_window_target(&self, window: &Window) -> Option<LumaFolderTargetV1> {
        let application = self
            .applications
            .application_for(*self.window_ids.get(window)?)?;
        self.folder_target(window, application)
    }

    pub(crate) fn files_window_receiver(&self, window: &Window) -> (u32, bool) {
        self.new_files_window_target(window)
            .map_or((0, false), |target| {
                (
                    target.version(),
                    target
                        .data::<AtomicBool>()
                        .is_some_and(|visible| visible.load(Ordering::Relaxed)),
                )
            })
    }

    pub(crate) fn request_files_window(
        &mut self,
        window: &Window,
        authority: ActivationAuthority,
        view: FilesWindowView,
    ) -> bool {
        let Some((target, instance)) = self
            .new_files_window_target(window)
            .zip(self.launch_window_instance(window))
        else {
            return false;
        };
        let request = authority.action_id.clone();
        match view {
            FilesWindowView::Home if target.version() >= 2 => target.new_window(request),
            FilesWindowView::Trash if target.version() >= 3 => target.open_trash(request),
            _ => return false,
        }
        self.cancel_expired_files_window();
        self.dock_folder_drop.new_window = Some(PendingFilesWindow {
            target,
            instance,
            view,
            first_id: self.next_window_id,
            workspace: self.workspaces.active,
            authority,
            surface: None,
        });
        true
    }

    pub(crate) fn cancel_expired_files_window(&mut self) {
        if self
            .dock_folder_drop
            .new_window
            .as_ref()
            .is_some_and(|pending| {
                !pending.target.is_alive() || !self.activation_authority_valid(&pending.authority)
            })
        {
            let pending = self.dock_folder_drop.new_window.take().unwrap();
            self.finish_shell_action(&pending.authority, ActionState::Cancelled);
        }
    }

    pub(crate) fn claim_files_window(&mut self, window: &Window) -> Option<ActivationAuthority> {
        self.cancel_expired_files_window();
        let pending = self.dock_folder_drop.new_window.as_ref()?;
        if window.wl_surface().as_deref() != pending.surface.as_ref()
            || self.launch_window_instance(window) != Some(pending.instance)
            || *self.window_ids.get(window)? < pending.first_id
            || window.toplevel()?.parent().is_some()
        {
            return None;
        }
        let pending = self.dock_folder_drop.new_window.take().unwrap();
        if self.window_workspace(window) != Some(pending.workspace)
            && !self.relocate_window_group(window, pending.workspace)
        {
            self.finish_shell_action(&pending.authority, ActionState::Failed);
            return None;
        }
        Some(pending.authority)
    }

    fn reuse_trash_window(
        &mut self,
        target: &LumaFolderTargetV1,
        request: &str,
        surface: &WlSurface,
    ) {
        self.cancel_expired_files_window();
        let Some(pending) = self.dock_folder_drop.new_window.as_ref().filter(|pending| {
            pending.authority.action_id == request
                && &pending.target == target
                && pending.view == FilesWindowView::Trash
                && pending.surface.is_none()
        }) else {
            return;
        };
        let window = self
            .window_ids
            .iter()
            .find(|(window, id)| {
                **id < pending.first_id && window.wl_surface().as_deref() == Some(surface)
            })
            .map(|(window, _)| window)
            .filter(|window| {
                self.launch_window_instance(window) == Some(pending.instance)
                    && self.new_files_window_target(window).is_some()
            })
            .cloned();
        let pending = self.dock_folder_drop.new_window.take().unwrap();
        let result = window.map_or(ActionState::Failed, |window| {
            self.activate_with_authority(&window, Some(pending.authority.clone()))
        });
        self.finish_shell_action(&pending.authority, result);
    }

    pub(crate) fn dock_folder_command(
        &mut self,
        peer: u64,
        pid: i32,
        request: &Value,
    ) -> Result<(), &'static str> {
        let origin = self
            .capture_shell_input_origin()
            .ok_or("drop_input_unavailable")?;
        if origin.shell.peer_id != peer || origin.shell.pid != pid {
            return Err("shell_not_registered");
        }
        let action = request["action_id"]
            .as_str()
            .filter(|value| crate::placement_protocol::valid_identity(value))
            .ok_or("invalid_folder_drop_action")?;
        if matches!(
            request["command"].as_str(),
            Some("dock_folder_reserve" | "dock_trash_accept")
        ) {
            let (released_origin, age) = self
                .dock_folder_drop
                .release
                .take()
                .ok_or("drop_release_unavailable")?;
            if released_origin != origin || age.elapsed() >= RELEASE_TTL {
                return Err("drop_release_unavailable");
            }
            if request["command"] == "dock_trash_accept" {
                return Ok(());
            }
            let application = decimal(&request["application"])?;
            let window_id = self
                .applications
                .activation_target(application)
                .ok_or("folder_drop_target_unavailable")?;
            let window = self
                .window_ids
                .iter()
                .find_map(|(w, &id)| (id == window_id).then_some(w))
                .ok_or("folder_drop_target_unavailable")?;
            let window = self.window_group_root(window);
            let target = self
                .folder_target(&window, application)
                .ok_or("folder_drop_target_unsupported")?;
            self.dock_folder_drop.pending = Some(PendingDrop {
                action: action.to_owned(),
                application,
                window,
                target,
                previous_focus: self.active_window.clone(),
                origin,
                expires: Instant::now() + REQUEST_TTL,
                delivery: Delivery::Reserved,
            });
            return Ok(());
        }

        let content = request["content"]
            .as_str()
            .filter(|value| !value.is_empty() && value.len() <= 6144)
            .ok_or("invalid_folder_drop_content")?;
        let pending = self
            .dock_folder_drop
            .pending
            .as_ref()
            .filter(|p| {
                p.action == action
                    && p.origin == origin
                    && Instant::now() < p.expires
                    && p.delivery == Delivery::Reserved
            })
            .ok_or("folder_drop_reservation_unavailable")?;
        if self
            .folder_target(&pending.window, pending.application)
            .as_ref()
            != Some(&pending.target)
        {
            return Err("folder_drop_target_unavailable");
        }
        let reveal = (self.active_window == pending.previous_focus).then(|| pending.window.clone());
        if content.len() <= INLINE_INTENT_BYTES {
            pending
                .target
                .open_folder(action.to_owned(), content.to_owned());
        } else if pending.target.version() >= 4 {
            const FD_ERROR: &str = "folder_drop_content_unavailable";
            let mut file = File::from(
                memfd_create(
                    "luma-folder-intent",
                    MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
                )
                .map_err(|_| FD_ERROR)?,
            );
            file.write_all(content.as_bytes()).map_err(|_| FD_ERROR)?;
            fcntl_add_seals(
                &file,
                SealFlags::WRITE | SealFlags::GROW | SealFlags::SHRINK | SealFlags::SEAL,
            )
            .map_err(|_| FD_ERROR)?;
            pending
                .target
                .open_folder_fd(action.to_owned(), file.as_fd(), content.len() as u32);
        } else {
            return Err("folder_drop_requires_updated_files");
        }
        self.dock_folder_drop.pending.as_mut().unwrap().delivery = Delivery::Sent;
        if let Some(window) = reveal {
            self.activate(&window);
        }
        Ok(())
    }

    pub(crate) fn dock_folder_model(&self) -> Value {
        let Some(pending) = self.dock_folder_drop.pending.as_ref() else {
            return Value::Null;
        };
        let status = match pending.delivery {
            Delivery::Finished(true) => "opened",
            Delivery::Finished(false) => "rejected",
            _ if self.capture_shell_input_origin() != Some(pending.origin)
                || Instant::now() >= pending.expires
                || self
                    .folder_target(&pending.window, pending.application)
                    .as_ref()
                    != Some(&pending.target) =>
            {
                "unavailable"
            }
            Delivery::Reserved => "reserved",
            Delivery::Sent => "sent",
        };
        json!({"action_id":pending.action,"status":status,"window":self.window_ids.get(&pending.window)})
    }
}

impl GlobalDispatch<LumaFolderOpenV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<LumaFolderOpenV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        data.init(resource, ());
    }
}

impl Dispatch<LumaFolderOpenV1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &LumaFolderOpenV1,
        request: OpenRequest,
        _: &(),
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        if let OpenRequest::GetTarget { target, surface } = request {
            let target = data.init(target, AtomicBool::default());
            with_states(&surface, |states| {
                states
                    .data_map
                    .insert_if_missing_threadsafe(FolderTarget::default);
                let mut current = states
                    .data_map
                    .get::<FolderTarget>()
                    .unwrap()
                    .lock()
                    .unwrap();
                if !current.as_ref().is_some_and(|target| target.is_alive()) {
                    *current = Some(target);
                }
            });
        }
    }
}

impl Dispatch<LumaFolderTargetV1, AtomicBool> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        target: &LumaFolderTargetV1,
        request: TargetRequest,
        trash_visible: &AtomicBool,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        match request {
            TargetRequest::Finished { request, opened } => {
                if let Some(pending) = state.dock_folder_drop.pending.as_mut().filter(|pending| {
                    pending.action == request
                        && pending.target == *target
                        && pending.delivery == Delivery::Sent
                }) {
                    pending.delivery = Delivery::Finished(opened == 1);
                }
            }
            TargetRequest::WindowCreated { request, surface } => {
                state.cancel_expired_files_window();
                if let Some(pending) =
                    state
                        .dock_folder_drop
                        .new_window
                        .as_mut()
                        .filter(|pending| {
                            pending.authority.action_id == request
                                && pending.target == *target
                                && pending.surface.is_none()
                        })
                {
                    if let Some(surface) = surface {
                        pending.surface = Some(surface);
                    } else {
                        let pending = state.dock_folder_drop.new_window.take().unwrap();
                        state.finish_shell_action(&pending.authority, ActionState::Failed);
                    }
                }
            }
            TargetRequest::ReuseTrashWindow { request, surface } => {
                state.reuse_trash_window(target, &request, &surface);
            }
            TargetRequest::SetTrashVisible { visible } => {
                trash_visible.store(visible == 1, Ordering::Relaxed);
            }
            _ => {}
        }
    }
}
