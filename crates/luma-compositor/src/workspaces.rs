//! Session-wide desktops for the current single-output backend. Window identity,
//! buffers and geometry survive switching; rendering and seat focus are separate.
use crate::Luma;
use crate::{
    profile_storage::{self, SaveBarrier, Writer},
    workspace_storage::{valid_name, DesktopNames, Layout},
};
use serde_json::{json, Value};
use smithay::desktop::Window;
use std::{
    collections::{BTreeMap, HashMap},
    path::PathBuf,
};

pub const MAX_WORKSPACES: usize = 16;

enum Storage {
    Disabled,
    Unavailable,
    Active(Writer<Layout>),
}

struct NamesWrite {
    document: DesktopNames,
    topology: Option<SaveBarrier<Layout>>,
}

pub struct Workspaces {
    pub active: u64,
    pub revision: u64,
    pub desktop_shown: bool,
    ids: Vec<u64>,
    next: u64,
    created_revisions: HashMap<u64, u64>,
    members: HashMap<u64, u64>,
    focused: HashMap<u64, u64>,
    // First-map active instance and desktop, awaiting the new window identity.
    pending_owner: HashMap<u64, Option<(u64, u64)>>,
    resolved_owner: HashMap<u64, u64>,
    storage: Storage,
    topology_id_revision: Option<u64>,
    names: BTreeMap<u64, String>,
    names_writer: Option<Writer<NamesWrite>>,
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum WorkspaceOperation {
    Create,
    Switch(u64),
    Close(u64),
    Rename {
        workspace: u64,
        name: String,
    },
    Move {
        window: u64,
        workspace: u64,
    },
    ShowDesktop(bool),
    ShowOverview {
        scope: crate::overview::Scope,
        window: Option<u64>,
        overview_revision: u64,
    },
}
impl Default for Workspaces {
    fn default() -> Self {
        Self {
            active: 1,
            revision: 1,
            desktop_shown: false,
            ids: vec![1],
            next: 2,
            created_revisions: HashMap::new(),
            members: HashMap::new(),
            focused: HashMap::new(),
            pending_owner: HashMap::new(),
            resolved_owner: HashMap::new(),
            storage: Storage::Disabled,
            topology_id_revision: None,
            names: BTreeMap::new(),
            names_writer: None,
        }
    }
}
impl Workspaces {
    pub(crate) fn restore(&mut self, path: PathBuf) {
        match Layout::load(&path) {
            Ok(Some(layout)) => {
                self.ids = layout.ids;
                self.active = layout.active;
                self.next = layout.next;
            }
            Ok(None) => {}
            Err(error) => {
                tracing::warn!(%error, "Could not restore workspace layout; leaving the profile file untouched");
                self.storage = Storage::Unavailable;
                return;
            }
        }
        let names_path = path.with_file_name("workspace-names.json");
        self.storage = match Writer::start_retrying(path) {
            Ok(writer) => Storage::Active(writer),
            Err(error) => {
                tracing::warn!(%error, "Could not start workspace storage");
                Storage::Unavailable
            }
        };
        if matches!(self.storage, Storage::Active(_)) {
            self.restore_names(names_path);
        }
    }

    fn restore_names(&mut self, path: PathBuf) {
        match DesktopNames::load(&path) {
            Ok(Some(document)) => {
                self.names = document
                    .names
                    .into_iter()
                    .filter(|(id, _)| self.contains(*id))
                    .collect();
            }
            Ok(None) => {}
            Err(error) => {
                tracing::warn!(%error, "Could not restore desktop names; leaving the profile file untouched");
                return;
            }
        }
        match Writer::start_retrying_with(path, |write: &NamesWrite, path| {
            if let Some(topology) = &write.topology {
                topology.wait()?;
            }
            profile_storage::save(&write.document, path)
        }) {
            Ok(writer) => self.names_writer = Some(writer),
            Err(error) => tracing::warn!(%error, "Could not start desktop name storage"),
        }
    }

    fn save_names(&self) {
        if let (Storage::Active(layout), Some(writer)) = (&self.storage, &self.names_writer) {
            writer.submit(
                self.revision,
                NamesWrite {
                    document: DesktopNames::new(self.names.clone()),
                    // A new ID must be durable before its name can be restored.
                    // A closed ID must be durable before its name is removed.
                    topology: self
                        .topology_id_revision
                        .map(|revision| layout.barrier(revision)),
                },
            );
        }
    }

    pub(crate) fn rename(&mut self, id: u64, name: &str) -> bool {
        if !self.contains(id) || self.revision == u64::MAX || !valid_name(name) {
            return false;
        }
        let name = name.trim();
        if self.names.get(&id).map_or("", String::as_str) == name {
            return true;
        }
        if name.is_empty() {
            self.names.remove(&id);
        } else {
            self.names.insert(id, name.to_owned());
        }
        self.bump();
        self.save_names();
        true
    }

    fn layout_changed(&mut self) {
        self.bump();
        if let Storage::Active(writer) = &self.storage {
            writer.submit(
                self.revision,
                Layout::new(&self.ids, self.active, self.next),
            );
        }
    }

    fn bump(&mut self) {
        self.revision = self.revision.saturating_add(1);
    }
    pub(crate) fn set_desktop_shown(&mut self, shown: bool) -> bool {
        if self.desktop_shown == shown {
            return true;
        }
        if self.revision == u64::MAX {
            return false;
        }
        self.desktop_shown = shown;
        self.bump();
        true
    }
    pub fn contains(&self, id: u64) -> bool {
        self.ids.contains(&id)
    }
    pub(crate) fn closed_workspace_destination(&self, id: u64) -> Option<u64> {
        if id == 0 || id >= self.next || self.contains(id) {
            return None;
        }
        // Closing prefers the preceding desktop. Creation only appends newer
        // IDs, so repeated closures leave the largest surviving predecessor,
        // or the first desktop if the predecessor chain was removed entirely.
        Some(
            self.ids
                .iter()
                .rev()
                .copied()
                .find(|candidate| *candidate < id)
                .unwrap_or(self.ids[0]),
        )
    }
    fn layout_barrier(&self) -> Option<SaveBarrier<Layout>> {
        match &self.storage {
            Storage::Active(writer) => Some(writer.barrier(self.revision)),
            _ => None,
        }
    }
    pub(crate) fn creation_barrier(
        &self,
        workspaces: impl Iterator<Item = u64>,
    ) -> Option<SaveBarrier<Layout>> {
        let Storage::Active(writer) = &self.storage else {
            return None;
        };
        // Only IDs created during this session need a storage checkpoint.
        let revision = workspaces
            .filter_map(|id| self.created_revisions.get(&id).copied())
            .max()?;
        Some(writer.barrier(revision))
    }
    pub(crate) fn ids(&self) -> &[u64] {
        &self.ids
    }
    pub(crate) fn can_close(&self) -> bool {
        self.ids.len() > 1 && self.revision != u64::MAX
    }
    pub fn window(&self, id: u64) -> Option<u64> {
        self.members.get(&id).copied()
    }
    pub fn assign(&mut self, window: u64, workspace: u64) {
        if self.contains(workspace) && self.window(window) != Some(workspace) {
            self.members.insert(window, workspace);
            self.bump();
            self.focused.retain(|_, w| *w != window);
        }
    }
    pub fn forget(&mut self, window: u64) {
        self.pending_owner.remove(&window);
        self.resolved_owner.remove(&window);
        if self.members.remove(&window).is_some() {
            self.bump();
        }
        self.focused.retain(|_, w| *w != window);
    }
    pub fn focus(&mut self, window: u64) {
        if self.window(window) == Some(self.active) {
            self.focused.insert(self.active, window);
        }
    }
    pub fn neighbor(&self, reverse: bool) -> u64 {
        let at = self.ids.iter().position(|id| *id == self.active).unwrap();
        self.ids[(at + if reverse { self.ids.len() - 1 } else { 1 }) % self.ids.len()]
    }
    pub(crate) fn check(
        &self,
        revision: u64,
        operation: &WorkspaceOperation,
    ) -> Result<(), &'static str> {
        if revision != self.revision || self.revision == u64::MAX {
            return Err("workspace_changed");
        }
        match operation {
            WorkspaceOperation::Create if !self.can_create() => Err("workspace_capacity"),
            WorkspaceOperation::Switch(id) | WorkspaceOperation::Close(id)
                if !self.contains(*id) =>
            {
                Err("workspace_unavailable")
            }
            WorkspaceOperation::Close(_) if self.ids.len() <= 1 => Err("last_workspace"),
            WorkspaceOperation::Rename { workspace, .. } if !self.contains(*workspace) => {
                Err("workspace_unavailable")
            }
            WorkspaceOperation::Move { window, workspace }
                if !self.contains(*workspace) || self.window(*window).is_none() =>
            {
                Err("workspace_target_unavailable")
            }
            _ => Ok(()),
        }
    }
    pub(crate) fn can_create(&self) -> bool {
        self.ids.len() < MAX_WORKSPACES && self.next < u64::MAX && self.revision < u64::MAX
    }

    pub fn create(&mut self) -> Option<u64> {
        self.create_workspace(true)
    }

    pub(crate) fn create_in_background(&mut self) -> Option<u64> {
        self.create_workspace(false)
    }

    fn create_workspace(&mut self, activate: bool) -> Option<u64> {
        if !self.can_create() {
            return None;
        }
        let id = self.next;
        self.next += 1;
        self.ids.push(id);
        if activate {
            self.active = id;
            self.desktop_shown = false;
        }
        self.layout_changed();
        self.topology_id_revision = Some(self.revision);
        self.created_revisions.insert(id, self.revision);
        Some(id)
    }
    pub fn select(&mut self, id: u64) -> bool {
        if !self.contains(id) || self.revision == u64::MAX {
            return false;
        }
        if self.active != id {
            self.active = id;
            self.desktop_shown = false;
            self.layout_changed();
        }
        true
    }
    pub fn close(&mut self, id: u64) -> Option<u64> {
        let index = self.ids.iter().position(|x| *x == id)?;
        if !self.can_close() {
            return None;
        }
        let successor = self.ids[if index == 0 { 1 } else { index - 1 }];
        self.ids.remove(index);
        self.created_revisions.remove(&id);
        for desktop in self.members.values_mut() {
            if *desktop == id {
                *desktop = successor;
            }
        }
        self.focused.remove(&id);
        for (_, desktop) in self.pending_owner.values_mut().flatten() {
            if *desktop == id {
                *desktop = successor;
            }
        }
        if self.active == id {
            self.active = successor;
            self.desktop_shown = false;
        }
        self.layout_changed();
        self.topology_id_revision = Some(self.revision);
        if self.names.remove(&id).is_some() {
            self.save_names();
        }
        Some(successor)
    }
    pub fn model(&self, multiple_outputs: bool) -> Value {
        let storage = match &self.storage {
            Storage::Disabled => json!({"status":"disabled"}),
            Storage::Unavailable => json!({"status":"unavailable"}),
            Storage::Active(writer) => writer.model(),
        };
        let name_storage = match &self.names_writer {
            Some(writer) => writer.model(),
            None if matches!(self.storage, Storage::Disabled) => json!({"status":"disabled"}),
            None => json!({"status":"unavailable"}),
        };
        let policy = if multiple_outputs {
            "global-across-outputs"
        } else {
            "single-output-global"
        };
        json!({"policy":policy, "active":self.active.to_string(), "desktop_shown":self.desktop_shown,
            "revision":self.revision.to_string(), "limit":MAX_WORKSPACES, "storage":storage, "name_storage":name_storage,
            "last_window":self.focused.get(&self.active).map(u64::to_string),
            "entries":self.ids.iter().map(|id|json!({"id":id.to_string(),
                "name":self.names.get(id).cloned().unwrap_or_else(|| format!("Desktop {id}")),
                "custom_name":self.names.get(id),
                "active":*id==self.active})).collect::<Vec<_>>()})
    }
}

impl Luma {
    pub(crate) fn show_desktop(&mut self, shown: bool) -> bool {
        if self.workspaces.desktop_shown == shown {
            return true;
        }
        let outgoing = shown.then(|| self.desktop_travel());
        if !self.workspaces.set_desktop_shown(shown) {
            return false;
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus();
        let travel = outgoing.unwrap_or_else(|| self.desktop_travel());
        self.begin_desktop_slide(travel);
        true
    }

    pub(crate) fn create_workspace(&mut self) -> bool {
        if self.workspaces.create().is_none() {
            return false;
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus();
        true
    }

    pub(crate) fn window_workspace(&self, window: &Window) -> Option<u64> {
        self.window_ids
            .get(window)
            .and_then(|id| self.workspaces.window(*id))
    }
    pub(crate) fn on_current_workspace(&self, window: &Window) -> bool {
        self.is_shell(window)
            || self
                .window_workspace(window)
                .is_none_or(|id| id == self.workspaces.active)
    }
    pub(crate) fn window_on_desktop_scene(&self, window: &Window) -> bool {
        self.on_current_workspace(window)
            && self.grouped_work_contains(window)
            && (!self.workspaces.desktop_shown
                || self.is_trusted_portal_window(window)
                || (self.is_shell(window)
                    && (!self.is_content_dialog(window) || self.content_dialog_on_desktop(window))))
    }
    fn active_client_workspace(&self, window: &Window) -> Option<u64> {
        self.active_window
            .as_ref()
            .filter(|active| {
                self.on_current_workspace(active)
                    && self.window_group_root(active) != self.window_group_root(window)
                    && self.launch_same_client(active, window)
            })
            .and_then(|active| self.window_workspace(active))
    }
    pub(crate) fn assign_window_workspace(&mut self, window: &Window, parent: Option<&Window>) {
        if self.is_shell(window) {
            return;
        }
        let Some(id) = self.window_ids.get(window).copied() else {
            return;
        };
        if let Some(instance) = self.workspace_owner_instance(window) {
            self.remember_workspace_owner(window, instance);
        }
        // A new independent root of the currently active client follows that
        // client's desktop. A dormant accepted launch still uses its retained
        // instance home; existing window membership always takes precedence.
        let active_client_workspace = self.active_client_workspace(window);
        if parent.is_none()
            && self.workspaces.window(id).is_none()
            && active_client_workspace.is_none()
            && self.launch_window_instance(window).is_none()
        {
            let original_active = self.active_window.as_ref().and_then(|active| {
                if !self.on_current_workspace(active)
                    || self.window_group_root(active) == self.window_group_root(window)
                {
                    return None;
                }
                self.launch_window_instance(active)
                    .zip(self.window_workspace(active))
            });
            self.workspaces.pending_owner.insert(id, original_active);
        }
        let destination = parent
            .and_then(|parent| self.window_workspace(parent))
            .or_else(|| self.workspaces.window(id))
            .or(active_client_workspace)
            .or_else(|| self.launch_workspace(window))
            .unwrap_or(self.workspaces.active);
        let group = self.window_group(window);
        if group.is_empty() {
            self.workspaces.assign(id, destination);
        }
        for member in group {
            if let Some(member) = self.window_ids.get(&member).copied() {
                self.workspaces.assign(member, destination);
            }
        }
    }
    pub(crate) fn claim_window_workspace(&mut self, window: &Window) {
        for member in self.window_group(window) {
            if let Some(id) = self.window_ids.get(&member) {
                self.workspaces.pending_owner.remove(id);
            }
        }
    }
    pub(crate) fn workspace_owner_instance(&self, window: &Window) -> Option<u64> {
        self.window_ids
            .get(window)
            .and_then(|id| self.workspaces.resolved_owner.get(id))
            .copied()
            .or_else(|| self.native_placement_instance(window))
            .or_else(|| self.launch_window_instance(window))
    }
    pub(crate) fn remember_workspace_owner(&mut self, window: &Window, instance: u64) -> bool {
        if self
            .workspace_owner_instance(window)
            .is_some_and(|old| old != instance)
            || (self.launch_owns_connection(instance)
                && !self.remember_native_placement(window, instance))
        {
            return false;
        }
        if let Some(id) = self.window_ids.get(window).copied() {
            self.workspaces.resolved_owner.insert(id, instance);
        }
        true
    }
    /// Resolve only placement from an independently proven owner and the held
    /// process ledger. This does not publish metadata or grant focus authority.
    pub(crate) fn resolve_owner_workspace(
        &mut self,
        window: &Window,
        instance: u64,
        home: Option<u64>,
    ) {
        let Some(id) = self.window_ids.get(window).copied() else {
            return;
        };
        if !self.remember_workspace_owner(window, instance) {
            return;
        }
        let parent = self
            .window_store
            .parent(window)
            .and_then(|parent| self.window_workspace(parent));
        let original = self.workspaces.pending_owner.remove(&id);
        let destination = parent.or_else(|| {
            original.map(|active| {
                active
                    .filter(|(original_instance, desktop)| {
                        *original_instance == instance && self.workspaces.contains(*desktop)
                    })
                    .map(|(_, desktop)| desktop)
                    .or(home)
                    .or_else(|| self.workspaces.window(id))
                    .unwrap_or(self.workspaces.active)
            })
        });
        if let Some(desktop) = destination {
            self.workspaces.assign(id, desktop);
        }
        self.workspaces.resolved_owner.insert(id, instance);
        // Descendants with proven parents inherit this exact scene; their own
        // owner still has to pass the presentation check independently.
        for member in self.window_group(window) {
            if let Some(member_id) = self.window_ids.get(&member).copied() {
                if let Some(desktop) = self.workspaces.window(id) {
                    self.workspaces.assign(member_id, desktop);
                }
            }
        }
        self.needs_redraw = true;
    }
    pub(crate) fn bind_launch_workspace(&mut self, window: &Window) {
        let root = self.window_group_root(window);
        let Some(id) = self.window_ids.get(&root).copied() else {
            return;
        };
        let Some(original_active) = self.workspaces.pending_owner.remove(&id) else {
            return;
        };
        // Identity arrives asynchronously. A later focus change cannot retarget
        // the first-map scene; only the verified original active instance may
        // select its captured desktop. Explicit user placement removed pending.
        let Some(desktop) = original_active
            .filter(|(instance, desktop)| {
                self.launch_window_instance(window) == Some(*instance)
                    && self.workspaces.contains(*desktop)
            })
            .map(|(_, desktop)| desktop)
            .or_else(|| self.launch_workspace(window))
        else {
            return;
        };
        let group = self.window_group(&root);
        let had_focus = self
            .active_window
            .as_ref()
            .is_some_and(|active| group.contains(active));
        for member in group {
            if let Some(id) = self.window_ids.get(&member).copied() {
                self.workspaces.assign(id, desktop);
            }
        }
        if had_focus && !self.on_current_workspace(window) {
            self.workspace_scene_boundary();
            self.restore_workspace_focus();
        }
        self.needs_redraw = true;
    }
    pub(crate) fn workspace_scene_boundary(&mut self) {
        self.cancel_overview();
        self.grouped_work.reset_rail_scroll();
        self.workspace_input_boundary();
    }
    pub(crate) fn workspace_input_boundary(&mut self) {
        self.cancel_wallpaper_click();
        self.cancel_hot_corner_dwell();
        self.reset_fullscreen_dock_reveal();
        self.update_menu_bar_reveal(None);
        self.screen_keyboard.cancel_pointer();
        self.cancel_work_rail_keyboard();
        self.grouped_work.cancel_press();
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
        self.cancel_touch_sequence();
        self.cancel_pending_activation();
        self.cancel_switcher_input();
        self.cancel_dock_keyboard();
        self.shell_popup_focus = None;
        self.remote_return_target = None;
        self.shell_input.revoke();
        self.system_keys.claim_workspace_boundary();
        let windows: Vec<_> = self.space.elements().cloned().collect();
        for window in windows {
            self.cancel_window_interactions(&window);
        }
        self.drain_dock_keyboard_seat(self.start_time.elapsed().as_millis() as u32);
        self.needs_redraw = true;
    }
    pub(crate) fn restore_workspace_focus(&mut self) {
        self.restore_workspace_focus_preferring(None);
    }
    fn restore_workspace_focus_preferring(&mut self, preferred: Option<u64>) {
        let remembered = self
            .workspaces
            .focused
            .get(&self.workspaces.active)
            .copied();
        let saved = preferred.into_iter().chain(remembered).find_map(|id| {
            self.window_ids
                .iter()
                .find(|(window, n)| **n == id && self.popup_return_target_valid(window))
                .map(|(w, _)| w.clone())
        });
        self.focus_next_window(saved);
        self.refresh_modal_pointer();
        self.layout_shell();
    }
    // The activation caller gives focus to the target after the scene change.
    // A regular workspace switch instead restores that workspace's last focus.
    pub(crate) fn enter_window_workspace(&mut self, window: &Window) -> bool {
        if self.on_current_workspace(window) {
            return true;
        }
        if !self
            .window_workspace(window)
            .is_some_and(|id| self.workspaces.select(id))
        {
            return false;
        }
        self.workspace_scene_boundary();
        true
    }
    pub(crate) fn select_workspace(&mut self, id: u64) -> bool {
        if id == self.workspaces.active {
            return self.workspaces.contains(id);
        }
        if !self.workspaces.select(id) {
            return false;
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus();
        true
    }
    pub(crate) fn move_window_workspace(&mut self, window: &Window, id: u64) -> bool {
        if !self.relocate_window_group(window, id) {
            return false;
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus();
        true
    }
    pub(crate) fn can_relocate_window_group(&self, window: &Window) -> bool {
        !self.is_shell(window)
            && self.mapped_windows.contains(window)
            && !window
                .x11_surface()
                .is_some_and(|w| w.is_override_redirect())
    }

    pub(crate) fn relocate_window_group(&mut self, window: &Window, id: u64) -> bool {
        if !self.workspaces.contains(id) || !self.can_relocate_window_group(window) {
            return false;
        }
        self.claim_window_workspace(window);
        let group = self.window_group(window);
        for member in &group {
            if let Some(window_id) = self.window_ids.get(member).copied() {
                self.workspaces.assign(window_id, id);
            }
        }
        self.save_window_workspace(&self.window_group_root(window));
        true
    }
    pub(crate) fn close_workspace(&mut self, id: u64) -> bool {
        // The menu borrows keyboard focus. Keep the active desktop's last
        // focused window when that desktop is merged into its neighbor.
        let focused = if self.workspaces.active == id && !self.workspaces.desktop_shown {
            self.workspaces.focused.get(&id).copied()
        } else {
            None
        };
        if !self.retire_workspace(id) {
            return false;
        }
        self.workspace_scene_boundary();
        self.restore_workspace_focus_preferring(focused);
        true
    }
    pub(crate) fn retire_workspace(&mut self, id: u64) -> bool {
        let Some(successor) = self.workspaces.close(id) else {
            return false;
        };
        self.window_placements
            .migrate_workspace(id, successor, self.workspaces.layout_barrier());
        self.retarget_launch_workspace(id, successor);
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn desktop_names_follow_ids_and_can_be_reset() {
        let mut workspaces = Workspaces::default();
        let second = workspaces.create().unwrap();
        assert!(workspaces.rename(second, "  研究 🗂  "));
        let value = workspaces.model(false);
        assert_eq!(value["entries"][1]["name"], "研究 🗂");
        assert_eq!(value["active"], "2");
        assert!(!workspaces.rename(second, "bad\nname"));
        assert!(!workspaces.rename(second, &"🗂".repeat(65)));
        assert!(workspaces.rename(second, ""));
        assert_eq!(workspaces.model(false)["entries"][1]["name"], "Desktop 2");
        assert!(workspaces.rename(second, "Review"));
        assert_eq!(workspaces.close(second), Some(1));
        assert!(!workspaces.rename(second, "Closed"));
        assert!(workspaces.names.is_empty());
        assert_eq!(workspaces.create(), Some(3));
        assert_eq!(workspaces.model(false)["entries"][1]["name"], "Desktop 3");
    }

    #[test]
    fn show_desktop_stays_with_the_current_scene_and_keeps_saved_focus() {
        let mut workspaces = Workspaces::default();
        let second = workspaces.create().unwrap();
        workspaces.assign(10, second);
        workspaces.focus(10);
        let revision = workspaces.revision;
        assert!(workspaces.set_desktop_shown(true));
        assert!(workspaces.desktop_shown);
        assert_eq!(workspaces.revision, revision + 1);
        assert_eq!(workspaces.focused.get(&second), Some(&10));
        assert_eq!(workspaces.window(10), Some(second));
        assert_eq!(
            workspaces.check(revision, &WorkspaceOperation::ShowDesktop(false)),
            Err("workspace_changed")
        );
        assert!(workspaces.set_desktop_shown(true));
        assert_eq!(workspaces.revision, revision + 1);
        assert!(workspaces.select(1));
        assert!(!workspaces.desktop_shown);
        assert_eq!(workspaces.focused.get(&second), Some(&10));
    }
    #[test]
    fn closing_moves_members_without_reusing_desktop_ids() {
        let mut spaces = Workspaces::default();
        let two = spaces.create().unwrap();
        let three = spaces.create().unwrap();
        spaces.assign(10, two);
        spaces.assign(11, two);
        spaces.select(two);
        spaces.focus(10);
        assert_eq!(spaces.close(two), Some(1));
        assert_eq!(spaces.active, 1);
        assert_eq!(spaces.window(10), Some(1));
        assert_eq!(spaces.window(11), Some(1));
        assert_eq!(spaces.create(), Some(4));
        assert!(spaces.contains(three));
        assert!(!spaces.contains(two));
        assert_eq!(spaces.close(two), None);
    }
    #[test]
    fn an_issued_desktop_resolves_through_successive_closures() {
        let mut spaces = Workspaces::default();
        let two = spaces.create().unwrap();
        let three = spaces.create().unwrap();
        assert_eq!(spaces.close(two), Some(1));
        assert_eq!(spaces.closed_workspace_destination(two), Some(1));
        assert_eq!(spaces.close(1), Some(three));
        let four = spaces.create().unwrap();
        assert_eq!(spaces.active, four);
        assert_eq!(spaces.closed_workspace_destination(two), Some(three));
        assert_eq!(spaces.closed_workspace_destination(1), Some(three));
        for id in [0, three, four, four + 1] {
            assert_eq!(spaces.closed_workspace_destination(id), None);
        }
    }
    #[test]
    fn active_membership_bounds_focus_and_capacity() {
        let mut spaces = Workspaces::default();
        spaces.assign(10, 1);
        spaces.focus(10);
        let other = spaces.create().unwrap();
        assert_eq!(spaces.active, other);
        spaces.assign(10, other);
        assert!(!spaces.focused.contains_key(&1));
        spaces.select(1);
        spaces.focus(10);
        assert!(spaces.focused.is_empty());
        spaces.select(other);
        spaces.focus(10);
        spaces.forget(10);
        assert!(spaces.focused.is_empty());
        while spaces.create().is_some() {}
        assert_eq!(spaces.ids.len(), MAX_WORKSPACES);
        spaces.revision = u64::MAX;
        assert!(!spaces.select(1));
        assert_eq!(spaces.close(other), None);
        assert_eq!(Workspaces::default().close(1), None);
    }
}
