//! Placement for approved Luma application roots and stable Files slots.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use smithay::{
    desktop::Window,
    utils::{Logical, Point, Size},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};
use std::{collections::BTreeMap, path::PathBuf};

use crate::{
    placement_protocol::{valid_identity, FilesSlot, MAX_FILES_SLOTS},
    profile_storage::{self, Writer},
    tiling::size_refusal,
    Luma,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum App {
    Notes,
    Files,
    Settings,
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Key {
    Primary(App),
    Files(u32),
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Placement {
    workspace: u64,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
}

impl Placement {
    fn valid(self) -> bool {
        self.workspace != 0
            && (-32768..=32768).contains(&self.x)
            && (-32768..=32768).contains(&self.y)
            && (1..=32768).contains(&self.width)
            && (1..=32768).contains(&self.height)
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    version: u32,
    windows: BTreeMap<App, Placement>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    files_windows: BTreeMap<u32, FilesPlacement>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct FilesPlacement {
    identity: String,
    placement: Placement,
}

impl Document {
    fn valid(&self) -> bool {
        ((self.version == 1 && self.files_windows.is_empty()) || self.version == 2)
            && self.windows.values().all(|placement| placement.valid())
            && self.files_windows.iter().all(|(slot, record)| {
                (1..=MAX_FILES_SLOTS).contains(slot)
                    && valid_identity(&record.identity)
                    && record.placement.valid()
            })
    }

    fn get(&self, key: Key, identity: Option<&str>) -> Option<Placement> {
        match (key, identity) {
            (Key::Primary(app), _) => self.windows.get(&app).copied(),
            (Key::Files(1), None) => self.windows.get(&App::Files).copied(),
            (Key::Files(slot), Some(identity)) => self
                .files_windows
                .get(&slot)
                .filter(|record| record.identity == identity)
                .map(|record| record.placement),
            (Key::Files(_), None) => None,
        }
    }

    fn set(&mut self, key: Key, identity: Option<String>, placement: Placement) {
        match (key, identity) {
            (Key::Primary(app), _) => {
                self.windows.insert(app, placement);
            }
            (Key::Files(1), None) => {
                self.windows.insert(App::Files, placement);
            }
            (Key::Files(slot), Some(identity)) => {
                self.version = 2;
                self.files_windows.insert(
                    slot,
                    FilesPlacement {
                        identity,
                        placement,
                    },
                );
            }
            (Key::Files(_), None) => {}
        }
    }
}

impl Default for Document {
    fn default() -> Self {
        Self {
            version: 1,
            windows: BTreeMap::new(),
            files_windows: BTreeMap::new(),
        }
    }
}

#[derive(Default)]
pub(crate) struct WindowPlacements {
    profile_enabled: bool,
    document: Document,
    writer: Option<Writer<Document>>,
    owners: BTreeMap<Key, Window>,
    first_map: BTreeMap<Key, Placement>,
    revision: u64,
}

impl WindowPlacements {
    pub(crate) fn enabled(&self) -> bool {
        self.writer.is_some()
    }

    pub(crate) fn restore(&mut self, path: PathBuf) {
        self.profile_enabled = true;
        match profile_storage::load::<Document>(&path, 16384) {
            Ok(Some(document)) if document.valid() => {
                self.document = document;
            }
            Ok(None) => {}
            Ok(Some(_)) => {
                tracing::warn!(
                    "Workspace profile contains invalid or unsupported window placements"
                );
                return;
            }
            Err(error) => {
                tracing::warn!(%error, "Could not load window placements");
                return;
            }
        }
        match Writer::start(path) {
            Ok(writer) => self.writer = Some(writer),
            Err(error) => tracing::warn!(%error, "Could not start window placement storage"),
        }
    }

    pub(crate) fn forget(&mut self, window: &Window) {
        let slot = self
            .owners
            .iter()
            .find_map(|(key, owner)| (owner == window).then_some(*key));
        if let Some(key) = slot {
            self.owners.remove(&key);
            self.first_map.remove(&key);
        }
    }

    pub(crate) fn model(&self) -> Value {
        match &self.writer {
            Some(writer) => writer.model(),
            None if self.profile_enabled => json!({"status":"unavailable"}),
            None => json!({"status":"disabled"}),
        }
    }
}

impl Luma {
    fn placement_key(&self, window: &Window) -> Option<(Key, Option<String>)> {
        let top = window.toplevel()?;
        if !self.window_placements.enabled() || top.parent().is_some() || self.is_shell(window) {
            return None;
        }
        let desktop = self.trusted_root_desktop(window)?;
        with_states(top.wl_surface(), |states| {
            let state = states
                .data_map
                .get::<XdgToplevelSurfaceData>()?
                .lock()
                .ok()?;
            match (desktop, state.app_id.as_deref()?) {
                ("org.luma.Notes.desktop", "org.luma.Probe") => {
                    Some((Key::Primary(App::Notes), None))
                }
                ("org.luma.Settings.desktop", "org.luma.Settings") => {
                    Some((Key::Primary(App::Settings), None))
                }
                ("org.luma.Files.desktop", "org.luma.Files")
                    if self.profiled_files_window(window) =>
                {
                    let slot = states.data_map.get::<FilesSlot>()?;
                    let identity = (!slot.identity.is_empty()).then(|| slot.identity.clone());
                    Some((Key::Files(slot.slot), identity))
                }
                _ => None,
            }
        })
    }

    pub(crate) fn prepare_window_placement(&mut self, window: &Window) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        let std::collections::btree_map::Entry::Vacant(owner) =
            self.window_placements.owners.entry(key)
        else {
            return;
        };
        owner.insert(window.clone());
        let Some(placement) = self
            .window_placements
            .document
            .get(key, identity.as_deref())
        else {
            return;
        };
        self.window_placements.first_map.insert(key, placement);
        let Some(area) = self.work_area() else { return };
        let size: Size<i32, Logical> = (
            placement.width.min(area.size.w),
            placement.height.min(area.size.h),
        )
            .into();
        if !self.window_is_constrained(window) && size_refusal(window, size).is_none() {
            window.toplevel().unwrap().with_pending_state(|state| {
                if state.size.is_none() {
                    state.size = Some(size);
                }
            });
        }
    }

    pub(crate) fn restored_window_location(
        &mut self,
        window: &Window,
    ) -> Option<Point<i32, Logical>> {
        let (key, _) = self.placement_key(window)?;
        if self.window_placements.owners.get(&key) != Some(window) {
            return None;
        }
        let placement = self.window_placements.first_map.remove(&key)?;
        if let Some(id) = self.window_ids.get(window) {
            self.workspaces.assign(*id, placement.workspace);
        }
        (!self.window_is_constrained(window)).then_some((placement.x, placement.y).into())
    }

    pub(crate) fn save_window_placement(&mut self, window: &Window) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        if self.window_placements.owners.get(&key) != Some(window)
            || self.window_is_constrained(window)
            || !self.window_has_buffer(window)
            || self
                .window_layouts
                .get(window)
                .is_some_and(|layout| layout.is_pending())
        {
            return;
        }
        let Some(location) = self.space.element_location(window) else {
            return;
        };
        let Some(workspace) = self.window_workspace(window) else {
            return;
        };
        let size = window.geometry().size;
        let placement = Placement {
            workspace,
            x: location.x,
            y: location.y,
            width: size.w,
            height: size.h,
        };
        let storage = &mut self.window_placements;
        if !placement.valid() || storage.document.get(key, identity.as_deref()) == Some(placement) {
            return;
        }
        storage.document.set(key, identity, placement);
        storage.revision += 1;
        if let Some(writer) = &storage.writer {
            writer.submit(storage.revision, storage.document.clone());
        }
    }

    pub(crate) fn remember_initial_files_placement(&mut self, window: &Window) {
        let Some((key @ Key::Files(_), Some(identity))) = self.placement_key(window) else {
            return;
        };
        // Preserve the unclamped stored rectangle when reopening on a smaller output.
        if self
            .window_placements
            .document
            .get(key, Some(&identity))
            .is_none()
        {
            self.save_window_placement(window);
        }
    }
}
