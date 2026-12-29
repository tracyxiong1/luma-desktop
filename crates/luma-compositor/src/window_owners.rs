//! X11 client ownership is proven by the private worker, never WM properties.
//! Owner proof may authorize a transient relation; it never grants root focus,
//! launches a process, or recreates a retired foreground permission.
use crate::{launch_intents::decimal, Luma};
use serde_json::{json, Value};
use smithay::{desktop::Window, utils::IsAlive};
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};

const MAX_OWNERS: usize = 1024;
const MAX_CHALLENGES: usize = 128;
pub(crate) const CHALLENGE_TTL: Duration = Duration::from_secs(2);

mod native;
mod pending;
use pending::PendingOwner;

#[derive(Clone, Debug, PartialEq, Eq)]
struct ClientOwner {
    worker: u64,
    xwayland: u64,
    resource_base: u32,
    pid: i32,
    start: u64,
    process_generation: u64,
}

impl ClientOwner {
    fn parse(v: &Value, worker: u64, xwayland: u64) -> Result<Self, &'static str> {
        Ok(Self {
            worker,
            xwayland,
            resource_base: v["client_resource_base"]
                .as_u64()
                .and_then(|n| u32::try_from(n).ok())
                .filter(|n| *n > 0)
                .ok_or("invalid_owner_identity")?,
            pid: v["pid"]
                .as_i64()
                .and_then(|n| i32::try_from(n).ok())
                .filter(|n| *n > 0)
                .ok_or("invalid_owner_identity")?,
            start: decimal(&v["start_ticks"])?,
            process_generation: decimal(&v["process_handle_generation"])?,
        })
    }
}
struct OwnerBinding {
    id: u64,
    owner: ClientOwner,
}
struct Challenge {
    id: u64,
    worker: u64,
    xwayland: u64,
    created: Instant,
}
impl Challenge {
    fn valid(&self, id: u64, worker: u64, xwayland: u64) -> bool {
        self.id == id
            && self.worker == worker
            && self.xwayland == xwayland
            && self.created.elapsed() < CHALLENGE_TTL
    }
}
pub struct WindowOwners {
    worker_peer: Option<u64>,
    bindings: HashMap<Window, OwnerBinding>,
    native_bindings: HashMap<Window, native::NativeOwner>,
    challenges: HashMap<Window, Challenge>,
    next_binding: u64,
    next_challenge: u64,
    pending: HashMap<u64, PendingOwner>,
    next_pending: u64,
    maintenance: Option<(smithay::reexports::calloop::RegistrationToken, Instant)>,
}
impl Default for WindowOwners {
    fn default() -> Self {
        Self {
            worker_peer: None,
            bindings: HashMap::new(),
            native_bindings: HashMap::new(),
            challenges: HashMap::new(),
            next_binding: 1,
            next_challenge: 1,
            pending: HashMap::new(),
            next_pending: 1,
            maintenance: None,
        }
    }
}
impl WindowOwners {
    pub(crate) fn x11_binding_id(&self, window: &Window) -> Option<u64> {
        self.bindings.get(window).map(|binding| binding.id)
    }

    fn prune(&mut self) {
        self.bindings.retain(|w, _| w.alive());
        self.native_bindings.retain(|w, _| w.alive());
        self.challenges
            .retain(|w, c| w.alive() && c.created.elapsed() < CHALLENGE_TTL);
        self.prune_owner_proofs(Instant::now());
    }
    pub(crate) fn remove(&mut self, w: &Window) {
        self.bindings.remove(w);
        self.native_bindings.remove(w);
        self.challenges.remove(w);
        for p in self.pending.values_mut().filter(|p| &p.window == w) {
            p.fail("window_retired", Instant::now());
        }
    }
    pub(crate) fn same_client(&self, a: &Window, b: &Window, xwayland: u64) -> bool {
        self.bindings
            .get(a)
            .zip(self.bindings.get(b))
            .is_some_and(|(a, b)| a.owner.xwayland == xwayland && a.owner == b.owner)
    }
    pub(crate) fn snapshot(&self) -> Value {
        json!({"verified_native_windows":self.native_bindings.len(),"verified_windows":self.bindings.len(),"pending_challenges":self.challenges.len(),
            "max_windows":MAX_OWNERS,"max_challenges":MAX_CHALLENGES,
            "pending_proofs":self.pending.values().filter(|p| p.stage.active()).count(),
            "proof_results":self.pending.values().filter(|p| !p.stage.active()).count(),
            "issued_proof_high_water":self.next_pending.saturating_sub(1).to_string()})
    }
    pub(crate) fn window_snapshot(&self, w: &Window) -> Value {
        self.bindings.get(w).map(|b|json!({"binding":b.id.to_string(),
            "worker_generation":b.owner.worker.to_string(),"xwayland_generation":b.owner.xwayland.to_string(),
            "client_resource_base":b.owner.resource_base,"pid":b.owner.pid,"start_ticks":b.owner.start.to_string(),
            "process_handle_generation":b.owner.process_generation.to_string()})).unwrap_or(Value::Null)
    }
}
fn fields(v: &Value, allowed: &[&str]) -> Result<(), &'static str> {
    if v.as_object()
        .ok_or("invalid_owner_request")?
        .keys()
        .any(|key| {
            !["command", "id", "epoch", "worker_generation"].contains(&key.as_str())
                && !allowed.contains(&key.as_str())
        })
    {
        return Err("invalid_owner_request");
    }
    Ok(())
}
impl Luma {
    pub(crate) fn verified_x11_owner_process(&self, window: &Window) -> Option<(u64, i32, u64)> {
        let owner = &self.window_owners.bindings.get(window)?.owner;
        self.window_workspace_admitted(window)
            .then_some((owner.worker, owner.pid, owner.start))
    }

    pub(crate) fn window_workspace_admitted(&self, window: &Window) -> bool {
        if window.x11_surface().is_none() {
            return self.is_shell(window)
                || self.is_trusted_portal_window(window)
                || self.native_connection_instance_admitted(window)
                || self
                    .window_owners
                    .native_bindings
                    .get(window)
                    .is_some_and(|owner| {
                        self.launch_window_client_generation(window) == Some(owner.client)
                            && self.window_pid(window) == Some(owner.pid)
                            && self.launch_owner_admitted(
                                window,
                                owner.worker,
                                owner.pid,
                                owner.start,
                            )
                    });
        }
        if !window.alive()
            || !self
                .xwm
                .as_ref()
                .is_some_and(|x| x.lifecycle_tracking_trusted())
        {
            return false;
        }
        self.window_owners
            .bindings
            .get(window)
            .is_some_and(|binding| {
                binding.owner.xwayland == self.xwayland_generation
                    && self.launch_owner_admitted(
                        window,
                        binding.owner.worker,
                        binding.owner.pid,
                        binding.owner.start,
                    )
            })
    }
    pub(crate) fn trusted_transient_relation(&self, child: &Window, parent: &Window) -> bool {
        // Wayland set_parent can reference only this client's role objects.
        // Xwayland shares one wl_client across all X11 clients, so never use
        // that common Wayland connection to establish an X11 relation.
        if (child.x11_surface().is_some() || parent.x11_surface().is_some())
            && !self
                .xwm
                .as_ref()
                .is_some_and(|x| x.lifecycle_tracking_trusted())
        {
            return false;
        }
        self.launch_same_client(child, parent)
            || self.screenshot.file_chooser_parent(child) == Some(parent)
            || child
                .toplevel()
                .zip(parent.toplevel())
                .is_some_and(|(child, parent)| {
                    // The parent exported this surface, and the child still holds
                    // the import that installed its current xdg-shell relation.
                    child.parent().as_ref() == Some(parent.wl_surface())
                        && self.foreign_parents.is_parent(child, parent)
                })
            || child.x11_surface().is_some()
                && parent.x11_surface().is_some()
                && self
                    .window_owners
                    .same_client(child, parent, self.xwayland_generation)
    }
    pub(crate) fn resolve_registered_process_workspaces(
        &mut self,
        worker: u64,
        pid: i32,
        start: u64,
    ) {
        // XRes can prove the owner before ancestry registration associates the
        // held process with its instance. Reconcile placement at either edge.
        let windows: Vec<_> = self
            .window_owners
            .bindings
            .iter()
            .filter(|(_, binding)| {
                binding.owner.xwayland == self.xwayland_generation
                    && binding.owner.worker == worker
                    && binding.owner.pid == pid
                    && binding.owner.start == start
            })
            .map(|(window, _)| window.clone())
            .collect();
        for window in windows {
            self.resolve_launch_owner_workspace(&window, worker, pid, start);
        }
    }
    fn refresh_owner_relations(&mut self) {
        let mut windows: Vec<_> = self
            .window_ids
            .keys()
            .filter(|w| w.x11_surface().is_some())
            .cloned()
            .collect();
        windows.sort_by_key(|w| self.window_ids.get(w).copied().unwrap_or(0));
        for w in windows {
            let old = self.window_store.parent(&w).cloned();
            let parent = self.refresh_window_parent(&w);
            if let Some((worker, pid, start)) = self
                .window_owners
                .bindings
                .get(&w)
                .filter(|b| b.owner.xwayland == self.xwayland_generation)
                .map(|b| (b.owner.worker, b.owner.pid, b.owner.start))
            {
                self.resolve_launch_owner_workspace(&w, worker, pid, start);
            }
            if parent != old && !w.x11_surface().is_some_and(|x| x.is_override_redirect()) {
                if let Some(parent) = parent {
                    self.center_transient(&w, &parent);
                    let minimized = self.sync_minimized_parent(&w);
                    if !minimized
                        && self.mapped_windows.contains(&w)
                        && self.space.element_location(&w).is_some()
                        && !self.minimized_windows.contains_key(&w)
                        && self.window_store.restoring(&w).is_none()
                        && self.window_has_buffer(&w)
                        && self.active_window.as_ref() == Some(&parent)
                    {
                        self.activate(&w);
                    }
                }
            }
            self.restore_x11_document_placement(&w);
        }
        self.enforce_workspace_admission();
        self.enforce_modal_focus();
    }
    pub(crate) fn enforce_workspace_admission(&mut self) {
        if self
            .active_window
            .as_ref()
            .is_some_and(|window| !self.window_workspace_admitted(window))
        {
            self.workspace_scene_boundary();
            self.restore_workspace_focus();
        }
        self.needs_redraw = true;
    }
    pub(crate) fn window_owner_peer_closed(&mut self, peer: u64) {
        if self.window_owners.worker_peer == Some(peer) {
            self.window_owners.worker_peer = None;
            self.window_owners.bindings.clear();
            self.window_owners.native_bindings.clear();
            self.window_owners.challenges.clear();
            self.window_owners.pending.clear();
            self.schedule_owner_proof_maintenance();
            self.refresh_owner_relations();
        }
    }
    pub(crate) fn validate_window_owner_binding(
        &self,
        w: &Window,
        v: &Value,
        worker: u64,
        pid: i32,
        start: u64,
    ) -> Result<(), &'static str> {
        if !w.alive() {
            return Err("window_unavailable");
        }
        if !self
            .xwm
            .as_ref()
            .is_some_and(|x| x.lifecycle_tracking_trusted())
        {
            return Err("window_owner_source_untrusted");
        }
        let b = self
            .window_owners
            .bindings
            .get(w)
            .ok_or("window_owner_unavailable")?;
        if decimal(&v["owner_binding"])? != b.id
            || b.owner.xwayland != self.xwayland_generation
            || b.owner.worker != worker
            || b.owner.pid != pid
            || b.owner.start != start
        {
            return Err("window_owner_mismatch");
        }
        Ok(())
    }

    pub(crate) fn x11_window_startup_id(&self, window: &Window) -> Option<String> {
        let binding = self.window_owners.bindings.get(window)?;
        if binding.owner.xwayland != self.xwayland_generation {
            return None;
        }
        self.xwm
            .as_ref()?
            .effective_startup_id(window.x11_surface()?, binding.owner.resource_base)
    }

    pub(crate) fn verified_x11_window_group(&self, window: &Window) -> Option<u32> {
        let binding = self.window_owners.bindings.get(window)?;
        if binding.owner.xwayland != self.xwayland_generation {
            return None;
        }
        self.xwm
            .as_ref()?
            .verified_window_group(window.x11_surface()?, binding.owner.resource_base)
    }

    pub(crate) fn window_owner_command(
        &mut self,
        peer: u64,
        pid: i32,
        v: &Value,
    ) -> Result<Value, &'static str> {
        let worker = self.authorize_launch_worker(peer, pid, v)?;
        let command = v["command"].as_str().ok_or("invalid_owner_request")?;
        if matches!(
            command,
            "worker_poll_window_owner" | "worker_cancel_window_owner_pending"
        ) {
            fields(v, &["pending_id"])?;
            return self.pending_window_owner_command(peer, worker, v);
        }
        let id = decimal(&v["window"])?;
        if decimal(&v["window_generation"])? != id {
            return Err("window_owner_mismatch");
        }
        self.window_owners.prune();
        let window = self
            .window_ids
            .iter()
            .find(|(_, n)| **n == id)
            .map(|(w, _)| w.clone());
        if command == "worker_retire_window_owner" {
            fields(v, &["window", "window_generation", "owner_binding"])?;
            let binding = decimal(&v["owner_binding"])?;
            let Some(window) = window else {
                return Ok(json!({"retired":false}));
            };
            let Some(old) = self.window_owners.bindings.get(&window) else {
                return Ok(json!({"retired":false}));
            };
            if old.id != binding || old.owner.worker != worker {
                return Err("window_owner_mismatch");
            }
            self.window_owners.remove(&window);
            self.refresh_owner_relations();
            return Ok(json!({"retired":true}));
        }
        let w = window.filter(|w| w.alive()).ok_or("window_unavailable")?;
        if !self
            .xwm
            .as_ref()
            .is_some_and(|x| x.lifecycle_tracking_trusted())
        {
            return Err("window_owner_source_untrusted");
        }
        let x = w.x11_surface().ok_or("window_owner_mismatch")?;
        if v["x11_id"].as_u64() != Some(x.window_id() as u64)
            || decimal(&v["xwayland_generation"])? != self.xwayland_generation
        {
            return Err("window_owner_mismatch");
        }
        self.window_owners.worker_peer = Some(peer);
        match command {
            "worker_window_owner_challenge" => {
                fields(
                    v,
                    &[
                        "window",
                        "window_generation",
                        "x11_id",
                        "xwayland_generation",
                    ],
                )?;
                if self.window_owners.challenges.len() >= MAX_CHALLENGES {
                    return Err("window_owner_capacity");
                }
                let challenge = self.window_owners.next_challenge;
                self.window_owners.next_challenge =
                    challenge.checked_add(1).ok_or("window_owner_exhausted")?;
                self.window_owners.challenges.insert(
                    w,
                    Challenge {
                        id: challenge,
                        worker,
                        xwayland: self.xwayland_generation,
                        created: Instant::now(),
                    },
                );
                Ok(json!({"challenge":challenge.to_string()}))
            }
            "worker_bind_window_owner" => {
                fields(
                    v,
                    &[
                        "window",
                        "window_generation",
                        "x11_id",
                        "xwayland_generation",
                        "challenge",
                        "client_resource_base",
                        "instance_generation",
                        "pid",
                        "start_ticks",
                        "process_handle_generation",
                    ],
                )?;
                let c = self
                    .window_owners
                    .challenges
                    .remove(&w)
                    .ok_or("window_owner_challenge_unavailable")?;
                if !c.valid(decimal(&v["challenge"])?, worker, self.xwayland_generation) {
                    return Err("window_owner_challenge_mismatch");
                }
                let owner = ClientOwner::parse(v, worker, self.xwayland_generation)?;
                if let Some(instance) = v.get("instance_generation") {
                    let instance = decimal(instance)?;
                    self.validate_owner_instance(instance, worker, owner.pid, owner.start)?;
                    if !self.remember_workspace_owner(&w, instance) {
                        return Err("launch_window_conflict");
                    }
                }
                self.begin_window_owner_proof(peer, worker, w, owner, c)
            }
            _ => Err("unsupported_owner_command"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn packet() -> Value {
        json!({"client_resource_base":4194304,"pid":100,"start_ticks":"1000","process_handle_generation":"1"})
    }
    #[test]
    fn same_pid_different_x_clients_do_not_share_a_modal_owner() {
        let a = ClientOwner::parse(&packet(), 1, 2).unwrap();
        let mut other = packet();
        other["client_resource_base"] = json!(8388608);
        assert_ne!(a, ClientOwner::parse(&other, 1, 2).unwrap());
    }
    #[test]
    fn owner_identity_keeps_process_worker_and_display_incarnations() {
        let a = ClientOwner::parse(&packet(), 1, 2).unwrap();
        assert_ne!(a, ClientOwner::parse(&packet(), 2, 2).unwrap());
        assert_ne!(a, ClientOwner::parse(&packet(), 1, 3).unwrap());
        for key in ["start_ticks", "process_handle_generation"] {
            let mut v = packet();
            v[key] = json!("2");
            assert_ne!(a, ClientOwner::parse(&v, 1, 2).unwrap());
        }
    }
    #[test]
    fn owner_wire_rejects_zero_float_and_lossy_identity() {
        for key in ["pid", "client_resource_base"] {
            for value in [
                json!(0),
                json!(-1),
                json!(true),
                json!(1.5),
                json!(4294967296_u64),
            ] {
                let mut v = packet();
                v[key] = value;
                assert!(ClientOwner::parse(&v, 1, 2).is_err());
            }
        }
        for key in ["start_ticks", "process_handle_generation"] {
            for value in [
                json!(1),
                json!("01"),
                json!("0"),
                json!("18446744073709551616"),
            ] {
                let mut v = packet();
                v[key] = value;
                assert!(ClientOwner::parse(&v, 1, 2).is_err());
            }
        }
    }
    #[test]
    fn query_challenge_cannot_cross_worker_display_or_deadline() {
        let c = Challenge {
            id: 3,
            worker: 1,
            xwayland: 2,
            created: Instant::now(),
        };
        assert!(c.valid(3, 1, 2));
        assert!(!c.valid(4, 1, 2));
        assert!(!c.valid(3, 2, 2));
        assert!(!c.valid(3, 1, 3));
        let expired = Challenge {
            created: Instant::now() - CHALLENGE_TTL,
            ..c
        };
        assert!(!expired.valid(3, 1, 2));
    }
    #[test]
    fn unknown_owner_payload_fields_are_rejected() {
        let v = json!({"command":"worker_bind_window_owner","worker_generation":"1","owner_binding":"1"});
        assert!(fields(&v, &["owner_binding"]).is_ok());
        assert!(fields(&v, &[]).is_err());
    }
}
