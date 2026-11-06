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

impl Applications {
    /// Record every real activation, including multiple changes between snapshots.
    /// Shell focus and switcher previews do not change this order.
    pub fn activated(&mut self, window: u64) {
        if self.recent.first() != Some(&window) {
            self.recent.retain(|id| *id != window);
            self.recent.insert(0, window);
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
        self.claims.insert(
            id,
            Claim {
                desktop_id,
                instance,
                name,
                app_id,
                backend: backend.to_owned(),
                pid: request["pid"].as_i64(),
            },
        );
        true
    }

    pub fn unbind(&mut self, window: u64) -> bool {
        self.claims.remove(&window).is_some()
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

    pub fn refresh(&mut self, windows: &[Value]) {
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
                name: claim.as_ref().map(|c| c.name.clone()).unwrap_or_else(|| {
                    let title = window["app_id"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .or_else(|| window["title"].as_str().filter(|s| !s.is_empty()))
                        .unwrap_or("Application");
                    title.to_owned()
                }),
                identity_source: if claim.is_some() {
                    "session_launch"
                } else {
                    "window"
                },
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
            if group.mapped_window_ids.is_empty() {
                group.minimized = false;
            }
        }
        self.identities.retain(|key, _| live_keys.contains(key));
        self.model = groups.into_values().collect();
    }
}
