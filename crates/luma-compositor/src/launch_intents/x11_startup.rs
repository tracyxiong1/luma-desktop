//! X11 startup notification follows the registered launch and verified window owner.
use super::*;
use std::{ffi::CString, time::Duration};

const EXPIRY: Duration = Duration::from_secs(15);
const WINDOW_GRACE: Duration = Duration::from_millis(750);

pub(super) struct Sequence {
    id: String,
    instance: u64,
    xwayland: u64,
    started: Instant,
    fallback_at: Option<Instant>,
}

fn quote(value: &str) -> String {
    format!("\"{}\"", value.replace('\\', "\\\\").replace('"', "\\\""))
}

// Splash screens can belong to a launcher process and disappear before the
// document opens, even when the document itself uses native Wayland.
pub(super) fn accepts_startup_focus(window: &Window) -> bool {
    window.x11_surface().is_none_or(|surface| {
        !surface.is_override_redirect() && surface.window_type() != Some(WmWindowType::Splash)
    })
}

impl Luma {
    fn send_x11_startup(&self, message: String) -> bool {
        let Some(xwm) = self.xwm.as_ref() else {
            return false;
        };
        let message = CString::new(message).expect("validated desktop startup metadata");
        if let Err(error) = xwm.send_startup_notification(&message) {
            tracing::warn!(%error, "X11 startup notification delivery failed");
            return false;
        }
        true
    }

    pub(super) fn begin_x11_startup(&mut self, id: u64) -> Option<String> {
        let launch = self.launch_intents.launches.get(&id)?;
        let plan = self.launch_intents.plans.get(&launch.target.plan)?;
        let name = plan.x11_startup_name.as_ref()?;
        if self.launch_intents.x11_startups.len() >= MAX_LAUNCHES
            || (launch.execution != "spawn_once" && plan.bus_entry_fingerprint.is_none())
        {
            return None;
        }
        // The triggering desktop input is on Wayland and has no X server
        // timestamp. X11 CurrentTime has no part in foreground authorization.
        let startup_id = format!("luma-{}-{}-{id}_TIME0", std::process::id(), launch.action);
        if !self.send_x11_startup(format!(
            "new: ID={} NAME={} SCREEN=0 APPLICATION_ID={}",
            quote(&startup_id),
            quote(name),
            quote(&plan.target.desktop)
        )) {
            return None;
        }
        self.launch_intents.x11_startups.insert(
            id,
            Sequence {
                id: startup_id.clone(),
                instance: launch.instance,
                xwayland: self.xwayland_generation,
                started: Instant::now(),
                fallback_at: None,
            },
        );
        Some(startup_id)
    }

    fn startup_windows(&self, instance: u64) -> impl Iterator<Item = &Window> {
        self.launch_intents
            .windows
            .iter()
            .filter_map(move |(window, owner)| {
                (*owner == instance
                    && self.mapped_windows.contains(window)
                    && self.window_workspace_admitted(window)
                    && accepts_startup_focus(window))
                .then_some(window)
            })
    }

    fn startup_window(&self, sequence: &Sequence) -> Option<Window> {
        if self.xwayland_generation != sequence.xwayland {
            return None;
        }
        self.startup_windows(sequence.instance)
            .filter(|window| {
                self.x11_window_startup_id(window).as_deref() == Some(sequence.id.as_str())
            })
            .min_by_key(|window| self.window_ids.get(*window).copied())
            .cloned()
    }

    pub(super) fn select_x11_startup_window(
        &mut self,
        instance: u64,
        fallback: Window,
    ) -> Option<Window> {
        if fallback.x11_surface().is_none() {
            return Some(fallback);
        }
        if !accepts_startup_focus(&fallback) {
            return None;
        }
        let Some((&id, sequence)) =
            self.launch_intents
                .x11_startups
                .iter()
                .find(|(id, sequence)| {
                    sequence.instance == instance && self.launch_token_current(**id)
                })
        else {
            return Some(fallback);
        };
        if let Some(window) = self.startup_window(sequence) {
            tracing::info!(
                launch = id,
                xid = window.x11_surface().unwrap().window_id(),
                "X11 startup selected matching window"
            );
            return Some(window);
        }
        let now = Instant::now();
        let deadline = self
            .launch_intents
            .x11_startups
            .get_mut(&id)
            .unwrap()
            .fallback_at
            .get_or_insert(now + WINDOW_GRACE);
        (now >= *deadline).then_some(fallback)
    }

    pub(super) fn end_x11_startup(&mut self, id: u64) {
        if let Some(sequence) = self.launch_intents.x11_startups.remove(&id) {
            if self.xwayland_generation == sequence.xwayland {
                self.send_x11_startup_remove(&sequence.id);
            }
        }
    }

    pub(crate) fn send_x11_startup_remove(&self, id: &str) {
        self.send_x11_startup(format!("remove: ID={}", quote(id)));
    }

    pub(crate) fn refresh_x11_startups(&mut self) {
        let ids: Vec<_> = self.launch_intents.x11_startups.keys().copied().collect();
        let now = Instant::now();
        for id in ids {
            let sequence = &self.launch_intents.x11_startups[&id];
            let instance = sequence.instance;
            let original_server =
                self.xwayland_generation == sequence.xwayland && self.xwm.is_some();
            let failed = self
                .launch_intents
                .instances
                .get(&instance)
                .is_none_or(|slot| {
                    slot.retired
                        || matches!(slot.status.as_str(), "exec_failed" | "exited")
                        || self
                            .launch_intents
                            .worker
                            .as_ref()
                            .is_none_or(|worker| worker.generation != slot.worker)
                });
            let expired = now.duration_since(sequence.started) >= EXPIRY;
            let bus_pending = self
                .launch_intents
                .launches
                .get(&id)
                .is_some_and(|launch| launch.bus_invocation_pending);
            if original_server && !failed && !expired {
                if bus_pending {
                    continue;
                }
                let mapped = self.startup_windows(instance).next().is_some();
                if !mapped {
                    continue;
                }
                let ready = self.startup_window(sequence).is_some()
                    || self
                        .startup_windows(instance)
                        .any(|w| w.toplevel().is_some())
                    || sequence.fallback_at.is_some_and(|deadline| now >= deadline);
                if !ready {
                    self.launch_intents
                        .x11_startups
                        .get_mut(&id)
                        .unwrap()
                        .fallback_at
                        .get_or_insert(now + WINDOW_GRACE);
                    continue;
                }
                self.promote_launch_instance(instance);
            }
            self.end_x11_startup(id);
        }
    }
}
