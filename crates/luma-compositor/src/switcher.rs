//! Fixed-order previews; only confirmation goes through the normal activation path.
use std::collections::{HashMap, HashSet};

use serde::Serialize;
use serde_json::Value;

use crate::{applications::Application, ime_gate::KeyEvent, shell_actions::ActionState, Luma};

const MAX_ENTRIES: usize = 64;
const MAX_NAME_CHARS: usize = 256;

fn bounded_name(name: &str) -> &str {
    let end = name
        .char_indices()
        .nth(MAX_NAME_CHARS)
        .map_or(name.len(), |(index, _)| index);
    &name[..end]
}

fn window_name<'a>(window: &'a Value, app: &'a Application) -> &'a str {
    bounded_name(
        window["title"]
            .as_str()
            .filter(|title| !title.is_empty())
            .unwrap_or(&app.name),
    )
}

fn attached_modal_parent(window: &Value, app: &Application) -> Option<u64> {
    window["parent"]
        .as_u64()
        .filter(|parent| window["modal_hint"] == true && app.mapped_window_ids.contains(parent))
}

#[derive(Clone, Serialize)]
pub struct Entry {
    pub id: u64,
    pub application: u64,
    pub window: u64,
    pub name: String,
    pub minimized: bool,
}

#[derive(Default, Serialize)]
pub struct Switcher {
    pub active: bool,
    pub generation: u64,
    pub selection_revision: u64,
    pub mode: &'static str,
    pub keyboard: bool,
    pub selected: Option<u64>,
    pub entries: Vec<Entry>,
    pub truncated: bool,
    #[serde(skip)]
    pub(super) shortcut_prefix: Option<KeyEvent>,
    #[serde(skip)]
    pub(crate) pending_copy: Option<Box<crate::clipboard_copy::CopySwitch>>,
    #[serde(skip)]
    preview_output: Option<smithay::output::Output>,
}

impl Switcher {
    pub fn selected_entry(&self) -> Option<&Entry> {
        self.entries
            .iter()
            .find(|entry| Some(entry.id) == self.selected)
    }

    fn advance_selection_revision(&mut self) {
        self.selection_revision = self.selection_revision.saturating_add(1);
    }

    fn select(&mut self, id: u64) {
        if self.selected != Some(id) {
            self.selected = Some(id);
            self.advance_selection_revision();
        }
    }

    pub fn withdraw_window(&mut self, id: u64) {
        // The same role can remap before another preview snapshot is built.
        if self.active
            && self
                .selected_entry()
                .is_some_and(|entry| entry.window == id)
        {
            self.advance_selection_revision();
        }
    }

    fn cycle(&mut self, reverse: bool) {
        if self.entries.is_empty() {
            return;
        }
        let index = self
            .entries
            .iter()
            .position(|entry| Some(entry.id) == self.selected)
            .unwrap_or(0);
        let offset = if reverse { self.entries.len() - 1 } else { 1 };
        self.select(self.entries[(index + offset) % self.entries.len()].id);
    }
}

impl Luma {
    pub(crate) fn switcher_pointer_ready(&self) -> bool {
        self.pressed_pointer_buttons.is_empty()
            && self.seat.get_pointer().is_none_or(|pointer| {
                !pointer.is_grabbed()
                    || self
                        .popup_grab
                        .as_ref()
                        .is_some_and(|grab| pointer.has_grab(grab.serial()))
            })
    }

    pub fn cancel_switcher(&mut self) {
        if self.switcher.active {
            self.switcher.active = false;
            self.switcher.selected = None;
            self.switcher.entries.clear();
            self.switcher.preview_output = None;
            self.switcher.shortcut_prefix = None;
            self.switcher.pending_copy = None;
            self.needs_redraw = true;
        }
    }

    // Keep the preview on the initiating display throughout the round,
    // even when cycling over windows on another display.
    pub(crate) fn switcher_output(&self) -> Option<&smithay::output::Output> {
        self.switcher
            .preview_output
            .as_ref()
            .filter(|output| self.space.output_geometry(output).is_some())
            .or_else(|| self.space.outputs().next())
    }

    pub fn start_switcher(&mut self, mode: &str, reverse: bool, keyboard: bool) -> bool {
        if !self.remote_input.allows_input()
            || !matches!(mode, "applications" | "windows")
            || self.shell_pid.is_none()
            || self.switcher.generation == u64::MAX
            || !self.switcher_pointer_ready()
        {
            return false;
        }
        if self.switcher.active || self.overview.scene.is_some() {
            return false;
        }
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
        }
        self.release_popup_grab();
        // Refresh identity and liveness before fixing this round's candidates.
        let model = self.control_model();
        let windows = model["windows"].as_array().unwrap();
        let recent = self.applications.recent_windows();
        let mut applications: Vec<_> = self
            .applications
            .model
            .iter()
            .filter(|app| !app.root_window_ids.is_empty())
            .collect();
        applications.sort_by_key(|app| {
            (
                recent
                    .iter()
                    .position(|id| app.mapped_window_ids.contains(id))
                    .unwrap_or(usize::MAX),
                app.id,
            )
        });
        let mut entries = Vec::new();
        if mode == "applications" {
            for app in applications {
                if let Some(window) = self.applications.activation_target(app.id) {
                    entries.push(Entry {
                        id: app.id,
                        application: app.id,
                        window,
                        name: bounded_name(&app.name).to_owned(),
                        minimized: app.minimized,
                    });
                }
            }
        } else if let Some(app) = applications.first() {
            let by_id: HashMap<_, _> = windows
                .iter()
                .filter_map(|window| {
                    let id = window["id"].as_u64()?;
                    app.mapped_window_ids.contains(&id).then_some((id, window))
                })
                .collect();
            let mut ranks = HashMap::new();
            for (rank, mut id) in recent.iter().copied().enumerate() {
                if !by_id.contains_key(&id) {
                    continue;
                }
                // A modal contributes recency to its nearest independently
                // selectable ancestor, which can itself be a transient.
                for _ in 0..64 {
                    let Some(parent) = by_id
                        .get(&id)
                        .and_then(|window| attached_modal_parent(window, app))
                    else {
                        break;
                    };
                    id = parent;
                }
                ranks.entry(id).or_insert(rank);
            }
            let mut targets: Vec<_> = by_id
                .into_iter()
                .filter(|(_, window)| attached_modal_parent(window, app).is_none())
                .collect();
            targets.sort_by_key(|(id, _)| (ranks.get(id).copied().unwrap_or(usize::MAX), *id));
            for (id, window) in targets {
                entries.push(Entry {
                    id,
                    application: app.id,
                    window: id,
                    name: window_name(window, app).to_owned(),
                    minimized: window["minimized"] == true,
                });
            }
        }
        if entries.is_empty() {
            return false;
        }
        let truncated = entries.len() > MAX_ENTRIES;
        entries.truncate(MAX_ENTRIES);
        self.switcher = Switcher {
            active: true,
            generation: self.switcher.generation + 1,
            selection_revision: 1,
            mode: if mode == "applications" {
                "applications"
            } else {
                "windows"
            },
            keyboard,
            selected: entries.first().map(|entry| entry.id),
            entries,
            truncated,
            shortcut_prefix: None,
            pending_copy: None,
            preview_output: self
                .seat
                .get_keyboard()
                .and_then(|keyboard| keyboard.current_focus())
                .and_then(|focus| self.window_for_keyboard_focus(&focus))
                .filter(|window| !self.is_shell(window))
                .and_then(|window| self.window_output(&window).cloned()),
        };
        self.switcher.cycle(reverse);
        // Bound the complete state before reporting success to a key handler
        // or control client. Reject a preview that cannot fit even one entry.
        self.control_model();
        if !self.switcher.active {
            return false;
        }
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
        self.layout_shell();
        self.needs_redraw = true;
        true
    }

    pub fn refresh_switcher(&mut self, windows: &[Value]) {
        if !self.switcher.active {
            return;
        }
        let selected_id = self.switcher.selected;
        let selection = self
            .switcher
            .entries
            .iter()
            .enumerate()
            .find(|(_, entry)| Some(entry.id) == self.switcher.selected)
            .map(|(index, entry)| (index, entry.window));
        let app_mode = self.switcher.mode == "applications";
        let mut regrouped = false;
        self.switcher.entries.retain_mut(|entry| {
            let application = self.applications.application_for(entry.window);
            let app = self
                .applications
                .model
                .iter()
                .find(|app| app.id == entry.application && !app.mapped_window_ids.is_empty());
            // The session can name an existing window after the round starts.
            // Follow that exact window into its verified group, keeping its
            // round-local entry ID for input already aimed at the selection.
            let app = app.or_else(|| {
                self.applications.model.iter().find(|app| {
                    Some(app.id) == application
                        && matches!(app.identity_source, "session_launch" | "portal_launch")
                        && app.mapped_window_ids.contains(&entry.window)
                })
            });
            let Some(app) = app else {
                return false;
            };
            let name = if app_mode {
                // A withdrawn window may fall back within its original app.
                if !app.mapped_window_ids.contains(&entry.window) {
                    let Some(window) = self.applications.activation_target(app.id) else {
                        return false;
                    };
                    entry.window = window;
                }
                regrouped |= entry.application != app.id;
                entry.minimized = app.minimized;
                bounded_name(&app.name)
            } else {
                let Some(window) = windows
                    .iter()
                    .find(|window| window["id"] == entry.window)
                    .filter(|window| {
                        app.mapped_window_ids.contains(&entry.window)
                            && attached_modal_parent(window, app).is_none()
                    })
                else {
                    return false;
                };
                entry.minimized = window["minimized"] == true;
                window_name(window, app)
            };
            // Presentation changes do not assign a new entry or change its order.
            if name != entry.name {
                name.clone_into(&mut entry.name);
            }
            entry.application = app.id;
            true
        });
        if regrouped {
            let selected = self.switcher.selected;
            let selected_app = self
                .switcher
                .entries
                .iter()
                .find(|entry| Some(entry.id) == selected)
                .map(|entry| entry.application);
            let mut seen = HashSet::new();
            self.switcher.entries.retain(|entry| {
                if Some(entry.application) == selected_app {
                    Some(entry.id) == selected
                } else {
                    seen.insert(entry.application)
                }
            });
        }
        if self.switcher.entries.is_empty() || self.shell_pid.is_none() {
            self.cancel_switcher();
        } else if !self
            .switcher
            .entries
            .iter()
            .any(|entry| Some(entry.id) == self.switcher.selected)
        {
            if selection.is_some_and(|(_, id)| {
                !windows
                    .iter()
                    .any(|window| window["id"] == id && window["mapped"] == true)
            }) {
                // The old confirmation must never select a different app
                // or window after the selected entry closes.
                self.cancel_switcher();
            } else {
                let index = selection.map_or(0, |(index, _)| index);
                self.switcher.selected =
                    Some(self.switcher.entries[index.min(self.switcher.entries.len() - 1)].id);
            }
        }
        if self.switcher.active
            && (self.switcher.selected != selected_id
                || self.switcher.selected_entry().map(|entry| entry.window)
                    != selection.map(|(_, window)| window))
        {
            self.switcher.advance_selection_revision();
        }
    }

    pub fn switcher_command(&mut self, command: &str, request: &Value) -> bool {
        if command == "switcher_start" {
            return self.start_switcher(
                request["mode"].as_str().unwrap_or(""),
                request["reverse"].as_bool().unwrap_or(false),
                false,
            );
        }
        // Re-check candidates even if multiple requests share one control turn.
        self.control_model();
        if !self.switcher.active || request["generation"].as_u64() != Some(self.switcher.generation)
        {
            return false;
        }
        match command {
            "switcher_cycle" => self
                .switcher
                .cycle(request["reverse"].as_bool().unwrap_or(false)),
            "switcher_select" => {
                let Some(id) = request["entry"]
                    .as_u64()
                    .filter(|id| self.switcher.entries.iter().any(|entry| entry.id == *id))
                else {
                    return false;
                };
                self.switcher.select(id);
            }
            "switcher_confirm" => return self.confirm_switcher(),
            "switcher_cancel" => self.cancel_switcher(),
            _ => return false,
        }
        self.needs_redraw = true;
        true
    }

    pub fn confirm_switcher(&mut self) -> bool {
        if !self.remote_input.allows_input() {
            return false;
        }
        self.control_model();
        let target = self
            .switcher
            .selected_entry()
            .and_then(|entry| self.window_ids.iter().find(|(_, id)| **id == entry.window))
            .map(|(window, _)| window.clone());
        self.cancel_switcher_input();
        let Some(window) = target else {
            return false;
        };
        self.discard_pending_ime_keys();
        let leaving_workspace = !self.on_current_workspace(&window);
        // The confirmation owns the next focus. A plain workspace switch
        // would first send keyboard enter to that desktop's saved window.
        if !self.enter_window_workspace(&window) || !self.workspaces.set_desktop_shown(false) {
            return false;
        }
        let outcome = self.activate_with_authority(&window, None);
        if let (ActionState::Deferred, Some(pending)) = (outcome, self.pending_activation.as_mut())
        {
            pending.confirmed_switcher = true;
        }
        let accepted = matches!(outcome, ActionState::Applied | ActionState::Deferred);
        if leaving_workspace && !accepted {
            self.restore_workspace_focus();
        }
        accepted
    }
}
