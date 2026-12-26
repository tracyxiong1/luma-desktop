//! Session-supplied application identity. Protocol hints alone never grant permissions.
use std::collections::{BTreeMap, HashMap, HashSet};

use serde::Serialize;
use serde_json::Value;

#[derive(Clone, Debug, Eq, PartialEq, Hash)]
enum Identity {
    Launch(String, String),
    Window(u64),
}

#[derive(Clone)]
struct Claim {
    desktop_id: String,
    instance: String,
    name: String,
    app_id: String,
    backend: String,
    pid: Option<i64>,
    source: &'static str,
}

#[derive(Clone, Serialize)]
pub struct Application {
    pub id: u64,
    pub desktop_id: Option<String>,
    pub instance: Option<String>,
    pub name: String,
    pub identity_source: &'static str,
    pub window_ids: Vec<u64>,
    pub mapped_window_ids: Vec<u64>,
    pub root_window_ids: Vec<u64>,
    pub active: bool,
    pub minimized: bool,
}

#[derive(Default)]
pub struct Applications {
    claims: HashMap<u64, Claim>,
    identities: HashMap<Identity, u64>,
    membership: HashMap<u64, u64>,
    recent: Vec<u64>,
    next_id: u64,
    revision: u64,
    pub model: Vec<Application>,
}

fn bounded_text(value: &Value, limit: usize) -> Option<String> {
    let value = value.as_str()?;
    (!value.is_empty() && value.len() <= limit && !value.chars().any(char::is_control))
        .then(|| value.to_owned())
}

fn identifier(value: &Value, limit: usize) -> Option<String> {
    bounded_text(value, limit).filter(|v| {
        v.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
    })
}

fn window_label(window: &Value) -> String {
    for key in ["title", "app_id"] {
        let Some(label) = window[key].as_str() else {
            continue;
        };
        let label = label.trim();
        let label: String = label[..label.floor_char_boundary(256)]
            .chars()
            .map(|ch| if ch.is_control() { ' ' } else { ch })
            .collect();
        if !label.trim().is_empty() {
            return label;
        }
    }
    "Application".to_owned()
}

impl Applications {
    /// Record every real activation, including multiple changes between snapshots.
    /// Shell focus and switcher previews do not change this order.
    pub fn activated(&mut self, window: u64) {
        if self.recent.first() != Some(&window) {
            self.recent.retain(|id| *id != window);
            self.recent.insert(0, window);
            self.revision += 1;
        }
    }

    pub fn recent_windows(&self) -> &[u64] {
        &self.recent
    }

    /// The authenticated session coordinator supplies metadata after checking its
    /// launch record. The compositor only validates the referenced window facts.
    pub fn bind(&mut self, window: &Value, request: &Value) -> bool {
        if window["role"] != "application"
            || window["app_id_truncated"] == true
            || window["app_id"] != request["app_id"]
            || window["backend"] != request["backend"]
            || window["pid"] != request["pid"]
        {
            return false;
        }
        let Some(id) = window["id"].as_u64() else {
            return false;
        };
        let Some(desktop_id) = identifier(&request["desktop_id"], 256)
            .filter(|v| v.ends_with(".desktop") && v.len() > ".desktop".len())
        else {
            return false;
        };
        let Some(instance) = identifier(&request["instance"], 128) else {
            return false;
        };
        let Some(name) = bounded_text(&request["name"], 256) else {
            return false;
        };
        let Some(app_id) = bounded_text(&request["app_id"], 512) else {
            return false;
        };
        let Some(backend) = request["backend"].as_str() else {
            return false;
        };
        let source = match request.get("identity_source") {
            None => "session_launch",
            Some(source) if source == "session_launch" => "session_launch",
            Some(source) if source == "portal_launch" && backend == "wayland" => "portal_launch",
            _ => return false,
        };
        self.revision += 1;
        self.claims.insert(
            id,
            Claim {
                desktop_id,
                instance,
                name,
                app_id,
                backend: backend.to_owned(),
                pid: request["pid"].as_i64(),
                source,
            },
        );
        true
    }

    pub fn unbind(&mut self, window: u64) -> bool {
        let changed = self.claims.remove(&window).is_some();
        if changed {
            self.revision += 1;
        }
        changed
    }

    pub fn application_for(&self, window: u64) -> Option<u64> {
        self.membership.get(&window).copied()
    }

    pub fn activation_target(&self, application: u64) -> Option<u64> {
        let app = self.model.iter().find(|a| a.id == application)?;
        self.recent
            .iter()
            .chain(app.mapped_window_ids.iter())
            .find(|id| app.mapped_window_ids.contains(id))
            .copied()
    }

    fn identity(
        &self,
        window: &Value,
        windows: &HashMap<u64, &Value>,
        visited: &mut HashSet<u64>,
    ) -> (Identity, Option<Claim>) {
        let id = window["id"].as_u64().unwrap();
        if let Some(claim) = self.claims.get(&id).filter(|c| {
            window["app_id_truncated"] != true
                && (window["app_id"] == c.app_id
                    || (window["mapped"] == false && window["app_id"] == ""))
                && window["backend"] == c.backend
        }) {
            return (
                Identity::Launch(claim.desktop_id.clone(), claim.instance.clone()),
                Some(claim.clone()),
            );
        }
        // Explicit transient relations can supply presentation ownership. An
        // independent top-level remains separate until the session identifies it.
        if visited.len() < 64 && visited.insert(id) {
            if let Some(parent) = window["parent"].as_u64().and_then(|id| windows.get(&id)) {
                if window["backend"] == parent["backend"]
                    && (window["app_id"] == parent["app_id"] || window["app_id"] == "")
                {
                    return self.identity(parent, windows, visited);
                }
            }
        }
        (Identity::Window(id), None)
    }

    /// Claims and activation order may change even when no window fields do.
    /// A temporary model (overview, switcher) has its own revision and must
    /// also invalidate the last published grouping if it refreshes first.
    pub fn update_snapshot(
        &mut self,
        windows: &[Value],
        windows_changed: bool,
        applied: &mut Option<u64>,
        snapshot: &mut Value,
    ) -> bool {
        if !windows_changed && *applied == Some(self.revision) {
            return false;
        }
        self.refresh(windows);
        *applied = Some(self.revision);
        let next = serde_json::json!(self.model);
        let changed = next != *snapshot;
        *snapshot = next;
        changed
    }

    fn refresh(&mut self, windows: &[Value]) {
        self.revision += 1;
        let by_id: HashMap<_, _> = windows
            .iter()
            .filter(|w| w["role"] == "application")
            .map(|w| (w["id"].as_u64().unwrap(), w))
            .collect();
        self.claims.retain(|id, claim| {
            by_id.get(id).is_some_and(|w| {
                w["app_id_truncated"] != true
                    && (w["app_id"] == claim.app_id || (w["mapped"] == false && w["app_id"] == ""))
                    && w["backend"] == claim.backend
                    && w["pid"].as_i64() == claim.pid
            })
        });
        self.recent.retain(|id| by_id.contains_key(id));
        let mut ids: Vec<_> = by_id.keys().copied().collect();
        ids.sort_unstable();
        let mut live_keys = HashSet::new();
        let mut groups = BTreeMap::<u64, Application>::new();
        self.membership.clear();
        for id in ids {
            let window = by_id[&id];
            let (key, claim) = self.identity(window, &by_id, &mut HashSet::new());
            let application = *self.identities.entry(key.clone()).or_insert_with(|| {
                self.next_id += 1;
                self.next_id
            });
            live_keys.insert(key);
            self.membership.insert(id, application);
            let group = groups.entry(application).or_insert_with(|| Application {
                id: application,
                desktop_id: claim.as_ref().map(|c| c.desktop_id.clone()),
                instance: claim.as_ref().map(|c| c.instance.clone()),
                name: claim.as_ref().map(|c| c.name.clone()).unwrap_or_default(),
                identity_source: claim.as_ref().map_or("window", |c| c.source),
                window_ids: Vec::new(),
                mapped_window_ids: Vec::new(),
                root_window_ids: Vec::new(),
                active: false,
                minimized: true,
            });
            group.window_ids.push(id);
            if window["mapped"] == true {
                group.mapped_window_ids.push(id);
                group.minimized &= window["minimized"] == true;
            }
            if window["active"] == true {
                group.active = true;
            }
        }
        for group in groups.values_mut() {
            group.root_window_ids = group
                .mapped_window_ids
                .iter()
                .copied()
                .filter(|id| {
                    by_id[id]["parent"].as_u64().is_none_or(|parent| {
                        self.membership.get(&parent) != Some(&group.id)
                            || by_id[&parent]["mapped"] != true
                    })
                })
                .collect();
            if group.identity_source == "window" {
                let root = group
                    .root_window_ids
                    .first()
                    .unwrap_or(&group.window_ids[0]);
                group.name = window_label(by_id[root]);
            }
            if group.mapped_window_ids.is_empty() {
                group.minimized = false;
            }
        }
        self.identities.retain(|key, _| live_keys.contains(key));
        self.model = groups.into_values().collect();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn application_snapshot_tracks_claims_and_intervening_temporary_models() {
        let mut apps = Applications::default();
        let windows = [json!({
            "id": 1, "role": "application", "backend": "wayland", "pid": 42,
            "app_id": "notes", "title": "Untitled", "mapped": true,
        })];
        let mut applied = None;
        let mut state = Value::Null;
        assert!(apps.update_snapshot(&windows, true, &mut applied, &mut state));
        let first = applied;
        assert!(!apps.update_snapshot(&windows, false, &mut applied, &mut state));
        assert_eq!(applied, first);

        let claim = json!({
            "desktop_id": "notes.desktop", "instance": "primary", "name": "Notes",
            "app_id": "notes", "backend": "wayland", "pid": 42,
        });
        assert!(apps.bind(&windows[0], &claim));
        let mut temporary = Value::Null;
        assert!(apps.update_snapshot(&windows, true, &mut None, &mut temporary));
        assert!(apps.update_snapshot(&windows, false, &mut applied, &mut state));
        assert_eq!(state[0]["name"], "Notes");
        assert_eq!(state[0]["id"], apps.application_for(1).unwrap());
        assert!(apps.unbind(1));
        assert!(apps.update_snapshot(&windows, false, &mut applied, &mut state));
        assert_eq!(state[0]["name"], "Untitled");
        apps.activated(999);
        assert!(!apps.update_snapshot(&windows, false, &mut applied, &mut state));
        assert!(apps.recent_windows().is_empty());
        assert!(apps.update_snapshot(&[], true, &mut applied, &mut state));
        assert_eq!(state, json!([]));
        assert_eq!(apps.application_for(1), None);
    }

    #[test]
    fn window_labels_follow_titles_without_changing_application_identity() {
        let mut applications = Applications::default();
        let mut first = json!({
            "id": 1, "role": "application", "backend": "wayland", "pid": 42,
            "app_id": "browser-private-id", "title": "Browser window", "mapped": true,
        });
        let mut second = first.clone();
        second["id"] = json!(2);
        second["title"] = json!(" ");
        applications.refresh(&[first.clone(), second.clone()]);
        let first_id = applications.application_for(1).unwrap();
        let second_id = applications.application_for(2).unwrap();
        assert_ne!(first_id, second_id);
        assert_eq!(applications.model[0].name, "Browser window");
        assert_eq!(applications.model[1].name, "browser-private-id");

        first["title"] = json!(format!(" <b>Literal</b>\n{} ", "📄".repeat(200)));
        second["app_id"] = json!("");
        applications.refresh(&[first.clone(), second.clone()]);
        assert_eq!(applications.application_for(1), Some(first_id));
        assert_eq!(applications.application_for(2), Some(second_id));
        let edited = &applications.model[0].name;
        assert!(edited.starts_with("<b>Literal</b> 📄"));
        assert!(edited.len() <= 256);
        assert_eq!(applications.model[1].name, "Application");

        assert!(applications.bind(
            &first,
            &json!({
                "desktop_id": "browser.desktop", "instance": "primary", "name": "Installed Browser",
                "app_id": "browser-private-id", "backend": "wayland", "pid": 42,
            })
        ));
        applications.refresh(&[first]);
        assert_eq!(applications.model[0].name, "Installed Browser");
    }
}
