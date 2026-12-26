//! Placement for managed application roots, window slots and document launches.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use smithay::{
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle, Size},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};
use std::{
    collections::{BTreeMap, HashMap},
    fs, io,
    path::{Path, PathBuf},
};

use crate::{
    output::SECONDARY_NAME,
    placement_protocol::{valid_identity, ProfileSlot, MAX_PROFILE_SLOTS},
    profile_storage::{self, SaveBarrier, Writer},
    tiling::{fit_wayland_size, size_refusal, Tile},
    window_layout::WindowLayout,
    workspace_storage::Layout,
    workspaces::Workspaces,
    Luma,
};

const MAX_DOCUMENT_WINDOWS: usize = 32;
const MAX_PLACEMENT_BYTES: usize = 16384;
const LEGACY_COMBINED_VERSION: u32 = 5;
const DOCUMENT_PLACEMENT_VERSION: u32 = 1;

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
    Document([u8; 64]),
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
    MaximizedHorizontal,
    MaximizedVertical,
    Tiled(Tile),
}

impl BaseLayout {
    fn maximized_axes(self) -> (bool, bool) {
        match self {
            Self::Maximized => (true, true),
            Self::MaximizedHorizontal => (true, false),
            Self::MaximizedVertical => (false, true),
            _ => (false, false),
        }
    }

    fn single_axis(self) -> bool {
        matches!(self, Self::MaximizedHorizontal | Self::MaximizedVertical)
    }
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

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) struct LayoutCheckpoint {
    mode: SavedLayout,
    floating: Option<Rectangle<i32, Logical>>,
}

impl LayoutCheckpoint {
    pub(crate) fn for_layout(layout: &WindowLayout) -> Option<Self> {
        let base = match layout.maximized {
            (true, true) => BaseLayout::Maximized,
            (true, false) => BaseLayout::MaximizedHorizontal,
            (false, true) => BaseLayout::MaximizedVertical,
            (false, false) => layout.tile.map_or(BaseLayout::Floating, BaseLayout::Tiled),
        };
        let mode = SavedLayout {
            base,
            fullscreen: layout.fullscreen,
        };
        let floating = if mode.is_floating() && layout.configured_floating_fit.is_none() {
            None
        } else {
            Some(layout.floating?)
        };
        Some(Self { mode, floating })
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    secondary_offset: Option<[i32; 2]>,
}

impl Placement {
    fn without_single_axis(mut self) -> Self {
        if self.layout.base.single_axis() {
            self.layout.base = BaseLayout::Floating;
        }
        self
    }

    fn has_top_or_bottom_tile(&self) -> bool {
        matches!(self.layout.base, BaseLayout::Tiled(tile) if tile.is_top_or_bottom_half())
    }

    fn without_top_or_bottom_tile(mut self) -> Self {
        if self.has_top_or_bottom_tile() {
            self.layout.base = BaseLayout::Floating;
        }
        self
    }

    fn valid(self) -> bool {
        self.workspace != 0
            && (-32768..=32768).contains(&self.x)
            && (-32768..=32768).contains(&self.y)
            && (1..=32768).contains(&self.width)
            && (1..=32768).contains(&self.height)
            && self.secondary_offset.is_none_or(|offset| {
                offset
                    .into_iter()
                    .all(|axis| (-32768..=32768).contains(&axis))
            })
    }

    fn floating_rect(self) -> Rectangle<i32, Logical> {
        Rectangle::new((self.x, self.y).into(), (self.width, self.height).into())
    }

    fn floating_rect_on(
        self,
        output: &Output,
        area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let mut floating = self.floating_rect();
        if let Some(offset) = self
            .secondary_offset
            .filter(|_| output.name() == SECONDARY_NAME)
        {
            floating.loc = area.loc + Point::from((offset[0], offset[1]));
        }
        floating
    }

    fn overlay_secondary_offset(&mut self, saved: Option<Self>) {
        if let Some(saved) = saved.filter(|saved| {
            Self {
                secondary_offset: None,
                ..*saved
            } == *self
        }) {
            self.secondary_offset = saved.secondary_offset;
        }
    }
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    version: u32,
    windows: BTreeMap<App, Placement>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    files_windows: BTreeMap<u32, SlotPlacement>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    notes_windows: BTreeMap<u32, SlotPlacement>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    document_windows: Vec<DocumentPlacement>,
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SlotPlacement {
    identity: String,
    placement: Placement,
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct DocumentPlacement {
    fingerprint: String,
    placement: Placement,
}

fn valid_document_placements(records: &[DocumentPlacement]) -> bool {
    records.len() <= MAX_DOCUMENT_WINDOWS
        && records.iter().enumerate().all(|(index, record)| {
            let bytes = record.fingerprint.as_bytes();
            bytes.len() == 64
                && bytes
                    .iter()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(b))
                && record.placement.valid()
                && !records[..index]
                    .iter()
                    .any(|other| other.fingerprint == record.fingerprint)
        })
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct DocumentPlacements {
    version: u32,
    document_windows: Vec<DocumentPlacement>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct X11AxisWrite {
    version: u32,
    documents: Vec<DocumentPlacement>,
    axes: Vec<DocumentPlacement>,
}

impl X11AxisWrite {
    fn valid(&self) -> bool {
        self.version == DOCUMENT_PLACEMENT_VERSION
            && valid_document_placements(&self.documents)
            && self
                .documents
                .iter()
                .all(|record| !record.placement.layout.base.single_axis())
            && valid_document_placements(&self.axes)
            && self.axes.iter().all(|axis| {
                axis.placement.layout.base.single_axis()
                    && self.documents.iter().any(|record| {
                        record.fingerprint == axis.fingerprint
                            && record.placement == axis.placement.without_single_axis()
                    })
            })
    }
}

fn document_path(path: &Path) -> PathBuf {
    path.with_file_name("window-document-placements.json")
}

fn load_document_placements(path: &Path) -> io::Result<Vec<DocumentPlacement>> {
    match profile_storage::load::<DocumentPlacements>(&document_path(path), MAX_PLACEMENT_BYTES)? {
        Some(extension)
            if extension.version == DOCUMENT_PLACEMENT_VERSION
                && valid_document_placements(&extension.document_windows) =>
        {
            Ok(extension.document_windows)
        }
        None => Ok(Vec::new()),
        Some(_) => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid or unsupported document window placements",
        )),
    }
}

struct PlacementStorage {
    base: Option<Document>,
    documents: Vec<DocumentPlacement>,
    x11_axes: Vec<DocumentPlacement>,
    x11_axis_write: Option<X11AxisWrite>,
    secondary_positions: Option<Document>,
    stacked_tiles: Option<Document>,
}

fn secondary_positions_path(path: &Path) -> PathBuf {
    path.with_file_name("window-secondary-placements.json")
}

fn stacked_tiles_path(path: &Path) -> PathBuf {
    path.with_file_name("window-top-bottom-placements.json")
}

fn x11_axis_path(path: &Path) -> PathBuf {
    path.with_file_name("window-x11-axis-placements.json")
}

fn x11_axis_write_path(path: &Path) -> PathBuf {
    path.with_file_name("window-x11-axis-pending.json")
}

impl PlacementStorage {
    fn load(path: &Path) -> io::Result<(Self, Document)> {
        let base = profile_storage::load::<Document>(path, MAX_PLACEMENT_BYTES)?;
        if base.as_ref().is_some_and(|base| !base.valid()) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid or unsupported window placements",
            ));
        }
        let documents = load_document_placements(path)?;
        let mut state = base.clone().unwrap_or_default();
        let embedded = std::mem::replace(&mut state.document_windows, documents.clone());
        if state.version == LEGACY_COMBINED_VERSION {
            state.version = 4;
            // A legacy session can update the combined file after a rollback.
            // Keep its latest entries over any overlapping extension entries.
            for record in embedded {
                state.remember_document(record);
            }
        }
        let x11_axes = match profile_storage::load::<DocumentPlacements>(
            &x11_axis_path(path),
            MAX_PLACEMENT_BYTES,
        ) {
            Ok(Some(extension))
                if extension.version == DOCUMENT_PLACEMENT_VERSION
                    && valid_document_placements(&extension.document_windows)
                    && extension
                        .document_windows
                        .iter()
                        .all(|entry| entry.placement.layout.base.single_axis()) =>
            {
                extension.document_windows
            }
            Ok(None) => Vec::new(),
            Ok(Some(_)) | Err(_) => {
                tracing::warn!("Ignoring unreadable X11 single-axis window placements");
                Vec::new()
            }
        };
        let x11_axis_write = match profile_storage::load::<X11AxisWrite>(
            &x11_axis_write_path(path),
            MAX_PLACEMENT_BYTES,
        ) {
            Ok(Some(write)) if write.valid() => Some(write),
            Ok(None) => None,
            Ok(Some(_)) | Err(_) => {
                tracing::warn!("Ignoring unreadable pending X11 axis placement");
                None
            }
        };
        let axes = x11_axis_write
            .as_ref()
            .filter(|write| write.documents == state.document_windows)
            .map_or(x11_axes.as_slice(), |write| write.axes.as_slice());
        state.overlay_x11_axes(axes);
        let secondary_positions = match profile_storage::load::<Document>(
            &secondary_positions_path(path),
            2 * MAX_PLACEMENT_BYTES,
        ) {
            Ok(Some(positions))
                if positions.version == LEGACY_COMBINED_VERSION && positions.valid() =>
            {
                state.overlay_secondary_positions(&positions);
                Some(positions)
            }
            Ok(None) => None,
            Ok(Some(_)) | Err(_) => {
                tracing::warn!("Ignoring unreadable secondary display window placements");
                None
            }
        };
        let stacked_tiles = match profile_storage::load::<Document>(
            &stacked_tiles_path(path),
            2 * MAX_PLACEMENT_BYTES,
        ) {
            Ok(Some(tiles)) if tiles.version == LEGACY_COMBINED_VERSION && tiles.valid() => {
                state.overlay_placements(&tiles, |placement, tile| {
                    // An older build may have changed the floating fallback.
                    if let Some(tile) = tile.filter(|tile| {
                        tile.has_top_or_bottom_tile()
                            && tile.without_top_or_bottom_tile() == *placement
                    }) {
                        *placement = tile;
                    }
                });
                Some(tiles)
            }
            Ok(None) => None,
            Ok(Some(_)) | Err(_) => {
                tracing::warn!("Ignoring unreadable top and bottom window placements");
                None
            }
        };
        Ok((
            Self {
                base,
                documents,
                x11_axes,
                x11_axis_write,
                secondary_positions,
                stacked_tiles,
            },
            state,
        ))
    }

    fn needs_migration(&self) -> bool {
        self.base
            .as_ref()
            .is_some_and(|base| base.version == LEGACY_COMBINED_VERSION)
    }

    fn save(&mut self, state: &Document, path: &Path) -> io::Result<()> {
        self.finish_x11_axis_write(path)?;
        let mut checkpoint = state.clone();
        // Older bundles read the floating fallback for the two new tile modes.
        for placement in checkpoint.placements_mut() {
            *placement = placement.without_top_or_bottom_tile();
        }
        let has_secondary_positions = checkpoint.take_secondary_positions();
        let mut documents = std::mem::take(&mut checkpoint.document_windows);
        let mut x11_axes = Vec::new();
        for entry in &mut documents {
            if entry.placement.layout.base.single_axis() {
                x11_axes.push(entry.clone());
                entry.placement = entry.placement.without_single_axis();
            }
        }
        if self.x11_axes != x11_axes && self.documents != documents {
            // Keep the last published axes until the new fallback is durable.
            // At startup the pending axes apply only to that exact fallback.
            let write = self.x11_axis_write.insert(X11AxisWrite {
                version: DOCUMENT_PLACEMENT_VERSION,
                documents: documents.clone(),
                axes: x11_axes.clone(),
            });
            profile_storage::save(write, &x11_axis_write_path(path))?;
        }
        if self.documents != documents || (self.needs_migration() && !documents.is_empty()) {
            let extension = DocumentPlacements {
                version: DOCUMENT_PLACEMENT_VERSION,
                document_windows: documents,
            };
            // Keep the combined file intact until the extracted records are durable.
            profile_storage::save(&extension, &document_path(path))?;
            self.documents = extension.document_windows;
        }
        self.finish_x11_axis_write(path)?;
        self.save_x11_axes(path, x11_axes)?;
        if self.base.as_ref() != Some(&checkpoint) {
            profile_storage::save(&checkpoint, path)?;
            self.base = Some(checkpoint);
        }
        if has_secondary_positions || self.secondary_positions.is_some() {
            let mut positions = if has_secondary_positions {
                let mut fallback = state.clone();
                for placement in fallback.placements_mut() {
                    *placement = placement.without_top_or_bottom_tile();
                }
                fallback
            } else {
                Document::default()
            };
            positions.version = LEGACY_COMBINED_VERSION;
            if self.secondary_positions.as_ref() != Some(&positions) {
                // Only a matching, already durable legacy placement can use an offset.
                profile_storage::save(&positions, &secondary_positions_path(path))?;
                self.secondary_positions = Some(positions);
            }
        }
        let tiles = state.top_and_bottom_placements();
        if (self.stacked_tiles.is_some() || !tiles.is_empty())
            && self.stacked_tiles.as_ref() != Some(&tiles)
        {
            profile_storage::save(&tiles, &stacked_tiles_path(path))?;
            self.stacked_tiles = Some(tiles);
        }
        Ok(())
    }

    fn save_x11_axes(&mut self, path: &Path, axes: Vec<DocumentPlacement>) -> io::Result<()> {
        if self.x11_axes != axes {
            let extension = DocumentPlacements {
                version: DOCUMENT_PLACEMENT_VERSION,
                document_windows: axes,
            };
            profile_storage::save(&extension, &x11_axis_path(path))?;
            self.x11_axes = extension.document_windows;
        }
        Ok(())
    }

    fn finish_x11_axis_write(&mut self, path: &Path) -> io::Result<()> {
        let Some(write) = self.x11_axis_write.as_ref() else {
            return Ok(());
        };
        // A failed sync can occur after rename. Consult the actual fallback
        // before discarding an intent from an earlier failed write.
        let documents = load_document_placements(path)?;
        if write.documents == documents {
            self.save_x11_axes(path, write.axes.clone())?;
        }
        self.documents = documents;
        match fs::remove_file(x11_axis_write_path(path)) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        fs::File::open(path.parent().unwrap())?.sync_all()?;
        self.x11_axis_write = None;
        Ok(())
    }
}

impl Document {
    fn is_empty(&self) -> bool {
        self.windows.is_empty()
            && self.files_windows.is_empty()
            && self.notes_windows.is_empty()
            && self.document_windows.is_empty()
    }

    fn top_and_bottom_placements(&self) -> Self {
        let mut tiles = self.clone();
        tiles.version = LEGACY_COMBINED_VERSION;
        tiles
            .windows
            .retain(|_, placement| placement.has_top_or_bottom_tile());
        for slots in [&mut tiles.files_windows, &mut tiles.notes_windows] {
            slots.retain(|_, entry| entry.placement.has_top_or_bottom_tile());
        }
        tiles
            .document_windows
            .retain(|entry| entry.placement.has_top_or_bottom_tile());
        tiles
    }

    fn referenced_workspaces(&self) -> impl Iterator<Item = u64> + '_ {
        self.windows
            .values()
            .map(|placement| placement.workspace)
            .chain(
                self.files_windows
                    .values()
                    .chain(self.notes_windows.values())
                    .map(|slot| slot.placement.workspace),
            )
            .chain(
                self.document_windows
                    .iter()
                    .map(|entry| entry.placement.workspace),
            )
    }

    fn placements_mut(&mut self) -> impl Iterator<Item = &mut Placement> {
        self.windows
            .values_mut()
            .chain(
                self.files_windows
                    .values_mut()
                    .map(|slot| &mut slot.placement),
            )
            .chain(
                self.notes_windows
                    .values_mut()
                    .map(|slot| &mut slot.placement),
            )
            .chain(
                self.document_windows
                    .iter_mut()
                    .map(|entry| &mut entry.placement),
            )
    }

    fn take_secondary_positions(&mut self) -> bool {
        let mut found = false;
        for placement in self.placements_mut() {
            found |= placement.secondary_offset.take().is_some();
        }
        found
    }

    fn overlay_secondary_positions(&mut self, saved: &Self) {
        self.overlay_placements(saved, Placement::overlay_secondary_offset);
    }

    fn overlay_placements(
        &mut self,
        saved: &Self,
        apply: impl Fn(&mut Placement, Option<Placement>),
    ) {
        for (app, placement) in &mut self.windows {
            apply(placement, saved.windows.get(app).copied());
        }
        for (slots, anchors) in [
            (&mut self.files_windows, &saved.files_windows),
            (&mut self.notes_windows, &saved.notes_windows),
        ] {
            for (slot, entry) in slots {
                let saved = anchors
                    .get(slot)
                    .filter(|anchor| anchor.identity == entry.identity);
                apply(&mut entry.placement, saved.map(|anchor| anchor.placement));
            }
        }
        for entry in &mut self.document_windows {
            let saved = saved
                .document_windows
                .iter()
                .find(|anchor| anchor.fingerprint == entry.fingerprint);
            apply(&mut entry.placement, saved.map(|anchor| anchor.placement));
        }
    }

    fn overlay_x11_axes(&mut self, x11_axes: &[DocumentPlacement]) {
        for record in &mut self.document_windows {
            // A rollback can update the ordinary checkpoint. Only extend the
            // exact fallback record that was written alongside this axis.
            if let Some(axis) = x11_axes.iter().find(|axis| {
                axis.fingerprint == record.fingerprint
                    && axis.placement.without_single_axis() == record.placement
            }) {
                record.placement = axis.placement;
            }
        }
    }

    fn valid(&self) -> bool {
        matches!(self.version, 1..=LEGACY_COMBINED_VERSION)
            && (self.version >= 2 || self.files_windows.is_empty())
            && (self.version >= 4 || self.notes_windows.is_empty())
            && (self.version == LEGACY_COMBINED_VERSION || self.document_windows.is_empty())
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
            && valid_document_placements(&self.document_windows)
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
            (Key::Document(fingerprint), _) => self
                .document_windows
                .iter()
                .find(|record| record.fingerprint.as_bytes() == fingerprint)
                .map(|record| record.placement),
        }
    }

    fn set(&mut self, key: Key, identity: Option<String>, placement: Placement) {
        if !matches!(key, Key::Document(_))
            && (!placement.layout.is_floating() || placement.minimized)
        {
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
            (Key::Document(fingerprint), _) => {
                self.remember_document(DocumentPlacement {
                    fingerprint: std::str::from_utf8(&fingerprint)
                        .expect("validated document fingerprint")
                        .into(),
                    placement,
                });
            }
        }
    }

    fn remember_document(&mut self, placement: DocumentPlacement) {
        let records = &mut self.document_windows;
        records.retain(|record| record.fingerprint != placement.fingerprint);
        if records.len() >= MAX_DOCUMENT_WINDOWS {
            records.remove(0);
        }
        records.push(placement);
    }
}

impl Default for Document {
    fn default() -> Self {
        Self {
            version: 1,
            windows: BTreeMap::new(),
            files_windows: BTreeMap::new(),
            notes_windows: BTreeMap::new(),
            document_windows: Vec::new(),
        }
    }
}

#[derive(Default)]
pub(crate) struct WindowPlacements {
    profile_enabled: bool,
    document: Document,
    writer: Option<Writer<PlacementWrite>>,
    topology: Option<SaveBarrier<Layout>>,
    owners: BTreeMap<Key, Window>,
    first_map: HashMap<Window, Placement>,
    awaiting_secondary: HashMap<Window, Placement>,
    revision: u64,
}

struct PlacementWrite {
    document: Document,
    topology: Option<SaveBarrier<Layout>>,
}

impl WindowPlacements {
    pub(crate) fn enabled(&self) -> bool {
        self.writer.is_some()
    }

    pub(crate) fn restore(&mut self, path: PathBuf) {
        self.profile_enabled = true;
        let (mut storage, document) = match PlacementStorage::load(&path) {
            Ok(value) => value,
            Err(error) => {
                tracing::warn!(%error, "Could not load window placements");
                return;
            }
        };
        self.document = document;
        let needs_migration = storage.needs_migration();
        let mut legacy_snapshot = needs_migration.then(|| self.document.clone());
        match Writer::start_retrying_with(path, move |write: &PlacementWrite, path| {
            if let Some(topology) = &write.topology {
                topology.wait()?;
            }
            // Finish the conversion before writing edits that could be masked by
            // the still-readable legacy records after an interrupted migration.
            if let Some(snapshot) = &legacy_snapshot {
                storage.save(snapshot, path)?;
                legacy_snapshot = None;
            }
            storage.save(&write.document, path)
        }) {
            Ok(writer) => {
                self.writer = Some(writer);
                if needs_migration {
                    self.submit(None);
                }
            }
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
        }
        self.first_map.remove(window);
        self.cancel_secondary_restore(window);
    }

    pub(crate) fn cancel_secondary_restore(&mut self, window: &Window) {
        self.awaiting_secondary.remove(window);
    }

    pub(crate) fn model(&self) -> Value {
        match &self.writer {
            Some(writer) => writer.model(),
            None if self.profile_enabled => json!({"status":"unavailable"}),
            None => json!({"status":"disabled"}),
        }
    }

    fn store(
        &mut self,
        key: Key,
        identity: Option<String>,
        placement: Placement,
        workspaces: &Workspaces,
    ) {
        if !placement.valid() || self.document.get(key, identity.as_deref()) == Some(placement) {
            return;
        }
        self.document.set(key, identity, placement);
        self.submit(workspaces.creation_barrier(self.document.referenced_workspaces()));
    }

    pub(crate) fn migrate_workspace(
        &mut self,
        closed: u64,
        successor: u64,
        topology: Option<SaveBarrier<Layout>>,
    ) {
        self.topology = topology;
        let mut changed = false;
        for placement in self.document.placements_mut() {
            if placement.workspace == closed {
                placement.workspace = successor;
                changed = true;
            }
        }
        for placement in self
            .first_map
            .values_mut()
            .chain(self.awaiting_secondary.values_mut())
        {
            if placement.workspace == closed {
                placement.workspace = successor;
            }
        }
        if changed {
            self.submit(None);
        }
    }

    pub(crate) fn reconcile_workspaces(&mut self, workspaces: &Workspaces) {
        let mut changed = false;
        for placement in self.document.placements_mut() {
            if let Some(destination) = workspaces.closed_workspace_destination(placement.workspace)
            {
                placement.workspace = destination;
                changed = true;
            }
        }
        if changed {
            self.submit(None);
        }
    }

    fn submit(&mut self, creation: Option<SaveBarrier<Layout>>) {
        self.revision += 1;
        if let Some(writer) = &self.writer {
            let topology = self
                .topology
                .iter()
                .cloned()
                .chain(creation)
                .max_by_key(SaveBarrier::revision);
            writer.submit(
                self.revision,
                PlacementWrite {
                    document: self.document.clone(),
                    topology,
                },
            );
        }
    }
}

impl Luma {
    fn defer_secondary_restore(&mut self, window: &Window, placement: Placement) {
        if placement.secondary_offset.is_some()
            && self
                .virtual_secondary
                .as_ref()
                .is_some_and(|output| !output.connected())
        {
            self.window_placements
                .awaiting_secondary
                .insert(window.clone(), placement);
        }
    }

    pub(crate) fn restore_reopened_secondary_windows(&mut self) {
        let windows: Vec<_> = self
            .window_placements
            .awaiting_secondary
            .keys()
            .cloned()
            .collect();
        for window in windows {
            self.restore_reopened_secondary_window(&window);
        }
    }

    pub(crate) fn restore_reopened_secondary_window(&mut self, window: &Window) {
        let Some(placement) = self
            .window_placements
            .awaiting_secondary
            .get(window)
            .copied()
        else {
            return;
        };
        if self.space.element_location(window).is_none()
            || !self.window_has_buffer(window)
            || self.window_parents.iter().any(|(child, parent)| {
                parent == window && self.space.element_location(child).is_some()
            })
        {
            return;
        }
        let mut layout = self.window_layouts.get(window).cloned().unwrap_or_default();
        if layout.save_on_commit || layout.drag_restore.is_some() {
            self.window_placements.cancel_secondary_restore(window);
            return;
        }
        let Some(destination) = self
            .space
            .outputs()
            .find(|output| output.name() == SECONDARY_NAME)
            .cloned()
        else {
            return;
        };
        if layout.transfer_output.is_some() {
            return;
        }
        // The fallback configure may still be in flight. Use the saved size
        // and run the usual acknowledgment path against the reconnected output.
        layout.retain_floating_preference(None);
        layout.floating = Some(placement.floating_rect());
        let [x, y] = placement
            .secondary_offset
            .expect("deferred placement on the secondary");
        self.floating_position_offsets
            .insert(window.clone(), (x, y).into());
        self.begin_display_transfer(window, layout, destination);
    }

    fn saved_placement_output(&self, window: &Window, placement: Placement) -> Option<&Output> {
        if placement.secondary_offset.is_some() {
            if let Some(output) = self
                .space
                .outputs()
                .find(|output| output.name() == SECONDARY_NAME)
            {
                return Some(output);
            }
        }
        self.output_for_window_rect(window, placement.floating_rect())
    }

    fn placement_key(&self, window: &Window) -> Option<(Key, Option<String>)> {
        if !self.window_placements.enabled() {
            return None;
        }
        if window.x11_surface().is_some() {
            return Some((Key::Document(self.x11_document_window_key(window)?), None));
        }
        let top = window.toplevel()?;
        if top.parent().is_some() || self.is_shell(window) {
            return None;
        }
        let desktop = self.trusted_root_desktop(window)?;
        with_states(top.wl_surface(), |states| {
            let state = states
                .data_map
                .get::<XdgToplevelSurfaceData>()?
                .lock()
                .ok()?;
            let app_id = state.app_id.as_deref()?;
            if let Some(key) = self.document_window_key(window, app_id) {
                return Some((Key::Document(key), None));
            }
            let app = match (desktop, app_id) {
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

    pub(crate) fn restore_x11_document_placement(&mut self, window: &Window) {
        if !self.mapped_windows.contains(window) {
            return;
        }
        let Some((key, _)) = self.placement_key(window) else {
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
            .get(key, None)
            .filter(|_| self.restores_window_layout(window))
        else {
            if let Some(layout) = self.window_layouts.get_mut(window) {
                if layout.is_pending() {
                    layout.save_on_commit = true;
                } else {
                    let layout = layout.clone();
                    self.save_committed_window_layout(window, &layout);
                }
            } else {
                self.remember_initial_profile_placement(window);
            }
            return;
        };
        self.defer_secondary_restore(window, placement);
        self.relocate_window_group(window, placement.workspace);
        let Some(output) = self.saved_placement_output(window, placement).cloned() else {
            return;
        };
        let Some(area) = self.output_work_area(&output) else {
            return;
        };
        let mut floating = placement.floating_rect_on(&output, area);
        let saved = placement.layout;
        let mut bounded = (
            floating.size.w.min(area.size.w),
            floating.size.h.min(area.size.h),
        )
            .into();
        if saved.is_floating() {
            if size_refusal(window, floating.size).is_some() {
                floating.size = window
                    .x11_surface()
                    .and_then(|surface| crate::x11_layout::fit_x11_size(surface, bounded, bounded))
                    .unwrap_or_else(|| window.geometry().size);
            }
        } else if size_refusal(window, bounded).is_some() {
            floating.size = window.geometry().size;
            bounded = floating.size;
        } else if size_refusal(window, floating.size).is_some() {
            floating.size = bounded;
        }
        let mut tile = match saved.base {
            BaseLayout::Tiled(tile) => Some(tile),
            _ => None,
        };
        let mut axes = saved.base.maximized_axes();
        let base_size = tile.map_or_else(
            || {
                Size::from((
                    if axes.0 { area.size.w } else { bounded.w },
                    if axes.1 { area.size.h } else { bounded.h },
                ))
            },
            |tile| self.tile_rect(window, tile, area).size,
        );
        if size_refusal(window, base_size).is_some() {
            axes = (false, false);
            tile = None;
        }
        let fullscreen = saved.fullscreen
            && self
                .space
                .output_geometry(&output)
                .is_some_and(|rect| size_refusal(window, rect.size).is_none());
        let mut layout = WindowLayout::restored(floating, axes, fullscreen, tile);
        layout.output = Some(output);
        // Iconification withdraws the X11 buffer. Finish the configure while
        // the client can still paint, then apply the saved minimized state.
        layout.minimize_on_commit = placement.minimized;
        if let Some(previous) = self.window_layouts.get(window) {
            layout.x11 = previous.x11.clone();
        }
        self.window_layouts.insert(window.clone(), layout);
        self.configure_x11_layout(window);
        if !self.on_current_workspace(window) {
            if let Some(output) = self.window_output(window) {
                // Let the initial buffer release its frame callback even when
                // this window never appears on the current workspace.
                window.send_frame(
                    output,
                    self.start_time.elapsed(),
                    Some(std::time::Duration::ZERO),
                    |_, _| Some(output.clone()),
                );
            }
        }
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
        if matches!(key, Key::Document(_)) && !self.restores_window_layout(window) {
            return;
        }
        let Some(placement) = self
            .window_placements
            .document
            .get(key, identity.as_deref())
        else {
            return;
        };
        self.window_placements
            .first_map
            .insert(window.clone(), placement);
        let Some(output) = self.window_output(window).cloned() else {
            return;
        };
        let Some(area) = self.output_work_area(&output) else {
            return;
        };
        let floating = placement.floating_rect_on(&output, area);
        if let Some(layout) = self.window_layouts.get_mut(window) {
            if layout.fullscreen || layout.maximized == (true, true) {
                layout.floating = Some(floating);
            } else if let Some(size) = fit_wayland_size(window, floating.size, area.size) {
                layout.floating = Some(Rectangle::new(floating.loc, size));
                layout.before_output_fit = (size != floating.size).then_some(floating.size);
            }
            return;
        }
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
                self.space.output_geometry(&output)
            } else {
                Some(tile.map_or(area, |tile| self.tile_rect(window, tile, area)))
            };
            if target.is_some_and(|target| size_refusal(window, target.size).is_none()) {
                let mut layout = WindowLayout::restored(
                    floating,
                    (
                        saved.base == BaseLayout::Maximized,
                        saved.base == BaseLayout::Maximized,
                    ),
                    saved.fullscreen,
                    tile,
                );
                layout.output = Some(output);
                self.window_layouts.insert(window.clone(), layout);
                return;
            }
        }
        if !self.window_is_constrained(window) {
            let Some(size) = fit_wayland_size(window, floating.size, area.size) else {
                return;
            };
            let configured = window.toplevel().unwrap().with_pending_state(|state| {
                if state.size.is_some() {
                    return false;
                }
                state.size = Some(size);
                true
            });
            if configured && size != floating.size {
                self.window_layouts
                    .entry(window.clone())
                    .or_insert_with(|| {
                        let mut layout = WindowLayout::restored(
                            Rectangle::new(floating.loc, size),
                            (false, false),
                            false,
                            None,
                        );
                        layout.before_output_fit = Some(floating.size);
                        layout
                    });
            }
        }
    }

    pub(crate) fn apply_window_placement(
        &mut self,
        window: &Window,
    ) -> Option<(Option<Point<i32, Logical>>, bool)> {
        let target = self
            .window_placements
            .first_map
            .get(window)
            .and_then(|placement| {
                let output = self.initial_window_placement_output(window)?;
                let area = self.output_work_area(output)?;
                Some((placement.floating_rect_on(output, area), area))
            });
        let placement = self.window_placements.first_map.remove(window)?;
        let (key, _) = self.placement_key(window)?;
        if self.window_placements.owners.get(&key) != Some(window) {
            return None;
        }
        self.defer_secondary_restore(window, placement);
        if let Some(id) = self.window_ids.get(window) {
            self.workspaces.assign(*id, placement.workspace);
        }
        let location = (!self.window_is_constrained(window)).then(|| {
            if let Some((mut rect, area)) = target {
                rect.size = window.geometry().size;
                if self.can_restore_floating_position(window) {
                    return self.restore_floating_position(window, rect, area);
                }
                return rect.loc;
            }
            placement.floating_rect().loc
        });
        Some((
            location,
            placement.minimized && self.restores_window_layout(window),
        ))
    }

    pub(crate) fn has_initial_window_placement(&self, window: &Window) -> bool {
        self.window_placements.first_map.contains_key(window)
    }

    pub(crate) fn initial_window_placement_output(&self, window: &Window) -> Option<&Output> {
        let placement = self.window_placements.first_map.get(window)?;
        if window.toplevel()?.parent().is_some() {
            return None;
        }
        self.saved_placement_output(window, *placement)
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

    pub(crate) fn save_moved_window_placement(&mut self, window: &Window) {
        self.window_placements.cancel_secondary_restore(window);
        self.floating_position_offsets.remove(window);
        if let Some(layout) = self
            .window_layouts
            .get_mut(window)
            .filter(|layout| layout.before_output_fit.is_some() && layout.is_pending())
        {
            layout.save_on_commit = true;
        } else {
            self.save_window_placement(window);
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
            self.window_placements
                .store(key, identity, placement, &self.workspaces);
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
            self.window_placements
                .store(key, identity, placement, &self.workspaces);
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

    pub(crate) fn owns_window_placement(&self, window: &Window) -> bool {
        self.placement_key(window)
            .is_some_and(|(key, _)| self.window_placements.owners.get(&key) == Some(window))
    }

    pub(crate) fn save_presented_layout_checkpoint(
        &mut self,
        window: &Window,
        checkpoint: LayoutCheckpoint,
    ) {
        let mode = checkpoint.mode;
        let expected_tile = match mode.base {
            BaseLayout::Tiled(tile) => Some(tile),
            _ => None,
        };
        if mode.fullscreen == self.window_is_fullscreen(window)
            && (mode.base == BaseLayout::Maximized) == self.window_is_maximized(window)
            && (mode.fullscreen || self.window_tile(window) == expected_tile)
        {
            self.save_profile_geometry(window, checkpoint.floating, mode);
        }
    }

    pub(crate) fn save_committed_window_layout(&mut self, window: &Window, layout: &WindowLayout) {
        if let Some(checkpoint) = LayoutCheckpoint::for_layout(layout) {
            self.save_profile_geometry(window, checkpoint.floating, checkpoint.mode);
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
            || !(self.window_has_buffer(window)
                || (self.mapped_windows.contains(window)
                    && self.minimized_windows.contains_key(window)))
        {
            return;
        }
        self.window_placements.cancel_secondary_restore(window);
        let Some(rect) = floating.or_else(|| {
            self.space
                .element_location(window)
                .or_else(|| self.minimized_windows.get(window).copied())
                .map(|location| {
                    let mut rect = Rectangle::new(location, window.geometry().size);
                    if let Some(layout) = self.window_layouts.get(window) {
                        rect.size = layout.preferred_floating_size(rect);
                    }
                    rect
                })
        }) else {
            return;
        };
        let Some(workspace) = self.window_workspace(window) else {
            return;
        };
        let origin = self
            .floating_position_offsets
            .get(window)
            .and_then(|offset| self.window_work_area(window).map(|area| area.loc + *offset))
            .unwrap_or(rect.loc);
        let secondary_offset = self
            .window_output(window)
            .filter(|output| output.name() == SECONDARY_NAME)
            .and_then(|output| self.output_work_area(output))
            .map(|area| [origin.x - area.loc.x, origin.y - area.loc.y]);
        let placement = Placement {
            workspace,
            x: origin.x,
            y: origin.y,
            width: rect.size.w,
            height: rect.size.h,
            layout,
            minimized: self.minimized_windows.contains_key(window),
            secondary_offset,
        };
        self.window_placements
            .store(key, identity, placement, &self.workspaces);
    }

    pub(crate) fn remember_initial_profile_placement(&mut self, window: &Window) {
        let Some((key, identity)) = self.placement_key(window) else {
            return;
        };
        let fresh_document =
            matches!(key, Key::Document(_)) && !self.restores_window_layout(window);
        let tracks_initial = matches!(key, Key::Document(_))
            || matches!((&key, &identity), (Key::Slot(_, _), Some(_)));
        // Preserve the unclamped stored rectangle when reopening on a smaller output.
        if tracks_initial
            && (fresh_document
                || self
                    .window_placements
                    .document
                    .get(key, identity.as_deref())
                    .is_none())
        {
            self.save_window_placement(window);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn closing_a_workspace_moves_saved_windows_without_changing_their_layout() {
        let original = Placement {
            workspace: 2,
            x: 740,
            y: 28,
            width: 420,
            height: 240,
            layout: SavedLayout {
                base: BaseLayout::MaximizedHorizontal,
                fullscreen: true,
            },
            minimized: true,
            secondary_offset: Some([100, 28]),
        };
        let migrated = Placement {
            workspace: 1,
            ..original
        };
        let unaffected = Placement {
            workspace: 3,
            ..original
        };
        let saved = [
            (Key::Primary(App::Settings), None),
            (Key::Slot(SlottedApp::Files, 2), Some("files")),
            (Key::Slot(SlottedApp::Notes, 2), Some("notes")),
            (Key::Document([b'a'; 64]), None),
        ];
        let mut placements = WindowPlacements::default();
        let workspaces = Workspaces::default();
        for (key, identity) in saved {
            placements.store(key, identity.map(str::to_owned), original, &workspaces);
        }
        let other = Key::Primary(App::Notes);
        placements.store(other, None, unaffected, &workspaces);
        let revision = placements.revision;

        placements.migrate_workspace(2, 1, None);
        for (key, identity) in saved {
            assert!(placements.document.get(key, identity) == Some(migrated));
        }
        assert!(placements.document.get(other, None) == Some(unaffected));
        assert_eq!(placements.revision, revision + 1);
        placements.migrate_workspace(2, 1, None);
        assert_eq!(placements.revision, revision + 1);
    }

    #[test]
    fn a_rollback_edit_of_the_fallback_does_not_revive_an_old_x11_axis() {
        let mut document = Document::default();
        let key = Key::Document([b'a'; 64]);
        let partial = Placement {
            workspace: 1,
            x: 90,
            y: 140,
            width: 420,
            height: 230,
            layout: SavedLayout {
                base: BaseLayout::MaximizedHorizontal,
                fullscreen: true,
            },
            minimized: false,
            secondary_offset: None,
        };
        let sidecar = [DocumentPlacement {
            fingerprint: "a".repeat(64),
            placement: partial,
        }];
        let fallback = partial.without_single_axis();
        assert!(fallback.layout.base == BaseLayout::Floating && fallback.layout.fullscreen);
        document.set(key, None, fallback);
        document.overlay_x11_axes(&sidecar);
        assert!(document.get(key, None) == Some(partial));

        let moved_by_old_version = Placement { x: 200, ..fallback };
        document.set(key, None, moved_by_old_version);
        document.overlay_x11_axes(&sidecar);
        assert!(document.get(key, None) == Some(moved_by_old_version));
    }

    #[test]
    fn secondary_offsets_only_extend_matching_legacy_placements() {
        let placement = Placement {
            workspace: 1,
            x: 740,
            y: 28,
            width: 420,
            height: 240,
            layout: SavedLayout::default(),
            minimized: false,
            secondary_offset: Some([100, 28]),
        };
        let primary = Key::Primary(App::Notes);
        let slot = Key::Slot(SlottedApp::Files, 2);
        let document = Key::Document([b'a'; 64]);
        let partial = Placement {
            layout: SavedLayout {
                base: BaseLayout::MaximizedHorizontal,
                fullscreen: false,
            },
            ..placement
        };
        let mut saved = Document::default();
        saved.set(primary, None, placement);
        saved.set(slot, Some("original".into()), placement);
        saved.set(document, None, partial);

        let mut legacy = saved.clone();
        assert!(legacy.take_secondary_positions());
        assert!(!serde_json::to_string(&legacy)
            .unwrap()
            .contains("secondary_offset"));
        legacy.set(
            slot,
            Some("replacement".into()),
            Placement {
                secondary_offset: None,
                ..placement
            },
        );
        let mut actual = legacy.clone();
        actual.overlay_secondary_positions(&saved);
        assert!(actual.get(primary, None) == Some(placement));
        assert!(actual.get(document, None) == Some(partial));
        assert!(actual
            .get(slot, Some("replacement"))
            .unwrap()
            .secondary_offset
            .is_none());

        legacy.set(
            primary,
            None,
            Placement {
                x: 30,
                secondary_offset: None,
                ..placement
            },
        );
        legacy.set(
            document,
            None,
            Placement {
                secondary_offset: None,
                ..partial.without_single_axis()
            },
        );
        legacy.overlay_secondary_positions(&saved);
        assert!(legacy
            .get(primary, None)
            .unwrap()
            .secondary_offset
            .is_none());
        assert!(legacy
            .get(document, None)
            .unwrap()
            .secondary_offset
            .is_none());
    }

    #[test]
    fn document_placements_keep_recent_keys_and_preserve_builtin_geometry() {
        let placement = Placement {
            workspace: 1,
            x: 3,
            y: 4,
            width: 300,
            height: 220,
            layout: SavedLayout::default(),
            minimized: false,
            secondary_offset: None,
        };
        let mut document = Document::default();
        let primary = Key::Primary(App::Files);
        document.set(primary, None, placement);
        let keys: Vec<_> = (0..=MAX_DOCUMENT_WINDOWS)
            .map(|index| Key::Document(format!("{index:064x}").as_bytes().try_into().unwrap()))
            .collect();
        for &key in &keys[..MAX_DOCUMENT_WINDOWS] {
            document.set(key, None, placement);
        }
        let updated = Placement {
            workspace: 2,
            ..placement
        };
        document.set(keys[0], None, updated);
        document.set(keys[MAX_DOCUMENT_WINDOWS], None, placement);
        assert_eq!(document.version, 1);
        document.version = LEGACY_COMBINED_VERSION;
        let bytes = serde_json::to_vec(&document).unwrap();
        assert!(bytes.len() < MAX_PLACEMENT_BYTES);
        let mut reloaded: Document = serde_json::from_slice(&bytes).unwrap();
        assert!(reloaded.valid());
        assert_eq!(reloaded.version, LEGACY_COMBINED_VERSION);
        assert!(reloaded.get(primary, None) == Some(placement));
        assert!(reloaded.get(keys[0], None) == Some(updated));
        assert!(reloaded.get(keys[1], None).is_none());
        reloaded.document_windows[1] = reloaded.document_windows[0].clone();
        assert!(!reloaded.valid());
    }
}
