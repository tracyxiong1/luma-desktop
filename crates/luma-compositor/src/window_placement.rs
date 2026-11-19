//! Placement for approved Luma application roots and stable window slots.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use smithay::{
    desktop::Window,
    utils::{Logical, Point, Rectangle, Size},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};
use std::{collections::BTreeMap, path::PathBuf};

use crate::{
    placement_protocol::{valid_identity, ProfileSlot, MAX_PROFILE_SLOTS},
    profile_storage::{self, Writer},
    tiling::{size_refusal, Tile},
    window_layout::WindowLayout,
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
    Slot(SlottedApp, u32),
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum SlottedApp {
    Files,
    Notes,
}

impl SlottedApp {
    fn primary(self) -> App {
        match self {
            Self::Files => App::Files,
            Self::Notes => App::Notes,
        }
    }
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum BaseLayout {
    #[default]
    Floating,
    Maximized,
    Tiled(Tile),
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SavedLayout {
    base: BaseLayout,
    fullscreen: bool,
}

impl SavedLayout {
    fn is_floating(&self) -> bool {
        *self == Self::default()
    }
}

fn is_false(value: &bool) -> bool {
    !value
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Placement {
    workspace: u64,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    #[serde(default, skip_serializing_if = "SavedLayout::is_floating")]
    layout: SavedLayout,
    #[serde(default, skip_serializing_if = "is_false")]
    minimized: bool,
}

impl Placement {
    fn valid(self) -> bool {
        self.workspace != 0
            && (-32768..=32768).contains(&self.x)
            && (-32768..=32768).contains(&self.y)
            && (1..=32768).contains(&self.width)
            && (1..=32768).contains(&self.height)
    }

    fn floating_rect(self, area: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        Rectangle::new(
            (self.x, self.y).into(),
            (self.width.min(area.size.w), self.height.min(area.size.h)).into(),
        )
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    version: u32,
    windows: BTreeMap<App, Placement>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    files_windows: BTreeMap<u32, SlotPlacement>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    notes_windows: BTreeMap<u32, SlotPlacement>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SlotPlacement {
    identity: String,
    placement: Placement,
}

impl Document {
    fn valid(&self) -> bool {
        ((self.version == 1 && self.files_windows.is_empty()) || matches!(self.version, 2..=4))
            && (self.version == 4 || self.notes_windows.is_empty())
            && self.windows.values().all(|placement| placement.valid())
            && (self.version >= 3
                || self
                    .windows
                    .values()
                    .chain(self.files_windows.values().map(|record| &record.placement))
                    .all(|placement| placement.layout.is_floating() && !placement.minimized))
            && self
                .files_windows
                .iter()
                .chain(self.notes_windows.iter())
                .all(|(slot, record)| {
                    (1..=MAX_PROFILE_SLOTS).contains(slot)
                        && valid_identity(&record.identity)
                        && record.placement.valid()
                })
    }

    fn get(&self, key: Key, identity: Option<&str>) -> Option<Placement> {
        match (key, identity) {
            (Key::Primary(app), _) => self.windows.get(&app).copied(),
            (Key::Slot(app, 1), None) => self.windows.get(&app.primary()).copied(),
            (Key::Slot(app, slot), Some(identity)) => (match app {
                SlottedApp::Files => &self.files_windows,
                SlottedApp::Notes => &self.notes_windows,
            })
            .get(&slot)
            .filter(|record| record.identity == identity)
            .map(|record| record.placement),
            (Key::Slot(_, _), None) => None,
        }
    }

    fn set(&mut self, key: Key, identity: Option<String>, placement: Placement) {
        if !placement.layout.is_floating() || placement.minimized {
            self.version = self.version.max(3);
        }
        match (key, identity) {
            (Key::Primary(app), _) => {
                self.windows.insert(app, placement);
            }
            (Key::Slot(app, 1), None) => {
                self.windows.insert(app.primary(), placement);
            }
            (Key::Slot(app, slot), Some(identity)) => {
                let (version, records) = match app {
                    SlottedApp::Files => (2, &mut self.files_windows),
                    SlottedApp::Notes => (4, &mut self.notes_windows),
                };
                self.version = self.version.max(version);
                records.insert(
                    slot,
                    SlotPlacement {
                        identity,
                        placement,
                    },
                );
            }
            (Key::Slot(_, _), None) => {}
        }
    }
}

impl Default for Document {
    fn default() -> Self {
        Self {
            version: 1,
            windows: BTreeMap::new(),
            files_windows: BTreeMap::new(),
            notes_windows: BTreeMap::new(),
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

    fn store(&mut self, key: Key, identity: Option<String>, placement: Placement) {
        if !placement.valid() || self.document.get(key, identity.as_deref()) == Some(placement) {
            return;
        }
        self.document.set(key, identity, placement);
        self.revision += 1;
        if let Some(writer) = &self.writer {
            writer.submit(self.revision, self.document.clone());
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
            let app = match (desktop, state.app_id.as_deref()?) {
                ("org.luma.Notes.desktop", "org.luma.Probe") => SlottedApp::Notes,
                ("org.luma.Files.desktop", "org.luma.Files") => SlottedApp::Files,
                ("org.luma.Settings.desktop", "org.luma.Settings") => {
                    return Some((Key::Primary(App::Settings), None));
                }
                _ => return None,
            };
            if !self.profiled_slot_window(window) {
                return None;
            }
            let slot = states.data_map.get::<ProfileSlot>()?;
            let identity = (!slot.identity.is_empty()).then(|| slot.identity.clone());
            Some((Key::Slot(app, slot.slot), identity))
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
        let floating = placement.floating_rect(area);
        let saved = placement.layout;
        if self.restores_window_layout(window)
            && !saved.is_floating()
            && !self.window_is_constrained(window)
        {
            let tile = match saved.base {
                BaseLayout::Tiled(tile) => Some(tile),
                _ => None,
            };
            let target = if saved.fullscreen {
                self.output_rect()
            } else {
                Some(tile.map_or(area, |tile| tile.rect(area)))
            };
            if target.is_some_and(|target| size_refusal(window, target.size).is_none()) {
                self.window_layouts.insert(
                    window.clone(),
                    WindowLayout::restored(
                        floating,
                        saved.base == BaseLayout::Maximized,
                        saved.fullscreen,
                        tile,
                    ),
                );
                self.configure_window_layout(window);
                return;
            }
        }
        let size: Size<i32, Logical> = floating.size;
        if !self.window_is_constrained(window) && size_refusal(window, size).is_none() {
            window.toplevel().unwrap().with_pending_state(|state| {
                if state.size.is_none() {
                    state.size = Some(size);
                }
            });
        }
    }

    pub(crate) fn apply_window_placement(
        &mut self,
        window: &Window,
    ) -> Option<(Option<Point<i32, Logical>>, bool)> {
        let (key, _) = self.placement_key(window)?;
        if self.window_placements.owners.get(&key) != Some(window) {
            return None;
        }
        let placement = self.window_placements.first_map.remove(&key)?;
        if let Some(id) = self.window_ids.get(window) {
            self.workspaces.assign(*id, placement.workspace);
        }
        let location =
            (!self.window_is_constrained(window)).then_some((placement.x, placement.y).into());
        Some((
            location,
            placement.minimized && self.restores_window_layout(window),
        ))
    }

    pub(crate) fn save_window_placement(&mut self, window: &Window) {
        if !self.window_is_constrained(window)
            && !self
                .window_layouts
                .get(window)
                .is_some_and(WindowLayout::is_pending)
        {
            self.save_profile_geometry(window, None, SavedLayout::default());
        }
    }

    pub(crate) fn save_window_workspace(&mut self, window: &Window) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        if self.window_placements.owners.get(&key) != Some(window) {
            return;
        }
        if let (Some(mut placement), Some(workspace)) = (
            self.window_placements
                .document
                .get(key, identity.as_deref()),
            self.window_workspace(window),
        ) {
            placement.workspace = workspace;
            self.window_placements.store(key, identity, placement);
        } else {
            self.save_window_placement(window);
        }
    }

    pub(crate) fn save_window_minimization(&mut self, window: &Window) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        if self.window_placements.owners.get(&key) != Some(window)
            || !self.window_has_buffer(window)
        {
            return;
        }
        let minimized = self.minimized_windows.contains_key(window);
        if let Some(mut placement) = self
            .window_placements
            .document
            .get(key, identity.as_deref())
        {
            placement.minimized = minimized;
            self.window_placements.store(key, identity, placement);
        } else if minimized {
            // A user can minimize a window before it has ever moved or resized.
            // Preserve a previously saved layout above while any new configure is pending.
            let floating = self
                .window_layouts
                .get(window)
                .and_then(|layout| layout.floating);
            self.save_profile_geometry(window, floating, SavedLayout::default());
        }
    }

    pub(crate) fn save_committed_window_layout(&mut self, window: &Window, layout: &WindowLayout) {
        let base = if layout.maximized == (true, true) {
            BaseLayout::Maximized
        } else {
            layout.tile.map_or(BaseLayout::Floating, BaseLayout::Tiled)
        };
        let saved = SavedLayout {
            base,
            fullscreen: layout.fullscreen,
        };
        if saved.is_floating() {
            self.save_profile_geometry(window, None, saved);
        } else if let Some(floating) = layout.floating {
            self.save_profile_geometry(window, Some(floating), saved);
        }
    }

    fn save_profile_geometry(
        &mut self,
        window: &Window,
        floating: Option<Rectangle<i32, Logical>>,
        layout: SavedLayout,
    ) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        if self.window_placements.owners.get(&key) != Some(window)
            || !self.window_has_buffer(window)
        {
            return;
        }
        let Some(rect) = floating.or_else(|| {
            self.space
                .element_location(window)
                .or_else(|| self.minimized_windows.get(window).copied())
                .map(|location| Rectangle::new(location, window.geometry().size))
        }) else {
            return;
        };
        let Some(workspace) = self.window_workspace(window) else {
            return;
        };
        let placement = Placement {
            workspace,
            x: rect.loc.x,
            y: rect.loc.y,
            width: rect.size.w,
            height: rect.size.h,
            layout,
            minimized: self.minimized_windows.contains_key(window),
        };
        self.window_placements.store(key, identity, placement);
    }

    pub(crate) fn remember_initial_slotted_placement(&mut self, window: &Window) {
        let Some((key @ Key::Slot(_, _), Some(identity))) = self.placement_key(window) else {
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
